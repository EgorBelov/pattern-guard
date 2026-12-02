from fastapi import APIRouter, Request


router = APIRouter()


@router.get("/stats")
async def get_stats(request: Request) -> dict[str, object]:
    return request.app.state.gateway.stats.snapshot()
