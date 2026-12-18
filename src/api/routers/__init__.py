from fastapi import APIRouter, Depends

from ..dependencies import authorize
from ..errors import ErrorResponse
from . import analytics, capabilities, classify, health, integration, jobs, messages, rules, stats


def create_router(*, require_api_key: bool) -> APIRouter:
    v1_router = APIRouter(prefix="/v1", dependencies=[Depends(authorize)] if require_api_key else [])
    v1_router.include_router(analytics.router)
    v1_router.include_router(capabilities.router)
    v1_router.include_router(classify.router)
    v1_router.include_router(messages.router)
    v1_router.include_router(integration.router)
    v1_router.include_router(jobs.router)
    v1_router.include_router(stats.router)
    v1_router.include_router(rules.router)

    router = APIRouter(responses={"default": {"model": ErrorResponse, "description": "API error"}})
    router.include_router(health.router)
    router.include_router(v1_router)
    return router
