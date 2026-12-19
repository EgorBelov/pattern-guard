"""Pure replay of two policies over the same already classified messages."""
from pydantic import StrictBool, ValidationError

from contracts.models import (
    CASCADE_VERDICT_SCHEMA_VERSION, REGISTRY, VERDICT_SCHEMA_VERSION, Contract, MessageText, ScoresVerdict, Verdict,
)
from .attention import decide
from .level_zero import match_local_rules
from .profile import LoadedProfile


class Sample(Contract):
    text: MessageText
    context_expected: StrictBool
    verdict: Verdict | ScoresVerdict


def review(sample: Sample, profile: LoadedProfile) -> bool:
    if match_local_rules(sample.text, profile.profile):
        return True
    verdict = sample.verdict
    return decide(
        verdict.signals, sample.text, profile, context_expected=sample.context_expected,
        uncertain=verdict.confidence == "uncertain",
        possible_prompt_injection=verdict.reason == 'possible_prompt_injection',
        unresolved_refinement=bool(verdict.reason == 'unresolved_refinement' or
                                   (verdict.refinement and verdict.refinement.status != 'resolved')),
    ).recommendation == 'review'


def estimate(rows, before, after):
    eligible = added = removed = old = new = 0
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
    return dict(total=len(rows), eligible=eligible, excluded=len(rows) - eligible, before=old,
                after=new, added=added, removed=removed)
