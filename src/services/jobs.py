from contracts.jobs import JobWait
from contracts.models import JobBatch, MissingJob
from services.errors import ServiceError


def require_job(result):
    if not result:
        raise ServiceError(404, "Job not found")
    return result


async def batch_results(storage, state, batch: JobBatch):
    args = state.tenant_id, state.integration_id, batch.job_ids
    if isinstance(batch, JobWait):
        results = await storage.wait_results(*args, batch.timeout_seconds)
    else:
        results = await storage.results(*args)
    return [results.get(job_id) or MissingJob(job_id=job_id) for job_id in batch.job_ids]


async def retry_job(storage, state, job_id, attempts):
    require_job(await storage.retry(state.tenant_id, state.integration_id, job_id, attempts))


async def feedback(storage, state, item):
    require_job(await storage.feedback(state.tenant_id, state.integration_id, item))
    return {"feedback_id": item.feedback_id}
