from contracts.models import MessageWithContext, Verdict
from llm.gateway import Gateway, InvalidModelOutput
from llm.prompts import PROMPT_VERSION


async def classify_message(gateway: Gateway, message: MessageWithContext) -> Verdict:
    try:
        signals = await gateway.classify(message)
    except InvalidModelOutput:
        signals = await gateway.classify(message, retry_format=True)

    if signals.needs_context:
        recommendation, reason = "review", "missing_context"
    elif signals.profanity or signals.spam or signals.harassment:
        recommendation, reason = "review", "moderation_signal"
    else:
        recommendation, reason = "allow", "no_violation_signal"

    return Verdict(
        signals=signals,
        recommendation=recommendation,
        reason=reason,
        provider=gateway.settings.provider,
        model=gateway.settings.model,
        prompt_version=PROMPT_VERSION,
    )
