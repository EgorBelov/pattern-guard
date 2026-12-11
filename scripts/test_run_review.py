import csv
import unittest
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import httpx

from review_xlsx import write_review
from run_review import Case, SOURCES, collect, select_cases


class ReviewTests(unittest.TestCase):
    def test_selects_balanced_unique_reproducible_cases(self):
        with TemporaryDirectory() as folder:
            data_dir = Path(folder)
            truth = {}
            for source, filename, text_key, binary in SOURCES:
                path = data_dir / source / filename
                path.parent.mkdir()
                first, second = binary or "topic_a", "topic_b"
                with path.open("w", encoding="utf-8", newline="") as handle:
                    writer = csv.writer(handle)
                    writer.writerow((text_key, first) if binary else (text_key, first, second))
                    for i in range(24):
                        text = f"{source}-сообщение-{i}"
                        label = i % 2
                        writer.writerow((text, label) if binary else (text, label, 1 - label))
                        truth[(source, i + 1)] = label
                    writer.writerow(("я" * 4001, 0) if binary else ("я" * 4001, 0, 0))
                    writer.writerow((f"{source}-сообщение-0", 0) if binary else (f"{source}-сообщение-0", 0, 1))
            cases, hashes = select_cases(data_dir, 8, 42)
            self.assertEqual((cases, hashes), select_cases(data_dir, 8, 42))
            self.assertEqual(Counter(case.source for case in cases), {source[0]: 8 for source in SOURCES})
            self.assertEqual(len({case.text for case in cases}), len(cases))
            self.assertTrue(all(case.record <= 24 for case in cases))
            for source in ("spam_classification", "toxic_comments"):
                self.assertEqual(sum(truth[(case.source, case.record)] for case in cases if case.source == source), 4)

    def test_workbook_keeps_blind_input_and_error_distinct_from_zero(self):
        ns = {"x": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
        cases = [Case("CASE-001", "spam_classification", 1, "=1+2"),
                 Case("CASE-002", "toxic_comments", 2, "https://example.test"),
                 Case("CASE-003", "sensitive_topics", 3, "{=1+2}")]
        results = {"CASE-001": {"state": "ok", "http": 200, "verdict": {"signals": {"profanity": 0, "politics": 2}}},
                   "CASE-002": {"state": "invalid_model_output", "http": 502},
                   "CASE-003": {"state": "local_rule", "http": 200,
                                "verdict": {"signals": None, "reason": "local_rule", "recommendation": "review"}}}
        with TemporaryDirectory() as folder:
            path = Path(folder) / "review.xlsx"
            write_review(path, cases, results, seed=42, provider="deepseek", source_hashes={})
            with ZipFile(path) as book:
                self.assertIsNone(book.testzip())
                structure = ET.fromstring(book.read("xl/workbook.xml"))
                sheets = structure.findall("x:sheets/x:sheet", ns)
                self.assertEqual([(s.get("name"), s.get("state")) for s in sheets],
                                 [("Разметка", None), ("Сверка", "hidden"), ("Инструкция", None)])
                human = ET.fromstring(book.read("xl/worksheets/sheet1.xml"))
                compare = ET.fromstring(book.read("xl/worksheets/sheet2.xml"))
                self.assertIsNone(human.find(".//x:hyperlink", ns))
                self.assertIsNone(human.find(".//x:f", ns))
                self.assertTrue(human.findall(".//x:dataValidation", ns))
                self.assertEqual(compare.find(".//x:c[@r='C2']/x:v", ns).text, "0")
                self.assertIsNone(compare.find(".//x:c[@r='C3']/x:v", ns))
                self.assertIn("MATCH($A2,", compare.find(".//x:c[@r='D2']/x:f", ns).text)
                strings = ET.fromstring(book.read("xl/sharedStrings.xml"))
                texts = [el.text for el in strings.findall("x:si/x:t", ns)]
                headings = [texts[int(c.find('x:v', ns).text)] for c in human.findall(".//x:row[@r='1']/x:c", ns)]
                self.assertEqual(headings, ['ID', 'Текст реплики', 'profanity', 'negative_intensity', 'spam',
                                            'harassment', 'politics', 'identity_attack', 'note'])
                self.assertEqual(len(human.findall('.//x:dataValidation', ns)), 6)
                self.assertFalse(any(c.find('x:v', ns) is not None for c in human.findall(".//x:row[@r='2']/x:c", ns)[2:]))
                self.assertEqual(path.stat().st_mode & 0o077, 0)
                self.assertIn("=1+2", texts)
                self.assertIn("politics", texts)
                self.assertIn("Разметчик · politics", texts)
                model_col = next(cell.get("r")[:-1] for cell in compare.findall(".//x:row[@r='1']/x:c", ns)
                                 if texts[int(cell.find("x:v", ns).text)] == "Система · politics")
                self.assertEqual(compare.find(f".//x:c[@r='{model_col}2']/x:v", ns).text, "2")
                self.assertIsNone(compare.find(f".//x:c[@r='{model_col}3']/x:v", ns))
                self.assertIsNone(compare.find(f".//x:c[@r='{model_col}4']/x:v", ns))
                topic_rule = next(rule for rule in human.findall(".//x:dataValidation", ns)
                                  if rule.find("x:formula2", ns) is not None
                                  and rule.find("x:formula2", ns).text == "2")
                self.assertEqual(topic_rule.find("x:formula1", ns).text, "0")
            with self.assertRaises(FileExistsError):
                write_review(path, cases, results, seed=42, provider="deepseek", source_hashes={})


class CollectTests(unittest.IsolatedAsyncioTestCase):
    async def test_collect_keeps_local_review_distinct_from_provider_error(self):
        case = Case("CASE-001", "spam_classification", 1, "Тестовая реплика")
        verdict = {"signals": None, "recommendation": "review", "reason": "local_rule", "model_calls": 0}

        def handler(request):
            if request.url.path == "/v1/stats":
                return httpx.Response(200, json={})
            self.assertEqual(request.url.path, "/v1/classify")
            return httpx.Response(200, json=verdict)

        client = httpx.AsyncClient(base_url="http://127.0.0.1:8000", transport=httpx.MockTransport(handler))
        with patch("run_review.httpx.AsyncClient", return_value=client):
            results = await collect([case], "http://127.0.0.1:8000", "test-key", "deepseek", 1)
        self.assertEqual(results, {case.key: {"http": 200, "state": "local_rule", "verdict": verdict}})
