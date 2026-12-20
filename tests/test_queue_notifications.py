"""Cross-session queue hints, all using the dedicated test database."""
import asyncio
import os
import unittest
from contextlib import asynccontextmanager, suppress
from unittest.mock import patch
from uuid import uuid4

import httpx
import psycopg

from contracts.models import MessageEvent
from llm.config import LLMSettings
from llm.gateway import Gateway
from moderation.profile import ProfileStore
from storage.postgres import Storage
from storage.queue import intake
from worker.runner import background_worker


DSN = os.getenv("PGUARD_TEST_DATABASE_URL")


@unittest.skipUnless(DSN, "requires an isolated PostgreSQL database")
class QueueNotifications(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(patch.dict(os.environ, DATABASE_URL=DSN, PGUARD_DB_POOL_MAX="1",
                                     PGUARD_WORKER_CONCURRENCY="3", LLM_PROVIDER="mock"))
        self.sender, self.receiver = Storage(), Storage()
        for store in (self.sender, self.receiver):
            self.addAsyncCleanup(store.close)
            await store.open()
        await self.sender.initialize()
        self.tenant = uuid4().hex
        self.event = MessageEvent(message_id="synthetic", event_id="e", version=1, text="Проверка")

    def waiter(self):
        ready = asyncio.Event()
        self.receiver._consumers.add(ready)
        return ready

    async def listen(self):
        subscribed = self.waiter()
        task = asyncio.create_task(self.receiver.listen_for_jobs())

        async def close():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

        self.addAsyncCleanup(close)
        await asyncio.wait_for(subscribed.wait(), 4)

    async def test_only_commit_wakes_and_duplicate_is_silent(self):
        await self.listen()
        ready = self.waiter()
        async with self.sender.pool.connection() as conn:
            @asynccontextmanager
            async def connection():
                yield conn

            with patch.object(self.sender.pool, "connection", connection):
                async with conn.transaction(force_rollback=True):
                    await intake.accept(self.sender.pool, self.sender.limits, self.tenant, "a", self.event,
                                        sender=self.sender._sender)
                    await asyncio.sleep(.05)
                    self.assertFalse(ready.is_set())
        await asyncio.sleep(.05)
        self.assertFalse(ready.is_set())
        job = await self.sender.accept(self.tenant, "a", self.event)
        await asyncio.wait_for(ready.wait(), 2)
        again = self.waiter()
        self.assertEqual(await self.sender.accept(self.tenant, "a", self.event), job)
        await asyncio.sleep(.05)
        self.assertFalse(again.is_set())
        claimed = await self.receiver.claim(10)
        self.assertEqual(claimed["id"], job)
        await self.receiver.finish(job, 1, "failed", error="synthetic")
        self.assertTrue(await self.sender.retry(self.tenant, "a", job, 1))
        await asyncio.wait_for(again.wait(), 2)
        self.assertEqual((await self.receiver.claim(10))["id"], job)
        await self.receiver.finish(job, 2, "failed", error="synthetic")

    async def test_listener_reconnects_and_rescans(self):
        connect = psycopg.AsyncConnection.connect
        sessions = []

        async def track(*args, **kwargs):
            conn = await connect(*args, **kwargs)
            if kwargs.get("application_name") == "pguard-listener":
                sessions.append(conn.info.backend_pid)
            return conn

        self.enterContext(patch("storage.postgres.AsyncConnection.connect", side_effect=track))
        await self.listen()
        ready = self.waiter()
        async with self.sender.pool.connection() as conn:
            await conn.execute("SELECT pg_terminate_backend(%s)", (sessions[0],))
        await asyncio.wait_for(ready.wait(), 6)
        self.assertGreaterEqual(len(sessions), 2)
        ready = self.waiter()
        job = await self.sender.accept(self.tenant, "a", self.event)
        await asyncio.wait_for(ready.wait(), 2)
        self.assertEqual((await self.receiver.claim(10))["id"], job)
        await self.receiver.finish(job, 1, "failed", error="synthetic")

    async def test_poll_recovers_expired_lease_without_listener(self):
        job = await self.sender.accept(self.tenant, "a", self.event)
        self.assertEqual((await self.sender.claim(.3))["id"], job)
        async with httpx.AsyncClient() as client:
            gateway = Gateway(LLMSettings("mock", "", "mock", "", 1), client)
            with patch.object(self.receiver, "listen_for_jobs", return_value=None):
                async with background_worker(self.receiver, gateway, ProfileStore()):
                    result = (await self.sender.wait_results(self.tenant, "a", [job], 5))[job]
        self.assertEqual((result.status, result.attempts), ("completed", 2))
        self.assertFalse(await self.sender.finish(job, 1, "failed", error="expired"))
