from dataclasses import dataclass
from typing import Literal

from contracts.models import ScoresOnly, Signals, VerdictAction, VerdictReason
from registry import Registry, get_registry

from .profile import LoadedProfile, find_stop_words

Recommendation = Literal["allow", "review"]
ACTION_ORDER = {"skip": 0, "review": 1, "delete": 2}


@dataclass(frozen=True)
class Decision:
    recommendation: Recommendation
    reason: VerdictReason
    matched_signals: list[str]
    matched_stop_words: list[str]
    action: VerdictAction | None = None


def _action_decision(
    signals: Signals | ScoresOnly, text: str, profile: LoadedProfile, *, context_expected: bool,
    registry: Registry | None, possible_prompt_injection: bool, uncertain: bool,
    unresolved_refinement: bool, confidence_known: bool,
) -> Decision:
    stop_words = (
        find_stop_words(text, profile.profile.stop_words) if profile.profile.attention.stop_words else []
    )
    raw = [
        item.code for item in (registry or get_registry()).classes
        if getattr(signals, item.code) > 0
    ]
    # Doubt, missing context, injection and local rules never become Delete.
    if possible_prompt_injection:
        return Decision("review", "possible_prompt_injection", raw, stop_words, "review")
    if unresolved_refinement:
        return Decision("review", "unresolved_refinement", raw, stop_words, "review")
    needs_context = not isinstance(signals, ScoresOnly) and signals.needs_context
    if needs_context:
        return Decision("review", "missing_context", raw, stop_words, "review")
    if uncertain:
        return Decision("review", "uncertain_signals", raw, stop_words, "review")
    if stop_words:
        return Decision("review", "stop_word", raw, stop_words, "review")

    actions = profile.profile.actions or {}
    chosen = "skip"
    reasons = []
    for code in raw:
        action = actions[code][getattr(signals, code) - 1]
        if action != "skip":
            reasons.append(code)
        if ACTION_ORDER[action] > ACTION_ORDER[chosen]:
            chosen = action
    if chosen == "delete" and not confidence_known:
        chosen = "review"
    if not reasons:
        return Decision("allow", "no_violation_signal", [], stop_words, "skip")
    return Decision("allow" if chosen == "skip" else "review", "moderation_signal", reasons, stop_words, chosen)


def decide(
    signals: Signals | ScoresOnly, text: str, profile: LoadedProfile, *, context_expected: bool = True,
    registry: Registry | None = None, possible_prompt_injection: bool = False,
    uncertain: bool = False, unresolved_refinement: bool = False, confidence_known: bool = True,
) -> Decision:
    if profile.profile.actions is not None:
        return _action_decision(
            signals, text, profile, context_expected=context_expected, registry=registry,
            possible_prompt_injection=possible_prompt_injection, uncertain=uncertain,
            unresolved_refinement=unresolved_refinement, confidence_known=confidence_known,
        )
    attention = profile.profile.attention
    matched = []
    for item in (registry or get_registry()).classes:
        rule = getattr(attention, item.code)
        score = getattr(signals, item.code)
        enabled = rule and score if item.scale == "binary" else rule.enabled and score >= rule.from_level
        if enabled:
            matched.append(item.code)

    stop_words = (
        find_stop_words(text, profile.profile.stop_words) if attention.stop_words else []
    )

    if possible_prompt_injection:
        return Decision("review", "possible_prompt_injection", matched, stop_words)
    if unresolved_refinement:
        return Decision("review", "unresolved_refinement", matched, stop_words)
    needs_context = not isinstance(signals, ScoresOnly) and signals.needs_context
    if needs_context and context_expected:
        return Decision("review", "missing_context", matched, stop_words)
    if uncertain:
        return Decision("review", "uncertain_signals", matched, stop_words)
    if stop_words:
        return Decision("review", "stop_word", matched, stop_words)
    if matched:
        return Decision("review", "moderation_signal", matched, stop_words)
    if needs_context:
        return Decision("allow", "context_unavailable", matched, stop_words)
    return Decision("allow", "no_violation_signal", matched, stop_words)
