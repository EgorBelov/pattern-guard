"""Pure replay of two policies over the same already classified messages."""
from pydantic import StrictBool, ValidationError

from contracts.models import (
    CASCADE_VERDICT_SCHEMA_VERSION, REGISTRY, VERDICT_SCHEMA_VERSION, Contract, MessageText, ScoresVerdict, Verdict,
)
from .attention import decide
from .level_zero import match_local_rules
from .profile import LoadedProfile, Profile, digest, effective_actions

ACTION_NAMES = ("skip", "review", "delete")


class Sample(Contract):
    text: MessageText
    context_expected: StrictBool
    verdict: Verdict | ScoresVerdict


def decision(sample: Sample, profile: LoadedProfile):
    verdict = sample.verdict
    return decide(
        verdict.signals, sample.text, profile, context_expected=sample.context_expected,
        uncertain=verdict.confidence == "uncertain",
        possible_prompt_injection=verdict.reason == 'possible_prompt_injection',
        unresolved_refinement=bool(verdict.reason == 'unresolved_refinement' or
                                   (verdict.refinement and verdict.refinement.status != 'resolved')),
        confidence_known=verdict.confidence is not None,
    )


def review(sample: Sample, profile: LoadedProfile) -> bool:
    if match_local_rules(sample.text, profile.profile):
        return True
    return decision(sample, profile).recommendation == 'review'


def action_profile(profile: LoadedProfile) -> LoadedProfile:
    """Use the same action representation for old and new profiles in the estimate."""
    if profile.profile.actions is not None:
        return profile
    actions = effective_actions(profile.profile)
    effective = Profile.model_validate({**profile.profile.model_dump(mode='json'), "actions": actions})
    return LoadedProfile(profile.id, digest(effective), effective)


def outcome(sample: Sample, profile: LoadedProfile) -> str:
    if match_local_rules(sample.text, profile.profile):
        return "review"
    result = decision(sample, profile)
    if result.action in ACTION_NAMES:
        return result.action
    return "review" if result.recommendation == "review" else "skip"


def estimate(rows, before, after):
    eligible = added = removed = old = new = confidence_missing = 0
    action_before = action_profile(before)
    action_after = action_profile(after)
    before_actions = dict.fromkeys(ACTION_NAMES, 0)
    after_actions = dict.fromkeys(ACTION_NAMES, 0)
    for row in rows:
        try:
            sample = Sample.model_validate(row)
        except ValidationError:
            continue
        v = sample.verdict
        if ('schema_version' not in v.model_fields_set or v.registry_digest != REGISTRY.digest
                or v.schema_version not in (VERDICT_SCHEMA_VERSION, CASCADE_VERDICT_SCHEMA_VERSION, "9")):
            continue
        a, b = review(sample, before), review(sample, after)
        eligible += 1
        old += a
        new += b
        added += b and not a
        removed += a and not b
        before_actions[outcome(sample, action_before)] += 1
        after_actions[outcome(sample, action_after)] += 1
        confidence_missing += v.confidence is None
    return dict(total=len(rows), eligible=eligible, excluded=len(rows) - eligible, before=old,
                after=new, added=added, removed=removed, before_actions=before_actions,
                after_actions=after_actions, confidence_missing=confidence_missing)
