from datetime import timedelta

from pguard_tg.ui import stream
from pguard_tg.ui.review import digest
from ui_support import OWNER, SECOND, UIFlow


class Digest(UIFlow):
    async def test_digest_replaces_panel_below_stream(self):
        await self.connect()
        await self.click('notices:digest')
        await self.say('/pending')
        old = self.edits[-1]['message_id']
        await self.say('/stream')
        await stream.refresh_once(self.pool, self.telegram, self.settings, self.clock)
        feed = await self.scalar('SELECT message_id FROM stream_views')
        self.assertGreater(feed, old)
        await self.review()
        self.now += timedelta(seconds=15)
        await digest.refresh_once(self.pool, self.telegram, self.clock)
        mid = await self.scalar('SELECT digest_mid FROM recipients')
        self.assertGreater(mid, feed)
        await self.click('digest', mid=mid)
        self.assertEqual(self.edits[-1]['message_id'], mid)
        self.assertEqual(await self.scalar('SELECT message_id FROM moderator_panels'), mid)
        retired = await self.rows('SELECT message_id FROM private_redactions')
        self.assertIn((old,), retired)
        self.assertNotIn((mid,), retired)
        await self.click(self.rule_button('1'), mid=mid)
        self.assertEqual(self.edits[-1]['message_id'], mid)

    async def test_hundred(self):
        await self.connect()
        await self.connect(SECOND)
        third = -1001112229999
        self.links[third] = None
        await self.connect(third)
        await self.click('notices:digest')
        sent, edits = len(self.sent), len(self.edits)
        for i in range(100):
            if i % 3 == 0:
                await self.review(post=True, channel=SECOND, mid=500+i)
            elif i % 3 == 1:
                await self.review(post=True, channel=third, mid=500+i)
            else:
                await self.review(post=True, mid=500+i)
            await digest.refresh_once(self.pool, self.telegram, self.clock)
            self.now += timedelta(milliseconds=600)
        await digest.refresh_once(self.pool, self.telegram, self.clock)
        self.assertEqual(await self.notify(), 0)
        self.assertEqual(len(self.sent), sent+1)
        self.assertLessEqual(len(self.edits)-edits, 6)
        self.assertEqual(await self.scalar('SELECT count(*) FROM review_cases'), 100)
        self.assertNotIn('тестмаркер', self.sent[-1]['text'])
        await self.click('digest', OWNER, mid=sent+1)
        self.assertEqual(await self.scalar('SELECT digest_seen FROM recipients'), 100)
        mid = self.edits[-1]['message_id']
        await self.click(self.rule_button('В меню'), mid=mid)
        await self.click('more', mid=mid)
        await self.click('notices', mid=mid)
        await self.click(self.rule_button('Только по запросу'), mid=mid)
        self.assertEqual(await self.scalar('SELECT notice_mode FROM recipients'), 'quiet')
        await self.review(post=True, mid=999)
        self.now += timedelta(minutes=16)
        self.assertEqual(await digest.refresh_once(self.pool, self.telegram, self.clock), 0)
        self.assertEqual(await self.notify(), 0)

    async def test_empty_to_busy_and_restart(self):
        await self.connect()
        await self.click('notices:digest')
        await self.review(post=True)
        sent = len(self.sent)
        await digest.refresh_once(self.pool, self.telegram, self.clock)
        await self.conn.execute("UPDATE review_cases SET status='superseded'")
        self.now += timedelta(seconds=10)
        await digest.refresh_once(self.pool, self.telegram, self.clock)
        self.assertIn('Всё проверено', self.edits[-1]['text'])
        await self.review(post=True, mid=998)
        self.now += timedelta(seconds=10)
        await digest.refresh_once(self.pool, self.telegram, self.clock)
        self.assertEqual(len(self.sent), sent + 1)
        self.now += timedelta(minutes=15)
        await digest.refresh_once(self.pool, self.telegram, self.clock)
        self.assertEqual(len(self.sent), sent + 2)
        self.now += timedelta(minutes=15)
        await digest.refresh_once(self.pool, self.telegram, self.clock)
        self.assertEqual(len(self.sent), sent + 2)

    async def test_retry_after_then_unknown(self):
        from pguard_tg.clients.common import ApiError
        await self.connect()
        await self.click('notices:digest')
        await self.review(post=True)
        self.error = 429
        with self.assertRaises(ApiError):
            await digest.refresh_once(self.pool, self.telegram, self.clock)
        self.now += timedelta(seconds=14)
        self.assertFalse(await digest.refresh_once(self.pool, self.telegram, self.clock))
        self.now += timedelta(seconds=1)
        self.error = 'timeout'
        self.assertTrue(await digest.refresh_once(self.pool, self.telegram, self.clock))
        attempts = self.methods.count('sendMessage')
        self.error = None
        self.now += timedelta(minutes=16)
        await digest.refresh_once(self.pool, self.telegram, self.clock)
        self.assertEqual(self.methods.count('sendMessage'), attempts)

    async def test_open_queue_before_delivery(self):
        await self.connect()
        await self.click('notices:digest')
        await self.review(post=True)
        await self.say('/pending')
        self.assertEqual(await digest.refresh_once(self.pool, self.telegram, self.clock), 0)
        await self.review(post=True, mid=777)
        self.assertEqual(await digest.refresh_once(self.pool, self.telegram, self.clock), 1)
        self.assertIn('На проверке · 2', self.sent[-1]['text'])
