from fastapi import APIRouter, Request

from ..dependencies import require_storage


router = APIRouter()


@router.get("/health")
async def health(request: Request) -> dict[str, str]:
    if request.app.state.database_configured:
        storage = await require_storage(request)
        await storage.health()
    return {"status": "ok"}
