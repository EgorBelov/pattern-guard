import json
import os
import unittest
from unittest.mock import patch

from llm.config import LLMSettings
from test_stats import AUTH, SIGNALS, response, with_provider


class CloudTests(unittest.IsolatedAsyncioTestCase):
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
