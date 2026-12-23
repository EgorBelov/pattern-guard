import json
import os
import unittest
from contextlib import asynccontextmanager
from unittest.mock import patch

import httpx

from main import app, lifespan
from observability.stats import Stats


AUTH = {"Authorization": "Bearer stats-key"}
DEFAULT_SIGNALS = dict(profanity=0, spam=0, harassment=0, target=None, evidence=[], needs_context=False)
PARTIAL = dict(DEFAULT_SIGNALS, negative_intensity=None, politics=None, identity_attack=None)
SIGNALS = dict(profanity=0, negative_intensity=0, spam=0, harassment=0, politics=0, identity_attack=0,
               target=None, evidence=[], needs_context=False)


@asynccontextmanager
async def with_provider(handler, provider="deepseek", **extra):
    transport = httpx.MockTransport(handler)
    provider_client = httpx.AsyncClient(transport=transport)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        with patch.dict(os.environ, {
            "PGUARD_API_KEY": "stats-key", "LLM_PROVIDER": provider,
            "LLM_API_KEY": "fake-provider-key", "PGUARD_CACHE": "off", **extra,
        }, clear=True), patch("main.httpx.AsyncClient", return_value=provider_client):
            async with lifespan(app):
                yield client


def response(content, usage=None):
    payload = {"choices": [{"finish_reason": "stop", "message": {"content": content}}]}
    if usage is not None:
        payload["usage"] = usage
    return httpx.Response(200, json=payload)


class StatsTests(unittest.IsolatedAsyncioTestCase):
    def test_inconsistent_cache_accounting_keeps_usage_but_no_price(self):
        from llm.config import LLMSettings
        from llm.usage import estimate_cost, read_usage

        settings = LLMSettings('gigachat', '', 'test', '', 1, price_input=1, price_output=2)
        usage = read_usage({'usage': {'prompt_tokens': 10, 'completion_tokens': 5,
                                      'prompt_tokens_details': {'cached_tokens': 20}}}, 'gigachat')
        self.assertEqual(usage.cached_prompt_tokens, 20)
        self.assertIsNone(estimate_cost(settings, usage))

    async def test_two_attempts_are_accounted_for_and_logs_do_not_contain_text(self):
        attempts = 0

        def handler(_):
            nonlocal attempts
            attempts += 1
            return response(
                "not json" if attempts == 1 else json.dumps(DEFAULT_SIGNALS),
                dict(prompt_tokens=20, completion_tokens=10, total_tokens=30, prompt_cache_hit_tokens=5),
            )

        async with with_provider(handler, LLM_PRICE_INPUT_PER_1M="1", LLM_PRICE_OUTPUT_PER_1M="10",
                                 LLM_PRICE_CACHED_INPUT_PER_1M="0.5") as client:
            self.assertEqual((await client.get("/v1/stats")).status_code, 401)
            with self.assertLogs("uvicorn.error.pattern_guard.classifier", level="INFO") as logs:
                result = await client.post("/v1/classify", json={"text": "synthetic private sample"}, headers=AUTH)
            stats = (await client.get("/v1/stats", headers=AUTH)).json()
        self.assertEqual(result.status_code, 200, result.text)
        verdict = result.json()
        expected = dict(prompt_tokens=40, completion_tokens=20, total_tokens=60, cached_prompt_tokens=10)
        self.assertEqual(verdict["usage"], expected)
        self.assertEqual(verdict["model_calls"], 2)
        self.assertAlmostEqual(verdict["estimated_cost_usd"], 0.000235)
        economy = stats["economics"]
        self.assertEqual(economy["stages"], {"first": 1, "format_retry": 1})
        self.assertAlmostEqual(economy["cost_per_1000_usd"], 0.235)
        self.assertEqual(economy["models"][0]["known_tokens"], expected)
        self.assertEqual(stats["model_calls"], 2)
        self.assertEqual(stats["format_retries"], 1)
        self.assertEqual(stats["tokens"], expected)
        self.assertEqual(stats["latency_ms"]["count"], 2)
        self.assertEqual(verdict["latency_ms"], 2 * stats["latency_ms"]["mean"])
        self.assertEqual(len(logs.output), 1)
        self.assertIn("calls=2 cache=off", logs.output[0])
        self.assertNotIn("synthetic private sample", logs.output[0])
        self.assertNotIn("fake-provider-key", logs.output[0])

    async def test_partial_retry_usage_is_not_a_total_price(self):
        replies = iter([response("bad format"), response(json.dumps(DEFAULT_SIGNALS), dict(prompt_tokens=5, completion_tokens=2))])
        async with with_provider(lambda _: next(replies), LLM_PRICE_INPUT_PER_1M="1",
                                 LLM_PRICE_OUTPUT_PER_1M="2", LLM_RETRY_DELAY_SECONDS="0") as client:
            verdict = (await client.post("/v1/classify", json={"text": "test"}, headers=AUTH)).json()
        self.assertEqual(verdict["usage"]["prompt_tokens"], 5)
        self.assertEqual(verdict["model_calls"], 2)
        self.assertIsNone(verdict["estimated_cost_usd"])

    async def test_missing_usage_and_missing_prices(self):
        options = [None, dict(prompt_tokens=4, completion_tokens=2, total_tokens=6,
                              prompt_tokens_details={"cached_tokens": 1})]
        for usage in options:
            with self.subTest(usage=usage):
                async with with_provider(lambda _: response(json.dumps(DEFAULT_SIGNALS), usage), "groq") as client:
                    result = await client.post("/v1/classify", json={"text": "sample"}, headers=AUTH)
                verdict = result.json()
                self.assertIsNone(verdict["estimated_cost_usd"])
                if usage is None:
                    self.assertIsNone(verdict["usage"])
                else:
                    self.assertEqual(verdict["usage"]["cached_prompt_tokens"], 1)

    async def test_provider_startup_warns_once_without_secrets(self):
        with self.assertLogs("llm.gateway", level="WARNING") as logs:
            async with with_provider(lambda _: self.fail("unexpected HTTP")):
                pass
        self.assertEqual(len(logs.output), 1)
        self.assertIn("provider=deepseek", logs.output[0])
        self.assertNotIn("fake-provider-key", logs.output[0])

    async def test_provider_errors_are_retried_and_counted(self):
        async with with_provider(lambda _: httpx.Response(429), LLM_RETRY_DELAY_SECONDS="0") as client:
            result = await client.post("/v1/classify", json={"text": "sample"}, headers=AUTH)
            stats = (await client.get("/v1/stats", headers=AUTH)).json()
        self.assertEqual(result.status_code, 503)
        self.assertEqual(stats["model_calls"], 3)
        self.assertEqual(stats["provider_failures"], {"provider_http_429": 3})
        self.assertIsNone(stats["economics"]["estimated_cost_usd"])
        self.assertEqual(stats["economics"]["unpriced_calls"], 3)

    def test_latency_window_uses_only_last_1000_calls(self):
        stats = Stats()
        for latency in range(1001):
            stats.record_call(latency, None)
        snapshot = stats.snapshot()
        self.assertEqual(snapshot["model_calls"], 1001)
        self.assertEqual(snapshot["latency_ms"], dict(count=1000, mean=500.5, p50=500, p95=950))


class EconomicsTests(unittest.IsolatedAsyncioTestCase):
    async def test_partial_cache_usage_and_cached_classification(self):
        replies = iter([
            response("bad format", dict(prompt_tokens=20, completion_tokens=5, prompt_cache_hit_tokens=10)),
            response(json.dumps(DEFAULT_SIGNALS), dict(prompt_tokens=20, completion_tokens=5)),
        ])
        async with with_provider(
            lambda _: next(replies), LLM_PRICE_INPUT_PER_1M="1", LLM_PRICE_OUTPUT_PER_1M="2",
            LLM_PRICE_CACHED_INPUT_PER_1M="0.5", PGUARD_CACHE="memory",
        ) as client:
            first = await client.post("/v1/classify", json={"text": "test"}, headers=AUTH)
            cached = await client.post("/v1/classify", json={"text": "test"}, headers=AUTH)
            stats = (await client.get("/v1/stats", headers=AUTH)).json()
        self.assertTrue(cached.json()["cache_hit"])
        econ = stats["economics"]
        self.assertAlmostEqual(first.json()["estimated_cost_usd"], 0.000055)
        self.assertAlmostEqual(econ["estimated_cost_usd"], 0.000055)
        self.assertAlmostEqual(econ["by_stage"]["format_retry"]["estimated_cost_usd"], 0.000030)
        self.assertEqual(econ["classifications"], 2)
        self.assertEqual(econ["calls"], 2)
        self.assertAlmostEqual(econ["cost_per_1000_usd"], 0.0275)
