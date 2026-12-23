import argparse
import asyncio
import json
import re
import tempfile
import unittest
from pathlib import Path
from zipfile import ZipFile

import httpx
from xlsxwriter import Workbook

from contracts.models import ContextMessage, Signals
from icl_workbook import SCORES, WORKBOOK, PilotRow, append_sheets, load_pilot, new_xlsx, result_sheets
from llm.config import LLMSettings
from llm.prompts import load_prompts
from registry import get_registry
from run_icl_review import DETAIL, SUMMARY, archived_prompts, run_comparison, select_small_pilot, tables


FIVE_CLASS = tuple(get_registry().codes) == tuple(SCORES)
FIVE_CLASS_ONLY = unittest.skipUnless(FIVE_CLASS, 'requires the archived five-class registry')


class WorkbookTests(unittest.TestCase):
    def test_new_xlsx_requires_unused_path_and_existing_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'result.XLSX'
            self.assertEqual(new_xlsx(str(path)), path)
            path.touch()
            for invalid in (path, path.with_suffix('.csv'), Path(tmp) / 'absent' / 'result.xlsx'):
                with self.assertRaises(argparse.ArgumentTypeError):
                    new_xlsx(str(invalid))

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


class SeedAndSampleTests(unittest.TestCase):
    @FIVE_CLASS_ONLY
    def test_expanded_examples_use_valid_full_signals_and_literal_quotes(self):
        seed = Path(__file__).with_name('icl-v11.md').read_text(encoding='utf-8')
        pairs = re.findall(r'^- «([^»]+)»\n  → (\{[^\n]+\})$', seed, re.M)
        self.assertEqual(len(pairs), 8)
        supported = set()
        for text, payload in pairs:
            with self.subTest(text=text):
                message = ContextMessage(message_id='message', text=text)
                verdict = Signals.model_validate_json(payload, context={'message': message})
                supported.update(key for key in SCORES if getattr(verdict, key) > 0)
        self.assertEqual(supported, set(SCORES))

    @FIVE_CLASS_ONLY
    def test_politics_examples_validate_and_cover_the_boundary(self):
        seed = Path(__file__).with_name('icl-v13.md').read_text(encoding='utf-8')
        pairs = re.findall(r'^- «([^»]+)»\n  → (\{[^\n]+\})$', seed, re.M)
        self.assertEqual(len(pairs), 4)
        levels = []
        for text, payload in pairs:
            message = ContextMessage(message_id='message', text=text)
            result = Signals.model_validate_json(payload, context={'message': message})
            levels.append(result.politics)
            self.assertTrue(all(getattr(result, field) == 0 for field in SCORES if field != 'politics'))
        self.assertEqual(levels, [0, 1, 1, 2])

    def test_small_pilot_preserves_quotas_and_ignores_invalid_rows(self):
        groups = [
            (1, 2, 0, 0, 6), (2, 3, 0, 0, 6), (0, 3, 0, 0, 4),
            (0, 0, 0, 0, 4), (0, 0, 1, 0, 2), (0, 0, 0, 1, 2),
        ]
        fields = ('harassment', 'negative_intensity', 'spam', 'profanity')
        rows = [PilotRow(f'{group}-{i}', 'Синтетическое сообщение', dict(zip(fields, scores[:4], strict=True)))
                for group, scores in enumerate(groups) for i in range(scores[4] + 1)]
        extra = [PilotRow('excluded', 'Пропуск', rows[0].labels, 'пропуск'),
                 PilotRow('partial', 'Неполная разметка', {'harassment': 1})]
        selected = select_small_pilot(rows + extra)
        self.assertEqual(selected, select_small_pilot(list(reversed(rows))))
        self.assertEqual(len(selected), 24)
        for group, scores in enumerate(groups):
            self.assertEqual(sum(row.id.startswith(f'{group}-') for row in selected), scores[4])
        with self.assertRaisesRegex(ValueError, 'недостаточно строк'):
            select_small_pilot(rows[:5] + extra)


@FIVE_CLASS_ONLY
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
        results, stats = await run_comparison([row], settings, 'Тестовый пример ICL', icl_version='11',
                                              transport=httpx.MockTransport(provider))
        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[1][0], seen[0][0] + '\n\nТестовый пример ICL')
        self.assertEqual(seen[0][1], seen[1][1])
        self.assertEqual(json.loads(seen[0][1]), {'message': {'message_id': 'message', 'text': '<PERSON_1>, спасибо!'}})
        self.assertEqual([item.verdict.prompt_version for item in results[row.id]], ['4', '11'])
        self.assertEqual(results[row.id][1].verdict.signals.evidence[0].quote, 'Иванов Иван Иванович')
        report = tables([row], results, stats, {})
        self.assertIn(['harassment', 1, 0, 1, 1, 0, 0, 0, 1, 0], report[SUMMARY])

    async def test_revised_politics_changes_only_shared_fragment_and_optional_icl(self):
        paths = Path(__file__).parent
        seed = (paths / 'icl-v13.md').read_text(encoding='utf-8').strip()
        row = PilotRow('test-case', 'Синтетическая реплика', {'politics': 0})
        seen = []

        def provider(request):
            body = json.loads(request.content)
            system, user = [m['content'] for m in body.pop('messages')]
            seen.append((system, user, body))
            signals = dict(dict.fromkeys(SCORES, 0), target=None, needs_context=False, evidence=[])
            return httpx.Response(200, json={'choices': [{'finish_reason': 'stop',
                                                          'message': {'content': json.dumps(signals)}}]})

        settings = LLMSettings('deepseek', 'https://provider.test', 'test-model', 'fake-key', 30)
        registry = get_registry()
        original = registry.fragments[registry.codes.index('politics')]
        baseline = archived_prompts(registry, '4').without_context
        active = load_prompts(registry).without_context
        self.assertNotEqual(baseline, active)
        self.assertEqual(baseline.count(original), 1)
        for control, icl in (('14', '15'), ('16', '17')):
            with self.subTest(control=control):
                revised = (paths / f'politics-v{control}.md').read_text(encoding='utf-8').strip()
                seen.clear()
                results, _ = await run_comparison([row], settings, seed, icl_version='13', revised_politics=revised,
                                                  politics_version=control, transport=httpx.MockTransport(provider))
                self.assertEqual(seen[0][0], baseline.replace(original, revised))
                self.assertEqual(seen[1][0], seen[0][0] + '\n\n' + seed)
                self.assertEqual(seen[0][1:], seen[1][1:])
                self.assertEqual([arm.verdict.prompt_version for arm in results[row.id]], [control, icl])
                self.assertEqual(load_prompts().without_context, active)

    async def test_politics_summary_separates_levels_on_complete_labelled_pairs(self):
        rows = [PilotRow('a', 'Синтетическая реплика A', {'politics': 1}),
                PilotRow('b', 'Синтетическая реплика B', {'politics': 1}),
                PilotRow('c', 'Синтетическая реплика C', {})]
        seed = Path(__file__).with_name('icl-v13.md').read_text(encoding='utf-8').strip()

        def provider(request):
            system, user = (entry['content'] for entry in json.loads(request.content)['messages'])
            text = json.loads(user)['message']['text']
            is_icl = system.endswith(seed)
            if is_icl and text == rows[1].text:
                raise httpx.ReadTimeout('mock timeout', request=request)
            grades = dict(profanity=0, negative_intensity=0, spam=0, harassment=0, politics=int(is_icl),
                          target=None, needs_context=False, evidence=[dict(signal='politics', source_id='message',
                                                                         quote='реплика')] if is_icl else [])
            return httpx.Response(200, json={'choices': [{'finish_reason': 'stop',
                                                          'message': {'content': json.dumps(grades)}}]})

        settings = LLMSettings('deepseek', 'https://provider.test', 'test-model', 'fake-key', 30)
        results, stats = await run_comparison(rows, settings, seed, icl_version='13',
                                              transport=httpx.MockTransport(provider))
        self.assertEqual(results['a'][1].verdict.prompt_version, '13')
        report = tables(rows, results, stats, {})[SUMMARY]
        self.assertIn(['politics', 1, 0, 1, 1, 0, 0, 0, 1, 0], report)
        self.assertIn(['1 → 0', 1, 0], report)
        self.assertIn(['1 → 1', 0, 1], report)

    async def test_timeout_sources_are_reported_separately_and_not_scored(self):
        row = PilotRow('test-case', 'Обычная реплика', {'harassment': 0})

        async def provider(request):
            system = json.loads(request.content)['messages'][0]['content']
            if 'Тестовый пример ICL' in system:
                await asyncio.Future()  # The gateway deadline cancels the stalled HTTP call.
            raise httpx.ReadTimeout('network detail', request=request)

        settings = LLMSettings('deepseek', 'https://provider.test', 'test-model', 'fake-key', 1,
                               max_retries=1, retry_delay=0)
        results, stats = await run_comparison([row], settings, 'Тестовый пример ICL',
                                              transport=httpx.MockTransport(provider))
        report = tables([row], results, stats, {})
        self.assertEqual(report[DETAIL][1][3:7], ['provider_timeout_httpx', 'provider_timeout_deadline', None, None])
        self.assertIn(['Ответы: provider_timeout_httpx', 1, 0], report[SUMMARY])
        self.assertIn(['Ответы: provider_timeout_deadline', 0, 1], report[SUMMARY])
        self.assertIn(['harassment', 0, *[None] * 8], report[SUMMARY])
        self.assertIn(['Вызовы модели', 2, 2], report[SUMMARY])
        self.assertIn(['Повторы формата', 0, 0], report[SUMMARY])
        for snapshot in stats:
            self.assertEqual(snapshot['provider_failures'], {'provider_timeout': 2})
