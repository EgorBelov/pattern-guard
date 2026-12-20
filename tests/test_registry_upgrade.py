"""Restart with an additive registry against the previous process's immutable data."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from uuid import uuid4

from registry.loader import DEFAULT_REGISTRY_PATH


class RegistryUpgrade(unittest.TestCase):
    def test_binary_upgrade(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            document = json.loads(DEFAULT_REGISTRY_PATH.read_text())
            document['classes'].append(dict(
                code='phishing', title='Фишинг', scale='binary', status='mvp',
                key_line='целое 0 или 1', prompt_file='phishing.md', evidence_from=1,
                attention_default={'enabled': True},
            ))
            document['version'] = 'test'
            (root / 'phishing.md').write_text('Тестовое определение фишинга')
            path = root / 'registry.json'
            path.write_text(json.dumps(document))
            env = dict(os.environ, PYTHONPATH='.:src', LLM_PROVIDER='mock', PGUARD_CACHE='off',
                       PGUARD_TENANT_ID=str(uuid4()), DATABASE_URL=os.getenv('PGUARD_TEST_DATABASE_URL', ''),
                       PGUARD_REGISTRY_PATH=str(path), PGUARD_REGISTRY_ARCHIVE='', PGUARD_PROFILES_DIR='')
            subprocess.run([sys.executable, __file__], env=env, check=True, timeout=30,
                           cwd=DEFAULT_REGISTRY_PATH.parents[2])


async def check():
    from contextlib import nullcontext
    from unittest.mock import patch
    import httpx
    from pydantic import ValidationError
    from psycopg.types.json import Jsonb
    from contracts.models import REGISTRY, Signals, ScoresOnly
    from main import create_app
    from moderation.profile import Profile, ProfileStore, digest, load_snapshot, UnknownProfile
    from registry import registry_history
    from storage.queue.codec import decode_job_result

    old = registry_history()['9b4db84d648d']
    scores = dict.fromkeys(old.codes, 0)
    full = dict(scores, target=None, needs_context=False, evidence=[])
    row = dict(job_id=uuid4(), message_id='a', version=1, attempts=1, is_current=True, status='completed', error=None)
    meta = dict(registry_digest=old.digest, profile_id='default', profile_digest='0123456789ab',
                provider='gigachat', model='synthetic', reason='no_violation_signal', recommendation='allow')
    for schema in ('7', '8', '9'):
        verdict = dict(meta, schema_version=schema, signals=scores if schema == '9' else full)
        decoded = decode_job_result(dict(row, verdict=verdict))
        assert decoded.verdict.signals.phishing is None
        assert 'phishing' not in verdict['signals']
        try:
            decode_job_result(dict(row, verdict=dict(verdict, registry_digest=REGISTRY.digest)))
        except ValidationError:
            pass
        else:
            raise AssertionError('missing current score accepted')
    legacy = dict(full)
    del legacy['politics'], legacy['identity_attack']
    assert decode_job_result(dict(row, verdict=dict(meta, signals=legacy, schema_version='1',
                                                    registry_digest=None))).verdict.signals.phishing is None
    for model, payload in [(Signals, full), (ScoresOnly, scores)]:
        try:
            model.model_validate(payload)
        except ValidationError:
            pass
        else:
            raise AssertionError('incomplete provider response accepted')
    with tempfile.TemporaryDirectory() as templates:
        actions = {item.code: ['review'] * item.max_score for item in old.classes}
        path = Path(templates) / 'old.json'
        path.write_text(json.dumps({'actions': actions}))
        profile = ProfileStore.from_directory(path.parent).resolve('old').profile
        assert profile.actions == {**actions, 'phishing': ['skip']}
        try:
            Profile.model_validate({'actions': actions})
        except ValidationError:
            pass
        else:
            raise AssertionError('partial action draft accepted')
    exclude = {'attention': {'phishing'}, 'actions': {'phishing'}}
    for profile in (profile, Profile()):
        original = profile.model_dump(mode='json', exclude=exclude)
        fingerprint = digest(profile, exclude=exclude)
        loaded = load_snapshot('old', original, fingerprint, old)
        assert not loaded.profile.attention.phishing and 'phishing' not in original['attention']
        try:
            load_snapshot('old', original, 'bad-digest', old)
        except UnknownProfile:
            pass
        else:
            raise AssertionError('corrupt snapshot accepted')
    if not os.environ['DATABASE_URL']:
        return
    app = create_app(require_api_key=False)
    with patch('main.background_worker', return_value=nullcontext()):
        async with app.router.lifespan_context(app):
            storage = app.state.storage
            source, version = uuid4(), uuid4()
            profile = Profile(actions={item.code: ['skip'] * item.max_score for item in REGISTRY.classes})
            exclude = {'attention': {'phishing'}, 'actions': {'phishing'}}
            original = profile.model_dump(mode='json', exclude=exclude)
            fingerprint = digest(profile, exclude=exclude)
            async with storage.pool.connection() as conn:
                await conn.execute("""
                    INSERT INTO pg_rule_versions(id,tenant_id,integration_id,source_key,profile_id,
                        document,profile_digest,registry_digest,registry_version,author_ref,version_no)
                    VALUES (%s,%s,%s,%s,'default',%s,%s,%s,%s,'test',1)
                """, (version, app.state.tenant_id, app.state.integration_id, source,
                      Jsonb(original), fingerprint, old.digest, old.version))
            data = dict(text='Проверка', message_id='test',
                        profile_ref=dict(source_key=str(source), version_id=str(version)))
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test/v1/') as c:
                direct = (await c.post('classify', json=data)).raise_for_status().json()
                assert direct['registry_digest'] == old.digest and direct['profile_digest'] == fingerprint
                assert direct['signals']['phishing'] is None
                fresh = (await c.post('classify', json={'text': 'Проверка'})).raise_for_status().json()
                assert fresh['signals']['phishing'] == 0
                event = dict(data, version=1, event_id='test')
                job = (await c.post('messages', json=event)).raise_for_status().json()
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test/v1/') as c:
            assert (await c.post('messages', json=event)).json() == job
            result = (await c.post('jobs/wait', json=dict(job_ids=[job['job_id']], timeout_seconds=5))).json()[0]
            assert result['status'] == 'completed' and result['verdict']['signals']['phishing'] is None
            assert result['verdict']['registry_digest'] == old.digest


if __name__ == '__main__':
    import asyncio
    asyncio.run(check())
