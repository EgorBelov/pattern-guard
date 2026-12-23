import asyncio
import json
import os
import sys
import unittest
from contextlib import asynccontextmanager, nullcontext
from pathlib import Path
from unittest.mock import patch
from uuid import UUID, uuid4

import httpx
from psycopg.types.json import Jsonb

from llm.gateway import Gateway
from llm.prompts import PROMPT_VERSION
from moderation.profile import Profile, ProfileStore
from main import app, lifespan


TEST_DSN = os.environ.get("PGUARD_TEST_DATABASE_URL")
PROJECT_ROOT = Path(__file__).resolve().parents[1]
AUTHORIZATION = {"Authorization": "Bearer integration-test-key"}


@asynccontextmanager
async def queue_client():
    async with lifespan(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client


@unittest.skipUnless(TEST_DSN, "set PGUARD_TEST_DATABASE_URL to an empty PostgreSQL database")
class QueueTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        env = {
            "DATABASE_URL": TEST_DSN,
            "PGUARD_API_KEY": "integration-test-key",
            "PGUARD_TENANT_ID": uuid4().hex,
            "PGUARD_INTEGRATION_ID": "test-integration",
            "LLM_PROVIDER": "mock",
            "LLM_TIMEOUT_SECONDS": "1",
        }
        self.enterContext(patch.dict(os.environ, env))

    async def test_api_starts_worker_with_postgresql(self):
        event = {"message_id": "m1", "event_id": "e1", "version": 1, "text": "Спасибо!"}
        async with queue_client() as client:
            accepted = await client.post("/v1/messages", headers=AUTHORIZATION, json=event)
            self.assertEqual(accepted.status_code, 202, accepted.text)
            async with asyncio.timeout(5):
                while True:
                    result = await client.get(accepted.headers["Location"], headers=AUTHORIZATION)
                    job = result.json()
                    if job["status"] == "completed":
                        break
                    await asyncio.sleep(0.1)
            self.assertEqual(job["verdict"]["provider"], "mock")

    async def test_gigachat_filters_persist_and_do_not_repeat(self):
        calls = []
        scores = dict(profanity=1, spam=0, harassment=0)

        def handle(request):
            calls.append(1)
            reason = ['content_filter', 'response_filter', 'stop'][len(calls)-1]
            return httpx.Response(200, json={'choices': [{'finish_reason': reason,
                                                        'message': {'content': json.dumps(scores)}}]})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as provider:
            with (
                patch.dict(os.environ, {'LLM_PROVIDER': 'gigachat', 'GIGACHAT_API_KEY': 'synthetic',
                                        'PGUARD_CACHE': 'off', 'LLM_MAX_RETRIES': '0',
                                        'LLM_RETRY_DELAY_SECONDS': '0'}),
                patch('main.Gateway', lambda cfg, _: Gateway(cfg, provider)),
            ):
                async with queue_client() as client:
                    for mid in ('blocked', 'scores'):
                        event = dict(message_id=mid, event_id=mid, version=1, text='Пример')
                        accepted = await client.post('/v1/messages', headers=AUTHORIZATION, json=event)
                        async with asyncio.timeout(8):
                            while True:
                                result = await client.get(accepted.headers['Location'], headers=AUTHORIZATION)
                                job = result.json()
                                if job['status'] not in ('running', 'queued'):
                                    break
                                await asyncio.sleep(.05)
                        if mid == 'blocked':
                            self.assertEqual((job['status'], job['error'], job['verdict']),
                                             ('needs_review', 'content_filter', None))
                            self.assertEqual(len(calls), 1)
                        else:
                            self.assertEqual(job['status'], 'completed')
                            self.assertEqual(job['verdict']['schema_version'], '13')
                            self.assertEqual(job['verdict']['signals'], dict(scores, negative_intensity=None,
                                                                             politics=None, identity_attack=None))
                            self.assertEqual(job['verdict']['recommendation'], 'review')
                        repeated = await client.post('/v1/messages', headers=AUTHORIZATION, json=event)
                        self.assertEqual(repeated.json(), accepted.json())
                    self.assertEqual(len(calls), 3)

    async def test_level_zero_verdict_round_trip_with_deduplication(self):
        profile = Profile.model_validate({"stop_words": ["промокод*"], "level_zero": {"enabled": True}})
        profiles = ProfileStore({"local": profile})
        event = {"message_id": "m1", "version": 1, "text": "Наш промокод", "profile_id": "local"}
        with patch("main.ProfileStore.from_env", return_value=profiles):
            async with queue_client() as client:
                accepted = await client.post("/v1/messages", headers=AUTHORIZATION, json={**event, "event_id": "e1"})
                self.assertEqual(accepted.status_code, 202)
                path = accepted.headers["Location"]
                async with asyncio.timeout(5):
                    while True:
                        result = await client.get(path, headers=AUTHORIZATION)
                        self.assertEqual(result.status_code, 200)
                        job = result.json()
                        if job["status"] == "completed":
                            break
                        await asyncio.sleep(0.1)
                verdict = job["verdict"]
                self.assertEqual(verdict["reason"], "local_rule")
                self.assertEqual(verdict["model_calls"], 0)
                self.assertIsNone(verdict["signals"])
                direct = await client.post("/v1/classify", headers=AUTHORIZATION, json={
                    "message_id": event["message_id"], "text": event["text"], "profile_id": "local",
                })
                self.assertEqual(direct.json(), verdict)
                duplicate = await client.post("/v1/messages", headers=AUTHORIZATION, json={**event, "event_id": "e1"})
                self.assertEqual(duplicate.status_code, 202)
                self.assertEqual(duplicate.json(), accepted.json())

    async def test_historical_verdict_and_redelivery_after_politics_is_added(self):
        event = {"message_id": "m1", "event_id": "original", "version": 1, "text": "Спасибо!"}
        async with queue_client() as client:
            accepted = await client.post("/v1/messages", headers=AUTHORIZATION, json=event)
            self.assertEqual(accepted.status_code, 202)
            path = accepted.headers["Location"]
            job_id = accepted.json()["job_id"]
            async with asyncio.timeout(5):
                while True:
                    job = (await client.get(path, headers=AUTHORIZATION)).json()
                    if job["status"] == "completed":
                        break
                    await asyncio.sleep(0.1)
            verdict = job["verdict"]
            self.assertIsNone(verdict["signals"].pop("politics"))
            self.assertIsNone(verdict["signals"].pop("identity_attack"))
            verdict["signals"]["negative_intensity"] = 0
            verdict.update(schema_version="3", prompt_version="2")
            async with app.state.storage.pool.connection() as conn:
                await conn.execute("UPDATE pg_jobs SET verdict = %s WHERE id = %s", (Jsonb(verdict), UUID(job_id)))
                await conn.execute("""
                    UPDATE pg_message_versions SET payload = payload - 'profile_id' - 'context_expected'
                    WHERE id = (SELECT message_version_id FROM pg_jobs WHERE id = %s)
                """, (UUID(job_id),))
            duplicate = await client.post("/v1/messages", headers=AUTHORIZATION, json=event)
            self.assertEqual(duplicate.status_code, 202)
            self.assertEqual(duplicate.json()["job_id"], job_id)
            result = await client.get(path, headers=AUTHORIZATION)
            self.assertEqual(result.status_code, 200)
            self.assertEqual(result.json()["verdict"], {
                **verdict, "signals": {**verdict["signals"], "politics": None, "identity_attack": None},
            })

    async def test_polling_deduplication_priority_and_expired_lease(self):
        with patch("main.background_worker", return_value=nullcontext()):
            async with queue_client() as client:
                await self.exercise_queue(client)

    async def exercise_queue(self, client):
        headers = AUTHORIZATION
        self.assertEqual((await client.get("/health")).status_code, 200)
        event = {"message_id": "m1", "event_id": "e1", "version": 1, "text": "Спасибо!"}
        self.assertEqual((await client.post("/v1/messages", json=event)).status_code, 401)

        audit_event = {**event, "message_id": "audit", "event_id": "audit", "queue": "audit"}
        audit = await client.post("/v1/messages", headers=headers, json=audit_event)
        self.assertEqual(audit.status_code, 202, audit.text)
        duplicates = await asyncio.gather(*(
            client.post("/v1/messages", headers=headers, json=event) for _ in range(8)
        ))
        self.assertTrue(all(result.status_code == 202 for result in duplicates))
        job_id = duplicates[0].json()["job_id"]
        self.assertTrue(all(result.json()["job_id"] == job_id for result in duplicates))
        job_path = duplicates[0].headers["Location"]
        self.assertEqual(job_path, f"/v1/jobs/{job_id}")
        queued = await client.get(job_path, headers=headers)
        self.assertEqual(queued.json()["status"], "queued")

        storage = app.state.storage
        interrupted = await storage.claim(1)
        self.assertEqual(str(interrupted["id"]), job_id)
        self.assertEqual(interrupted["attempts"], 1)
        self.assertIsNone(await storage.result("other", "test-integration", UUID(job_id)))

        edit = {**event, "event_id": "e2", "version": 2, "text": "Спасибо за ответ!"}
        edited = await client.post("/v1/messages", headers=headers, json=edit)
        self.assertEqual(edited.status_code, 202, edited.text)
        self.assertNotEqual(edited.json()["job_id"], job_id)
        conflict = await client.post("/v1/messages", headers=headers, json={**edit, "event_id": "e1"})
        self.assertEqual(conflict.status_code, 409)

        self.assertEqual((await client.get("/ready")).status_code, 503)

        async def live_stats():
            response = await client.get("/v1/queue/stats", headers=headers)
            return response.json()["live"]

        age = (await live_stats())["oldest_queued_seconds"]
        await asyncio.sleep(0.02)
        self.assertGreater((await live_stats())["oldest_queued_seconds"], age)
        worker = await asyncio.create_subprocess_exec(
            sys.executable, "-B", "-m", "worker",
            cwd=PROJECT_ROOT,
            env={**os.environ, "PYTHONPATH": str(PROJECT_ROOT / "src"), "PYTHON_DOTENV_DISABLED": "1"},
        )
        try:
            paths = [job_path, edited.headers["Location"], audit.headers["Location"]]
            async with asyncio.timeout(12):
                while True:
                    results = [(await client.get(path, headers=headers)).json() for path in paths]
                    if all(result["status"] == "completed" for result in results):
                        break
                    await asyncio.sleep(0.1)
            self.assertEqual((await client.get("/ready")).status_code, 200)
            self.assertIsNone((await live_stats())["oldest_queued_seconds"])
            recovered, latest, _ = results
            self.assertEqual(recovered["attempts"], 2)
            self.assertFalse(recovered["is_current"])
            self.assertTrue(latest["is_current"])
            self.assertEqual(recovered["verdict"]["provider"], "mock")
            self.assertEqual(recovered["verdict"]["prompt_version"], PROMPT_VERSION)
            direct = await client.post("/v1/classify", headers=headers, json={"text": event["text"]})
            self.assertEqual(direct.status_code, 200)
            self.assertEqual(direct.json(), recovered["verdict"])
            self.assertFalse(await storage.finish(interrupted["id"], 1, "failed", error="stale"))
        finally:
            if worker.returncode is None:
                worker.terminate()
                await asyncio.wait_for(worker.wait(), timeout=5)
        self.assertEqual((await client.get("/ready")).status_code, 503)

    async def test_queue_health_isolation_and_expired_worker(self):
        with patch("main.background_worker", return_value=nullcontext()):
            async with queue_client() as client:
                storage = app.state.storage
                path = "/v1/queue/stats"
                self.assertEqual((await client.get(path)).status_code, 401)
                self.assertEqual((await client.get("/live")).status_code, 200)
                self.assertEqual((await client.get("/ready")).status_code, 503)
                worker = uuid4()
                await storage.heartbeat(worker, 60)
                self.assertEqual((await client.get("/ready")).status_code, 503)
                stats = (await client.get(path, headers=AUTHORIZATION)).json()
                self.assertEqual(stats["workers"], {"active": 0, "paused": 1})
                self.assertIsNone(stats["audit"]["oldest_queued_seconds"])
                await storage.heartbeat(worker, 0)
                self.assertEqual((await client.get("/ready")).status_code, 200)
                event = dict(message_id="m", event_id="e", version=1, text="Спасибо!", queue="audit")
                accepted = await client.post("/v1/messages", headers=AUTHORIZATION, json=event)
                self.assertEqual(accepted.status_code, 202)
                stats = (await client.get(path, headers=AUTHORIZATION)).json()
                self.assertEqual(stats["live"]["queued"], 0)
                self.assertEqual(stats["audit"]["queued"], 1)
                self.assertGreaterEqual(stats["audit"]["oldest_queued_seconds"], 0)
                self.assertEqual((await storage.queue_stats("other", app.state.integration_id)).audit.queued, 0)
                self.assertEqual((await storage.queue_stats(app.state.tenant_id, "other")).audit.queued, 0)
                job = await storage.claim(10)
                stats = (await client.get(path, headers=AUTHORIZATION)).json()
                self.assertEqual(stats["audit"]["running"], 1)
                await storage.finish(job["id"], 1, "failed", error="test")
                async with storage.pool.connection() as conn:
                    await conn.execute("UPDATE pg_worker_heartbeats SET expires_at = now() WHERE id = %s", (worker,))
                self.assertEqual((await client.get("/ready")).status_code, 503)
                stats = (await client.get(path, headers=AUTHORIZATION)).json()
                self.assertEqual(stats["audit"]["failed_1h"], 1)
                self.assertEqual(stats["workers"]["active"], 0)

    async def test_recovers_once_after_initial_database_error(self):
        from psycopg import OperationalError
        from cache.store import PostgresSignalCache
        from storage.postgres import Storage

        with patch.dict(os.environ, PGUARD_CACHE="postgres"), patch("main.Storage", autospec=True) as initial:
            initial.return_value.open.side_effect = OperationalError("offline")
            async with queue_client() as client:
                self.assertEqual((await client.get("/ready")).status_code, 503)
                async with asyncio.timeout(6):
                    while (await client.get("/ready")).status_code != 200:
                        await asyncio.sleep(0.05)
                self.assertIsInstance(app.state.signal_memo.store, PostgresSignalCache)
                self.assertIsInstance(app.state.storage, Storage)
                event = dict(message_id="m", event_id="e", version=1, text="Спасибо!")
                result = await client.post("/v1/messages", headers=AUTHORIZATION, json=event)
                self.assertEqual(result.status_code, 202)
                async with asyncio.timeout(5):
                    while True:
                        stats = (await client.get("/v1/queue/stats", headers=AUTHORIZATION)).json()
                        if stats["live"]["completed_1h"]:
                            break
                        await asyncio.sleep(0.05)
                self.assertIsNotNone(stats["live"]["last_completed_at"])
                self.assertEqual(stats["workers"]["active"], 1)
                initial.return_value.close.assert_awaited_once()

    async def test_wait_cleanup_and_external_finish(self):
        from storage.postgres import Storage

        with patch('main.background_worker', return_value=nullcontext()):
            async with queue_client() as client:
                event = dict(message_id='external', event_id='external', version=1, text='test')
                accepted = await client.post('/v1/messages', headers=AUTHORIZATION, json=event)
                key = UUID(accepted.json()['job_id'])
                db = app.state.storage
                external = Storage()
                await external.open()
                self.addAsyncCleanup(external.close)
                job = await external.claim(30)
                self.assertEqual(job['id'], key)
                async with asyncio.timeout(4):
                    def wait():
                        return asyncio.create_task(db.wait_results(app.state.tenant_id, app.state.integration_id, [key], 5))
                    first, second = wait(), wait()
                    while len(db._waiters.get(key, ())) != 2:
                        await asyncio.sleep(.01)
                    first.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await first
                    self.assertEqual(len(db._waiters[key]), 1)
                    await external.finish(key, 1, 'failed', error='test')
                    self.assertEqual((await second)[key].status, 'failed')
                    self.assertFalse(db._waiters)

    async def test_wait_contract_and_worker_notification(self):
        with patch("main.background_worker", return_value=nullcontext()):
            async with queue_client() as client:
                event = dict(message_id='wait', event_id='wait', version=1, text='test')
                accepted = await client.post('/v1/messages', headers=AUTHORIZATION, json=event)
                key = accepted.json()['job_id']
                path = '/v1/jobs/wait'
                body = dict(job_ids=[key, key], timeout_seconds=1)
                self.assertEqual((await client.post(path, json=body)).status_code, 401)
                for invalid in (0, 6, True, '1'):
                    r = await client.post(path, headers=AUTHORIZATION, json=dict(body, timeout_seconds=invalid))
                    self.assertEqual(r.status_code, 422)
                db = app.state.storage
                hidden = await db.wait_results('other', 'test-integration', [UUID(key)], 1)
                self.assertEqual(hidden, {})
                r = await client.post(path, headers=AUTHORIZATION, json=body)
                self.assertEqual([x['status'] for x in r.json()], ['queued', 'queued'])
                self.assertFalse(db._waiters)
                await db.claim(30)
                task = asyncio.create_task(client.post(path, headers=AUTHORIZATION, json=body))
                async with asyncio.timeout(3):
                    while not db._waiters:
                        await asyncio.sleep(.01)
                    signal, = db._waiters[UUID(key)]
                    await db.finish(UUID(key), 1, 'failed', error='test')
                    self.assertTrue(signal.is_set())
                    rows = (await task).json()
                self.assertEqual([x['status'] for x in rows], ['failed', 'failed'])
                self.assertFalse(db._waiters)
                self.assertEqual(await db.wait_results('other', 'test-integration', [UUID(key)], 1), {})

    async def test_batch_in_order_with_duplicates_and_hidden_ids(self):
        with patch("main.background_worker", return_value=nullcontext()):
            async with queue_client() as client:
                event = dict(message_id="m", event_id="e", version=1, text="Спасибо!")
                result = await client.post("/v1/messages", headers=AUTHORIZATION, json=event)
                job_id = result.json()["job_id"]
                path = "/v1/jobs/batch"
                ids = [str(uuid4()), job_id, job_id]
                self.assertEqual((await client.post(path, json={"job_ids": ids})).status_code, 401)
                for invalid in ([], ids * 34, ["bad"]):
                    response = await client.post(path, headers=AUTHORIZATION, json={"job_ids": invalid})
                    self.assertEqual(response.status_code, 422)
                rows = (await client.post(path, headers=AUTHORIZATION, json={"job_ids": ids})).json()
                self.assertEqual(rows[0], {"job_id": ids[0], "error": "not_found"})
                single = await client.get(result.headers["Location"], headers=AUTHORIZATION)
                self.assertEqual(rows[1:], [single.json()] * 2)
                self.assertFalse(await app.state.storage.results("other", "test-integration", [UUID(job_id)]))
                await app.state.storage.claim(30)
                await app.state.storage.finish(UUID(job_id), 1, "failed", error="test")

    async def test_retry_is_atomic_and_fences_old_workers(self):
        with patch("main.background_worker", return_value=nullcontext()):
            async with queue_client() as client:
                event = dict(message_id="m", event_id="e", version=1, text="Спасибо!")
                result = await client.post("/v1/messages", headers=AUTHORIZATION, json=event)
                job_id = UUID(result.json()["job_id"])
                path = result.headers["Location"] + "/retry"
                db = app.state.storage

                async def retry():
                    return await client.post(path, headers=AUTHORIZATION, json={"expected_attempts": 3})

                self.assertEqual((await retry()).status_code, 409)
                for attempt in range(1, 4):
                    self.assertEqual((await db.claim(10))["id"], job_id)
                    await db.finish(job_id, attempt, "queued" if attempt < 3 else "failed", error="timeout")
                self.assertFalse(await db.retry("other", "test-integration", job_id, 3))
                responses = await asyncio.gather(retry(), retry())
                self.assertCountEqual([r.status_code for r in responses], [202, 409])
                claimed = await db.claim(10)
                self.assertEqual(claimed["attempts"], 4)
                self.assertEqual(claimed["retry_base"], 3)
                self.assertFalse(await db.finish(job_id, 1, "failed"))
                self.assertTrue(await db.finish(job_id, 4, "failed"))
                self.assertEqual((await retry()).status_code, 409)
                async with db.pool.connection() as conn:
                    cur = await conn.execute("SELECT outcome FROM pg_job_attempts WHERE job_id = %s ORDER BY attempt",
                                             (job_id,))
                    self.assertEqual([r["outcome"] for r in await cur.fetchall()], ["queued", "queued", "failed", "failed"])

    async def test_admission_limit_preserves_redelivery(self):
        with patch("main.background_worker", return_value=nullcontext()), patch.dict(
            os.environ, PGUARD_MAX_LIVE_QUEUE_SIZE="1"
        ):
            async with queue_client() as client:
                event = dict(message_id="m", event_id="e", version=1, text="x" * 4096)

                async def submit(payload):
                    return await client.post("/v1/messages", headers=AUTHORIZATION, json=payload)

                events = [event, dict(event, message_id="n", event_id="f")]
                results = await asyncio.gather(*(submit(item) for item in events))
                codes = [item.status_code for item in results]
                self.assertCountEqual(codes, [202, 429])
                blocked = results[codes.index(429)]
                self.assertTrue(blocked.json()["error"]["retryable"])
                self.assertEqual(blocked.headers["Retry-After"], "10")
                accepted = codes.index(202)
                self.assertEqual((await submit(events[accepted])).json(), results[accepted].json())
                state = (await client.get("/v1/integration/status", headers=AUTHORIZATION)).json()
                self.assertEqual(state["accepting_by_queue"], {"live": False, "audit": True})
                job = await app.state.storage.claim(10)
                await app.state.storage.finish(job["id"], 1, "failed")

    async def test_feedback_requires_matching_job_and_decision(self):
        with patch("main.background_worker", return_value=nullcontext()):
            async with queue_client() as client:
                event = dict(message_id="m", event_id="e", version=1, text="ok")
                response = await client.post("/v1/messages", headers=AUTHORIZATION, json=event)
                data = dict(feedback_id="f", job_id=response.json()["job_id"], version=1,
                            decision="delete", action_status="failed", reason="spam")

                async def submit(**changes):
                    return await client.post("/v1/feedback", headers=AUTHORIZATION, json=dict(data, **changes))

                self.assertEqual((await submit()).status_code, 409)
                job = await app.state.storage.claim(10)
                await app.state.storage.finish(job["id"], 1, "needs_review")
                self.assertEqual((await submit(version=2)).status_code, 409, "accepted feedback for wrong version")
                self.assertEqual((await submit(job_id=str(uuid4()))).status_code, 404)
                self.assertEqual((await submit(source="control")).status_code, 422)
                results = await asyncio.gather(submit(), submit())
                self.assertEqual([r.status_code for r in results], [200, 200])
                self.assertEqual((await submit(reason="other")).status_code, 409)

    async def test_persistent_analytics(self):
        from contracts.models import Usage
        from observability.economics import Economics
        from observability.history import History, observed_classification
        from contracts.models import ClassifyRequest

        async def sample(*args):
            Economics().record("gigachat", "test", "first", Usage(prompt_tokens=5), 0.003)
            return None

        async with queue_client() as client:
            state = app.state
            for tenant in ("other", state.tenant_id):
                history = History(state.storage, tenant, state.integration_id, "audit")
                await observed_classification(sample, None, ClassifyRequest(text="test"), None, history=history)
            await client.post("/v1/classify", headers=AUTHORIZATION, json={"text": "test"})
        async with queue_client() as client:
            async def query(path):
                return (await client.get("/v1/analytics/" + path, headers=AUTHORIZATION)).json()
            self.assertEqual((await query("summary"))["classifications"], 2)
            self.assertEqual((await query("summary?source=direct"))["allowed"], 1)
            self.assertEqual((await query("usage?model=test"))["estimated_cost_usd"], 0.003)
            self.assertEqual((await query("usage?source=direct"))["calls"], 0)
            self.assertEqual(await query("signals"), {})

    async def test_retention_and_redelivery(self):
        from storage.cleanup import cleanup
        with patch("main.background_worker", return_value=nullcontext()):
            async with queue_client() as client:
                event = dict(message_id="m", event_id="e", version=1, text="ok")
                db = app.state.storage

                async def post(payload):
                    return await client.post("/v1/messages", headers=AUTHORIZATION, json=payload)

                result = await post(event)
                job = await db.claim(10)
                await db.finish(job["id"], 1, "failed")
                async with db.pool.connection() as conn:
                    await conn.execute("UPDATE pg_jobs SET finished_at=now()-interval '8 days' WHERE id=%s",
                                       (job["id"],))
                    self.assertGreaterEqual((await cleanup(conn))["payloads"], 1)
                    self.assertGreaterEqual((await cleanup(conn, apply=True))["payloads"], 1)
                self.assertEqual((await post(event)).json(), result.json())
                self.assertEqual((await post(dict(event, text="changed"))).status_code, 409)
                retry = await client.post(result.headers["Location"] + "/retry", headers=AUTHORIZATION,
                                          json={"expected_attempts": 1})
                self.assertEqual(retry.status_code, 410)
                async with db.pool.connection() as conn:
                    await conn.execute("UPDATE pg_jobs SET finished_at=now()-interval '31 days' WHERE id=%s",
                                       (job["id"],))
                    self.assertGreaterEqual((await cleanup(conn, apply=True))["jobs"], 1)
                self.assertEqual((await post(event)).status_code, 410)
                self.assertEqual((await post(dict(event, version=2, event_id="e2"))).status_code, 202)
                job = await db.claim(10)
                await db.finish(job["id"], 1, "failed")

    async def test_reverse_edits_immutable_context_and_worker_history(self):
        with patch("main.background_worker", return_value=nullcontext()):
            async with queue_client() as client:
                event = dict(message_id="m", event_id="e2", version=2, text="ok",
                             context=[dict(message_id="parent", text="before")])

                async def submit(body):
                    return await client.post("/v1/messages", headers=AUTHORIZATION, json=body)

                latest = await submit(event)
                alias = await submit(dict(event, event_id="duplicate"))
                self.assertEqual(latest.json(), alias.json())
                changed = await submit(dict(event, context=[dict(message_id="parent", text="after")]))
                self.assertEqual(changed.status_code, 409)
                self.assertEqual(changed.json()["error"]["code"], "message_version_conflict")
                old = await submit(dict(event, version=1, event_id="e1"))
        async with queue_client() as client:
            ids = [r.json()["job_id"] for r in (old, latest)]
            async with asyncio.timeout(6):
                while True:
                    rows = (await client.post("/v1/jobs/batch", headers=AUTHORIZATION, json={"job_ids": ids})).json()
                    if all(row["status"] == "completed" for row in rows):
                        break
                    await asyncio.sleep(0.1)
            self.assertEqual([row["is_current"] for row in rows], [False, True])
            summary = await client.get("/v1/analytics/summary?source=live", headers=AUTHORIZATION)
            self.assertEqual(summary.json()["allowed"], 2)
