import asyncio
import hashlib
import json
from pathlib import Path
from uuid import UUID, uuid4

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from contracts.models import (
    LEGACY_SIGNAL_SCHEMA_VERSIONS, LEGACY_VERDICT_SCHEMA_VERSIONS,
    Feedback, JobResult, LocalVerdict, MessageEvent, MessageVersion, QueueCounts, QueueStats, WorkerCounts, StoredSignals, ScoresVerdict, Verdict,
)
from moderation.profile import ProfileStore
from settings import database_url, env_int

from .rules import load_version, template_snapshot

MAX_ATTEMPTS = 3
LEGACY_DEFAULT_PROFILE_DIGEST = "b7fb6518b83f"


class Expired(Exception):
    pass


def payload_hash(payload: dict) -> str:
    normalized = MessageVersion.model_validate(payload).model_dump(mode="json")
    if normalized["profile_ref"] is None:
        del normalized["profile_ref"]  # Preserve hashes written before migration 008.
    return hashlib.sha256(json.dumps(normalized, sort_keys=True).encode()).hexdigest()


class QueueFull(Exception):
    pass


class EventConflict(Exception):
    pass


def same_message_payload(stored: dict, incoming: dict) -> bool:
    # Compare through the current defaults so v1 payloads can be redelivered.
    return MessageVersion.model_validate(stored).model_dump(mode="json") == incoming


def decode_job_result(row: dict) -> JobResult:
    verdict = row.get("verdict")
    if verdict is not None:
        version = verdict.get("schema_version")
        signals = verdict.get("signals")
        missing = {code: None for code, old_versions in LEGACY_SIGNAL_SCHEMA_VERSIONS.items()
                   if isinstance(signals, dict) and code in StoredSignals.model_fields
                   and version in old_versions and code not in signals}
        if version in LEGACY_VERDICT_SCHEMA_VERSIONS or missing:
            verdict = dict(verdict)
            if version in LEGACY_VERDICT_SCHEMA_VERSIONS:
                verdict.setdefault("prompt_version", "2")
            if version == "1":
                # v1 always used the policy now represented by the built-in default.
                verdict.pop("policy_version", None)
                verdict.setdefault("profile_id", "default")
                verdict.setdefault("profile_digest", LEGACY_DEFAULT_PROFILE_DIGEST)
            if missing:
                verdict["signals"] = {**signals, **missing}
            row = {**row, "verdict": verdict}
    return JobResult.model_validate(row)


class Storage:
    def __init__(self) -> None:
        from psycopg_pool import AsyncConnectionPool

        self._waiters: dict[UUID, set[asyncio.Event]] = {}
        self.limits = {q: env_int(f"PGUARD_MAX_{q.upper()}_QUEUE_SIZE", 0, 0) for q in ("live", "audit")}
        self.pool = AsyncConnectionPool(
            database_url(),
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
        root = Path(__file__).parent
        migrations = [root / "schema.sql", *sorted((root / "migrations").glob("*.sql"))]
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
            for version, path in enumerate(migrations, 1):
                if version > 1 and not path.name.startswith(f"{version:03d}_"):
                    raise RuntimeError(f"Unexpected migration order: {path.name}")
                if version not in versions:
                    await conn.execute(path.read_text(encoding="utf-8"))
                    await conn.execute("INSERT INTO pg_schema_migrations (version) VALUES (%s)", (version,))

    async def health(self) -> None:
        async with self.pool.connection() as conn:
            await conn.execute("SELECT 1 FROM pg_jobs LIMIT 1")

    async def check_capacity(self, conn, queue: str) -> None:
        limit = self.limits[queue]
        if not limit:
            return
        # Serialize admission, including manual retries. Automatic retries already own a slot.
        await conn.execute("SELECT pg_advisory_xact_lock(409921317, %s)", (2 if queue == "live" else 3,))
        cur = await conn.execute("""
            SELECT count(*) AS pending FROM pg_jobs
            WHERE queue = %s AND status IN ('queued','running')
        """, (queue,))
        if (await cur.fetchone())["pending"] >= limit:
            raise QueueFull

    async def accept(self, tenant_id: str, integration_id: str, event: MessageEvent,
                     profiles: ProfileStore | None = None) -> UUID:
        version_key = (tenant_id, integration_id, event.message_id, event.version)
        event_key = (tenant_id, integration_id, event.event_id)
        payload = event.model_dump(mode="json", exclude={"event_id"})

        async with self.pool.connection() as conn:
            cur = await conn.execute(
                """
                INSERT INTO pg_message_versions (tenant_id, integration_id, message_id, version, id, payload)
                VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (tenant_id, integration_id, message_id, version) DO NOTHING
                RETURNING id
                """,
                (*version_key, uuid4(), Jsonb(payload)),
            )
            message = await cur.fetchone()
            if message is not None:
                cur = await conn.execute("""
                    SELECT 1 FROM pg_expired_versions WHERE tenant_id=%s AND integration_id=%s
                        AND message_hash=sha256(convert_to(%s, 'UTF8')) AND version >= %s
                """, version_key)
                if await cur.fetchone():
                    raise Expired
                if event.profile_ref:
                    rule_id = event.profile_ref.version_id
                    await load_version(conn, tenant_id, integration_id, event, rule_id)
                else:
                    template = (profiles or ProfileStore()).resolve(event.profile_id)
                    rule_id = await template_snapshot(conn, tenant_id, integration_id, template)
                await conn.execute("UPDATE pg_message_versions SET rule_id=%s WHERE id=%s", (rule_id, message["id"]))
                await self.check_capacity(conn, event.queue)
            else:
                cur = await conn.execute(
                    """
                    SELECT id, payload FROM pg_message_versions
                    WHERE (tenant_id, integration_id, message_id, version) = (%s, %s, %s, %s) FOR SHARE
                    """,
                    version_key,
                )
                message = await cur.fetchone()
                if message is None:
                    raise Expired
                digest = message["payload"].get("expired_digest")
                if not (digest == payload_hash(payload) if digest else same_message_payload(message["payload"], payload)):
                    raise EventConflict("message version already has a different payload")

            cur = await conn.execute(
                """
                INSERT INTO pg_jobs (id, message_version_id, queue) VALUES (%s, %s, %s)
                ON CONFLICT (message_version_id) DO NOTHING RETURNING id
                """,
                (uuid4(), message["id"], event.queue),
            )
            job = await cur.fetchone()
            if job is None:
                cur = await conn.execute(
                    "SELECT id FROM pg_jobs WHERE message_version_id = %s", (message["id"],)
                )
                job = await cur.fetchone()

            cur = await conn.execute(
                """
                INSERT INTO pg_event_receipts (tenant_id, integration_id, event_id, job_id)
                VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING
                """,
                (*event_key, job["id"]),
            )
            if not cur.rowcount:
                cur = await conn.execute(
                    """
                    SELECT job_id FROM pg_event_receipts
                    WHERE (tenant_id, integration_id, event_id) = (%s, %s, %s)
                    """,
                    event_key,
                )
                receipt = await cur.fetchone()
                if receipt["job_id"] != job["id"]:
                    raise EventConflict("event_id already refers to another message version")
            return job["id"]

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
        async with self.pool.connection() as conn:
            cur = await conn.execute("""
                SELECT j.status, j.attempts, j.queue, m.payload ? 'expired_digest' AS expired FROM pg_jobs j
                JOIN pg_message_versions m ON m.id = j.message_version_id
                WHERE j.id = %s AND (m.tenant_id, m.integration_id) = (%s, %s)
                FOR UPDATE OF j, m
            """, (job_id, tenant_id, integration_id))
            row = await cur.fetchone()
            if row is None:
                return False
            if row["status"] != "failed" or row["attempts"] != expected:
                raise EventConflict("Expected the current failed attempt")
            if row["expired"]:
                raise Expired
            await self.check_capacity(conn, row["queue"])
            await conn.execute("""
                UPDATE pg_jobs SET status = 'queued', retry_base = attempts, error = NULL,
                    finished_at = NULL, available_at = statement_timestamp(), updated_at = statement_timestamp()
                WHERE id = %s
            """, (job_id,))
            return True

    async def claim(self, lease_seconds: int):
        async with self.pool.connection() as conn:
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

    async def finish(
        self, job_id: UUID, attempt: int, status: str, *,
        verdict: Verdict | ScoresVerdict | LocalVerdict | None = None, error: str | None = None, retry_delay: float = 0,
    ) -> bool:
        data = Jsonb(verdict.model_dump(mode="json")) if verdict is not None else None
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                """
                UPDATE pg_jobs SET status = %s, verdict = %s, error = %s,
                    updated_at = statement_timestamp(),
                    finished_at = CASE WHEN %s THEN statement_timestamp() END,
                    lease_until = NULL, available_at = now() + make_interval(secs => %s)
                WHERE id = %s AND status = 'running' AND attempts = %s AND lease_until > now()
                """,
                (status, data, error, status != "queued", retry_delay, job_id, attempt),
            )
            saved = cur.rowcount == 1
        if saved and status != 'queued':
            for changed in self._waiters.get(job_id, ()):
                changed.set()
        return saved

    async def get_cached_signals(self, key: str, ttl: int) -> dict | None:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                """
                SELECT signals, (%s > 0 AND created_at <= now() - make_interval(secs => %s)) AS expired
                FROM pg_signal_cache WHERE key = %s
                """,
                (ttl, ttl, key),
            )
            row = await cur.fetchone()
            if row is None:
                return None
            if not row["expired"]:
                return row["signals"]
            await conn.execute(
                """
                DELETE FROM pg_signal_cache
                WHERE key = %s AND created_at <= now() - make_interval(secs => %s)
                """,
                (key, ttl),
            )
            return None

    async def put_cached_signals(self, key: str, signals: dict) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                """
                INSERT INTO pg_signal_cache (key, signals) VALUES (%s, %s)
                ON CONFLICT (key) DO UPDATE SET signals = EXCLUDED.signals, created_at = now()
                """,
                (key, Jsonb(signals)),
            )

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
