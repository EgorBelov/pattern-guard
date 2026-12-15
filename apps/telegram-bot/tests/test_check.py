import json
import unittest

import httpx

from pguard_tg.app.diagnostics import probe
from pguard_tg.app.runtime import clients
from pguard_tg.clients.common import ApiError
from support import config, guard_response, telegram_response


class TestCheck(unittest.IsolatedAsyncioTestCase):
    async def verify(self, *, change=None, updates=None, deletion=False):
        cfg = config()
        cfg.settings.behavior.deletion_enabled = deletion
        tg = cfg.settings.telegram
        called = []

        def telegram(req):
            method = req.url.path.rsplit('/', 1)[-1]
            called.append(method)
            self.assertEqual(req.method, 'POST')
            self.assertNotIn('authorization', req.headers)
            body = json.loads(req.content)
            if method == 'getChatMember':
                self.assertIn(body['user_id'], (tg.bot_id, tg.owner_id))
            if method in ('getChat', 'getChatMember'):
                self.assertIn(body['chat_id'], (tg.channel_id, tg.discussion_chat_id))
            else:
                self.assertEqual(body, {})
            data = telegram_response(req).json()
            if method == change:
                data['result'].update(updates)
            return httpx.Response(200, json=data)

        def guard(req):
            self.assertEqual(req.method, 'GET')
            self.assertEqual(req.headers['authorization'], 'Bearer api-marker')
            called.append(req.url.path)
            data = guard_response(req).json()
            if req.url.path == change:
                data.update(updates)
            return httpx.Response(200, json=data)

        async with clients(cfg, httpx.MockTransport(telegram), httpx.MockTransport(guard)) as pair:
            await probe(*pair, cfg.settings, [dict(channel_id=tg.channel_id, discussion_chat_id=tg.discussion_chat_id,
                                                  owner_id=tg.owner_id, delete_posts=False, delete_comments=True, state='active', profile_id='tg-test')])
        return called

    async def test_read_only_probe(self):
        self.assertEqual(await self.verify(), ['getMe', 'getWebhookInfo', 'getChat', 'getChatMember',
                                              'getChat', 'getChatMember', 'getChatMember', 'getChatMember',
                                              '/v1/integration/status',
                                              '/ready', '/v1/capabilities', '/v1/queue/stats'])
        with self.assertRaisesRegex(ApiError, 'missing_delete_permission'):
            await self.verify(deletion=True)

    async def test_blockers(self):
        status = '/v1/integration/status'
        for path, patch, code in [
            ('getMe', {'id': 42}, 'wrong_bot'), ('getWebhookInfo', {'url': 'busy'}, 'webhook_active'),
            ('getChat', {'linked_chat_id': None}, 'chats_not_linked'),
            ('getChatMember', {'status': 'member'}, 'bot_not_admin'),
            (status, {'queue_enabled': False}, 'queue_disabled'),
            (status, {'database_available': False}, 'database_unavailable'),
            (status, {'workers_active': 0}, 'workers_unavailable'),
            (status, {'profiles': []}, 'profile_not_found'),
            (status, {'accepting_messages': False}, 'queue_full'),
            ('/v1/queue/stats', {'workers': {'active': 0}}, 'workers_unavailable'),
        ]:
            with self.subTest(code=code), self.assertRaisesRegex(ApiError, code):
                await self.verify(change=path, updates=patch)
