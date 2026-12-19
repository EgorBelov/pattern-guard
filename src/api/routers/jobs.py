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
from ..responses import accepted

router = APIRouter()


@router.get("/jobs/{job_id}")
async def get_job(job_id: UUID, request: Request, storage: QueueStorage) -> JobResult:
    return await jobs.get_job(storage, request.app.state, job_id)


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
    return accepted(request, response, job_id)


@router.post("/feedback")
async def feedback(item: Feedback, request: Request, storage: QueueStorage) -> dict[str, str]:
    return await jobs.feedback(storage, request.app.state, item)
