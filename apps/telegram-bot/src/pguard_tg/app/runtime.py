import asyncio
import logging
import signal
from contextlib import asynccontextmanager
from dataclasses import dataclass

import psycopg
from psycopg_pool import PoolTimeout

from ..clients.common import ApiError
from ..clients.guard import GuardClient
from ..clients.telegram import TelegramClient
from ..db import inbox
from ..db.pool import bot_lock, open_pool
from ..intake import ingest
from ..queue import delivery
from .diagnostics import check_guard, check_telegram, probe

logger = logging.getLogger(__name__)


@asynccontextmanager
async def clients(config, telegram_transport=None, guard_transport=None):
    telegram = TelegramClient(config.bot_token, telegram_transport)
    guard = GuardClient(str(config.settings.service.url), config.api_key, guard_transport)
    try:
        yield telegram, guard
    finally:
        await asyncio.gather(telegram.close(), guard.close())


async def check(config):
    async with clients(config) as (telegram, guard):
        await probe(telegram, guard, config.settings)
    async with open_pool(config.database_url) as pool, pool.connection() as conn:
        row = await (await conn.execute('SELECT bot_id,channel_id,discussion_chat_id FROM polling_state')).fetchone()
        tg = config.settings.telegram
        if row and row != (tg.bot_id, tg.channel_id, tg.discussion_chat_id):
            raise ApiError('polling_identity_mismatch')


@dataclass
class Availability:
    batch: int = 0
    accepting: bool = False
    retry_at: float = 0

    async def refresh(self, guard, settings):
        try:
            self.batch, self.accepting = await check_guard(guard, settings)
        except ApiError as exc:
            self.batch, self.accepting = 0, False
            logger.warning('guard_unavailable code=%s', exc.code)
            self.retry_at = asyncio.get_running_loop().time() + max(30, exc.retry_after)
        else:
            self.retry_at = asyncio.get_running_loop().time() + 30


async def _repeat(step, interval=0.5):
    while True:
        try:
            worked = await step()
        except (psycopg.OperationalError, PoolTimeout):
            logger.warning('storage_unavailable')
            await asyncio.sleep(2)
        except ApiError as exc:
            if not exc.retryable:
                raise
            logger.warning('temporary_failure code=%s', exc.code)
            await asyncio.sleep(max(1, exc.retry_after))
        else:
            await asyncio.sleep(0 if worked else interval)


async def serve(pool, owner, telegram, guard, settings, stop):
    await check_telegram(telegram, settings)
    async with pool.connection() as conn:
        await inbox.bind_chats(conn, settings.telegram)
    state = Availability()

    async def monitor():
        while True:
            async with asyncio.timeout(5):
                await owner.execute('SELECT 1')
            await asyncio.sleep(1)

    async def refresh():
        while True:
            if asyncio.get_running_loop().time() >= state.retry_at:
                await state.refresh(guard, settings)
            await asyncio.sleep(1)

    async def deliver(submit):
        if not state.batch or (submit and not state.accepting):
            return 0
        try:
            if submit:
                return await delivery.submit_once(pool, guard)
            return await delivery.poll_once(pool, guard, settings, state.batch)
        except ApiError as exc:
            # Queue saturation must not stop reading already accepted jobs.
            if not submit or exc.status != 429:
                state.batch = 0
            state.accepting = False
            state.retry_at = asyncio.get_running_loop().time() + max(1 if exc.status == 429 else 30, exc.retry_after)
            logger.warning('delivery_paused code=%s', exc.code)
            return 0

    async def resolve():
        await ingest.resolve_links_once(pool, settings)

    try:
        async with asyncio.TaskGroup() as group:
            tasks = [group.create_task(coro) for coro in (
                monitor(), refresh(), _repeat(lambda: ingest.receive_once(pool, telegram, settings)),
                _repeat(resolve, 5), _repeat(lambda: deliver(True)), _repeat(lambda: deliver(False)),
            )]
            await stop.wait()
            for task in tasks:
                task.cancel()
    except ExceptionGroup as errors:
        first = errors.exceptions[0]
        if isinstance(first, ApiError):
            raise first from None
        raise ApiError('runtime_failed') from None


async def run(config):
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGTERM, stop.set)
    try:
        async with (open_pool(config.database_url) as pool,
                    bot_lock(config.database_url, config.settings.telegram.bot_id) as owner,
                    clients(config) as (telegram, guard)):
            await serve(pool, owner, telegram, guard, config.settings, stop)
    finally:
        loop.remove_signal_handler(signal.SIGTERM)
