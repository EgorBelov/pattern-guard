"""Private editor. The authenticated integration attests source and operator, never the end user."""

import hmac
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Header, HTTPException, Request


async def signed_scope(request: Request, source_key: UUID, x_rules_signature: Annotated[str, Header()] = ""):
    state = request.app.state
    path = request.scope["route"].path.rsplit("/", 1)[-1]
    signed = f"v1/rules/{source_key}/{path}\n".encode() + await request.body()
    expected = hmac.new(state.rules_key, signed, "sha256").hexdigest()
    if not state.rules_key or not hmac.compare_digest(expected.encode(), x_rules_signature.encode()):
        raise HTTPException(403, "rules_forbidden")
    return state.tenant_id, state.integration_id, source_key


Scope = Annotated[tuple, Depends(signed_scope)]
