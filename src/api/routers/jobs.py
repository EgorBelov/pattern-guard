from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import Field

from contracts.models import MAX_JOB_WAIT, Accepted, Contract, Feedback, JobBatch, JobResult, MissingJob
from storage.postgres import EventConflict

from ..dependencies import QueueStorage


router = APIRouter()


@router.get("/jobs/{job_id}")
async def get_job(job_id: UUID, request: Request, storage: QueueStorage) -> JobResult:
    state = request.app.state
    result = await storage.result(state.tenant_id, state.integration_id, job_id)
    if result is None:
        raise HTTPException(404, "Job not found")
    return result


@router.post("/jobs/batch")
async def batch_jobs(batch: JobBatch, request: Request, storage: QueueStorage) -> list[JobResult | MissingJob]:
    state = request.app.state
    results = await storage.results(state.tenant_id, state.integration_id, batch.job_ids)
    return [results.get(job_id) or MissingJob(job_id=job_id) for job_id in batch.job_ids]


class JobWait(JobBatch):
    timeout_seconds: int = Field(default=1, strict=True, ge=1, le=MAX_JOB_WAIT)


@router.post("/jobs/wait")
async def wait_jobs(batch: JobWait, request: Request, storage: QueueStorage) -> list[JobResult | MissingJob]:
    state = request.app.state
    results = await storage.wait_results(state.tenant_id, state.integration_id, batch.job_ids, batch.timeout_seconds)
    return [results.get(job_id) or MissingJob(job_id=job_id) for job_id in batch.job_ids]


class RetryRequest(Contract):
    expected_attempts: int = Field(strict=True, ge=1)


@router.post("/jobs/{job_id}/retry", status_code=202)
async def retry_job(
    job_id: UUID, retry: RetryRequest, request: Request, response: Response, storage: QueueStorage,
) -> Accepted:
    state = request.app.state
    try:
        found = await storage.retry(state.tenant_id, state.integration_id, job_id, retry.expected_attempts)
    except EventConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    if not found:
        raise HTTPException(404, "Job not found")
    response.headers["Location"] = request.url_for("get_job", job_id=job_id).path
    return Accepted(job_id=job_id)


@router.post("/feedback")
async def feedback(item: Feedback, request: Request, storage: QueueStorage) -> dict[str, str]:
    state = request.app.state
    try:
        if not await storage.feedback(state.tenant_id, state.integration_id, item):
            raise HTTPException(404, "Job not found")
    except EventConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"feedback_id": item.feedback_id}
