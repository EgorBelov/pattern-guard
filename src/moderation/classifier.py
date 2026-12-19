import logging
from uuid import UUID

from cache.keys import signals_cache_key
from cache.memo import SignalMemo
from contracts.models import (
    CASCADE_VERDICT_SCHEMA_VERSION, VERDICT_SCHEMA_VERSION, LocalVerdict, MessageWithContext,
    FilteredVerdict, ScoresOnly, ScoresVerdict, Signals, SignalsBase, Verdict,
)
from llm.gateway import Gateway, InvalidModelOutput, ProviderFailure
from llm.prompts import GUARDED_SCORES_PROMPT_VERSION, SCORES_PROMPT_VERSION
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
) -> Verdict | LocalVerdict | ScoresVerdict | FilteredVerdict:
    calls: list[CallMetrics] = []
    settings = gateway.settings
    cache_hit = None
    single = False
    requires_actions = False
    prompts = gateway.prompts
    gateway_message = message

    async def fetch() -> SignalsBase | ScoresOnly:
        if single:
            return await call_model()
        for retry_format in (False, True):
            try:
                return await call_model(retry_format=retry_format)
            except InvalidModelOutput as exc:
                if exc.reason == "response_filter":
                    break
                if exc.reason == "content_filter" or retry_format:
                    raise
        # Only one scores-only attempt, even if it is filtered or malformed.
        try:
            return await call_model(scores_only=True)
        except (InvalidModelOutput, ProviderFailure) as exc:
            if isinstance(exc, InvalidModelOutput) and exc.reason == "content_filter":
                raise
            raise InvalidModelOutput("response_filter") from exc

    async def call_model(*, retry_format=False, scores_only=False) -> SignalsBase | ScoresOnly:
        try:
            if scores_only:
                result = await gateway.classify_scores(gateway_message)
            elif retry_format:
                result = await gateway.classify(gateway_message, retry_format=True)
            else:
                result = await gateway.classify(gateway_message)
        except (InvalidModelOutput, ProviderFailure) as exc:
            calls.append(exc.metrics)
            raise
        calls.append(CallMetrics(result.usage, result.latency_ms))
        return result.signals

    try:
        if message.profile_ref and pinned is None:
            raise UnknownProfile(message.profile_id)
        profile = pinned or profiles.resolve(message.profile_id)
        requires_actions = profile.profile.actions is not None
        # Action profiles use the guarded one-pass prompt for real providers:
        # one call, no refinement and a model self-confidence for the action.
        # The mock provider never claims model confidence.
        single = (message.single_pass or requires_actions) and settings.provider != "mock"
        prompts = gateway.single_prompts if single else gateway.prompts
        if single and not message.single_pass:
            gateway_message = message.model_copy(update={"single_pass": True})
        gateway.stats.economics.classifications += 1
        metadata = dict(
            profile_id=profile.id, profile_digest=profile.digest,
            registry_version=gateway.registry.version, registry_digest=gateway.registry.digest,
        )
        matched_rules = match_local_rules(message.text, profile.profile)
        if matched_rules:
            gateway.stats.level_zero_reviews += 1
            return LocalVerdict(
                matched_rules=matched_rules,
                action="review" if requires_actions else None,
                **metadata,
            )

        if not single and memo is not None and memo.store is not None and settings.provider != "mock":
            cache_hit = False
            try:
                first, cache_hit = await memo.get_or_compute(
                    signals_cache_key(gateway_message, gateway), gateway_message, fetch,
                    signal_model=gateway.signal_model,
                )
            finally:
                gateway.stats.cache["hits" if cache_hit else "misses"] += 1
        else:
            first = await fetch()
        uncertain = single and bool(getattr(first, "uncertain_signals", False))
        possible_prompt_injection = (single or settings.prompt_injection_guard) and any(
            looks_like_prompt_injection(entry.text) for entry in (message, *message.context)
        )
        short = isinstance(first, ScoresOnly)
        classes = () if short or single else refinement_classes(
            gateway, gateway_message, first, possible_prompt_injection=possible_prompt_injection,
        )
        signals = (
            Signals.model_validate(first.model_dump(exclude={"uncertain_signals"}))
            if (gateway.refinement_enabled or single) and not short else first
        )
        refinement = None
        if classes:
            signals, refinement, refinement_metrics = await refine_signals(gateway, gateway_message, signals, classes)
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
            signals, message.text, profile, context_expected=single or message.context_expected, registry=gateway.registry,
            possible_prompt_injection=possible_prompt_injection,
            uncertain=uncertain,
            unresolved_refinement=bool(refinement and refinement.status != "resolved"),
            confidence_known=single,
        )
        verdict_type = ScoresVerdict if short else Verdict
        version = GUARDED_SCORES_PROMPT_VERSION if settings.prompt_injection_guard else SCORES_PROMPT_VERSION
        schema = CASCADE_VERDICT_SCHEMA_VERSION if gateway.refinement_enabled and not single else VERDICT_SCHEMA_VERSION
        return verdict_type(
            signals=signals,
            recommendation=decision.recommendation,
            action=decision.action,
            reason=decision.reason,
            matched_signals=decision.matched_signals,
            matched_stop_words=decision.matched_stop_words,
            provider=settings.provider,
            model=settings.model,
            schema_version="9" if short else schema,
            prompt_version=version if short else prompts.version,
            confidence=("uncertain" if uncertain else "certain") if single else None,
            usage=metrics.usage,
            latency_ms=metrics.latency_ms,
            model_calls=len(calls),
            estimated_cost_usd=cost,
            cache_hit=cache_hit,
            refinement=refinement,
            **metadata,
        )
    except InvalidModelOutput as exc:
        if exc.reason not in ("content_filter", "response_filter"):
            raise
        metrics = combine_metrics(calls)
        prices = [estimate_cost(settings, call.usage, settings.model) for call in calls]
        return FilteredVerdict(
            action="review" if requires_actions else None,
            reason=exc.reason, model=settings.model, prompt_version=prompts.version,
            usage=metrics.usage, latency_ms=metrics.latency_ms, model_calls=len(calls),
            estimated_cost_usd=sum(prices) if prices and None not in prices else None,
            cache_hit=cache_hit, **metadata,
        )
    finally:
        metrics = combine_metrics(calls)
        logger.info(
            "job=%s provider=%s model=%s latency_ms=%s prompt_tokens=%s completion_tokens=%s calls=%d cache=%s",
            job_id or "direct", settings.provider, settings.model, metrics.latency_ms,
            getattr(metrics.usage, "prompt_tokens", None), getattr(metrics.usage, "completion_tokens", None),
            len(calls), "off" if cache_hit is None else "hit" if cache_hit else "miss",
        )
