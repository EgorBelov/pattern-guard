from dataclasses import dataclass

from contracts.models import Usage

from .config import LLMSettings


@dataclass(frozen=True)
class CallMetrics:
    usage: Usage | None = None
    latency_ms: int | None = None


def read_usage(payload: object, provider: str) -> Usage | None:
    usage = payload.get("usage") if isinstance(payload, dict) else None
    if not isinstance(usage, dict):
        return None
    details = usage.get("prompt_tokens_details")
    cached = details.get("cached_tokens") if isinstance(details, dict) else None
    if provider == "deepseek" and cached is None:
        cached = usage.get("prompt_cache_hit_tokens")
    values = {name: usage.get(name) for name in Usage.model_fields}
    values["cached_prompt_tokens"] = cached
    known = {name: value for name, value in values.items() if type(value) is int and value >= 0}
    return Usage(**known) if known else None


def combine_metrics(calls: list[CallMetrics]) -> CallMetrics:
    # A missing value on either attempt makes the total unknowable.
    def total(values: list[int | None]) -> int | None:
        return sum(values) if values and all(value is not None for value in values) else None

    tokens = {
        name: total([getattr(call.usage, name, None) for call in calls])
        for name in Usage.model_fields
    }
    usage = Usage(**tokens) if any(value is not None for value in tokens.values()) else None
    return CallMetrics(usage, total([call.latency_ms for call in calls]))


def estimate_cost(settings: LLMSettings, usage: Usage | None) -> float | None:
    prices = settings.price_input, settings.price_output
    if usage is None or None in prices or usage.prompt_tokens is None or usage.completion_tokens is None:
        return None
    cached = min(usage.cached_prompt_tokens or 0, usage.prompt_tokens)
    cached_price = settings.price_cached_input if settings.price_cached_input is not None else settings.price_input
    return (
        (usage.prompt_tokens - cached) / 1_000_000 * settings.price_input
        + cached / 1_000_000 * cached_price
        + usage.completion_tokens / 1_000_000 * settings.price_output
    )
