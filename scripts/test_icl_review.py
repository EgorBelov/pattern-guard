import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from zipfile import ZipFile

import httpx
from xlsxwriter import Workbook

from icl_workbook import WORKBOOK, PilotRow, append_sheets, load_pilot, result_sheets
from llm.config import LLMSettings
from run_icl_review import DETAIL, SUMMARY, run_comparison, tables


class WorkbookTests(unittest.TestCase):
    def test_label_join_skips_formulas_and_text_mismatch_and_preserves_input(self):
        with tempfile.TemporaryDirectory() as tmp:
            source, output = (Path(tmp) / name for name in ('source.xlsx', 'result.xlsx'))
            with Workbook(source) as book:
                manual = book.add_worksheet('Разметка')
                compare = book.add_worksheet('Сверка')
                manual.write_row(0, 0, ['ID', 'Текст реплики', 'harassment'])
                compare.write_row(0, 0, ['ID', 'Текст реплики', 'Разметчик · harassment', 'Разметчик · profanity'])
                manual.write_row(1, 0, ['case-a', 'первая реплика', 0])
                manual.write_row(2, 0, ['case-b', 'другая реплика'])
                compare.write_row(1, 0, ['case-b', 'изменённый текст', 2, 1])
                compare.write_row(2, 0, ['case-a', 'первая реплика'])
                compare.write_formula(2, 2, '=0', None, 0)
                compare.write_formula(2, 3, '=1', None, 1)
            before = source.read_bytes()
            rows = load_pilot(source)
            self.assertEqual(rows[0], PilotRow('case-a', 'первая реплика', {'harassment': 0}))
            self.assertIsNotNone(rows[1].excluded)
            sheets = result_sheets(tables(rows, {}, ({}, {}), {}), detail=DETAIL)
            append_sheets(source, output, sheets)
            self.assertEqual(source.read_bytes(), before)
            self.assertEqual(load_pilot(output), rows)
            with ZipFile(source) as original, ZipFile(output) as copy:
                self.assertIsNone(copy.testzip())
                for name in ('xl/worksheets/sheet1.xml', 'xl/worksheets/sheet2.xml', 'xl/styles.xml'):
                    self.assertEqual(copy.read(name), original.read(name))
                self.assertIn(DETAIL, copy.read(WORKBOOK).decode())
                self.assertIn(SUMMARY, copy.read(WORKBOOK).decode())
            with self.assertRaises(FileExistsError):
                append_sheets(source, output, sheets)


class PilotTests(unittest.IsolatedAsyncioTestCase):
    async def test_paired_arms_send_same_masked_message_without_human_labels(self):
        seen = []
        row = PilotRow('test-case', 'Иванов Иван Иванович, спасибо!', {'harassment': 1})

        def provider(request):
            self.assertEqual(request.extensions['timeout'], dict(connect=30, read=30, write=30, pool=30))
            body = json.loads(request.content)
            system, user = (entry['content'] for entry in body['messages'])
            is_icl = 'Тестовый пример ICL' in system
            seen.append((system, user))
            signals = dict(profanity=0, spam=0, negative_intensity=0, politics=0, target=None, needs_context=False,
                           harassment=int(is_icl), evidence=[dict(signal='harassment', source_id='message',
                                                                  quote='<PERSON_1>')] if is_icl else [])
            return httpx.Response(200, json={'choices': [{'finish_reason': 'stop',
                                                         'message': {'content': json.dumps(signals)}}]})

        settings = LLMSettings('deepseek', 'https://provider.test', 'test-model', 'fake-key', 30)
        results, stats = await run_comparison([row], settings, 'Тестовый пример ICL',
                                              transport=httpx.MockTransport(provider))
        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[1][0], seen[0][0] + '\n\nТестовый пример ICL')
        self.assertEqual(seen[0][1], seen[1][1])
        self.assertEqual(json.loads(seen[0][1]), {'message': {'message_id': 'message', 'text': '<PERSON_1>, спасибо!'}})
        self.assertEqual([item.verdict.prompt_version for item in results[row.id]], ['4', '10'])
        self.assertEqual(results[row.id][1].verdict.signals.evidence[0].quote, 'Иванов Иван Иванович')
        report = tables([row], results, stats, {})
        self.assertIn(['harassment', 1, 0, 1, 1, 0, 0, 0, 1, 0], report[SUMMARY])

    async def test_timeout_sources_are_reported_separately_and_not_scored(self):
        row = PilotRow('test-case', 'Обычная реплика', {'harassment': 0})

        async def provider(request):
            system = json.loads(request.content)['messages'][0]['content']
            if 'Тестовый пример ICL' in system:
                await asyncio.Future()  # The gateway deadline cancels the stalled HTTP call.
            raise httpx.ReadTimeout('network detail', request=request)

        settings = LLMSettings('deepseek', 'https://provider.test', 'test-model', 'fake-key', 1)
        results, stats = await run_comparison([row], settings, 'Тестовый пример ICL',
                                              transport=httpx.MockTransport(provider))
        report = tables([row], results, stats, {})
        self.assertEqual(report[DETAIL][1][3:7], ['provider_timeout_httpx', 'provider_timeout_deadline', None, None])
        self.assertIn(['Ответы: provider_timeout_httpx', 1, 0], report[SUMMARY])
        self.assertIn(['Ответы: provider_timeout_deadline', 0, 1], report[SUMMARY])
        self.assertIn(['harassment', 0, *[None] * 8], report[SUMMARY])
        self.assertIn(['Вызовы модели', 1, 1], report[SUMMARY])
        self.assertIn(['Повторы формата', 0, 0], report[SUMMARY])
        for snapshot in stats:
            self.assertEqual(snapshot['provider_failures'], {'provider_timeout': 1})
