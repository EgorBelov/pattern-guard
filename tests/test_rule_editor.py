import asyncio
from copy import deepcopy
import hmac
import json
import os
import unittest
from contextlib import nullcontext
from unittest.mock import patch
from uuid import uuid4

from contracts.models import REGISTRY, Signals
from main import app
from moderation.attention import decide
from moderation.profile import Profile, ProfileStore
from contracts.rules import RuleDraft
from services.rules.draft import apply_draft
from test_queue import AUTHORIZATION, TEST_DSN, queue_client

KEY = 'synthetic-only-' * 3


class Boundaries(unittest.TestCase):
    def test_partial_preview_requires_scores_for_both_policies(self):
        from moderation.preview import estimate
        from test_stats import PARTIAL
        from test_politics import annotated

        profiles = ProfileStore({'topic': Profile(attention={'politics': {'enabled': True}})})
        base, topic = profiles.resolve('default'), profiles.resolve('topic')
        verdict = dict(schema_version='11', registry_digest=REGISTRY.digest, signals=PARTIAL, provider='mock',
                       model='mock', reason='no_violation_signal', profile_id=base.id, profile_digest=base.digest,
                       recommendation='allow')
        rows = [dict(text='выборы', context_expected=True, verdict=verdict)]
        self.assertEqual(estimate(rows, base, base)['eligible'], 1)
        self.assertEqual(estimate(rows, base, topic)['excluded'], 1)
        self.assertEqual(estimate(rows, topic, base)['excluded'], 1)
        verdict.update(schema_version='7', signals=dict(annotated(1, 'выборы'), needs_context=True))
        self.assertEqual(estimate(rows, topic, base)['removed'], 1)

    def test_all_thresholds(self):
        base = ProfileStore().resolve('default')
        for item in REGISTRY.classes:
            for threshold in range(item.max_score + 1):
                draft = RuleDraft(profile_id='default', base_digest=base.digest, registry_digest=REGISTRY.digest,
                                  levels={item.code: threshold})
                profile = ProfileStore({'edited': apply_draft(base, draft)}).resolve('edited')
                for score in range(item.max_score + 1):
                    # Decision layer only: evidence validation is tested separately.
                    signals = Signals.model_construct(**{c: (score if c == item.code else 0) for c in REGISTRY.codes},
                                                     needs_context=False)
                    result = decide(signals, '', profile)
                    self.assertTrue((result.recommendation == 'review') == (0 < threshold <= score),
                                    'wrong threshold boundary')
        signals = Signals.model_construct(**{c: 1 for c in REGISTRY.codes}, needs_context=False)
        self.assertCountEqual(decide(signals, '', base).matched_signals, ['profanity', 'spam', 'harassment'])


@unittest.skipUnless(TEST_DSN, 'requires isolated database')
class Management(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(patch.dict(os.environ, DATABASE_URL=TEST_DSN, LLM_PROVIDER='mock',
                                     PGUARD_API_KEY='integration-test-key', PGUARD_TENANT_ID=uuid4().hex,
                                     PGUARD_RULES_KEY=KEY))
        self.enterContext(patch('main.background_worker', return_value=nullcontext()))
        self.client = await self.enterAsyncContext(queue_client())
        app.state.profiles = ProfileStore({'default': Profile(stop_words=['пример'])})
        self.source = uuid4()
        self.base = dict(profile_id='default')
        result = await self.call('read', self.base)
        self.draft = dict(self.base, base_digest=result['digest'], registry_digest=result['registry_digest'],
                          levels={'politics': 1, 'spam': 0})
        self.create = dict(self.draft, author_ref='owner', request_id=str(uuid4()))

    async def call(self, operation, payload, status=200, *, source=None, sign_as=None):
        path = f'v1/rules/{source or self.source}/{operation}'
        body = json.dumps(payload).encode()
        signed = (sign_as or path).encode() + b'\n' + body
        signature = hmac.new(KEY.encode(), signed, 'sha256').hexdigest()
        headers = {**AUTHORIZATION, 'Content-Type': 'application/json', 'X-Rules-Signature': signature}
        result = await self.client.post('/' + path, headers=headers, content=body)
        self.assertEqual(result.status_code, status, 'wrong rules access or response')
        return result.json()

    async def test_access(self):
        other = uuid4()
        for op, data in [('read', self.base), ('versions', self.create), ('validate', self.draft), ('history', {}),
                         ('compare', dict(before=self.base, after=self.base))]:
            await self.call(op, data, 403, sign_as=f'v1/rules/{other}/{op}')
        with patch.object(app.state, 'rules_key', b''):
            await self.call('read', self.base, 403)
        created = await self.call('versions', self.create)
        ref = dict(self.base, version_id=created['version_id'])
        await self.call('read', ref, 404, source=other)
        await self.call('compare', dict(before=self.base, after=ref), 404, source=other)
        await self.call('versions', {**self.create, **ref}, 404, source=other)
        self.assertFalse((await self.call('history', {}, source=other))['versions'])
        for key in ('tenant_id', 'integration_id'):
            with patch.object(app.state, key, 'another'):
                await self.call('read', ref, 404)
                self.assertFalse((await self.call('history', {}))['versions'])

    async def test_action_version_preview_and_restore(self):
        from test_politics import annotated
        from test_stats import SIGNALS
        base = await self.call('read', self.base)
        for bad in ({'profanity': []}, {'profanity': ['allow']},
                    {'profanity': ['review'], 'negative_intensity': ['skip', 'skip']},
                    {'unknown': ['review']}):
            await self.call('validate', dict(
                self.base, base_digest=base['digest'], registry_digest=base['registry_digest'],
                actions=bad), 422)
        partial = await self.call('validate', dict(
            self.base, base_digest=base['digest'], registry_digest=base['registry_digest'],
            actions={'profanity': ['delete']}))
        self.assertEqual(partial['actions']['profanity'], ['delete'])
        self.assertEqual(partial['actions']['spam'], base['actions']['spam'])

        first_actions = deepcopy(base['actions'])
        first_actions['politics'] = ['delete', 'skip']
        first = await self.call('versions', dict(
            self.base, base_digest=base['digest'], registry_digest=base['registry_digest'],
            actions=first_actions, author_ref='owner', request_id=str(uuid4())))
        first_ref = dict(self.base, version_id=first['version_id'])
        self.assertEqual((await self.call('read', first_ref))['document']['actions'], first_actions)

        response = await self.client.post('/v1/classify', headers=AUTHORIZATION, json=dict(
            text='привет', profile_ref=dict(source_key=str(self.source), version_id=first['version_id'])))
        self.assertEqual(response.status_code, 200, response.text)
        verdict = response.json()
        self.assertEqual((verdict.get('action'), verdict.get('confidence'), verdict.get('prompt_version')),
                         ('skip', None, '34'))

        def sample(signals, confidence=None):
            payload = dict(schema_version='7', registry_digest=REGISTRY.digest, signals=signals,
                           provider='mock', model='mock', reason='no_violation_signal', profile_id='default',
                           profile_digest='0123456789', recommendation='allow')
            if confidence is not None:
                payload['confidence'] = confidence
            return dict(text='выборы', context_expected=True, verdict=payload)

        preview = await self.call('preview', dict(
            draft=dict(self.base, base_digest=base['digest'], registry_digest=base['registry_digest'],
                       actions=first_actions),
            samples=[sample(annotated(1, 'выборы')), sample(annotated(1, 'выборы'), 'certain'),
                     sample(SIGNALS)],
        ))
        self.assertEqual(preview['before_actions'], {'skip': 3, 'review': 0, 'delete': 0})
        self.assertEqual(preview['after_actions'], {'skip': 1, 'review': 1, 'delete': 1})
        self.assertEqual(preview['confidence_missing'], 2)

        second_actions = deepcopy(first_actions)
        second_actions['spam'] = ['review']
        second = await self.call('versions', dict(
            self.base, version_id=first['version_id'], base_digest=first['digest'],
            registry_digest=base['registry_digest'], actions=second_actions,
            author_ref='owner', request_id=str(uuid4())))
        restored = await self.call('versions', dict(
            self.base, version_id=second['version_id'], base_digest=second['digest'],
            registry_digest=base['registry_digest'], restore=first_ref, actions=first_actions,
            author_ref='owner', request_id=str(uuid4())))
        self.assertNotEqual(restored['version_id'], first['version_id'])
        self.assertEqual((await self.call('read', dict(self.base, version_id=restored['version_id']))
                          )['document']['actions'], first_actions)

    async def test_lifecycle(self):
        for bad in ({'politics': 3}, {'spam': 2}, {'spam': True}, {'prompt': 1}, {}, {'harassment': -1}):
            await self.call('validate', dict(self.draft, levels=bad), 422)
        await self.call('versions', dict(self.create, base_digest='stale'), 409)
        preview = await self.call('validate', self.draft)
        self.assertFalse((await self.call('history', {}))['versions'])
        a, b = await asyncio.gather(*(self.call('versions', self.create) for _ in range(2)))
        self.assertEqual(a, b)
        self.assertEqual(a['digest'], preview['digest'])
        await self.call('versions', dict(self.create, levels={'spam': 1}), 409)
        ref = dict(self.base, version_id=a['version_id'])
        current = await self.call('read', ref)
        self.assertEqual(current['document']['stop_words'], ['пример'])
        diff = await self.call('compare', dict(before=self.base, after=ref))
        self.assertEqual(diff['changes'], {'politics': [0, 1], 'spam': [1, 0]})
        self.assertFalse(diff['local_changed'])
        await self.call('versions', dict(self.create, **ref, base_digest=a['digest'], levels={'politics': 2},
                                        request_id=str(uuid4())))
        history = (await self.call('history', {}))['versions']
        self.assertEqual([x['version_no'] for x in history], [2, 1])
        self.assertEqual(history[0]['previous_id'], a['version_id'])
        self.assertEqual((await self.call('history', {'before_number': 2}))['versions'], history[1:])

    async def test_local_edit_validation_and_restore(self):
        local = dict(stop_enabled=True, stop_words=['  Пример* '], level_zero=dict(enabled=True,
                     blocked_domains=[dict(domain='EXAMPLE.ORG.', include_subdomains=True)],
                     spam_templates=[dict(id='id', text='  Тест   сообщения ')]))
        for bad in (dict(local, stop_words=['Пример', 'пример']), dict(local, stop_words=['*']),
                    dict(local, stop_words=['тест']*501), dict(local, stop_enabled=1),
                    dict(local, level_zero=dict(blocked_domains=[dict(domain='http://example.org')])),
                    dict(local, level_zero=dict(spam_templates=[dict(id='a', text='ё'), dict(id='b', text='Е')]))):
            await self.call('validate', dict(self.draft, local=bad), 422)
        preview = await self.call('validate', dict(self.draft, local=local))
        self.assertEqual(preview['local']['level_zero']['blocked_domains'][0]['domain'], 'example.org')
        self.assertEqual(preview['local']['level_zero']['spam_templates'][0]['text'], 'тест сообщения')
        first = await self.call('versions', dict(self.create, local=local))
        ref = dict(self.base, version_id=first['version_id'])
        for text, reason in [('примерный', 'local_rule'), ('https://sub.example.org', 'local_rule'),
                             ('ТЕСТ сообщения', 'local_rule'), ('непример', 'no_violation_signal'),
                             ('тест сообщения плюс', 'no_violation_signal'), ('https://notexample.org', 'no_violation_signal')]:
            response = await self.client.post('/v1/classify', headers=AUTHORIZATION, json=dict(
                text=text, profile_ref=dict(source_key=str(self.source), version_id=first['version_id'])))
            self.assertEqual(response.json()['reason'], reason)
            if reason == 'local_rule':
                self.assertEqual(response.json()['model_calls'], 0)
        restore = dict(self.create, restore=ref, levels=preview['levels'], request_id=str(uuid4()))
        await self.call('versions', restore, 404, source=uuid4())
        await self.call('versions', dict(restore, local=local), 422)
        await self.call('versions', dict(restore, levels={'spam': 1}), 409)
        copied = await self.call('versions', restore)
        self.assertNotEqual(copied['version_id'], first['version_id'])
        self.assertEqual(copied['digest'], first['digest'])
        self.assertEqual((await self.call('read', ref))['digest'], first['digest'])

    async def test_preview_on_same_valid_rows(self):
        from test_stats import SIGNALS
        from test_politics import annotated
        def sample(text='текст', **changes):
            verdict = dict(schema_version='7', registry_digest=REGISTRY.digest, signals=SIGNALS, provider='mock',
                           model='mock', reason='no_violation_signal', profile_id='default', profile_digest='0123456789',
                           recommendation='allow')
            return dict(text=text, context_expected=True, verdict={**verdict, **changes})
        rows = [sample('пример'), sample('выборы', signals=annotated(1, 'выборы')),
                sample(signals=dict(SIGNALS, needs_context=True)), sample(reason='possible_prompt_injection'),
                sample('https://x.example.org'), sample('нейтрально'),
                sample(signals=None), sample(schema_version='3'), sample(signals=dict(SIGNALS, politics=None)),
                sample(registry_digest='old'), sample(None), {}]
        local = dict(stop_enabled=False, stop_words=['пример'], level_zero=dict(enabled=True,
                     blocked_domains=[dict(domain='example.org', include_subdomains=True)]))
        data = dict(draft=dict(self.draft, local=local), samples=rows)
        with patch.object(app.state.gateway, 'classify', side_effect=AssertionError('unexpected model call')):
            result = await self.call('preview', data)
        self.assertEqual(result['eligible'], 6, 'invalid preview sample included')
        self.assertEqual(result['excluded'], 6)
        self.assertEqual((result['before'], result['after'], result['added'], result['removed']), (2, 3, 2, 1))
        self.assertFalse((await self.call('history', {}))['versions'])
        await self.call('preview', dict(data, samples=[{}]*101), 422)
