import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from xlsxwriter import Workbook

from evaluation.dataset import Example, load_dataset
from evaluation.metrics import Scores
from evaluation.runner import compare, run, score_saved
from llm.config import LLMSettings
from test_stats import SIGNALS, response


FIXTURE = Path(__file__).parent / "fixtures" / "evaluation.jsonl"


class EvaluationTests(unittest.IsolatedAsyncioTestCase):
    def test_denominators_and_null_labels(self):
        report = score_saved(*load_dataset(FIXTURE))
        spam = report["signals"]["spam"]
        self.assertEqual(spam["matrix"], [[1, 1], [1, 1]])
        for key in ("precision", "recall", "f1", "exact_accuracy", "mae"):
            self.assertEqual(spam[key], 0.5)
        self.assertEqual(report["review_rate"], 0.5)
        self.assertEqual(report["signals"]["harassment"]["labelled"], 2)
        self.assertIsNone(report["signals"]["harassment"]["recall"])
        self.assertIsNone(report["signals"]["politics"]["coverage"])

    def test_ordinal_scores(self):
        metric = Scores(3)
        for label, prediction in [(1, 3), (3, 1), (2, None), (None, 2)]:
            metric.add(label, prediction)
        values = metric.report()
        self.assertEqual(values["mae"], 2)
        self.assertEqual(values["coverage"], 2 / 3)
        self.assertEqual(values["f1"], 1)
        self.assertEqual(values["exact_accuracy"], 0)
        self.assertEqual(values["quadratic_kappa"], -1)

    def test_invalid_inputs_do_not_echo_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "input.jsonl"
            row = dict(message_id="m", text="private", labels={"spam": 1})
            for bad in [{"spam": True}, {"other": 1}, {"spam": 2}, {"spam": "1"}, {"spam": None}]:
                path.write_text(json.dumps({**row, "labels": bad}))
                with self.assertRaises(ValueError) as error:
                    load_dataset(path)
                self.assertNotIn("private", str(error.exception))
            path.write_text((json.dumps(row) + "\n") * 2)
            with self.assertRaises(ValueError):
                load_dataset(path)

    def test_pilot_workbook_joins_by_id_and_excludes_changed_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "review.xlsx"
            with Workbook(path) as book:
                manual = book.add_worksheet("Разметка")
                compare_sheet = book.add_worksheet("Сверка")
                manual.write_row(0, 0, ["ID", "Текст реплики", "spam"])
                manual.write_row(1, 0, ["case1", "первая", 1])
                manual.write_row(2, 0, ["case2", "вторая", 0])
                manual.write_row(3, 0, ["case3", "третья", 0])
                compare_sheet.write_row(0, 0, ["ID", "Текст реплики", "Система · spam"])
                compare_sheet.write_row(1, 0, ["case2", "изменена", 1])
                compare_sheet.write_row(2, 0, ["case3", "третья"])
                compare_sheet.write_formula(2, 2, "=0", None, 0)
                compare_sheet.write_row(3, 0, ["case1", "первая", 1])
            report = score_saved(*load_dataset(path))
            self.assertEqual(report["excluded"], 1)
            self.assertEqual(report["signals"]["spam"]["tp"], 1)
            self.assertEqual(report["signals"]["spam"]["coverage"], 0.5)

    def test_comparison_rejects_mismatched_labels_and_incomplete_pairs(self):
        rows, _ = load_dataset(FIXTURE)
        saved = score_saved(rows, 0)
        rows[0].prediction["spam"] = 1
        new = score_saved(rows[::-1], 0)
        self.assertAlmostEqual(compare(saved, new)["delta"]["spam"]["precision"], 1/3 - 0.5)
        rows[0].prediction.clear()
        partial = compare(saved, score_saved(rows, 0))["delta"]["spam"]
        self.assertIsNone(partial["precision"])
        self.assertEqual(partial["coverage"], -0.25)
        rows[0].labels["spam"] = 1
        with self.assertRaises(ValueError):
            compare(saved, score_saved(rows, 0))

    def test_cli_defaults_to_mock_even_if_provider_configured(self):
        env = {**os.environ, "LLM_PROVIDER": "deepseek", "LLM_API_KEY": ""}
        result = subprocess.run([sys.executable, "-m", "evaluation", "run", "--dataset", str(FIXTURE)],
                                env=env, check=True, text=True, capture_output=True)
        report = json.loads(result.stdout)
        self.assertEqual(report["config"]["provider"], "mock")
        self.assertEqual(report["stats"]["model_calls"], 0)
        self.assertEqual(report["signals"]["spam"]["fn"], 2)

    async def test_real_pipeline_does_not_send_labels_or_report_text(self):
        sent = []

        def handler(request):
            sent.append(json.loads(json.loads(request.content)["messages"][1]["content"]))
            if len(sent) == 1:
                return response(json.dumps(SIGNALS), {"prompt_tokens": 10, "completion_tokens": 4})
            return httpx.Response(503)

        settings = LLMSettings("deepseek", "https://provider.test", "model", "secret", 1,
                               max_retries=2, retry_delay=0)
        rows = [Example(message_id=str(i), text="private", labels={"spam": 1},
                        context=[{"message_id": "p", "text": "parent"}]) for i in range(2)]
        with patch.dict(os.environ, PGUARD_PROFILES_DIR=""):
            result = await run(rows, 0, settings, without_context=True, transport=httpx.MockTransport(handler))
        self.assertEqual(sent[0], {"message": {"message_id": "message", "text": "private"}})
        self.assertEqual(result["errors"], {"provider_http_503": 1})
        self.assertEqual(result["signals"]["spam"]["coverage"], 0.5)
        self.assertEqual(result["stats"]["economics"]["unpriced_calls"], 4)
        self.assertNotIn("private", json.dumps(result))
        self.assertNotIn("secret", json.dumps(result))
