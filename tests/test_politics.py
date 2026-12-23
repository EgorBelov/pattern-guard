import json
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from pydantic import ValidationError

from contracts.models import Signals
from llm.prompts import load_prompts
from main import app
from moderation.profile import Profile, ProfileStore
from storage.postgres import Storage
from test_stats import AUTH, DEFAULT_SIGNALS, SIGNALS, response, with_provider
from worker.runner import process_job


PASSING = "После обсуждения выборов мы пошли обедать."
MAIN = "Городской совет голосует за новый бюджет."


def annotated(level, quote, source_id="message"):
    return {**SIGNALS, "politics": level,
            "evidence": [{"signal": "politics", "source_id": source_id, "quote": quote}]}


class PoliticsTests(unittest.IsolatedAsyncioTestCase):
    def test_politics_requires_an_integer_and_evidence_at_both_positive_levels(self):
        missing_score = {key: value for key, value in SIGNALS.items() if key != "politics"}
        for invalid in [missing_score, annotated(0, MAIN), *(
            {**SIGNALS, "politics": value} for value in (1, 2, -1, 3, 1.0, "1", True, None)
        )]:
            with self.subTest(politics=invalid.get("politics")), self.assertRaises(ValidationError):
                Signals.model_validate(invalid)
        for level in (1, 2):
            self.assertEqual(Signals.model_validate(annotated(level, MAIN)).politics, level)
        with self.assertRaises(ValidationError):
            Profile.model_validate({"attention": {"politics": {"enabled": True, "from_level": 3}}})

    def test_politics_is_described_in_both_prompt_variants_and_retries(self):
        for guard, version in ((False, "34"), (True, "35")):
            prompts = load_prompts(prompt_injection_guard=guard)
            self.assertEqual(prompts.version, version)
            for has_context in (False, True):
                system = prompts.system(has_context)
                self.assertIn("## Политическая тематика (politics)", system)
                self.assertIn("- politics: целое 0–2", system)
                self.assertIn("politics: цитата обязательна при оценке от 1", system)
                self.assertIn("harassment, politics, identity_attack, target", prompts.retry)

    async def test_direct_and_worker_keep_topic_separate_from_profile_decision(self):
        profiles = ProfileStore({
            "main-topic": Profile.model_validate({"attention": {"politics": {"enabled": True}}}),
            "any-topic": Profile.model_validate({"attention": {"politics": {"enabled": True, "from_level": 1}}}),
        })

        def provider(request):
            data = json.loads(json.loads(request.content)["messages"][1]["content"])
            if data["message"]["text"] == PASSING:
                payload = annotated(1, "обсуждения выборов")
            else:
                payload = annotated(2, MAIN)
            selected = '- politics:' in json.loads(request.content)['messages'][0]['content']
            return response(json.dumps(dict(DEFAULT_SIGNALS, politics=payload['politics'], evidence=payload['evidence'])
                                       if selected else DEFAULT_SIGNALS))

        self.enterContext(patch("main.ProfileStore.from_env", return_value=profiles))
        async with with_provider(provider) as client:
            for text, level, profile_id, expected in (
                (MAIN, None, "default", "allow"),
                (MAIN, 2, "main-topic", "review"),
                (PASSING, 1, "main-topic", "allow"),
                (PASSING, 1, "any-topic", "review"),
            ):
                with self.subTest(level=level, profile=profile_id):
                    message = {"text": text, "profile_id": profile_id, "message_id": "synthetic"}
                    result = await client.post("/v1/classify", json=message, headers=AUTH)
                    self.assertEqual(result.status_code, 200, result.text)
                    verdict = result.json()
                    self.assertEqual(verdict["signals"]["politics"], level)
                    self.assertIsNone(verdict["signals"]["negative_intensity"])
                    self.assertEqual([e["source_id"] for e in verdict["signals"]["evidence"]], ["synthetic"] if level else [])
                    self.assertEqual(verdict["recommendation"], expected)
                    self.assertEqual(verdict["matched_signals"], ["politics"] if expected == "review" else [])
                    storage = AsyncMock(spec=Storage)
                    await process_job(storage, app.state.gateway, profiles, {
                        "id": uuid4(), "attempts": 1, "payload": {**message, "version": 1},
                    })
                    queued = storage.finish.await_args.kwargs["verdict"].model_dump(mode="json")
                    verdict.pop("latency_ms")
                    queued.pop("latency_ms")
                    self.assertEqual(queued, verdict)

    async def test_citation_from_context_is_not_accepted_for_politics(self):
        calls = 0

        def provider(_):
            nonlocal calls
            calls += 1
            return response(json.dumps(dict(DEFAULT_SIGNALS, politics=2, evidence=annotated(2, MAIN, "context-1")["evidence"])))

        profiles = ProfileStore({"topic": Profile(attention={"politics": {"enabled": True}})})
        self.enterContext(patch("main.ProfileStore.from_env", return_value=profiles))
        async with with_provider(provider, LLM_RETRY_DELAY_SECONDS='0') as client:
            result = await client.post("/v1/classify", headers=AUTH, json={
                "profile_id": "topic", "text": "Большое спасибо!", "context": [{"message_id": "parent", "text": MAIN}],
            })
        self.assertEqual(result.status_code, 502)
        self.assertEqual(result.json()["detail"], "invalid_model_output")
        self.assertEqual(calls, 3)
