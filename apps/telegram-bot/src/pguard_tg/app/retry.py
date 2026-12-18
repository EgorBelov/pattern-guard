from uuid import UUID

from ..clients.common import ApiError
from ..clients.guard import GuardClient
from ..config import Config
from ..db.pool import open_pool


async def _local(conn, bot_id, job_id, attempts):
    # The pool uses autocommit. Only the final check and update share a transaction.
    cur = await conn.execute('''
        SELECT s.chat_id, s.message_id, s.version, s.result->'attempts'
        FROM submissions s JOIN messages m USING(chat_id,message_id,version)
        JOIN message_heads h USING(chat_id,message_id,version)
        JOIN intake_routes r ON r.chat_id=m.chat_id AND r.kind=m.kind AND r.enabled
        WHERE m.link_status IN ('post','linked','chat') AND m.skip_reason IS NULL
          AND s.job_id=%s AND s.status='failed'
          AND m.expires_at>clock_timestamp() AND EXISTS (SELECT 1 FROM polling_state WHERE bot_id=%s)
        FOR UPDATE OF h,s
    ''', (job_id, bot_id))
    row = await cur.fetchone()
    if not row or row[3] != attempts:
        raise ApiError('retry_not_eligible')
    return f'{row[0]}:{row[1]}', row[2]


async def _current(guard, job_id, identity):
    job = await guard.get_job(job_id)
    if not job.is_current or (job.message_id, job.version) != identity:
        raise ApiError('retry_not_current')
    return job


async def retry_failed(conn, guard: GuardClient, bot_id: int, job_id: UUID, attempts: int):
    identity = await _local(conn, bot_id, job_id, attempts)
    job = await _current(guard, job_id, identity)
    if job.status != 'failed' or job.attempts != attempts:
        raise ApiError('retry_not_eligible')
    # A Telegram edit may have arrived during GET. Never hold a lock across HTTP.
    await _local(conn, bot_id, job_id, attempts)
    try:
        await guard.retry(job_id, attempts)
    except ApiError as exc:
        if exc.status not in (0, 409) and exc.status < 500:
            raise
        # A concurrent retry or lost response can leave the same UUID already queued.
        job = await _current(guard, job_id, identity)
        if job.attempts < attempts or (job.attempts == attempts and job.status == 'failed'):
            raise

    async with conn.transaction():
        await _local(conn, bot_id, job_id, attempts)
        await conn.execute('''
            UPDATE submissions SET status='submitted', attempts=0, next_at=now(), submitted_at=now(),
                finished_at=NULL, result=NULL, last_error=NULL, lease_token=NULL, lease_until=NULL
            WHERE job_id=%s
        ''', (job_id,))


async def retry_job(config: Config, job_id: UUID, attempts: int):
    async with open_pool(config.database_url) as pool, pool.connection() as conn:
        guard = GuardClient(str(config.settings.service.url), config.api_key)
        try:
            await retry_failed(conn, guard, config.settings.telegram.bot_id, job_id, attempts)
        finally:
            await guard.close()
