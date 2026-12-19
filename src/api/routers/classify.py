from math import ceil

from fastapi import APIRouter, HTTPException, Request

from contracts.models import ClassifyRequest, FilteredVerdict, LocalVerdict, ScoresVerdict, Verdict
from llm.gateway import InvalidModelOutput, ProviderFailure
from moderation.classifier import classify_message
from moderation.profile import UnknownProfile
from observability.history import History, observed_classification
from storage.rules import load_version


router = APIRouter()


@router.post("/classify")
async def classify(message: ClassifyRequest, request: Request) -> Verdict | LocalVerdict | ScoresVerdict | FilteredVerdict:
    state = request.app.state
    try:
        pinned = None
        if message.profile_ref:
            if state.storage is None:
                raise HTTPException(503, "Database unavailable")
            async with state.storage.pool.connection() as conn:
                pinned = await load_version(conn, state.tenant_id, state.integration_id, message,
                                            message.profile_ref.version_id)
        history = History(state.storage, state.tenant_id, state.integration_id, "direct") if state.storage else None
        return await observed_classification(classify_message, state.gateway, message, state.profiles,
                                             history=history, memo=state.signal_memo, pinned=pinned)
    except UnknownProfile as exc:
        raise HTTPException(422, f"unknown profile: {exc}") from exc
    except InvalidModelOutput as exc:
        raise HTTPException(502, "invalid_model_output") from exc
    except ProviderFailure as exc:
        if exc.code == "provider_timeout":
            raise HTTPException(504, exc.code) from exc
        if exc.temporary:
            headers = {"Retry-After": str(ceil(exc.retry_after))} if exc.retry_after else None
            raise HTTPException(503, exc.code, headers=headers) from exc
        raise HTTPException(502, exc.code) from exc
