from contextlib import asynccontextmanager

from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool
from pydantic import SecretStr

from .migrate import check_schema


@asynccontextmanager
async def open_pool(database_url: SecretStr):
    async with AsyncConnectionPool(
        database_url.get_secret_value(), open=False, min_size=1, max_size=5,
        kwargs={"autocommit": True, "connect_timeout": 5}, timeout=10,
    ) as pool:
        async with pool.connection() as conn:
            await check_schema(conn)
        yield pool


class BotAlreadyRunning(Exception):
    pass


@asynccontextmanager
async def bot_lock(database_url: SecretStr, bot_id: int):
    # Closing this dedicated connection releases the lock, including on failure.
    async with await AsyncConnection.connect(
        database_url.get_secret_value(), autocommit=True, connect_timeout=5,
    ) as conn:
        cursor = await conn.execute("SELECT pg_try_advisory_lock(%s::bigint)", (bot_id,))
        if not (await cursor.fetchone())[0]:
            raise BotAlreadyRunning("bot_already_running")
        yield conn
