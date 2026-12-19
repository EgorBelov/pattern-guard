import asyncio
import os
from datetime import timedelta
from pathlib import Path

import httpx
from pguard_tg.clients.guard import GuardClient
from pguard_tg.intake.events import ProfileRef
from pguard_tg.queue import feedback
from pguard_tg.queue.delivery import poll_once, submit_once
from pguard_tg.ui.review import cards
from pydantic import SecretStr
from support import SCENARIO
from test_delete import DeleteFlow
from ui_support import CHANNEL, GROUP


class TestHTTP(DeleteFlow):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        socket = os.environ['TG_TEST_GUARD_SOCKET']
        self.assertTrue(Path(socket).is_socket())
        key = os.environ['TG_TEST_GUARD_KEY']
        self.assertGreaterEqual(len(key), 32)
        self.guard = GuardClient('http://localhost', SecretStr(key),
                                 httpx.AsyncHTTPTransport(uds=socket, trust_env=False),
                                 rules_key=SecretStr(os.environ['TG_TEST_RULES_KEY']))
        self.addAsyncCleanup(self.guard.close)

    async def test_editor_http(self):
        await self.click(f'c:{CHANNEL}:1:edit_rules')
        for label in ('Политика', '2: Проверить', 'Проверить изменения'):
            await self.click(self.rule_button(label))
        self.assertIsNone(await self.scalar('SELECT profile_version_id FROM sources'))
        apply = self.rule_button('Применить')
        await self.click(apply)
        await self.click(apply)
        key, version, revision = (await self.rows('SELECT profile_source_key,profile_version_id,revision FROM sources'))[0]
        self.assertEqual(revision, 2)
        history = await self.guard.rules(key, 'history', {})
        self.assertEqual([x['version_id'] for x in history['versions']], [str(version)])
        await self.click(f'c:{CHANNEL}:2:edit_rules')
        self.assertIn('Политика: 1 — Пропустить, 2 — Проверить', self.edits[-1]['text'])
        await self.receive(SCENARIO['updates'][0])
        self.assertEqual(await self.scalar("SELECT payload->'profile_ref'->>'version_id' FROM submissions"), str(version))
        self.assertEqual(await submit_once(self.pool, self.guard, self.clock), 1)
        await self.click(f'c:{CHANNEL}:2:rules')
        await self.click(self.rule_button('Шаблоны'))
        await self.click(self.rule_button('Вернуть стандартные'))
        self.assertIsNotNone(await self.scalar('SELECT profile_version_id FROM sources'))
        await self.click(self.rule_button('Применить шаблон'))
        self.assertEqual(await self.rows('SELECT profile_id,profile_version_id FROM sources'), [('default', None)])

    async def test_private_profile_survives_switch_before_delivery(self):
        ref = ProfileRef.model_validate_json(os.environ['TG_TEST_PROFILE_REF'])
        await self.conn.execute("""
            INSERT INTO sources(source_kind,chat_id,chat_type,owner_id,moderators,profile_id,state,
                                moderate_posts,moderate_comments,moderate_chat,profile_source_key,profile_version_id)
            VALUES ('chat',-1235,'group',1,'{1}','tg-test','active',false,false,true,%s,%s)
        """, (ref.source_key, ref.version_id))
        for mid in (1, 2):
            await self.receive({'message': {'chat': {'id': -1235, 'type': 'group'}, 'message_id': mid,
                                             'date': int(self.now.timestamp()), 'text': 'версия'}})
            if mid == 1:
                await self.conn.execute('UPDATE sources SET profile_version_id=NULL WHERE chat_id=-1235')
        for _ in range(2):
            self.assertEqual(await submit_once(self.pool, self.guard, self.clock), 1)
        async with asyncio.timeout(15):
            while await self.scalar("SELECT count(*) FROM submissions WHERE status='submitted'"):
                self.now += timedelta(seconds=1)
                await poll_once(self.pool, self.guard, self.settings, clock=self.clock)
                await asyncio.sleep(.1)
        self.assertEqual(await self.rows("SELECT result->'verdict'->>'recommendation' FROM submissions ORDER BY id"),
                         [('review',), ('allow',)])

    async def test_chat_context_review_and_edit(self):
        await self.click('connect_chat')
        token = self.sent[-1]['reply_markup']['keyboard'][0][0]['request_chat']['request_id']
        await self.say({'request_id': token, 'chat_id': -1234})
        await self.click(f'confirm:{token}')
        chat = {'id': -1234, 'type': 'supergroup'}
        parent = {'chat': chat, 'message_id': 10, 'date': int(self.now.timestamp()), 'text': 'Вопрос'}
        reply = dict(parent, message_id=11, text='тестмаркер', reply_to_message=parent)
        for message in (parent, reply):
            await self.receive({'message': message})
            self.assertEqual(await submit_once(self.pool, self.guard, self.clock), 1)
        async with asyncio.timeout(15):
            while await self.scalar("SELECT count(*) FROM submissions WHERE status='submitted'"):
                self.now += timedelta(seconds=1)
                await poll_once(self.pool, self.guard, self.settings, clock=self.clock)
                await asyncio.sleep(.1)
        self.assertEqual(await self.rows("SELECT status,result->'verdict'->>'recommendation' FROM submissions ORDER BY id"),
                         [('completed', 'allow'), ('completed', 'review')])
        self.assertEqual(await self.scalar('SELECT context_snapshot FROM submissions WHERE message_id=11'),
                         [{'message_id': '-1234:10', 'text': 'Вопрос'}])
        self.assertEqual(await self.rows('SELECT status FROM review_cases'), [('open',)])
        self.assertFalse(await self.rows('SELECT 1 FROM moderation_targets'))
        cid = await self.scalar('SELECT id FROM case_details')
        await cards.notify_once(self.pool, self.telegram, self.clock, settings=self.settings)
        mid = len(self.sent)
        self.assertIn('Родитель: Вопрос', self.sent[-1]['text'])
        self.assertIn(f'r:{cid}:k', str(self.sent[-1]))
        self.assertNotIn(f'r:{cid}:d', str(self.sent[-1]))
        await self.click(f'r:{cid}:k', mid=mid)
        await self.refresh()
        await self.click(f'r:{cid}:c:acceptable', mid=mid)
        self.assertEqual(await feedback.finalize_once(self.pool, self.clock), 1)
        self.assertEqual(await feedback.send_once(self.pool, self.guard, self.clock), 1)
        self.assertEqual(await self.rows('SELECT status FROM feedback_outbox'), [('sent',)])
        await self.receive({'edited_message': dict(reply, text='')})
        self.assertEqual(await self.rows('SELECT status,decision,current_version FROM case_details'),
                         [('resolved', 'keep', False)])
        self.assertFalse(await submit_once(self.pool, self.guard, self.clock))
        self.assertFalse(self.deletes)

    async def test_delete_and_feedback(self):
        await self.click(f'c:{CHANNEL}:1:delete_comments')
        await self.click(self.rule_button('Да, разрешить'))
        message = dict(SCENARIO['updates'][3]['message'], message_id=183)
        await self.receive({'message': message})
        self.assertEqual(await submit_once(self.pool, self.guard, self.clock), 1)
        async with asyncio.timeout(15):
            while await self.scalar('SELECT status FROM submissions') == 'submitted':
                self.now += timedelta(seconds=1)
                await poll_once(self.pool, self.guard, self.settings, clock=self.clock)
                await asyncio.sleep(0.1)
        self.assertEqual(await self.scalar('SELECT status FROM submissions'), 'completed')
        cid = await self.scalar("SELECT id FROM review_cases WHERE status='open'")
        await cards.notify_once(self.pool, self.telegram, self.clock, settings=self.settings)
        mid = len(self.sent)
        self.assertIn(f'r:{cid}:d', str(self.sent[-1]))
        self.assertFalse(self.deletes)
        self.cid = cid
        await self.confirm_delete(mid)
        self.assertEqual(await self.execute(), 1)
        self.assertFalse(await self.execute())
        self.assertEqual(self.deletes, [{'chat_id': GROUP, 'message_id': 183}])
        await self.refresh()
        await self.click(f'r:{cid}:c:spam', mid=mid)
        self.assertEqual(await feedback.finalize_once(self.pool, self.clock), 1)

        receipts = []

        async def lose_first_receipt(response):
            if response.request.url.path == '/v1/feedback':
                self.assertEqual(response.status_code, 200)
                receipts.append(response.request.content)
                if len(receipts) == 1:
                    raise httpx.ReadTimeout('lost receipt after commit')

        self.guard.http.event_hooks['response'].append(lose_first_receipt)
        await feedback.send_once(self.pool, self.guard, self.clock)
        self.assertEqual(await self.rows('SELECT status FROM feedback_outbox'), [('pending',)])
        self.assertFalse(await feedback.send_once(self.pool, self.guard, self.clock))
        self.now += timedelta(seconds=10)
        await feedback.send_once(self.pool, self.guard, self.clock)
        self.assertEqual(await self.rows('SELECT status FROM feedback_outbox'), [('sent',)])
        self.assertFalse(await feedback.send_once(self.pool, self.guard, self.clock))
        self.assertEqual(len(receipts), 2)
        self.assertEqual(receipts[0], receipts[1])
        self.assertEqual(len(self.deletes), 1)

    async def test_local_history_preview_and_rollback(self):
        from ui_support import OWNER

        async def answer(text):
            self.assertTrue(self.sent[-1]['reply_markup']['force_reply'])
            await self.receive({'message': dict(chat=dict(type='private', id=OWNER), message_id=self.uid,
                                text=text, reply_to_message={'message_id': len(self.sent),
                                'from': {'is_bot': True, 'id': self.settings.telegram.bot_id}}, **{'from': {'id': OWNER}})})

        async def choose(*labels):
            for label in labels:
                await self.click(self.rule_button(label))

        async def sent_choice(label):
            row = self.sent[-1]['reply_markup']['inline_keyboard']
            await self.click(next(x['callback_data'] for group in row for x in group if x['text'].startswith(label)))

        # First store a real, compatible mock verdict. A preview must not modify it or enqueue anything.
        post = dict(SCENARIO['updates'][0]['channel_post'], text='Рекламный пример', message_id=951)
        await self.receive({'channel_post': post})
        self.assertEqual(await submit_once(self.pool, self.guard, self.clock), 1)
        async with asyncio.timeout(10):
            while await self.scalar("SELECT count(*) FROM submissions WHERE status='submitted'"):
                self.now += timedelta(seconds=1)
                await poll_once(self.pool, self.guard, self.settings, clock=self.clock)
                await asyncio.sleep(.1)
        before = await self.rows('SELECT id,result FROM submissions')
        await self.click(f'c:{CHANNEL}:1:edit_rules')
        await choose('Локальные правила', 'Стоп-слова', 'Добавить')
        await answer('реклам*')
        await sent_choice('Добавить')
        await answer('РЕКЛАМ*')
        self.assertIn('не добавлена', self.sent[-1]['text'])
        await sent_choice('Поиск')
        await answer('РЕКЛ')
        self.assertIn('Найдено: 1', self.sent[-1]['text'])
        await sent_choice('‹ Локальные')
        await choose('Домены', 'Добавить')
        await answer('EXAMPLE.ORG')
        await sent_choice('1. example.org')
        await choose('Включить поддомены', '‹ К списку', '‹ Локальные', 'Шаблоны спама', 'Добавить')
        await answer('  ВЫМЫШЛЕННЫЙ   шаблон  ')
        await sent_choice('1. вымышленный шаблон')
        await choose('‹ К списку', '‹ Локальные', '‹ Все правила', 'Проверить изменения', 'Оценить за час')
        self.assertIn('Пропуск: 1 → 0; Проверка: 0 → 1; Удаление: 0 → 0', self.edits[-1]['text'])
        self.assertEqual(await self.rows('SELECT id,result FROM submissions'), before)
        await choose('Применить')
        key, first = (await self.rows('SELECT profile_source_key,profile_version_id FROM sources'))[0]
        ref = dict(profile_id='tg-test', version_id=str(first))
        document = (await self.guard.rules(key, 'read', ref))['document']
        self.assertTrue(document['level_zero']['blocked_domains'][0]['include_subdomains'])
        self.assertEqual(document['level_zero']['spam_templates'][0]['text'], 'вымышленный шаблон')
        await choose('Правила', 'Изменить', 'Локальные', 'Стоп-слова', '2. реклам', 'Убрать', '‹ Локальные',
                     'Ранняя проверка', '‹ Все правила', 'Проверить изменения', 'Применить')
        await choose('Правила', 'История')
        self.assertIn('применялась', self.edits[-1]['text'])
        await choose('№1 ', 'Оценить за сутки', 'Подтвердить откат')
        restored = await self.scalar('SELECT profile_version_id FROM sources')
        self.assertNotEqual(first, restored)
        self.assertEqual((await self.guard.rules(key, 'read', dict(ref, version_id=str(restored))))['document'], document)
        self.assertEqual(await self.scalar('SELECT restored_from FROM rule_activations ORDER BY revision DESC LIMIT 1'), first)
        self.assertEqual(await self.rows('SELECT id,result FROM submissions'), before)
        self.assertFalse(await self.rows('SELECT 1 FROM review_cases'))
        self.assertFalse(self.deletes)
