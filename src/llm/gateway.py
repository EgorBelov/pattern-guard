import asyncio
import json
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import httpx
from pydantic import ValidationError

from contracts.models import ContextMessage, MessageWithContext, Signals, Usage
from observability.stats import Stats
from registry import Registry, get_registry
from utils.masking import mask_texts

from .config import LLMSettings
from .prompts import load_prompts
from .usage import CallMetrics, read_usage


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ModelResult:
    signals: Signals
    usage: Usage | None = None
    latency_ms: int | None = None


class ProviderFailure(Exception):
    def __init__(
        self, code: str, *, temporary: bool, retry_after: float = 0, metrics: CallMetrics = CallMetrics(),
    ) -> None:
        super().__init__(code)
        self.code = code
        self.temporary = temporary
        self.retry_after = retry_after
        self.metrics = metrics


class InvalidModelOutput(Exception):
    def __init__(self, reason: str = "bad_response_shape", metrics: CallMetrics = CallMetrics()) -> None:
        super().__init__(reason)
        self.reason = reason
        self.metrics = metrics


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


def completion_content(payload: object) -> str:
    try:
        choice = payload["choices"][0]
        content = choice["message"]["content"]
    except (KeyError, IndexError, TypeError):
        raise InvalidModelOutput("bad_response_shape") from None
    if choice.get("finish_reason") != "stop" or not isinstance(content, str):
        raise InvalidModelOutput("incomplete_completion")
    return content


def parse_signals(payload: object, message: ContextMessage) -> Signals:
    content = completion_content(payload)
    try:
        return Signals.model_validate_json(content, context={"message": message})
    except ValidationError as exc:
        first = exc.errors(include_url=False, include_context=False, include_input=False)[0]["type"]
        reason = {
            "json_invalid": "malformed_json", "quote_mismatch": "quote_mismatch",
        }.get(first, "schema_violation")
        raise InvalidModelOutput(reason) from None


def response_format(settings: LLMSettings) -> dict:
    if settings.structured_output == "json_object":
        return {"type": "json_object"}
    # The contract already requires every property and forbids extras on both objects.
    return {
        "type": "json_schema",
        "json_schema": {"name": "signals", "strict": True, "schema": Signals.model_json_schema()},
    }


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
        self.semaphore = asyncio.Semaphore(settings.max_concurrency)
        self.cooldown_until = 0.0
        self.prompts = load_prompts(self.registry, prompt_injection_guard=settings.prompt_injection_guard)
        self.response_format = response_format(settings)

    def cooldown_remaining(self) -> float:
        return max(0.0, self.cooldown_until - time.monotonic())

    async def classify(self, message: MessageWithContext, *, retry_format: bool = False) -> ModelResult:
        settings = self.settings
        if settings.provider == "mock":
            return ModelResult(Signals(
                **dict.fromkeys(self.registry.codes, 0),
                target=None, evidence=[], needs_context=False,
            ))

        has_context = bool(message.context)
        system = self.prompts.for_request(has_context, retry_format)
        try:
            masked, *masked_context = mask_texts([message.text, *(entry.text for entry in message.context)])
        except Exception:
            # Never fall back to sending raw text when preprocessing fails.
            raise ProviderFailure("masking_failed", temporary=False) from None
        # This generated view may grow slightly beyond the public input limit.
        local_message = ContextMessage.model_construct(message_id="message", text=masked.text)
        data = {"message": local_message.model_dump(mode="json")}
        if has_context:
            data["context"] = [
                {"message_id": f"context-{index}", "text": entry.text}
                for index, entry in enumerate(masked_context, start=1)
            ]
        body = {
            "model": settings.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": json.dumps(data, ensure_ascii=False)},
            ],
            "response_format": self.response_format,
        }
        if settings.reasoning_effort is not None:
            body["reasoning_effort"] = settings.reasoning_effort
        elif settings.provider == "deepseek":
            body["thinking"] = {"type": "disabled"}
        elif settings.model.startswith("openai/gpt-oss-"):
            body["reasoning_effort"] = "low"
        if settings.temperature is not None:
            body["temperature"] = settings.temperature
        if settings.top_p is not None:
            body["top_p"] = settings.top_p

        if settings.max_tokens is not None:
            body["max_tokens"] = settings.max_tokens

        payload, metrics = await self._complete(body, retry_format=retry_format)
        try:
            signals = parse_signals(payload, local_message)
            for entry in signals.evidence:
                quote = masked.original_quote(entry.quote, message.text, max_length=300)
                if quote is None:
                    raise InvalidModelOutput("quote_mismatch")
                entry.quote = quote
                entry.source_id = message.message_id
        except InvalidModelOutput as exc:
            self.stats.invalid_output[exc.reason] += 1
            logger.warning("invalid_model_output reason=%s provider=%s model=%s attempt=%d",
                           exc.reason, settings.provider, settings.model, 2 if retry_format else 1)
            exc.metrics = metrics
            raise
        return ModelResult(signals, metrics.usage, metrics.latency_ms)

    async def _complete(self, body: dict, *, retry_format: bool) -> tuple[object, CallMetrics]:
        settings = self.settings
        latency_ms = None
        failure = None
        payload = None
        usage = None
        try:
            async with asyncio.timeout(settings.timeout):
                async with self.semaphore:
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
        except (TimeoutError, httpx.TimeoutException):
            failure = ProviderFailure("provider_timeout", temporary=True)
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
                failure = ProviderFailure(
                    f"provider_http_{status}",
                    temporary=status in (408, 429) or 500 <= status < 600,
                    retry_after=retry_after_seconds(response.headers.get("Retry-After")),
                )
                if status == 429 and failure.retry_after > 0:
                    self.cooldown_until = max(self.cooldown_until, time.monotonic() + failure.retry_after)
        finally:
            if latency_ms is not None:
                self.stats.record_call(latency_ms, usage)
        metrics = CallMetrics(usage, latency_ms)
        if failure is not None:
            self.stats.provider_failures[failure.code] += 1
            failure.metrics = metrics
            raise failure
        return payload, metrics
