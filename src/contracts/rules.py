"""Private editor. The authenticated integration attests source and operator, never the end user."""

from typing import Annotated
from uuid import UUID

from pydantic import Field, StrictBool, model_validator

from contracts.models import Contract, ExternalId, SignalName, VerdictAction
from moderation.profile import (
    LevelZeroRules,
    StopWord,
)


class RuleBase(Contract):
    profile_id: ExternalId
    version_id: UUID | None = None


class RuleLocal(Contract):
    stop_enabled: StrictBool
    stop_words: list[StopWord] = Field(max_length=500)
    level_zero: LevelZeroRules | None


class RuleDraft(RuleBase):
    local: RuleLocal | None = None
    restore: RuleBase | None = None
    base_digest: ExternalId
    registry_digest: ExternalId
    levels: dict[SignalName, Annotated[int, Field(strict=True, ge=0, le=3)]] | None = Field(
        default=None, min_length=1
    )
    actions: dict[SignalName, list[VerdictAction]] | None = None

    @model_validator(mode="after")
    def require_rule(self):
        if self.levels is None and self.actions is None:
            raise ValueError("levels or actions required")
        return self


class RulePreview(Contract):
    draft: RuleDraft
    samples: list[dict] = Field(max_length=100)


class RuleCreate(RuleDraft):
    request_id: UUID
    author_ref: ExternalId


class RuleComparison(Contract):
    before: RuleBase
    after: RuleBase


class RuleHistory(Contract):
    before_number: int | None = Field(default=None, ge=1, le=2147483647, strict=True)
