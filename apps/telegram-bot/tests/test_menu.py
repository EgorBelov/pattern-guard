import asyncio
from datetime import timedelta
from unittest.mock import patch

from pguard_tg.clients.common import ApiError
from pguard_tg.ui import menu, stream
from pguard_tg.ui.review import cards
from pguard_tg.ui.sources.connections import recheck
from ui_support import CHANNEL, OWNER, UIFlow


class TestMenu(UIFlow):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.connect()

    async def test_leave_picker_by_menu_command_or_cancel(self):
        await self.say('/start')
        mid = len(self.sent)
        await self.click('connect', mid=mid)
        keys = self.sent[-1]['reply_markup']['keyboard']
        self.assertEqual(keys[-1][0]['text'], 'Отмена')
        await self.click('more', mid=mid)
        self.assertEqual(self.sent[-1]['reply_markup'], {'remove_keyboard': True})
        self.assertEqual(self.edits[-1]['message_id'], mid)
        self.assertFalse(await self.rows('SELECT 1 FROM connection_requests'))
        await self.click('connect_chat', mid=mid)
        await self.say('Отмена')
        self.assertEqual(self.sent[-1]['reply_markup'], {'remove_keyboard': True})
        self.assertFalse(await self.rows('SELECT 1 FROM connection_requests'))
        await self.click(f'c:{CHANNEL}:1:add_mod', mid=mid)
        self.assertIn('Отмена', str(self.sent[-1]['reply_markup']['keyboard']))
        self.now += timedelta(minutes=6)
        await self.say('/pending')
        self.assertEqual(self.sent[-2]['reply_markup'], {'remove_keyboard': True})
        self.assertFalse(await self.rows('SELECT 1 FROM team_requests'))

    async def test_pending_after_stream_opens_below_it(self):
        await self.say('/help')
        old = len(self.sent)
        await self.click('/stream', mid=old)
        await stream.refresh_once(self.pool, self.telegram, self.settings, self.clock)
        feed = len(self.sent)
        self.assertGreater(feed, old)
        await self.say('/pending')
        mid = self.edits[-1]['message_id']
        self.assertGreater(mid, feed)
        self.assertIn((old,), await self.rows('SELECT message_id FROM private_redactions'))
        await self.click(self.rule_button('Обновить'), mid=mid)
        self.assertEqual(self.edits[-1]['message_id'], mid)
        self.assertEqual(len(self.sent), mid)

    async def test_native_commands_are_private_and_role_specific(self):
        reviewer = 444444444
        await self.say(f'/reviewer {CHANNEL} {reviewer}')
        await self.say('/start', reviewer)
        installed = {}
        requests = []
        call = self.telegram._call

        async def record(method, **fields):
            requests.append((method, fields))
            return await call(method, **fields)

        with patch.object(self.telegram, '_call', record):
            for _ in range(2):
                await menu.sync(self.pool, self.telegram, self.settings, installed)
        self.assertEqual(len(requests), 4)
        for method, fields in requests:
            if method == 'setChatMenuButton':
                self.assertEqual(fields['menu_button'], {'type': 'commands'})
                self.assertIn(fields['chat_id'], (OWNER, reviewer))
            else:
                self.assertEqual(fields['scope']['type'], 'chat')
                self.assertEqual(fields['commands'][0]['command'], 'start')
                keys = {item['command'] for item in fields['commands']}
                if fields['scope']['chat_id'] == OWNER:
                    self.assertEqual(keys, {'start', 'pending', 'help'})
                    self.assertNotIn('audit', keys)
                else:
                    self.assertEqual(keys, {'audit', 'start', 'help'})

    async def test_navigation_reuses_message_and_rechecks_queue(self):
        await self.say('/start')
        mid = len(self.sent)
        self.assertIn('Всё проверено', self.sent[-1]['text'])
        self.assertNotIn('Разобрать', str(self.sent[-1]))
        self.assertIn('Обновить очередь', str(self.sent[-1]))
        await self.review(post=True)
        for command in ['more', '/help', 'home', 'connections', 'home', '/stats', 'home',
                        'more', '/status', 'home'] * 3:
            await self.click(command, mid=mid)
            self.assertEqual(self.edits[-1]['message_id'], mid)
            if command == 'home':
                self.assertIn('Разобрать очередь (1)', str(self.edits[-1]))
            else:
                self.assertEqual(self.rule_button('‹ В меню'), 'home')
        self.assertEqual(len(self.edits), 30)
        self.assertEqual(len(self.sent), mid)
        self.revoked.add((CHANNEL, OWNER))
        await self.click('/pending', mid=mid)
        self.assertNotIn('/case', str(self.edits[-1]))
        self.assertIn('Нет открытых', self.edits[-1]['text'])

    async def test_missing_menu_replaced_once_and_timeout_never_replayed(self):
        await self.say('/start')
        mid = len(self.sent)
        with patch.object(self.telegram, 'edit', side_effect=ApiError('telegram_timeout', retryable=True)):
            await self.click('more')
        self.assertEqual(len(self.sent), mid)
        with patch.object(self.telegram, 'edit', side_effect=ApiError('telegram_bad_request', status=400)):
            await self.click('more')
        self.assertEqual(len(self.sent), mid + 1)
        self.assertIn('‹ В меню', str(self.sent[-1]))

    async def test_settings_edit_in_place_and_ignore_stale_click(self):
        await self.say('/connections')
        mid = len(self.sent)
        await self.click(f'c:{CHANNEL}:1:show')
        await self.click(f'c:{CHANNEL}:1:notify')
        await self.click(f'c:{CHANNEL}:1:notify')
        self.assertEqual(len(self.sent), mid)
        self.assertEqual([x['message_id'] for x in self.edits], [mid] * 3)
        self.assertIn('Работает', self.edits[-1]['text'])
        self.assertIn('Показаны текущие', self.edits[-1]['text'])
        self.assertIn('выкл', self.edits[-2]['reply_markup']['inline_keyboard'][0][0]['text'])
        self.assertIn(f'c:{CHANNEL}:2:scope', str(self.edits[-1]))
        self.assertEqual(await self.rows('SELECT state,notify,revision FROM connections'), [('active', False, 2)])
        await self.click(f'c:{CHANNEL}:2:moderate_posts')
        self.assertEqual(await self.rows('SELECT state,moderate_posts FROM connections'), [('active', False)])

    async def test_manual_pause_is_visible_and_respected(self):
        await self.click(f'c:{CHANNEL}:1:pause')
        await recheck(self.pool, self.telegram, self.settings)
        await self.say('/status')
        self.assertIn('на паузе: 1', self.sent[-1]['text'])
        await self.click(f'c:{CHANNEL}:2:resume')
        self.assertIn('Работает', self.edits[-1]['text'])
        self.assertEqual(await self.rows('SELECT state,pause_reason FROM connections'), [('active', None)])

    async def test_timeout_does_not_pause_or_expose_content(self):
        await self.review(post=True)
        before = len(self.sent)
        with patch.object(self.telegram, 'get_chat', side_effect=ApiError('telegram_timeout', retryable=True)):
            await recheck(self.pool, self.telegram, self.settings)
            await self.notify()
        self.assertEqual(before, len(self.sent))
        self.assertEqual(await self.scalar('SELECT state FROM connections'), 'active')
        self.assertEqual(await self.rows('SELECT preflight_failures,last_check_error,next_at FROM notifications'),
                         [(1, 'telegram_timeout', self.now + timedelta(seconds=1))])
        self.now += timedelta(seconds=1)
        await self.notify()
        self.assertEqual(await self.scalar('SELECT first_sent_at-first_check_at FROM notifications'), timedelta(seconds=1))
        self.now += timedelta(minutes=1)
        await self.say('/case 1')
        await self.notify()
        self.assertEqual(await self.scalar('SELECT sent_at-first_sent_at FROM notifications'), timedelta(minutes=1))

    async def test_card_budget_and_retry_after(self):
        budget = cards.CardPacer()
        for _ in range(3):
            self.assertTrue(budget.reserve(1, 100))
        self.assertFalse(budget.reserve(1, 100.9))
        self.assertTrue(budget.reserve(2, 100.9))
        self.assertEqual(budget.blocked(100.9), [1])
        self.assertTrue(budget.reserve(1, 101))
        budget = cards.CardPacer()
        await self.review(post=True, mid=44)
        await self.review(post=True, mid=45)
        error = ApiError('telegram_rate_limit', status=429, retryable=True, retry_after=20)
        with patch.object(self.telegram, 'send', side_effect=error) as send:
            for expected in (1, 0):
                self.assertEqual(await cards.notify_once(self.pool, self.telegram, self.clock, pacer=budget), expected)
            send.assert_awaited_once()
        self.assertEqual(await self.scalar("SELECT count(*) FROM notifications WHERE delivery_status='pending'"), 2)
        self.assertEqual(await self.scalar('SELECT max(next_at) FROM notifications'), self.now + timedelta(seconds=20))

    async def test_slow_check_does_not_block_second_card(self):
        first = await self.review(post=True, mid=44)
        second = await self.review(post=True, mid=45)
        waiting = asyncio.Event()
        release = asyncio.Event()
        get = self.telegram.get_chat
        checking = set()

        async def slow(chat):
            if not waiting.is_set():
                waiting.set()
                await release.wait()
            return await get(chat)

        async def notify():
            return await cards.notify_once(self.pool, self.telegram, self.clock, checking=checking)

        with patch.object(self.telegram, 'get_chat', slow):
            async with asyncio.timeout(5), asyncio.TaskGroup() as group:
                group.create_task(notify())
                await waiting.wait()
                await notify()
                self.assertEqual(await self.scalar("SELECT case_id FROM notifications WHERE delivery_status='sent'"), second)
                release.set()
        self.assertFalse(checking)
        self.assertEqual(await self.rows('SELECT case_id FROM notifications ORDER BY chat_message_id'), [(second,), (first,)])
