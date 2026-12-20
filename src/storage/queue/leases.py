from uuid import UUID

from psycopg.types.json import Jsonb

from contracts.models import (
    LocalVerdict,
    ScoresVerdict,
    Verdict,
)

MAX_ATTEMPTS = 3


async def claim(pool, lease_seconds: int):
    async with pool.connection() as conn:
        await conn.execute(
            """
            UPDATE pg_jobs SET status = 'failed', lease_until = NULL, error = 'lease_expired',
                updated_at = statement_timestamp(), finished_at = statement_timestamp()
            WHERE id IN (
                SELECT id FROM pg_jobs
                WHERE status = 'running' AND lease_until <= now() AND attempts - retry_base >= %s
                FOR UPDATE SKIP LOCKED
            )
            """,
            (MAX_ATTEMPTS,),
        )
        cur = await conn.execute(
            """
            WITH ready AS (
                SELECT id FROM pg_jobs
                WHERE attempts - retry_base < %s AND (
                    (status = 'queued' AND available_at <= now())
                    OR (status = 'running' AND lease_until <= now())
                )
                ORDER BY CASE queue WHEN 'live' THEN 0 ELSE 1 END, available_at, id
                LIMIT 1 FOR UPDATE SKIP LOCKED
            )
            UPDATE pg_jobs AS job
            SET status = 'running', attempts = job.attempts + 1,
                started_at = CASE WHEN job.attempts = 0 THEN statement_timestamp() ELSE job.started_at END,
                updated_at = statement_timestamp(),
                lease_until = now() + make_interval(secs => %s), error = NULL
            FROM ready, pg_message_versions AS msg
            WHERE job.id = ready.id AND msg.id = job.message_version_id
            RETURNING job.id, job.attempts, job.retry_base, msg.payload, msg.rule_id, msg.tenant_id, msg.integration_id, job.queue
            """,
            (MAX_ATTEMPTS, lease_seconds),
        )
        return await cur.fetchone()


async def renew(pool, job_id: UUID, attempt: int, lease_seconds: float) -> bool:
    # Never revive an expired attempt or update status (attempt history trigger).
    async with pool.connection() as conn:
        cur = await conn.execute("""
            UPDATE pg_jobs SET lease_until = clock_timestamp() + make_interval(secs => %s)
            WHERE id = %s AND status = 'running' AND attempts = %s AND lease_until > clock_timestamp()
        """, (lease_seconds, job_id, attempt))
        return cur.rowcount == 1


async def finish(
    pool,
    job_id: UUID,
    attempt: int,
    status: str,
    *,
    verdict: Verdict | ScoresVerdict | LocalVerdict | None = None,
    error: str | None = None,
    retry_delay: float = 0,
) -> bool:
    data = Jsonb(verdict.model_dump(mode="json")) if verdict is not None else None
    async with pool.connection() as conn:
        cur = await conn.execute(
            """
            UPDATE pg_jobs SET status = %s, verdict = %s, error = %s,
                updated_at = statement_timestamp(),
                finished_at = CASE WHEN %s THEN statement_timestamp() END,
                lease_until = NULL, available_at = now() + make_interval(secs => %s)
            WHERE id = %s AND status = 'running' AND attempts = %s AND lease_until > now()
            RETURNING CASE WHEN status = 'queued' AND available_at <= statement_timestamp()
                           THEN pg_notify('pguard_jobs', '') END
            """,
            (status, data, error, status != "queued", retry_delay, job_id, attempt),
        )
        return cur.rowcount == 1
