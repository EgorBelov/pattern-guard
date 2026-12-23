from math import ceil
from uuid import uuid4

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from psycopg import OperationalError
from pydantic import BaseModel
from starlette.exceptions import HTTPException

from llm.gateway import InvalidModelOutput, ProviderFailure
from moderation.profile import UnknownProfile
from services.errors import ServiceError
from storage.queue.intake import EventConflict, Expired, QueueFull


class ErrorInfo(BaseModel):
    code: str
    message: str
    retryable: bool
    request_id: str


class ErrorResponse(BaseModel):
    detail: str
    error: ErrorInfo


CODES = {
    "Invalid API key": "invalid_api_key",
    "Job not found": "job_not_found",
    "Database unavailable": "database_unavailable",
    "Queue unavailable: DATABASE_URL is not configured": "queue_disabled",
    "No active queue workers": "workers_unavailable",
    "message version already has a different payload": "message_version_conflict",
    "event_id already refers to another message version": "event_conflict",
    "Expected the current failed attempt": "retry_conflict",
}


def failure(status: int, code: str, message: str, headers=None) -> JSONResponse:
    request_id = uuid4().hex
    retryable = status in (429, 503, 504) and code != "queue_disabled"
    return JSONResponse(
        {
            "detail": message,
            "error": {"code": code, "message": message, "retryable": retryable, "request_id": request_id},
        },
        status_code=status,
        headers={**(headers or {}), "X-Request-ID": request_id},
    )


async def api_error(request: Request, exc: Exception) -> JSONResponse:
    match exc:
        case RequestValidationError():
            return failure(422, "validation_error", "Invalid request")
        case Expired():
            return failure(410, "message_expired", "Message expired")
        case QueueFull():
            return failure(429, "queue_overloaded", "Queue limit reached", {"Retry-After": "10"})
        case OperationalError():
            return failure(503, "database_unavailable", "Database unavailable")
        case ServiceError():
            exc = HTTPException(exc.status, exc.detail)
        case EventConflict():
            exc = HTTPException(409, str(exc))
        case UnknownProfile():
            return failure(422, "unknown_profile", "Unknown profile")
        case InvalidModelOutput():
            return failure(502, "invalid_model_output", "invalid_model_output")
        case ProviderFailure(code="provider_timeout" | "provider_connect_timeout"):
            return failure(504, exc.code, exc.code)
        case ProviderFailure(temporary=True):
            headers = {"Retry-After": str(ceil(exc.retry_after))} if exc.retry_after else None
            return failure(503, exc.code, exc.code, headers)
        case ProviderFailure():
            return failure(502, exc.code, exc.code)
    if isinstance(exc, HTTPException):
        message = str(exc.detail)
        code = CODES.get(message, message if message.isidentifier() else f"http_{exc.status_code}")
        return failure(exc.status_code, code, message, exc.headers)
    return failure(500, "internal_error", "Internal error")


HANDLERS = {
    kind: api_error
    for kind in (
        ServiceError,
        EventConflict,
        UnknownProfile,
        InvalidModelOutput,
        ProviderFailure,
        RequestValidationError,
        OperationalError,
        HTTPException,
        Expired,
        QueueFull,
        Exception,
    )
}
