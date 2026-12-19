from psycopg import OperationalError

from contracts.models import MAX_BATCH
from moderation.profile import UnknownProfile
from services.errors import ServiceError
from storage.analytics import queue_depths


def profile(profiles, profile_id):
    try:
        loaded = profiles.resolve(profile_id)
    except UnknownProfile:
        raise ServiceError(404, "profile_not_found") from None
    return {"id": loaded.id, "digest": loaded.digest, "profile": loaded.profile.model_dump(mode="json")}


async def integration_status(state):
    status = dict(
        queue_enabled=state.database_configured,
        database_available=False,
        workers_active=0,
        workers_paused=0,
        accepting_messages=False,
        profiles=state.profiles.ids(),
        max_batch_size=MAX_BATCH,
    )
    if state.storage is not None:
        try:
            workers = await state.storage.worker_counts()
            counts = await queue_depths(state.storage)
        except OperationalError:
            return status
        accepting = {q: not limit or counts.get(q, 0) < limit for q, limit in state.storage.limits.items()}
        status.update(
            database_available=True,
            workers_active=workers.active,
            workers_paused=workers.paused,
            accepting_messages=accepting["live"],
            accepting_by_queue=accepting,
        )
    return status


def gateway_stats(gateway):
    return {**gateway.stats.snapshot(), "concurrency": gateway.limiter.snapshot()}


async def queue_statistics(storage, state):
    return await storage.queue_stats(state.tenant_id, state.integration_id)
