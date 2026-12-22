import json
from uuid import uuid4

import httpx
from pguard_tg.db.delivery import jobs
from pguard_tg.queue import feedback
from pguard_tg.ui import stream
from pguard_tg.ui.review import cards
from support import job
from test_delete import DeleteFlow
from ui_support import CHANNEL, GROUP, LOCAL, OTHER, OWNER, SCORES_ONLY, SECOND

CHAT, FORUM, REVIEWER = -321, -10098765, 444444444


class TestSourceModeration(DeleteFlow):
    def transport(self, req):
        data = json.loads(req.content)
        chat = data.get('chat_id')
        if req.url.path.endswith('/getChat') and chat in (CHAT, FORUM):
            info = dict(id=chat, title='Форум <А>' if chat == FORUM else 'Группа Б',
                        type='group' if chat == CHAT else 'supergroup', is_forum=chat == FORUM)
            return httpx.Response(200, json={'ok': True, 'result': info})
        if req.url.path.endswith('/getChatMember') and data['user_id'] == REVIEWER:
            status = 'left' if (chat, REVIEWER) in self.revoked else 'member'
            return httpx.Response(200, json={'ok': True, 'result': dict(status=status, user={'id': REVIEWER})})
        return super().transport(req)

    async def attach(self, chat):
        await self.click('connect_chat')
        token = self.sent[-1]['reply_markup']['keyboard'][0][0]['request_chat']['request_id']
        await self.say({'request_id': token, 'chat_id': chat})
        await self.click(f'confirm:{token}')
        self.assertIn('Чат подключён', self.sent[-1]['text'])

    async def message(self, chat, mid=42, *, status='completed', verdict=LOCAL):
        raw = dict(chat={'id': chat, 'type': 'group' if chat == CHAT else 'supergroup'},
                   date=int(self.now.timestamp()), message_id=mid, text='Синтетическая реплика')
        if chat == FORUM:
            raw.update(is_topic_message=True, message_thread_id=7)
        await self.receive({'message': raw})
        submission, = await jobs.claim(self.conn, self.now, submit=True)
        self.assertEqual(submission['payload'].get('single_pass', False), bool(verdict and verdict.get('confidence')))
        key = uuid4()
        self.job = job(submission['payload'], key, status=status, verdict=verdict if status == 'completed' else None)
        await jobs.finish(self.conn, submission, self.now, status='submitted', job_id=key)
        claimed, = await jobs.claim(self.conn, self.now)
        await jobs.finish(self.conn, claimed, self.now, status=status, result=self.job, behavior=self.settings.behavior)
        self.cid = await self.scalar('SELECT max(id) FROM review_cases')
        self.button = f'r:{self.cid}:d'
        self.raw = raw

    async def send_card(self):
        self.assertEqual(await cards.notify_once(self.pool, self.telegram, self.clock, settings=self.settings), 1)
        self.mid = len(self.sent)
        return self.sent[-1]

    async def test_forum_keep_reason_stream_and_stats(self):
        await self.attach(FORUM)
        await self.message(FORUM)
        card = await self.send_card()
        for text in ['Сообщение', 'Форум &lt;А&gt;', 'Тема №7']:
            self.assertIn(text, card['text'])
        self.assertNotIn(self.button, str(card))
        await self.say(f'/pending 0 {FORUM}')
        self.assertIn('Тема №7', self.edits[-1]['text'])
        await self.click(f'r:{self.cid}:k', mid=self.mid)
        await self.refresh()
        self.assertIn('Сообщение оставлено', self.edits[-1]['text'])
        await self.click(f'r:{self.cid}:c:context', mid=self.mid)
        self.assertEqual(await self.rows('SELECT answer FROM case_answers'), [('context',)])
        await feedback.finalize_once(self.pool, self.clock)
        self.assertEqual(await self.scalar("SELECT payload->>'decision' FROM feedback_outbox"), 'keep')
        await self.review(post=True)
        await self.say(f'/stats_full {FORUM}')
        self.assertIn('Посты: 0 · комментарии: 0 · сообщения чата: 1', self.sent[-1]['text'])
        self.assertIn('оставить 1', self.sent[-1]['text'])
        self.assertIn('Создано дел: посты 0 · комментарии 0 · чат 1', self.sent[-1]['text'])
        await self.say('/last')
        self.assertIn('Тема №7', self.sent[-1]['text'])
        await self.say('/stream')
        await stream.refresh_once(self.pool, self.telegram, self.settings, self.clock)
        self.assertIn('Форум &lt;А&gt;', self.sent[-1]['text'])
        self.assertFalse(self.deletes)

    async def test_auto_chat(self):
        from datetime import timedelta

        from test_automatic import CERTAIN
        await self.attach(CHAT)
        await self.click(f'c:{CHAT}:1:delete_chat')
        await self.click(self.rule_button('Да, разрешить'))
        await self.click(self.rule_button('Автоудаление'))
        await self.click(self.rule_button('Автоудаление переписки'))
        await self.click(self.rule_button('Да, включить автоудаление'))
        self.now += timedelta(seconds=2)
        await self.message(CHAT, verdict=CERTAIN)
        await self.execute()
        self.assertEqual(self.deletes, [{'chat_id': CHAT, 'message_id': 42}])
        self.assertFalse(await self.rows('SELECT 1 FROM notifications'))

    async def test_scores_only_chat_respects_source_switch(self):
        await self.attach(CHAT)
        await self.message(CHAT, verdict=SCORES_ONLY)
        self.assertNotIn(self.button, str(await self.send_card()))
        await self.click(f'c:{CHAT}:1:delete_chat')
        await self.click(self.rule_button('Да, разрешить'))
        await self.message(CHAT, mid=43, verdict=SCORES_ONLY)
        self.assertIn(self.button, str(await self.send_card()))
        await self.confirm_delete(self.mid)
        await self.execute()
        self.assertEqual(self.deletes, [{'chat_id': CHAT, 'message_id': 43}])

    async def test_group_delete_once_and_feedback(self):
        await self.attach(CHAT)
        await self.click(f'c:{CHAT}:1:delete_chat')
        await self.click(self.rule_button('Да, разрешить'))
        await self.message(CHAT)
        card = await self.send_card()
        self.assertIn(self.button, str(card))
        await self.click(self.button, mid=self.mid)
        await self.confirm_delete(self.mid)
        await self.execute()
        await self.outcome('success', 'succeeded')
        self.assertEqual(self.deletes, [{'chat_id': CHAT, 'message_id': 42}])

    async def test_actor_permission_and_disable_before_execution(self):
        await self.attach(FORUM)
        await self.click(f'c:{FORUM}:1:delete_chat')
        await self.click(self.rule_button('Да, разрешить'))
        await self.message(FORUM)
        await self.send_card()
        self.denied.add((FORUM, OWNER))
        await self.click(self.button, mid=self.mid)
        self.assertFalse(await self.rows('SELECT 1 FROM moderation_actions'), 'missing actor deletion permission')
        self.assertIsNone(await self.scalar('SELECT confirm_token FROM notifications'), 'missing actor deletion permission')
        self.denied.clear()
        await self.confirm_delete(self.mid)
        self.assertEqual(await self.scalar('SELECT status FROM moderation_actions'), 'pending')
        await self.click(f'c:{FORUM}:2:moderate_chat')
        self.assertEqual(await self.rows("SELECT moderate_chat,delete_chat FROM sources WHERE chat_type='forum'"),
                         [(False, False)])
        await self.execute()
        self.assertFalse(self.deletes)
        self.assertEqual(await self.scalar('SELECT status FROM moderation_actions'), 'cancelled')

    async def test_linked_group_no_inherited_delete_or_channel_only_access(self):
        await self.click(f'c:{CHANNEL}:1:delete_comments')
        await self.click(self.rule_button('Да, разрешить'))
        await self.click(f'c:{CHANNEL}:2:moderate_chat')
        await self.click(self.edits[-1]['reply_markup']['inline_keyboard'][0][0]['callback_data'])
        await self.message(GROUP)
        card = await self.send_card()
        self.assertNotIn(self.button, str(card))
        await self.click(self.button, mid=self.mid)
        self.assertFalse(await self.execute())
        self.revoked.add((GROUP, OWNER))
        await self.click(f'r:{self.cid}:i', mid=self.mid)
        self.assertFalse('Синтетическая' in self.sent[-1]['text'], 'exposed group to channel admin')
        for command in ['/last', '/pending', f'/case {self.cid}', f'/stats {CHANNEL}']:
            await self.say(command)
            self.assertNotIn('Синтетическая', str(self.sent[-1]))
            self.assertNotIn('сообщения чата: 1', str(self.sent[-1]))
            self.assertNotIn(f'/case {self.cid}', str(self.sent[-1]))
        await self.click(f'r:{self.cid}:k', mid=self.mid)
        self.assertEqual(await self.scalar('SELECT status FROM review_cases'), 'open')

    async def test_linked_group_delete_and_stale_version(self):
        await self.click(f'c:{CHANNEL}:1:moderate_chat')
        await self.click(self.edits[-1]['reply_markup']['inline_keyboard'][0][0]['callback_data'])
        await self.click(f'c:{CHANNEL}:2:delete_chat')
        await self.click(self.rule_button('Да, разрешить'))
        await self.message(GROUP)
        self.assertIn(self.button, str(await self.send_card()))
        await self.confirm_delete(self.mid)
        self.job['version'] += 1
        await self.execute()
        self.assertFalse(self.deletes)
        self.assertEqual(await self.scalar('SELECT status FROM moderation_actions'), 'cancelled')

    async def test_chat_audit_membership_and_blind_vote(self):
        await self.attach(CHAT)
        await self.say(f'/reviewer {CHAT} {REVIEWER}')
        await self.say('/start', REVIEWER)
        self.settings.behavior.audit_review_fraction = 1.0
        await self.message(CHAT)
        self.revoked.add((CHAT, REVIEWER))
        await self.say('/audit', REVIEWER)
        self.assertNotIn('Синтетическая', self.sent[-1]['text'])
        self.revoked.clear()
        await self.say('/audit', REVIEWER)
        card = self.sent[-1]
        self.assertIn('Сообщение: Синтетическая', card['text'])
        self.assertNotIn('Рекомендация', card['text'])
        vote = card['reply_markup']['inline_keyboard'][0][0]['callback_data']
        mid = len(self.sent)
        self.revoked.add((CHAT, REVIEWER))
        await self.click(vote, REVIEWER, mid)
        self.assertIsNone(await self.scalar('SELECT answer FROM audit_samples'))
        self.revoked.clear()
        await self.click(vote, REVIEWER, mid)
        self.assertEqual(await self.scalar("SELECT payload->>'source' FROM feedback_outbox"), 'control')
        self.assertFalse(self.deletes)

    async def test_channel_without_group_post_confirmation(self):
        self.links[SECOND] = None
        await self.connect(SECOND)
        await self.click(f'c:{SECOND}:1:show')
        await self.click(self.rule_button('Автоудаление'))
        self.assertIn('Автоудаление постов', self.edits[-1]['text'])
        self.assertNotIn('Автоудаление комментариев', str(self.edits[-1]))
        self.assertNotIn('Автоудаление переписки', str(self.edits[-1]))
        await self.click(f'c:{SECOND}:1:delete_posts')
        await self.click(self.rule_button('Да, разрешить'))
        await self.card(post=True, channel=SECOND)
        self.assertIn(f'r:{self.cid}:p', str(self.sent[-1]))
        await self.click(f'r:{self.cid}:p', mid=self.mid)
        self.assertFalse(await self.execute())
        await self.refresh()
        yes = self.edits[-1]['reply_markup']['inline_keyboard'][0][0]['callback_data']
        await self.click(yes, mid=self.mid)
        await self.execute()
        self.assertEqual(self.deletes, [{'chat_id': SECOND, 'message_id': 42}])

    async def test_needs_review_backfill_and_edit(self):
        await self.attach(CHAT)
        await self.click(f'c:{CHAT}:1:delete_chat')
        await self.click(self.rule_button('Да, разрешить'))
        await self.message(CHAT, status='needs_review')
        await self.say(f'/add {CHAT} {OTHER}')
        await self.say('/start', OTHER)
        self.assertEqual(await self.scalar('SELECT count(*) FROM notifications'), 2)
        self.assertNotIn(self.button, str(await self.send_card()))
        await self.receive({'edited_message': dict(self.raw, text='')})
        await self.click(f'r:{self.cid}:k', mid=self.mid)
        self.assertEqual(await self.scalar('SELECT status FROM review_cases'), 'superseded')
        self.assertFalse(await self.execute())
