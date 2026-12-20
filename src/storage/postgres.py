import asyncio
import hashlib
import logging
from pathlib import Path
from uuid import UUID, uuid4

from psycopg import AsyncConnection, Error
from psycopg.rows import dict_row

from contracts.models import (
    Feedback,
    JobResult,
    LocalVerdict,
    MessageEvent,
    QueueCounts,
    QueueStats,
    ScoresVerdict,
    Verdict,
    WorkerCounts,
)
from moderation.profile import ProfileStore
from settings import database_url, env_int

from . import signals as signal_store
from .queue import intake, leases
from .queue.codec import decode_job_result
from .queue.intake import EventConflict


def verified_migrations(root: Path) -> list[str]:
    paths = [root / "schema.sql", *sorted((root / "migrations").glob("*.sql"))]
    expected = (root / "migrations.sha256").read_text(encoding="utf-8").splitlines()
    if len(expected) != len(paths):
        raise RuntimeError("Incomplete migration manifest")
    scripts = []
    for version, (path, entry) in enumerate(zip(paths, expected), 1):
        if version > 1 and not path.name.startswith(f"{version:03d}_"):
            raise RuntimeError(f"Unexpected migration order: {path.name}")
        script = path.read_text(encoding="utf-8")
        digest = hashlib.sha256(script.encode()).hexdigest()
        if entry != f"{digest}  {path.relative_to(root).as_posix()}":
            raise RuntimeError(f"Migration checksum mismatch: {path.name}")
        scripts.append(script)
    return scripts


class Storage:
    def __init__(self) -> None:
        from psycopg_pool import AsyncConnectionPool

        self._sender = uuid4().hex
        self._dsn = database_url()
        self._consumers: set[asyncio.Event] = set()
        self._waiters: dict[UUID, set[asyncio.Event]] = {}
        self.limits = {q: env_int(f"PGUARD_MAX_{q.upper()}_QUEUE_SIZE", 0, 0) for q in ("live", "audit")}
        self.pool = AsyncConnectionPool(
            self._dsn,
            min_size=1,
            max_size=env_int("PGUARD_DB_POOL_MAX", 10, 1),
            timeout=3,
            kwargs={"row_factory": dict_row, "connect_timeout": 3},
            open=False,
        )

    async def open(self) -> None:
        await self.pool.open(wait=True, timeout=3)

    async def close(self) -> None:
        await self.pool.close()

    async def initialize(self) -> None:
        migrations = verified_migrations(Path(__file__).parent)
        async with self.pool.connection() as conn:
            await conn.execute("SELECT pg_advisory_xact_lock(409921317, 1)")
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS pg_schema_migrations (
                    version integer PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now()
                )
            """)
            applied = await (await conn.execute("SELECT version FROM pg_schema_migrations")).fetchall()
            versions = {row["version"] for row in applied}
            if versions != set(range(1, len(versions) + 1)) or len(versions) > len(migrations):
                raise RuntimeError("Unknown or incomplete database migration history")
            for version, script in enumerate(migrations, 1):
                if version not in versions:
                    await conn.execute(script)
                    await conn.execute("INSERT INTO pg_schema_migrations (version) VALUES (%s)", (version,))

    async def health(self) -> None:
        async with self.pool.connection() as conn:
            await conn.execute("SELECT 1 FROM pg_jobs LIMIT 1")

    async def accept(self, tenant_id: str, integration_id: str, event: MessageEvent,
                     profiles: ProfileStore | None = None) -> UUID:
        job = await intake.accept(
            self.pool, self.limits, tenant_id, integration_id, event, profiles, sender=self._sender,
        )
        self.wake_consumers()
        return job

    def wake_consumers(self, *, all_idle: bool = False) -> None:
        # Notifications only shorten the wait. The database decides who owns a job.
        while self._consumers:
            self._consumers.pop().set()
            if not all_idle:
                break

    async def listen_for_jobs(self) -> None:
        """One session outside the pool. Recheck the queue after each subscription."""
        delay = 1
        while True:
            try:
                async with await AsyncConnection.connect(
                    self._dsn, autocommit=True, connect_timeout=3, application_name="pguard-listener",
                ) as conn:
                    await conn.execute("LISTEN pguard_jobs")
                    delay = 1
                    # A commit between a failed connection and LISTEN has no notification.
                    self.wake_consumers(all_idle=True)
                    async for notice in conn.notifies():
                        if notice.payload != self._sender:
                            self.wake_consumers()
            except (Error, OSError):
                logging.getLogger(__name__).warning("Queue listener disconnected, polling continues")
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30)

    async def claim_or_wait(self, lease_seconds: int, stopping: asyncio.Event):
        ready = asyncio.Event()
        self._consumers.add(ready)
        try:
            job = await self.claim(lease_seconds)
            if job is None and not stopping.is_set():
                await ready.wait()
            return job
        finally:
            self._consumers.discard(ready)

    async def result(self, tenant_id: str, integration_id: str, job_id: UUID) -> JobResult | None:
        return (await self.results(tenant_id, integration_id, [job_id])).get(job_id)

    async def results(self, tenant_id: str, integration_id: str, job_ids: list[UUID]) -> dict[UUID, JobResult]:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                """
                SELECT job.id AS job_id, msg.message_id, msg.version,
                       job.status, job.attempts, job.verdict, job.error,
                       job.created_at, job.started_at, job.finished_at, job.updated_at,
                       NOT EXISTS (
                           SELECT 1 FROM pg_message_versions AS newer
                           WHERE (newer.tenant_id, newer.integration_id, newer.message_id)
                                 = (msg.tenant_id, msg.integration_id, msg.message_id)
                             AND newer.version > msg.version
                       ) AND NOT EXISTS (
                           SELECT 1 FROM pg_expired_versions e
                           WHERE e.tenant_id=msg.tenant_id AND e.integration_id=msg.integration_id
                             AND e.message_hash=sha256(convert_to(msg.message_id,'UTF8')) AND e.version>msg.version
                       ) AS is_current
                FROM pg_jobs AS job JOIN pg_message_versions AS msg ON msg.id = job.message_version_id
                WHERE job.id = ANY(%s) AND (msg.tenant_id, msg.integration_id) = (%s, %s)
                """,
                (job_ids, tenant_id, integration_id),
            )
            return {row["job_id"]: decode_job_result(row) for row in await cur.fetchall()}

    async def wait_results(self, tenant_id, integration_id, job_ids, timeout):
        # Subscribe before reading: a commit during the SELECT must not be missed.
        changed = asyncio.Event()
        keys = set(job_ids)
        for key in keys:
            self._waiters.setdefault(key, set()).add(changed)
        try:
            loop = asyncio.get_running_loop()
            deadline = loop.time() + timeout
            while True:
                changed.clear()
                rows = await self.results(tenant_id, integration_id, job_ids)
                remaining = deadline - loop.time()
                if (remaining <= 0 or len(rows) != len(keys) or
                        any(not r.is_current or r.status not in ('running', 'queued') for r in rows.values())):
                    return rows
                try:
                    # Standalone workers cannot signal this process.
                    await asyncio.wait_for(changed.wait(), min(remaining, 0.5))
                except TimeoutError:
                    pass
        finally:
            for key in keys:
                self._waiters[key].discard(changed)
                if not self._waiters[key]:
                    del self._waiters[key]

    async def retry(self, tenant_id: str, integration_id: str, job_id: UUID, expected: int) -> bool:
        accepted = await intake.retry(
            self.pool, self.limits, tenant_id, integration_id, job_id, expected, sender=self._sender,
        )
        if accepted:
            self.wake_consumers()
        return accepted

    async def claim(self, lease_seconds: int):
        return await leases.claim(self.pool,lease_seconds)

    async def renew(self, job_id: UUID, attempt: int, lease_seconds: float) -> bool:
        return await leases.renew(self.pool, job_id, attempt, lease_seconds)

    async def finish(
        self, job_id: UUID, attempt: int, status: str, *,
        verdict: Verdict | ScoresVerdict | LocalVerdict | None = None, error: str | None = None, retry_delay: float = 0,
    ) -> bool:
        saved = await leases.finish(self.pool,job_id,attempt,status,verdict=verdict,error=error,retry_delay=retry_delay)
        if saved and status != 'queued':
            for changed in self._waiters.get(job_id, ()):
                changed.set()
        return saved

    async def get_cached_signals(self, key: str, ttl: int) -> dict | None:
        return await signal_store.get_cached_signals(self.pool,key,ttl)

    async def put_cached_signals(self, key: str, signals: dict) -> None:
        await signal_store.put_cached_signals(self.pool,key,signals)

    async def heartbeat(self, worker_id: UUID, cooldown: float) -> None:
        async with self.pool.connection() as conn:
            await conn.execute("""
                INSERT INTO pg_worker_heartbeats (id, expires_at, paused_until)
                VALUES (%s, now() + interval '15 seconds', now() + make_interval(secs => %s))
                ON CONFLICT (id) DO UPDATE SET expires_at = excluded.expires_at,
                    paused_until = excluded.paused_until
            """, (worker_id, cooldown))
            await conn.execute("DELETE FROM pg_worker_heartbeats WHERE expires_at <= now()")

    async def unregister(self, worker_id: UUID) -> None:
        async with self.pool.connection() as conn:
            await conn.execute("DELETE FROM pg_worker_heartbeats WHERE id = %s", (worker_id,))

    async def worker_counts(self) -> WorkerCounts:
        # All consumers claim from the same pool across tenants and integrations.
        async with self.pool.connection() as conn:
            cur = await conn.execute("""
                SELECT count(*) FILTER (WHERE paused_until <= now()) AS active,
                       count(*) FILTER (WHERE paused_until > now()) AS paused
                FROM pg_worker_heartbeats WHERE expires_at > now()
            """)
            return WorkerCounts(**await cur.fetchone())

    async def queue_stats(self, tenant_id: str, integration_id: str) -> QueueStats:
        async with self.pool.connection() as conn:
            cur = await conn.execute("""
                SELECT q.name,
                       count(*) FILTER (WHERE status = 'queued') AS queued,
                       count(*) FILTER (WHERE status = 'running') AS running,
                       extract(epoch FROM now() - min(created_at)
                           FILTER (WHERE status = 'queued')) AS oldest_queued_seconds,
                       count(*) FILTER (WHERE status = 'completed') AS completed_1h,
                       count(*) FILTER (WHERE status = 'failed') AS failed_1h,
                       count(*) FILTER (WHERE status = 'needs_review') AS needs_review_1h,
                       (SELECT j.finished_at FROM pg_jobs j
                        JOIN pg_message_versions m ON m.id = j.message_version_id
                        WHERE j.queue = q.name AND j.status = 'completed' AND j.finished_at IS NOT NULL
                          AND (m.tenant_id, m.integration_id) = (%s, %s)
                        ORDER BY j.finished_at DESC LIMIT 1) AS last_completed_at
                FROM (VALUES ('live'), ('audit')) AS q(name)
                LEFT JOIN (
                    SELECT queue, status, created_at FROM pg_jobs j
                    JOIN pg_message_versions m ON m.id = j.message_version_id
                    WHERE (m.tenant_id, m.integration_id) = (%s, %s)
                      AND (status IN ('queued', 'running') OR finished_at >= now() - interval '1 hour')
                ) AS recent ON recent.queue = q.name
                GROUP BY q.name
            """, (tenant_id, integration_id, tenant_id, integration_id))
            queues = {}
            for row in await cur.fetchall():
                name = row.pop("name")
                queues[name] = QueueCounts(**row)
        return QueueStats(**queues, workers=await self.worker_counts())

    async def feedback(self, tenant: str, integration: str, item: Feedback) -> bool:
        scope = (tenant, integration, item.feedback_id)
        async with self.pool.connection() as conn:
            cur = await conn.execute("""
                SELECT j.status, m.version FROM pg_jobs j
                JOIN pg_message_versions m ON m.id=j.message_version_id
                WHERE j.id=%s AND m.tenant_id=%s AND m.integration_id=%s FOR SHARE OF j
            """, (item.job_id, tenant, integration))
            row = await cur.fetchone()
            if row is None:
                return False
            if row["version"] != item.version or row["status"] not in ("completed", "needs_review"):
                raise EventConflict("feedback_job_conflict")
            cur = await conn.execute("""
                INSERT INTO pg_feedback (tenant_id,integration_id,feedback_id,job_id,version,
                                         decision,action_status,reason,source)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING
            """, (*scope, item.job_id, item.version, item.decision, item.action_status, item.reason, item.source))
            if not cur.rowcount:
                cur = await conn.execute("""
                    SELECT feedback_id,job_id,version,decision,action_status,reason,source
                    FROM pg_feedback WHERE tenant_id=%s AND integration_id=%s AND feedback_id=%s
                """, scope)
                if await cur.fetchone() != item.model_dump():
                    raise EventConflict("feedback_id_conflict")
            return True
