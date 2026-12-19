import asyncio
import json
from datetime import timedelta
from unittest.mock import patch

import httpx
from pguard_tg.db.review import actions, cases
from pguard_tg.queue import feedback
from pguard_tg.ui.dialog import Dialog
from pguard_tg.ui.review import cards, decisions
from support import SCENARIO
from ui_support import CHANNEL, GROUP, LOCAL, OTHER, OWNER, SCORES_ONLY, SECOND, UIFlow


class DeleteFlow(UIFlow):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.settings.behavior.deletion_enabled = True
        self.allowed = True
        self.denied = set()
        self.deletes = []
        self.result = 200
        self.api_error = False
        await self.connect()

    def transport(self, req):
        if req.url.path.endswith('/deleteMessage'):
            self.deletes.append(json.loads(req.content))
            if self.result == 'timeout':
                raise httpx.ReadTimeout('synthetic')
            if self.result == 400:
                return httpx.Response(400, json={'ok': False, 'description': 'Bad Request: message to delete not found'})
            return httpx.Response(self.result, json={'ok': self.result == 200, 'result': True})
        response = super().transport(req)
        if req.url.path.endswith('/getChatMember'):
            data = response.json()
            body = json.loads(req.content)
            data['result']['can_delete_messages'] = self.allowed and (body['chat_id'], body['user_id']) not in self.denied
            return httpx.Response(200, json=data)
        return response

    def api(self, req):
        if req.url.path.startswith('/v1/jobs/'):
            if self.api_error:
                raise httpx.ReadTimeout('synthetic')
            self.assertEqual(req.url.path, '/v1/jobs/' + self.job['job_id'])
            return httpx.Response(200, json=self.job)
        return super().api(req)

    async def card(self, **kwargs):
        self.cid = await self.review(**kwargs)
        self.job = await self.scalar('SELECT result FROM submissions ORDER BY id DESC LIMIT 1')
        await cards.notify_once(self.pool, self.telegram, self.clock, settings=self.settings)
        self.mid = len(self.sent)
        self.button = f'r:{self.cid}:d'

    async def execute(self):
        return await decisions.execute_once(self.pool, self.telegram, self.guard, self.settings, self.clock)

    async def confirm_delete(self, mid, submit=True):
        await self.click(f'r:{self.cid}:d', mid=mid)
        self.assertFalse(await self.rows('SELECT 1 FROM moderation_actions'))
        await self.refresh()
        self.assertIn('необратимо', self.edits[-1]['text'])
        yes = self.edits[-1]['reply_markup']['inline_keyboard'][0][0]['callback_data']
        if submit:
            await self.click(yes, mid=mid)
        return yes

    async def decide(self):
        await self.card()
        self.assertIn(self.button, str(self.sent[-1]))
        await self.confirm_delete(self.mid)
        self.assertEqual(await self.scalar('SELECT status FROM moderation_actions'), 'pending')
        self.assertFalse(await feedback.finalize_once(self.pool, self.clock))

    async def outcome(self, status, expected):
        self.assertEqual(await self.scalar('SELECT status FROM moderation_actions'), status)
        self.assertFalse(await self.execute())
        await self.refresh()
        self.assertIn('Мат', str(self.edits[-1]))
        await self.click(f'r:{self.cid}:c:mistake', mid=self.mid)
        await self.click(f'r:{self.cid}:c:spam', mid=self.mid)
        await feedback.finalize_once(self.pool, self.clock)
        payload = await self.scalar('SELECT payload FROM feedback_outbox')
        self.assertEqual(payload, dict(feedback_id=payload['feedback_id'], source='moderator',
                         job_id=self.job['job_id'], version=1, decision='delete', action_status=expected, reason='spam'))


class TestDelete(DeleteFlow):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.click(f'c:{CHANNEL}:1:delete_comments')
        await self.click(self.rule_button('Да, разрешить'))

    async def test_two_reasons_after_delete(self):
        await self.say(f'/add {CHANNEL} {OTHER}')
        await self.say('/start', OTHER)
        await self.card()
        await cards.notify_once(self.pool, self.telegram, self.clock, settings=self.settings)
        mid = await self.scalar(f'SELECT chat_message_id FROM notifications WHERE moderator_id={OWNER}')
        await self.confirm_delete(mid)
        await self.execute()
        await self.refresh()
        await self.refresh()

        async def answer(user, card):
            async with self.pool.connection() as conn, conn.transaction():
                reason = 'spam' if user == OWNER else 'profanity'
                return await cases.answer(conn, self.cid, user, card, reason, self.now)

        addresses = await self.rows('SELECT moderator_id,chat_message_id FROM notifications')
        self.assertCountEqual(await asyncio.gather(*(answer(*row) for row in addresses)), [True, False])
        self.assertTrue(await feedback.finalize_once(self.pool, self.clock))
        self.assertEqual(await self.rows("SELECT payload->>'reason' FROM feedback_outbox"),
                         await self.rows('SELECT answer FROM case_answers'))
        self.assertEqual(len(self.deletes), 1)

    async def test_concurrent_clicks_and_executors(self):
        await self.card()
        await self.click(self.button, mid=self.mid + 10)
        self.assertFalse(await self.rows('SELECT 1 FROM moderation_actions'))
        yes = await self.confirm_delete(self.mid, submit=False)
        dialog = Dialog(OWNER, yes, self.mid, callback=True)
        save = await decisions.prepare(self.conn, dialog, self.telegram, self.now, self.settings)

        async def click():
            async with self.pool.connection() as conn, conn.transaction():
                return await save(conn, self.now)
        results = await asyncio.gather(click(), click())
        self.assertEqual(results.count(None), 1)
        await asyncio.gather(self.execute(), self.execute())
        await self.outcome('success', 'succeeded')
        self.assertEqual(self.deletes, [{'chat_id': GROUP, 'message_id': 83}])

    async def test_scores_only_comment_needs_manual_action(self):
        await self.card(verdict=SCORES_ONLY)
        self.assertIn('без цитат', self.sent[-1]['text'])
        self.assertIn(self.button, str(self.sent[-1]))
        self.assertFalse(await self.execute())
        await self.confirm_delete(self.mid)
        await self.execute()
        await self.execute()
        self.assertEqual(self.deletes, [{'chat_id': GROUP, 'message_id': 83}])

    async def test_scores_only_review_withdrawn_before_execution(self):
        await self.card(verdict=SCORES_ONLY)
        await self.confirm_delete(self.mid)
        self.job['verdict'] = dict(SCORES_ONLY, recommendation='allow')
        await self.execute()
        self.assertEqual(await self.scalar('SELECT status FROM moderation_actions'), 'cancelled')
        self.assertFalse(self.deletes)

    async def test_denied_cards(self):
        for args in ({'post': True}, {'verdict': dict(LOCAL, schema_version='99')},
                     {'mid': 85, 'verdict': None}, {'mid': 86, 'verdict': dict(LOCAL, schema_version='10')}):
            await self.card(**args)
            self.assertNotIn(self.button, str(self.sent[-1]))
            await self.click(self.button, mid=self.mid)
        self.assertFalse(await self.rows('SELECT 1 FROM moderation_actions'))
        self.assertFalse(self.deletes)

    async def test_eligibility_at_click(self):
        await self.card()
        self.allowed = False
        await self.click(self.button, mid=self.mid)
        self.allowed = True
        self.revoked.add((GROUP, OWNER))
        await self.click(self.button, mid=self.mid)
        self.revoked.clear()
        for sql in ("UPDATE messages SET link_status='unlinked',root_message_id=NULL", "UPDATE discussion_roots SET channel_id=-99",
                    "UPDATE messages SET tg_date=tg_date-interval '48 hours'",
                    "INSERT INTO discussion_roots SELECT chat_id,message_id,-1000000000001,1 FROM messages"):
            async with self.conn.transaction(force_rollback=True):
                await self.conn.execute(sql)
                self.assertIsNone(await actions.target(self.conn, self.cid, self.now, self.settings, user=OWNER))
        self.now = await self.scalar("SELECT tg_date + interval '48 hours' FROM messages")
        await self.click(self.button, mid=self.mid)
        self.assertFalse(await self.rows('SELECT 1 FROM moderation_actions'))
        self.assertFalse(self.deletes)

    async def test_edit_before_click(self):
        await self.card()
        await self.receive(SCENARIO['updates'][5])
        await self.click(self.button, mid=self.mid)
        self.assertFalse(await self.execute())
        self.assertFalse(self.deletes)

    async def test_edit_after_click(self):
        await self.decide()
        await self.receive(SCENARIO['updates'][5])
        self.assertFalse(await self.execute())
        self.assertEqual(await self.scalar('SELECT status FROM moderation_actions'), 'cancelled')
        self.assertFalse(self.deletes)

    async def test_edit_during_preflight(self):
        await self.decide()
        get = self.guard.get_job

        async def edit(key):
            await self.receive(SCENARIO['updates'][5])
            return await get(key)
        with patch.object(self.guard, 'get_job', edit):
            await self.execute()
        self.assertFalse(self.deletes)

    async def test_revoke(self):
        await self.decide()
        self.allowed = False
        await self.execute()
        await self.outcome('cancelled', 'failed')
        self.assertFalse(self.deletes)

    async def test_inactive(self):
        await self.decide()
        await self.conn.execute('UPDATE recipients SET active=false')
        await self.execute()
        self.assertEqual(await self.scalar('SELECT status FROM moderation_actions'), 'cancelled')
        self.assertFalse(self.deletes)

    async def test_check_timeout(self):
        await self.decide()
        self.api_error = True
        await self.execute()
        await self.outcome('cancelled', 'failed')
        self.assertFalse(self.deletes)

    async def test_stale_job(self):
        await self.decide()
        self.job['is_current'] = False
        await self.execute()
        self.assertFalse(self.deletes)

    async def test_wrong_version_at_execution(self):
        await self.decide()
        self.job['version'] += 1
        await self.execute()
        self.assertFalse(self.deletes, 'deleted wrong version')
        await self.outcome('cancelled', 'failed')

    async def test_withdrawn_review_at_execution(self):
        await self.decide()
        self.job['verdict'] = dict(self.job['verdict'], recommendation='allow')
        await self.execute()
        self.assertFalse(self.deletes, 'deleted without review')
        await self.outcome('cancelled', 'failed')

    async def test_restart(self):
        await self.decide()
        await self.conn.execute("UPDATE moderation_actions SET status='sending'")
        await actions.recover(self.conn, self.now)
        await self.outcome('unknown', 'unknown')
        self.assertFalse(self.deletes)

    async def test_pending_restart(self):
        await self.decide()
        await actions.recover(self.conn, self.now)
        await self.outcome('cancelled', 'failed')
        self.assertFalse(self.deletes)

    async def test_send_timeout(self):
        await self.decide()
        self.result = 'timeout'
        await self.execute()
        await self.outcome('unknown', 'unknown')
        self.assertEqual(len(self.deletes), 1)

    async def test_forbidden(self):
        await self.decide()
        self.result = 403
        await self.execute()
        await self.outcome('failed', 'failed')
        self.assertEqual(len(self.deletes), 1)

    async def test_gone(self):
        await self.decide()
        self.result = 400
        await self.execute()
        await self.outcome('gone', 'failed')
        self.assertEqual(len(self.deletes), 1)

    async def test_disabled_between_decision_and_execution(self):
        await self.decide()
        self.settings.behavior.deletion_enabled = False
        await self.execute()
        await self.outcome('cancelled', 'failed')
        self.assertFalse(self.deletes)

    async def test_old_card_and_gap(self):
        await self.card()
        await actions.recover(self.conn, self.now)
        await self.click(self.button, mid=self.mid)
        self.assertFalse(await self.rows('SELECT 1 FROM moderation_actions'))
        await self.conn.execute("UPDATE polling_state SET last_poll_at=last_poll_at-interval '24 hours'")
        await self.say('/status')
        self.assertIsNone(await actions.target(self.conn, self.cid, self.now, self.settings, user=OWNER))
        self.assertFalse(self.deletes)


class TestPostDelete(DeleteFlow):
    async def enable(self):
        await self.click(f'c:{CHANNEL}:1:delete_posts')
        await self.click(self.rule_button('Да, разрешить'))
        self.assertEqual(await self.rows('SELECT delete_posts,delete_comments FROM connections'), [(True, False)])

    async def prompt(self, verdict=LOCAL):
        await self.enable()
        await self.card(post=True, verdict=verdict)
        self.assertIn('Удалить пост', str(self.sent[-1]))
        await self.click(f'r:{self.cid}:p', mid=self.mid)
        self.assertFalse(await self.execute())
        await self.refresh()
        self.assertIn('необратимо', self.edits[-1]['text'])
        self.assertEqual(self.edits[-1]['message_id'], self.mid)
        yes, no = self.edits[-1]['reply_markup']['inline_keyboard'][0]
        self.yes, self.no = yes['callback_data'], no['callback_data']
        self.assertEqual(await self.scalar('SELECT status FROM review_cases'), 'open')

    async def test_scores_only_post_requires_confirmation(self):
        await self.prompt(SCORES_ONLY)
        self.assertFalse(self.deletes)
        await self.click(self.yes, mid=self.mid)
        await self.execute()
        self.assertEqual(self.deletes, [{'chat_id': CHANNEL, 'message_id': 42}])

    async def test_post_confirmation_and_feedback(self):
        await self.prompt()
        for data, user, mid in [(self.button, OWNER, self.mid), (self.yes, OTHER, self.mid),
                                (self.yes, OWNER, self.mid + 1), (f'r:{self.cid}:y:' + 'f' * 24, OWNER, self.mid)]:
            await self.click(data, user, mid)
        self.assertFalse(await self.rows('SELECT 1 FROM moderation_actions'))
        await self.click(self.yes, mid=self.mid)
        await self.click(self.yes, mid=self.mid)
        await asyncio.gather(self.execute(), self.execute())
        await self.outcome('success', 'succeeded')
        self.assertIn('Пост удалён', self.edits[-1]['text'])
        self.assertEqual(self.deletes, [{'chat_id': CHANNEL, 'message_id': 42}])

    async def test_cancel_and_expiry(self):
        await self.prompt()
        await self.click(self.no, mid=self.mid)
        await self.refresh()
        self.assertIn('Удалить пост', str(self.edits[-1]))
        await self.click(f'r:{self.cid}:p', mid=self.mid)
        await self.refresh()
        second = self.edits[-1]['reply_markup']['inline_keyboard'][0][0]['callback_data']
        self.assertNotEqual(second, self.yes)
        await self.click(self.yes, mid=self.mid)
        self.now += timedelta(minutes=2)
        await self.click(second, mid=self.mid)
        await self.refresh()
        self.assertFalse(await self.execute())
        self.assertFalse(self.deletes)
        self.assertEqual(await self.scalar('SELECT status FROM review_cases'), 'open')

    async def test_edit_before_confirm(self):
        await self.prompt()
        await self.receive({'edited_channel_post': dict(SCENARIO['updates'][0]['channel_post'], text='Правка')})
        await self.click(self.yes, mid=self.mid)
        self.assertEqual(await self.scalar('SELECT status FROM review_cases'), 'superseded')
        self.assertFalse(await self.execute())
        self.assertFalse(self.deletes)

    async def test_switch_off_after_confirm(self):
        await self.prompt()
        await self.click(self.yes, mid=self.mid)
        await self.click(f'c:{CHANNEL}:2:delete_posts')
        await self.execute()
        self.assertEqual(await self.scalar('SELECT status FROM moderation_actions'), 'cancelled')
        self.assertFalse(self.deletes)

    async def test_admin_without_channel_delete_right(self):
        await self.prompt()
        self.denied.add((CHANNEL, OWNER))
        await self.click(self.yes, mid=self.mid)
        self.assertFalse(await self.rows('SELECT 1 FROM moderation_actions'))
        self.denied.clear()
        await self.click(self.yes, mid=self.mid)
        self.denied.add((CHANNEL, self.settings.telegram.bot_id))
        await self.execute()
        self.assertEqual(await self.scalar('SELECT status FROM moderation_actions'), 'cancelled')
        self.assertFalse(self.deletes)

    async def test_isolation(self):
        self.denied.add((GROUP, self.settings.telegram.bot_id))
        await self.enable()
        await self.card()
        self.assertNotIn(self.button, str(self.sent[-1]))
        await self.connect(SECOND)
        await self.card(post=True, channel=SECOND)
        self.assertNotIn('Удалить пост', str(self.sent[-1]))
        await self.click(f'r:{self.cid}:p', mid=self.mid)
        self.assertFalse(await self.refresh())
        self.assertFalse(self.deletes)

    async def test_owner_switch_applies_to_moderators(self):
        await self.say(f'/add {CHANNEL} {OTHER}')
        await self.say('/start', OTHER)
        await self.click(f'c:{CHANNEL}:2:delete_posts', OTHER)
        self.assertFalse(await self.scalar('SELECT delete_posts FROM connections'))
        await self.click(f'c:{CHANNEL}:2:delete_posts')
        await self.click(self.rule_button('Да, разрешить'))
        await self.card(post=True)
        async with self.pool.connection() as conn:
            self.assertIsNotNone(await actions.target(conn, self.cid, self.now, self.settings, user=OTHER))
        await self.say(f'/remove {CHANNEL} {OTHER}')
        async with self.pool.connection() as conn:
            self.assertIsNone(await actions.target(conn, self.cid, self.now, self.settings, user=OTHER))

    async def test_flag_and_old_card(self):
        await self.prompt()
        self.settings.behavior.deletion_enabled = False
        await self.click(self.yes, mid=self.mid)
        self.settings.behavior.deletion_enabled = True
        await self.say(f'/case {self.cid}')
        await cards.notify_once(self.pool, self.telegram, self.clock, settings=self.settings)
        await self.click(self.yes, mid=self.mid)
        self.assertFalse(await self.execute())
        self.assertFalse(self.deletes)

    async def test_switch_cycle_invalidates_confirmation(self):
        await self.prompt()
        await self.click(f'c:{CHANNEL}:2:delete_posts')
        self.assertFalse(await self.scalar('SELECT delete_posts FROM connections'))
        await self.click(f'c:{CHANNEL}:3:delete_posts')
        await self.click(self.rule_button('Да, разрешить'))
        self.assertTrue(await self.scalar('SELECT delete_posts FROM connections'))
        await self.click(self.yes, mid=self.mid)
        self.assertFalse(await self.execute())
        self.assertFalse(self.deletes)

    async def test_post_api_mismatch(self):
        await self.prompt()
        await self.click(self.yes, mid=self.mid)
        self.job['message_id'] = f'{GROUP}:42'
        await self.execute()
        self.assertEqual(await self.scalar('SELECT status FROM moderation_actions'), 'cancelled')
        self.assertFalse(self.deletes)
