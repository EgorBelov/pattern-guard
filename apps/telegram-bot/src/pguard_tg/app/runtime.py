import asyncio
import logging
import signal
from contextlib import asynccontextmanager
from dataclasses import dataclass

import psycopg
from psycopg_pool import PoolTimeout

from pguard_tg.db.delivery import inbox
from pguard_tg.db.review import actions
from pguard_tg.db.sources import connections
from pguard_tg.timing import utcnow
from pguard_tg.ui import menu, stream
from pguard_tg.ui.review import cards, decisions, digest, panels
from pguard_tg.ui.sources.connections import recheck

from ..cleanup import redact_once
from ..clients.common import ApiError
from ..clients.guard import GuardClient
from ..clients.telegram import TelegramClient
from ..db.pool import bot_lock, open_pool
from ..intake import ingest
from ..queue import delivery, feedback
from .diagnostics import check_guard, check_telegram, probe

logger = logging.getLogger(__name__)


@asynccontextmanager
async def clients(config, telegram_transport=None, guard_transport=None):
    telegram = TelegramClient(config.bot_token, telegram_transport)
    guard = GuardClient(str(config.settings.service.url), config.api_key, guard_transport, rules_key=config.rules_key)
    try:
        yield telegram, guard
    finally:
        await asyncio.gather(telegram.close(), guard.close())


async def check(config):
    async with open_pool(config.database_url) as pool, pool.connection() as conn:
        row = await (await conn.execute('SELECT bot_id FROM polling_state')).fetchone()
        if row and row != (config.settings.telegram.bot_id,):
            raise ApiError('polling_identity_mismatch')
        pairs = await connections.sources(conn)
    async with clients(config) as (telegram, guard):
        await probe(telegram, guard, config.settings, pairs)


@dataclass
class Availability:
    batch: int = 0
    accepting: bool = False
    retry_at: float = 0
    profiles: tuple[str, ...] = ()
    paused_until: float = 0

    async def refresh(self, guard):
        try:
            status = await guard.status()
            batch, accepting = await check_guard(guard, status)
            if asyncio.get_running_loop().time() < self.paused_until:
                return
            self.batch, self.accepting = batch, accepting
            self.profiles = tuple(status.profiles)
        except ApiError as exc:
            self.batch, self.accepting = 0, False
            logger.warning('guard_unavailable code=%s', exc.code)
            self.retry_at = max(self.paused_until, asyncio.get_running_loop().time() + max(30, exc.retry_after))
        else:
            self.retry_at = asyncio.get_running_loop().time() + 30


class Wakeup:
    def __init__(self):
        self.event = asyncio.Event()

    def signal(self):
        self.event.set()
        self.event = asyncio.Event()


async def _repeat(step, interval=0.5, *, wake=None):
    while True:
        event = wake.event if wake else None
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
            if worked:
                await asyncio.sleep(0)
            elif event is None:
                await asyncio.sleep(interval)
            else:
                try:
                    await asyncio.wait_for(event.wait(), interval() if callable(interval) else interval)
                except TimeoutError:
                    pass


async def serve(pool, owner, telegram, guard, settings, stop):
    await check_telegram(telegram, settings)
    try:
        await telegram.setup_description()
    except ApiError as exc:
        logger.warning('description_unavailable code=%s', exc.code)
    async with pool.connection() as conn:
        await inbox.bind_chats(conn, settings)
        await cards.recover(conn)
        await actions.recover(conn, utcnow())
    await recheck(pool, telegram, settings)
    state = Availability()
    installed = {}
    checking = set()
    pacer = cards.CardPacer()
    outgoing, results, notices = Wakeup(), Wakeup(), Wakeup()

    async def receive():
        count = await ingest.receive_once(pool, telegram, settings, guard=guard)
        if count:
            outgoing.signal()
            notices.signal()
        return count

    async def monitor():
        while True:
            async with asyncio.timeout(5):
                await owner.execute('SELECT 1')
            await asyncio.sleep(1)

    async def refresh():
        while True:
            if asyncio.get_running_loop().time() >= state.retry_at:
                await state.refresh(guard)
                outgoing.signal()
                results.signal()
            await asyncio.sleep(1)

    async def deliver(submit):
        if not state.batch or (submit and not state.accepting):
            return 0
        try:
            if submit:
                count = await delivery.submit_once(pool, guard, profiles=state.profiles)
                if count:
                    results.signal()
                return count
            return await delivery.poll_once(pool, guard, settings, state.batch, notify=notices.signal)
        except ApiError as exc:
            # Queue saturation must not stop reading already accepted jobs.
            if not submit or exc.status != 429:
                state.batch = 0
            state.accepting = False
            delay = max(1 if exc.status == 429 else 30, exc.retry_after)
            state.paused_until = max(state.paused_until, asyncio.get_running_loop().time() + delay)
            state.retry_at = state.paused_until
            logger.warning('delivery_paused code=%s', exc.code)
            return 0

    async def verify():
        await asyncio.sleep(60)
        async with pool.connection() as conn:
            await conn.execute('DELETE FROM rule_drafts WHERE expires_at<=now()')
            # Telegram keeps the picker after expiry; its row has no candidate and marks the keyboard to remove.
            await conn.execute("DELETE FROM team_requests WHERE expires_at<=now() AND stage<>'pick'")
        await recheck(pool, telegram, settings)

    async def notify():
        return await cards.notify_once(pool, telegram, settings=settings, checking=checking, pacer=pacer)

    async def resolve():
        await ingest.resolve_links_once(pool, settings)

    try:
        async with asyncio.TaskGroup() as group:
            tasks = [group.create_task(coro) for coro in (
                monitor(), refresh(), _repeat(receive),
                _repeat(verify), *(_repeat(notify, pacer.delay, wake=notices) for _ in range(2)),
                _repeat(lambda: cards.refresh_once(pool, telegram, settings=settings)),
                _repeat(lambda: decisions.execute_once(pool, telegram, guard, settings)),
                _repeat(lambda: feedback.finalize_once(pool)), _repeat(lambda: feedback.send_once(pool, guard)),
                _repeat(lambda: menu.sync(pool, telegram, settings, installed), 5),
                _repeat(lambda: redact_once(pool, telegram), 5),
                _repeat(lambda: panels.result_once(pool, telegram, settings=settings), 1),
                _repeat(lambda: panels.cleanup_once(pool, telegram), 1),
                _repeat(lambda: digest.refresh_once(pool, telegram), 1),
                _repeat(lambda: stream.refresh_once(pool, telegram, settings)),
                _repeat(resolve, 5), *(_repeat(lambda: deliver(True), wake=outgoing) for _ in range(4)),
                _repeat(lambda: deliver(False), wake=results),
            )]
            await stop.wait()
            for task in tasks:
                task.cancel()
    except ExceptionGroup as errors:
        first = errors.exceptions[0]
        if isinstance(first, ApiError):
            raise first from None
        raise ApiError('runtime_failed') from None


async def run(config, *, telegram_transport=None):
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGTERM, stop.set)
    try:
        async with (open_pool(config.database_url) as pool,
                    bot_lock(config.database_url, config.settings.telegram.bot_id) as owner,
                    clients(config, telegram_transport) as (telegram, guard)):
            await serve(pool, owner, telegram, guard, config.settings, stop)
    finally:
        loop.remove_signal_handler(signal.SIGTERM)
