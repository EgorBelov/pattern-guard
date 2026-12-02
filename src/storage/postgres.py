import os
from pathlib import Path
from uuid import UUID, uuid4

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from contracts.models import JobResult, MessageEvent, MessageVersion, Verdict

MAX_ATTEMPTS = 3
LEGACY_DEFAULT_PROFILE_DIGEST = "b7fb6518b83f"


class EventConflict(Exception):
    pass


def same_message_payload(stored: dict, incoming: dict) -> bool:
    # Compare through the current defaults so v1 payloads can be redelivered.
    return MessageVersion.model_validate(stored).model_dump(mode="json") == incoming


def decode_job_result(row: dict) -> JobResult:
    verdict = row.get("verdict")
    if verdict is not None and verdict.get("schema_version") == "1":
        # v1 always used the policy now represented by the built-in default.
        verdict = dict(verdict)
        verdict.pop("policy_version", None)
        verdict.setdefault("profile_id", "default")
        verdict.setdefault("profile_digest", LEGACY_DEFAULT_PROFILE_DIGEST)
        row = {**row, "verdict": verdict}
    return JobResult.model_validate(row)


class Storage:
    def __init__(self) -> None:
        self.dsn = os.environ["DATABASE_URL"]

    async def connect(self):
        return await AsyncConnection.connect(self.dsn, connect_timeout=3, row_factory=dict_row)

    async def initialize(self) -> None:
        sql = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
        async with await self.connect() as conn:
            await conn.execute("SELECT pg_advisory_xact_lock(409921317, 1)")
            await conn.execute(sql)

    async def health(self) -> None:
        async with await self.connect() as conn:
            await conn.execute("SELECT 1 FROM pg_jobs LIMIT 1")

    async def accept(self, tenant_id: str, integration_id: str, event: MessageEvent) -> UUID:
        version_key = (tenant_id, integration_id, event.message_id, event.version)
        event_key = (tenant_id, integration_id, event.event_id)
        payload = event.model_dump(mode="json", exclude={"event_id"})

        async with await self.connect() as conn:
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
            if message is None:
                cur = await conn.execute(
                    """
                    SELECT id, payload FROM pg_message_versions
                    WHERE (tenant_id, integration_id, message_id, version) = (%s, %s, %s, %s)
                    """,
                    version_key,
                )
                message = await cur.fetchone()
                if not same_message_payload(message["payload"], payload):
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
        async with await self.connect() as conn:
            cur = await conn.execute(
                """
                SELECT job.id AS job_id, msg.message_id, msg.version,
                       job.status, job.attempts, job.verdict, job.error,
                       NOT EXISTS (
                           SELECT 1 FROM pg_message_versions AS newer
                           WHERE (newer.tenant_id, newer.integration_id, newer.message_id)
                                 = (msg.tenant_id, msg.integration_id, msg.message_id)
                             AND newer.version > msg.version
                       ) AS is_current
                FROM pg_jobs AS job JOIN pg_message_versions AS msg ON msg.id = job.message_version_id
                WHERE job.id = %s AND (msg.tenant_id, msg.integration_id) = (%s, %s)
                """,
                (job_id, tenant_id, integration_id),
            )
            row = await cur.fetchone()
            return decode_job_result(row) if row is not None else None

    async def claim(self, lease_seconds: int):
        async with await self.connect() as conn:
            await conn.execute(
                """
                UPDATE pg_jobs SET status = 'failed', lease_until = NULL, error = 'lease_expired'
                WHERE id IN (
                    SELECT id FROM pg_jobs
                    WHERE status = 'running' AND lease_until <= now() AND attempts >= %s
                    FOR UPDATE SKIP LOCKED
                )
                """,
                (MAX_ATTEMPTS,),
            )
            cur = await conn.execute(
                """
                WITH ready AS (
                    SELECT id FROM pg_jobs
                    WHERE attempts < %s AND (
                        (status = 'queued' AND available_at <= now())
                        OR (status = 'running' AND lease_until <= now())
                    )
                    ORDER BY CASE queue WHEN 'live' THEN 0 ELSE 1 END, available_at, id
                    LIMIT 1 FOR UPDATE SKIP LOCKED
                )
                UPDATE pg_jobs AS job
                SET status = 'running', attempts = job.attempts + 1,
                    lease_until = now() + make_interval(secs => %s), error = NULL
                FROM ready, pg_message_versions AS msg
                WHERE job.id = ready.id AND msg.id = job.message_version_id
                RETURNING job.id, job.attempts, msg.payload
                """,
                (MAX_ATTEMPTS, lease_seconds),
            )
            return await cur.fetchone()

    async def finish(
        self, job_id: UUID, attempt: int, status: str, *,
        verdict: Verdict | None = None, error: str | None = None, retry_delay: float = 0,
    ) -> bool:
        data = Jsonb(verdict.model_dump(mode="json")) if verdict is not None else None
        async with await self.connect() as conn:
            cur = await conn.execute(
                """
                UPDATE pg_jobs SET status = %s, verdict = %s, error = %s,
                    lease_until = NULL, available_at = now() + make_interval(secs => %s)
                WHERE id = %s AND status = 'running' AND attempts = %s AND lease_until > now()
                """,
                (status, data, error, retry_delay, job_id, attempt),
            )
            return cur.rowcount == 1
