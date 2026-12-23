import asyncio
import json
import os
import unittest
from dataclasses import replace
from unittest.mock import patch
from uuid import uuid4

import httpx

from cache.keys import signals_cache_key
from cache.memo import SignalMemo
from cache.store import CacheSettings, MemorySignalCache, PostgresSignalCache
from contracts.models import ClassifyRequest
from llm.config import LLMSettings
from llm.gateway import Gateway, InvalidModelOutput
from moderation.classifier import classify_message
from moderation.profile import Attention, Profile, ProfileStore
from storage.postgres import Storage
from test_stats import DEFAULT_SIGNALS, response


SETTINGS = LLMSettings("deepseek", "https://example.test", "test-model", "key", 1,
                       max_retries=1, retry_delay=0)
PROFILES = ProfileStore({"quiet": Profile(attention=Attention(harassment={"from_level": 2}))})


def message(message_id="first", profile_id="default"):
    return ClassifyRequest(text="Example text", message_id=message_id, profile_id=profile_id)


def with_evidence(request):
    body = json.loads(request.content)
    source = json.loads(body["messages"][1]["content"])["message"]["message_id"]
    signals = {**DEFAULT_SIGNALS, "harassment": 1, "evidence": [dict(signal="harassment", source_id=source, quote="Example")]}
    return response(json.dumps(signals))


class CacheTests(unittest.IsolatedAsyncioTestCase):
    async def test_profiles_and_source_ids_are_applied_after_cache(self):
        calls = []

        def handler(request):
            calls.append(request)
            return with_evidence(request)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            gateway = Gateway(SETTINGS, client)
            async with SignalMemo(MemorySignalCache(5)) as memo:
                one = await classify_message(gateway, message(), PROFILES, memo=memo)
                two = await classify_message(gateway, message("second", "quiet"), PROFILES, memo=memo)
            self.assertEqual(gateway.stats.snapshot()["cache"], {"hits": 1, "misses": 1})
        self.assertEqual(len(calls), 1)
        self.assertEqual(one.recommendation, "review")
        self.assertEqual(two.recommendation, "allow")
        self.assertFalse(one.cache_hit)
        self.assertTrue(two.cache_hit)
        self.assertEqual(two.model_calls, 0)
        self.assertIsNone(two.usage)
        self.assertEqual(one.signals.evidence[0].source_id, "first")
        self.assertEqual(two.signals.evidence[0].source_id, "second")

    async def test_disabled_class_separates_cache_entries(self):
        profiles = ProfileStore({"quiet": Profile(attention=Attention(spam=False))})

        def handler(request):
            data = DEFAULT_SIGNALS.copy()
            if '- spam:' not in json.loads(request.content)['messages'][0]['content']:
                del data['spam']
            return response(json.dumps(data))

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            gateway = Gateway(SETTINGS, client)
            async with SignalMemo(MemorySignalCache(5)) as memo:
                a = await classify_message(gateway, message(), profiles, memo=memo)
                b = await classify_message(gateway, message("second", "quiet"), profiles, memo=memo)
                c = await classify_message(gateway, message(), profiles, memo=memo)
        self.assertEqual((a.cache_hit, b.cache_hit, c.cache_hit), (False, False, True))
        self.assertEqual((a.signals.spam, b.signals.spam), (0, None))

    async def test_cache_key_respects_settings_and_ordered_context_text(self):
        async with httpx.AsyncClient() as client:
            gateway = Gateway(SETTINGS, client)
            item = ClassifyRequest(message_id="first", text="sample", context=[
                {"message_id": "context-1", "text": "before"}, {"message_id": "context-2", "text": "after"},
            ])
            key = signals_cache_key(item, gateway)
            changed_ids = ClassifyRequest(message_id="new", text=item.text, profile_id="quiet", context=[
                {"message_id": "other", "text": "before"}, {"message_id": "different", "text": "after"},
            ])
            self.assertEqual(key, signals_cache_key(changed_ids, gateway))
            self.assertNotEqual(key, signals_cache_key(item.model_copy(update={"context": item.context[::-1]}), gateway))
            for field, value in (("model", "other"), ("max_tokens", 50), ("structured_output", "json_schema"),
                                 ("reasoning_effort", "high"), ("temperature", 0.5), ("top_p", 0.5)):
                with self.subTest(field=field), patch.object(gateway, "settings", replace(SETTINGS, **{field: value})):
                    self.assertNotEqual(key, signals_cache_key(item, gateway))
            with patch.object(gateway, "prompts", replace(gateway.prompts, version="other")):
                self.assertNotEqual(key, signals_cache_key(item, gateway))
            guarded = Gateway(replace(SETTINGS, prompt_injection_guard=True), client)
            self.assertNotEqual(key, signals_cache_key(item, guarded))
            with patch("cache.keys.MASKING_VERSION", 0):
                self.assertNotEqual(key, signals_cache_key(item, gateway))
            with patch.object(gateway, "registry", replace(gateway.registry, digest="other")):
                self.assertNotEqual(key, signals_cache_key(item, gateway))

    async def test_parallel_requests_share_results_and_errors_but_do_not_cache_errors(self):
        for valid in (True, False):
            calls = 0

            async def handler(request):
                nonlocal calls
                calls += 1
                await asyncio.sleep(0.02)
                return with_evidence(request) if valid else response("{")

            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                async with SignalMemo(MemorySignalCache(5)) as memo:
                    gateway = Gateway(SETTINGS, client)
                    results = await asyncio.gather(*(
                        classify_message(gateway, message(str(index)), PROFILES, memo=memo) for index in range(10)
                    ), return_exceptions=True)
                    if valid:
                        self.assertEqual(calls, 1)
                        self.assertEqual(sum(verdict.model_calls for verdict in results), 1)
                        self.assertEqual([v.signals.evidence[0].source_id for v in results], list(map(str, range(10))))
                    else:
                        self.assertEqual(calls, 2)
                        self.assertTrue(all(isinstance(result, InvalidModelOutput) for result in results))
                        self.assertTrue(all(result is results[0] for result in results))
                        with self.assertRaises(InvalidModelOutput):
                            await classify_message(gateway, message(), PROFILES, memo=memo)
                        self.assertEqual(calls, 4)

    async def test_cache_with_invalid_evidence_is_a_miss_and_mock_does_not_read_or_write(self):
        store = MemorySignalCache(2)
        async with httpx.AsyncClient(transport=httpx.MockTransport(with_evidence)) as client:
            gateway = Gateway(SETTINGS, client)
            async with SignalMemo(store) as memo:
                scoped = gateway.for_registry(gateway.registry.select(("profanity", "spam", "harassment")))
                await store.put(signals_cache_key(message(), scoped), {
                    **DEFAULT_SIGNALS, "harassment": 1, "evidence": [dict(signal="harassment", quote="missing", source_id="message")],
                })
                verdict = await classify_message(gateway, message(), PROFILES, memo=memo)
                self.assertFalse(verdict.cache_hit)
                self.assertEqual(verdict.signals.evidence[0].quote, "Example")
                mock = Gateway(replace(SETTINGS, provider="mock"), client)
                with patch.object(store, "get") as get, patch.object(store, "put") as put:
                    verdict = await classify_message(mock, message(), PROFILES, memo=memo)
                    self.assertIsNone(verdict.cache_hit)
                    get.assert_not_called()
                    put.assert_not_called()

    async def test_memory_expiration_and_lru(self):
        store = MemorySignalCache(2, ttl=10)
        with patch("cache.store.time", autospec=True) as clock:
            clock.monotonic.return_value = 10
            await store.put("a", {"a": 1})
            await store.put("b", {"b": 1})
            clock.monotonic.return_value = 19
            self.assertEqual(await store.get("a"), {"a": 1})
            await store.put("c", {"c": 1})
            self.assertIsNone(await store.get("b"))
            clock.monotonic.return_value = 20
            self.assertIsNone(await store.get("a"))
            self.assertEqual(await store.get("c"), {"c": 1})

    def test_postgres_falls_back_to_memory_without_storage(self):
        with patch.dict(os.environ, {"PGUARD_CACHE": "postgres"}, clear=True):
            with self.assertLogs("cache.store", "WARNING"):
                self.assertIsInstance(CacheSettings().create(None), MemorySignalCache)


TEST_DSN = os.environ.get("PGUARD_TEST_DATABASE_URL")


@unittest.skipUnless(TEST_DSN, "set PGUARD_TEST_DATABASE_URL to an empty PostgreSQL database")
class PostgresCacheTests(unittest.IsolatedAsyncioTestCase):
    async def test_database_cache_is_shared_and_expired_rows_are_deleted(self):
        with patch.dict(os.environ, {"DATABASE_URL": TEST_DSN}):
            storage = Storage()
        self.addAsyncCleanup(storage.close)
        await storage.open()
        await storage.initialize()
        key = uuid4().hex
        await PostgresSignalCache(storage, 0).put(key, DEFAULT_SIGNALS)
        expiring = PostgresSignalCache(storage, 10)
        self.assertEqual(await expiring.get(key), DEFAULT_SIGNALS)
        async with storage.pool.connection() as conn:
            await conn.execute("UPDATE pg_signal_cache SET created_at = now() - interval '1 minute' WHERE key = %s", (key,))
        self.assertIsNone(await expiring.get(key))
        self.assertIsNone(await PostgresSignalCache(storage, 0).get(key))
