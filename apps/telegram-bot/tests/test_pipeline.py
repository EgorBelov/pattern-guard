import asyncio
import json
import os
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import httpx
from pguard_tg.app.diagnostics import probe
from pguard_tg.app.runtime import clients, serve
from pguard_tg.clients.common import ApiError
from pguard_tg.db.pool import bot_lock
from pguard_tg.db.sources import connections
from pguard_tg.intake.ingest import receive_once
from pguard_tg.queue.delivery import poll_once, submit_once
from pguard_tg.ui.review import cards
from pydantic import SecretStr
from support import FlowCase, config, guard_response, job, telegram_response
from ui_support import LOCAL, OWNER


class LocalQueue:
    def __init__(self):
        self.online = True
        self.events = {}

    def __call__(self, req):
        if not self.online:
            raise httpx.ConnectError('test outage')
        if req.method == 'GET':
            return guard_response(req)
        body = json.loads(req.content)
        if req.url.path == '/v1/messages':
            key = next((k for k, v in self.events.items() if v == body), None) or str(uuid4())
            self.events[key] = body
            return httpx.Response(202, json={'job_id': key})
        assert req.url.path == '/v1/jobs/batch'
        return httpx.Response(200, json=[
            job(self.events[k], k, verdict=LOCAL) if self.events[k]['text'] == 'тестмаркер'
            else job(self.events[k], k, recommendation='allow') for k in body['job_ids']])


class TestPipeline(FlowCase):
    async def test_six_updates(self):
        cfg = config()
        queue = LocalQueue()
        # Never use the operator's URL/key. Real HTTP is opt-in via a private Unix socket.
        socket = os.environ.get('TG_TEST_GUARD_SOCKET')
        if socket:
            self.assertTrue(Path(socket).is_socket())
            key = os.environ['TG_TEST_GUARD_KEY']
            self.assertGreaterEqual(len(key), 32)
            cfg.api_key = SecretStr(key)
            transport = httpx.AsyncHTTPTransport(uds=socket, trust_env=False)
        else:
            transport = httpx.MockTransport(queue)
        pending, sent, edited = [], [], []
        await self.conn.execute('INSERT INTO recipients(user_id,private_chat_id) VALUES (%s,%s)', (OWNER, OWNER))

        def telegram(req):
            if req.url.path.endswith(('/sendMessage', '/editMessageText')):
                data = json.loads(req.content)
                self.assertEqual(data['chat_id'], OWNER)
                (sent if req.url.path.endswith('/sendMessage') else edited).append(data)
                return httpx.Response(200, json={'ok': True, 'result': {'chat': {'id': OWNER}, 'message_id': 32}})
            if req.url.path.endswith('/getUpdates'):
                offset = json.loads(req.content).get('offset')
                self.assertEqual(offset, None if pending[0]['update_id'] == 501 else pending[0]['update_id'])
                return telegram_response(req, [pending.pop()])
            return telegram_response(req)

        trace = self.enterContext(self.assertLogs("pguard_tg.timing", "INFO"))
        recommendations = []
        async with clients(cfg, httpx.MockTransport(telegram), transport) as (tg, guard):
            await probe(tg, guard, self.settings, await connections.pairs(self.conn))
            for update in self.updates:
                pending.append(update)
                await receive_once(self.pool, tg, self.settings, self.clock)
                uid = update['update_id']
                if uid in (502, 503):
                    self.assertEqual(await submit_once(self.pool, guard, self.clock), 0)
                    continue
                if not socket and uid == 501:
                    queue.online = False
                    await submit_once(self.pool, guard, self.clock)
                    self.assertEqual(await self.scalar('SELECT status FROM submissions'), 'pending_submit')
                    queue.online = True
                    self.now += timedelta(seconds=3)
                self.assertEqual(await submit_once(self.pool, guard, self.clock), 1)
                job_id = await self.scalar('SELECT job_id FROM submissions ORDER BY id DESC LIMIT 1')
                self.assertIsNotNone(job_id)
                if uid == 504:
                    self.assertEqual(await guard.submit(self.expected[1]), job_id)
                async with asyncio.timeout(30):
                    while True:
                        self.now += timedelta(seconds=1)
                        await poll_once(self.pool, guard, self.settings, clock=self.clock)
                        status, result = (await self.rows('SELECT status,result FROM submissions ORDER BY id DESC LIMIT 1'))[0]
                        if status != 'submitted':
                            break
                        await asyncio.sleep(0.25)
                self.assertEqual(status, 'completed', f'update={uid}')
                verdict = result['verdict']
                recommendations.append(verdict['recommendation'])
                if socket:
                    usage = verdict.get('usage') or {}
                    print('test HTTP:', uid, verdict.get('provider', 'local'), verdict['recommendation'],
                          'calls', verdict.get('model_calls'), 'tokens', usage.get('total_tokens'),
                          'latency_ms', verdict.get('latency_ms'))
                if uid == 504:
                    await self.conn.execute("UPDATE recipients SET notice_mode='each'")
                    self.assertEqual(await self.rows('SELECT status FROM review_cases'), [('open',)])
                    self.assertEqual(await cards.notify_once(self.pool, tg, self.clock), 1)
                    self.assertEqual(await cards.notify_once(self.pool, tg, self.clock), 0)
                    self.assertEqual(len(sent), 1)
                    self.assertIn('Локальное правило', sent[0]['text'])
                    self.assertNotIn('Мат:', sent[0]['text'])
                if uid == 506:
                    self.assertEqual(await self.rows('SELECT status FROM review_cases'), [('superseded',)])
                    self.assertEqual(await cards.refresh_once(self.pool, tg, self.clock), 1)
                    self.assertEqual(edited[0]['message_id'], 32)
                    self.assertEqual(edited[0]['reply_markup'], {'inline_keyboard': []})
        events = [json.loads(r.getMessage().split(' ', 1)[1]) for r in trace.records]
        card, = [e for e in events if e['stage'] == 'card']
        stages = {e['stage']: e for e in events if e['submission'] == card['submission']}
        self.assertEqual(set(stages), {'intake', 'submit', 'result', 'card'})
        self.assertEqual(stages['submit']['job'], stages['result']['job'])
        self.assertGreaterEqual(card['sent'], stages['result']['received'])
        self.assertNotIn('тестмаркер', json.dumps(events, ensure_ascii=False))
        self.assertNotIn(str(OWNER), str(events))
        self.assertEqual(recommendations, ['allow', 'review', 'allow', 'allow'])
        self.assertEqual(await self.scalar('SELECT next_offset FROM polling_state'), 507)
        self.assertEqual(await self.scalar('SELECT count(*) FROM submissions WHERE payload IS NOT NULL'), 0)

    async def test_background_tasks_and_shutdown(self):
        cfg = config()
        stop = asyncio.Event()
        queue = LocalQueue()
        waiting = asyncio.Event()

        async def handler(req):
            if req.url.path.endswith('/getUpdates'):
                if json.loads(req.content).get('offset') is None:
                    return telegram_response(req, [self.updates[0]])
                await waiting.wait()  # A pending long poll must not delay shutdown.
            return telegram_response(req)

        async with clients(cfg, httpx.MockTransport(handler), httpx.MockTransport(queue)) as (tg, guard):
            async with bot_lock(self.url, self.tg.bot_id) as owner, asyncio.TaskGroup() as group:
                task = group.create_task(serve(self.pool, owner, tg, guard, self.settings, stop))
                try:
                    async with asyncio.timeout(10):
                        while not await self.scalar("SELECT count(*) FROM submissions WHERE status='completed'"):
                            await asyncio.sleep(0.1)
                finally:
                    stop.set()
                await asyncio.wait_for(task, 3)
        self.assertEqual(len(queue.events), 1)

    async def test_offline_start_then_restart_with_api(self):
        queue = LocalQueue()
        queue.online = False
        waiting = asyncio.Event()

        async def handler(req):
            if req.url.path.endswith('/getUpdates'):
                if 'offset' not in json.loads(req.content):
                    return telegram_response(req, [self.updates[0]])
                await waiting.wait()
            return telegram_response(req)

        async with clients(config(), httpx.MockTransport(handler), httpx.MockTransport(queue)) as pair:
            for online, expected in ((False, 'pending_submit'), (True, 'completed')):
                queue.online = online
                stop = asyncio.Event()
                async with bot_lock(self.url, self.tg.bot_id) as owner, asyncio.TaskGroup() as group:
                    group.create_task(serve(self.pool, owner, *pair, self.settings, stop))
                    async with asyncio.timeout(10):
                        while await self.rows('SELECT status FROM submissions') != [(expected,)]:
                            await asyncio.sleep(0.1)
                    stop.set()
                self.assertEqual(len(queue.events), int(online))
        self.assertEqual(await self.rows('SELECT next_offset FROM polling_state'), [(502,)])

    async def test_polling_conflict_stops_process(self):
        def handler(req):
            if req.url.path.endswith('/getUpdates'):
                return httpx.Response(409, json={'ok': False})
            return telegram_response(req)
        async with clients(config(), httpx.MockTransport(handler), httpx.MockTransport(LocalQueue())) as pair:
            async with bot_lock(self.url, self.tg.bot_id) as owner:
                with self.assertRaisesRegex(ApiError, 'polling_conflict'):
                    await asyncio.wait_for(serve(self.pool, owner, *pair, self.settings, asyncio.Event()), 3)
