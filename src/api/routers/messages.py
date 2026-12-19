from fastapi import APIRouter, Request, Response

from contracts.models import Accepted, MessageEvent

from ..dependencies import QueueStorage

router = APIRouter()


@router.post("/messages", status_code=202)
async def accept_message(
    event: MessageEvent,
    request: Request,
    response: Response,
    storage: QueueStorage,
) -> Accepted:
    state = request.app.state
    job_id = await storage.accept(state.tenant_id, state.integration_id, event, state.profiles)
    response.headers["Location"] = str(request.url_for("get_job", job_id=job_id).path)
    return Accepted(job_id=job_id)
