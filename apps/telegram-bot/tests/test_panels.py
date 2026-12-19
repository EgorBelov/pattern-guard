from datetime import UTC, datetime, timedelta
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock


from pguard_tg.ui.review import panels
from test_delete import DeleteFlow
from ui_support import CHANNEL, GROUP, OWNER


class Panels(DeleteFlow):
    async def press(self, label):
        await self.click(self.rule_button(label), mid=self.edits[-1]['message_id'])

    async def test_switch_and_late_delete(self):
        await self.click(f'c:{CHANNEL}:1:delete_comments')
        await self.click(self.rule_button('Да, разрешить'))
        await self.review()
        self.job = await self.scalar('SELECT result FROM submissions')
        await self.review(post=True)
        await self.say('/pending')
        total = len(self.sent)
        mid = self.edits[-1]['message_id']
        await self.press('1')
        for _ in range(15):
            await self.press('Подробнее')
            await self.press('‹ Назад')
        await self.press('Удалить')
        old = self.rule_button('Да, удалить')
        await self.press('Отмена')
        await self.press('‹ К очереди')
        await self.press('2')
        await self.click(old, mid=mid)
        self.assertFalse(await self.execute())
        await self.press('Завершить')
        await self.press('Следующее')
        await self.press('Удалить')
        await self.press('Да, удалить')
        await self.execute()
        self.assertEqual(self.deletes, [{'chat_id': GROUP, 'message_id': 83}])
        await panels.result_once(self.pool, self.telegram, self.clock)
        self.assertIn('Комментарий удалён', self.edits[-1]['text'])
        await self.press('Пропустить')
        self.assertEqual(await self.scalar('SELECT answer FROM case_answers'), 'skip')
        self.assertEqual(total, len(self.sent))
        self.assertEqual(mid, self.edits[-1]['message_id'])

    async def test_revocation(self):
        await self.review()
        await self.say('/pending')
        mid = self.edits[-1]['message_id']
        self.revoked.add((GROUP, OWNER))
        await panels.cleanup_once(self.pool, self.telegram, self.clock)
        self.assertFalse(await self.rows('SELECT 1 FROM moderator_panels'))
        self.assertIn((mid,), await self.rows('SELECT message_id FROM private_redactions'))


class QueuePage(IsolatedAsyncioTestCase):
    async def test_only_visible_cases_set_the_cleanup_deadline(self):
        now = datetime(2026, 12, 1, tzinfo=UTC)
        rows = [
            (i, 'post', 'Канал', CHANNEL, None, f'Пост {i}', now + timedelta(minutes=minutes), now)
            for i, minutes in enumerate([8, 3, 5, 6, 7, 1], 1)
        ]
        conn = AsyncMock()
        conn.execute.return_value.fetchall.side_effect = [[], rows]
        screen = await panels.page(conn, [CHANNEL], 0, now)
        self.assertEqual(screen.ids, [1, 2, 3, 4, 5])
        self.assertEqual(screen.deadline, now + timedelta(minutes=3))
        self.assertNotIn('Пост 6', screen.text)
        buttons = [b['callback_data'] for row in screen.markup['inline_keyboard'] for b in row]
        self.assertIn('page:5', buttons)
