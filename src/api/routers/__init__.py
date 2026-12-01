from fastapi import APIRouter, Depends

from ..dependencies import authorize
from . import classify, health, jobs, messages


v1_router = APIRouter(prefix="/v1", dependencies=[Depends(authorize)])
v1_router.include_router(classify.router)
v1_router.include_router(messages.router)
v1_router.include_router(jobs.router)

router = APIRouter()
router.include_router(health.router)
router.include_router(v1_router)
