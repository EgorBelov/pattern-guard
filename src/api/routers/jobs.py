from uuid import UUID

from fastapi import APIRouter, Request, Response

from contracts.jobs import JobWait, RetryRequest
from contracts.models import (
    Accepted,
    Feedback,
    JobBatch,
    JobResult,
    MissingJob,
)
from services import jobs

from ..dependencies import QueueStorage

router = APIRouter()


@router.get("/jobs/{job_id}")
async def get_job(job_id: UUID, request: Request, storage: QueueStorage) -> JobResult:
    state = request.app.state
    result = await storage.result(state.tenant_id, state.integration_id, job_id)
    return jobs.require_job(result)


@router.post("/jobs/batch")
async def batch_jobs(
    batch: JobBatch, request: Request, storage: QueueStorage
) -> list[JobResult | MissingJob]:
    return await jobs.batch_results(storage, request.app.state, batch)


@router.post("/jobs/wait")
async def wait_jobs(batch: JobWait, request: Request, storage: QueueStorage) -> list[JobResult | MissingJob]:
    return await jobs.batch_results(storage, request.app.state, batch)


@router.post("/jobs/{job_id}/retry", status_code=202)
async def retry_job(
    job_id: UUID,
    retry: RetryRequest,
    request: Request,
    response: Response,
    storage: QueueStorage,
) -> Accepted:
    await jobs.retry_job(storage, request.app.state, job_id, retry.expected_attempts)
    response.headers["Location"] = request.url_for("get_job", job_id=job_id).path
    return Accepted(job_id=job_id)


@router.post("/feedback")
async def feedback(item: Feedback, request: Request, storage: QueueStorage) -> dict[str, str]:
    return await jobs.feedback(storage, request.app.state, item)
