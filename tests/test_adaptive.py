import asyncio
import json
import os
import time
import unittest
from dataclasses import replace
from unittest.mock import AsyncMock, patch

import httpx

from contracts.models import ClassifyRequest
from llm.config import LLMSettings
from llm.gateway import Gateway, ProviderFailure
from moderation.profile import ProfileStore
from storage.postgres import Storage
from test_stats import AUTH, DEFAULT_SIGNALS, SIGNALS, response, with_provider
from worker.runner import background_worker


SETTINGS = LLMSettings('gigachat', 'https://example.test', 'fake', 'test', 3,
                       adaptive_concurrency=True, min_concurrency=1, initial_concurrency=2, max_concurrency=4,
                       max_retries=0, retry_delay=0)
MESSAGE = ClassifyRequest(text='Example')


class AdaptiveTests(unittest.IsolatedAsyncioTestCase):
    def test_validate_limits(self):
        for field, value in [('LLM_MAX_RPS', '0'), ('LLM_MIN_CONCURRENCY', '5'),
                             ('LLM_INITIAL_CONCURRENCY', '1'), ('LLM_INITIAL_CONCURRENCY', '5'),
                             ('LLM_ADAPTIVE_CONCURRENCY', 'maybe')]:
            env = {'LLM_ADAPTIVE_CONCURRENCY': 'on', 'LLM_MIN_CONCURRENCY': '2', 'LLM_MAX_CONCURRENCY': '4'}
            env[field] = value
            with self.subTest(field=field, value=value), patch.dict(os.environ, env, clear=True):
                with self.assertRaisesRegex(ValueError, field):
                    LLMSettings.from_env()

    async def test_grow_only_under_load_and_expose_limit(self):
        active = peak = 0

        async def handler(_):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(.02)
            active -= 1
            return response(json.dumps(DEFAULT_SIGNALS))

        async with with_provider(handler, LLM_ADAPTIVE_CONCURRENCY='on', LLM_INITIAL_CONCURRENCY='2',
                                 LLM_MAX_CONCURRENCY='4') as client:
            async def send():
                result = await client.post('/v1/classify', headers=AUTH, json={'text': 'Test'})
                self.assertEqual(result.status_code, 200)

            async def stats():
                return (await client.get('/v1/stats', headers=AUTH)).json()['concurrency']

            for _ in range(4):
                await send()
            self.assertEqual((await stats())['limit'], 2)
            await asyncio.gather(*(send() for _ in range(16)))
            state = await stats()
            self.assertEqual((peak, state['limit'], state['increases']), (4, 4, 2))
            self.assertEqual((state['active'], state['waiting']), (0, 0))

    async def test_full_wave_without_waiters_can_grow(self):
        async def handler(_):
            await asyncio.sleep(0)
            return response(json.dumps(SIGNALS))

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            gateway = Gateway(SETTINGS, client)
            await asyncio.gather(gateway.classify(MESSAGE), gateway.classify(MESSAGE))
            self.assertEqual(gateway.limiter.limit, 3)

    async def test_burst_halves_once_pauses_waiters_and_recovers(self):
        starts = []
        released = asyncio.Event()

        async def handler(_):
            starts.append(time.monotonic())
            index = len(starts)
            if index <= 4:
                if index == 4:
                    released.set()
                await released.wait()
                return httpx.Response(429, headers={'Retry-After': '1'})
            return response(json.dumps(SIGNALS))

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            gateway = Gateway(replace(SETTINGS, initial_concurrency=4), client)
            tasks = [asyncio.create_task(gateway.classify(MESSAGE)) for _ in range(12)]
            errors = await asyncio.gather(*tasks[:4], return_exceptions=True)
            self.assertTrue(all(isinstance(e, ProviderFailure) and e.code == 'provider_http_429' for e in errors))
            self.assertEqual((gateway.limiter.limit, gateway.limiter.decreases), (2, 1))
            deadline = gateway.limiter.cooldown_until
            await asyncio.gather(*tasks[4:])
            self.assertGreaterEqual(starts[4], deadline)
            self.assertEqual(gateway.limiter.limit, 4)

    async def test_timeout_on_wire_but_not_in_wait_queue_reduces_limit(self):
        async def handler(_):
            raise httpx.ReadTimeout('test')

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            gateway = Gateway(replace(SETTINGS, timeout=1), client)
            limiter = gateway.limiter
            async with limiter.slot(), limiter.slot():
                with self.assertRaises(ProviderFailure):
                    await gateway.classify(MESSAGE)
            self.assertEqual((limiter.limit, limiter.snapshot()['waiting']), (2, 0))
            for _ in range(2):
                with self.assertRaises(ProviderFailure):
                    await gateway.classify(MESSAGE)
                self.assertEqual(limiter.limit, 1)

    async def test_rps_includes_format_retry_even_in_fixed_mode(self):
        starts = []

        async def handler(_):
            starts.append(time.monotonic())
            return response(json.dumps(SIGNALS))

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            gateway = Gateway(replace(SETTINGS, adaptive_concurrency=False, max_rps=2), client)
            await asyncio.gather(*(gateway.classify(MESSAGE, retry_format=i > 1) for i in range(4)))
            self.assertEqual(gateway.limiter.limit, 4)
            self.assertGreaterEqual(starts[2] - starts[0], .98)
            self.assertGreaterEqual(starts[3] - starts[1], .98)

    async def test_cancelled_head_does_not_block_waiters(self):
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: response(json.dumps(SIGNALS)))) as client:
            limiter = Gateway(SETTINGS, client).limiter
            async with limiter.slot(), limiter.slot():
                async def wait():
                    async with limiter.slot():
                        return True

                first = asyncio.create_task(wait())
                second = asyncio.create_task(wait())
                await asyncio.sleep(0)
                first.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await first
            self.assertTrue(await asyncio.wait_for(second, 1))
            self.assertEqual(limiter.active, 0)

    async def test_worker_does_not_claim_above_current_limit(self):
        storage = AsyncMock(spec=Storage)
        reached = asyncio.Event()
        release = asyncio.Event()

        async def claim(_lease, _stopping):
            if storage.claim_or_wait.await_count >= 2:
                reached.set()
            await release.wait()
            await _stopping.wait()
            return None

        storage.claim_or_wait.side_effect = claim
        with patch.dict(os.environ, {'PGUARD_WORKER_CONCURRENCY': '4'}):
            async with httpx.AsyncClient() as client:
                async with background_worker(storage, Gateway(SETTINGS, client), ProfileStore()):
                    try:
                        await asyncio.wait_for(reached.wait(), 1)
                        await asyncio.sleep(.02)
                        self.assertEqual(storage.claim_or_wait.await_count, 2)
                    finally:
                        release.set()
