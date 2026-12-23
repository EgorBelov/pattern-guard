import json
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from pydantic import ValidationError

from contracts.models import ContextMessage, Signals
from main import app
from moderation.profile import Profile, ProfileStore
from storage.postgres import Storage
from test_stats import AUTH, DEFAULT_SIGNALS, SIGNALS, response, with_provider
from worker.runner import process_job


TEXT = 'Люди этой национальности хуже остальных.'


def grades(score, *, source_id='message'):
    return {**SIGNALS, 'identity_attack': score,
            'evidence': [{'signal': 'identity_attack', 'source_id': source_id, 'quote': TEXT}]}


class IdentityAttackTests(unittest.IsolatedAsyncioTestCase):
    def test_scale_and_evidence_in_current_message(self):
        message = ContextMessage(message_id='message', text=TEXT)
        variants = [{k: v for k, v in SIGNALS.items() if k != 'identity_attack'}, grades(0), grades(4),
                    grades(True), grades('1'), grades(2, source_id='parent'), {**SIGNALS, 'identity_attack': 2}]
        for item in variants:
            with self.assertRaises(ValidationError):
                Signals.model_validate(item, context={'message': message})
        for score in (1, 2, 3):
            self.assertEqual(Signals.model_validate(grades(score), context={'message': message}).identity_attack, score)

    async def test_only_opt_in_profile_routes_identity_attack_to_review_in_both_paths(self):
        profiles = ProfileStore({'groups': Profile.model_validate({
            'attention': {'identity_attack': {'enabled': True, 'from_level': 2}},
        })})
        self.enterContext(patch('main.ProfileStore.from_env', return_value=profiles))

        def provider(request):
            selected = '- identity_attack:' in json.loads(request.content)['messages'][0]['content']
            return response(json.dumps(dict(DEFAULT_SIGNALS, identity_attack=2, evidence=grades(2)['evidence'])
                                       if selected else DEFAULT_SIGNALS))

        async with with_provider(provider) as client:
            for profile_id, decision in (('default', 'allow'), ('groups', 'review')):
                message = {'message_id': 'synthetic', 'text': TEXT, 'profile_id': profile_id}
                result = await client.post('/v1/classify', headers=AUTH, json=message)
                self.assertEqual(result.status_code, 200)
                verdict = result.json()
                self.assertEqual(verdict['signals']['identity_attack'], 2 if profile_id == 'groups' else None)
                self.assertEqual(verdict['signals']['harassment'], 0)
                self.assertIsNone(verdict['signals']['politics'])
                self.assertEqual(verdict['recommendation'], decision)
                self.assertEqual(verdict['matched_signals'], ['identity_attack'] if decision == 'review' else [])
                self.assertEqual([e['source_id'] for e in verdict['signals']['evidence']],
                                 ['synthetic'] if profile_id == 'groups' else [])
                storage = AsyncMock(spec=Storage)
                await process_job(storage, app.state.gateway, profiles, {
                    'id': uuid4(), 'attempts': 1, 'payload': {**message, 'version': 1},
                })
                worker = storage.finish.await_args.kwargs['verdict'].model_dump(mode='json')
                self.assertEqual(worker['signals'], verdict['signals'])
                self.assertEqual(worker['recommendation'], verdict['recommendation'])
