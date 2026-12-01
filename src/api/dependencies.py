from secrets import compare_digest
from typing import Annotated

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from storage.postgres import Storage


bearer = HTTPBearer(auto_error=False)


async def authorize(
    request: Request,
    authorization: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> None:
    if authorization is None or not compare_digest(
        authorization.credentials.encode(), request.app.state.api_key
    ):
        raise HTTPException(401, "Invalid API key", headers={"WWW-Authenticate": "Bearer"})


async def require_storage(request: Request) -> Storage:
    storage = request.app.state.storage
    if storage is None:
        if request.app.state.database_configured:
            raise HTTPException(503, "Database unavailable")
        raise HTTPException(503, "Queue unavailable: DATABASE_URL is not configured")
    return storage


QueueStorage = Annotated[Storage, Depends(require_storage)]
