from fastapi import APIRouter, HTTPException, Request, Response

from contracts.models import Accepted, MessageEvent
from moderation.profile import UnknownProfile
from storage.postgres import EventConflict

from ..dependencies import QueueStorage


router = APIRouter()


@router.post("/messages", status_code=202)
async def accept_message(
    event: MessageEvent, request: Request, response: Response, storage: QueueStorage,
) -> Accepted:
    state = request.app.state
    try:
        state.profiles.resolve(event.profile_id)
    except UnknownProfile as exc:
        raise HTTPException(422, f"unknown profile: {exc}") from exc
    try:
        job_id = await storage.accept(state.tenant_id, state.integration_id, event)
    except EventConflict as exc:
        raise HTTPException(409, str(exc)) from exc

    response.headers["Location"] = str(request.url_for("get_job", job_id=job_id).path)
    return Accepted(job_id=job_id)
