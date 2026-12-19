"""Private editor. The authenticated integration attests source and operator, never the end user."""

from pydantic import ValidationError

from contracts.models import REGISTRY
from contracts.rules import RuleDraft
from moderation.profile import (
    LoadedProfile,
    Profile,
    effective_actions,
)
from services.errors import ServiceError


def levels(profile: Profile) -> dict[str, int]:
    return {
        code: next((i for i, action in enumerate(actions, 1) if action != "skip"), 0)
        for code, actions in effective_actions(profile).items()
    }


def changes(before, after):
    old, new = levels(before), levels(after)
    return {key: [old[key], value] for key, value in new.items() if old[key] != value}


def check_base(base: LoadedProfile, draft: RuleDraft) -> None:
    if base.digest != draft.base_digest or draft.registry_digest != REGISTRY.digest:
        raise ServiceError(409, "rule_base_changed")


def apply_draft(base: LoadedProfile, draft: RuleDraft) -> Profile:
    check_base(base, draft)
    document = base.profile.model_dump(mode="json")
    attention = document["attention"]
    if draft.actions is not None:
        merged = effective_actions(base.profile)
        for item in REGISTRY.classes:
            if item.code in draft.actions:
                values = draft.actions[item.code]
                if len(values) != item.max_score:
                    raise ServiceError(422, "invalid_actions")
                merged[item.code] = list(values)
        document["actions"] = merged
    else:
        update_thresholds(attention, draft.levels)
    if draft.local is not None:
        attention["stop_words"] = draft.local.stop_enabled
        document["stop_words"] = draft.local.stop_words
        document["level_zero"] = draft.local.level_zero
    try:
        return Profile.model_validate(document)
    except ValidationError:
        code = "invalid_actions" if draft.actions is not None else "invalid_local_rules"
        raise ServiceError(422, code) from None


def update_thresholds(attention, levels):
    for item in REGISTRY.classes:
        if item.code not in levels:
            continue
        value = levels[item.code]
        if value > item.max_score:
            raise ServiceError(422, "invalid_threshold")
        if item.scale == "binary":
            attention[item.code] = bool(value)
        else:
            attention[item.code]["enabled"] = bool(value)
            if value:
                attention[item.code]["from_level"] = value


def local(profile):
    return dict(
        stop_enabled=profile.attention.stop_words,
        stop_words=profile.stop_words,
        level_zero=profile.level_zero,
    )
