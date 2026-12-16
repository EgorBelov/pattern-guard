import json
import os
import unittest
from unittest.mock import patch

import httpx

from llm.config import LLMSettings
from test_stats import AUTH, SIGNALS, response, with_provider


class CloudTests(unittest.IsolatedAsyncioTestCase):
    def test_provider_specific_model_and_key(self):
        env = {"LLM_PROVIDER": "gigachat", "GIGACHAT_API_KEY": "cloud-test", "LLM_API_KEY": "other",
               "LLM_MODEL": "deepseek-flash", "GIGACHAT_MODEL": "cloud-model"}
        with patch.dict(os.environ, env, clear=True):
            settings = LLMSettings.from_env()
            self.assertEqual((settings.model, settings.key), ("cloud-model", "cloud-test"))
            self.assertEqual(LLMSettings.from_env(model_override="cli").model, "cli")
            os.environ["GIGACHAT_MODEL"] = ""
            self.assertEqual(LLMSettings.from_env().model, "GigaChat/GigaChat-4-708B-A41")
            os.environ["LLM_PROVIDER"] = "deepseek"
            settings = LLMSettings.from_env()
            self.assertEqual((settings.model, settings.key), ("deepseek-flash", "other"))
            os.environ["LLM_PROVIDER"] = "gigachat"
            del os.environ["GIGACHAT_MODEL"]
            os.environ["LLM_MODEL"] = "legacy-cloud-model"
            self.assertEqual(LLMSettings.from_env().model, "legacy-cloud-model")

    def test_requires_separate_key(self):
        with patch.dict(os.environ, {"LLM_PROVIDER": "gigachat", "LLM_API_KEY": "other"}, clear=True):
            with self.assertRaisesRegex(ValueError, "GIGACHAT_API_KEY"):
                LLMSettings.from_env()

    async def test_gigachat(self):
        def handler(request):
            self.assertEqual(str(request.url), "https://foundation-models.api.cloud.ru/v1/chat/completions")
            self.assertEqual(request.headers["Authorization"], "Bearer cloud-test")
            body = json.loads(request.content)
            body.pop("messages")
            self.assertEqual(body, dict(model="GigaChat/GigaChat-4-708B-A41", max_tokens=2500,
                                        temperature=0.5, top_p=0.95, provider={"sort": "price"},
                                        presence_penalty=0))
            return response(json.dumps(SIGNALS))

        async with with_provider(handler, "gigachat", GIGACHAT_API_KEY="cloud-test") as client:
            result = await client.post("/v1/classify", headers=AUTH, json={"text": "test"})
            self.assertEqual(result.json()["provider"], "gigachat")

    async def test_filtered_completion_never_allows(self):
        for reason in ("content_filter", "response_filter", "length"):
            with self.subTest(reason=reason):
                calls = 0

                def handler(request):
                    nonlocal calls
                    calls += 1
                    # Even a complete, schema-valid body cannot override the finish reason.
                    return httpx.Response(200, json={"choices": [{"finish_reason": reason,
                        "message": {"content": json.dumps(SIGNALS)}}]})

                async with with_provider(handler, "gigachat", GIGACHAT_API_KEY="cloud-test") as client:
                    result = await client.post("/v1/classify", headers=AUTH, json={"text": "test"})
                self.assertEqual(result.status_code, 502, "filtered completion accepted")
                self.assertEqual(result.json()["detail"], "invalid_model_output")
                self.assertEqual(calls, 2)
