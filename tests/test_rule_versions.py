import hashlib
import json
import os
import unittest
from contextlib import nullcontext
from unittest.mock import patch
from uuid import uuid4

from psycopg import errors

from contracts.models import MessageEvent, Signals
from llm.gateway import ModelResult
from main import app
from moderation.profile import Profile, ProfileStore, digest
from storage.postgres import Storage
from storage.queue.codec import payload_hash
from storage.rules import create_version
from test_classify import AUTHORIZATION as DIRECT_AUTH, api_client
from test_politics import PASSING, annotated
from test_queue import AUTHORIZATION, TEST_DSN, queue_client
from worker.runner import process_job


RULES = {'stop_words': ['маркер'], 'level_zero': {'enabled': True}}


class CompatibilityTests(unittest.IsolatedAsyncioTestCase):
    async def test_private_ref_without_database_never_uses_default(self):
        async with api_client() as client:
            request = {'text': 'маркер', 'profile_ref': {'source_key': str(uuid4()), 'version_id': str(uuid4())}}
            result = await client.post('/v1/classify', headers=DIRECT_AUTH, json=request)
            self.assertEqual(result.status_code, 503)
            del request['profile_ref']['source_key']
            self.assertEqual((await client.post('/v1/classify', headers=DIRECT_AUTH, json=request)).status_code, 422)

    def test_pre_version_retention_hash(self):
        payload = dict(message_id='old', text='Пример', version=1, context=[], profile_id='default',
                       context_expected=True, author_ref=None, queue='live')
        old = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
        self.assertEqual(payload_hash(payload), old)
        payload['profile_ref'] = {'source_key': str(uuid4()), 'version_id': str(uuid4())}
        self.assertNotEqual(payload_hash(payload), old)


@unittest.skipUnless(TEST_DSN, 'requires an isolated PostgreSQL database')
class RuleVersionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tenant, self.integration, self.source = uuid4().hex, 'test', uuid4()
        self.enterContext(patch.dict(os.environ, DATABASE_URL=TEST_DSN, LLM_PROVIDER='mock',
                                     PGUARD_API_KEY='integration-test-key', PGUARD_TENANT_ID=self.tenant,
                                     PGUARD_INTEGRATION_ID=self.integration))
        self.enterContext(patch('main.background_worker', return_value=nullcontext()))
        self.client = await self.enterAsyncContext(queue_client())
        self.db = app.state.storage
        self.ref = await self.create(RULES)

    async def create(self, rules, **kwargs):
        async with self.db.pool.connection() as conn:
            return await create_version(conn, self.tenant, self.integration, self.source, 'default', rules,
                                        author_ref='owner', **kwargs)

    async def post(self, path, data):
        return await self.client.post('/v1/' + path, headers=AUTHORIZATION, json=data)

    async def test_legacy_registry_snapshot_and_changed_definitions(self):
        from dataclasses import replace
        from contracts.models import REGISTRY
        with patch("storage.rules.REGISTRY", replace(REGISTRY, digest=REGISTRY.legacy_digest)):
            legacy = await self.create(RULES)
        data = {"text": "test", "profile_ref": legacy.model_dump(mode="json")}
        self.assertEqual((await self.post("classify", data)).status_code, 200)
        data["profile_ref"] = self.ref.model_dump(mode="json")
        with patch("storage.rules.REGISTRY", replace(REGISTRY, digest="v2-other")):
            self.assertEqual((await self.post("classify", data)).status_code, 422)

    async def test_scope_and_immutability(self):
        ref = self.ref.model_dump(mode='json')
        data = {'text': 'маркер', 'profile_ref': ref}
        self.assertEqual((await self.post('classify', data)).json()['reason'], 'local_rule')
        public = await self.client.get('/v1/profiles/default', headers=AUTHORIZATION)
        self.assertEqual(public.json()['profile']['stop_words'], [])
        for change in ({'source_key': str(uuid4())}, {'version_id': str(uuid4())}):
            bad = dict(data, profile_ref={**ref, **change})
            result = await self.post('classify', bad)
            self.assertEqual(result.status_code, 422, 'accepted foreign rule version')
            event = dict(bad, message_id='m', event_id='e', version=1)
            self.assertEqual((await self.post('messages', event)).status_code, 422)
        for key in ('tenant_id', 'integration_id'):
            with patch.object(app.state, key, 'other'):
                self.assertEqual((await self.post('classify', data)).status_code, 422)
        async with self.db.pool.connection() as conn:
            for sql in ('UPDATE pg_rule_versions SET author_ref=author_ref', 'DELETE FROM pg_rule_versions'):
                with self.assertRaises(errors.CheckViolation):
                    async with conn.transaction():
                        await conn.execute(sql + ' WHERE id=%s', (self.ref.version_id,))
            with self.assertRaises(errors.ForeignKeyViolation):
                async with conn.transaction():
                    await create_version(conn, self.tenant, self.integration, uuid4(), 'default', {},
                                         author_ref='owner', previous_id=self.ref.version_id)

    async def test_same_politics_signal_across_sources_and_threshold_change(self):
        def threshold(level):
            return {'attention': {'politics': {'enabled': True, 'from_level': level}}}

        original = await self.create(threshold(1), previous_id=self.ref.version_id)
        event = dict(message_id='post', event_id='new', version=1, text=PASSING,
                     profile_ref=original.model_dump(mode='json'))
        accepted = await self.post('messages', event)
        self.assertEqual(accepted.status_code, 202)
        changed = await self.create(threshold(2), previous_id=original.version_id)
        self.source = uuid4()
        independent = await self.create(threshold(1))
        result = ModelResult(Signals.model_validate(annotated(1, 'обсуждения выборов', 'post')))
        with patch.object(type(app.state.gateway), 'classify', return_value=result):
            for ref, expected in ((changed, 'allow'), (independent, 'review')):
                request = dict(message_id='post', text=PASSING, profile_ref=ref.model_dump(mode='json'))
                self.assertEqual((await self.post('classify', request)).json()['recommendation'], expected)
            job = await self.db.claim(30)
            await process_job(self.db, app.state.gateway, ProfileStore(), job)
            done = await self.db.result(self.tenant, self.integration, job['id'])
            self.assertEqual(done.verdict.recommendation, 'review')
            self.assertEqual(done.verdict.matched_signals, ['politics'])

    async def test_version_survives_restart_retry_and_redelivery(self):
        data = dict(message_id='m', event_id='e', version=1, text='маркер', profile_ref=self.ref.model_dump(mode='json'))
        accepted = await self.post('messages', data)
        self.assertEqual(accepted.status_code, 202)
        other = await self.create({}, previous_id=self.ref.version_id)
        changed = dict(data, profile_ref=other.model_dump(mode='json'))
        self.assertEqual((await self.post('messages', changed)).status_code, 409)
        self.assertEqual((await self.post('messages', data)).json(), accepted.json())
        direct = await self.post('classify', dict(text=data['text'], profile_ref=changed['profile_ref']))
        self.assertEqual(direct.json()['recommendation'], 'allow')
        worker_db = Storage()
        await worker_db.open()
        self.addAsyncCleanup(worker_db.close)
        await worker_db.initialize()
        job = await worker_db.claim(30)
        self.assertEqual(str(job['id']), accepted.json()['job_id'])
        await worker_db.finish(job['id'], 1, 'failed', error='provider_timeout')
        self.assertTrue(await worker_db.retry(self.tenant, self.integration, job['id'], 1))
        await process_job(worker_db, app.state.gateway, ProfileStore(), await worker_db.claim(30))
        result = await worker_db.result(self.tenant, self.integration, job['id'])
        self.assertEqual(result.verdict.reason, 'local_rule')
        self.assertEqual(result.verdict.profile_digest, digest(Profile.model_validate(RULES)))

    async def test_template_snapshot_not_worker_configuration(self):
        templates = ProfileStore({'old': Profile.model_validate(RULES)})
        event = MessageEvent(message_id='m', event_id='e', version=1, text='маркер', profile_id='old')
        key = await self.db.accept(self.tenant, self.integration, event, templates)
        self.assertEqual(await self.db.accept(self.tenant, self.integration, event, ProfileStore()), key)
        await process_job(self.db, app.state.gateway, ProfileStore(), await self.db.claim(30))
        result = await self.db.result(self.tenant, self.integration, key)
        self.assertTrue(result.status == 'completed', 'worker ignored pinned template')
        self.assertEqual(result.verdict.reason, 'local_rule')
