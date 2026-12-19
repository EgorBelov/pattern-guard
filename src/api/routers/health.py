from fastapi import APIRouter, Request

from api import probes

router = APIRouter()


@router.get("/health")
async def health(request: Request) -> dict[str, str]:
    return await probes.health(request)


@router.get("/live")
async def live() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/ready")
async def ready(request: Request) -> dict[str, str]:
    return await probes.ready(request)
