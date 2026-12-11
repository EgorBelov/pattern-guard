from fastapi import APIRouter, HTTPException, Request

from ..dependencies import require_storage


router = APIRouter()


@router.get("/health")
async def health(request: Request) -> dict[str, str]:
    if request.app.state.database_configured:
        storage = await require_storage(request)
        await storage.health()
    return {"status": "ok"}


@router.get("/live")
async def live() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/ready")
async def ready(request: Request) -> dict[str, str]:
    if request.app.state.database_configured:
        storage = await require_storage(request)
        if not (await storage.worker_counts()).active:
            raise HTTPException(503, "No active queue workers")
    return {"status": "ok"}
