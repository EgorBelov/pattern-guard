import hashlib
import json
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from settings import env_text


DEFAULT_REGISTRY_PATH = Path(__file__).with_name('classes.json')
PROMPTS_ROOT = Path(__file__).resolve().parents[1] / 'llm' / 'prompts'
RESERVED_CODES = {'target', 'evidence', 'needs_context', 'uncertain_signals', 'stop_words', 'verify_quotes'}


class Rule(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True, strict=True)
    enabled: bool
    from_level: Annotated[int, Field(ge=1, le=3)] | None = None


class ClassDefinition(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True, strict=True)
    code: Annotated[str, Field(pattern=r'^[a-z][a-z0-9]*(?:_[a-z0-9]+)*$')]
    title: Annotated[str, Field(min_length=1)]
    scale: Literal['binary', 'ordinal_0_2', 'ordinal_0_3']
    status: Literal['mvp', 'planned']
    key_line: Annotated[str, Field(min_length=1)]
    prompt_file: Annotated[str, Field(pattern=r'^[A-Za-z0-9_][A-Za-z0-9_.-]*\.md$')]
    evidence_from: Annotated[int, Field(ge=1, le=3)]
    has_target: bool = False
    attention_default: Rule

    @property
    def max_score(self) -> int:
        return {'binary': 1, 'ordinal_0_2': 2, 'ordinal_0_3': 3}[self.scale]

    @model_validator(mode='after')
    def validate_scale(self):
        if self.code in RESERVED_CODES or hasattr(BaseModel, self.code) or self.code.startswith('model_'):
            raise ValueError(f'reserved class code: {self.code}')
        if self.scale == 'binary':
            if 'from_level' in self.attention_default.model_fields_set or self.evidence_from != 1:
                raise ValueError(f'{self.code}: binary requires evidence_from=1 and no from_level')
        elif self.attention_default.from_level is None:
            raise ValueError(f'{self.code}: ordinal requires from_level')
        elif max(self.evidence_from, self.attention_default.from_level) > self.max_score:
            raise ValueError(f'{self.code}: thresholds exceed scale maximum')
        return self


class RegistryDocument(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    version: Annotated[str, Field(min_length=1)]
    classes: list[ClassDefinition]


@dataclass(frozen=True)
class Registry:
    version: str
    digest: str
    classes: tuple[ClassDefinition, ...]
    fragments: tuple[str, ...]
    legacy_digest: str

    def select(self, codes: tuple[str, ...]) -> "Registry":
        """Keep the source snapshot identity and canonical order for a request subset."""
        if codes == self.codes:
            return self
        selected = set(codes)
        if not selected or not selected.issubset(self.codes):
            raise ValueError('invalid class selection')
        classes, fragments = zip(*((item, text) for item, text in zip(self.classes, self.fragments, strict=True)
                                   if item.code in selected))
        return replace(self, classes=classes, fragments=fragments)

    @property
    def compatible_digests(self) -> tuple[str, str]:
        # Before v2 only the JSON was recorded. Never equate two v2 revisions.
        return self.digest, self.legacy_digest

    @property
    def codes(self) -> tuple[str, ...]:
        return tuple(item.code for item in self.classes)


def load_registry(path: Path, *, snapshot: bool = False) -> Registry:
    try:
        raw = json.loads(path.read_text(encoding='utf-8'))
        document = RegistryDocument.model_validate(raw)
        codes = [item.code for item in document.classes]
        if len(set(codes)) != len(codes):
            raise ValueError('duplicate class code')
        active = tuple(item for item in document.classes if item.status == 'mvp')
        if not 1 <= len(active) <= 16:
            raise ValueError('expected 1–16 active classes')
        if sum(item.has_target for item in active) > 1:
            raise ValueError('only one active class can have has_target')
        fragments = []
        for item in active:
            local = path.parent / item.prompt_file
            bundled = PROMPTS_ROOT / 'classes' / item.prompt_file
            fragment = (local if snapshot or local.is_file() else bundled).read_text(encoding='utf-8').rstrip('\n')
            if not fragment:
                raise ValueError(f'{item.code}: empty prompt fragment')
            fragments.append(fragment)
    except (OSError, ValueError) as exc:
        raise ValueError(f'invalid class registry {path}: {exc}') from exc
    canonical = json.dumps(raw, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    legacy = hashlib.sha256(canonical.encode()).hexdigest()[:12]
    effective = json.dumps([canonical, fragments], ensure_ascii=False, separators=(',', ':'))
    digest = 'v2-' + hashlib.sha256(effective.encode()).hexdigest()[:12]
    return Registry(document.version, digest, active, tuple(fragments), legacy)


@lru_cache(maxsize=1)
def get_registry() -> Registry:
    custom = env_text('PGUARD_REGISTRY_PATH', '').strip()
    return load_registry(Path(custom) if custom else DEFAULT_REGISTRY_PATH)


@lru_cache(maxsize=1)
def registry_history() -> dict[str, Registry]:
    """Only trusted, additive predecessors can share the active v1 contracts."""
    current = get_registry()
    active = {item.code: item for item in current.classes}
    bundled = DEFAULT_REGISTRY_PATH.parent / 'archive'
    paths = sorted(bundled.glob('*/registry.json'))
    if env_text('PGUARD_REGISTRY_PATH', '').strip():
        paths.append(DEFAULT_REGISTRY_PATH)
    archive = env_text('PGUARD_REGISTRY_ARCHIVE', '').strip()
    if archive:
        root = Path(archive)
        if not root.is_dir():
            raise ValueError('PGUARD_REGISTRY_ARCHIVE must be a directory')
        archives = sorted(root.glob('*/registry.json'))
        if not archives:
            raise ValueError('no */registry.json in PGUARD_REGISTRY_ARCHIVE')
        paths.extend(archives)
    history = {}
    for path in paths:
        previous = load_registry(path, snapshot=path != DEFAULT_REGISTRY_PATH)
        if previous.digest == current.digest:
            if previous.fragments != current.fragments:
                raise ValueError('change registry version when changing archived fragments')
            continue
        compatible = all(
            item.code in active and
            (item.scale, item.evidence_from, item.has_target) ==
            (active[item.code].scale, active[item.code].evidence_from, active[item.code].has_target)
            for item in previous.classes
        )
        if not compatible:
            if path == DEFAULT_REGISTRY_PATH or bundled in path.parents:
                continue
            raise ValueError(f'incompatible registry archive: {path}')
        if previous.digest in history and history[previous.digest] != previous:
            raise ValueError(f'ambiguous registry archive: {path}')
        history[previous.digest] = previous
    for previous in list(history.values()):
        if previous.legacy_digest in current.compatible_digests:
            continue
        if previous.legacy_digest in history and history[previous.legacy_digest] != previous:
            raise ValueError('ambiguous legacy registry digest')
        history[previous.legacy_digest] = previous
    return history
