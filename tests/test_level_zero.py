import json
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from pydantic import ValidationError

from main import app
from moderation.level_zero import match_local_rules
from moderation.profile import Profile, ProfileStore
from storage.postgres import Storage
from storage.queue.codec import decode_job_result
from test_stats import AUTH, DEFAULT_SIGNALS, PARTIAL, response, with_provider
from worker.runner import process_job


TEMPLATE = "Заберите бонус сегодня"
RULES = {
    "enabled": True,
    "blocked_domains": [{"domain": "blocked.example"}],
    "spam_templates": [{"id": "bonus", "text": TEMPLATE}],
}


def profile(**rules):
    return Profile.model_validate({"stop_words": ["промокод*"], "level_zero": {**RULES, **rules}})


class RuleMatchingTests(unittest.TestCase):
    def test_domain_matching_compares_the_parsed_host(self):
        data = profile()
        for text, expected in (
            ("(HTTPS://BLOCKED.example.:443/a),", True),
            ("https://allowed.example/?link=blocked.example", False),
            ("https://allowed.example/https://blocked.example", False),
            ("https://blocked.example@allowed.example/page", False),
            ("https://allowed.example@blocked.example/page", True),
            ("https://blocked.example\\@allowed.example", False),
            ("https://blocked.example:123456/path", False),
            ("https://blocked.example.evil.example", False),
            ("https://notblocked.example", False),
            ("https://sub.blocked.example", False),
            ("ftp://blocked.example", False),
            ("blocked.example", False),
            ("https://[broken", False),
        ):
            with self.subTest(text=text):
                matches = match_local_rules(text, data)
                self.assertEqual(bool(matches), expected)
                if matches:
                    self.assertEqual(matches[0].model_dump(), {"kind": "blocked_domain", "value": "blocked.example"})

    def test_unicode_domains_and_explicit_subdomains(self):
        data = profile(blocked_domains=[{"domain": "Пример.РФ", "include_subdomains": True}])
        for text in ("http://пример.рф/page", "https://sub.xn--e1afmkfd.xn--p1ai"):
            with self.subTest(text=text):
                match, = match_local_rules(text, data)
                self.assertEqual(match.value, "xn--e1afmkfd.xn--p1ai")
        self.assertEqual(match_local_rules("https://ложныйпример.рф", data), [])

    def test_template_matches_whole_normalized_message_not_a_substring(self):
        data = profile()
        self.assertEqual(match_local_rules("ЗАБЕРИТЕ​ БОНУС\tсегодня", data)[0].value, "bonus")
        self.assertEqual(match_local_rules(f"Это не реклама: {TEMPLATE}", data), [])

    def test_rejects_malformed_or_duplicate_rules_without_exposing_text(self):
        invalid = [
            {"blocked_domains": [{"domain": value}]}
            for value in ("https://blocked.example", "blocked.example/a", "*.blocked.example", "127.0.0.1", "site")
        ] + [
            {"blocked_domains": [{"domain": "ПРИМЕР.РФ"}, {"domain": "xn--e1afmkfd.xn--p1ai."}]},
            {"spam_templates": [{"id": "x", "text": "Ёлка"}, {"id": "y", "text": "Елка"}]},
            {"spam_templates": [{"id": "x", "text": "Первый"}, {"id": "x", "text": "Второй"}]},
            {"spam_templates": [{"id": "x", "text": "​"}]},
            {"enabled": "true"},
        ]
        for rules in invalid:
            with self.subTest(rules=rules), self.assertRaises(ValidationError) as error:
                profile(**rules)
            self.assertNotIn("input_value=", str(error.exception))


class LevelZeroTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        profiles = {
            "local": profile(),
            "disabled": profile(enabled=False),
            "legacy": Profile(stop_words=["промокод*"]),
            "no-stop-words": Profile.model_validate({
                "attention": {"stop_words": False}, "stop_words": ["промокод*"], "level_zero": RULES,
            }),
        }
        self.profiles = ProfileStore(profiles)
        self.enterContext(patch("main.ProfileStore.from_env", return_value=self.profiles))

    async def test_level_zero_matches_before_cache_and_provider_in_both_paths(self):
        def provider(_):
            self.fail("local route must not call the provider")

        cases = (
            ("Всё о промокодах", "stop_word", "промокод*"),
            ("Открыть <https://blocked.example/offer>", "blocked_domain", "blocked.example"),
            (TEMPLATE, "known_spam_template", "bonus"),
        )
        async with with_provider(provider, PGUARD_CACHE="memory") as client:
            for text, kind, value in cases:
                with self.subTest(kind=kind):
                    message = {"message_id": "sample", "profile_id": "local", "text": text}
                    result = await client.post("/v1/classify", json=message, headers=AUTH)
                    self.assertEqual(result.status_code, 200, result.text)
                    verdict = result.json()
                    self.assertEqual(verdict, {
                        "profile_id": "local", "profile_digest": self.profiles.resolve("local").digest,
                        "registry_version": app.state.gateway.registry.version,
                        "registry_digest": app.state.gateway.registry.digest,
                        "signals": None, "recommendation": "review", "reason": "local_rule",
                        "schema_version": "5", "model_calls": 0, "matched_rules": [{"kind": kind, "value": value}],
                    })
                    storage = AsyncMock(spec=Storage)
                    job_id = uuid4()
                    await process_job(storage, app.state.gateway, self.profiles, {
                        "id": job_id, "attempts": 1, "payload": {**message, "version": 1},
                    }, app.state.signal_memo)
                    self.assertEqual(storage.finish.await_args.args, (job_id, 1, "completed"))
                    queued = storage.finish.await_args.kwargs["verdict"].model_dump(mode="json")
                    self.assertEqual(queued, verdict)
                    self.assertEqual(decode_job_result({
                        "job_id": job_id, "message_id": "sample", "version": 1, "is_current": True,
                        "status": "completed", "attempts": 1, "verdict": queued, "error": None,
                    }).verdict.model_dump(mode="json"), verdict)
            stats = (await client.get("/v1/stats", headers=AUTH)).json()
            self.assertEqual(stats["model_calls"], 0)
            self.assertEqual(stats["level_zero_reviews"], 2 * len(cases))
            self.assertEqual(stats["cache"], {"hits": 0, "misses": 0})

    async def test_no_match_and_disabled_rules_keep_regular_classification(self):
        cases = (
            ("local", "Спасибо!", "no_violation_signal"),
            ("disabled", "https://blocked.example/offer", "no_violation_signal"),
            ("legacy", "Наш промокод активен", "stop_word"),
            ("no-stop-words", "Наш промокод активен", "no_violation_signal"),
        )
        async with with_provider(lambda _: response(json.dumps(DEFAULT_SIGNALS))) as client:
            for profile_id, text, reason in cases:
                with self.subTest(profile=profile_id):
                    message = {
                        "message_id": "sample", "text": text, "profile_id": profile_id,
                        "context": [{"message_id": "parent", "text": "Промокод: https://blocked.example/offer"}],
                    }
                    result = await client.post("/v1/classify", headers=AUTH, json=message)
                    self.assertEqual(result.status_code, 200, result.text)
                    verdict = result.json()
                    self.assertEqual(verdict["reason"], reason)
                    self.assertEqual(verdict["signals"], PARTIAL)
                    self.assertEqual(verdict["model_calls"], 1)
                    self.assertEqual(verdict["schema_version"], "11")
                    storage = AsyncMock(spec=Storage)
                    await process_job(storage, app.state.gateway, self.profiles, {
                        "id": uuid4(), "attempts": 1, "payload": {**message, "version": 1},
                    })
                    queued = storage.finish.await_args.kwargs["verdict"].model_dump(mode="json")
                    queued.pop("latency_ms")
                    verdict.pop("latency_ms")
                    self.assertEqual(queued, verdict)
