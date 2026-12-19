import json
import os
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx

from contracts.models import MessageVersion
from llm.config import LLMSettings
from llm.gateway import Gateway
from llm.prompts import load_prompts
from moderation.profile import Attention, AttentionRule, Profile, ProfileStore
from storage.postgres import Storage
from worker.runner import process_job


MESSAGE = MessageVersion(
    message_id="comment-1",
    version=1,
    text="Ð­Ñ‚Ð¾ ÑƒÐ¶Ð°ÑÐ½Ñ‹Ð¹ Ñ€ÐµÐ´Ð°ÐºÑ‚Ð¾Ñ€.",
    author_ref="internal-author",
    context=[{"message_id": "parent", "text": "Ð¯ Ð¿Ñ€Ð°Ð²Ð´Ð° ÑƒÐ¶Ð°ÑÐ½Ñ‹Ð¹?"}],
)
PROMPTS = load_prompts()


SIGNALS = {
    "profanity": 0,
    "negative_intensity": 2,
    "spam": 0,
    "harassment": 0,
    "politics": 0, "identity_attack": 0,
    "target": "product_or_situation",
    "evidence": [{"signal": "negative_intensity", "source_id": "message", "quote": "ÑƒÐ¶Ð°ÑÐ½Ñ‹Ð¹"}],
    "needs_context": False,
}
PROFILES = ProfileStore()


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
                    system = PROMPTS.with_context
                    self.assertEqual(body["messages"][0]["content"], system)
                    data = json.loads(body["messages"][1]["content"])
                    for value in ("author_ref", "internal-author", "profile_id", "comment-1", "parent"):
                        self.assertNotIn(value, body["messages"][1]["content"])
                    self.assertEqual(data["message"], {"message_id": "message", "text": MESSAGE.text})
                    self.assertEqual(data["context"], [{"message_id": "context-1", "text": MESSAGE.context[0].text}])
                    return completion(SIGNALS)

                async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                    gateway = Gateway(settings, client)
                    storage = AsyncMock(spec=Storage)
                    await process_job(storage, gateway, PROFILES, {
                        "id": uuid4(), "attempts": 1, "payload": MESSAGE.model_dump(),
                    })
                verdict = storage.finish.await_args.kwargs["verdict"]
                self.assertEqual(verdict.recommendation, "allow")
                self.assertEqual(verdict.signals.evidence[0].source_id, MESSAGE.message_id)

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
            data = {**SIGNALS, "evidence": [{**SIGNALS["evidence"][0], "source_id": "context-1"}]}
            return completion(data)

        settings = LLMSettings("deepseek", "https://api.deepseek.com", "test-model", "test-key", 1,
                               max_retries=1, retry_delay=0)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            storage = AsyncMock(spec=Storage)
            job_id = uuid4()
            await process_job(storage, Gateway(settings, client), PROFILES, {
                "id": job_id, "attempts": 1, "payload": MESSAGE.model_dump(),
            })
        self.assertEqual(len(prompts), 2)
        self.assertEqual(prompts[0], PROMPTS.with_context)
        self.assertEqual(prompts[1], PROMPTS.for_request(True, retry_format=True))
        storage.finish.assert_awaited_once_with(job_id, 1, "needs_review", error="invalid_model_output")

    async def test_standalone_message_uses_prompt_without_context(self):
        message = MessageVersion(message_id="post-1", version=1, text="Ð¡ÐµÑ€Ð²Ð¸Ñ Ð½Ðµ Ð¾Ñ‚Ð²ÐµÑ‡Ð°ÐµÑ‚ Ñ‚Ñ€ÐµÑ‚Ð¸Ð¹ Ð´ÐµÐ½ÑŒ.")
        captured = {}

        def handler(request):
            body = json.loads(request.content)
            captured["system"] = body["messages"][0]["content"]
            captured["data"] = json.loads(body["messages"][1]["content"])
            return completion({
                "profanity": 0, "negative_intensity": 1, "spam": 0, "harassment": 0, "politics": 0, "identity_attack": 0,
                "target": "product_or_situation", "evidence": [], "needs_context": False,
            })

        settings = LLMSettings("deepseek", "https://api.deepseek.com", "test-model", "test-key", 1)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            storage = AsyncMock(spec=Storage)
            await process_job(storage, Gateway(settings, client), PROFILES, {
                "id": uuid4(), "attempts": 1, "payload": message.model_dump(),
            })
        self.assertEqual(captured["system"], PROMPTS.without_context)
        self.assertNotIn("context", captured["data"])
        self.assertEqual(captured["data"]["message"]["text"], message.text)
        storage.finish.assert_awaited_once()
        self.assertEqual(storage.finish.await_args.kwargs["verdict"].recommendation, "allow")

    async def test_attention_turns_off_profanity_without_hiding_the_signal(self):
        message = MessageVersion(
            message_id="post-2", version=1, text="Это оху*нно круто работает!", profile_id="blog",
        )
        signals = {
            "profanity": 1, "negative_intensity": 0, "spam": 0, "harassment": 0, "politics": 0, "identity_attack": 0,
            "target": None,
            "evidence": [{"signal": "profanity", "source_id": "message", "quote": "оху*нно"}],
            "needs_context": False,
        }
        store = ProfileStore({"blog": Profile(attention=Attention(profanity=False))})
        settings = LLMSettings("deepseek", "https://api.deepseek.com", "test-model", "test-key", 1)
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: completion(signals))) as client:
            storage = AsyncMock(spec=Storage)
            await process_job(storage, Gateway(settings, client), store, {
                "id": uuid4(), "attempts": 1, "payload": message.model_dump(),
            })
        verdict = storage.finish.await_args.kwargs["verdict"]
        self.assertEqual(verdict.signals.profanity, 1)
        self.assertEqual(verdict.recommendation, "allow")
        self.assertEqual(verdict.matched_signals, [])
        self.assertEqual(verdict.profile_id, "blog")

    async def test_stop_word_moves_message_to_review(self):
        message = MessageVersion(
            message_id="post-3", version=1, text="Наш КОНКУРЕНТ снова демпингует", profile_id="blog",
        )
        signals = {
            "profanity": 0, "negative_intensity": 0, "spam": 0, "harassment": 0, "politics": 0, "identity_attack": 0,
            "target": None, "evidence": [], "needs_context": False,
        }
        store = ProfileStore({"blog": Profile(stop_words=["конкурент"])})
        settings = LLMSettings("deepseek", "https://api.deepseek.com", "test-model", "test-key", 1)
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: completion(signals))) as client:
            storage = AsyncMock(spec=Storage)
            await process_job(storage, Gateway(settings, client), store, {
                "id": uuid4(), "attempts": 1, "payload": message.model_dump(),
            })
        verdict = storage.finish.await_args.kwargs["verdict"]
        self.assertEqual(verdict.recommendation, "review")
        self.assertEqual(verdict.reason, "stop_word")
        self.assertEqual(verdict.matched_stop_words, ["конкурент"])

    async def test_harassment_threshold_is_respected(self):
        message = MessageVersion(
            message_id="post-4", version=1, text="Ты вообще не разбираешься в теме", profile_id="blog",
        )
        store = ProfileStore({
            "blog": Profile(attention=Attention(harassment=AttentionRule(from_level=2))),
        })
        settings = LLMSettings("deepseek", "https://api.deepseek.com", "test-model", "test-key", 1)
        for level, expected in ((1, "allow"), (2, "review")):
            with self.subTest(level=level):
                signals = {
                    "profanity": 0, "negative_intensity": 0, "spam": 0, "harassment": level, "politics": 0, "identity_attack": 0,
                    "target": None,
                    "evidence": [{
                        "signal": "harassment", "source_id": "message", "quote": "не разбираешься",
                    }],
                    "needs_context": False,
                }
                async with httpx.AsyncClient(
                    transport=httpx.MockTransport(lambda _: completion(signals)),
                ) as client:
                    storage = AsyncMock(spec=Storage)
                    await process_job(storage, Gateway(settings, client), store, {
                        "id": uuid4(), "attempts": 1, "payload": message.model_dump(),
                    })
                self.assertEqual(
                    storage.finish.await_args.kwargs["verdict"].recommendation, expected,
                )

    async def test_missing_context_is_reviewed_even_with_everything_off(self):
        message = MessageVersion(
            message_id="post-5", version=1, text="+1, согласен", profile_id="quiet",
        )
        every_off = Attention(
            profanity=False, spam=False, stop_words=False,
            harassment=AttentionRule(enabled=False),
            negative_intensity=AttentionRule(enabled=False),
        )
        signals = {
            "profanity": 0, "negative_intensity": 0, "spam": 0, "harassment": 0, "politics": 0, "identity_attack": 0,
            "target": None, "evidence": [], "needs_context": True,
        }
        store = ProfileStore({"quiet": Profile(attention=every_off)})
        settings = LLMSettings("deepseek", "https://api.deepseek.com", "test-model", "test-key", 1)
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: completion(signals))) as client:
            storage = AsyncMock(spec=Storage)
            await process_job(storage, Gateway(settings, client), store, {
                "id": uuid4(), "attempts": 1, "payload": message.model_dump(),
            })
        verdict = storage.finish.await_args.kwargs["verdict"]
        self.assertEqual(verdict.recommendation, "review")
        self.assertEqual(verdict.reason, "missing_context")

    async def test_unknown_profile_fails_the_job_without_calling_the_model(self):
        message = MessageVersion(
            message_id="post-6", version=1, text="Спасибо", profile_id="missing",
        )
        calls = []

        def handler(request):
            calls.append(request)
            return completion(SIGNALS)

        settings = LLMSettings("deepseek", "https://api.deepseek.com", "test-model", "test-key", 1)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            storage = AsyncMock(spec=Storage)
            job_id = uuid4()
            await process_job(storage, Gateway(settings, client), PROFILES, {
                "id": job_id, "attempts": 1, "payload": message.model_dump(),
            })
        self.assertEqual(calls, [])
        storage.finish.assert_awaited_once_with(job_id, 1, "failed", error="unknown_profile")

    async def test_post_with_missing_context_is_flagged_not_reviewed(self):
        message = MessageVersion(
            message_id="post-7", version=1, text="Ну и как вам это?",
            context_expected=False,
        )
        signals = {
            "profanity": 0, "negative_intensity": 0, "spam": 0, "harassment": 0, "politics": 0, "identity_attack": 0,
            "target": None, "evidence": [], "needs_context": True,
        }
        settings = LLMSettings("deepseek", "https://api.deepseek.com", "test-model", "test-key", 1)
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: completion(signals))) as client:
            storage = AsyncMock(spec=Storage)
            await process_job(storage, Gateway(settings, client), PROFILES, {
                "id": uuid4(), "attempts": 1, "payload": message.model_dump(),
            })
        verdict = storage.finish.await_args.kwargs["verdict"]
        self.assertEqual(verdict.signals.needs_context, True)
        self.assertEqual(verdict.recommendation, "allow")
        self.assertEqual(verdict.reason, "context_unavailable")

    async def test_post_with_missing_context_still_reviews_real_signals(self):
        message = MessageVersion(
            message_id="post-8", version=1, text="Ты тупой", context_expected=False,
        )
        signals = {
            "profanity": 1, "negative_intensity": 0, "spam": 0, "harassment": 0, "politics": 0, "identity_attack": 0,
            "target": None,
            "evidence": [{"signal": "profanity", "source_id": "message", "quote": "Ты тупой"}],
            "needs_context": True,
        }
        settings = LLMSettings("deepseek", "https://api.deepseek.com", "test-model", "test-key", 1)
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: completion(signals))) as client:
            storage = AsyncMock(spec=Storage)
            await process_job(storage, Gateway(settings, client), PROFILES, {
                "id": uuid4(), "attempts": 1, "payload": message.model_dump(),
            })
        verdict = storage.finish.await_args.kwargs["verdict"]
        self.assertEqual(verdict.recommendation, "review")
        self.assertEqual(verdict.reason, "moderation_signal")
        self.assertEqual(verdict.matched_signals, ["profanity"])

    async def test_rate_limit_retries_with_configured_budget_then_fails_job(self):
        calls = []

        def handler(request):
            calls.append(1)
            return httpx.Response(429, headers={"Retry-After": "30"})

        settings = LLMSettings("groq", "https://api.groq.com/openai/v1", "test-model", "test-key", 1,
                               max_retries=1, retry_delay=0)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            storage = AsyncMock(spec=Storage)
            job_id = uuid4()
            with patch("llm.gateway.asyncio.sleep", new=AsyncMock()) as sleep:
                await process_job(storage, Gateway(settings, client), PROFILES, {
                    "id": job_id, "attempts": 1, "payload": MESSAGE.model_dump(),
                })
        self.assertEqual(len(calls), 2)
        sleep.assert_awaited_once_with(30)
        storage.finish.assert_awaited_once_with(job_id, 1, "failed", error="provider_http_429")
