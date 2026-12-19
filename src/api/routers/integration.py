from fastapi import APIRouter, Request

from services import status

router = APIRouter()


@router.get("/profiles")
async def profiles(request: Request) -> list[str]:
    return request.app.state.profiles.ids()


@router.get("/profiles/{profile_id}")
async def profile(profile_id: str, request: Request) -> dict:
    return status.profile(request.app.state.profiles, profile_id)


@router.get("/integration/status")
async def integration_status(request: Request) -> dict:
    return await status.integration_status(request.app.state)
