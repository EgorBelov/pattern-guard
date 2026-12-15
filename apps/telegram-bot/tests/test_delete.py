import asyncio
import json
from unittest.mock import patch

import httpx

from pguard_tg.db import actions
from pguard_tg.queue import feedback
from pguard_tg.ui import cards, decisions
from pguard_tg.ui.dialog import Dialog
from support import SCENARIO
from ui_support import GROUP, LOCAL, OWNER, UIFlow


class TestDelete(UIFlow):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.settings.behavior.deletion_enabled = True
        self.allowed = True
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
            data['result']['can_delete_messages'] = self.allowed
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

    async def decide(self):
        await self.card()
        self.assertIn(self.button, str(self.sent[-1]))
        await self.click(self.button, mid=self.mid)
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

    async def test_concurrent_clicks_and_executors(self):
        await self.card()
        await self.click(self.button, mid=self.mid + 10)
        self.assertFalse(await self.rows('SELECT 1 FROM moderation_actions'))
        dialog = Dialog(OWNER, self.button, self.mid, callback=True)
        save = await decisions.prepare(self.conn, dialog, self.telegram, self.now, self.settings)

        async def click():
            async with self.pool.connection() as conn, conn.transaction():
                return await save(conn, self.now)
        results = await asyncio.gather(click(), click())
        self.assertEqual(results.count(None), 1)
        await asyncio.gather(self.execute(), self.execute())
        await self.outcome('success', 'succeeded')
        self.assertEqual(self.deletes, [{'chat_id': GROUP, 'message_id': 83}])

    async def test_denied_cards(self):
        for args in ({'post': True}, {'verdict': dict(LOCAL, schema_version='99')}, {'mid': 85, 'verdict': None}):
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
                self.assertIsNone(await actions.target(self.conn, self.cid, self.now, self.settings))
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
        self.assertIsNone(await actions.target(self.conn, self.cid, self.now, self.settings))
        self.assertFalse(self.deletes)
