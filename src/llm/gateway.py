import asyncio
import logging
import time
from dataclasses import dataclass
from collections import OrderedDict
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from functools import lru_cache
from typing import Literal

import httpx

from contracts.models import (
    ContextMessage,
    MessageWithContext,
    REGISTRY,
    RoutingSignals,
    ScoreFields,
    build_scores_model,
    ScoresOnly,
    Signals,
    SignalsBase,
    Usage,
    build_signals_model,
)
from observability import timing
from observability.stats import Stats
from registry import Registry, get_registry
from utils.masking import mask_texts

from .config import LLMSettings
from .limiter import RequestLimiter
from .prompts import Prompts, load_prompts
from .request import completion_body, response_format
from .response import InvalidModelOutput, parse_signals
from .usage import CallMetrics, combine_metrics, estimate_cost, read_usage

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ModelResult:
    signals: SignalsBase | ScoreFields
    usage: Usage | None = None
    latency_ms: int | None = None
    calls: int = 1
    cost: float | None = None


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


@lru_cache(maxsize=32)
def refinement_contract(
    registry: Registry, codes: tuple[str, ...], guarded: bool,
) -> tuple[Prompts, type[SignalsBase]]:
    subset = registry.select(codes)
    prompts = load_prompts(subset, prompt_injection_guard=guarded, mode='refinement')
    return prompts, build_signals_model(subset, track_uncertainty=True)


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
        self.refinement_enabled = settings.refinement_enabled and settings.provider != "mock"
        self.prompts = load_prompts(self.registry, prompt_injection_guard=settings.prompt_injection_guard,
                                    mode='routing' if self.refinement_enabled else 'standard')
        self.single_prompts = load_prompts(self.registry, mode='single-pass')
        self.scores_prompts = load_prompts(self.registry, prompt_injection_guard=settings.prompt_injection_guard,
                                           mode='scores')
        self._variants = OrderedDict()
        same_contract = self.registry.codes == REGISTRY.codes
        self.full_model = Signals if same_contract else build_signals_model(self.registry)
        self.routing_model = (RoutingSignals if same_contract
                              else build_signals_model(self.registry, track_uncertainty=True))
        self.scores_model = ScoresOnly if same_contract else build_scores_model(self.registry)
        self.signal_model = self.routing_model if self.refinement_enabled else self.full_model
        self.response_format = response_format(settings, self.signal_model)

    def for_registry(self, registry: Registry) -> "Gateway":
        if registry == self.registry:
            return self
        key = (registry.digest, registry.codes)
        if key in self._variants:
            self._variants.move_to_end(key)
            return self._variants[key]
        gateway = Gateway(self.settings, self.client, registry)
        gateway.stats, gateway.limiter = self.stats, self.limiter
        self._variants[key] = gateway
        if len(self._variants) > 32:
            self._variants.popitem(last=False)
        return gateway

    def prompts_for(self, single_pass: bool) -> Prompts:
        return self.single_prompts if single_pass else self.prompts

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
                total = combine_metrics([total, exc.metrics])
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
                total = combine_metrics([total, CallMetrics(result.usage, result.latency_ms, result.calls, result.cost)])
                return ModelResult(result.signals, total.usage, total.latency_ms, total.calls, total.cost)
        raise AssertionError("retry loop did not return or raise")

    async def classify(self, message: MessageWithContext, *, retry_format: bool = False) -> ModelResult:
        settings = self.settings
        if settings.provider == "mock":
            return ModelResult(self.full_model(
                **dict.fromkeys(self.registry.codes, 0),
                target=None, evidence=[], needs_context=False,
            ))

        single = message.single_pass
        prompts = self.prompts_for(single)
        signal_model = self.routing_model if single else self.signal_model
        format_spec = response_format(settings, signal_model) if single else self.response_format

        async def attempt(format_retry: bool) -> ModelResult:
            system = prompts.for_request(bool(message.context), format_retry)
            return await self._classify(message, system=system, model=settings.model,
                                        signal_model=signal_model, format_spec=format_spec,
                                        retry_format=format_retry)
        return await self._run_with_retries(attempt, retry_format=retry_format and not single,
                                            format_retry_on_invalid=not single)

    async def classify_scores(self, message: MessageWithContext) -> ModelResult:
        system = self.scores_prompts.system(bool(message.context))

        async def attempt(_format_retry: bool) -> ModelResult:
            return await self._classify(message, system=system, model=self.settings.model,
                                        signal_model=self.scores_model, format_spec=None)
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
        self, message: MessageWithContext, *, system: str, model: str, signal_model: type[SignalsBase] | type[ScoreFields],
        format_spec: dict | None, retry_format: bool = False, refinement: bool = False,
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
        body = completion_body(settings, model, system, data, format_spec)
        payload, metrics = await self._complete(body, retry_format=retry_format, refinement=refinement,
                                                scores_only=signal_model is self.scores_model)
        validating = time.monotonic()
        try:
            signals = parse_signals(payload, local_message, signal_model, gigachat=settings.provider == "gigachat")
            if isinstance(signals, ScoreFields):
                return ModelResult(signals, metrics.usage, metrics.latency_ms, metrics.calls, metrics.cost)
            for entry in signals.evidence:
                quote = masked.original_quote(entry.quote, message.text, max_length=300)
                if quote is None:
                    raise InvalidModelOutput("quote_mismatch")
                entry.quote = quote
                entry.source_id = message.message_id
        except InvalidModelOutput as exc:
            self.stats.invalid_output[exc.reason] += 1
            logger.warning("invalid_model_output reason=%s provider=%s model=%s attempt=%d",
                           exc.reason, settings.provider, model, 2 if retry_format or signal_model is self.scores_model else 1)
            exc.metrics = metrics
            raise
        finally:
            timing.elapsed("validation_ms", validating)
        return ModelResult(signals, metrics.usage, metrics.latency_ms, metrics.calls, metrics.cost)

    async def _complete(self, body: dict, *, retry_format: bool, refinement: bool, scores_only: bool = False) -> tuple[object, CallMetrics]:
        settings = self.settings
        latency_ms = None
        cost = None
        failure = None
        payload = None
        usage = None
        waiting = time.monotonic()
        try:
            async with asyncio.timeout(settings.timeout) as deadline:
                async with self.limiter.slot() as generation:
                    timing.elapsed("limiter_ms", waiting)
                    timeout = self.client.timeout
                    if settings.connect_timeout is not None:
                        # Keep the existing slot deadline; reserve extra time only once a slot is held.
                        deadline.reschedule(deadline.when() + settings.connect_timeout)
                        timeout = httpx.Timeout(settings.timeout, connect=settings.connect_timeout)
                    timing.record("calls")
                    if retry_format:
                        self.stats.format_retries += 1
                    started = time.monotonic()
                    try:
                        response = await self.client.post(
                            f"{settings.base_url}/chat/completions",
                            json=body, timeout=timeout,
                            headers={"Authorization": f"Bearer {settings.key}"},
                        )
                    finally:
                        latency_ms = round((time.monotonic() - started) * 1000)
        except httpx.ConnectTimeout:
            failure = ProviderFailure("provider_connect_timeout", temporary=True)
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
                cost = estimate_cost(settings, usage, body["model"])
                self.stats.economics.record(settings.provider, body["model"], stage, usage, cost)
        if latency_ms is not None:
            self.limiter.record(generation, failure.code if failure else None, failure.retry_after if failure else 0)
        metrics = CallMetrics(usage, latency_ms, int(latency_ms is not None), cost)
        if failure is not None:
            self.stats.provider_failures[failure.code] += 1
            failure.metrics = metrics
            raise failure
        return payload, metrics
