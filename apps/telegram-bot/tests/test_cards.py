import unittest
from datetime import timedelta
from html import unescape
from unittest.mock import patch

from pguard_tg.cleanup import expire_batch, redact_once
from pguard_tg.ui import render
from pguard_tg.ui.review import cards
from support import NOW, SCENARIO
from ui_support import GROUP, LOCAL, OWNER, UIFlow


class Rendering(unittest.TestCase):
    def render(self, verdict):
        case = dict(id=1, kind='comment', chat_id=GROUP, message_id=83, tg_date=NOW,
                    body='<тест> & ' + '🪐' * 900, context_snapshot=[{'text': '<пример>'}],
                    result={'verdict': verdict}, group_title='Название &')
        text, markup = render.card(case, details=True)
        self.assertIsNone(markup)
        self.assertLessEqual(len(unescape(text).encode('utf-16-le')), 8192)
        self.assertIn('Родитель: &lt;пример&gt;', text)
        self.assertIn('Комментарий: &lt;тест&gt; &amp;', text)
        self.assertNotIn('<тест>', text)
        self.assertIn('🪐…', text)
        return text

    def test_schemas_and_evidence(self):
        local = self.render(LOCAL)
        self.assertIn('Стоп-слово: тестмаркер', local)
        self.assertNotIn('Мат:', local)
        self.assertNotIn('Модель:', local)
        verdict = dict(schema_version='7', signals=dict(profanity=0, identity_attack=None, spam=2, evidence=[
            dict(signal='spam', source_id=f'{GROUP}:83', quote='<тест>'),
            dict(signal='spam', source_id='wrong', quote='скрыто')]), model='demo', cache_hit=False,
            usage={'total_tokens': 123}, latency_ms=51, matched_stop_words=['<метка>'])
        text = self.render(verdict)
        for item in ('Мат: 0', 'Групповая нападка: нет оценки', 'Спам: 2', 'эта реплика: «&lt;тест&gt;»',
                     'Токены: 123', '51 мс', 'кэш: нет', '&lt;метка&gt;'):
            self.assertIn(item, text)
        self.assertNotIn('скрыто', text)
        text = self.render(dict(verdict, schema_version='8', reason='unresolved_refinement',
                                refinement={'classes': ['spam'], 'status': 'unresolved'}))
        self.assertIn('Уточнение (Спам): остались сомнения', text)
        self.assertIn('неопределённость', text)

    def test_partial_scores(self):
        text = self.render(dict(schema_version='11', prompt_version='none', signals={'spam': None}))
        self.assertIn('Модель не вызывалась', text)
        self.assertIn('Спам: нет оценки', text)
        self.assertIn('без цитат', self.render(dict(schema_version='13', signals={'spam': 1})))

    def test_gigachat_scores_and_filter(self):
        text = self.render(dict(schema_version='9', signals={'spam': 1}, reason='moderation_signal'))
        self.assertIn('Спам: 1', text)
        self.assertIn('без цитат', text)
        self.assertNotIn('Неизвестная схема', text)
        for error in ('content_filter', 'response_filter'):
            self.assertIn('фильтрации', render._explain({'result': {'error': error}}, False)[0])

    def test_manual_check_reasons(self):
        for error, phrase in [('provider_connect_timeout', 'установить соединение'),
                              ('provider_timeout', 'не получен вовремя'), ('provider_http_429', 'ограничил'),
                              ('provider_http_503', 'вернул ошибку'), ('provider_connection', 'подключиться'),
                              ('invalid_model_output', 'прочитать'), ('single_pass_interrupted', 'прервалась'),
                              ('private-internal-error', 'Нет достоверной оценки')]:
            for details in (False, True):
                text = render._explain({'result': {'error': error}}, details)[0]
                self.assertIn(phrase, text)
                self.assertIn('вручную', text)
                self.assertNotIn(error, text)

    def test_missing_and_unknown_verdict(self):
        self.assertIn('Нет достоверной оценки', self.render(None))
        text = self.render({'schema_version': '999', 'model': 'hidden'})
        self.assertIn('Неизвестная схема', text)
        self.assertNotIn('hidden', text)


class TestCards(UIFlow):
    async def test_reissued_card_and_every_detail_are_redacted(self):
        await self.connect()
        cid = await self.review()
        await self.notify()
        original = len(self.sent)
        for _ in range(2):
            await self.click(f'r:{cid}:i', mid=original)
            self.assertIn('Комментарий:', self.sent[-1]['text'])
        await self.say(f'/case {cid}')
        await self.notify()
        current = len(self.sent)
        self.assertEqual(current, original + 3)
        await self.click(f'r:{cid}:k', mid=original)
        self.assertEqual(await self.scalar('SELECT status FROM review_cases'), 'open')
        self.assertEqual(await redact_once(self.pool, self.telegram, self.clock), 1)
        self.assertEqual(self.private_deletes[-1]['message_id'], original)
        self.assertEqual(await redact_once(self.pool, self.telegram, self.clock), 0)

        self.now = await self.scalar('SELECT max(expires_at) FROM messages')
        await expire_batch(self.conn, self.now)
        await self.refresh()
        for _ in range(2):
            self.assertEqual(await redact_once(self.pool, self.telegram, self.clock), 1)
        self.assertEqual(await redact_once(self.pool, self.telegram, self.clock), 0)
        self.assertCountEqual([(e['chat_id'], e['message_id']) for e in self.edits + self.private_deletes],
                              [(OWNER, mid) for mid in range(original, current + 1)])
        self.assertFalse(any('тестмаркер' in e['text'] for e in self.edits))
        self.assertEqual(await self.scalar('SELECT count(*) FROM private_redactions'), 0)

    async def test_details_expire_with_visible_parent_only(self):
        await self.connect()
        await self.review(post=True)
        self.now += timedelta(hours=1)
        cid = await self.review()
        await self.notify()
        await self.notify()
        mid = await self.scalar(f'SELECT chat_message_id FROM notifications WHERE case_id={cid}')
        await self.click(f'r:{cid}:i', mid=mid)
        self.assertIn('Родитель:', self.sent[-1]['text'])
        first = len(self.sent)
        self.now = await self.scalar('SELECT min(expires_at) FROM messages')
        await self.click(f'r:{cid}:i', mid=mid)
        self.assertNotIn('Родитель:', self.sent[-1]['text'])
        self.assertEqual(await redact_once(self.pool, self.telegram, self.clock), 1)
        self.assertEqual(self.private_deletes[-1]['message_id'], first)
        self.assertEqual(await redact_once(self.pool, self.telegram, self.clock), 0)
        self.now += timedelta(hours=1)
        self.assertEqual(await redact_once(self.pool, self.telegram, self.clock), 1)
        self.assertEqual(self.private_deletes[-1]['message_id'], first + 1)

    async def test_fixture_card_edit_late_callback(self):
        await self.connect()
        for update in SCENARIO['updates'][1:3]:
            await self.receive(update)
        cid = await self.review()
        self.assertEqual(await self.notify(), 1)
        self.assertEqual(await self.notify(), 0)
        card = self.sent[-1]
        mid = len(self.sent)
        self.assertIn('Стоп-слово: тестмаркер', card['text'])
        self.assertNotIn('Мат:', card['text'])
        self.assertIn(f'r:{cid}:k', str(card))
        self.assertNotIn('Удалить', str(card))
        self.assertIn('/83', str(card))
        await self.click(f'r:{cid}:i', mid=mid)
        self.assertIn('Схема 5', self.sent[-1]['text'])
        await self.receive(SCENARIO['updates'][5])
        self.assertEqual(await self.refresh(), 1)
        self.assertEqual(self.edits[-1]['message_id'], mid)
        self.assertEqual(self.edits[-1]['reply_markup'], {'inline_keyboard': []})
        await self.click(f'r:{cid}:k', mid=mid)
        self.assertEqual(await self.rows('SELECT status,decision FROM review_cases'), [('superseded', None)])

    async def test_timeout_unknown_manual_restore_and_restart(self):
        await self.connect()
        cid = await self.review(verdict=None)
        self.error = 'timeout'
        self.assertEqual(await self.notify(), 1)
        self.assertEqual(await self.scalar('SELECT delivery_status FROM notifications'), 'unknown')
        self.error = None
        self.assertEqual(await self.notify(), 0)
        await self.say(f'/case {cid}')
        await self.notify()
        self.assertIn('Нет достоверной оценки', self.sent[-1]['text'])
        old = len(self.sent)
        await self.say(f'/case {cid}')
        await self.notify()
        await self.click(f'r:{cid}:k', mid=old)
        self.assertEqual(await self.scalar('SELECT status FROM review_cases'), 'open')
        await self.conn.execute("UPDATE notifications SET delivery_status='sending'")
        await cards.recover(self.conn)
        self.assertEqual(await self.scalar('SELECT delivery_status FROM notifications'), 'unknown')

    async def test_429_and_403(self):
        await self.connect()
        await self.review()
        self.error = 429
        await self.notify()
        self.assertEqual(await self.notify(), 0)
        self.now += timedelta(seconds=16)
        self.error = 403
        await self.notify()
        self.assertFalse(await self.scalar('SELECT active FROM recipients'))
        self.error = None
        await self.say('/start')
        self.assertEqual(await self.notify(), 1)

    async def test_edit_while_sending_revokes_returned_card(self):
        await self.connect()
        await self.review()
        send = self.telegram.send

        async def edit_during_send(*args):
            self.assertEqual(await self.scalar('SELECT delivery_status FROM notifications'), 'sending')
            await self.receive(SCENARIO['updates'][5])
            return await send(*args)

        with patch.object(self.telegram, 'send', edit_during_send):
            await self.notify()
        self.assertEqual(await self.refresh(), 1)
        self.assertEqual(self.edits[-1]['message_id'], len(self.sent))
        self.assertIn('устарела', self.edits[-1]['text'])

    async def test_expired_case_cannot_be_resolved(self):
        await self.connect()
        cid = await self.review()
        await self.notify()
        self.now += timedelta(days=self.settings.behavior.retention_days)
        await self.click(f'r:{cid}:k')
        self.assertIsNone(await self.scalar('SELECT decision FROM review_cases'))
        self.assertEqual(await self.refresh(), 1)
        await self.say('/pending')
        self.assertNotIn(f'/case {cid}', str(self.sent[-1]))
