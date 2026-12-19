import asyncio

from pguard_tg.db.review import cases
from support import SCENARIO
from ui_support import CHANNEL, OTHER, OWNER, UIFlow


class TestDecisions(UIFlow):
    async def test_keep_then_edit(self):
        await self.connect()
        cid = await self.review()
        await self.notify()
        mid = len(self.sent)
        for action in ('d', 'a', 'k:unexpected', 'k' * 70):
            await self.click(f'r:{cid}:{action}', mid=mid)
        await self.click(f'r:{cid}:k', mid=mid + 20)
        await self.click(f'r:{cid}:k', OTHER, mid)
        self.revoked.add((CHANNEL, OWNER))
        await self.click(f'r:{cid}:k', mid=mid)
        self.assertEqual(await self.rows('SELECT status,decision FROM review_cases'), [('open', None)])
        self.revoked.clear()
        await self.click(f'r:{cid}:k', mid=mid)
        await self.receive(SCENARIO['updates'][5])
        self.assertEqual(await self.rows('SELECT status,decision FROM review_cases'), [('resolved', 'keep')])
        self.assertFalse(await self.rows('SELECT 1 FROM moderation_actions'))
        self.assertIn('answerCallbackQuery', self.methods)

    async def test_acknowledge_post(self):
        await self.connect()
        cid = await self.review(post=True)
        await self.notify()
        mid = len(self.sent)
        self.assertIn('Завершить проверку', str(self.sent[-1]))
        for action in ('d', 'k', 'a'):
            await self.click(f'r:{cid}:{action}', mid=mid)
        self.assertEqual(await self.rows('SELECT decision,decided_by FROM review_cases'), [('acknowledge', OWNER)])
        await self.refresh()
        self.assertIn('закрыто', self.edits[-1]['text'])

    async def test_two_moderators_only_one_winner(self):
        await self.connect()
        await self.say(f'/add {CHANNEL} {OTHER}')
        await self.say('/start', OTHER)
        cid = await self.review()
        await self.notify()
        await self.notify()
        targets = await self.rows('SELECT moderator_id,chat_message_id FROM notifications')
        case = await cases.get(self.conn, cid, OWNER, self.now)

        async def click(user, mid):
            async with self.pool.connection() as conn, conn.transaction():
                return await cases.decide(conn, case, user, mid, 'keep', self.now)
        self.assertCountEqual(await asyncio.gather(*(click(*row) for row in targets)), [True, False])
        await self.refresh()
        await self.refresh()
        self.assertCountEqual([edit['chat_id'] for edit in self.edits], [OWNER, OTHER])
