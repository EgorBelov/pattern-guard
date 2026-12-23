from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    model_validator,
)

# Keep in sync with is_actionable_review() in the bot database.
REVIEW_SCHEMAS = frozenset({'5', '7', '8', '9', '11', '12', '13'})


class Response(BaseModel):
    model_config = ConfigDict(extra='allow', hide_input_in_errors=True)


class Integration(Response):
    queue_enabled: StrictBool
    database_available: StrictBool
    accepting_messages: StrictBool
    workers_active: StrictInt
    profiles: list[str]
    max_batch_size: Annotated[StrictInt, Field(gt=0)]


class Verdict(Response):
    recommendation: Literal['allow', 'review']
    schema_version: str


class JobResult(Response):
    job_id: UUID
    message_id: str
    version: StrictInt
    is_current: StrictBool
    status: Literal['queued', 'running', 'completed', 'needs_review', 'failed']
    attempts: StrictInt
    verdict: Verdict | None
    error: str | None

    @model_validator(mode='after')
    def validate_verdict(self):
        if (self.status == 'completed') != (self.verdict is not None):
            raise ValueError('inconsistent_verdict')
        return self


class MissingJob(Response):
    job_id: UUID
    error: Literal['not_found']
