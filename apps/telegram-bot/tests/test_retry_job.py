import json
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import httpx
from psycopg.types.json import Jsonb

from pguard_tg.app import cli
from pguard_tg.app.retry import retry_failed
from pguard_tg.clients.common import ApiError
from pguard_tg.clients.contracts import JobResult
from pguard_tg.clients.guard import GuardClient
from support import FlowCase, config, job


class TestRetryCli(unittest.TestCase):
    def test_command(self):
        key = uuid4()
        with (patch.object(sys, 'argv', ['bot', 'retry-job', str(key), '--expected-attempts', '3']),
              patch.object(cli, 'load_config') as load, patch.object(cli, 'retry_job') as retry,
              redirect_stdout(StringIO())):
            self.assertEqual(cli.main(), 0)
            retry.assert_awaited_once_with(load.return_value, key, 3)

    def test_invalid_args_before_config(self):
        key = str(uuid4())
        with patch.object(cli, 'load_config') as load, redirect_stderr(StringIO()):
            for args in ([key], ['bad', '--expected-attempts', '1'], [key, '--expected-attempts', '0'],
                         [key, '--expected-attempts', '-1'], [key, '--expected-attempts', '1.2']):
                with patch.object(sys, 'argv', ['bot', 'retry-job', *args]):
                    self.assertEqual(cli.main(), 2)
            load.assert_not_called()


class TestRetry(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.key = uuid4()
        self.failed = job(dict(message_id='-100:5', version=2), self.key, 'failed', attempts=3)
        self.conn = MagicMock()
        self.conn.execute = AsyncMock()
        self.fetch = self.conn.execute.return_value.fetchone
        self.fetch.return_value = (-100, 5, 2, 3)
        self.calls = []

    async def run_retry(self, *responses):
        replies = iter(responses)

        def handle(req):
            self.calls.append(req.method)
            path = f'/v1/jobs/{self.key}'
            if req.method == 'POST':
                path += '/retry'
                self.assertEqual(json.loads(req.content), {'expected_attempts': 3})
            self.assertEqual(req.url.path, path)
            self.assertEqual(req.headers['Authorization'], 'Bearer api-marker')
            reply = next(replies)
            if isinstance(reply, Exception):
                raise reply
            return reply if isinstance(reply, httpx.Response) else httpx.Response(200, json=reply)

        guard = GuardClient('http://api', config().api_key, httpx.MockTransport(handle))
        self.addAsyncCleanup(guard.close)
        await retry_failed(self.conn, guard, 123, self.key, 3)

    async def test_local_rejection_and_edit_during_get(self):
        for row in (None, (-100, 5, 2, 4)):
            self.fetch.return_value = row
            with self.assertRaises(ApiError):
                await self.run_retry()
        self.assertEqual(self.calls, [])
        self.fetch.side_effect = [(-100, 5, 2, 3), None]
        with self.assertRaises(ApiError):
            await self.run_retry(self.failed)
        self.assertEqual(self.calls, ['GET'])

    async def test_remote_rejection(self):
        for changes in (dict(job_id=str(uuid4())), dict(message_id='-100:6'), dict(version=1),
                        dict(is_current=False), dict(status='running'), dict(attempts=4)):
            with self.subTest(changes=changes), self.assertRaises(ApiError):
                await self.run_retry(self.failed | changes)
        self.assertEqual(self.calls, ['GET'] * 6)

    async def test_accepted(self):
        await self.run_retry(self.failed, httpx.Response(202, json={'job_id': str(self.key)}))
        self.assertEqual(self.calls, ['GET', 'POST'])
        self.assertEqual(self.conn.execute.await_args.args[1], (self.key,))

    async def test_rejected_post(self):
        for status in (404, 410, 422):
            with self.assertRaises(ApiError) as caught:
                await self.run_retry(self.failed, httpx.Response(status))
            self.assertEqual(caught.exception.status, status)
        self.assertEqual(self.calls, ['GET', 'POST'] * 3)
        self.conn.transaction.assert_not_called()

    async def test_uncertain_post_still_failed(self):
        for response in (httpx.Response(409), httpx.ReadTimeout('lost'),
                         httpx.Response(202, json={'job_id': str(uuid4())})):
            with self.assertRaises(ApiError):
                await self.run_retry(self.failed, response, self.failed)
        self.assertEqual(self.calls, ['GET', 'POST', 'GET'] * 3)
        self.conn.transaction.assert_not_called()

    async def test_reconcile_without_second_post(self):
        await self.run_retry(self.failed, httpx.ReadTimeout('lost'), self.failed | dict(status='queued'))
        await self.run_retry(self.failed, httpx.Response(409), self.failed | dict(attempts=4))
        self.assertEqual(self.calls, ['GET', 'POST', 'GET'] * 2)
        self.assertEqual(self.conn.transaction.call_count, 2)


class TestRetryStorage(FlowCase):
    async def test_eligibility_and_poll_reset(self):
        await self.apply(self.updates[0])
        key = uuid4()
        failed = job(self.expected[0], key, 'failed', attempts=3)
        await self.conn.execute('''
            UPDATE submissions SET status='failed', job_id=%s, payload=NULL, result=%s,
                last_error='failed', attempts=11, finished_at=now()
        ''', (key, Jsonb(failed)))
        guard = AsyncMock(spec=GuardClient)
        guard.get_job.return_value = JobResult.model_validate(failed)
        await self.conn.execute("UPDATE messages SET expires_at=now()-interval '1 day'")
        with self.assertRaises(ApiError):
            await retry_failed(self.conn, guard, self.tg.bot_id, key, 3)
        await self.conn.execute("UPDATE messages SET expires_at=now()+interval '1 day'")
        for bot, uid in ((self.tg.bot_id + 1, key), (self.tg.bot_id, uuid4())):
            with self.assertRaises(ApiError):
                await retry_failed(self.conn, guard, bot, uid, 3)
        guard.get_job.assert_not_awaited()
        await retry_failed(self.conn, guard, self.tg.bot_id, key, 3)
        guard.retry.assert_awaited_once_with(key, 3)
        self.assertEqual(await self.rows('''
            SELECT job_id,status,attempts,result,last_error,finished_at,next_at<=now() FROM submissions
        '''), [(key, 'submitted', 0, None, None, None, True)])
