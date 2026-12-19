from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Request

from storage import analytics

from ..dependencies import QueueStorage

router = APIRouter(prefix="/analytics")


def scope(
    request: Request,
    hours: int = Query(24, ge=1, le=8760),
    source: Literal["direct", "live", "audit"] | None = None,
    profile_id: str | None = Query(None, max_length=128),
) -> tuple:
    state = request.app.state
    return state.tenant_id, state.integration_id, hours, source, profile_id


Scope = Annotated[tuple, Depends(scope)]


@router.get("/summary")
async def summary(storage: QueueStorage, params: Scope) -> dict:
    return await analytics.summary(storage, params)


@router.get("/signals")
async def signals(storage: QueueStorage, params: Scope) -> dict:
    return await analytics.signals(storage, params)


@router.get("/usage")
async def usage(storage: QueueStorage, params: Scope, model: str | None = None) -> dict:
    return await analytics.usage(storage, params, model)
