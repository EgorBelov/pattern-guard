import json
import unittest

import httpx
from pguard_tg.clients.common import ApiError
from pguard_tg.clients.telegram import ALLOWED_UPDATES, TelegramClient
from support import config, telegram_response


class TestTelegram(unittest.IsolatedAsyncioTestCase):
    def client(self, handler):
        client = TelegramClient(config().bot_token, httpx.MockTransport(handler))
        self.addAsyncCleanup(client.close)
        return client

    async def test_private_cleanup_and_moderation_reject_each_others_chats(self):
        client = self.client(lambda req: self.fail('unexpected Telegram request'))
        with self.assertRaisesRegex(ApiError, 'invalid_target'):
            await client.delete_private(-123, 42)
        with self.assertRaisesRegex(ApiError, 'invalid_target'):
            await client.delete_message(123, 42)

    async def test_polling_protocol_and_no_secrets_in_logs(self):
        requests = []

        def handler(req):
            self.assertEqual(req.method, 'POST')
            self.assertEqual(str(req.url), 'https://api.telegram.org/bot123:token-marker/getUpdates')
            self.assertNotIn('authorization', req.headers)
            self.assertEqual(req.extensions['timeout']['read'], 35)
            requests.append(json.loads(req.content))
            return telegram_response(req)

        client = self.client(handler)
        with self.assertNoLogs(level='INFO'):
            self.assertEqual(await client.get_updates(None), [])
            await client.get_updates(123)
        body = dict(timeout=25, allowed_updates=ALLOWED_UPDATES)
        self.assertEqual(requests, [body, {**body, 'offset': 123}])

    async def test_http_and_api_errors(self):
        for status in (401, 403, 409, 429, 503):
            for http in (200, status):
                def handler(req):
                    return httpx.Response(http, json={'ok': False, 'error_code': status,
                                                      'parameters': {'retry_after': 18}})
                with self.subTest(status=status, http=http), self.assertRaises(ApiError) as caught:
                    await self.client(handler).get_me()
                self.assertEqual(caught.exception.status, status)
                self.assertEqual(caught.exception.retryable, status in (429, 503))
                self.assertEqual(caught.exception.retry_after, 18)

    async def test_timeout(self):
        def timeout(req):
            raise httpx.ReadTimeout('synthetic-secret')
        with self.assertRaisesRegex(ApiError, '^telegram_timeout$'):
            await self.client(timeout).get_me()

    async def test_description_preserves_owner_text(self):
        for description in ('Своё описание', ''):
            calls = []

            def handler(request):
                method = request.url.path.rsplit('/', 1)[-1]
                calls.append(method)
                if method == 'setMyDescription':
                    self.assertIn('Старт', json.loads(request.content)['description'])
                    return httpx.Response(200, json={'ok': True, 'result': True})
                return httpx.Response(200, json={'ok': True, 'result': {'description': description}})

            await self.client(handler).setup_description()
            self.assertEqual(calls, ['getMyDescription'] + ([] if description else ['setMyDescription']))
