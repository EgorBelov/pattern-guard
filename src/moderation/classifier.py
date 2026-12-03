import logging
from uuid import UUID

from cache.keys import signals_cache_key
from cache.memo import SignalMemo
from contracts.models import MessageWithContext, Signals, Verdict
from llm.gateway import Gateway, InvalidModelOutput, ProviderFailure
from llm.usage import CallMetrics, combine_metrics, estimate_cost
from moderation.attention import decide
from moderation.profile import ProfileStore
from utils.prompt_injection import looks_like_prompt_injection


# Inherit Uvicorn’s configured INFO handler when running the HTTP service.
logger = logging.getLogger("uvicorn.error.pattern_guard.classifier")


async def classify_message(
    gateway: Gateway, message: MessageWithContext, profiles: ProfileStore, *,
    job_id: UUID | None = None, memo: SignalMemo | None = None,
) -> Verdict:
    calls: list[CallMetrics] = []
    settings = gateway.settings
    cache_hit = None

    async def fetch() -> Signals:
        try:
            return await call_model(retry_format=False)
        except InvalidModelOutput:
            return await call_model(retry_format=True)

    async def call_model(*, retry_format: bool) -> Signals:
        try:
            result = await (gateway.classify(message, retry_format=True) if retry_format else gateway.classify(message))
        except (InvalidModelOutput, ProviderFailure) as exc:
            calls.append(exc.metrics)
            raise
        calls.append(CallMetrics(result.usage, result.latency_ms))
        return result.signals

    try:
        profile = profiles.resolve(message.profile_id)
        if memo is not None and memo.store is not None and settings.provider != "mock":
            cache_hit = False
            try:
                signals, cache_hit = await memo.get_or_compute(signals_cache_key(message, gateway), message, fetch)
            finally:
                gateway.stats.cache["hits" if cache_hit else "misses"] += 1
        else:
            signals = await fetch()
        metrics = combine_metrics(calls)
        possible_prompt_injection = settings.prompt_injection_guard and any(
            looks_like_prompt_injection(entry.text) for entry in (message, *message.context)
        )
        decision = decide(
            signals, message.text, profile, context_expected=message.context_expected, registry=gateway.registry,
            possible_prompt_injection=possible_prompt_injection,
        )
        return Verdict(
            signals=signals,
            recommendation=decision.recommendation,
            reason=decision.reason,
            matched_signals=decision.matched_signals,
            matched_stop_words=decision.matched_stop_words,
            profile_id=profile.id,
            profile_digest=profile.digest,
            provider=settings.provider,
            model=settings.model,
            prompt_version=gateway.prompts.version,
            registry_version=gateway.registry.version,
            registry_digest=gateway.registry.digest,
            usage=metrics.usage,
            latency_ms=metrics.latency_ms,
            model_calls=len(calls),
            estimated_cost_usd=estimate_cost(settings, metrics.usage),
            cache_hit=cache_hit,
        )
    finally:
        metrics = combine_metrics(calls)
        logger.info(
            "job=%s provider=%s model=%s latency_ms=%s prompt_tokens=%s completion_tokens=%s calls=%d cache=%s",
            job_id or "direct", settings.provider, settings.model, metrics.latency_ms,
            getattr(metrics.usage, "prompt_tokens", None), getattr(metrics.usage, "completion_tokens", None),
            len(calls), "off" if cache_hit is None else "hit" if cache_hit else "miss",
        )
