import json
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

import httpx
from pydantic import SecretStr

from ui_support import CHANNEL, GROUP, OWNER, OTHER, UIFlow


class Editor(UIFlow):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.guard.rules_key = SecretStr('synthetic-' * 4)
        self.requests = []
        self.created_by = {}
        self.fail_once = False
        self.wrong_source = False
        self.versions = {None: dict(profanity=1, spam=1, negative_intensity=0, harassment=1,
                                    politics=0, identity_attack=0)}
        await self.connect()

    def api(self, req):
        if '/rules/' not in req.url.path:
            self.assertNotIn('X-Rules-Signature', req.headers)
            return super().api(req)
        self.assertIn('X-Rules-Signature', req.headers)
        _, key, op = req.url.path.rsplit('/', 2)
        data = json.loads(req.content)
        result = dict(source_key=key, digest='new', profile_id='tg-test', registry_digest='registry')
        if op == 'read':
            version = data['version_id']
            result.update(request_id=self.created_by.get(version), version_id=version, levels=self.versions[version], digest='old' if not version else 'new')
        elif op == 'validate':
            result.update(levels=data['levels'])
        elif op == 'versions':
            self.requests.append(data)
            if self.fail_once:
                self.fail_once = False
                raise httpx.ReadTimeout('synthetic')
            version = str(uuid4())
            self.versions[version] = data['levels']
            self.created_by[version] = data['request_id']
            result.update(request_id=data['request_id'], version_id=version)
            if self.wrong_source:
                result['source_key'] = str(uuid4())
        else:
            self.fail(op)
        return httpx.Response(200, json=result)

    async def preview(self):
        await self.click(f'c:{CHANNEL}:1:edit_rules')
        await self.click(self.rule_button('Политика'))
        await self.click(self.rule_button('Любое упоминание'))
        await self.click(self.rule_button('Проверить изменения'))
        self.assertIn('Выключено → Любое упоминание', self.edits[-1]['text'])
        return self.rule_button('Применить')

    async def test_owner_and_revocation(self):
        await self.say('/start', OTHER)
        await self.say(f'/add {CHANNEL} {OTHER}')
        await self.click(f'c:{CHANNEL}:2:edit_rules', OTHER)
        self.assertFalse(await self.rows('SELECT 1 FROM rule_drafts'), 'editor exposed to moderator')
        await self.click(f'c:{CHANNEL}:2:edit_rules')
        for name in ('Спам', 'Выключено', 'Проверить изменения'):
            await self.click(self.rule_button(name))
        token = self.rule_button('Применить')
        await self.click(token, OTHER)
        for chat in (GROUP, CHANNEL):
            self.revoked = {(chat, OWNER)}
            await self.click(token)
        self.assertFalse(self.requests)
        self.assertIsNone(await self.scalar('SELECT profile_version_id FROM sources'))

    async def test_expiry_cancel_and_conflict(self):
        old = await self.preview()
        await self.click(self.rule_button('Отмена'))
        await self.click(self.rule_button('Да, выйти'))
        await self.click(old)
        old = await self.preview()
        self.now += timedelta(minutes=5)
        await self.click(old)
        old = await self.preview()
        await self.click(f'c:{CHANNEL}:1:notify')
        await self.click(old)
        self.assertIn('Сравнение', self.edits[-1]['text'])
        self.assertFalse(self.requests)
        self.assertIsNone(await self.scalar('SELECT profile_version_id FROM sources'))

    async def test_retry_and_invalid_response(self):
        token = await self.preview()
        self.fail_once = True
        await self.click(token)
        self.assertEqual(self.rule_button('Повторить'), token)
        self.wrong_source = True
        await self.click(token)
        self.assertIsNone(await self.scalar('SELECT profile_version_id FROM sources'))
        self.wrong_source = False
        await self.click(token)
        await self.click(token)
        self.assertEqual(len(self.requests), 3)
        self.assertEqual(self.requests, [self.requests[0]] * 3)
        self.assertEqual(await self.rows('SELECT revision,delete_chat,delete_posts,delete_comments FROM sources'),
                         [(2, False, False, False)])

    async def test_wrong_version_and_rights_lost_after_creation(self):
        token = await self.preview()
        original = self.guard.rules

        async def substitute(key, op, data):
            result = await original(key, op, data)
            if op == 'read':
                result['request_id'] = str(uuid4())
            return result

        with patch.object(self.guard, 'rules', side_effect=substitute):
            await self.click(token)
        self.assertIsNone(await self.scalar('SELECT profile_version_id FROM sources'), 'activated substituted version')

        async def revoke(key, op, data):
            result = await original(key, op, data)
            if op == 'versions':
                self.revoked.add((GROUP, OWNER))
            return result

        with patch.object(self.guard, 'rules', side_effect=revoke):
            await self.click(token)
        self.assertEqual(await self.scalar('SELECT revision FROM sources'), 1)

    async def test_concurrent_settings_change_after_creation(self):
        token = await self.preview()
        original = self.guard.rules

        async def change(key, op, data):
            result = await original(key, op, data)
            if op == 'versions':
                await self.conn.execute('UPDATE sources SET revision=revision+1,notify=false')
            return result

        with patch.object(self.guard, 'rules', side_effect=change):
            await self.click(token)
        self.assertEqual(await self.rows('SELECT revision,profile_version_id,notify FROM sources'), [(2, None, False)])
        self.assertNotIn('сохранены', self.edits[-1]['text'])

    async def test_six_categories_and_replaced_buttons(self):
        await self.click(f'c:{CHANNEL}:1:edit_rules')
        original = self.rule_button('Мат')
        await self.click(original.replace('pick0', 'apply'))
        for label, choice in [('Мат', 'Выключено'), ('Спам', 'Выключено'), ('Политика', 'Только основная'),
                              ('Негатив', 'От 1'), ('Травля', 'От 2'), ('Групповая нападка', 'Только 3')]:
            await self.click(self.rule_button(label))
            await self.click(self.rule_button(choice))
        await self.click(original)
        await self.click(self.rule_button('Проверить изменения'))
        self.assertFalse(self.requests)
        await self.click(self.rule_button('Применить'))
        self.assertEqual(self.requests[0]['levels'], dict(profanity=0, spam=0, politics=2, negative_intensity=1,
                                                         harassment=2, identity_attack=3))
