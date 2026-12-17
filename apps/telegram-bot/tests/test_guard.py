import json
import unittest
from uuid import uuid4

import httpx

from pguard_tg.clients.common import ApiError
from pguard_tg.clients.contracts import MissingJob
from pguard_tg.clients.guard import GuardClient
from support import SCENARIO, config, job


class TestGuard(unittest.IsolatedAsyncioTestCase):
    def client(self, handler):
        client = GuardClient('http://api:8000', config().api_key, httpx.MockTransport(handler))
        self.addAsyncCleanup(client.close)
        return client

    async def test_wait_capability_and_downgrade(self):
        paths = []
        key = uuid4()

        def handler(req):
            paths.append(req.url.path)
            if req.url.path == '/v1/capabilities':
                return httpx.Response(200, json={'limits': {'job_wait_seconds': 5}})
            if req.url.path == '/v1/jobs/wait':
                self.assertEqual(json.loads(req.content), {'job_ids': [str(key)], 'timeout_seconds': 1})
                return httpx.Response(404, json={})
            return httpx.Response(200, json=[{'job_id': str(key), 'error': 'not_found'}])

        guard = self.client(handler)
        await guard.capabilities()
        for _ in range(2):
            self.assertIsInstance((await guard.batch([key]))[key], MissingJob)
        self.assertEqual(paths, ['/v1/capabilities', '/v1/jobs/wait', '/v1/jobs/batch', '/v1/jobs/batch'])

    async def test_queue_requests(self):
        event = SCENARIO['expected_events'][0]
        key, missing = uuid4(), uuid4()
        result = job(event, key)

        def handler(req):
            self.assertEqual(req.headers['authorization'], 'Bearer api-marker')
            if req.url.path == '/v1/messages':
                self.assertEqual(req.method, 'POST')
                self.assertEqual(json.loads(req.content), event)
                return httpx.Response(202, json={'job_id': str(key)})
            if req.url.path == '/v1/jobs/batch':
                self.assertEqual(req.method, 'POST')
                self.assertEqual(json.loads(req.content), {'job_ids': [str(key), str(missing)]})
                return httpx.Response(200, json=[{'job_id': str(missing), 'error': 'not_found'}, result])
            self.assertEqual((req.method, req.url.path), ('GET', f'/v1/jobs/{key}'))
            return httpx.Response(200, json=result)

        guard = self.client(handler)
        self.assertEqual(await guard.submit(event), key)
        batch = await guard.batch([key, missing])
        self.assertIsInstance(batch[missing], MissingJob)
        self.assertEqual(batch[key], await guard.get_job(key))

    async def test_error_contract_no_redirects(self):
        for status in (301, 401, 403, 429, 503):
            def handler(req):
                return httpx.Response(status, headers={'Retry-After': '11', 'Location': 'https://other.invalid'},
                                      json={'error': dict(code='some_error', retryable=status >= 429,
                                                          request_id='request-1', message='synthetic-secret')})
            with self.subTest(status=status), self.assertRaisesRegex(ApiError, '^some_error$') as ctx:
                await self.client(handler).status()
            exc = ctx.exception
            self.assertEqual((exc.status, exc.request_id, exc.retry_after), (status, 'request-1', 11))
            self.assertEqual(exc.retryable, status >= 429)

    async def test_malformed_items(self):
        event = SCENARIO['expected_events'][0]
        duplicate, bad, absent = uuid4(), uuid4(), uuid4()
        item = job(event, duplicate)
        data = [item, item, job(event, bad, is_current='false'), job(event), {'job_id': 'invalid'}]
        guard = self.client(lambda req: httpx.Response(200, json=data))
        self.assertEqual(await guard.batch([duplicate, bad, absent]), {duplicate: None, bad: None})
        with self.assertRaisesRegex(ApiError, 'api_protocol'):
            await self.client(lambda req: httpx.Response(202, json={'job_id': 'bad'})).submit(event)
