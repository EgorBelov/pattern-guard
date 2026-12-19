from datetime import timedelta

from pguard_tg.ui import digest
from ui_support import OWNER, SECOND, UIFlow


class Digest(UIFlow):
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
        await self.click('notices:quiet')
        await self.review(post=True, mid=999)
        self.now += timedelta(minutes=16)
        self.assertEqual(await digest.refresh_once(self.pool, self.telegram, self.clock), 0)
        self.assertEqual(await self.notify(), 0)
