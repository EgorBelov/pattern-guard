from collections.abc import Collection
from dataclasses import dataclass
from typing import Literal

from contracts.models import ScoreFields, Signals, VerdictAction, VerdictReason
from registry import Registry, get_registry

from .profile import LoadedProfile, active_codes, find_stop_words

Recommendation = Literal["allow", "review"]
ACTION_ORDER = {"skip": 0, "review": 1, "delete": 2}


@dataclass(frozen=True)
class Decision:
    recommendation: Recommendation
    reason: VerdictReason
    matched_signals: list[str]
    matched_stop_words: list[str]
    action: VerdictAction | None = None


def _review_reason(
    *, possible_prompt_injection: bool, unresolved_refinement: bool,
    missing_context: bool, uncertain: bool, stop_words: list[str],
) -> VerdictReason | None:
    # Preserve the priority of reasons when several safeguards apply.
    if possible_prompt_injection:
        return "possible_prompt_injection"
    if unresolved_refinement:
        return "unresolved_refinement"
    if missing_context:
        return "missing_context"
    if uncertain:
        return "uncertain_signals"
    if stop_words:
        return "stop_word"
    return None


def _action_decision(
    signals: Signals | ScoreFields, actions: dict[str, list[VerdictAction]],
    raw: list[str], confidence_known: bool,
) -> Decision:
    chosen: VerdictAction = "skip"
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
        return Decision("allow", "no_violation_signal", [], [], "skip")
    return Decision("review", "moderation_signal", reasons, [], chosen)


def decide(
    signals: Signals | ScoreFields, text: str, profile: LoadedProfile, *, context_expected: bool = True,
    registry: Registry | None = None, possible_prompt_injection: bool = False,
    uncertain: bool = False, uncertain_signals: Collection[str] | None = None,
    unresolved_refinement: bool = False, confidence_known: bool = True,
) -> Decision:
    policy = profile.profile
    actions = policy.actions
    matched = []
    registry = registry or get_registry()
    for item in registry.classes:
        score = getattr(signals, item.code)
        if score is None:
            continue
        if actions is not None:
            enabled = score > 0
        else:
            rule = getattr(policy.attention, item.code)
            enabled = rule and score if item.scale == "binary" else rule.enabled and score >= rule.from_level
        if enabled:
            matched.append(item.code)

    stop_words = find_stop_words(text, policy.stop_words) if policy.attention.stop_words else []
    needs_context = not isinstance(signals, ScoreFields) and signals.needs_context
    # Historical verdicts may include scores for classes now disabled in the preview.
    context_only = needs_context and not any(getattr(signals, code) for code in active_codes(policy, registry))
    uncertain_codes = None if uncertain_signals is None else frozenset(uncertain_signals)
    # A certain delete-level class is enough for the deletion policy, even when
    # another class (typically review-only harassment) asks for context or is
    # marked uncertain. Without a per-class list, doubts stay conservative.
    confident_delete = (
        actions is not None and confidence_known and uncertain_codes is not None
        and any(actions[code][getattr(signals, code) - 1] == "delete" and code not in uncertain_codes
                for code in matched)
    )
    reason = _review_reason(
        possible_prompt_injection=possible_prompt_injection,
        unresolved_refinement=unresolved_refinement,
        missing_context=(needs_context and not context_only and (actions is not None or context_expected)
                         and not confident_delete),
        uncertain=uncertain and not context_only and not confident_delete,
        stop_words=stop_words,
    )
    if reason:
        return Decision("review", reason, matched, stop_words, "review" if actions is not None else None)
    if actions is not None:
        return _action_decision(signals, actions, matched, confidence_known)
    if matched:
        return Decision("review", "moderation_signal", matched, stop_words)
    if needs_context:
        return Decision("allow", "context_unavailable", matched, stop_words)
    return Decision("allow", "no_violation_signal", matched, stop_words)
