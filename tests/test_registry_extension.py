import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from registry import load_registry


ROOT = Path(__file__).resolve().parents[1]
DEFAULT = ROOT / "src" / "registry" / "classes.json"
FIFTH = {
    "code": "off_topic", "title": "Отклонение от темы", "scale": "ordinal_0_3",
    "status": "mvp", "key_line": "целое 0–3 — отклонение от темы",
    "prompt_file": "off_topic.md", "evidence_from": 2, "has_target": False,
    "attention_default": {"enabled": True, "from_level": 2},
}


class RegistryTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.folder / "registry.json"
        self.document = json.loads(DEFAULT.read_text(encoding="utf-8"))

    def write_registry(self):
        self.path.write_text(json.dumps(self.document, ensure_ascii=False), encoding="utf-8")
        return self.path

    def test_extend_registry_in_fresh_process(self):
        fragment = "## Проверка нового класса"
        (self.folder / FIFTH["prompt_file"]).write_text(fragment, encoding="utf-8")
        self.document["classes"].append(FIFTH)
        checked = subprocess.run(
            [sys.executable, "-c", """
import asyncio
import httpx
from pydantic import ValidationError
from contracts.models import ClassifyRequest, Signals
from llm.config import LLMSettings
from llm.gateway import Gateway
from moderation.attention import decide
from moderation.classifier import classify_message
from moderation.profile import Attention, AttentionRule, Profile, ProfileStore
from registry import get_registry

async def test():
    registry = get_registry()
    assert registry.codes == ('profanity', 'negative_intensity', 'spam', 'harassment', 'politics', 'identity_attack', 'off_topic')
    async with httpx.AsyncClient() as client:
        gateway = Gateway(LLMSettings('mock', '', 'mock-v1', '', 1), client, registry)
        system = gateway.prompts.without_context
        assert system.index('- politics:') < system.index('- off_topic:')
        assert 'identity_attack, off_topic, target' in gateway.prompts.retry
        assert '## Проверка нового класса' in system
        message = ClassifyRequest(text='Это о другом', message_id='sample', profile_id='strict')
        store = ProfileStore({'strict': Profile(attention=Attention(off_topic=AttentionRule(from_level=2)))})
        verdict = await classify_message(gateway, message, store)
        assert verdict.registry_digest == registry.digest
        assert all(getattr(verdict.signals, code) == 0 for code in registry.codes)
        fields = verdict.signals.model_dump()
        profile = store.resolve('strict')
        one = Signals.model_validate({**fields, 'off_topic': 1})
        assert decide(one, message.text, profile).recommendation == 'allow'
        try:
            Signals.model_validate({**fields, 'off_topic': 2})
        except ValidationError as error:
            assert 'missing evidence for off_topic' in str(error)
        else:
            raise AssertionError('quote is required')
        evidence = [{'signal': 'off_topic', 'source_id': 'sample', 'quote': 'о другом'}]
        two = Signals.model_validate({**fields, 'off_topic': 2, 'evidence': evidence})
        two.verify_quotes(message)
        decision = decide(two, message.text, profile)
        assert decision.recommendation == 'review'
        assert decision.matched_signals == ['off_topic']

asyncio.run(test())
"""],
            env={**os.environ, "PYTHONPATH": str(ROOT / "src"),
                 "PGUARD_REGISTRY_PATH": str(self.write_registry())},
            cwd=ROOT, capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(checked.returncode, 0, checked.stderr)

    def test_invalid_registries(self):
        base = self.document["classes"]
        cases = {
            "duplicate class code": [*base, base[0]],
            "only one active class": [*base, {**FIFTH, "has_target": True}],
            "binary requires": [{**base[0], "attention_default": {"enabled": True, "from_level": 1}}, *base[1:]],
            "thresholds exceed scale maximum": [
                *base[:4], {**base[4], "attention_default": {"enabled": True, "from_level": 3}}, *base[5:],
            ],
            "off_topic.md": [*base, FIFTH],
            "1–16 active classes": [*base, *({**FIFTH, "code": f"class_{i}"} for i in range(12))],
        }
        for error, classes in cases.items():
            with self.subTest(error=error):
                self.document["classes"] = copy.deepcopy(classes)
                with self.assertRaisesRegex(ValueError, error):
                    load_registry(self.write_registry())

    def test_planned_class_does_not_need_fragment(self):
        self.document["classes"].append({**FIFTH, "status": "planned"})
        self.assertNotIn(FIFTH["code"], load_registry(self.write_registry()).codes)
