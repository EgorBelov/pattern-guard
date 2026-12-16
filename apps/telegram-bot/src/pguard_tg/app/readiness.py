"""Read-only probe: check recent successful polling and core without calling Telegram."""

import asyncio

import psycopg

from ..clients.common import ApiError
from ..clients.guard import GuardClient
from ..config import ConfigError, load_config
from .diagnostics import check_guard


async def ready():
    config = load_config()
    bot_id = config.settings.telegram.bot_id
    async with await psycopg.AsyncConnection.connect(config.database_url.get_secret_value(), connect_timeout=3) as conn:
        row = await (await conn.execute("""
            SELECT 1 FROM polling_state WHERE bot_id=%s AND last_poll_at > now() - interval '90 seconds'
        """, (bot_id,))).fetchone()
        if not row:
            return False
    service = config.settings.service
    guard = GuardClient(str(service.url), config.api_key)
    try:
        await check_guard(guard, await guard.status(), [service.profile_id])
        return True
    finally:
        await guard.close()


if __name__ == '__main__':
    try:
        raise SystemExit(0 if asyncio.run(ready()) else 1)
    except (ApiError, ConfigError, psycopg.Error, OSError):
        raise SystemExit(1) from None
