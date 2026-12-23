import json
import os
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx

from contracts.models import ClassifyRequest, MessageWithContext
from llm.config import LLMSettings
from llm.gateway import Gateway, ProviderFailure
from moderation.classifier import classify_message
from moderation.profile import Profile, ProfileStore, effective_actions
from storage.postgres import Storage
from test_stats import AUTH, DEFAULT_SIGNALS, SIGNALS, response, with_provider
from worker.runner import process_job


class RetrySettingsTests(unittest.TestCase):
    def test_env_defaults_and_overrides(self):
        base = {"LLM_PROVIDER": "deepseek", "LLM_API_KEY": "test"}
        with patch.dict(os.environ, base, clear=True):
            settings = LLMSettings.from_env()
        self.assertEqual((settings.max_retries, settings.retry_delay), (2, 1.0))
        with patch.dict(os.environ, {**base, "LLM_MAX_RETRIES": "4",
                                     "LLM_RETRY_DELAY_SECONDS": "0.25"}, clear=True):
            settings = LLMSettings.from_env()
        self.assertEqual((settings.max_retries, settings.retry_delay), (4, 0.25))

    def test_gigachat_timeouts_and_delay(self):
        env = {"LLM_PROVIDER": "gigachat", "GIGACHAT_API_KEY": "test", "LLM_TIMEOUT_SECONDS": "90"}
        with patch.dict(os.environ, env, clear=True):
            settings = LLMSettings.from_env()
            self.assertEqual((settings.connect_timeout, settings.timeout, settings.retry_delay), (10, 90, 3))
            self.assertEqual(settings.message_lease_seconds, 6 * 103 + 10)
            os.environ["LLM_CONNECT_TIMEOUT_SECONDS"] = "4"
            self.assertEqual(LLMSettings.from_env().connect_timeout, 4)

    def test_invalid_retry_values_are_rejected(self):
        for name, value in (("LLM_CONNECT_TIMEOUT_SECONDS", "0"), ("LLM_CONNECT_TIMEOUT_SECONDS", "121"),
                            ("LLM_MAX_RETRIES", "-1"), ("LLM_MAX_RETRIES", "11"),
                            ("LLM_MAX_RETRIES", "x"), ("LLM_RETRY_DELAY_SECONDS", "-0.1"),
                            ("LLM_RETRY_DELAY_SECONDS", "301"), ("LLM_RETRY_DELAY_SECONDS", "x")):
            with self.subTest(name=name, value=value), patch.dict(os.environ, {
                "LLM_PROVIDER": "deepseek", "LLM_API_KEY": "test", name: value,
            }, clear=True), self.assertRaisesRegex(ValueError, name):
                LLMSettings.from_env()

    def test_known_usage_survives_missing_refinement_usage(self):
        from contracts.models import Usage
        from llm.usage import CallMetrics, combine_metrics
        known = Usage(prompt_tokens=100, completion_tokens=20)
        total = combine_metrics([CallMetrics(known, 11), CallMetrics(None, 5)])
        self.assertEqual(total.usage, known)
        self.assertEqual((total.calls, total.latency_ms), (2, 16))

    def test_lease_covers_model_retries(self):
        settings = LLMSettings("deepseek", "https://example.test", "test", "key", 10,
                               max_retries=2, retry_delay=1.0)
        self.assertEqual(settings.max_calls_per_message, 6)
        self.assertEqual(settings.message_lease_seconds, 76.0)


class RetryGatewayTests(unittest.IsolatedAsyncioTestCase):
    async def test_gigachat_connection_and_response_timeouts(self):
        for failure, code in [(httpx.ConnectTimeout, 'provider_connect_timeout'),
                              (httpx.ReadTimeout, 'provider_timeout')]:
            def handler(request):
                timeout = request.extensions['timeout']
                self.assertEqual((timeout['connect'], timeout['read']), (10, 90))
                raise failure('private network detail')

            async with with_provider(handler, 'gigachat', GIGACHAT_API_KEY='test', LLM_TIMEOUT_SECONDS='90',
                                     LLM_MAX_RETRIES='1') as client:
                with patch('llm.gateway.asyncio.sleep', new=AsyncMock()) as sleep:
                    result = await client.post('/v1/classify', headers=AUTH, json={'text': 'test'})
                self.assertEqual(result.status_code, 504)
                self.assertEqual(result.json()['error']['code'], code)
                sleep.assert_awaited_once_with(3.0)

    async def test_provider_error_retries_with_configured_delay(self):
        calls = []

        def handler(_):
            calls.append(1)
            if len(calls) == 1:
                return httpx.Response(503)
            return response(json.dumps(SIGNALS), dict(prompt_tokens=2, completion_tokens=3, total_tokens=5))

        settings = LLMSettings("deepseek", "https://example.test", "test", "key", 1,
                               max_retries=2, retry_delay=0.5)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            gateway = Gateway(settings, client)
            with patch("llm.gateway.asyncio.sleep", new=AsyncMock()) as sleep:
                result = await gateway.classify(ClassifyRequest(text="Example"))
        self.assertEqual(len(calls), 2)
        self.assertEqual(result.calls, 2)
        self.assertEqual(gateway.stats.model_calls, 2)
        sleep.assert_awaited_once_with(0.5)
        self.assertEqual(result.usage.total_tokens, 5)

    async def test_invalid_output_retries_with_format_prompt_and_metrics(self):
        prompts = []

        def handler(request):
            prompts.append(json.loads(request.content)["messages"][0]["content"])
            if len(prompts) == 1:
                return response("{")
            return response(json.dumps(SIGNALS))

        settings = LLMSettings("deepseek", "https://example.test", "test", "key", 1,
                               max_retries=1, retry_delay=0)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            gateway = Gateway(settings, client)
            result = await gateway.classify(ClassifyRequest(text="Example"))
        self.assertEqual(len(prompts), 2)
        self.assertEqual(prompts[1], gateway.prompts.for_request(False, retry_format=True))
        self.assertEqual((result.calls, gateway.stats.format_retries), (2, 1))
        self.assertEqual(gateway.stats.invalid_output["malformed_json"], 1)

    async def test_action_profile_retries_provider_error_and_keeps_action(self):
        calls = []
        signals = {
            **DEFAULT_SIGNALS, "profanity": 1, "uncertain_signals": [],
            "evidence": [{"signal": "profanity", "source_id": "message", "quote": "мат"}],
        }

        def handler(_):
            calls.append(1)
            if len(calls) == 1:
                return httpx.Response(503)
            return response(json.dumps(signals))

        actions = effective_actions(ProfileStore().resolve("default").profile)
        actions["profanity"] = ["delete"]
        profiles = ProfileStore({"edited": Profile.model_validate({"actions": actions})})
        settings = LLMSettings("deepseek", "https://example.test", "test", "key", 1,
                               max_retries=1, retry_delay=0)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            gateway = Gateway(settings, client)
            verdict = await classify_message(
                gateway, MessageWithContext(message_id="m1", text="мат", profile_id="edited"), profiles,
            )
        self.assertEqual(len(calls), 2)
        self.assertEqual((verdict.action, verdict.confidence, verdict.model_calls), ("delete", "certain", 2))
        self.assertIsNone(verdict.refinement)

    async def test_normal_worker_marks_exhausted_provider_failure_failed_without_requeue(self):
        calls = []

        def handler(_):
            calls.append(1)
            return httpx.Response(503)

        settings = LLMSettings("deepseek", "https://example.test", "test", "key", 1,
                               max_retries=1, retry_delay=0)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            storage = AsyncMock(spec=Storage)
            job_id = uuid4()
            await process_job(storage, Gateway(settings, client), ProfileStore(), {
                "id": job_id, "attempts": 1,
                "payload": {"message_id": "m1", "version": 1, "text": "Example"},
            })
        self.assertEqual(len(calls), 2)
        storage.finish.assert_awaited_once_with(job_id, 1, "failed", error="provider_http_503")

    async def test_zero_retries_disables_retry(self):
        calls = []

        def handler(_):
            calls.append(1)
            return httpx.Response(503)

        settings = LLMSettings("deepseek", "https://example.test", "test", "key", 1,
                               max_retries=0, retry_delay=0)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            gateway = Gateway(settings, client)
            with self.assertRaises(ProviderFailure):
                await gateway.classify(ClassifyRequest(text="Example"))
        self.assertEqual(len(calls), 1)


class RetryFilterTests(unittest.IsolatedAsyncioTestCase):
    async def test_filtered_completion_is_retried(self):
        calls = []

        def handler(_):
            calls.append(1)
            if len(calls) == 1:
                return httpx.Response(200, json={"choices": [{"finish_reason": "content_filter"}]})
            return response(json.dumps(SIGNALS))

        settings = LLMSettings("gigachat", "https://example.test", "test", "key", 1,
                               max_retries=1, retry_delay=0)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            gateway = Gateway(settings, client)
            result = await gateway.classify(ClassifyRequest(text="Example"))
        self.assertEqual(len(calls), 2)
        self.assertEqual((result.calls, gateway.stats.invalid_output["content_filter"]), (2, 1))
