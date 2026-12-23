from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Literal

from registry import Registry, get_registry
from registry.loader import DEFAULT_REGISTRY_PATH


Mode = Literal['standard', 'routing', 'refinement', 'scores', 'single-pass']
PROMPT_VERSION = '34'
GUARDED_PROMPT_VERSION = '35'
ROUTING_PROMPT_VERSION = '36'
GUARDED_ROUTING_PROMPT_VERSION = '37'
REFINEMENT_PROMPT_VERSION = '38'
GUARDED_REFINEMENT_PROMPT_VERSION = '39'
SCORES_PROMPT_VERSION = '40'
GUARDED_SCORES_PROMPT_VERSION = '41'
SINGLE_PASS_PROMPT_VERSION = '42'
VERSIONS = {
    'standard': (PROMPT_VERSION, GUARDED_PROMPT_VERSION),
    'routing': (ROUTING_PROMPT_VERSION, GUARDED_ROUTING_PROMPT_VERSION),
    'refinement': (REFINEMENT_PROMPT_VERSION, GUARDED_REFINEMENT_PROMPT_VERSION),
    'scores': (SCORES_PROMPT_VERSION, GUARDED_SCORES_PROMPT_VERSION),
    'single-pass': (SINGLE_PASS_PROMPT_VERSION, SINGLE_PASS_PROMPT_VERSION),
}
ROOT = Path(__file__).parent


@dataclass(frozen=True)
class Prompts:
    with_context: str
    without_context: str
    retry: str
    version: str

    def system(self, has_context: bool) -> str:
        return self.with_context if has_context else self.without_context

    def for_request(self, has_context: bool, retry_format: bool = False) -> str:
        system = self.system(has_context)
        return f'{system}\n{self.retry}' if retry_format and self.retry else system


@lru_cache(maxsize=32)
def fragment(name: str) -> str:
    return (ROOT / name).read_text(encoding='utf-8').rstrip('\n')


@lru_cache(maxsize=1)
def legacy_scales() -> dict[str, str]:
    # The pinned v3 definitions embed output instructions. Match whole snapshots, never custom prose.
    archive = DEFAULT_REGISTRY_PATH.parent / 'archive/v3'
    return {(archive / name).read_text(encoding='utf-8').rstrip('\n'): fragment('classes/' + name)
            for name in ('politics.md', 'identity_attack.md')}


def evidence_rules(registry: Registry) -> str:
    lines = [fragment('output/evidence.md'), f'Максимум элементов: {max(8, len(registry.classes))}.']
    for item in registry.classes:
        lines.append(f'- {item.code}: цитата обязательна при оценке от {item.evidence_from}.')
    return '\n'.join(lines)


def load_prompts(registry: Registry | None = None, *, prompt_injection_guard: bool = False,
                 mode: Mode = 'standard') -> Prompts:
    registry = registry or get_registry()
    guarded = prompt_injection_guard or mode == 'single-pass'
    version = VERSIONS[mode][guarded]
    routing = mode in ('routing', 'refinement', 'single-pass')
    fields = [f'- {item.code}: {item.key_line};' for item in registry.classes]
    target = next((item.code for item in registry.classes if item.has_target), None)
    if mode != 'scores':
        fields.extend([
            '- target: null или строка по правилу ниже;' if target else '- target: всегда null;',
            '- evidence: массив цитат-доказательств;',
            '- needs_context: true, если для оценки не хватает сведений, иначе false;',
        ])
    if routing:
        fields.append('- uncertain_signals: массив кодов спорных классов;')
    parts = [fragment('system.md'), '\n'.join(fields)]
    if guarded:
        parts.append(fragment('injection-guard.md'))
    if mode == 'scores':
        parts.append(fragment('modes/scores-only.md'))
        scales = legacy_scales()
        parts.extend(scales.get(text, text) for text in registry.fragments)
        system = '\n\n'.join(parts)
        return Prompts(system, system, '', version)

    parts.extend(registry.fragments)
    if target:
        parts.append(fragment('output/target.md').format(code=target))
    parts.append(evidence_rules(registry))
    tail = [fragment('context/policy.md')]
    if routing:
        tail.append(fragment('modes/routing.md'))
    if mode in ('refinement', 'single-pass'):
        tail.append(fragment(f'modes/{mode}.md'))
    retry = ''
    if mode == 'standard':
        retry = fragment('output/format-retry.md').format(
            fields=', '.join((*registry.codes, 'target', 'evidence', 'needs_context')))
    elif mode == 'routing':
        retry = fragment('output/routing-retry.md')

    def assemble(context: str) -> str:
        return '\n\n'.join((*parts, fragment(f'context/{context}.md'), *tail))

    return Prompts(assemble('with-context'), assemble('without-context'), retry, version)
