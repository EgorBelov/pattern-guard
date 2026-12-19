from fastapi import APIRouter, Request, Response

from contracts.models import Accepted, MessageEvent
from services.jobs import accept_message as enqueue

from ..dependencies import QueueStorage
from ..responses import accepted

router = APIRouter()


@router.post("/messages", status_code=202)
async def accept_message(
    event: MessageEvent,
    request: Request,
    response: Response,
    storage: QueueStorage,
) -> Accepted:
    job_id = await enqueue(storage, request.app.state, event)
    return accepted(request, response, job_id)
