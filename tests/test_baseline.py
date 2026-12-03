import json
import unittest
from pathlib import Path
from uuid import uuid4

from contracts.models import MessageEvent
from llm.prompts import PROMPT_VERSION, load_prompts
from main import app
from moderation.profile import Profile, ProfileStore
from storage.postgres import decode_job_result, same_message_payload


FIXTURES = Path(__file__).with_name("fixtures")
DEFAULT_PROFILE_DIGEST = "b7fb6518b83f"


class BaselineTests(unittest.TestCase):
    def test_default_profile_digest(self):
        self.assertEqual(ProfileStore().resolve("default").digest, DEFAULT_PROFILE_DIGEST)

    def test_v2_prompts(self):
        self.assertEqual(PROMPT_VERSION, "2")
        for name, args in [("with_context", (True,)), ("without_context", (False,)), ("retry", (False, True))]:
            with self.subTest(name=name):
                self.assertEqual(
                    load_prompts().for_request(*args).encode("utf-8"),
                    (FIXTURES / f"prompt_{name}.txt").read_bytes(),
                )

    def test_public_openapi_baseline(self):
        baseline = json.loads((FIXTURES / "openapi_before.json").read_text(encoding="utf-8"))
        actual = json.loads(json.dumps(app.openapi()))
        schemas = actual["components"]["schemas"]
        message_id = schemas["ClassifyRequest"]["properties"]["message_id"]
        self.assertNotIn("default", message_id)
        self.assertNotIn("message_id", schemas["ClassifyRequest"]["required"])
        message_id["default"] = "message"
        baseline_signals = baseline["components"]["schemas"]["Signals"]
        self.assertCountEqual(schemas["Signals"]["required"], baseline_signals["required"])
        schemas["Signals"]["required"] = baseline_signals["required"]
        stats = actual["paths"].pop("/v1/stats")["get"]
        self.assertIn({"HTTPBearer": []}, stats["security"])
        self.assertIn("200", stats["responses"])
        self.assertIn("cached_prompt_tokens", schemas.pop("Usage")["properties"])
        verdict = schemas["Verdict"]
        verdict["properties"]["reason"]["enum"].remove("possible_prompt_injection")
        for name in (
            "registry_version", "registry_digest", "usage", "latency_ms", "model_calls", "estimated_cost_usd", "cache_hit",
        ):
            self.assertNotIn(name, verdict["required"])
            self.assertIn({"type": "null"}, verdict["properties"].pop(name)["anyOf"])
        schema_version = verdict["properties"]["schema_version"]
        self.assertEqual(schema_version["default"], "3")
        schema_version["default"] = "2"
        self.assertEqual(actual, baseline)

    def test_historical_verdict_remains_readable(self):
        signals = dict(profanity=0, negative_intensity=0, spam=0, harassment=0,
                       target=None, evidence=[], needs_context=False)
        verdict = dict(signals=signals, recommendation="allow", reason="no_violation_signal",
                       provider="mock", model="mock-v1", schema_version="1", prompt_version="1",
                       policy_version="observation-1")
        job = decode_job_result(dict(job_id=uuid4(), message_id="old", version=1,
                                     is_current=True, status="completed", attempts=1,
                                     verdict=verdict, error=None))
        self.assertEqual(job.verdict.schema_version, "1")
        self.assertEqual(job.verdict.profile_digest, DEFAULT_PROFILE_DIGEST)
        for name in ("registry_digest", "usage", "latency_ms", "model_calls", "estimated_cost_usd", "cache_hit"):
            self.assertIsNone(getattr(job.verdict, name))
        self.assertEqual(job.verdict.signals.model_dump(), signals)

    def test_historical_payload_can_be_redelivered_without_allowing_changes(self):
        old = dict(message_id="old", version=1, text="Спасибо!", context=[],
                   author_ref=None, queue="live")
        event = MessageEvent(event_id="original", **old)
        payload = event.model_dump(mode="json", exclude={"event_id"})
        self.assertTrue(same_message_payload(old, payload))
        self.assertFalse(same_message_payload(old, {**payload, "profile_id": "other"}))
        self.assertFalse(same_message_payload(old, {**payload, "text": "Исправлено"}))

    def test_wildcard_without_a_prefix_is_rejected_after_normalization(self):
        for word in ("＊", "​*", "​"):
            with self.subTest(word=word), self.assertRaises(ValueError):
                Profile(stop_words=[word])
