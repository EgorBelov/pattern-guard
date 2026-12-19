import json
import unittest
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

from pydantic import ValidationError

from contracts.models import MessageEvent
from llm.prompts import load_prompts, render_system
from main import app
from moderation.profile import Profile, ProfileStore
from registry import get_registry
from storage.queue.codec import decode_job_result, same_message_payload


FIXTURES = Path(__file__).with_name("fixtures")
DEFAULT_PROFILE_DIGEST = "b7fb6518b83f"


class BaselineTests(unittest.TestCase):
    def test_default_profile_digest(self):
        profile = ProfileStore().resolve("default")
        self.assertFalse(profile.profile.attention.politics.enabled)
        self.assertEqual(profile.profile.attention.politics.from_level, 2)
        self.assertFalse(profile.profile.attention.identity_attack.enabled)
        self.assertEqual(profile.profile.attention.identity_attack.from_level, 2)
        self.assertEqual(profile.digest, "58624d5503f6")

    def test_v2_prompts(self):
        registry = get_registry()
        v2_codes = {"profanity", "negative_intensity", "spam", "harassment"}
        classes, fragments = zip(*(
            (item, fragment) for item, fragment in zip(registry.classes, registry.fragments, strict=True)
            if item.code in v2_codes
        ))
        original = replace(registry, classes=classes, fragments=fragments)
        folder = FIXTURES.parents[1] / "src" / "llm" / "prompts" / "archive" / "v2"

        def read(name):
            return (folder / name).read_text(encoding="utf-8").rstrip("\n")

        base = render_system(read("system.md"), original)
        for variant in ("with_context", "without_context"):
            with self.subTest(variant=variant):
                prompt = base + "\n\n" + read(variant.replace("_", "-") + ".md")
                self.assertEqual(prompt.encode("utf-8"), (FIXTURES / f"prompt_{variant}.txt").read_bytes())
        retry = base + "\n\n" + read("without-context.md") + "\n" + read("format-retry.md")
        self.assertEqual(retry.encode("utf-8"), (FIXTURES / "prompt_retry.txt").read_bytes())

    def test_active_v18_and_v19_keep_previous_fragments_and_add_identity_attack(self):
        root = FIXTURES.parents[1] / "src" / "llm" / "prompts" / "archive"
        registry = get_registry()

        def read(name):
            return (root / name).read_text(encoding="utf-8").rstrip("\n")

        fragments = tuple(
            (root.parent / 'classes' / item.prompt_file).read_text(encoding='utf-8').rstrip('\n')
            if item.code == 'identity_attack' else read(f"{'v4' if item.code == 'politics' else 'v2'}/classes/{item.prompt_file}")
            for item in registry.classes
        )
        archived = replace(registry, fragments=fragments)
        system = render_system(read("v2/system.md"), archived)
        retry = render_system(read("v4/format-retry.md"), archived)
        for guarded, version in ((False, "18"), (True, "19")):
            prompts = load_prompts(prompt_injection_guard=guarded)
            self.assertEqual(prompts.version, version)
            base = f"{system}\n\n{read('v5/injection-guard.md')}" if guarded else system
            for has_context, variant in ((True, "with-context"), (False, "without-context")):
                self.assertEqual(prompts.for_request(has_context, True),
                                 f"{base}\n\n{read(f'v2/{variant}.md')}\n{retry}")

    def test_public_openapi_baseline(self):
        baseline = json.loads((FIXTURES / "openapi_before.json").read_text(encoding="utf-8"))
        actual = json.loads(json.dumps(app.openapi()))
        schemas = actual["components"]["schemas"]
        for methods in actual["paths"].values():
            for operation in methods.values():
                error = operation["responses"].pop("default")
                self.assertEqual(error["content"]["application/json"]["schema"]["$ref"],
                                 "#/components/schemas/ErrorResponse")
                self.assertNotIn("422", operation["responses"])
        for methods in baseline["paths"].values():
            for operation in methods.values():
                operation["responses"].pop("422", None)
        for name in ("HTTPValidationError", "ValidationError"):
            baseline["components"]["schemas"].pop(name)
        self.assertIn("error", schemas.pop("ErrorResponse")["required"])
        self.assertEqual(set(schemas.pop("ErrorInfo")["required"]), {"code", "message", "request_id", "retryable"})
        for op in ('read', 'validate', 'versions', 'compare', 'history', 'preview'):
            route = actual['paths'].pop('/v1/rules/{source_key}/' + op)['post']
            self.assertIn({'HTTPBearer': []}, route['security'])
            self.assertEqual({p['name'] for p in route['parameters']}, {'source_key', 'x-rules-signature'})
        for name in ('RuleBase', 'RuleDraft', 'RuleCreate', 'RuleHistory', 'RuleComparison',
                     'RulePreview', 'RuleLocal', 'LevelZeroRules', 'SpamTemplate', 'BlockedDomain'):
            self.assertFalse(schemas.pop(name)['additionalProperties'])
        ref = schemas.pop("ProfileRef")
        self.assertFalse(ref["additionalProperties"])
        self.assertCountEqual(ref["required"], ["source_key", "version_id"])
        self.assertEqual({k: v["format"] for k, v in ref["properties"].items()},
                         {"source_key": "uuid", "version_id": "uuid"})
        for name in ("ClassifyRequest", "MessageEvent"):
            self.assertNotIn("profile_ref", schemas[name]["required"])
            self.assertCountEqual(schemas[name]["properties"].pop("profile_ref")["anyOf"], [
                {"$ref": "#/components/schemas/ProfileRef"}, {"type": "null"},
            ])
        message_id = schemas["ClassifyRequest"]["properties"]["message_id"]
        self.assertNotIn("default", message_id)
        self.assertNotIn("message_id", schemas["ClassifyRequest"]["required"])
        message_id["default"] = "message"
        baseline_signals = baseline["components"]["schemas"]["Signals"]
        signals = schemas["Signals"]
        self.assertEqual(signals["properties"].pop("politics"), {
            "type": "integer", "minimum": 0, "maximum": 2, "title": "Politics",
        })
        self.assertEqual(signals["properties"].pop("identity_attack"), {
            "type": "integer", "minimum": 0, "maximum": 3, "title": "Identity Attack",
        })
        signals["required"].remove("identity_attack")
        signals["required"].remove("politics")
        self.assertCountEqual(signals["required"], baseline_signals["required"])
        stored_signals = schemas.pop("StoredSignals")
        self.assertIn("politics", stored_signals["required"])
        self.assertIn({"type": "null"}, stored_signals["properties"]["politics"]["anyOf"])
        self.assertIn("identity_attack", stored_signals["required"])
        self.assertIn({"type": "null"}, stored_signals["properties"]["identity_attack"]["anyOf"])
        self.assertEqual(schemas["Evidence"]["properties"]["signal"]["enum"].pop(), "identity_attack")
        self.assertEqual(schemas["Evidence"]["properties"]["signal"]["enum"].pop(), "politics")
        stored_verdict = schemas.pop("StoredVerdict")
        self.assertEqual(stored_verdict["properties"]["signals"]["$ref"], "#/components/schemas/StoredSignals")
        local_verdict = schemas.pop("LocalVerdict")
        self.assertEqual(local_verdict["properties"]["signals"]["type"], "null")
        self.assertEqual(local_verdict["properties"]["schema_version"]["const"], "5")
        self.assertEqual(local_verdict["properties"]["reason"]["const"], "local_rule")
        self.assertIn("matched_rules", local_verdict["required"])
        self.assertIn("kind", schemas.pop("LocalRuleMatch")["required"])
        scores_ref = {"$ref": "#/components/schemas/ScoresVerdict"}
        filtered_ref = {"$ref": "#/components/schemas/FilteredVerdict"}
        scores = schemas.pop("ScoresOnly")
        self.assertEqual(set(scores["required"]), {"profanity", "negative_intensity", "spam", "harassment",
                                                  "politics", "identity_attack"})
        self.assertFalse(scores["additionalProperties"])
        self.assertEqual(schemas.pop("ScoresVerdict")["properties"]["schema_version"]["const"], "9")
        filtered = schemas.pop("FilteredVerdict")["properties"]
        self.assertEqual(filtered["recommendation"]["const"], "review")
        self.assertEqual(filtered["signals"]["type"], "null")
        local_ref = {"$ref": "#/components/schemas/LocalVerdict"}
        classify_schema = actual["paths"]["/v1/classify"]["post"]["responses"]["200"]["content"]["application/json"]
        self.assertCountEqual(classify_schema["schema"]["anyOf"], [
            {"$ref": "#/components/schemas/Verdict"}, local_ref, scores_ref, filtered_ref,
        ])
        classify_schema["schema"] = {"$ref": "#/components/schemas/Verdict"}
        for name in ("created_at", "started_at", "finished_at", "updated_at"):
            field = schemas["JobResult"]["properties"].pop(name)
            self.assertIn({"type": "string", "format": "date-time"}, field["anyOf"])
            self.assertIn({"type": "null"}, field["anyOf"])
        job_verdict = schemas["JobResult"]["properties"]["verdict"]
        job_verdict["anyOf"].remove(local_ref)
        job_verdict["anyOf"].remove(scores_ref)
        self.assertEqual(job_verdict.pop("title"), "Verdict")
        self.assertIn({"$ref": "#/components/schemas/StoredVerdict"}, job_verdict["anyOf"])
        job_verdict["anyOf"][0]["$ref"] = "#/components/schemas/Verdict"
        schemas["Signals"]["required"] = baseline_signals["required"]
        for path in ("/live", "/ready"):
            self.assertNotIn("security", actual["paths"].pop(path)["get"])
        queue = actual["paths"].pop("/v1/queue/stats")["get"]
        self.assertIn({"HTTPBearer": []}, queue["security"])
        self.assertEqual(set(schemas.pop("QueueStats")["properties"]), {"live", "audit", "workers"})
        self.assertIn("oldest_queued_seconds", schemas.pop("QueueCounts")["properties"])
        self.assertEqual(set(schemas.pop("WorkerCounts")["properties"]), {"active", "paused"})
        capabilities = actual["paths"].pop("/v1/capabilities")["get"]
        self.assertIn({"HTTPBearer": []}, capabilities["security"])
        self.assertIn("signals", schemas.pop("Capabilities")["required"])
        self.assertIn("max_score", schemas.pop("SignalInfo")["required"])
        wait = actual["paths"].pop("/v1/jobs/wait")["post"]
        self.assertIn({"HTTPBearer": []}, wait["security"])
        self.assertEqual(schemas.pop("JobWait")["properties"]["timeout_seconds"]["maximum"], 5)
        batch = actual["paths"].pop("/v1/jobs/batch")["post"]
        self.assertIn({"HTTPBearer": []}, batch["security"])
        self.assertEqual(schemas.pop("JobBatch")["properties"]["job_ids"]["maxItems"], 100)
        self.assertIn("error", schemas.pop("MissingJob")["properties"])
        retry = actual["paths"].pop("/v1/jobs/{job_id}/retry")["post"]
        self.assertIn({"HTTPBearer": []}, retry["security"])
        self.assertIn("expected_attempts", schemas.pop("RetryRequest")["required"])
        for name in ("ClassifyRequest", "ContextMessage", "MessageEvent"):
            field = schemas[name]["properties"]["text"]
            self.assertEqual(field["maxLength"], 4096)
            field["maxLength"] = 4000
        for path in ("/v1/profiles", "/v1/profiles/{profile_id}", "/v1/integration/status"):
            self.assertIn({"HTTPBearer": []}, actual["paths"].pop(path)["get"]["security"])
        self.assertIn({"HTTPBearer": []}, actual["paths"].pop("/v1/feedback")["post"]["security"])
        self.assertIn("version", schemas.pop("Feedback")["required"])
        for path in ("summary", "signals", "usage"):
            self.assertIn({"HTTPBearer": []}, actual["paths"].pop("/v1/analytics/" + path)["get"]["security"])
        stats = actual["paths"].pop("/v1/stats")["get"]
        self.assertIn({"HTTPBearer": []}, stats["security"])
        self.assertIn("200", stats["responses"])
        self.assertIn("cached_prompt_tokens", schemas.pop("Usage")["properties"])
        for name in ("ClassifyRequest", "MessageEvent"):
            self.assertIs(schemas[name]["properties"].pop("single_pass")["default"], False)
        verdict = schemas["Verdict"]
        verdict["properties"]["reason"]["enum"].remove("uncertain_signals")
        action = verdict["properties"].pop("action")
        self.assertEqual(action["anyOf"][0]["enum"], ["skip", "review", "delete"])
        self.assertIn({"type": "null"}, action["anyOf"])
        self.assertNotIn("action", verdict["required"])
        self.assertEqual(verdict["properties"].pop("confidence")["anyOf"][0]["enum"], ["certain", "uncertain"])
        verdict["properties"]["provider"]["enum"].remove("gigachat")
        baseline_required = baseline["components"]["schemas"]["Verdict"]["required"]
        self.assertCountEqual(verdict["required"], baseline_required)
        verdict["required"] = baseline_required
        verdict["properties"]["reason"]["enum"].remove("possible_prompt_injection")
        verdict["properties"]["reason"]["enum"].remove("unresolved_refinement")
        self.assertIn({"$ref": "#/components/schemas/Refinement"}, verdict["properties"].pop("refinement")["anyOf"])
        refinement_schema = schemas.pop("Refinement")
        self.assertEqual(refinement_schema["properties"]["status"]["enum"], ["resolved", "unresolved", "failed"])
        for name in (
            "registry_version", "registry_digest", "usage", "latency_ms", "model_calls", "estimated_cost_usd", "cache_hit",
        ):
            self.assertNotIn(name, verdict["required"])
            self.assertIn({"type": "null"}, verdict["properties"].pop(name)["anyOf"])
        self.assertEqual(verdict["properties"]["matched_signals"]["items"]["enum"].pop(), "identity_attack")
        self.assertEqual(verdict["properties"]["matched_signals"]["items"]["enum"].pop(), "politics")
        self.assertEqual(verdict["properties"]["matched_signals"]["maxItems"], 6)
        verdict["properties"]["matched_signals"]["maxItems"] = 4
        prompt_version = verdict["properties"]["prompt_version"]
        self.assertEqual(prompt_version["default"], "18")
        prompt_version["default"] = "2"
        schema_version = verdict["properties"]["schema_version"]
        self.assertEqual(schema_version["default"], "7")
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
        self.assertEqual(job.verdict.signals.model_dump(), {**signals, "politics": None, "identity_attack": None})

        for version in ("2", "3"):
            with self.subTest(version=version):
                stored = {**verdict, "schema_version": version, "prompt_version": version,
                          "profile_id": "custom", "profile_digest": "0123456789ab"}
                del stored["policy_version"]
                row = dict(job_id=uuid4(), message_id="old", version=1, is_current=True,
                           status="completed", attempts=1, verdict=stored, error=None)
                decoded = decode_job_result(row).verdict
                self.assertEqual(decoded.signals.model_dump(), {**signals, "politics": None, "identity_attack": None})
                self.assertEqual(decoded.profile_digest, "0123456789ab")
                self.assertEqual(decoded.prompt_version, version)
                self.assertNotIn("politics", stored["signals"])
                for invalid_signals in (signals, {**signals, "politics": None, "identity_attack": None}):
                    with self.assertRaises(ValidationError):
                        decode_job_result({**row, "verdict": {
                            **stored, "schema_version": "4", "signals": invalid_signals,
                        }})

        for version in ("4", "6"):
            with self.subTest(version=version):
                legacy = {key: value for key, value in verdict.items() if key != "policy_version"}
                legacy.update(schema_version=version, profile_id="custom", profile_digest="0123456789ab",
                              signals={**signals, "politics": 0})
                row = dict(job_id=uuid4(), message_id="old", version=1, is_current=True, status="completed",
                           attempts=1, verdict=legacy, error=None)
                self.assertEqual(decode_job_result(row).verdict.signals.model_dump(),
                                 {**legacy["signals"], "identity_attack": None})
                self.assertNotIn("identity_attack", legacy["signals"])
                for new_version in ("7", "8"):
                    for new_signals in (legacy["signals"], {**legacy["signals"], "identity_attack": None}):
                        with self.assertRaises(ValidationError):
                            decode_job_result({**row, "verdict": {
                                **legacy, "schema_version": new_version, "signals": new_signals,
                            }})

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
