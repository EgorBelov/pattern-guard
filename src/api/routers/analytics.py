from fastapi import APIRouter

from storage import analytics

from ..dependencies import AnalyticsScope, QueueStorage

router = APIRouter(prefix="/analytics")


@router.get("/summary")
async def summary(storage: QueueStorage, params: AnalyticsScope) -> dict:
    return await analytics.summary(storage, params)


@router.get("/signals")
async def signals(storage: QueueStorage, params: AnalyticsScope) -> dict:
    return await analytics.signals(storage, params)


@router.get("/usage")
async def usage(storage: QueueStorage, params: AnalyticsScope, model: str | None = None) -> dict:
    return await analytics.usage(storage, params, model)
