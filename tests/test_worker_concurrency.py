import asyncio
import json
import os
import time
import unittest
from collections import Counter
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx

from contracts.models import ClassifyRequest, MessageEvent
from llm.config import LLMSettings
from llm.gateway import Gateway, ProviderFailure
from moderation.profile import ProfileStore
from storage.postgres import Storage
from test_stats import DEFAULT_SIGNALS, SIGNALS, response
from worker.runner import background_worker, process_job, run_leased


SETTINGS = LLMSettings("groq", "https://example.test", "test-model", "key", 1, max_concurrency=2,
                       max_retries=0, retry_delay=0)
MESSAGE = ClassifyRequest(text="Example text")
TEST_DSN = os.environ.get("PGUARD_TEST_DATABASE_URL")


class ProviderConcurrencyTests(unittest.IsolatedAsyncioTestCase):
    async def test_lease_loss_cancels_pending_cache_retry(self):
        from dataclasses import replace
        from cache.memo import SignalMemo
        from cache.store import MemorySignalCache
        storage = AsyncMock(spec=Storage)
        storage.renew.return_value = False
        job = dict(id=uuid4(), attempts=1, payload=dict(message_id="m", version=1, text="Example"))
        async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda _: httpx.Response(429, headers={"Retry-After": "10"})
        )) as client, SignalMemo(MemorySignalCache(1)) as memo:
            gateway = Gateway(replace(SETTINGS, max_retries=1), client)
            await asyncio.wait_for(run_leased(storage, gateway, ProfileStore(), job, memo, 0.3), 2)
            self.assertFalse(memo.pending)
            storage.finish.assert_not_awaited()
            self.assertEqual(gateway.stats.lost_attempts, 1)
            storage.finish.return_value = False
            job["attempts"] = 2
            job["payload"]["single_pass"] = True
            job["rule_id"] = uuid4()
            await process_job(storage, gateway, ProfileStore(), job)
            storage.finish.assert_awaited_once_with(job["id"], 2, "needs_review", error="single_pass_interrupted")
            self.assertEqual(gateway.stats.lost_attempts, 2)

    async def test_semaphore_caps_http_concurrency(self):
        active = peak = 0

        async def handler(_):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.02)
            active -= 1
            return response(json.dumps(SIGNALS))

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            gateway = Gateway(SETTINGS, client)
            await asyncio.gather(*(gateway.classify(MESSAGE) for _ in range(10)))
        self.assertEqual(peak, 2)
        self.assertEqual(gateway.stats.model_calls, 10)

    async def test_semaphore_wait_is_included_in_timeout(self):
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: self.fail("unexpected HTTP"))) as client:
            gateway = Gateway(SETTINGS, client)
            async with gateway.limiter.slot(), gateway.limiter.slot():
                with self.assertRaises(ProviderFailure) as caught:
                    await gateway.classify(MESSAGE)
        self.assertEqual(caught.exception.code, "provider_timeout")
        self.assertEqual(caught.exception.timeout_source, "deadline")
        self.assertEqual(caught.exception.metrics.calls, 0)
        self.assertEqual(gateway.stats.model_calls, 0)

    async def test_retry_after_prevents_new_claims_until_cooldown_expires(self):
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(
            429, headers={"Retry-After": "1"},
        ))) as client:
            gateway = Gateway(SETTINGS, client)
            with self.assertRaises(ProviderFailure):
                await gateway.classify(MESSAGE)
            deadline = gateway.limiter.cooldown_until
            self.assertGreater(gateway.limiter.cooldown_remaining(), 0)
            claimed = asyncio.Event()
            times = []

            async def claim(_lease, _stopping):
                times.append(time.monotonic())
                claimed.set()
                await _stopping.wait()
                return None

            storage = AsyncMock(spec=Storage)
            storage.claim_or_wait.side_effect = claim
            async with background_worker(storage, gateway, ProfileStore()):
                await asyncio.sleep(0.05)
                storage.claim_or_wait.assert_not_awaited()
                await asyncio.wait_for(claimed.wait(), timeout=3)
            self.assertGreaterEqual(min(times), deadline)

    async def test_cooldown_sleep_ends_on_shutdown(self):
        async with httpx.AsyncClient() as client:
            gateway = Gateway(SETTINGS, client)
            gateway.limiter.cooldown_until = time.monotonic() + 60
            storage = AsyncMock(spec=Storage)
            async with asyncio.timeout(1):
                async with background_worker(storage, gateway, ProfileStore()):
                    await asyncio.sleep(0.02)
            storage.claim_or_wait.assert_not_awaited()

    def test_gateway_limit_defaults_to_worker_limit(self):
        with patch.dict(os.environ, {"PGUARD_WORKER_CONCURRENCY": "7"}, clear=True):
            self.assertEqual(LLMSettings.from_env().max_concurrency, 7)


class SlowGateway(Gateway):
    def __init__(self, client):
        from registry import get_registry
        super().__init__(LLMSettings("mock", "", "mock-v1", "", 1), client,
                         get_registry().select(("profanity", "spam", "harassment")))
        self.handled = Counter()
        self.started = asyncio.Event()

    async def classify(self, message, *, retry_format=False):
        self.handled[message.message_id] += 1
        self.started.set()
        await asyncio.sleep(0.2)
        return await super().classify(message, retry_format=retry_format)


@unittest.skipUnless(TEST_DSN, "set PGUARD_TEST_DATABASE_URL to an empty PostgreSQL database")
class WorkerConcurrencyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(patch.dict(os.environ, {"DATABASE_URL": TEST_DSN, "PGUARD_DB_POOL_MAX": "2"}))
        self.storage = Storage()
        self.addAsyncCleanup(self.storage.close)
        await self.storage.open()
        await self.storage.initialize()

    async def publish_batch(self, size):
        tenant = uuid4().hex
        jobs = []
        for index in range(size):
            event = MessageEvent(message_id=str(index), event_id=str(index), version=1, text="Example text")
            jobs.append(await self.storage.accept(tenant, "test", event))
        return tenant, jobs

    async def collect_batch(self, tenant, jobs):
        return await asyncio.gather(*(self.storage.result(tenant, "test", job) for job in jobs))

    async def test_second_consumer_cannot_reclaim_during_retry_after(self):
        from dataclasses import replace
        tenant, jobs = await self.publish_batch(1)
        job = await self.storage.claim(0.6)
        self.assertEqual(job["id"], jobs[0])
        sent = asyncio.Event()

        def handler(_):
            if not sent.is_set():
                sent.set()
                return httpx.Response(429, headers={"Retry-After": "1"})
            return response(json.dumps(DEFAULT_SIGNALS))

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            gateway = Gateway(replace(SETTINGS, max_retries=1), client)
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(run_leased(self.storage, gateway, ProfileStore(), job, None, 0.6))
                await asyncio.wait_for(sent.wait(), 2)
                await asyncio.sleep(0.75)
                self.assertIsNone(await self.storage.claim(1))
        result, = await self.collect_batch(tenant, jobs)
        self.assertEqual((result.status, result.attempts), ("completed", 1))
        self.assertFalse(await self.storage.renew(job["id"], 1, 1))

    async def test_parallel_queue_is_faster_and_does_not_duplicate_jobs(self):
        durations = []
        for concurrency in (1, 4):
            tenant, jobs = await self.publish_batch(20)
            async with httpx.AsyncClient() as client:
                gateway = SlowGateway(client)
                started = time.monotonic()
                with patch.dict(os.environ, {"PGUARD_WORKER_CONCURRENCY": str(concurrency)}):
                    async with background_worker(self.storage, gateway, ProfileStore()):
                        async with asyncio.timeout(15):
                            while True:
                                results = await self.collect_batch(tenant, jobs)
                                if all(result.status == "completed" for result in results):
                                    break
                                await asyncio.sleep(0.05)
                durations.append(time.monotonic() - started)
                self.assertEqual(gateway.handled, Counter({str(i): 1 for i in range(20)}))
                self.assertTrue(all(result.attempts == 1 for result in results))
                self.assertLessEqual(self.storage.pool.get_stats()["pool_size"], 2)
        self.assertLess(durations[1], durations[0] * 0.75, durations)

    async def test_local_commit_wakes_one_idle_consumer(self):
        first, second = asyncio.Event(), asyncio.Event()
        self.storage._consumers.update((first, second))
        tenant, jobs = await self.publish_batch(1)
        self.assertEqual(first.is_set() + second.is_set(), 1)
        async with httpx.AsyncClient() as client:
            async with background_worker(self.storage, SlowGateway(client), ProfileStore()):
                results = await self.storage.wait_results(tenant, "test", jobs, 5)
                self.assertEqual(results[jobs[0]].status, "completed")

    async def test_shutdown_drains_a_claimed_job(self):
        tenant, jobs = await self.publish_batch(1)
        async with httpx.AsyncClient() as client:
            gateway = SlowGateway(client)
            async with background_worker(self.storage, gateway, ProfileStore()):
                await asyncio.wait_for(gateway.started.wait(), timeout=5)
        result, = await self.collect_batch(tenant, jobs)
        self.assertEqual((result.status, result.attempts), ("completed", 1))
