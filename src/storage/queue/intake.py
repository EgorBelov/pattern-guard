from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from contracts.models import (
    MessageEvent,
)
from moderation.profile import ProfileStore

from ..rules import load_version, template_snapshot
from .codec import payload_hash, same_message_payload


class Expired(Exception):
    pass


class QueueFull(Exception):
    pass


class EventConflict(Exception):
    pass


async def check_capacity(limits, conn, queue: str) -> None:
    limit = limits[queue]
    if not limit:
        return
    # Serialize admission, including manual retries. Automatic retries already own a slot.
    await conn.execute("SELECT pg_advisory_xact_lock(409921317, %s)", (2 if queue == "live" else 3,))
    cur = await conn.execute(
        """
        SELECT count(*) AS pending FROM pg_jobs
        WHERE queue = %s AND status IN ('queued','running')
    """,
        (queue,),
    )
    if (await cur.fetchone())["pending"] >= limit:
        raise QueueFull


async def accept(
    pool,
    limits,
    tenant_id: str,
    integration_id: str,
    event: MessageEvent,
    profiles: ProfileStore | None = None,
    *,
    sender: str,
) -> UUID:
    version_key = (tenant_id, integration_id, event.message_id, event.version)
    event_key = (tenant_id, integration_id, event.event_id)
    payload = event.model_dump(mode="json", exclude={"event_id"})

    async with pool.connection() as conn:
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
            cur = await conn.execute(
                """
                SELECT 1 FROM pg_expired_versions WHERE tenant_id=%s AND integration_id=%s
                    AND message_hash=sha256(convert_to(%s, 'UTF8')) AND version >= %s
            """,
                version_key,
            )
            if await cur.fetchone():
                raise Expired
            if event.profile_ref:
                rule_id = event.profile_ref.version_id
                await load_version(conn, tenant_id, integration_id, event, rule_id)
            else:
                template = (profiles or ProfileStore()).resolve(event.profile_id)
                rule_id = await template_snapshot(conn, tenant_id, integration_id, template)
            await conn.execute(
                "UPDATE pg_message_versions SET rule_id=%s WHERE id=%s", (rule_id, message["id"])
            )
            await check_capacity(limits, conn, event.queue)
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
            if not (
                digest == payload_hash(payload)
                if digest
                else same_message_payload(message["payload"], payload)
            ):
                raise EventConflict("message version already has a different payload")

        cur = await conn.execute(
            """
            INSERT INTO pg_jobs (id, message_version_id, queue) VALUES (%s, %s, %s)
            ON CONFLICT (message_version_id) DO NOTHING
            RETURNING id, pg_notify('pguard_jobs', %s)
            """,
            (uuid4(), message["id"], event.queue, sender),
        )
        job = await cur.fetchone()
        if job is None:
            cur = await conn.execute("SELECT id FROM pg_jobs WHERE message_version_id = %s", (message["id"],))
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


async def retry(pool, limits, tenant_id: str, integration_id: str, job_id: UUID, expected: int, *, sender: str) -> bool:
    async with pool.connection() as conn:
        cur = await conn.execute(
            """
            SELECT j.status, j.attempts, j.queue, m.payload ? 'expired_digest' AS expired FROM pg_jobs j
            JOIN pg_message_versions m ON m.id = j.message_version_id
            WHERE j.id = %s AND (m.tenant_id, m.integration_id) = (%s, %s)
            FOR UPDATE OF j, m
        """,
            (job_id, tenant_id, integration_id),
        )
        row = await cur.fetchone()
        if row is None:
            return False
        if row["status"] != "failed" or row["attempts"] != expected:
            raise EventConflict("Expected the current failed attempt")
        if row["expired"]:
            raise Expired
        await check_capacity(limits, conn, row["queue"])
        await conn.execute(
            """
            UPDATE pg_jobs SET status = 'queued', retry_base = attempts, error = NULL,
                finished_at = NULL, available_at = statement_timestamp(), updated_at = statement_timestamp()
            WHERE id = %s
            RETURNING pg_notify('pguard_jobs', %s)
        """,
            (job_id, sender),
        )
        return True
