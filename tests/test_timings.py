import asyncio
import json
import unittest
from uuid import uuid4

import httpx

from contracts.models import ClassifyRequest
from deploy.timings import reports
from llm.config import LLMSettings
from llm.gateway import Gateway, ProviderFailure
from observability import timing


class TimingTests(unittest.IsolatedAsyncioTestCase):
    async def test_parallel_attempts_are_isolated_and_redacted(self):
        async def handler(request):
            await asyncio.sleep(.01)
            return httpx.Response(429)

        settings = LLMSettings('groq', 'https://example.test', 'test-model', 'private-key', 2,
                               max_retries=0, retry_delay=0)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            async def run(count):
                with timing.attempt(uuid4(), 1):
                    for _ in range(count):
                        with self.assertRaises(ProviderFailure):
                            await Gateway(settings, client).classify(ClassifyRequest(text='private-body'))

            with self.assertLogs(timing.logger, 'INFO') as logs:
                await asyncio.gather(run(1), run(2))
        self.assertNotIn('private-', str(logs.output))
        rows = [json.loads(r.getMessage().split(' ', 1)[1]) for r in logs.records]
        self.assertCountEqual([(r['calls'], r['throttled']) for r in rows], [(1, 1), (2, 2)])
        self.assertTrue(all(r['provider_ms'] >= 10 for r in rows))

    def test_out_of_order_retries_and_first_card(self):
        def line(stage, **fields):
            return 'api | pg_timing ' + json.dumps(dict(stage=stage, **fields))

        def attempt(n):
            return line('worker', job='a', attempt=n, provider_ms=100*n, calls=1,
                        limiter_ms=1, validation_ms=2, throttled=int(n == 1))

        def card(ms):
            return line('card', submission=1, checking=ms-20, sent=ms, send_ms=5)

        lines = ['unrelated', 'pg_timing {', card(900), attempt(2),
                 line('intake', submission=1, start=100, age_ms=550),
                 line('result', submission=1, job='a', status='completed', attempts=2,
                      created=120, started=130, finished=600, received=650, poll_ms=7)]
        partial, = reports(lines)
        self.assertIsNone(partial['provider_ms'])
        row, = reports(lines + [attempt(1), attempt(1), card(800)])
        self.assertEqual(row['provider_ms'], 300)
        self.assertEqual(row['throttled'], 1)
        self.assertEqual(row['queue_ms'], 10)
        self.assertEqual(row['result_ms'], 50)
        self.assertEqual(row['card_wait_ms'], 130)
        self.assertEqual(row['total_ms'], 700)
