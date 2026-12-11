from fastapi import APIRouter, HTTPException, Request
from psycopg import OperationalError

from contracts.models import MAX_BATCH
from moderation.profile import UnknownProfile


router = APIRouter()


@router.get("/profiles")
async def profiles(request: Request) -> list[str]:
    return request.app.state.profiles.ids()


@router.get("/profiles/{profile_id}")
async def profile(profile_id: str, request: Request) -> dict:
    try:
        loaded = request.app.state.profiles.resolve(profile_id)
    except UnknownProfile:
        raise HTTPException(404, "profile_not_found") from None
    return {"id": loaded.id, "digest": loaded.digest, "profile": loaded.profile.model_dump(mode="json")}


@router.get("/integration/status")
async def integration_status(request: Request) -> dict:
    state = request.app.state
    status = dict(queue_enabled=state.database_configured, database_available=False, workers_active=0,
                  workers_paused=0, accepting_messages=False, profiles=state.profiles.ids(), max_batch_size=MAX_BATCH)
    if state.storage is not None:
        try:
            workers = await state.storage.worker_counts()
            async with state.storage.pool.connection() as conn:
                cur = await conn.execute("""
                    SELECT queue, count(*) AS n FROM pg_jobs
                    WHERE status IN ('queued','running') GROUP BY queue
                """)
                counts = {row["queue"]: row["n"] for row in await cur.fetchall()}
        except OperationalError:
            return status
        accepting = {q: not limit or counts.get(q, 0) < limit for q, limit in state.storage.limits.items()}
        status.update(database_available=True, workers_active=workers.active, workers_paused=workers.paused,
                      accepting_messages=accepting["live"], accepting_by_queue=accepting)
    return status
