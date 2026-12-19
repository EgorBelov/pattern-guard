"""One bounded retention pass over an initialized Pattern Guard database."""
import argparse
import asyncio
import json

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from settings import database_url
from .queue.codec import payload_hash


async def cleanup(conn, *, apply=False, payload_days=7, result_days=30, cache_days=7,
                  analytics_days=365, limit=500):
    if min(payload_days, result_days, cache_days, analytics_days, limit) < 1 or payload_days > result_days:
        raise ValueError("Check retention periods and batch size")
    stats = dict(apply=apply, jobs=0, payloads=0)
    async with conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock(409921317, 4)")
        # For pre-migration results with no dates, start the clock at migration 7.
        cur = await conn.execute("""
            WITH cutoff AS (SELECT applied_at FROM pg_schema_migrations WHERE version=7)
            SELECT j.id, m.id AS mid, m.payload,
                   coalesce(j.finished_at,c.applied_at) < now()-make_interval(days=>%s) AS purge
            FROM pg_jobs j JOIN pg_message_versions m ON j.message_version_id=m.id CROSS JOIN cutoff c
            WHERE j.status IN ('completed','needs_review','failed')
              AND coalesce(j.finished_at,c.applied_at) < now()-make_interval(days=>%s)
              AND (NOT (m.payload ? 'expired_digest')
                   OR coalesce(j.finished_at,c.applied_at) < now()-make_interval(days=>%s))
            ORDER BY j.finished_at NULLS FIRST, j.id LIMIT %s FOR UPDATE OF j,m SKIP LOCKED
        """, (result_days, payload_days, result_days, limit))
        jobs, messages = [], []
        for row in await cur.fetchall():
            if row["purge"]:
                jobs.append(row["id"])
                messages.append(row["mid"])
            else:
                stats["payloads"] += 1
                if apply:
                    digest = Jsonb({"expired_digest": payload_hash(row["payload"])})
                    await conn.execute("UPDATE pg_message_versions SET payload=%s WHERE id=%s", (digest, row["mid"]))
        stats["jobs"] = len(jobs)
        if apply and jobs:
            await conn.execute("""
                INSERT INTO pg_expired_versions
                SELECT tenant_id,integration_id,sha256(convert_to(message_id,'UTF8')),max(version)
                FROM pg_message_versions WHERE id=ANY(%s) GROUP BY tenant_id,integration_id,message_id
                ON CONFLICT (tenant_id,integration_id,message_hash) DO UPDATE
                SET version=greatest(pg_expired_versions.version, excluded.version)
            """, (messages,))
            await conn.execute("DELETE FROM pg_event_receipts WHERE job_id=ANY(%s)", (jobs,))
            await conn.execute("DELETE FROM pg_jobs WHERE id=ANY(%s)", (jobs,))
            await conn.execute("DELETE FROM pg_message_versions WHERE id=ANY(%s)", (messages,))
        for table, field, days in (("pg_signal_cache", "created_at", cache_days),
                                    ("pg_classifications", "recorded_at", analytics_days)):
            query = f"""SELECT ctid FROM {table} WHERE {field} < now()-make_interval(days=>%s)
                        ORDER BY {field} LIMIT %s FOR UPDATE SKIP LOCKED"""
            if apply:
                query = f"DELETE FROM {table} WHERE ctid IN ({query})"
            stats[table] = (await conn.execute(query, (days, limit))).rowcount
    return stats


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    for option, default in (("payload-days", 7), ("result-days", 30), ("cache-days", 7),
                            ("analytics-days", 365), ("limit", 500)):
        parser.add_argument("--" + option, type=int, default=default)
    args = parser.parse_args()
    async with await psycopg.AsyncConnection.connect(database_url(), row_factory=dict_row) as conn:
        print(json.dumps(await cleanup(conn, **vars(args))))


if __name__ == "__main__":
    asyncio.run(main())
