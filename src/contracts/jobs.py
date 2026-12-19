from pydantic import Field

from contracts.models import MAX_JOB_WAIT, Contract, JobBatch


class JobWait(JobBatch):
    timeout_seconds: int = Field(default=1, strict=True, ge=1, le=MAX_JOB_WAIT)


class RetryRequest(Contract):
    expected_attempts: int = Field(strict=True, ge=1)
