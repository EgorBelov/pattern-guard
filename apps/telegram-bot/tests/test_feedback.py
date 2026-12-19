import asyncio
import json
from datetime import timedelta

import httpx
from pguard_tg.db.review import cases
from pguard_tg.queue import feedback
from ui_support import CHANNEL, OTHER, OWNER, UIFlow


class TestFeedback(UIFlow):
    def api(self, req):
        if req.url.path != '/v1/feedback':
            return super().api(req)
        self.posts.append(json.loads(req.content))
        if self.response == 'timeout':
            raise httpx.ReadTimeout('synthetic')
        key = self.posts[-1]['feedback_id'] if self.response != 'wrong' else 'mismatch'
        return httpx.Response(200 if self.response == 'wrong' else self.response, json={'feedback_id': key})

    async def decide(self, post=False, multiple=False):
        self.posts, self.response = [], 200
        await self.connect()
        if multiple:
            await self.say(f'/add {CHANNEL} {OTHER}')
            await self.say('/start', OTHER)
        self.cid = await self.review(post=post)
        await self.notify()
        await self.notify()
        self.mid = await self.scalar(f'SELECT chat_message_id FROM notifications WHERE moderator_id={OWNER}')
        await self.click(f'r:{self.cid}:' + ('a' if post else 'k'), mid=self.mid)
        await self.refresh()
        await self.refresh()

    async def finalize(self):
        return await feedback.finalize_once(self.pool, self.clock)

    async def send(self):
        return await feedback.send_once(self.pool, self.guard, self.clock)

    async def test_first_answer_and_redelivery(self):
        await self.decide(multiple=True)
        self.assertIn('Ошибка модели', str(self.edits))
        await self.click(f'r:{self.cid}:c:spam', mid=self.mid)
        await self.click(f'r:{self.cid}:c:mistake', mid=self.mid + 10)
        self.assertFalse(await self.rows('SELECT 1 FROM case_answers'))
        self.assertFalse(await self.finalize())

        async def answer(user, mid):
            async with self.pool.connection() as conn, conn.transaction():
                return await cases.answer(conn, self.cid, user, mid, 'mistake', self.now)
        cards = await self.rows('SELECT moderator_id,chat_message_id FROM notifications')
        self.assertCountEqual(await asyncio.gather(*(answer(*card) for card in cards)), [True, False])
        self.assertEqual(await self.rows('SELECT answer FROM case_answers'), [('mistake',)])
        self.assertEqual(sum(await asyncio.gather(self.finalize(), self.finalize())), 1)
        self.response = 'timeout'
        methods = list(self.methods)
        await self.send()
        self.assertFalse(await self.send())
        self.response = 200
        self.now += timedelta(seconds=10)
        self.assertEqual(sum(await asyncio.gather(self.send(), self.send())), 1)
        self.assertEqual(self.methods, methods)
        self.assertEqual(self.posts[0], self.posts[1])
        self.assertEqual(self.posts[0], dict(feedback_id=self.posts[0]['feedback_id'], source='moderator',
                         job_id=str(await self.scalar('SELECT job_id FROM submissions')), version=1,
                         decision='keep', action_status='not_required'))
        self.assertEqual(await self.scalar('SELECT status FROM feedback_outbox'), 'sent')
        await self.refresh()
        self.assertFalse(self.edits[-1]['reply_markup']['inline_keyboard'])

    async def test_skip(self):
        await self.decide()
        await self.click(f'r:{self.cid}:c:skip', mid=self.mid)
        self.assertEqual(await self.scalar('SELECT answer FROM case_answers'), 'skip')
        self.assertTrue(await self.finalize())
        self.assertNotIn('reason', await self.scalar('SELECT payload FROM feedback_outbox'))
        await self.say(f'/stats_full {CHANNEL}')
        self.assertIn('пропущено 1, без ответа 0', self.sent[-1]['text'])

    async def test_deadline(self):
        await self.decide()
        self.now += timedelta(minutes=10)
        await self.click(f'r:{self.cid}:c:context', mid=self.mid)
        self.assertTrue(await self.finalize())
        await self.refresh()
        self.assertFalse(self.edits[-1]['reply_markup']['inline_keyboard'])
        self.assertFalse(await self.rows('SELECT 1 FROM case_answers'))
        self.assertNotIn('reason', await self.scalar('SELECT payload FROM feedback_outbox'))
        await self.say(f'/stats_full {CHANNEL}')
        self.assertIn('пропущено 0, без ответа 1', self.sent[-1]['text'])

    async def test_post_terminal_responses(self):
        await self.decide(post=True)
        self.assertTrue(await self.finalize())
        for response in (409, 422, 404, 'wrong'):
            self.response = response
            await self.conn.execute("UPDATE feedback_outbox SET status='pending'")
            await self.send()
            self.assertEqual(self.posts[-1]['decision'], 'acknowledge')
            self.assertEqual(await self.scalar('SELECT status FROM feedback_outbox'), 'rejected')
            self.assertFalse(await self.send())
