import asyncio
import os
from datetime import timedelta
from pathlib import Path

import httpx
from pydantic import SecretStr

from pguard_tg.clients.guard import GuardClient
from pguard_tg.queue import feedback
from pguard_tg.queue.delivery import poll_once, submit_once
from pguard_tg.ui import cards
from support import SCENARIO
from test_delete import DeleteFlow
from ui_support import CHANNEL, GROUP


class TestHTTP(DeleteFlow):
    async def test_delete_and_feedback(self):
        socket = os.environ['TG_TEST_GUARD_SOCKET']
        self.assertTrue(Path(socket).is_socket())
        key = os.environ['TG_TEST_GUARD_KEY']
        self.assertGreaterEqual(len(key), 32)
        self.guard = GuardClient('http://localhost', SecretStr(key),
                                 httpx.AsyncHTTPTransport(uds=socket, trust_env=False))
        self.addAsyncCleanup(self.guard.close)
        await self.click(f'c:{CHANNEL}:1:delete_comments')
        message = dict(SCENARIO['updates'][3]['message'], message_id=183)
        await self.receive({'message': message})
        self.assertEqual(await submit_once(self.pool, self.guard, self.clock), 1)
        async with asyncio.timeout(15):
            while await self.scalar('SELECT status FROM submissions') == 'submitted':
                self.now += timedelta(seconds=1)
                await poll_once(self.pool, self.guard, self.settings, clock=self.clock)
                await asyncio.sleep(0.1)
        self.assertEqual(await self.scalar('SELECT status FROM submissions'), 'completed')
        cid = await self.scalar("SELECT id FROM review_cases WHERE status='open'")
        await cards.notify_once(self.pool, self.telegram, self.clock, settings=self.settings)
        mid = len(self.sent)
        self.assertIn(f'r:{cid}:d', str(self.sent[-1]))
        self.assertFalse(self.deletes)
        await self.click(f'r:{cid}:d', mid=mid)
        self.assertEqual(await self.execute(), 1)
        self.assertFalse(await self.execute())
        self.assertEqual(self.deletes, [{'chat_id': GROUP, 'message_id': 183}])
        await self.refresh()
        await self.click(f'r:{cid}:c:spam', mid=mid)
        self.assertEqual(await feedback.finalize_once(self.pool, self.clock), 1)

        receipts = []

        async def lose_first_receipt(response):
            if response.request.url.path == '/v1/feedback':
                self.assertEqual(response.status_code, 200)
                receipts.append(response.request.content)
                if len(receipts) == 1:
                    raise httpx.ReadTimeout('lost receipt after commit')

        self.guard.http.event_hooks['response'].append(lose_first_receipt)
        await feedback.send_once(self.pool, self.guard, self.clock)
        self.assertEqual(await self.rows('SELECT status FROM feedback_outbox'), [('pending',)])
        self.assertFalse(await feedback.send_once(self.pool, self.guard, self.clock))
        self.now += timedelta(seconds=10)
        await feedback.send_once(self.pool, self.guard, self.clock)
        self.assertEqual(await self.rows('SELECT status FROM feedback_outbox'), [('sent',)])
        self.assertFalse(await feedback.send_once(self.pool, self.guard, self.clock))
        self.assertEqual(len(receipts), 2)
        self.assertEqual(receipts[0], receipts[1])
        self.assertEqual(len(self.deletes), 1)
