import ast
import unittest
from pathlib import Path
from unittest.mock import AsyncMock
from types import SimpleNamespace
from uuid import uuid4

from contracts.jobs import JobWait
from contracts.models import JobBatch, MissingJob
from services.jobs import batch_results
from storage.analytics import usage_totals


class ServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_batch_and_wait_keep_input_order_and_gaps(self):
        state = SimpleNamespace(tenant_id="t", integration_id="i")
        first, missing, last = uuid4(), uuid4(), uuid4()
        ids = [first, missing, last]
        rows = {last: "third", first: "first"}
        storage = AsyncMock()
        storage.results.return_value = storage.wait_results.return_value = rows
        for batch in (JobBatch(job_ids=ids), JobWait(job_ids=ids, timeout_seconds=2)):
            result = await batch_results(storage, state, batch)
            self.assertEqual(result, ["first", MissingJob(job_id=missing), "third"])
        storage.results.assert_awaited_once_with("t", "i", ids)
        storage.wait_results.assert_awaited_once_with("t", "i", ids, 2)

    def test_partial_price_is_never_reported_as_total(self):
        rows = [dict(calls=2, unpriced_calls=1, known_cost_usd=0.25)]
        self.assertIsNone(usage_totals(rows)["estimated_cost_usd"])
        self.assertEqual(usage_totals(rows)["known_cost_usd"], 0.25)
        self.assertEqual(usage_totals([])["estimated_cost_usd"], 0)

    def test_routers_do_not_execute_database_queries(self):
        for path in (Path(__file__).resolve().parents[1] / "src/api/routers").glob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Attribute):
                    self.assertNotIn(node.attr, {"execute", "executemany", "pool"}, path.name)

    def test_endpoints_delegate_branching_to_services(self):
        routers = Path(__file__).resolve().parents[1] / "src/api/routers"
        for path in routers.glob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for handler in tree.body:
                if not isinstance(handler, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                if not handler.decorator_list:
                    continue
                with self.subTest(path=path.name, endpoint=handler.name):
                    for node in ast.walk(handler):
                        self.assertNotIsInstance(node, (ast.If, ast.Match, ast.For, ast.While, ast.Try))
