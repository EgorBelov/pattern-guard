from dataclasses import dataclass
from typing import Literal

from contracts.models import ScoresOnly, Signals, VerdictReason
from registry import Registry, get_registry

from .profile import LoadedProfile, find_stop_words

Recommendation = Literal["allow", "review"]


@dataclass(frozen=True)
class Decision:
    recommendation: Recommendation
    reason: VerdictReason
    matched_signals: list[str]
    matched_stop_words: list[str]


def decide(
    signals: Signals | ScoresOnly, text: str, profile: LoadedProfile, *, context_expected: bool = True,
    registry: Registry | None = None, possible_prompt_injection: bool = False,
    uncertain: bool = False, unresolved_refinement: bool = False,
) -> Decision:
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
