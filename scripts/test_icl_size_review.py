import itertools
import json
import tempfile
import unittest
from collections import defaultdict
from pathlib import Path

import httpx
from xlsxwriter import Workbook

from icl_workbook import SCORES, PilotRow, load_pilot
from llm.config import LLMSettings
from registry import get_registry
from run_icl_review import SUMMARY
from run_icl_size_review import check_rows, example_blocks, run_comparison, tables


FULL = Path(__file__).with_name('icl-v11.md').read_text(encoding='utf-8').strip()


class SizePreflightTests(unittest.TestCase):
    def test_only_ellipsis_variant_is_accepted_when_enabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'source.xlsx'
            with Workbook(path) as book:
                manual = book.add_worksheet('Разметка')
                compare = book.add_worksheet('Сверка')
                for sheet, texts in ((manual, ('Тест...', 'Другая реплика')), (compare, ('Тест…', 'Подмена реплики'))):
                    sheet.write_row(0, 0, ['ID', 'Текст реплики', 'politics'])
                    for i, text in enumerate(texts, 1):
                        sheet.write_row(i, 0, [f'case-{i}', text, 0])
            self.assertIsNotNone(load_pilot(path)[0].excluded)
            restored, still_excluded = load_pilot(path, allow_ellipsis_variant=True)
            self.assertIsNone(restored.excluded)
            self.assertEqual(restored.text, 'Тест...')
            self.assertIsNotNone(still_excluded.excluded)

    def test_single_explicit_annotation_exception_does_not_permit_other_gaps(self):
        labels = {key: 0 for key in SCORES if key != 'profanity'}
        row = PilotRow('missing', 'Синтетический кейс', labels)
        with self.assertRaisesRegex(ValueError, 'profanity'):
            check_rows([row], None, set())
        check_rows([row], 'missing', set())
        with self.assertRaisesRegex(ValueError, 'politics'):
            check_rows([PilotRow(row.id, row.text, {'profanity': 0})], 'missing', set())


@unittest.skipUnless(get_registry().codes == tuple(SCORES), 'requires the archived five-class registry')
class SizeComparisonTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_seed_differs_and_all_six_orders_run_once(self):
        compact, examples = example_blocks(FULL)
        self.assertEqual(len(examples), 8)
        self.assertEqual(len(compact.split('\n\n')) - 2, 4)
        self.assertTrue(all(block in FULL for block in compact.split('\n\n')[2:]))
        rows = [PilotRow(f'test-{i}', f'Синтетический кейс {i}', dict.fromkeys(SCORES, 0)) for i in range(6)]
        seen = defaultdict(list)
        baseline = None

        def provider(request):
            nonlocal baseline
            system, user = [m['content'] for m in json.loads(request.content)['messages']]
            payload = json.loads(user)
            self.assertEqual(payload, {'message': {'message_id': 'message', 'text': payload['message']['text']}})
            if baseline is None:
                baseline = system
            arm = [baseline, baseline + '\n\n' + compact, baseline + '\n\n' + FULL].index(system)
            seen[payload['message']['text']].append(arm)
            self.assertEqual(request.extensions['timeout']['read'], 30)
            if payload['message']['text'] == rows[-1].text and arm == 2:
                raise httpx.ReadTimeout('mock timeout', request=request)
            signals = dict(dict.fromkeys(SCORES, 0), target=None, needs_context=False, evidence=[])
            return httpx.Response(200, json={'choices': [{'finish_reason': 'stop',
                                                          'message': {'content': json.dumps(signals)}}]})

        settings = LLMSettings('deepseek', 'https://provider.test', 'fake-model', 'fake-key', 30,
                               max_concurrency=1, max_retries=0)
        results, stats = await run_comparison(rows, settings, compact, FULL, transport=httpx.MockTransport(provider))
        self.assertEqual(set(map(tuple, seen.values())), set(itertools.permutations(range(3))))
        self.assertEqual([arm.verdict.prompt_version for arm in results[rows[0].id]], ['4', '12', '11'])
        self.assertEqual([s['model_calls'] for s in stats], [6, 6, 6])
        report = tables(rows, results, stats, {})[SUMMARY]
        self.assertIn(['Троек с тремя вердиктами', 5], report)
        self.assertIn(['Ответы: provider_timeout_httpx', 0, 0, 1], report)
        self.assertIn(['Ручная 0 → оценка модели 0', 5, 5, 5], report)
