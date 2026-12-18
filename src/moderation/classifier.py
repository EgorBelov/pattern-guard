import logging
from uuid import UUID

from cache.keys import signals_cache_key
from cache.memo import SignalMemo
from contracts.models import (
    CASCADE_VERDICT_SCHEMA_VERSION, VERDICT_SCHEMA_VERSION, LocalVerdict, MessageWithContext,
    Signals, SignalsBase, Verdict,
)
from llm.gateway import Gateway, InvalidModelOutput, ProviderFailure
from llm.usage import CallMetrics, combine_metrics, estimate_cost
from moderation.attention import decide
from moderation.level_zero import match_local_rules
from moderation.profile import LoadedProfile, ProfileStore, UnknownProfile
from moderation.refinement import refine_signals, refinement_classes
from utils.prompt_injection import looks_like_prompt_injection


# Inherit Uvicorn’s configured INFO handler when running the HTTP service.
logger = logging.getLogger("uvicorn.error.pattern_guard.classifier")


async def classify_message(
    gateway: Gateway, message: MessageWithContext, profiles: ProfileStore, *,
    job_id: UUID | None = None, memo: SignalMemo | None = None, pinned: LoadedProfile | None = None,
) -> Verdict | LocalVerdict:
    calls: list[CallMetrics] = []
    settings = gateway.settings
    cache_hit = None

    async def fetch() -> SignalsBase:
        try:
            return await call_model(retry_format=False)
        except InvalidModelOutput:
            return await call_model(retry_format=True)

    async def call_model(*, retry_format: bool) -> SignalsBase:
        try:
            result = await (gateway.classify(message, retry_format=True) if retry_format else gateway.classify(message))
        except (InvalidModelOutput, ProviderFailure) as exc:
            calls.append(exc.metrics)
            raise
        calls.append(CallMetrics(result.usage, result.latency_ms))
        return result.signals

    try:
        if message.profile_ref and pinned is None:
            raise UnknownProfile(message.profile_id)
        profile = pinned or profiles.resolve(message.profile_id)
        gateway.stats.economics.classifications += 1
        metadata = dict(
            profile_id=profile.id, profile_digest=profile.digest,
            registry_version=gateway.registry.version, registry_digest=gateway.registry.digest,
        )
        matched_rules = match_local_rules(message.text, profile.profile)
        if matched_rules:
            gateway.stats.level_zero_reviews += 1
            return LocalVerdict(matched_rules=matched_rules, **metadata)

        if memo is not None and memo.store is not None and settings.provider != "mock":
            cache_hit = False
            try:
                first, cache_hit = await memo.get_or_compute(
                    signals_cache_key(message, gateway), message, fetch, signal_model=gateway.signal_model,
                )
            finally:
                gateway.stats.cache["hits" if cache_hit else "misses"] += 1
        else:
            first = await fetch()
        possible_prompt_injection = settings.prompt_injection_guard and any(
            looks_like_prompt_injection(entry.text) for entry in (message, *message.context)
        )
        classes = refinement_classes(gateway, message, first, possible_prompt_injection=possible_prompt_injection)
        signals = (
            Signals.model_validate(first.model_dump(exclude={"uncertain_signals"}))
            if gateway.refinement_enabled else first
        )
        refinement = None
        if classes:
            signals, refinement, refinement_metrics = await refine_signals(gateway, message, signals, classes)
            if refinement.model_calls:
                calls.append(refinement_metrics)
        metrics = combine_metrics(calls)
        # Price each HTTP attempt separately: cache usage may be missing on just one response.
        prices = [
            estimate_cost(settings, call.usage, refinement.model
                          if refinement and refinement.model_calls and i == len(calls) - 1 else settings.model)
            for i, call in enumerate(calls)
        ]
        cost = sum(prices) if prices and None not in prices else None
        decision = decide(
            signals, message.text, profile, context_expected=message.context_expected, registry=gateway.registry,
            possible_prompt_injection=possible_prompt_injection,
            unresolved_refinement=bool(refinement and refinement.status != "resolved"),
        )
        return Verdict(
            signals=signals,
            recommendation=decision.recommendation,
            reason=decision.reason,
            matched_signals=decision.matched_signals,
            matched_stop_words=decision.matched_stop_words,
            provider=settings.provider,
            model=settings.model,
            schema_version=CASCADE_VERDICT_SCHEMA_VERSION if gateway.refinement_enabled else VERDICT_SCHEMA_VERSION,
            prompt_version=gateway.prompts.version,
            usage=metrics.usage,
            latency_ms=metrics.latency_ms,
            model_calls=len(calls),
            estimated_cost_usd=cost,
            cache_hit=cache_hit,
            refinement=refinement,
            **metadata,
        )
    finally:
        metrics = combine_metrics(calls)
        logger.info(
            "job=%s provider=%s model=%s latency_ms=%s prompt_tokens=%s completion_tokens=%s calls=%d cache=%s",
            job_id or "direct", settings.provider, settings.model, metrics.latency_ms,
            getattr(metrics.usage, "prompt_tokens", None), getattr(metrics.usage, "completion_tokens", None),
            len(calls), "off" if cache_hit is None else "hit" if cache_hit else "miss",
        )
