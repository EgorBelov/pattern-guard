import json
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx

from llm.config import LLMSettings
from llm.gateway import Gateway
from moderation.profile import ProfileStore
from storage.postgres import Storage
from test_stats import AUTH, DEFAULT_SIGNALS, response, with_provider
from utils.masking import mask_texts
from worker.runner import process_job


class MaskingTests(unittest.TestCase):
    def test_common_name_forms_and_ordinary_numbers(self):
        cases = {
            "Иванов Иван Иванович, подождите": "<PERSON_1>, подождите",
            "К Анне Сергеевне Кузнецовой": "К <PERSON_1>",
            "К Иванову Ивану Ивановичу": "К <PERSON_1>",
            "Иван Иванович Иванов-Петров": "<PERSON_1>",
            "И.И. Иванов / Сидорова А. Б.": "<PERSON_1> / <PERSON_2>",
            "Открытые Двери Сегодня, скидка 20%, заказ 12345, до 12:30":
                "Открытые Двери Сегодня, скидка 20%, заказ 12345, до 12:30",
            "Иван, дата 12.02.2026; идентификатор 12380001234567":
                "Иван, дата 12.02.2026; идентификатор 12380001234567",
        }
        for original, masked in cases.items():
            with self.subTest(original=original):
                self.assertEqual(mask_texts([original])[0].text, masked)

    def test_aliases_are_local_shared_and_do_not_shadow_user_text(self):
        original = [
            "Иванов Иван Иванович: +7 (000) 123-45-67",
            "Иванов Иван Иванович: 8 000 123‑45‑67",
            "<PERSON_1>, <PHONE_1>, другой номер: 80007654321",
        ]
        masked = mask_texts(original)
        self.assertEqual([item.text for item in masked], [
            "<PERSON_2>: <PHONE_2>",
            "<PERSON_2>: <PHONE_2>",
            "<PERSON_1>, <PHONE_1>, другой номер: <PHONE_3>",
        ])
        self.assertEqual(mask_texts([original[0]])[0].text, "<PERSON_1>: <PHONE_1>")
        self.assertEqual(masked[1].original_quote("<PHONE_2>", original[1], max_length=300), "8 000 123‑45‑67")
        self.assertEqual(masked[2].original_quote("<PHONE_1>", original[2], max_length=300), "<PHONE_1>")

    def test_quote_boundaries_and_original_length(self):
        original = "Иванов" + " " * 310 + "Иван Иванович: звони"
        masked = mask_texts([original])[0]
        self.assertEqual(masked.text, "<PERSON_1>: звони")
        self.assertEqual(masked.original_quote(": звони", original, max_length=300), ": звони")
        for quote in ("PERSON_1", "<PERSON_1>"):
            self.assertIsNone(masked.original_quote(quote, original, max_length=300))


class MaskingGatewayTests(unittest.IsolatedAsyncioTestCase):
    async def test_direct_and_retry_send_only_masked_text_and_restore_evidence(self):
        original = "Иванов Иван Иванович, звони +7 (000) 123-45-67."
        parent = "Сидорова Анна Петровна: 80001234567"
        sent = []

        def handler(request):
            data = json.loads(json.loads(request.content)["messages"][1]["content"])
            sent.append(data)
            return response(json.dumps({
                **DEFAULT_SIGNALS, "spam": 1,
                "evidence": [dict(signal="spam", source_id="message",
                                  quote="PHONE_1" if len(sent) == 1 else "звони  <PHONE_1>")],
            }))

        async with with_provider(handler) as client:
            result = await client.post("/v1/classify", headers=AUTH, json={
                "message_id": "case-1", "text": original,
                "context": [{"message_id": "parent-1", "text": parent}],
            })
        expected = {
            "message": {"message_id": "message", "text": "<PERSON_1>, звони <PHONE_1>."},
            "context": [{"message_id": "context-1", "text": "<PERSON_2>: <PHONE_1>"}],
        }
        self.assertEqual(sent, [expected, expected])
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["model_calls"], 2)
        self.assertEqual(result.json()["signals"]["evidence"], [
            dict(signal="spam", source_id="case-1", quote="звони +7 (000) 123-45-67"),
        ])

    async def test_queue_sends_masked_view_but_keeps_original_name_in_evidence(self):
        name = "Сидорова Анна Петровна"
        original = f"{name}, ты идиот."

        def handler(request):
            data = json.loads(json.loads(request.content)["messages"][1]["content"])
            self.assertEqual(data, {"message": {"message_id": "message", "text": "<PERSON_1>, ты идиот."}})
            return response(json.dumps({
                **DEFAULT_SIGNALS, "harassment": 1,
                "evidence": [dict(signal="harassment", source_id="message", quote="<PERSON_1>, ты идиот")],
            }))

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            gateway = Gateway(LLMSettings("groq", "https://example.test", "test-model", "key", 1), client)
            storage = AsyncMock(spec=Storage)
            await process_job(storage, gateway, ProfileStore(), {
                "id": uuid4(), "attempts": 1, "payload": {"message_id": "job-message", "version": 1, "text": original},
            })
        verdict = storage.finish.await_args.kwargs["verdict"]
        self.assertEqual(verdict.recommendation, "review")
        self.assertEqual(verdict.signals.evidence[0].quote, f"{name}, ты идиот")
        self.assertEqual(verdict.signals.evidence[0].source_id, "job-message")

    async def test_masking_failure_never_falls_back_to_raw_text(self):
        async with with_provider(lambda _: self.fail("unexpected provider call")) as client:
            with patch("llm.gateway.mask_texts", side_effect=ValueError("synthetic private data")):
                result = await client.post("/v1/classify", json={"text": "Пробный текст"}, headers=AUTH)
        self.assertEqual(result.status_code, 502)
        self.assertEqual(result.json()["detail"], "masking_failed")
