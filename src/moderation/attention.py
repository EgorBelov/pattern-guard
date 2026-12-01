from dataclasses import dataclass
from typing import Literal

from contracts.models import Signals

from .profile import LoadedProfile, find_stop_words

Recommendation = Literal["allow", "review"]
Reason = Literal[
    "no_violation_signal", "moderation_signal", "missing_context",
    "stop_word", "context_unavailable",
]


@dataclass(frozen=True)
class Decision:
    recommendation: Recommendation
    reason: Reason
    matched_signals: list[str]
    matched_stop_words: list[str]


def decide(
    signals: Signals, text: str, profile: LoadedProfile, *, context_expected: bool = True,
) -> Decision:
    attention = profile.profile.attention
    matched = []
    if attention.profanity and signals.profanity:
        matched.append("profanity")
    if attention.spam and signals.spam:
        matched.append("spam")
    if attention.harassment.enabled and signals.harassment >= attention.harassment.from_level:
        matched.append("harassment")
    if (
        attention.negative_intensity.enabled
        and signals.negative_intensity >= attention.negative_intensity.from_level
    ):
        matched.append("negative_intensity")

    stop_words = (
        find_stop_words(text, profile.profile.stop_words) if attention.stop_words else []
    )

    if signals.needs_context and context_expected:
        return Decision("review", "missing_context", matched, stop_words)
    if stop_words:
        return Decision("review", "stop_word", matched, stop_words)
    if matched:
        return Decision("review", "moderation_signal", matched, stop_words)
    if signals.needs_context:
        return Decision("allow", "context_unavailable", matched, stop_words)
    return Decision("allow", "no_violation_signal", matched, stop_words)
