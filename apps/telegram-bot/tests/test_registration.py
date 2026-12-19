import asyncio
import shutil
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from database import DatabaseCase
from pguard_tg.app.cli import invitation
from pguard_tg.config import Telegram
from pguard_tg.db.migrate import MIGRATIONS, migrate
from pguard_tg.db.sources import registration
from pguard_tg.ui import menu
from pydantic import ValidationError
from support import config
from ui_support import CHANNEL, GROUP, OTHER, OWNER, SECOND, UIFlow


class RegistrationConfig(unittest.TestCase):
    def test_explicit_self_service_only(self):
        for mode in ('invite', 'public'):
            tg = Telegram(bot_id=10, registration=mode)
            self.assertIsNone(tg.owner_id)
            self.assertFalse(tg.configured_operator(11))
        for args in ({}, dict(registration='open'), dict(registration='public', max_sources_per_owner=0)):
            with self.assertRaises(ValidationError):
                Telegram(bot_id=10, **args)
        self.assertEqual(Telegram(bot_id=10, owner_id=11).registration, 'private')


class Registration(UIFlow):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.tg = self.settings.telegram = Telegram(bot_id=self.settings.telegram.bot_id, registration='public')

    async def test_public_two_owners_without_global_access(self):
        await self.say('/start')
        self.assertIn('Подключить канал', str(self.sent[-1]))
        self.assertIn('администраторами', self.sent[-1]['text'])
        rows = self.sent[-1]['reply_markup']['inline_keyboard']
        self.assertEqual([item['callback_data'] for row in rows for item in row], ['connect', 'connect_chat'])
        self.assertFalse(await self.rows('SELECT 1 FROM sources'))
        await self.connect()
        await self.connect(SECOND, OTHER)
        self.assertEqual(await self.rows('SELECT owner_id,moderators FROM sources ORDER BY owner_id'),
                         [(OWNER, [OWNER]), (OTHER, [OTHER])])
        await self.say('/connections', OTHER)
        self.assertNotIn(str(CHANNEL), str(self.sent[-1]))
        await self.click(f'c:{CHANNEL}:1:show', OTHER)
        self.assertIn('Недоступно', self.sent[-1]['text'])
        await self.say(f'/stats {CHANNEL}', OTHER)
        self.assertIn('Недоступно', self.sent[-1]['text'])
        self.assertIsNone(self.tg.owner_id)
        await self.say(f'/profile {CHANNEL} another')
        self.assertIn('Профиль недоступен', self.sent[-1]['text'])
        await self.click(f'c:{CHANNEL}:1:profiles')
        self.assertIn('tg-test', str(self.edits[-1]))
        self.assertNotIn('another', str(self.edits[-1]))

    async def test_public_limit_and_no_takeover(self):
        self.tg.max_sources_per_owner = 1
        await self.connect()
        for user, channel, msg in [(OTHER, CHANNEL, 'закреплён'), (OWNER, SECOND, 'лимит')]:
            token = await self.begin(user)
            await self.say(dict(request_id=token, chat_id=channel), user)
            await self.click(f'confirm:{token}', user)
            self.assertIn(msg, self.sent[-1]['text'])
        self.assertEqual(await self.rows('SELECT owner_id FROM sources'), [(OWNER,)])

    async def test_public_rechecks_rights_on_confirmation(self):
        token = await self.begin()
        await self.say(dict(request_id=token, chat_id=CHANNEL))
        self.revoked.add((GROUP, OWNER))
        await self.click(f'confirm:{token}')
        self.assertFalse(await self.rows('SELECT 1 FROM sources'))

    async def test_public_reviewer_is_not_a_moderator(self):
        await self.connect()
        await self.say(f'/reviewer {CHANNEL} {OTHER}')
        self.assertIn('/join_audit', self.sent[-1]['text'])
        self.assertEqual(await self.scalar('SELECT reviewers FROM sources'), [])
        await self.say(f'/join_audit {SECOND}', OTHER)
        await self.say(f'/reviewer {CHANNEL} {OTHER}')
        self.assertEqual(await self.scalar('SELECT reviewers FROM sources'), [])
        await self.say(f'/join_audit {CHANNEL}', OTHER)
        await self.say(f'/reviewer {CHANNEL} {OTHER}')
        await self.say('/start', OTHER)
        self.assertIn('/audit', self.sent[-1]['text'])
        await self.click('connect', OTHER)
        self.assertIn('Недоступно', self.sent[-1]['text'])

    async def test_invite_private_replay_and_revocation(self):
        self.tg.registration = 'invite'
        number, token = await registration.issue(self.conn, self.now)
        await self.say('/start')
        self.assertIn('приглашение', self.sent[-1]['text'])
        await self.say('/start ' + token, chat=OTHER)
        await self.click('/start ' + token)
        self.assertFalse(await self.rows('SELECT 1 FROM recipients'))
        await self.say('/start ' + token)
        self.assertIn('Подключить канал', str(self.sent[-1]))
        self.assertNotIn(token, str(self.sent))
        self.assertEqual(await self.rows('SELECT digest,claimed_by FROM registration_invites'), [(None, OWNER)])
        await self.say('/start ' + token, OTHER)
        self.assertIn('недействительно', self.sent[-1]['text'])
        installed = {}
        await menu.sync(self.pool, self.telegram, self.settings, installed)
        self.assertEqual(installed, {OWNER: menu.START + menu.MODERATOR})
        request = await self.begin()
        await self.say(dict(request_id=request, chat_id=CHANNEL))
        self.assertTrue(await registration.revoke(self.conn, number))
        await self.click(f'confirm:{request}')
        self.assertFalse(await self.rows('SELECT 1 FROM sources'))

    async def test_expiry_and_concurrent_claim(self):
        self.tg.registration = 'invite'
        _, token = await registration.issue(self.conn, self.now)
        self.now += timedelta(hours=24)
        await self.say('/start ' + token)
        self.assertFalse(await self.rows('SELECT 1 FROM recipients'))
        _, token = await registration.issue(self.conn, self.now)

        async def use(user):
            async with self.pool.connection() as conn, conn.transaction():
                return await registration.claim(conn, user, token, self.now)

        self.assertCountEqual(await asyncio.gather(use(OWNER), use(OTHER)), [True, False])

    async def test_revoked_before_claim_and_invite_only_in_private_message(self):
        self.tg.registration = 'invite'
        number, token = await registration.issue(self.conn, self.now)
        await self.receive({'message': {'chat': {'id': GROUP, 'type': 'supergroup'},
                                       'from': {'id': OWNER}, 'message_id': self.uid, 'text': '/start ' + token}})
        self.assertFalse(await self.rows('SELECT 1 FROM recipients'))
        self.assertTrue(await registration.revoke(self.conn, number))
        await self.say('/start ' + token)
        self.assertFalse(await self.rows('SELECT 1 FROM recipients'))

    async def test_invite_claim_rolls_back_with_registration(self):
        self.tg.registration = 'invite'
        _, token = await registration.issue(self.conn, self.now)
        with patch('pguard_tg.ui.commands.cases.backfill', side_effect=RuntimeError('test')):
            with self.assertRaises(RuntimeError):
                await self.say('/start ' + token)
        self.assertFalse(await self.rows('SELECT 1 FROM recipients'))
        await self.say('/start ' + token)
        self.assertIn('Подключить канал', str(self.sent[-1]))

    async def test_cli_and_mode_change(self):
        cfg = config()
        self.tg.registration = 'invite'
        cfg = cfg.model_copy(update=dict(settings=self.settings, database_url=self.url))
        with patch('builtins.print') as output:
            await invitation(cfg)
        command = output.call_args.args[0].splitlines()[1]
        await self.say(command)
        await self.connect()
        self.tg.registration = 'private'
        self.tg.owner_id = OTHER
        await self.say('/connections')
        self.assertIn(f'source:{CHANNEL}', str(self.sent[-1]))
        self.assertNotIn('Подключить канал', str(self.sent[-1]))
        await self.click('connect')
        self.assertIn('Недоступно', self.sent[-1]['text'])
        await invitation(cfg, 1)
        self.assertFalse(await self.rows('SELECT 1 FROM registration_invites'))


class RegistrationUpgrade(DatabaseCase):
    async def test_upgrade_017_keeps_access_and_cursor(self):
        with tempfile.TemporaryDirectory() as tmp:
            for path in MIGRATIONS.glob('*.sql'):
                if int(path.name[:3]) <= 17:
                    shutil.copy(path, tmp)
            await migrate(self.url, Path(tmp))
        await self.conn.execute('INSERT INTO polling_state(bot_id,next_offset) VALUES (10,300)')
        await self.conn.execute('INSERT INTO recipients(user_id,private_chat_id) VALUES (11,11)')
        await self.conn.execute("""
            INSERT INTO connections(channel_id,discussion_chat_id,owner_id,moderators,profile_id,state)
            VALUES (-12,-13,11,ARRAY[11],'default','active')
        """)
        await migrate(self.url)
        await migrate(self.url)
        self.assertEqual(await self.rows('SELECT next_offset FROM polling_state'), [(300,)])
        self.assertEqual(await self.rows('SELECT owner_id,moderators FROM sources'), [(11, [11])])
        self.assertEqual(await self.rows('SELECT user_id FROM recipients'), [(11,)])
        self.assertFalse(await self.rows('SELECT 1 FROM registration_invites'))
