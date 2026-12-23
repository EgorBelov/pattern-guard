import json
import unittest

import httpx

from icl_workbook import REVIEW_SCORES, PilotRow
from llm.config import LLMSettings
from registry import get_registry
from run_six_review import classify_rows


@unittest.skipUnless(get_registry().codes == tuple(REVIEW_SCORES), 'requires the active six-class registry')
class SixReviewTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_timeout_retries_and_no_manual_scores_are_sent(self):
        rows = [PilotRow('private-id', 'Иванов Иван Иванович, спасибо!', {'identity_attack': 2}),
                PilotRow('other-id', 'Вторая реплика', {'politics': 1})]
        sent = []

        def provider(request):
            system, user = [m['content'] for m in json.loads(request.content)['messages']]
            self.assertIn('Нападка по групповому признаку (identity_attack: 0–3)', system)
            message = json.loads(user)
            sent.append(message)
            if message['message']['text'] == rows[1].text:
                raise httpx.ReadTimeout('mock timeout', request=request)
            scores = {**dict.fromkeys(REVIEW_SCORES, 0), 'target': None, 'needs_context': False, 'evidence': []}
            return httpx.Response(200, json={'choices': [{'finish_reason': 'stop',
                                                          'message': {'content': json.dumps(scores)}}]})

        settings = LLMSettings('deepseek', 'https://provider.test', 'fake-model', 'fake-key', 30,
                               max_concurrency=1, max_retries=2, retry_delay=0)
        outcomes, stats = await classify_rows(rows, settings, transport=httpx.MockTransport(provider))
        self.assertEqual(sent[:1], [{'message': {'message_id': 'message', 'text': '<PERSON_1>, спасибо!'}}])
        self.assertEqual(sent[1:], [{'message': {'message_id': 'message', 'text': 'Вторая реплика'}}] * 3)
        self.assertEqual(outcomes[rows[0].id]['verdict']['prompt_version'], '34')
        self.assertEqual(outcomes[rows[0].id]['verdict']['signals']['identity_attack'], 0)
        self.assertEqual(outcomes[rows[1].id], {'state': 'provider_timeout_httpx'})
        self.assertEqual(stats['model_calls'], 4)
