import unittest
from datetime import timedelta
from html import unescape

import httpx

from pguard_tg.ui import stream
from pguard_tg.ui.dialog import DENIED
from support import NOW
from ui_support import CHANNEL, OTHER, OWNER, SECOND, UIFlow


class Rendering(unittest.TestCase):
    def test_long_rows_stay_whole_and_escape_after_splitting(self):
        rows = [dict(kind='comment', received_at=NOW, finished_at=NOW + timedelta(milliseconds=1250),
                     body=f'{i:02} <b>\n&' + '𐐷' * 80, stale=False, status='completed', skip_reason=None,
                     recommendation='review', matched=['spam', 'profanity']) for i in range(50)]
        pages = stream._pages(rows).messages
        self.assertGreater(len(pages), 1)
        lines = []
        for page in pages:
            self.assertNotIn('<pre>', page)
            self.assertNotIn('<b>', page)
            text = unescape(page)
            self.assertLessEqual(len(text.encode('utf-16-le')), 8192)
            lines.extend(text.split('\n\n'))
        self.assertEqual(len(lines), 50)
        for i, line in enumerate(lines):
            self.assertIn(f'{i:02} <b> &', line)
            self.assertIn('Мат, Спам', line)
            self.assertIn('назад', line)
            self.assertTrue(line.endswith('1.2 с'))
        self.assertEqual(len(stream._pages(rows[:15]).messages), 1)


class Streams(UIFlow):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.analytics = []
        self.edit_error = None
        self.api_error = False
        await self.connect()
        self.sent.clear()

    def api(self, req):
        if not req.url.path.startswith('/v1/analytics/'):
            return super().api(req)
        self.assertEqual(req.method, 'GET')
        self.assertEqual(req.url.params['source'], 'live')
        name = req.url.path.rsplit('/', 1)[-1]
        self.analytics.append((name, req.url.params['hours']))
        if self.api_error:
            return httpx.Response(503, json={})
        return httpx.Response(200, json={
            'summary': dict(classifications=42, allowed=39, review=2, errors=1),
            'signals': {'spam': 5, '<untrusted>': 3},
            'usage': dict(calls=36, known_cost_usd=0.1, unpriced_calls=2),
        }[name])

    def transport(self, req):
        if req.url.path.endswith('/editMessageText') and self.edit_error:
            return httpx.Response(self.edit_error, json={'ok': False, 'parameters': {'retry_after': 12},
                                  'description': 'Bad Request: message is not modified'})
        return super().transport(req)

    async def post(self, mid, body, channel=CHANNEL):
        await self.receive({'channel_post': {'message_id': mid, 'chat': {'id': channel, 'type': 'channel'},
                                            'date': int(self.now.timestamp()), 'text': body}})

    async def tick(self, seconds=0):
        self.now += timedelta(seconds=seconds)
        return await stream.refresh_once(self.pool, self.telegram, self.settings, self.clock)

    async def test_one_message_only_changes_stop_and_timeout(self):
        await self.say('/stream')
        self.assertEqual(await self.tick(), 1)
        self.assertEqual(len(self.sent), 1)
        await self.say('/stream')
        await self.post(20, '<test>')
        self.assertEqual(await self.tick(2), 0)
        await self.tick(1)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.edits[-1]['message_id'], 1)
        self.assertEqual(self.edits[-1]['parse_mode'], 'HTML')
        self.assertIn('&lt;test&gt;', self.edits[-1]['text'])
        await self.tick(3)
        self.assertEqual(len(self.edits), 1)
        await self.say('/stream stop')
        self.assertEqual(await self.tick(3), 0)
        await self.say('/stream')
        await self.tick()
        self.assertEqual(await self.tick(900), 0)
        self.assertEqual(await self.scalar('SELECT count(*) FROM stream_views'), 0)

    async def test_stop_button_bound_to_active_message(self):
        await self.say('/stream')
        await self.tick()
        stop = self.sent[-1]['reply_markup']['inline_keyboard'][0][0]['callback_data']
        self.assertEqual(stop, '/stream stop')
        await self.click(stop, mid=999)
        self.assertEqual(await self.scalar('SELECT count(*) FROM stream_views'), 1)
        await self.click(stop, mid=1)
        self.assertEqual(self.edits[-1]['text'], 'Лента остановлена.')
        self.assertEqual(self.edits[-1]['message_id'], 1)
        self.assertEqual(await self.tick(3), 0)

    async def test_backoff_first_send_edit_and_not_modified(self):
        await self.say('/stream')
        self.error = 429
        await self.tick()
        self.error = None
        await self.post(21, 'первый')
        self.assertEqual(await self.tick(14), 0)
        await self.tick(1)
        self.assertIn('первый', self.sent[-1]['text'])
        await self.post(22, 'второй')
        self.edit_error = 429
        await self.tick(3)
        self.assertEqual(await self.tick(11), 0)
        self.edit_error = 400
        await self.tick(1)
        self.edit_error = None
        await self.tick(3)
        self.assertFalse(self.edits)
        await self.post(23, 'третий')
        await self.tick(3)
        self.assertIn('третий', self.edits[-1]['text'])

    async def test_no_retry_of_uncertain_initial_send(self):
        await self.say('/stream')
        self.error = 'timeout'
        await self.tick()
        self.error = None
        self.assertEqual(await self.tick(30), 0)
        self.assertFalse(self.sent)

    async def test_last_range_order_and_stream_window(self):
        for i in range(21):
            await self.post(i + 1, f'строка-{i:02}')
            self.now += timedelta(seconds=1)
        for cmd in ('/last 0', '/last 51', '/last xyz'):
            await self.say(cmd)
            self.assertIn('1–50', self.sent[-1]['text'])
        await self.say('/last')
        self.assertEqual(self.sent[-1]['text'].count('строка-'), 20)
        self.assertNotIn('строка-00', self.sent[-1]['text'])
        await self.say('/last 1')
        self.assertIn('строка-20', self.sent[-1]['text'])
        self.assertEqual(self.sent[-1]['text'].count('строка-'), 1)
        await self.say('/stream')
        await self.tick()
        text = self.sent[-1]['text']
        self.assertEqual(text.count('строка-'), 15)
        self.assertLess(text.index('строка-20'), text.index('строка-06'))

    async def test_scope_and_revocation(self):
        await self.connect(SECOND, OTHER)
        await self.post(21, 'видно')
        await self.post(22, 'скрыто', SECOND)
        await self.say('/last 50')
        self.assertIn('видно', self.sent[-1]['text'])
        self.assertNotIn('скрыто', self.sent[-1]['text'])
        await self.say('/stats')
        self.assertFalse(self.analytics)
        self.assertIn('Получено: 1', self.sent[-1]['text'])
        await self.say('/stream')
        await self.tick()
        self.assertNotIn('скрыто', self.sent[-1]['text'])
        self.revoked.add((CHANNEL, OWNER))
        await self.post(23, 'отозвано')
        await self.tick(3)
        self.assertFalse(self.edits)
        self.assertEqual(await self.scalar('SELECT count(*) FROM stream_views'), 0)
        await self.say('/stats')
        self.assertEqual(self.sent[-1]['text'], DENIED)
        self.assertFalse(self.analytics)

    async def test_local_and_integration_separate(self):
        cid = await self.review(post=True)
        self.now += timedelta(hours=2)
        await self.conn.execute("""UPDATE review_cases SET status='resolved',decision='delete',decided_by=%s,
                                   decided_at=%s WHERE id=%s""", (OWNER, self.now, cid))
        await self.conn.execute("INSERT INTO moderation_actions(case_id,status) VALUES (%s,'unknown')", (cid,))
        await self.conn.execute("""INSERT INTO case_answers(case_id,question,author_id,answer)
                                   VALUES (%s,'delete',%s,'skip')""", (cid, OWNER))
        await self.say('/stats')
        self.assertNotIn('p95', self.sent[-1]['text'])
        self.assertFalse(self.analytics)
        await self.say('/stats_full')
        self.assertCountEqual(self.analytics, [(k, h) for k in ('summary', 'signals', 'usage') for h in ('1', '24')])
        text = self.sent[-1]['text']
        self.assertIn('Получено: 0', text)
        self.assertIn('Получено: 1', text)
        self.assertIn('Медиана до результата: 0.0 с', text)
        self.assertEqual(text.count('Удалено: 0 · исход неизвестен: 1'), 2)
        self.assertIn('пропущено 1, без ответа 0', text)
        self.assertIn('Попыток: 42', text)
        self.assertIn('Спам: 5', text)
        self.assertNotIn('untrusted', text)
        self.assertIn('Вызовов модели: 36', text)
        self.api_error = True
        await self.say('/stats_full')
        self.assertIn('Получено: 1', self.sent[-1]['text'])
        self.assertIn('временно недоступна', self.sent[-1]['text'])
