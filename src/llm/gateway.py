import asyncio
import json
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import httpx

from contracts.models import MessageWithContext, Signals
from registry import Registry, get_registry

from .config import LLMSettings
from .prompts import load_prompts


class ProviderFailure(Exception):
    def __init__(self, code: str, *, temporary: bool, retry_after: float = 0) -> None:
        super().__init__(code)
        self.code = code
        self.temporary = temporary
        self.retry_after = retry_after


class InvalidModelOutput(Exception):
    pass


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


class Gateway:
    def __init__(
        self, settings: LLMSettings, client: httpx.AsyncClient, registry: Registry | None = None,
    ) -> None:
        self.settings = settings
        self.client = client
        self.registry = registry or get_registry()
        self.prompts = load_prompts(self.registry)

    async def classify(self, message: MessageWithContext, *, retry_format: bool = False) -> Signals:
        settings = self.settings
        if settings.provider == "mock":
            return Signals(
                **dict.fromkeys(self.registry.codes, 0),
                target=None, evidence=[], needs_context=False,
            )

        has_context = bool(message.context)
        system = self.prompts.for_request(has_context, retry_format)
        data = {"message": {"message_id": message.message_id, "text": message.text}}
        if has_context:
            data["context"] = [entry.model_dump(mode="json") for entry in message.context]
        body = {
            "model": settings.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": json.dumps(data, ensure_ascii=False)},
            ],
            "response_format": {"type": "json_object"},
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

        try:
            async with asyncio.timeout(settings.timeout):
                response = await self.client.post(
                    f"{settings.base_url}/chat/completions",
                    json=body,
                    headers={"Authorization": f"Bearer {settings.key}"},
                )
        except (TimeoutError, httpx.TimeoutException) as exc:
            raise ProviderFailure("provider_timeout", temporary=True) from exc
        except httpx.RequestError as exc:
            raise ProviderFailure("provider_connection", temporary=True) from exc

        if not response.is_success:
            status = response.status_code
            raise ProviderFailure(
                f"provider_http_{status}",
                temporary=status in (408, 429) or 500 <= status < 600,
                retry_after=retry_after_seconds(response.headers.get("Retry-After")),
            )

        try:
            choice = response.json()["choices"][0]
            content = choice["message"]["content"]
            if choice["finish_reason"] != "stop" or not isinstance(content, str):
                raise ValueError("completion has no complete text")
            signals = Signals.model_validate_json(content)
            signals.verify_quotes(message)
            return signals
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise InvalidModelOutput from exc
