from psycopg.types.json import Jsonb


async def get_cached_signals(pool, key: str, ttl: int) -> dict | None:
    async with pool.connection() as conn:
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


async def put_cached_signals(pool, key: str, signals: dict) -> None:
    async with pool.connection() as conn:
        await conn.execute(
            """
            INSERT INTO pg_signal_cache (key, signals) VALUES (%s, %s)
            ON CONFLICT (key) DO UPDATE SET signals = EXCLUDED.signals, created_at = now()
            """,
            (key, Jsonb(signals)),
        )
