from uuid import UUID

from fastapi import APIRouter, HTTPException, Request

from contracts.models import JobBatch, JobResult, MissingJob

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
