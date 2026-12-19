from fastapi import HTTPException, Request

from .dependencies import require_storage


async def health(request: Request) -> dict[str, str]:
    if request.app.state.database_configured:
        storage = await require_storage(request)
        await storage.health()
    return {"status": "ok"}


async def ready(request: Request) -> dict[str, str]:
    if request.app.state.database_configured:
        storage = await require_storage(request)
        if not (await storage.worker_counts()).active:
            raise HTTPException(503, "No active queue workers")
    return {"status": "ok"}
