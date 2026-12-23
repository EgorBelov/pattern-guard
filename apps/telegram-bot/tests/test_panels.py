from datetime import UTC, datetime, timedelta
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock


from pguard_tg.ui.review import panels
from test_delete import DeleteFlow
from ui_support import CHANNEL, GROUP, OWNER, SCORES_ONLY, SECOND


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
        self.assertIn('Комментарий', self.edits[-1]['text'])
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

    async def test_global_score_order_and_page_skip(self):
        unscored = await self.review(verdict=None)
        scored = [await self.review(mid=i, verdict=SCORES_ONLY) for i in range(90, 95)]
        high = await self.review(mid=95, verdict=dict(SCORES_ONLY, signals=dict(
            harassment=3, spam=1, needs_context=True, evidence=[], politics=None)))
        await self.say('/pending')
        self.assertIn('1. 🔥 4', self.edits[-1]['text'])
        self.assertEqual(await self.scalar('SELECT visible FROM moderator_panels'), [high, *scored[:4]])
        await self.press('Далее')
        self.assertEqual(await self.scalar('SELECT visible FROM moderator_panels'), [scored[-1], unscored])
        self.assertIn('Без оценки', self.edits[-1]['text'])
        await self.press('‹ Ранее')
        await self.press('По времени')
        self.assertEqual(await self.scalar('SELECT visible FROM moderator_panels'), [unscored, *scored[:4]])
        await self.press('Далее')
        await self.press('Массовый пропуск')
        await self.press('Текущая страница')
        await self.press('Да, пропустить (2)')
        self.assertEqual(await self.rows("SELECT id FROM review_cases WHERE decision='skip' ORDER BY id"),
                         [(scored[-1],), (high,)])
        self.assertIn('по времени', self.edits[-1]['text'])

    async def test_skip_snapshot_and_concurrent_decision(self):
        await self.review()
        await self.review(mid=90)
        await self.say('/pending')
        await self.press('Массовый пропуск')
        await self.press('Все сообщения')
        self.assertEqual(await self.scalar("SELECT count(*) FROM review_cases WHERE status='open'"), 2)
        await self.review(mid=91)
        await self.conn.execute("""UPDATE review_cases SET status='resolved',decision='keep',decided_by=%s,
            decided_at=%s WHERE id=1""", (OWNER, self.now))
        await self.press('Да, пропустить (2)')
        self.assertIn('Пропущено: 1 из 2', self.edits[-1]['text'])
        self.assertEqual(await self.rows('SELECT decision,feedback_due FROM review_cases ORDER BY id'),
                         [('keep', None), ('skip', None), (None, None)])
        self.assertEqual(await self.scalar('SELECT decided_by FROM review_cases WHERE id=2'), OWNER)
        self.assertFalse(await self.rows('SELECT 1 FROM moderation_actions'))
        self.assertFalse(await self.rows('SELECT 1 FROM feedback_outbox'))
        self.assertFalse(await self.rows("SELECT 1 FROM notifications WHERE case_id=2 AND delivery_status='pending'"))

    async def test_age_scope_and_cancel(self):
        await self.connect(SECOND)
        await self.review(post=True, channel=SECOND)
        await self.review()
        await self.review(mid=90)
        await self.conn.execute("UPDATE messages SET tg_date=%s WHERE message_id<>90", (self.now-timedelta(days=8),))
        await self.say(f'/pending 0 {CHANNEL}')
        await self.press('Массовый пропуск')
        await self.press('Старше 24 часов')
        stale = self.rule_button('Да, пропустить (1)')
        await self.press('Отмена')
        await self.press('Массовый пропуск')
        await self.press('Старше 7 дней')
        await self.press('Да, пропустить (1)')
        await self.click(stale, mid=self.edits[-1]['message_id'])
        self.assertEqual(await self.rows('SELECT decision FROM review_cases ORDER BY id'), [(None,), ('skip',), (None,)])

    async def test_keep_waits_for_feedback_before_advancing(self):
        first = await self.review()
        second = await self.review(mid=90)
        await self.say('/pending')
        await self.press('1')
        await self.press('Оставить')
        self.assertIn(f'#{first} · Комментарий оставлен', self.edits[-1]['text'])
        self.assertNotIn(f'#{second} ·', self.edits[-1]['text'])
        self.assertFalse(await self.scalar('SELECT visible FROM moderator_panels'))
        await panels.cleanup_once(self.pool, self.telegram, self.clock)
        await self.press('Ошибка модели')
        self.assertEqual(await self.scalar('SELECT visible FROM moderator_panels'), [second])
        self.assertEqual(await self.rows('SELECT case_id,answer FROM case_answers'), [(first, 'mistake')])
        await self.press('Оставить')
        self.assertIn(f'#{second} · Комментарий оставлен', self.edits[-1]['text'])
        await self.press('Пропустить')
        self.assertIn('Нет открытых сообщений', self.edits[-1]['text'])
        self.assertEqual(await self.scalar("SELECT case_id FROM case_answers WHERE answer='skip'"), second)

    async def test_delete_waits_then_advances_to_another_case(self):
        await self.click(f'c:{CHANNEL}:1:delete_comments')
        await self.click(self.rule_button('Да, разрешить'))
        cid = await self.review()
        self.job = await self.scalar('SELECT result FROM submissions')
        post = await self.review(post=True)
        await self.say('/pending')
        await self.press('1')
        await self.press('Удалить')
        await self.press('Да, удалить')
        self.assertIn('Удаление ожидается', self.edits[-1]['text'])
        self.assertFalse(await panels.result_once(self.pool, self.telegram, self.clock, settings=self.settings))
        await self.execute()
        await panels.result_once(self.pool, self.telegram, self.clock, settings=self.settings)
        self.assertIn(f'#{cid} · Комментарий удалён', self.edits[-1]['text'])
        self.assertNotIn(f'#{post} ·', self.edits[-1]['text'])
        await self.press('Спам')
        self.assertEqual(await self.scalar('SELECT visible FROM moderator_panels'), [post])
        self.assertEqual(await self.rows('SELECT case_id,answer FROM case_answers'), [(cid, 'spam')])
        await self.press('Завершить проверку')
        self.assertIn('Нет открытых сообщений', self.edits[-1]['text'])

    async def test_bulk_rechecks_access_and_deadline(self):
        await self.review()
        for revoke in (True, False):
            await self.say('/pending')
            await self.press('Массовый пропуск')
            await self.press('Все сообщения')
            if revoke:
                self.revoked.add((GROUP, OWNER))
            else:
                self.now += timedelta(minutes=3)
            await self.press('Да, пропустить (1)')
            self.assertEqual(await self.scalar('SELECT status FROM review_cases'), 'open')
            self.revoked.clear()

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
            (i, 'post', 'Канал', CHANNEL, None, f'Пост {i}', now + timedelta(minutes=minutes), now, None)
            for i, minutes in enumerate([8, 3, 5, 6, 7, 1], 1)
        ]
        conn = AsyncMock()
        conn.execute.return_value.fetchall.return_value = rows
        screen = await panels.page(conn, [CHANNEL], 0, now)
        self.assertEqual(screen.ids, [1, 2, 3, 4, 5])
        self.assertEqual(screen.deadline, now + timedelta(minutes=3))
        self.assertNotIn('Пост 6', screen.text)
        buttons = [b['callback_data'] for row in screen.markup['inline_keyboard'] for b in row]
        self.assertIn('page:5', buttons)
