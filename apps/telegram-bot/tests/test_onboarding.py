import json
from datetime import timedelta

import httpx
from pguard_tg.ui.sources.connections import recheck
from ui_support import CHANNEL, GROUP, OTHER, OWNER, UIFlow

CHAT, NEW, FORUM = -1201, -1202, -1203


class TestOnboarding(UIFlow):
    def transport(self, req):
        data = json.loads(req.content)
        cid = data.get('chat_id')
        if req.url.path.endswith('/getChat') and cid in (CHAT, FORUM):
            info = dict(id=cid, title='Тест', type='group' if cid == CHAT else 'supergroup', is_forum=cid == FORUM)
            return httpx.Response(200, json={'ok': True, 'result': info})
        return super().transport(req)

    async def choose(self, cid, user=OWNER, *, chat=True):
        await self.say('/start', user)
        await self.say('/connections', user)
        self.assertIn('Подключить чат', str(self.sent[-1]))
        await self.click('connect_chat' if chat else 'connect', user)
        pick = self.sent[-1]['reply_markup']['keyboard'][0][0]['request_chat']
        self.assertIs(pick['chat_is_channel'], not chat)
        await self.say({'request_id': pick['request_id'], 'chat_id': cid}, user)
        return f"confirm:{pick['request_id']}"

    async def test_group_only_after_consent_and_no_pair_controls(self):
        confirm = await self.choose(CHAT)
        self.assertIn('переписка', self.sent[-1]['text'])
        await self.click(confirm, OTHER)
        self.assertEqual(await self.rows('SELECT 1 FROM sources'), [])
        await self.say({'request_id': int(confirm.split(':')[1]), 'chat_id': NEW})
        await self.click(confirm)
        await self.click(confirm)
        self.assertEqual(await self.rows('SELECT chat_id,chat_type,moderate_chat,delete_chat,moderate_posts,moderate_comments FROM sources'),
                         [(CHAT, 'group', True, False, False, False)])
        await self.receive({'message': {'chat': {'id': CHAT, 'type': 'group'}, 'message_id': 3, 'date': int(self.now.timestamp()), 'text': 'Тест'}})
        self.assertEqual(await self.rows('SELECT kind FROM messages'), [('chat_message',)])
        await self.say('/connections')
        self.assertIn('Группа:', str(self.sent[-1]))
        await self.click(f'c:{CHAT}:1:show')
        self.assertNotIn('moderate_posts', str(self.edits[-1]))
        await self.click(f'c:{CHAT}:1:moderate_posts')
        await self.click(f'c:{CHAT}:1:delete_comments')
        self.assertEqual(await self.scalar('SELECT revision FROM sources'), 1)

    async def test_unlinked_channel_and_new_link(self):
        self.links[CHANNEL] = None
        confirm = await self.choose(CHANNEL, chat=False)
        self.assertIn('только посты', self.sent[-1]['text'])
        self.links[CHANNEL] = GROUP
        await self.click(confirm)
        self.assertFalse(await self.rows('SELECT 1 FROM sources'), 'scope expanded at confirmation')
        self.links[CHANNEL] = None
        await self.click(await self.choose(CHANNEL, chat=False))
        self.assertEqual(await self.rows('SELECT source_kind,moderate_posts,moderate_comments FROM sources'),
                         [('channel', True, False)])
        await self.click(f'c:{CHANNEL}:1:show')
        self.assertNotIn('moderate_chat', str(self.edits[-1]))
        self.links[CHANNEL] = GROUP
        await recheck(self.pool, self.telegram, self.settings)
        self.assertEqual(await self.rows('SELECT state,discussion_chat_id FROM sources'), [('paused', None)])

    async def test_wrong_kind_link_expiry_and_rights_at_confirm(self):
        for cid, chat in ((CHAT, False), (CHANNEL, True), (GROUP, True)):
            await self.choose(cid, chat=chat)
            self.assertNotIn('Подтвердить', str(self.sent[-1]))
        self.assertIn('выберите канал', self.sent[-1]['text'])
        for actor in (OWNER, self.settings.telegram.bot_id):
            confirm = await self.choose(NEW)
            self.revoked.add((NEW, actor))
            await self.click(confirm)
            self.revoked.clear()
        confirm = await self.choose(NEW)
        self.now += timedelta(minutes=6)
        await self.click(confirm)
        confirm = await self.choose(NEW)
        await self.say('/cancel')
        await self.click(confirm)
        self.assertFalse(await self.rows('SELECT 1 FROM sources'))

    async def test_forum_settings_and_reconnect(self):
        await self.click(await self.choose(FORUM))
        await self.say(f'/profile {FORUM} another')
        await self.click(self.sent[-1]['reply_markup']['inline_keyboard'][0][0]['callback_data'])
        await self.say(f'/add {FORUM} {OTHER}')
        await self.say(f'/reviewer {FORUM} 444444444')
        await self.say(f'/add {FORUM} 444444444')
        await self.click(f'c:{FORUM}:4:notify')
        await self.click(f'c:{FORUM}:5:pause')
        self.assertEqual(await self.rows('SELECT chat_type,state,profile_id,moderators,reviewers,notify FROM sources'),
                         [('forum', 'paused', 'another', [OWNER, OTHER], [444444444], False)])
        await self.click(f'c:{FORUM}:6:resume')
        await self.click(f'c:{FORUM}:7:off')
        await self.click(await self.choose(FORUM, OTHER), OTHER)
        self.assertEqual(await self.scalar('SELECT state FROM sources'), 'disconnected')
        await self.click(await self.choose(FORUM))
        self.assertEqual(await self.rows('SELECT state,moderators,reviewers,notify FROM sources'),
                         [('active', [OWNER], [], True)])

    async def test_pair_chat_separate_consent_and_revocation(self):
        await self.connect()
        await self.click(f'c:{CHANNEL}:1:moderate_chat')
        self.assertFalse(await self.scalar('SELECT moderate_chat FROM sources'), 'enabled chat without consent')
        consent = self.edits[-1]['reply_markup']['inline_keyboard'][0][0]['callback_data']
        await self.click(consent)
        self.assertEqual(await self.rows('SELECT moderate_chat,delete_chat FROM sources'), [(True, False)])
        await self.click(f'c:{CHANNEL}:2:moderate_chat')
        await self.click(consent)
        self.assertFalse(await self.scalar('SELECT moderate_chat FROM sources'))

    async def test_expired_cancelled_and_forged_chat_consent(self):
        await self.connect()
        prefix = f'c:{CHANNEL}:1:'
        await self.click(prefix + 'y0123456789abcdef')
        self.assertFalse(await self.scalar('SELECT moderate_chat FROM sources'), 'enabled chat without consent')
        for action in ('cancel', 'expire'):
            await self.click(prefix + 'moderate_chat')
            rows = self.edits[-1]['reply_markup']['inline_keyboard']
            if action == 'cancel':
                await self.click(rows[1][0]['callback_data'])
            else:
                self.now += timedelta(minutes=6)
            await self.click(rows[0][0]['callback_data'])
            self.assertFalse(await self.scalar('SELECT moderate_chat FROM sources'))

    async def test_migration_requires_new_confirmation_same_owner(self):
        await self.click(await self.choose(CHAT))
        await self.say(f'/add {CHAT} {OTHER}')
        await self.receive({'message': {'chat': {'id': CHAT, 'type': 'group'}, 'migrate_to_chat_id': NEW}})
        await self.receive({'message': {'chat': {'id': NEW, 'type': 'supergroup'}, 'migrate_from_chat_id': CHAT}})
        await self.click(await self.choose(NEW, OTHER), OTHER)
        await self.click(await self.choose(CHAT))
        self.assertEqual(await self.rows('SELECT state,migrated_to FROM sources'), [('disconnected', NEW)])
        await self.click(await self.choose(NEW))
        self.assertEqual(await self.rows("SELECT chat_id,moderators FROM sources WHERE state='active'"), [(NEW, [OWNER])])
