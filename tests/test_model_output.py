import json
import os
import unittest
from unittest.mock import patch

import httpx

from contracts.quotes import locate_quote
from llm.config import LLMSettings
from test_stats import AUTH, DEFAULT_SIGNALS, response, with_provider


def annotated(quote, source="message"):
    return json.dumps({**DEFAULT_SIGNALS, "spam": 1, "evidence": [dict(signal="spam", source_id=source, quote=quote)]})


class ModelOutputTests(unittest.IsolatedAsyncioTestCase):
    async def test_invalid_completions_are_counted_and_retried(self):
        cases = [
            ("bad_response_shape", lambda: httpx.Response(200, json={})),
            ("bad_response_shape", lambda: httpx.Response(200, json={"choices": [{"message": {}}]})),
            ("incomplete_completion", lambda: response(None)),
            ("incomplete_completion", lambda: httpx.Response(200, json={"choices": [
                {"finish_reason": "length", "message": {"content": "{}"}},
            ]})),
            ("malformed_json", lambda: response("{")),
            ("schema_violation", lambda: response("{}")),
            ("quote_mismatch", lambda: response(annotated("Ёлка", "context-1"))),
            ("quote_mismatch", lambda: response(annotated("елка"))),
            ("quote_mismatch", lambda: response(annotated("выдумка"))),
            ("quote_mismatch", lambda: response(annotated("а б"))),
            ("quote_mismatch", lambda: response(annotated("​"))),
        ]
        for reason, completion in cases:
            with self.subTest(reason=reason):
                async with with_provider(lambda _: completion(), LLM_RETRY_DELAY_SECONDS='0') as client:
                    with self.assertLogs("llm.gateway", level="WARNING") as logs:
                        invalid = await client.post("/v1/classify", headers=AUTH, json={
                            "message_id": "message", "text": "Ёлка а" + " " * 300 + "б",
                            "context": [{"message_id": "parent", "text": "Ёлка"}],
                        })
                    stats = (await client.get("/v1/stats", headers=AUTH)).json()
                self.assertEqual(invalid.status_code, 502)
                self.assertEqual(invalid.json()["detail"], "invalid_model_output")
                self.assertEqual(stats["invalid_output"], {reason: 3})
                self.assertEqual(stats["format_retries"], 2)
                self.assertIn(f"reason={reason}", logs.output[0])
                self.assertEqual(sum("attempt=2" in line for line in logs.output), 2)
                self.assertNotIn("Ёлка", "".join(logs.output))

    async def test_normalized_evidence_returns_the_original_text(self):
        text = "Старая Ёл​ка\xa0 \t\nна  месте"
        async with with_provider(lambda _: response(annotated("Елка на месте"))) as client:
            result = await client.post("/v1/classify", headers=AUTH, json={"text": text, "message_id": "message"})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["signals"]["evidence"][0]["quote"], text.removeprefix("Старая "))
        self.assertEqual(locate_quote("Елка", "Ёлка или Елка"), "Елка")
        self.assertEqual(locate_quote("а" + " " * 350 + "б", "а б"), "а б")

    async def test_groq_strict_schema_and_limit_are_sent(self):
        def handler(request):
            body = json.loads(request.content)
            self.assertEqual(body["max_tokens"], 512)
            fmt = body["response_format"]
            self.assertEqual(fmt["type"], "json_schema")
            self.assertTrue(fmt["json_schema"]["strict"])
            schema = fmt["json_schema"]["schema"]
            for obj in (schema, schema["$defs"]["RefinementEvidence"]):
                self.assertFalse(obj["additionalProperties"])
                self.assertCountEqual(obj["required"], obj["properties"])
            self.assertEqual(set(schema["properties"]), set(DEFAULT_SIGNALS))
            self.assertNotIn("politics", schema["$defs"]["RefinementEvidence"]["properties"]["signal"]["enum"])
            return response(json.dumps(DEFAULT_SIGNALS))

        async with with_provider(handler, "groq", LLM_STRUCTURED_OUTPUT="json_schema", LLM_MAX_TOKENS="512") as client:
            result = await client.post("/v1/classify", headers=AUTH, json={"text": "sample"})
        self.assertEqual(result.status_code, 200, result.text)

    def test_invalid_output_options_fail_on_startup(self):
        cases = [("LLM_STRUCTURED_OUTPUT", "json_schema"), ("LLM_STRUCTURED_OUTPUT", "other"),
                 ("LLM_MAX_TOKENS", "0"), ("LLM_MAX_TOKENS", "1.5"),
                 ("LLM_PRICE_INPUT_PER_1M", "-1"), ("LLM_PRICE_OUTPUT_PER_1M", "inf")]
        for name, value in cases:
            with self.subTest(name=name), patch.dict(os.environ, {
                "LLM_PROVIDER": "deepseek", "LLM_API_KEY": "fake", name: value,
            }, clear=True), self.assertRaisesRegex(ValueError, name):
                LLMSettings.from_env()
