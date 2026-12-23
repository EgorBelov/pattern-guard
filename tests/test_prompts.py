import itertools
import re
import unittest

import httpx
from pydantic import ValidationError

from contracts.models import RoutingSignals, ScoresOnly, Signals, MessageWithContext
from llm.config import LLMSettings
from llm.gateway import Gateway, refinement_contract
from llm.prompts import load_prompts
from moderation.classifier import classify_message
from moderation.profile import LoadedProfile, Profile, ProfileStore, active_codes, effective_actions
from registry import get_registry, registry_history


class PromptTests(unittest.TestCase):
    def check_fields(self, text, model):
        fields = text.split('## Ответ\n\n', 1)[1].split('\n\n')[1].splitlines()
        keys = [re.fullmatch(r'- (\w+): .+', field)[1] for field in fields]
        self.assertCountEqual(keys, model.model_fields)
        self.assertNotIn('{{', text)
        self.assertNotIn('}}', text)
        self.assertNotIn('добавь обязательное поле', text)

    def test_instruction_agrees_with_response_model(self):
        for mode, versions, model in [('standard', ('34', '35'), Signals), ('routing', ('36', '37'), RoutingSignals),
                                      ('single-pass', ('42', '42'), RoutingSignals), ('scores', ('40', '41'), ScoresOnly)]:
            for guarded, context, retry in itertools.product((False, True), repeat=3):
                with self.subTest(mode=mode, guard=guarded, context=context, retry=retry):
                    prompts = load_prompts(mode=mode, prompt_injection_guard=guarded)
                    text = prompts.for_request(context, retry)
                    self.assertEqual(prompts.version, versions[guarded])
                    self.check_fields(text, model)
                    self.assertEqual('Граница между инструкциями' in text, guarded or mode == 'single-pass')
                    self.assertEqual('uncertain_signals' in text, model is RoutingSignals)
                    self.assertEqual(text != prompts.system(context), retry and mode in ('standard', 'routing'))
                    if mode == 'scores':
                        self.assertNotRegex(text, 'target|evidence|needs_context|процитируй|нужна цитата')
                    else:
                        self.assertIn('нулевые оценки и needs_context=false', text)
                        self.assertIn('## Контекст' if context else '## Без контекста', text)
                        self.assertIn('product_or_situation', text)

    def test_all_refinement_subsets(self):
        registry = get_registry()
        for n in range(1, len(registry.codes) + 1):
            for codes in itertools.combinations(registry.codes, n):
                for guard in (False, True):
                    prompts, model = refinement_contract(registry, codes, guard)
                    self.assertEqual(prompts.version, '39' if guard else '38')
                    target = model.model_json_schema()['properties']['target']
                    self.assertEqual(target.get('type') == 'null', 'negative_intensity' not in codes)
                    for text in (prompts.with_context, prompts.without_context):
                        self.check_fields(text, model)
                        self.assertEqual('product_or_situation' in text, 'negative_intensity' in codes)
                        self.assertEqual('target: всегда null' in text, 'negative_intensity' not in codes)
                        self.assertNotIn('1 сигналам', text)
                        for code, scale in zip(registry.codes, registry.fragments, strict=True):
                            self.assertEqual(scale in text, code in codes)


class PinnedPrompts(unittest.IsolatedAsyncioTestCase):
    async def test_only_high_level_enabled_keeps_entire_scale_and_strict_response(self):
        registry = get_registry()
        actions = {code: ['skip'] * len(levels) for code, levels in effective_actions(Profile()).items()}
        actions['harassment'][-1] = 'delete'
        codes = active_codes(Profile(actions=actions), registry)
        self.assertEqual(codes, ('harassment',))
        async with httpx.AsyncClient() as client:
            root = Gateway(LLMSettings('mock', '', 'mock', '', 1), client)
            gateway = root.for_registry(registry.select(codes))
            self.assertIs(gateway.limiter, root.limiter)
            self.assertIs(gateway.stats, root.stats)
            for prompts in (gateway.prompts, gateway.single_prompts, gateway.scores_prompts):
                for code, scale in zip(registry.codes, registry.fragments, strict=True):
                    self.assertEqual(scale in prompts.without_context, code in codes)
                    self.assertNotIn('- spam:', prompts.for_request(True, True))
            for score in range(4):
                gateway.scores_model.model_validate({'harassment': score})
            data = dict(harassment=0, target=None, needs_context=False, evidence=[], uncertain_signals=[])
            gateway.routing_model.model_validate(data)
            for invalid in [dict(data, spam=0), dict(data, harassment=None), dict(data, uncertain_signals=['spam']),
                            dict(data, target='idea_or_decision'), {k: v for k, v in data.items() if k != 'harassment'},
                            dict(data, evidence=[dict(signal='spam', source_id='message', quote='тест')])]:
                with self.assertRaises(ValidationError):
                    gateway.routing_model.model_validate(invalid)

    async def test_v3_snapshot_still_classifies_and_scores_without_quote_instructions(self):
        old = registry_history()['9b4db84d648d']
        self.assertEqual(old.version, '3')
        self.assertNotEqual(get_registry().digest, old.digest)
        store = ProfileStore()
        base = store.resolve('default')
        pinned = LoadedProfile(base.id, base.digest, base.profile, old)
        async with httpx.AsyncClient() as client:
            gateway = Gateway(LLMSettings('mock', '', 'mock', '', 1), client)
            result = await classify_message(gateway, MessageWithContext(message_id='1', text='Когда?'),
                                            store, pinned=pinned)
            self.assertEqual((result.registry_digest, result.recommendation), (old.digest, 'allow'))
            scores = gateway.for_registry(old).scores_prompts.with_context
            self.assertNotRegex(scores, 'процитируй|нужна цитата|evidence')
