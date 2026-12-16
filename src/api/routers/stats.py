from fastapi import APIRouter, Request

from contracts.models import QueueStats
from ..dependencies import QueueStorage


router = APIRouter()


@router.get("/stats")
async def get_stats(request: Request) -> dict[str, object]:
    gateway = request.app.state.gateway
    return {**gateway.stats.snapshot(), "concurrency": gateway.limiter.snapshot()}


@router.get("/queue/stats")
async def queue_stats(request: Request, storage: QueueStorage) -> QueueStats:
    return await storage.queue_stats(request.app.state.tenant_id, request.app.state.integration_id)
