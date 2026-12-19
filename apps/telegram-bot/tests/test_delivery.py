import asyncio
import json
from copy import deepcopy
from datetime import timedelta
from uuid import uuid4

import httpx
import psycopg
from pguard_tg.clients.common import ApiError
from pguard_tg.clients.guard import GuardClient
from pguard_tg.db.delivery import jobs
from pguard_tg.queue.delivery import poll_once, submit_once
from support import FlowCase, config, job


class TestDelivery(FlowCase):
    def guard(self, handler):
        client = GuardClient('http://api:8000', config().api_key, httpx.MockTransport(handler))
        self.addAsyncCleanup(client.close)
        return client

    async def submit(self, client):
        return await submit_once(self.pool, client, self.clock)

    async def poll(self, client):
        return await poll_once(self.pool, client, self.settings, clock=self.clock)

    async def seed(self, count):
        events = {}
        for i in range(count):
            update = deepcopy(self.updates[0])
            update['update_id'] += i
            update['channel_post']['message_id'] += i
            await self.apply(update)

        def handler(req):
            key = str(uuid4())
            events[key] = json.loads(req.content)
            return httpx.Response(202, json={'job_id': key})

        client = self.guard(handler)
        for _ in range(count):
            await self.submit(client)
        self.now += timedelta(seconds=1)
        return events

    async def test_four_parallel_submissions_and_version_fence(self):
        for i in range(4):
            update = deepcopy(self.updates[0])
            update['update_id'] += i
            update['channel_post']['message_id'] += i
            await self.apply(update)
        active = set()
        ready, release = asyncio.Event(), asyncio.Event()

        async def handler(req):
            active.add(json.loads(req.content)['message_id'])
            if len(active) == 4:
                ready.set()
            await release.wait()
            return httpx.Response(202, json={'job_id': str(uuid4())})

        client = self.guard(handler)
        async with asyncio.timeout(5), asyncio.TaskGroup() as group:
            for _ in range(4):
                group.create_task(self.submit(client))
            await ready.wait()
            await self.apply({'update_id': 509, 'edited_channel_post': {**self.updates[0]['channel_post'], 'text': 'new'}})
            self.assertEqual(await self.submit(client), 0)
            release.set()
        self.assertEqual(await self.submit(client), 1)
        self.assertEqual(await self.scalar("SELECT count(*) FROM submissions WHERE status='submitted'"), 4)

    async def test_timeout_keeps_exact_payload_after_parent_edit(self):
        await self.apply(self.updates[0])
        await self.submit(self.guard(lambda req: httpx.Response(202, json={'job_id': str(uuid4())})))
        await self.apply(self.updates[3])
        payloads = []
        key = uuid4()

        def handler(req):
            payloads.append(req.content)
            if len(payloads) == 1:
                raise httpx.ReadTimeout('lost response')
            return httpx.Response(202, json={'job_id': str(key)})

        client = self.guard(handler)
        await self.submit(client)
        self.assertEqual(await self.scalar('SELECT payload FROM submissions WHERE message_id=83'), self.expected[1])
        self.now += timedelta(seconds=5)
        await self.apply({'update_id': 509, 'edited_channel_post': {**self.updates[0]['channel_post'], 'text': 'new'}})
        await self.submit(client)
        self.assertEqual(payloads[0], payloads[1])
        self.assertEqual(await self.rows('SELECT job_id,payload FROM submissions WHERE message_id=83'), [(key, None)])

    async def test_post_errors_and_retry_after(self):
        for i, (status, code, expected, pause) in enumerate([
                (401, 'invalid_api_key', 'pending_submit', True), (409, 'event_conflict', 'rejected', False),
                (410, 'message_expired', 'expired', False), (422, 'validation_error', 'rejected', False),
                (429, 'queue_overloaded', 'pending_submit', True), (503, 'queue_disabled', 'pending_submit', True),
                (503, 'database_unavailable', 'pending_submit', False), (500, 'internal_error', 'protocol_error', False)]):
            with self.subTest(code=code):
                update = deepcopy(self.updates[0])
                update['update_id'] += i
                update['channel_post']['message_id'] += i
                await self.apply(update)
                client = self.guard(lambda req: httpx.Response(status, headers={'Retry-After': '60'},
                                    json={'error': {'code': code, 'retryable': code == 'database_unavailable'}}))
                if pause:
                    with self.assertRaisesRegex(ApiError, code):
                        await self.submit(client)
                else:
                    await self.submit(client)
                row, = await self.rows('SELECT status, last_error, payload, next_at FROM submissions ORDER BY id DESC LIMIT 1')
                self.assertEqual(row[:2], (expected, code))
                self.assertEqual(row[2] is not None, expected == 'pending_submit')
                if status == 429:
                    self.assertGreaterEqual((row[3] - self.now).total_seconds(), 60)

    async def test_mixed_batch_and_malformed_items(self):
        events = await self.seed(11)
        items = [job(v, k) for k, v in events.items()]
        items[0].update(status='queued', verdict=None)
        items[1].update(status='running', verdict=None)
        items[2]['verdict']['recommendation'] = 'allow'
        items[3].update(status='needs_review', verdict=None)
        items[4].update(status='failed', verdict=None, error='timeout')
        items[5] = dict(job_id=items[5]['job_id'], error='not_found')
        items[6]['is_current'] = False
        items[7]['version'] += 1
        items[8]['verdict'] = None
        items[9]['job_id'] = 'invalid'
        await self.conn.execute('INSERT INTO recipients(user_id,private_chat_id) VALUES (111111111,11),(77,77)')
        await self.poll(self.guard(lambda req: httpx.Response(200, json=items[::-1])))
        states = [s for s, in await self.rows('SELECT status FROM submissions ORDER BY id')]
        self.assertEqual(states, ['submitted', 'submitted', 'completed', 'needs_review', 'failed', 'missing',
                                  'superseded', 'protocol_error', 'protocol_error', 'submitted', 'completed'])
        self.assertEqual(await self.scalar('SELECT count(*) FROM review_cases'), 2)
        self.assertEqual(await self.rows('SELECT moderator_id FROM notifications'), [(111111111,), (111111111,)])
        self.assertEqual(await self.scalar('SELECT count(*) FROM submissions WHERE lease_token IS NOT NULL'), 0)

    async def test_empty_edit_revokes_open_case_and_notifications(self):
        await self.conn.execute('INSERT INTO recipients(user_id, private_chat_id) VALUES (111111111,11),(222222222,22)')
        await self.apply(self.updates[3])
        key = str(uuid4())
        await self.submit(self.guard(lambda req: httpx.Response(202, json={'job_id': key})))
        self.now += timedelta(seconds=1)
        await self.poll(self.guard(lambda req: httpx.Response(200, json=[job(self.expected[1], key)])))
        await self.conn.execute("UPDATE notifications SET delivery_status='sent', chat_message_id=42 WHERE notification_chat_id=11")
        edit = deepcopy(self.updates[5])
        del edit['edited_message']['text']
        await self.apply(edit)
        self.assertEqual(await self.rows('SELECT status FROM review_cases'), [('superseded',)])
        self.assertCountEqual(await self.rows('SELECT delivery_status,needs_edit FROM notifications'),
                              [('sent', True), ('cancelled', False)])

    async def test_stalled_then_completed(self):
        events = await self.seed(1)
        key, event = next(iter(events.items()))
        self.now += timedelta(minutes=10)
        await self.poll(self.guard(lambda req: httpx.Response(200, json=[job(event, key, 'running')])))
        self.assertEqual(await self.rows('SELECT status,next_at FROM submissions'),
                         [('stalled', self.now + timedelta(seconds=30))])
        self.now += timedelta(seconds=30)
        await self.poll(self.guard(lambda req: httpx.Response(200, json=[job(event, key)])))
        self.assertEqual(await self.rows('SELECT status FROM review_cases'), [('open',)])

    async def test_edit_during_http_does_not_open_case(self):
        await self.apply(self.updates[3])
        key = uuid4()
        await self.submit(self.guard(lambda req: httpx.Response(202, json={'job_id': str(key)})))
        self.now += timedelta(seconds=1)

        async def handler(req):
            await self.apply(self.updates[5])
            return httpx.Response(200, json=[job(self.expected[1], key)])
        await self.poll(self.guard(handler))
        self.assertEqual(await self.scalar('SELECT count(*) FROM review_cases'), 0)
        self.assertEqual(await self.rows('SELECT status FROM submissions ORDER BY version'),
                         [('superseded',), ('pending_submit',)])

    async def test_submission_result_after_edit_is_recorded_but_stale(self):
        await self.apply(self.updates[3])
        key = uuid4()

        async def handler(req):
            await self.apply(self.updates[5])
            return httpx.Response(202, json={'job_id': str(key)})
        await self.submit(self.guard(handler))
        self.assertEqual(await self.rows('SELECT status,job_id,payload FROM submissions WHERE version=1'),
                         [('superseded', key, None)])

    async def test_old_lease_cannot_write_after_reclaim(self):
        await self.seed(1)
        async with self.pool.connection() as other:
            first, = await jobs.claim(self.conn, self.now)
            self.assertEqual(await jobs.claim(other, self.now), [])
            await other.execute("UPDATE submissions SET lease_until=now()-interval '1 second'")
            second, = await jobs.claim(other, self.now)
            self.assertNotEqual(first['lease_token'], second['lease_token'])
            for conn, claimed, saved in ((self.conn, first, False), (other, second, True)):
                async with conn.transaction():
                    self.assertEqual(await jobs.finish(conn, claimed, self.now, status='needs_review'), saved)
        self.assertEqual(await self.scalar('SELECT count(*) FROM review_cases'), 1)

    async def test_db_failure_after_acceptance_replays_same_event(self):
        await self.apply(self.updates[0])
        seen = []
        key = str(uuid4())

        def handler(req):
            seen.append(req.content)
            return httpx.Response(202, json={'job_id': key})

        client = self.guard(handler)
        await self.conn.execute('''
            CREATE FUNCTION break_write() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN RAISE EXCEPTION 'test only' USING ERRCODE='08006'; END $$;
            CREATE TRIGGER fault BEFORE UPDATE ON submissions FOR EACH ROW
                WHEN (NEW.job_id IS NOT NULL) EXECUTE FUNCTION break_write()
        ''')
        with self.assertRaises(psycopg.OperationalError):
            await self.submit(client)
        self.assertEqual(await self.scalar('SELECT payload FROM submissions'), self.expected[0])
        await self.conn.execute("DROP TRIGGER fault ON submissions; UPDATE submissions SET lease_until=now()")
        await self.submit(client)
        self.assertEqual(seen, [seen[0], seen[0]])
        self.assertEqual(await self.scalar('SELECT job_id::text FROM submissions'), key)
