import logging
from uuid import UUID

from cache.keys import signals_cache_key
from cache.memo import SignalMemo
from contracts.models import (
    CASCADE_VERDICT_SCHEMA_VERSION, VERDICT_SCHEMA_VERSION, LocalVerdict, MessageWithContext,
    ARCHIVED, REGISTRY, FilteredVerdict, PartialSignals, PartialVerdict, PartialScoresVerdict, ScoreFields, ScoresVerdict, SignalsBase, Verdict,
)
from llm.gateway import Gateway, InvalidModelOutput, ProviderFailure
from llm.usage import CallMetrics, combine_metrics
from moderation.attention import decide
from moderation.level_zero import match_local_rules
from moderation.profile import LoadedProfile, ProfileStore, UnknownProfile, active_codes
from moderation.refinement import refine_signals, refinement_classes
from utils.prompt_injection import looks_like_prompt_injection


# Inherit Uvicorn’s configured INFO handler when running the HTTP service.
logger = logging.getLogger("uvicorn.error.pattern_guard.classifier")


async def classify_message(
    gateway: Gateway, message: MessageWithContext, profiles: ProfileStore, *,
    all_classes: bool = False, job_id: UUID | None = None, memo: SignalMemo | None = None, pinned: LoadedProfile | None = None,
) -> Verdict | LocalVerdict | ScoresVerdict | FilteredVerdict:
    calls: list[CallMetrics] = []
    settings = gateway.settings
    cache_hit = None
    single = False
    requires_actions = False
    gateway_message = message

    async def fetch() -> SignalsBase | ScoreFields:
        if single:
            return await call_model()
        try:
            return await call_model()
        except InvalidModelOutput as exc:
            if exc.reason != "response_filter":
                raise
        # The gateway already retried the primary request; now try one
        # scores-only fallback for a response_filter result.
        try:
            return await call_model(scores_only=True)
        except (InvalidModelOutput, ProviderFailure) as exc:
            if isinstance(exc, InvalidModelOutput) and exc.reason == "content_filter":
                raise
            raise InvalidModelOutput("response_filter") from exc

    async def call_model(*, scores_only=False) -> SignalsBase | ScoreFields:
        try:
            if scores_only:
                result = await gateway.classify_scores(gateway_message)
            else:
                result = await gateway.classify(gateway_message)
        except (InvalidModelOutput, ProviderFailure) as exc:
            calls.append(exc.metrics)
            raise
        calls.append(CallMetrics(result.usage, result.latency_ms, result.calls, result.cost))
        return result.signals

    try:
        if message.profile_ref and pinned is None:
            raise UnknownProfile(message.profile_id)
        profile = pinned or profiles.resolve(message.profile_id)
        registry = profile.registry or gateway.registry
        requires_actions = profile.profile.actions is not None
        # Action profiles use the guarded one-pass prompt for real providers:
        # no refinement and a model self-confidence for the action.
        # The mock provider never claims model confidence.
        single = (message.single_pass or requires_actions) and settings.provider != "mock"
        if single and not message.single_pass:
            gateway_message = message.model_copy(update={"single_pass": True})
        gateway.stats.economics.classifications += 1
        metadata = dict(
            profile_id=profile.id, profile_digest=profile.digest,
            registry_version=registry.version, registry_digest=registry.digest,
        )
        matched_rules = match_local_rules(message.text, profile.profile)
        if matched_rules:
            gateway.stats.level_zero_reviews += 1
            return LocalVerdict(
                matched_rules=matched_rules,
                action="review" if requires_actions else None,
                **metadata,
            )

        possible_prompt_injection = (single or settings.prompt_injection_guard) and any(
            looks_like_prompt_injection(entry.text) for entry in (message, *message.context)
        )
        codes = registry.codes if all_classes else active_codes(profile.profile, registry)
        if not codes:
            signals = dict.fromkeys(REGISTRY.codes)
            signals.update(target=None, evidence=[], needs_context=False)
            decision = decide(PartialSignals.model_validate(signals),
                              message.text, profile, registry=registry, possible_prompt_injection=possible_prompt_injection,
                              confidence_known=False)
            return PartialVerdict(signals=signals, schema_version='11', provider=settings.provider, model=settings.model,
                                  model_calls=0, prompt_version='none', recommendation=decision.recommendation,
                                  action=decision.action, reason=decision.reason, matched_stop_words=decision.matched_stop_words,
                                  **metadata)

        gateway = gateway.for_registry(registry.select(codes))
        prompts = gateway.prompts_for(single)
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
        uncertain_signals = tuple(getattr(first, "uncertain_signals", ())) if single else ()
        uncertain = single and bool(uncertain_signals)
        short = isinstance(first, ScoreFields)
        classes = () if short or single else refinement_classes(
            gateway, gateway_message, first, possible_prompt_injection=possible_prompt_injection,
        )
        signals = (
            gateway.full_model.model_validate(first.model_dump(exclude={"uncertain_signals"}))
            if (gateway.refinement_enabled or single) and not short else first
        )
        refinement = None
        if classes:
            signals, refinement, refinement_metrics = await refine_signals(gateway, gateway_message, signals, classes)
            if refinement.model_calls:
                calls.append(refinement_metrics)
        metrics = combine_metrics(calls)
        decision = decide(
            signals, message.text, profile, context_expected=single or message.context_expected, registry=gateway.registry,
            possible_prompt_injection=possible_prompt_injection,
            uncertain=uncertain,
            uncertain_signals=uncertain_signals if single else None,
            unresolved_refinement=bool(refinement and refinement.status != "resolved"),
            confidence_known=single,
        )
        full_type, scores_type = ARCHIVED.get(gateway.registry.digest, (Verdict, ScoresVerdict))
        verdict_type = scores_type if short else full_type
        schema = CASCADE_VERDICT_SCHEMA_VERSION if gateway.refinement_enabled and not single else VERDICT_SCHEMA_VERSION
        schema = "9" if short else schema
        if codes != registry.codes:
            verdict_type = PartialScoresVerdict if short else PartialVerdict
            schema = {"7": "11", "8": "12", "9": "13"}[schema]
            signals = {**dict.fromkeys(REGISTRY.codes), **signals.model_dump()}
        elif registry.digest in ARCHIVED:
            signals = signals.model_dump()
        return verdict_type(
            signals=signals,
            recommendation=decision.recommendation,
            action=decision.action,
            reason=decision.reason,
            matched_signals=decision.matched_signals,
            matched_stop_words=decision.matched_stop_words,
            provider=settings.provider,
            model=settings.model,
            schema_version=schema,
            prompt_version=gateway.scores_prompts.version if short else prompts.version,
            confidence=("uncertain" if uncertain else "certain") if single else None,
            usage=metrics.usage,
            latency_ms=metrics.latency_ms,
            model_calls=sum(call.calls for call in calls),
            uncertain_signals=uncertain_signals if single else None,
            estimated_cost_usd=metrics.cost,
            cache_hit=cache_hit,
            refinement=refinement,
            **metadata,
        )
    except InvalidModelOutput as exc:
        if exc.reason not in ("content_filter", "response_filter"):
            raise
        metrics = combine_metrics(calls)
        return FilteredVerdict(
            action="review" if requires_actions else None,
            reason=exc.reason, model=settings.model, prompt_version=prompts.version,
            usage=metrics.usage, latency_ms=metrics.latency_ms, model_calls=sum(call.calls for call in calls),
            estimated_cost_usd=metrics.cost,
            cache_hit=cache_hit, **metadata,
        )
    finally:
        metrics = combine_metrics(calls)
        logger.info(
            "job=%s provider=%s model=%s latency_ms=%s prompt_tokens=%s completion_tokens=%s calls=%d cache=%s",
            job_id or "direct", settings.provider, settings.model, metrics.latency_ms,
            getattr(metrics.usage, "prompt_tokens", None), getattr(metrics.usage, "completion_tokens", None),
            sum(call.calls for call in calls), "off" if cache_hit is None else "hit" if cache_hit else "miss",
        )
