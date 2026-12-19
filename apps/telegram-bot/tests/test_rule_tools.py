import json
import shutil
import tempfile
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import httpx
from database import DatabaseCase
from pguard_tg.db.migrate import MIGRATIONS, migrate
from pguard_tg.db.sources import connections, rules
from pydantic import SecretStr
from support import SCENARIO
from ui_support import CHANNEL, GROUP, OTHER, OWNER, SECOND, UIFlow


class Migration(DatabaseCase):
    async def test_backfill_active_only(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for path in sorted(MIGRATIONS.glob('*.sql'))[:14]:
            shutil.copy(path, folder)
        await migrate(self.url, folder)
        version = uuid4()
        await self.conn.execute('''
            INSERT INTO sources(channel_id, discussion_chat_id, owner_id, moderators, profile_id, state,profile_version_id)
            VALUES (-8,-9,1,'{1}','default','active',%s),(-10,-11,2,'{2}','default','active',NULL)
        ''', (version,))
        await migrate(self.url)
        await migrate(self.url)
        self.assertEqual(await self.rows('SELECT version_id,activated_at FROM rule_activations'), [(version, None)])


class Tools(UIFlow):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.guard.rules_key = SecretStr('synthetic-' * 4)
        self.old = uuid4()
        self.validated = []
        await self.connect()

    def api(self, req):
        if '/rules/' not in req.url.path:
            return super().api(req)
        _, key, op = req.url.path.rsplit('/', 2)
        data = json.loads(req.content)
        out = dict(source_key=key)
        if op == 'read':
            version = data['version_id']
            out.update(version_id=version, profile_id='tg-test', registry_digest='r', digest='past' if version else 'now',
                       actions=dict(profanity=['review'], negative_intensity=['skip', 'skip', 'skip'],
                                    spam=['delete'], harassment=['review', 'delete', 'delete'],
                                    politics=['skip', 'skip'], identity_attack=['skip', 'skip', 'skip']),
                       document=dict(attention=dict(stop_words=True),stop_words=['А','Б','В','Г','Д','Е'],level_zero=None))
        elif op == 'history':
            out.update(versions=[dict(version_id=str(self.old), profile_id='tg-test', version_no=1,
                                      author_ref='owner', created_at=self.now.isoformat(), profile_digest='past')])
        elif op == 'validate':
            self.validated.append(data)
            out.update(local=data.get('local'), actions=data['actions'], digest='past')
        else:
            self.fail('unexpected write')
        return httpx.Response(200, json=out)

    async def test_unactivated_history_cannot_be_applied(self):
        await self.click(f'c:{CHANNEL}:1:history')
        await self.click(self.rule_button('№1 '))
        self.assertIn('только сравнение', self.edits[-1]['text'], 'orphan offered for rollback')
        token = self.rule_button('‹ К истории')
        await self.click(token.replace(':back', ':apply'))
        self.assertIsNone(await self.scalar('SELECT profile_version_id FROM sources'))
        await self.click(token)
        self.assertIn('История частных', self.edits[-1]['text'])

    async def test_private_input_is_bound_to_prompt_owner_and_rights(self):
        await self.say('/start', OTHER)
        await self.click(f'c:{CHANNEL}:1:edit_rules')
        for label in ('Локальные', 'Стоп-слова', 'Далее', '6. Е', '‹ К списку', 'Добавить'):
            await self.click(self.rule_button(label))
        prompt = len(self.sent)
        self.assertTrue(self.sent[-1]['reply_markup']['force_reply'])

        async def answer(mid, user=OWNER, text='<тест>'):
            await self.receive({'message': {'chat': {'id': user, 'type': 'private'}, 'from': {'id': user},
                                'message_id': self.uid, 'text': text, 'reply_to_message': {'message_id': mid,
                                'from': {'id': self.settings.telegram.bot_id, 'is_bot': True}}}})

        await answer(prompt, OTHER)
        await answer(prompt+1)
        self.revoked.add((GROUP, OWNER))
        await answer(prompt)
        self.assertFalse(self.validated)
        self.revoked.clear()
        await answer(prompt)
        await answer(prompt)
        self.assertEqual(len(self.validated), 1)
        self.assertEqual(self.validated[0]['local']['stop_words'][-1], '<тест>')
        rows = self.sent[-1]['reply_markup']['inline_keyboard']
        await self.click(next(x['callback_data'] for row in rows for x in row if x['text'].startswith('7. ')))
        self.assertIn('&lt;тест&gt;', self.edits[-1]['text'])
        await self.click(self.rule_button('Отмена'))
        await self.click(self.rule_button('Да, выйти'))
        self.assertFalse(await self.rows('SELECT 1 FROM rule_drafts'))
        self.assertFalse(await self.rows('SELECT 1 FROM messages'))

    async def test_preview_scope_and_retention(self):
        await self.connect(SECOND, OTHER)
        source, = await connections.sources(self.conn, chat=CHANNEL)
        for chat, mid in [(CHANNEL, 1), (CHANNEL, 2), (CHANNEL, 3), (SECOND, 4)]:
            post = dict(SCENARIO['updates'][0]['channel_post'], chat={'id': chat, 'type': 'channel'}, message_id=mid)
            await self.receive({'channel_post': post})
            if mid == 1:
                await self.receive({'edited_channel_post': dict(post, text='Правка')})
        await self.conn.execute('UPDATE messages SET expires_at=%s WHERE message_id=2', (self.now,))
        await self.conn.execute('UPDATE messages SET received_at=%s WHERE message_id=3', (self.now-timedelta(hours=2),))

        async def count(hours):
            return len(await rules.samples(self.conn, source, self.now, hours, self.settings.behavior))

        self.assertEqual(await count(1), 1, 'preview included forbidden message')
        self.assertEqual(await count(24), 2)
        await self.conn.execute('UPDATE sources SET moderate_posts=false WHERE channel_id=%s', (CHANNEL,))
        self.assertEqual(await count(24), 0)
