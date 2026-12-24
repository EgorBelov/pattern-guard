from copy import deepcopy
from datetime import timedelta
from unittest.mock import AsyncMock

from pguard_tg.cleanup import cleanup, expire_batch, plan_expiry, redact_once
from pguard_tg.clients.common import ApiError
from pguard_tg.db.delivery import jobs
from pguard_tg.queue.delivery import submit_once
from support import FlowCase


class TestCleanup(FlowCase):
    async def parent_and_reply(self):
        post = deepcopy(self.updates[0])
        post['channel_post']['text'] = 'synthetic-parent-17'
        await self.apply(post)
        self.now += timedelta(hours=1)
        await self.apply(self.updates[3])
        return await self.scalar('SELECT expires_at FROM messages WHERE message_id=42')

    async def test_boundary_dry_run_apply_and_replay(self):
        deadline = await self.parent_and_reply()
        self.assertEqual(await plan_expiry(self.conn, deadline - timedelta(microseconds=1)), [])
        self.assertEqual(len(await plan_expiry(self.conn, deadline)), 2)
        self.assertEqual(await self.scalar('SELECT count(payload) FROM submissions'), 2)
        with self.assertLogs('pguard_tg', 'WARNING') as logs:
            report = await expire_batch(self.conn, deadline)
        self.assertEqual(report, dict(batch=2, messages=1, contexts_only=1, unsent=2))
        self.assertEqual(await self.rows('SELECT status,payload,context_snapshot FROM submissions'),
                         [('expired', None, None)] * 2)
        self.assertEqual(await self.scalar('SELECT count(body) FROM messages'), 1)
        self.assertEqual((await expire_batch(self.conn, deadline))['batch'], 0)
        self.assertEqual(await self.apply(self.updates[3]), 'duplicate')
        self.assertEqual(await self.scalar('SELECT count(*) FROM message_heads WHERE version=1'), 2)
        self.assertNotIn('synthetic-parent', str(logs.output))

    async def test_no_resubmit_before_cleanup(self):
        self.now = await self.parent_and_reply()
        guard = AsyncMock()
        for _ in range(2):
            await submit_once(self.pool, guard, self.clock)
        guard.submit.assert_not_awaited()
        self.assertEqual(await self.scalar("SELECT count(*) FROM submissions WHERE status='expired'"), 2)

    async def test_late_poll_and_card_expiry(self):
        deadline = await self.parent_and_reply()
        await self.conn.execute('INSERT INTO recipients(user_id,private_chat_id) VALUES (111111111,111111111)')
        await self.conn.execute("UPDATE submissions SET status='submitted',job_id=gen_random_uuid(),payload=NULL")
        claimed = await jobs.claim(self.conn, self.now)
        parent, reply = sorted(claimed, key=lambda x: x['message_id'])
        result = dict(verdict=dict(recommendation='review', signals=dict(evidence=[dict(quote='synthetic-parent-17')])))
        await expire_batch(self.conn, deadline)
        self.assertFalse(await jobs.finish(self.conn, parent, deadline, status='completed', result=result))
        self.assertTrue(await jobs.finish(self.conn, reply, deadline, status='completed', result=result))
        self.assertEqual(await self.scalar('SELECT result FROM submissions WHERE message_id=83'),
                         dict(verdict=dict(recommendation='review')))
        self.assertEqual(await self.rows('SELECT status FROM review_cases'), [('open',)])
        self.assertEqual(await self.rows('SELECT delivery_status FROM notifications'), [('pending',)])
        await expire_batch(self.conn, deadline + timedelta(hours=1))
        self.assertEqual(await self.rows('SELECT status FROM review_cases'), [('expired',)])
        self.assertEqual(await self.rows('SELECT delivery_status FROM notifications'), [('cancelled',)])
        self.assertEqual(await self.scalar('SELECT count(result) FROM submissions'), 0)

    async def test_command_and_limit(self):
        await self.parent_and_reply()
        await self.conn.execute("UPDATE messages SET expires_at=now()-interval '1 minute'")
        self.assertEqual((await cleanup(self.url))['batch'], 2)
        self.assertEqual(await self.scalar('SELECT count(body) FROM messages'), 2)
        self.assertEqual((await expire_batch(self.conn, self.now + timedelta(days=30), 1))['batch'], 1)
        self.assertEqual((await cleanup(self.url, apply=True))['batch'], 1)
        self.assertEqual((await cleanup(self.url, apply=True))['batch'], 0)

    async def test_private_stream_and_audit_redaction(self):
        await self.apply(self.updates[0])
        await self.conn.execute("INSERT INTO recipients(user_id,private_chat_id) VALUES (123,123)")
        await self.conn.execute("""INSERT INTO stream_views(user_id,message_id,active_until)
                                   VALUES (123,40,now())""")
        await self.conn.execute("DELETE FROM stream_views")
        await self.conn.execute("""INSERT INTO audit_samples(submission_id,probability,selected,sample_class)
                                   SELECT id,1,true,'review' FROM submissions""")
        await self.conn.execute("UPDATE audit_samples SET reviewer_id=123,card_chat_id=123,card_message_id=41")
        await self.conn.execute("UPDATE audit_samples SET reviewer_id=NULL,card_chat_id=NULL,card_message_id=NULL")
        self.assertEqual(await self.scalar('SELECT count(*) FROM private_redactions'), 2)
        telegram = AsyncMock()
        self.now = await self.scalar('SELECT max(next_at) FROM private_redactions')
        telegram.delete_private.side_effect = ApiError('telegram_error', status=400)
        telegram.edit.side_effect = ApiError('telegram_forbidden', status=403)
        with self.assertLogs('pguard_tg.cleanup', 'WARNING'):
            self.assertEqual(await redact_once(self.pool, telegram, self.clock), 1)
        telegram.edit.side_effect = None
        self.assertEqual(await redact_once(self.pool, telegram, self.clock), 1)
        self.assertEqual(await redact_once(self.pool, telegram, self.clock), 0)
        self.assertEqual(await self.rows('SELECT failed FROM private_redactions'), [(True,)])
        self.assertEqual({call.args[:2] for call in telegram.edit.await_args_list}, {(123, 40), (123, 41)})
        telegram.delete_message.assert_not_called()

    async def test_missing_private_message_needs_no_edit(self):
        await self.conn.execute('INSERT INTO private_redactions(user_id,message_id,next_at) VALUES (123,40,%s)',
                                (self.now,))
        telegram = AsyncMock()
        telegram.delete_private.side_effect = ApiError('message_gone', status=400)
        self.assertEqual(await redact_once(self.pool, telegram, self.clock), 1)
        telegram.delete_private.assert_awaited_once_with(123, 40)
        telegram.edit.assert_not_called()
        self.assertEqual(await self.scalar('SELECT count(*) FROM private_redactions'), 0)
