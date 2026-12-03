from dataclasses import dataclass
from pathlib import Path

from registry import Registry, get_registry


PROMPT_VERSION = "2"
GUARDED_PROMPT_VERSION = "3"


@dataclass(frozen=True)
class Prompts:
    with_context: str
    without_context: str
    retry: str
    version: str = PROMPT_VERSION

    def system(self, has_context: bool) -> str:
        return self.with_context if has_context else self.without_context

    def for_request(self, has_context: bool, retry_format: bool = False) -> str:
        system = self.system(has_context)
        return f"{system}\n{self.retry}" if retry_format else system


def join_ru(items: list[str]) -> str:
    return ' и '.join(filter(None, (', '.join(items[:-1]), items[-1]))) if items else ''


def render_system(template: str, registry: Registry) -> str:
    classes = registry.classes
    target = next((item.code for item in classes if item.has_target), None)
    immediately = [item.code for item in classes if item.evidence_from == 1]
    higher = [f'{item.code} {item.evidence_from}–3' for item in classes if item.evidence_from > 1]
    rules = []
    if immediately:
        rules.append('каждого ненулевого ' + join_ru(immediately))
    if higher:
        rules.append(('для\n  ' if immediately else '') + join_ru(higher))
    optional = [
        f'{item.title.lower().removeprefix("уровень ")} уровня 0–{item.evidence_from - 1}'
        for item in classes if item.evidence_from > 1
    ]
    values = {
        'CLASS_INTRO': f'{"четырём" if len(classes) == 4 else len(classes)} сигналам: '
                       + join_ru([item.title.lower() for item in classes]),
        'CLASS_KEYS': '\n'.join(f'- {item.code}: {item.key_line};' for item in classes),
        'CLASS_SECTIONS': '\n\n'.join(registry.fragments),
        'TARGET_REQUIREMENT': (
            f'null, если {target} = 0, и только в этом случае. Иначе одно из:'
            if target else 'Всегда null: ни один класс не использует target.'
        ),
        'EVIDENCE_LIMIT': str(max(8, len(classes))),
        'EVIDENCE_REQUIREMENTS': ' и '.join(rules),
        'NO_EVIDENCE_REQUIREMENTS': 'Для ' + join_ru([*optional, 'нулевых сигналов']),
    }
    for key, value in values.items():
        template = template.replace('{{' + key + '}}', value)
    return template


def load_prompts(registry: Registry | None = None, *, prompt_injection_guard: bool = False) -> Prompts:
    folder = Path(__file__).with_name(f"v{PROMPT_VERSION}")

    def read(name: str) -> str:
        return (folder / name).read_text(encoding="utf-8").rstrip("\n")

    base = render_system(read("system.md"), registry if registry is not None else get_registry())
    version = PROMPT_VERSION
    if prompt_injection_guard:
        version = GUARDED_PROMPT_VERSION
        guard = folder.with_name(f"v{version}") / "injection-guard.md"
        base = f"{base}\n\n{guard.read_text(encoding='utf-8').rstrip()}"
    return Prompts(
        with_context=f"{base}\n\n{read('with-context.md')}",
        without_context=f"{base}\n\n{read('without-context.md')}",
        retry=read("format-retry.md"),
        version=version,
    )
