from dataclasses import dataclass
from pathlib import Path

from registry import Registry, get_registry


PROMPT_VERSION = "4"
GUARDED_PROMPT_VERSION = "5"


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
    higher = [f'{item.code} {item.evidence_from}–{item.max_score}' for item in classes if item.evidence_from > 1]
    rules = []
    if immediately:
        rules.append('каждого ненулевого ' + join_ru(immediately))
    if higher:
        rules.append(('для\n  ' if immediately else '') + join_ru(higher))
    optional = [
        f'{item.title.lower().removeprefix("уровень ")} уровня 0–{item.evidence_from - 1}'
        for item in classes if item.evidence_from > 1
    ]
    class_count = {4: "четырём", 5: "пяти"}.get(len(classes), len(classes))
    values = {
        'CLASS_INTRO': f'{class_count} сигналам: '
                       + join_ru([item.title.lower() for item in classes]),
        'CLASS_KEYS': '\n'.join(f'- {item.code}: {item.key_line};' for item in classes),
        'CLASS_NAMES': ', '.join(registry.codes),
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
    root = Path(__file__).parent
    registry = registry if registry is not None else get_registry()

    def read(version: str, name: str) -> str:
        return (root / f"v{version}" / name).read_text(encoding="utf-8").rstrip("\n")

    # The system template and context variants are unchanged from v2.
    base = render_system(read("2", "system.md"), registry)
    version = PROMPT_VERSION
    if prompt_injection_guard:
        version = GUARDED_PROMPT_VERSION
        base = f"{base}\n\n{read(version, 'injection-guard.md')}"
    return Prompts(
        with_context=f"{base}\n\n{read('2', 'with-context.md')}",
        without_context=f"{base}\n\n{read('2', 'without-context.md')}",
        retry=render_system(read(PROMPT_VERSION, "format-retry.md"), registry),
        version=version,
    )
