from fastapi import APIRouter, Request

from contracts.models import QueueStats
from services.status import gateway_stats

from ..dependencies import QueueStorage

router = APIRouter()


@router.get("/stats")
async def get_stats(request: Request) -> dict[str, object]:
    return gateway_stats(request.app.state.gateway)


@router.get("/queue/stats")
async def queue_stats(request: Request, storage: QueueStorage) -> QueueStats:
    return await storage.queue_stats(request.app.state.tenant_id, request.app.state.integration_id)
