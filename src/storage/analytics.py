from psycopg.types.json import Jsonb

from .postgres import Storage

FILTER = """
    WITH events AS (
        SELECT * FROM pg_classifications
        WHERE tenant_id=%s AND integration_id=%s AND recorded_at >= now() - make_interval(hours => %s)
        AND source=coalesce(%s, source) AND profile_id=coalesce(%s, profile_id)
    )
"""


async def record_classification(storage: Storage, tenant, integration, source, profile,
                                outcome, cache_hit, local_rule, signals, calls) -> None:
    async with storage.pool.connection() as conn:
        await conn.execute("""
            INSERT INTO pg_classifications(tenant_id,integration_id,source,profile_id,
                outcome,cache_hit,local_rule,signals,calls)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
        """, (tenant, integration, source, profile, outcome, cache_hit, local_rule, signals, Jsonb(calls)))


async def summary(storage: Storage, params: tuple) -> dict:
    async with storage.pool.connection() as conn:
        cur = await conn.execute(
            FILTER
            + """
            SELECT count(*) classifications, count(*) FILTER (WHERE outcome='allow') allowed,
                   count(*) FILTER (WHERE outcome='review') review,
                   count(*) FILTER (WHERE outcome='error') errors,
                   count(*) FILTER (WHERE cache_hit) cache_hits, count(*) FILTER (WHERE local_rule) local_rules
            FROM events
        """,
            params,
        )
        return await cur.fetchone()


async def signals(storage: Storage, params: tuple) -> dict:
    async with storage.pool.connection() as conn:
        cur = await conn.execute(
            FILTER
            + """
            SELECT code, count(*) AS n FROM events, unnest(signals) AS code GROUP BY code
        """,
            params,
        )
        return {row["code"]: row["n"] for row in await cur.fetchall()}


async def usage(storage: Storage, params: tuple, model: str | None = None) -> dict:
    async with storage.pool.connection() as conn:
        cur = await conn.execute(
            FILTER
            + """
            SELECT c.provider, c.model, c.stage, count(*) AS calls, count(*)-count(c.cost) unpriced_calls,
                   coalesce(sum(c.cost), 0) known_cost_usd,
                   sum(c.prompt_tokens) prompt_tokens, sum(c.completion_tokens) completion_tokens,
                   sum(c.cached_prompt_tokens) cached_prompt_tokens
            FROM events, jsonb_to_recordset(calls) AS c(provider text, model text, stage text,
                cost double precision, prompt_tokens bigint, completion_tokens bigint, cached_prompt_tokens bigint)
            WHERE c.model=coalesce(%s,c.model) GROUP BY c.provider,c.model,c.stage ORDER BY 1,2,3
        """,
            (*params, model),
        )
        rows = await cur.fetchall()
    return usage_totals(rows)


def usage_totals(rows: list[dict]) -> dict:
    known = sum(row["known_cost_usd"] for row in rows)
    missing = sum(row["unpriced_calls"] for row in rows)
    return dict(
        calls=sum(row["calls"] for row in rows),
        unpriced_calls=missing,
        known_cost_usd=known,
        estimated_cost_usd=None if missing else known,
        breakdown=rows,
    )


async def queue_depths(storage: Storage) -> dict[str, int]:
    async with storage.pool.connection() as conn:
        cur = await conn.execute("""
            SELECT queue, count(*) AS n FROM pg_jobs
            WHERE status IN ('queued','running') GROUP BY queue
        """)
        return {row["queue"]: row["n"] for row in await cur.fetchall()}
