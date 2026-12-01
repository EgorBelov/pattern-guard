from uuid import UUID

from fastapi import APIRouter, HTTPException, Request

from contracts.models import JobResult

from ..dependencies import QueueStorage


router = APIRouter()


@router.get("/jobs/{job_id}")
async def get_job(job_id: UUID, request: Request, storage: QueueStorage) -> JobResult:
    state = request.app.state
    result = await storage.result(state.tenant_id, state.integration_id, job_id)
    if result is None:
        raise HTTPException(404, "Job not found")
    return result
