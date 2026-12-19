import json
import os
import unittest
from unittest.mock import patch

import httpx

from cache.memo import SignalMemo
from cache.store import MemorySignalCache
from contracts.models import ClassifyRequest
from llm.gateway import Gateway
from moderation.classifier import classify_message
from moderation.profile import Attention, Profile, ProfileStore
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

                async with with_provider(handler, "gigachat", GIGACHAT_API_KEY="cloud-test",
                                         LLM_MAX_RETRIES="0") as client:
                    result = await client.post("/v1/classify", headers=AUTH, json={"text": "test"})
                if reason == "length":
                    self.assertEqual(result.status_code, 502, "filtered completion accepted")
                    self.assertEqual(result.json()["detail"], "invalid_model_output")
                else:
                    self.assertEqual(result.status_code, 200)
                    self.assertEqual(result.json()["recommendation"], "review", "filtered completion accepted")
                    self.assertEqual(result.json()["reason"], reason)
                    self.assertIsNone(result.json()["signals"])
                self.assertEqual(calls, 2 if reason == "response_filter" else 1)

    async def test_response_filter_scores_only_with_masking_and_context(self):
        requests = []
        scores = dict(profanity=0, negative_intensity=2, spam=1, harassment=0, politics=0, identity_attack=0)

        def handler(request):
            requests.append(json.loads(request.content)['messages'])
            if len(requests) == 1:
                return httpx.Response(200, json={'choices': [{'finish_reason': 'response_filter'}]})
            return response(json.dumps(scores))

        async with with_provider(handler, 'gigachat', GIGACHAT_API_KEY='test',
                                 LLM_MAX_RETRIES='0') as client:
            result = await client.post('/v1/classify', headers=AUTH, json={
                'text': 'Звоните +7 999 123-45-67', 'message_id': 'private-id',
                'context': [{'message_id': 'parent-id', 'text': 'Нужна доставка'}]})
            stats = (await client.get('/v1/stats', headers=AUTH)).json()
        v = result.json()
        self.assertEqual((v['schema_version'], v['prompt_version'], v['model_calls']), ('9', '24', 2))
        self.assertEqual((v['signals'], v['recommendation'], v['matched_signals']), (scores, 'review', ['spam']))
        self.assertEqual(v['fallback'], 'response_filter')
        self.assertEqual(len(requests), 2)
        self.assertEqual(requests[0][1], requests[1][1])
        for marker in ('private-id', 'parent-id', '999', 'процитируй', 'нужна цитата', 'evidence', 'needs_context'):
            self.assertNotIn(marker, str(requests[1]))
        self.assertEqual(stats['format_retries'], 0)
        self.assertEqual(stats['economics']['by_stage']['scores_only']['calls'], 1)

    async def test_invalid_fallback_goes_to_moderator_once(self):
        scores = dict(profanity=0, negative_intensity=0, spam=0, harassment=0, politics=0, identity_attack=0)
        for bad in ({}, {**scores, 'spam': True}, {**scores, 'politics': 3}, {**scores, 'extra': 1}):
            calls = []

            def handler(request):
                calls.append(1)
                if len(calls) == 1:
                    return httpx.Response(200, json={'choices': [{'finish_reason': 'response_filter'}]})
                return response(json.dumps(bad))

            async with with_provider(handler, 'gigachat', GIGACHAT_API_KEY='test',
                                     LLM_MAX_RETRIES='0') as client:
                v = (await client.post('/v1/classify', headers=AUTH, json={'text': 'пример'})).json()
            self.assertEqual((len(calls), v['recommendation'], v['signals']), (2, 'review', None))

    async def test_scores_apply_profile_and_do_not_enter_cache(self):
        settings = LLMSettings('gigachat', 'https://example.test', 'test', 'key', 2,
                               refinement_enabled=True, prompt_injection_guard=True,
                               max_retries=0, retry_delay=0)
        profiles = ProfileStore({'quiet': Profile(attention=Attention(spam=False))})
        calls = []

        def handler(request):
            calls.append(1)
            if len(calls) == 1:
                return httpx.Response(200, json={'choices': [{'finish_reason': 'response_filter'}]})
            if len(calls) == 2:
                return response(json.dumps(dict(profanity=0, negative_intensity=0, spam=1,
                                                harassment=0, politics=0, identity_attack=0)))
            return response(json.dumps({**SIGNALS, 'uncertain_signals': []}))

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client, SignalMemo(MemorySignalCache(4)) as memo:
            g = Gateway(settings, client)
            msg = ClassifyRequest(text='Пример', profile_id='quiet')
            a = await classify_message(g, msg, profiles, memo=memo)
            b = await classify_message(g, msg, profiles, memo=memo)
            self.assertEqual((a.recommendation, a.prompt_version, a.refinement), ('allow', '25', None))
            self.assertEqual((len(calls), b.schema_version, b.cache_hit), (3, '8', False))
