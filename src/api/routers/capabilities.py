from fastapi import APIRouter

from contracts.capabilities import Capabilities, describe_registry

router = APIRouter()


@router.get("/capabilities")
async def capabilities() -> Capabilities:
    return describe_registry()
