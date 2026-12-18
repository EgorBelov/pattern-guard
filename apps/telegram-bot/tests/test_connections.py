import asyncio
import shutil
from contextlib import asynccontextmanager
from unittest.mock import patch
import tempfile
from datetime import timedelta
from pathlib import Path

from database import DatabaseCase
from pguard_tg.app.diagnostics import probe
from pguard_tg.app.runtime import check, serve
from pguard_tg.db.pool import bot_lock
from pguard_tg.db import inbox, jobs
from pguard_tg.db.migrate import MIGRATIONS, migrate
from pguard_tg.intake.ingest import apply_update
from pguard_tg.ui.connections import recheck
from support import NOW, SCENARIO, config
from ui_support import CHANNEL, GROUP, SECOND, OTHER, OWNER, UIFlow


class TestMigration(DatabaseCase):
    async def test_preserve_b5_binding_history_offset(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        shutil.copy(MIGRATIONS / '001_initial.sql', root)
        await migrate(self.url, root)
        settings = config().settings
        await self.conn.execute('INSERT INTO polling_state(bot_id,channel_id,discussion_chat_id,next_offset) VALUES (%s,%s,%s,502)',
                                (settings.telegram.bot_id, CHANNEL, GROUP))
        await self.conn.execute("INSERT INTO telegram_updates(bot_id,update_id,outcome) VALUES (%s,501,'enqueued')",
                                (settings.telegram.bot_id,))
        await self.conn.execute('INSERT INTO message_heads VALUES (%s,42,1)', (CHANNEL,))
        await migrate(self.url)
        for _ in range(2):
            await inbox.bind_chats(self.conn, settings)
        self.assertEqual(await inbox.read_offset(self.conn, NOW), 502)
        self.assertEqual(await apply_update(self.conn, settings, SCENARIO['updates'][0], NOW), 'duplicate')
        self.assertEqual(await self.rows('SELECT version FROM message_heads'), [(1,)])
        self.assertEqual(await self.rows('SELECT channel_id,moderators,profile_id,state FROM connections'),
                         [(CHANNEL, [OWNER, OTHER], 'tg-test', 'active')])


class TestConnections(UIFlow):
    async def test_empty_start_and_confirm_only(self):
        await probe(self.telegram, self.guard, self.settings)
        self.assertNotIn('getChat', self.methods)
        await self.receive({'my_chat_member': {'chat': {'id': CHANNEL}}})
        token = await self.begin()
        shared = {'request_id': token, 'chat_id': CHANNEL}
        await self.say(shared)
        for expected in [str(CHANNEL), str(GROUP), 'tg-test', 'Получатель', 'без удаления']:
            self.assertIn(expected, self.sent[-1]['text'])
        await self.say({**shared, 'chat_id': SECOND})
        await self.receive(SCENARIO['updates'][0])
        self.assertEqual(await self.rows('SELECT 1 FROM messages'), [])
        await self.click(f'confirm:{token}')
        await self.click(f'confirm:{token}')
        await inbox.bind_chats(self.conn, self.settings)
        self.assertEqual(await self.rows('SELECT channel_id,state FROM connections'), [(CHANNEL, 'active')])
        await self.receive({'channel_post': SCENARIO['updates'][0]['channel_post']})
        self.assertEqual(await self.scalar('SELECT count(*) FROM submissions'), 1)

    async def test_forgery_expiry_cancel_and_lost_rights(self):
        token = await self.begin()
        shared = {'request_id': token, 'chat_id': CHANNEL}
        await self.say('/start', OTHER)
        await self.say(shared, OTHER)
        await self.say(shared, chat=OTHER)
        await self.say({**shared, 'request_id': token + 1})
        self.assertNotIn('getChat', self.methods)
        self.now += timedelta(minutes=6)
        await self.say(shared)
        self.assertNotIn('getChat', self.methods)
        for reason in ('cancel', 'rights', 'link'):
            token = await self.begin()
            await self.say({**shared, 'request_id': token})
            if reason == 'cancel':
                await self.click(f'cancel:{token}')
            elif reason == 'rights':
                self.revoked.add((GROUP, OWNER))
            else:
                self.links[GROUP] = SECOND
            await self.click(f'confirm:{token}')
            self.revoked.clear()
            self.assertFalse(await self.rows('SELECT 1 FROM connections'))

    async def test_missing_bot_rights_with_or_without_discussion(self):
        for group in (None, GROUP):
            self.links[CHANNEL] = group
            self.revoked = {(group or CHANNEL, self.settings.telegram.bot_id)}
            token = await self.begin()
            await self.say({'request_id': token, 'chat_id': CHANNEL})
            self.assertNotIn('Подтвердить', str(self.sent[-1]))
            self.assertFalse(await self.rows('SELECT 1 FROM connection_requests'))

    async def test_settings_pause_restart_disconnect(self):
        await self.connect()
        await self.say(f'/profile {CHANNEL} another')
        await self.click(self.sent[-1]['reply_markup']['inline_keyboard'][0][0]['callback_data'])
        await self.receive(SCENARIO['updates'][0])
        self.assertEqual(await self.scalar("SELECT payload->>'profile_id' FROM submissions"), 'another')
        await self.click(f'c:{CHANNEL}:2:pause')
        await inbox.bind_chats(self.conn, self.settings)
        await self.receive(SCENARIO['updates'][3])
        self.assertEqual(await self.scalar('SELECT count(*) FROM messages'), 1)
        self.assertFalse(await jobs.claim(self.conn, self.now, submit=True))
        await self.click(f'c:{CHANNEL}:3:resume')
        self.assertEqual(await self.scalar('SELECT state FROM connections'), 'active')
        await self.click(f'c:{CHANNEL}:4:disconnect')
        await self.click(f'c:{CHANNEL}:4:off')
        await self.click(f'c:{CHANNEL}:3:resume')
        self.assertEqual(await self.scalar('SELECT state FROM connections'), 'disconnected')
        token = await self.begin(OTHER)
        await self.say({'request_id': token, 'chat_id': CHANNEL}, OTHER)
        await self.click(f'confirm:{token}', OTHER)
        self.assertEqual(await self.rows('SELECT owner_id,state FROM connections'), [(OWNER, 'disconnected')])

    async def test_permissions_only_suspend_affected_pair(self):
        await self.connect()
        await self.connect(SECOND, OTHER)
        self.revoked.add((GROUP, self.settings.telegram.bot_id))
        await self.receive({'my_chat_member': {'chat': {'id': GROUP}}})
        await recheck(self.pool, self.telegram, self.settings)
        self.assertCountEqual(await self.rows('SELECT channel_id,state FROM connections'),
                              [(CHANNEL, 'paused'), (SECOND, 'active')])

    async def test_paused_edit_forgets_old_version_without_collecting_text(self):
        await self.connect()
        await self.review()
        await self.notify()
        await self.click(f'c:{CHANNEL}:1:pause')
        await self.receive(SCENARIO['updates'][5])
        await self.click(f'c:{CHANNEL}:2:resume')
        self.assertEqual(await self.scalar('SELECT count(*) FROM messages'), 1)
        self.assertEqual(await self.scalar('SELECT status FROM review_cases'), 'superseded')
        self.assertEqual(await self.notify(), 0)
        self.assertEqual(await self.refresh(), 1)

    async def test_missing_profile_does_not_block_other_channel(self):
        await self.connect()
        await self.connect(SECOND, OTHER)
        await self.say(f'/profile {CHANNEL} another')
        await self.click(self.sent[-1]['reply_markup']['inline_keyboard'][0][0]['callback_data'])
        await self.receive(SCENARIO['updates'][0])
        msg = dict(SCENARIO['updates'][0]['channel_post'], chat={'id': SECOND, 'type': 'channel'})
        await self.receive({'channel_post': msg})
        claimed, = await jobs.claim(self.conn, self.now, submit=True, profiles=['tg-test'])
        self.assertEqual(claimed['chat_id'], SECOND)
        self.assertFalse(await jobs.claim(self.conn, self.now, submit=True, profiles=[]))

    async def test_empty_check_and_run(self):
        cfg = config()
        cfg.settings, cfg.database_url = self.settings, self.url

        @asynccontextmanager
        async def mock_clients(_):
            yield self.telegram, self.guard

        with patch('pguard_tg.app.runtime.clients', mock_clients):
            await check(cfg)
        self.assertNotIn('getUpdates', self.methods)
        self.queue = [{'update_id': 8, 'message': {'chat': {'id': OWNER, 'type': 'private'},
                       'message_id': 1, 'from': {'id': OWNER}, 'text': '/start'}}]
        stop = asyncio.Event()
        async with bot_lock(self.url, self.settings.telegram.bot_id) as owner, asyncio.TaskGroup() as group:
            group.create_task(serve(self.pool, owner, self.telegram, self.guard, self.settings, stop))
            try:
                async with asyncio.timeout(5):
                    while not self.sent:
                        await asyncio.sleep(.05)
            finally:
                stop.set()
        self.assertIn('Подключить канал', str(self.sent[-1]))
        self.assertEqual(await self.scalar('SELECT next_offset FROM polling_state'), 9)

    async def test_profile_buttons_and_muted_notifications(self):
        await self.connect()
        await self.click('connections')
        await self.click(self.edits[-1]['reply_markup']['inline_keyboard'][0][1]['callback_data'])
        rows = self.edits[-1]['reply_markup']['inline_keyboard']
        await self.click(next(row[0]['callback_data'] for row in rows if row[0]['text'] == 'Выбрать профиль'))
        await self.click(self.edits[-1]['reply_markup']['inline_keyboard'][1][0]['callback_data'])
        self.assertEqual(await self.scalar('SELECT profile_id FROM connections'), 'tg-test')
        await self.click(self.rule_button('Применить шаблон'))
        self.assertEqual(await self.scalar('SELECT profile_id FROM connections'), 'another')
        await self.click(f'c:{CHANNEL}:2:notify')
        cid = await self.review()
        self.assertEqual(await self.notify(), 0)
        await self.say(f'/case {cid}')
        self.assertEqual(await self.notify(), 1)
