import asyncio
import json
import logging
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from functools import lru_cache
from typing import Literal

import httpx
from pydantic import ValidationError

from contracts.models import (
    ContextMessage, MessageWithContext, RoutingSignals, ScoresOnly, Signals, SignalsBase, Usage, build_signals_model,
)
from observability import timing
from observability.stats import Stats
from registry import Registry, get_registry
from utils.masking import mask_texts

from .config import LLMSettings
from .limiter import RequestLimiter
from .prompts import Prompts, load_prompts, scores_prompt, single_pass_prompts, with_routing
from .usage import CallMetrics, combine_attempt_metrics, estimate_cost, read_usage


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ModelResult:
    signals: SignalsBase | ScoresOnly
    usage: Usage | None = None
    latency_ms: int | None = None
    calls: int = 1


class ProviderFailure(Exception):
    def __init__(
        self, code: str, *, temporary: bool, retry_after: float = 0, metrics: CallMetrics = CallMetrics(),
        timeout_source: Literal["deadline", "httpx"] | None = None,
    ) -> None:
        super().__init__(code)
        self.code = code
        self.temporary = temporary
        self.retry_after = retry_after
        self.metrics = metrics
        self.timeout_source = timeout_source


class InvalidModelOutput(Exception):
    def __init__(self, reason: str = "bad_response_shape", metrics: CallMetrics = CallMetrics()) -> None:
        super().__init__(reason)
        self.reason = reason
        self.metrics = metrics


FORMAT_RETRY_REASONS = frozenset({
    "malformed_json", "schema_violation", "quote_mismatch", "bad_response_shape", "incomplete_completion",
})


def retry_after_seconds(header: str | None) -> float:
    if not header:
        return 0
    if header.isascii() and header.isdecimal() and len(header) <= 9:
        return float(header)
    try:
        date = parsedate_to_datetime(header)
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        return max(0, (date - datetime.now(timezone.utc)).total_seconds())
    except (ValueError, TypeError, OverflowError):
        return 0


def completion_content(payload: object, *, gigachat: bool = False) -> str:
    try:
        choice = payload["choices"][0]
        if gigachat and isinstance(choice, dict):
            reason = choice.get("finish_reason")
            if reason in ("content_filter", "response_filter"):
                raise InvalidModelOutput(reason)
        content = choice["message"]["content"]
    except (KeyError, IndexError, TypeError):
        raise InvalidModelOutput("bad_response_shape") from None
    if choice.get("finish_reason") != "stop" or not isinstance(content, str):
        raise InvalidModelOutput("incomplete_completion")
    return content


def parse_signals(
    payload: object, message: ContextMessage, signal_model: type[SignalsBase] | type[ScoresOnly] = Signals,
    *, gigachat: bool = False,
) -> SignalsBase | ScoresOnly:
    content = completion_content(payload, gigachat=gigachat)
    try:
        return signal_model.model_validate_json(content, context={"message": message})
    except ValidationError as exc:
        first = exc.errors(include_url=False, include_context=False, include_input=False)[0]["type"]
        reason = {
            "json_invalid": "malformed_json", "quote_mismatch": "quote_mismatch",
        }.get(first, "schema_violation")
        raise InvalidModelOutput(reason) from None


def response_format(settings: LLMSettings, signal_model: type[SignalsBase] = Signals) -> dict:
    if settings.structured_output == "json_object":
        return {"type": "json_object"}
    # The contract already requires every property and forbids extras on both objects.
    return {
        "type": "json_schema",
        "json_schema": {"name": "signals", "strict": True, "schema": signal_model.model_json_schema()},
    }


@lru_cache(maxsize=32)
def refinement_contract(
    registry: Registry, codes: tuple[str, ...], guarded: bool,
) -> tuple[Prompts, type[SignalsBase]]:
    selected = set(codes)
    sections = [(item, fragment) for item, fragment in zip(registry.classes, registry.fragments, strict=True)
                if item.code in selected]
    classes, fragments = zip(*sections)
    subset = replace(registry, classes=classes, fragments=fragments)
    base = load_prompts(subset, prompt_injection_guard=guarded)
    return with_routing(base, guarded=guarded, refinement=True), build_signals_model(subset, track_uncertainty=True)


def warn_provider_data(settings: LLMSettings) -> None:
    if settings.provider != "mock":
        logger.warning("External model enabled: best-effort masked text sent to provider=%s model=%s",
                       settings.provider, settings.model)


class Gateway:
    def __init__(
        self, settings: LLMSettings, client: httpx.AsyncClient, registry: Registry | None = None,
    ) -> None:
        self.settings = settings
        self.client = client
        self.registry = registry or get_registry()
        self.stats = Stats()
        self.limiter = RequestLimiter(settings)
        self.prompts = load_prompts(self.registry, prompt_injection_guard=settings.prompt_injection_guard)
        self.single_prompts = single_pass_prompts(self.registry)
        self.refinement_enabled = settings.refinement_enabled and settings.provider != "mock"
        self.signal_model = RoutingSignals if self.refinement_enabled else Signals
        if self.refinement_enabled:
            self.prompts = with_routing(self.prompts, guarded=settings.prompt_injection_guard)
        self.response_format = response_format(settings, self.signal_model)

    def cooldown_remaining(self) -> float:
        return self.limiter.cooldown_remaining()

    @staticmethod
    def _retryable(exc: ProviderFailure | InvalidModelOutput) -> bool:
        if isinstance(exc, ProviderFailure):
            return exc.temporary
        return True

    def _retry_delay(self, exc: ProviderFailure | InvalidModelOutput) -> float:
        delay = self.settings.retry_delay
        if isinstance(exc, ProviderFailure):
            delay = max(delay, exc.retry_after)
        return delay

    async def _run_with_retries(
        self, attempt, *, retry_format: bool = False, format_retry_on_invalid: bool = False,
    ) -> ModelResult:
        total = CallMetrics(calls=0)
        format_retry = retry_format
        for number in range(self.settings.max_retries + 1):
            try:
                result = await attempt(format_retry)
            except (ProviderFailure, InvalidModelOutput) as exc:
                total = combine_attempt_metrics([total, exc.metrics])
                if number >= self.settings.max_retries or not self._retryable(exc):
                    exc.metrics = total
                    raise
                if (format_retry_on_invalid and isinstance(exc, InvalidModelOutput)
                        and exc.reason in FORMAT_RETRY_REASONS):
                    format_retry = True
                delay = self._retry_delay(exc)
                if delay > 0:
                    await asyncio.sleep(delay)
            else:
                total = combine_attempt_metrics([total, CallMetrics(result.usage, result.latency_ms, result.calls)])
                return ModelResult(result.signals, total.usage, total.latency_ms, total.calls)
        raise AssertionError("retry loop did not return or raise")

    async def classify(self, message: MessageWithContext, *, retry_format: bool = False) -> ModelResult:
        settings = self.settings
        if settings.provider == "mock":
            return ModelResult(Signals(
                **dict.fromkeys(self.registry.codes, 0),
                target=None, evidence=[], needs_context=False,
            ))

        if message.single_pass:
            async def attempt(_format_retry: bool) -> ModelResult:
                return await self._classify(
                    message, system=self.single_prompts.for_request(bool(message.context)), model=settings.model,
                    signal_model=RoutingSignals, format_spec=response_format(settings, RoutingSignals),
                )
            return await self._run_with_retries(attempt, format_retry_on_invalid=False)

        async def attempt(format_retry: bool) -> ModelResult:
            system = self.prompts.for_request(bool(message.context), format_retry)
            return await self._classify(message, system=system, model=settings.model,
                                        signal_model=self.signal_model, format_spec=self.response_format,
                                        retry_format=format_retry)
        return await self._run_with_retries(attempt, retry_format=retry_format, format_retry_on_invalid=True)

    async def classify_scores(self, message: MessageWithContext) -> ModelResult:
        system = scores_prompt(self.registry, self.settings.prompt_injection_guard)

        async def attempt(_format_retry: bool) -> ModelResult:
            return await self._classify(message, system=system, model=self.settings.model,
                                        signal_model=ScoresOnly, format_spec={})
        return await self._run_with_retries(attempt)

    async def refine(self, message: MessageWithContext, classes: tuple[str, ...]) -> ModelResult:
        settings = self.settings
        prompts, signal_model = refinement_contract(self.registry, classes, settings.prompt_injection_guard)

        async def attempt(_format_retry: bool) -> ModelResult:
            return await self._classify(message, system=prompts.for_request(bool(message.context)),
                                        model=self.refinement_model, signal_model=signal_model,
                                        format_spec=response_format(settings, signal_model), refinement=True)
        return await self._run_with_retries(attempt)

    @property
    def refinement_model(self) -> str:
        return self.settings.refinement_model or self.settings.model

    async def _classify(
        self, message: MessageWithContext, *, system: str, model: str, signal_model: type[SignalsBase] | type[ScoresOnly],
        format_spec: dict, retry_format: bool = False, refinement: bool = False,
    ) -> ModelResult:
        settings = self.settings
        try:
            masked, *masked_context = mask_texts([message.text, *(entry.text for entry in message.context)])
        except Exception:
            # Never fall back to sending raw text when preprocessing fails.
            raise ProviderFailure("masking_failed", temporary=False, metrics=CallMetrics(calls=0)) from None
        # This generated view may grow slightly beyond the public input limit.
        local_message = ContextMessage.model_construct(message_id="message", text=masked.text)
        data = {"message": local_message.model_dump(mode="json")}
        if message.context:
            data["context"] = [
                {"message_id": f"context-{index}", "text": entry.text}
                for index, entry in enumerate(masked_context, start=1)
            ]
        body = {
            "model": model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": json.dumps(data, ensure_ascii=False)},
            ],
            "response_format": format_spec,
        }
        if settings.provider == "gigachat":
            body.pop("response_format")  # Cloud.ru request uses the JSON instructions in the prompt.
            body.update(presence_penalty=0, provider={"sort": "price"})
        if settings.reasoning_effort is not None:
            body["reasoning_effort"] = settings.reasoning_effort
        elif settings.provider == "deepseek":
            body["thinking"] = {"type": "disabled"}
        elif model.startswith("openai/gpt-oss-"):
            body["reasoning_effort"] = "low"
        if settings.temperature is not None:
            body["temperature"] = settings.temperature
        if settings.top_p is not None:
            body["top_p"] = settings.top_p

        if settings.max_tokens is not None:
            body["max_tokens"] = settings.max_tokens

        payload, metrics = await self._complete(body, retry_format=retry_format, refinement=refinement,
                                                scores_only=signal_model is ScoresOnly)
        validating = time.monotonic()
        try:
            signals = parse_signals(payload, local_message, signal_model, gigachat=settings.provider == "gigachat")
            if isinstance(signals, ScoresOnly):
                return ModelResult(signals, metrics.usage, metrics.latency_ms, metrics.calls)
            for entry in signals.evidence:
                quote = masked.original_quote(entry.quote, message.text, max_length=300)
                if quote is None:
                    raise InvalidModelOutput("quote_mismatch")
                entry.quote = quote
                entry.source_id = message.message_id
        except InvalidModelOutput as exc:
            self.stats.invalid_output[exc.reason] += 1
            logger.warning("invalid_model_output reason=%s provider=%s model=%s attempt=%d",
                           exc.reason, settings.provider, model, 2 if retry_format or signal_model is ScoresOnly else 1)
            exc.metrics = metrics
            raise
        finally:
            timing.elapsed("validation_ms", validating)
        return ModelResult(signals, metrics.usage, metrics.latency_ms, metrics.calls)

    async def _complete(self, body: dict, *, retry_format: bool, refinement: bool, scores_only: bool = False) -> tuple[object, CallMetrics]:
        settings = self.settings
        latency_ms = None
        failure = None
        payload = None
        usage = None
        waiting = time.monotonic()
        try:
            async with asyncio.timeout(settings.timeout):
                async with self.limiter.slot() as generation:
                    timing.elapsed("limiter_ms", waiting)
                    timing.record("calls")
                    if retry_format:
                        self.stats.format_retries += 1
                    started = time.monotonic()
                    try:
                        response = await self.client.post(
                            f"{settings.base_url}/chat/completions",
                            json=body,
                            headers={"Authorization": f"Bearer {settings.key}"},
                        )
                    finally:
                        latency_ms = round((time.monotonic() - started) * 1000)
        except httpx.TimeoutException:
            failure = ProviderFailure("provider_timeout", temporary=True, timeout_source="httpx")
        except TimeoutError:
            failure = ProviderFailure("provider_timeout", temporary=True, timeout_source="deadline")
        except httpx.RequestError:
            failure = ProviderFailure("provider_connection", temporary=True)
        else:
            if response.is_success:
                try:
                    payload = response.json()
                except ValueError:
                    pass  # The response shape is invalid.
                usage = read_usage(payload, settings.provider)
            else:
                status = response.status_code
                if status == 429:
                    timing.record("throttled")
                failure = ProviderFailure(
                    f"provider_http_{status}",
                    temporary=status in (408, 429) or 500 <= status < 600,
                    retry_after=retry_after_seconds(response.headers.get("Retry-After")),
                )
        finally:
            if latency_ms is None:
                timing.elapsed("limiter_ms", waiting)
            else:
                timing.record("provider_ms", latency_ms)
                self.stats.record_call(latency_ms, usage)
                stage = ("scores_only" if scores_only else "refinement" if refinement
                         else "format_retry" if retry_format else "first")
                self.stats.economics.record(settings.provider, body["model"], stage, usage,
                                            estimate_cost(settings, usage, body["model"]))
        if latency_ms is not None:
            self.limiter.record(generation, failure.code if failure else None, failure.retry_after if failure else 0)
        metrics = CallMetrics(usage, latency_ms, 1)
        if failure is not None:
            self.stats.provider_failures[failure.code] += 1
            failure.metrics = metrics
            raise failure
        return payload, metrics
