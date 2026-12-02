from contracts.models import MessageWithContext, Verdict
from llm.gateway import Gateway, InvalidModelOutput
from llm.prompts import PROMPT_VERSION
from moderation.attention import decide
from moderation.profile import ProfileStore


async def classify_message(
    gateway: Gateway, message: MessageWithContext, profiles: ProfileStore,
) -> Verdict:
    profile = profiles.resolve(message.profile_id)
    try:
        signals = await gateway.classify(message)
    except InvalidModelOutput:
        signals = await gateway.classify(message, retry_format=True)

    decision = decide(
        signals, message.text, profile, context_expected=message.context_expected, registry=gateway.registry,
    )
    return Verdict(
        signals=signals,
        recommendation=decision.recommendation,
        reason=decision.reason,
        matched_signals=decision.matched_signals,
        matched_stop_words=decision.matched_stop_words,
        profile_id=profile.id,
        profile_digest=profile.digest,
        provider=gateway.settings.provider,
        model=gateway.settings.model,
        prompt_version=PROMPT_VERSION,
        registry_version=gateway.registry.version,
        registry_digest=gateway.registry.digest,
    )
