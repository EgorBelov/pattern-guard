from dataclasses import dataclass

from contracts.models import Usage

from .config import LLMSettings


@dataclass(frozen=True)
class CallMetrics:
    usage: Usage | None = None
    latency_ms: int | None = None
    calls: int = 1
    cost: float | None = None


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
    # Retries may have no usage on failed attempts; retain the known usage of
    # successful or partially accounted attempts instead of discarding it.
    def total(values: list[int | None]) -> int | None:
        known = [value for value in values if value is not None]
        return sum(known) if known else None

    tokens = {
        name: total([getattr(call.usage, name, None) for call in calls])
        for name in Usage.model_fields
    }
    usage = Usage(**tokens) if any(value is not None for value in tokens.values()) else None
    # Partial usage is useful, but a total price requires every HTTP attempt.
    prices = [call.cost for call in calls if call.calls]
    cost = sum(prices) if prices and None not in prices else None
    return CallMetrics(usage, total([call.latency_ms for call in calls]), sum(call.calls for call in calls), cost)


def estimate_cost(settings: LLMSettings, usage: Usage | None, model: str | None = None) -> float | None:
    if model is not None and model != settings.model:
        prices = settings.refinement_price_input, settings.refinement_price_output
        cached_price = settings.refinement_price_cached_input
    else:
        prices = settings.price_input, settings.price_output
        cached_price = settings.price_cached_input
    if usage is None or None in prices or usage.prompt_tokens is None or usage.completion_tokens is None:
        return None
    cached = usage.cached_prompt_tokens or 0
    if cached > usage.prompt_tokens:
        # Some responses report cached tokens separately from prompt_tokens.
        # The inclusive-input pricing formula cannot be applied safely.
        return None
    input_price, output_price = prices
    if cached_price is None:
        cached_price = input_price
    return (
        (usage.prompt_tokens - cached) / 1_000_000 * input_price
        + cached / 1_000_000 * cached_price
        + usage.completion_tokens / 1_000_000 * output_price
    )
