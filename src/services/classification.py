from contracts.models import ClassifyRequest
from moderation.classifier import classify_message
from observability.history import History, observed_classification
from services.errors import ServiceError
from storage.rules import load_version


async def classify(state, message: ClassifyRequest):
    pinned = None
    if message.profile_ref:
        if state.storage is None:
            raise ServiceError(503, "Database unavailable")
        async with state.storage.pool.connection() as conn:
            pinned = await load_version(
                conn, state.tenant_id, state.integration_id, message, message.profile_ref.version_id
            )
    history = (
        History(state.storage, state.tenant_id, state.integration_id, "direct") if state.storage else None
    )
    return await observed_classification(
        classify_message,
        state.gateway,
        message,
        state.profiles,
        history=history,
        memo=state.signal_memo,
        pinned=pinned,
    )
