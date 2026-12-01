import json
import os
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx

from contracts.models import MessageVersion
from llm.config import LLMSettings
from llm.gateway import Gateway
from llm.prompts import PROMPT_VERSION
from storage.postgres import Storage
from worker.runner import process_job


MESSAGE = MessageVersion(
    message_id="comment-1",
    version=1,
    text="Это ужасный редактор.",
    author_ref="internal-author",
    context=[{"message_id": "parent", "text": "Я правда ужасный?"}],
)
PROMPTS_DIR = Path(__file__).resolve().parents[1] / "src" / "llm" / "prompts" / f"v{PROMPT_VERSION}"
SIGNALS = {
    "profanity": 0,
    "negative_intensity": 2,
    "spam": 0,
    "harassment": 0,
    "target": "product_or_situation",
    "evidence": [{"signal": "negative_intensity", "source_id": "comment-1", "quote": "ужасный"}],
    "needs_context": False,
}


def completion(signals):
    return httpx.Response(
        200, json={"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(signals)}}]},
    )


class GatewayTests(unittest.IsolatedAsyncioTestCase):
    async def test_openai_protocol_for_both_providers(self):
        variants = [
            ("deepseek", "https://api.deepseek.com", "deepseek-flash"),
            ("groq", "https://api.groq.com/openai/v1", "openai/gpt-oss-20b"),
        ]
        for provider, base_url, model in variants:
            with self.subTest(provider=provider):
                settings = LLMSettings(provider, base_url, model, "test-key", 1)

                def handler(request):
                    self.assertEqual(str(request.url), f"{base_url}/chat/completions")
                    self.assertEqual(request.headers["Authorization"], "Bearer test-key")
                    body = json.loads(request.content)
                    self.assertEqual(body["model"], model)
                    self.assertEqual(body["response_format"], {"type": "json_object"})
                    self.assertNotIn("temperature", body)
                    self.assertNotIn("top_p", body)
                    if provider == "deepseek":
                        self.assertEqual(body["thinking"], {"type": "disabled"})
                    else:
                        self.assertEqual(body["reasoning_effort"], "low")
                    system = (PROMPTS_DIR / "system.md").read_text(encoding="utf-8")
                    self.assertEqual(body["messages"][0]["content"], system)
                    data = json.loads(body["messages"][1]["content"])
                    self.assertNotIn("internal-author", json.dumps(data))
                    self.assertEqual(data["message"]["text"], MESSAGE.text)
                    return completion(SIGNALS)

                async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                    gateway = Gateway(settings, client)
                    storage = AsyncMock(spec=Storage)
                    await process_job(storage, gateway, {
                        "id": uuid4(), "attempts": 1, "payload": MESSAGE.model_dump(),
                    })
                self.assertEqual(storage.finish.await_args.kwargs["verdict"].recommendation, "allow")

    async def test_configured_sampling_options_reach_both_providers(self):
        for provider, effort in (("deepseek", "max"), ("groq", "medium")):
            with self.subTest(provider=provider):
                with patch.dict(os.environ, {
                    "LLM_PROVIDER": provider,
                    "LLM_API_KEY": "test-key",
                    "LLM_REASONING_EFFORT": effort,
                    "LLM_TEMPERATURE": "0",
                    "LLM_TOP_P": "0.95",
                }, clear=True):
                    settings = LLMSettings.from_env()

                def handler(request):
                    body = json.loads(request.content)
                    self.assertEqual(body["reasoning_effort"], effort)
                    self.assertEqual(body["temperature"], 0)
                    self.assertEqual(body["top_p"], 0.95)
                    self.assertNotIn("thinking", body)
                    self.assertNotIn("max_tokens", body)
                    self.assertNotIn("max_completion_tokens", body)
                    return completion(SIGNALS)

                async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                    await Gateway(settings, client).classify(MESSAGE)

    def test_invalid_sampling_options_are_rejected_at_startup(self):
        cases = [
            ("groq", "LLM_TEMPERATURE", "nan"),
            ("deepseek", "LLM_TOP_P", "0"),
            ("groq", "LLM_REASONING_EFFORT", "none"),
        ]
        for provider, name, value in cases:
            with self.subTest(name=name), patch.dict(os.environ, {
                "LLM_PROVIDER": provider, "LLM_API_KEY": "test-key", name: value,
            }, clear=True):
                with self.assertRaisesRegex(ValueError, name):
                    LLMSettings.from_env()

    async def test_citation_from_parent_triggers_one_retry_and_review(self):
        prompts = []

        def handler(request):
            prompts.append(json.loads(request.content)["messages"][0]["content"])
            data = {**SIGNALS, "evidence": [{**SIGNALS["evidence"][0], "source_id": "parent"}]}
            return completion(data)

        settings = LLMSettings("deepseek", "https://api.deepseek.com", "test-model", "test-key", 1)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            storage = AsyncMock(spec=Storage)
            job_id = uuid4()
            await process_job(storage, Gateway(settings, client), {
                "id": job_id, "attempts": 1, "payload": MESSAGE.model_dump(),
            })
        retry = (PROMPTS_DIR / "format-retry.md").read_text(encoding="utf-8").rstrip("\n")
        self.assertEqual(len(prompts), 2)
        self.assertEqual(prompts[1], f"{prompts[0]}\n{retry}")
        storage.finish.assert_awaited_once_with(job_id, 1, "needs_review", error="invalid_model_output")

    async def test_rate_limit_releases_job_until_retry_after(self):
        def handler(request):
            return httpx.Response(429, headers={"Retry-After": "30"})

        settings = LLMSettings("groq", "https://api.groq.com/openai/v1", "test-model", "test-key", 1)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            storage = AsyncMock(spec=Storage)
            job_id = uuid4()
            await process_job(storage, Gateway(settings, client), {
                "id": job_id, "attempts": 1, "payload": MESSAGE.model_dump(),
            })
        storage.finish.assert_awaited_once_with(
            job_id, 1, "queued", error="provider_http_429", retry_delay=30,
        )
