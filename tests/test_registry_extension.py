import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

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

    def test_asgi_and_worker_load_the_same_dotenv_registry(self):
        self.document["version"] = "custom"
        path = self.write_registry()
        (self.folder / ".env").write_text(f"PGUARD_REGISTRY_PATH={path}\n", encoding="utf-8")
        (self.folder / "main.py").write_bytes((ROOT / "main.py").read_bytes())
        (self.folder / "src").mkdir()
        (self.folder / "src/settings.py").write_bytes((ROOT / "src/settings.py").read_bytes())
        for entry in ("import main", "from settings import load_config; load_config(); import worker.runner"):
            script = (entry +
                      "; from contracts.models import REGISTRY; print(REGISTRY.digest)")
            result = subprocess.run([sys.executable, "-c", script], cwd=self.folder,
                                    env={"PYTHONPATH": os.pathsep.join(("src", str(ROOT / "src"))), "LLM_PROVIDER": "mock"},
                                    capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), load_registry(path).digest)

    def test_fragment_change_changes_only_effective_digest(self):
        path = self.write_registry()
        before = load_registry(path)
        (self.folder / before.classes[0].prompt_file).write_text("New definition", encoding="utf-8")
        after = load_registry(path)
        self.assertIn(before.legacy_digest, after.compatible_digests)
        self.assertNotIn(before.digest, after.compatible_digests)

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
    from registry.loader import DEFAULT_REGISTRY_PATH, load_registry
    assert registry.codes == (*load_registry(DEFAULT_REGISTRY_PATH).codes, 'off_topic')
    async with httpx.AsyncClient() as client:
        gateway = Gateway(LLMSettings('mock', '', 'mock-v1', '', 1), client, registry)
        system = gateway.prompts.without_context
        assert system.index('- politics:') < system.index('- off_topic:')
        assert 'off_topic, target' in gateway.prompts.retry
        assert '## Проверка нового класса' in system
        message = ClassifyRequest(text='Это о другом', message_id='sample', profile_id='strict')
        store = ProfileStore({'strict': Profile(attention=Attention(off_topic=AttentionRule(from_level=2)))})
        verdict = await classify_message(gateway, message, store)
        assert verdict.registry_digest == registry.digest
        assert verdict.signals.off_topic == 0 and verdict.signals.politics is None
        verdict = await classify_message(gateway, message, store, all_classes=True)
        assert all(getattr(verdict.signals, code) == 0 for code in registry.codes)
        from storage.queue.codec import decode_job_result
        from uuid import uuid4
        from unittest.mock import AsyncMock, MagicMock
        from storage.postgres import Storage
        batch = []
        for schema in ("7", "8", "9"):
            old = verdict.model_dump(mode="json")
            old.update(schema_version=schema, registry_digest="previous")
            del old["signals"]["off_topic"]
            if schema == "9":
                old.update(provider="gigachat", fallback="response_filter")
                old["signals"] = {k: v for k, v in old["signals"].items() if k in registry.codes}
            row = dict(job_id=uuid4(), version=1, attempts=1, status="completed", is_current=True,
                       message_id="sample", verdict=old, error=None)
            assert decode_job_result(row).verdict.signals.off_topic is None
            batch.append({**row, "verdict": old.copy()})
            old["registry_digest"] = registry.digest
            try:
                decode_job_result(row)
            except ValidationError:
                pass
            else:
                raise AssertionError("current registry requires all scores")
        storage = MagicMock()
        conn = AsyncMock()
        storage.pool.connection.return_value.__aenter__.return_value = conn
        conn.execute.return_value.fetchall.return_value = batch
        results = await Storage.results(storage, "tenant", "integration", [r["job_id"] for r in batch])
        assert len(results) == 3 and all(r.verdict.signals.off_topic is None for r in results.values())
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

    def test_archive_requires_frozen_fragments_and_compatible_scales(self):
        from registry import registry_history

        folder = self.folder / "older"
        folder.mkdir()
        path = folder / "registry.json"
        self.document["version"] = "previous"
        self.document["classes"] = self.document["classes"][:1]
        path.write_text(json.dumps(self.document))
        self.addCleanup(registry_history.cache_clear)
        with patch.dict(os.environ, PGUARD_REGISTRY_ARCHIVE=str(self.folder)):
            registry_history.cache_clear()
            with self.assertRaisesRegex(ValueError, "profanity.md"):
                registry_history()
            (folder / "profanity.md").write_text("Архивное определение")
            self.assertEqual(registry_history()[load_registry(path).digest].fragments, ("Архивное определение",))
            registry_history.cache_clear()
            self.document["classes"][0].update(scale="ordinal_0_3", attention_default=dict(enabled=True, from_level=2))
            path.write_text(json.dumps(self.document))
            with self.assertRaisesRegex(ValueError, "incompatible registry"):
                registry_history()

    def test_planned_class_does_not_need_fragment(self):
        self.document["classes"].append({**FIFTH, "status": "planned"})
        self.assertNotIn(FIFTH["code"], load_registry(self.write_registry()).codes)
