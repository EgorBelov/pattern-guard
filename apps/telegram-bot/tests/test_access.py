from ui_support import CHANNEL, SECOND, OTHER, OWNER, UIFlow


class TestAccess(UIFlow):
    async def test_isolation_across_two_pairs(self):
        await self.connect()
        await self.connect(SECOND, OTHER)
        await self.say(f'/profile {SECOND} another', OTHER)
        await self.click(self.sent[-1]['reply_markup']['inline_keyboard'][0][0]['callback_data'], OTHER)
        first = await self.review()
        second = await self.review(post=True, channel=SECOND)
        self.assertCountEqual(await self.rows('SELECT case_id,moderator_id FROM notifications'),
                              [(first, OWNER), (second, OTHER)])
        for user, own, hidden, profile, secret in [(OWNER, first, second, 'tg-test', 'another'),
                                                   (OTHER, second, first, 'another', 'tg-test')]:
            await self.say('/pending', user)
            self.assertIn(f'/case {own}', str(self.sent[-1]))
            self.assertNotIn(f'/case {hidden}', str(self.sent[-1]))
            await self.say(f'/case {hidden}', user)
            self.assertIn('Недоступно', self.sent[-1]['text'])
            await self.say('/status_full', user)
            self.assertIn(profile, self.sent[-1]['text'])
            self.assertNotIn(secret, self.sent[-1]['text'])
            self.assertNotIn('тестмаркер', self.sent[-1]['text'])
        await self.notify()
        await self.notify()
        self.assertEqual([x['chat_id'] for x in self.sent[-2:]], [OWNER, OTHER])

    async def test_revocation_and_private_only(self):
        await self.say('/start', 77)
        self.assertEqual(await self.rows('SELECT user_id FROM recipients'), [])
        await self.connect()
        cid = await self.review()
        self.revoked.add((CHANNEL, OWNER))
        await self.notify()
        self.assertEqual(await self.scalar('SELECT delivery_status FROM notifications'), 'pending')
        await self.say('/pending')
        self.assertNotIn('/case', str(self.sent[-1]))
        await self.say(f'/case {cid}')
        self.assertIn('Недоступно', self.sent[-1]['text'])
        before = len(self.sent)
        await self.receive({'message': {'chat': {'id': CHANNEL, 'type': 'channel'}, 'message_id': 5,
                                        'from': {'id': OWNER}, 'text': '/start'}})
        self.assertEqual(before, len(self.sent))

    async def test_backfill_and_role_removal(self):
        await self.connect()
        await self.say(f'/add {CHANNEL} {OTHER}')
        await self.review()
        self.assertEqual(await self.rows('SELECT moderator_id FROM notifications'), [(OWNER,)])
        await self.say('/start', OTHER)
        await self.say('/start', OTHER)
        self.assertEqual(await self.scalar('SELECT count(*) FROM notifications'), 2)
        await self.say(f'/remove {CHANNEL} {OTHER}')
        await self.notify()
        self.assertEqual(self.sent[-1]['chat_id'], OWNER)
        self.assertEqual(await self.notify(), 0)
        await self.say('/pending', OTHER)
        self.assertNotIn('/case', str(self.sent[-1]))

    async def test_pending_cursor(self):
        await self.connect()
        for mid in range(1, 22):
            await self.review(post=True, mid=mid)
        await self.say('/pending')
        rows = self.sent[-1]['reply_markup']['inline_keyboard']
        self.assertEqual(len(rows), 22)
        self.assertEqual(rows[-2][0]['callback_data'], '/pending 20')
        await self.click('/pending 20')
        self.assertEqual(self.edits[-1]['message_id'], len(self.sent))
        rows = self.edits[-1]['reply_markup']['inline_keyboard']
        self.assertEqual([row[0]['callback_data'] for row in rows], ['/case 21', 'home'])
