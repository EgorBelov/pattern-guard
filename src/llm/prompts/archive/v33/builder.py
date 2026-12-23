from dataclasses import dataclass, replace
from pathlib import Path

from registry import Registry, get_registry


PROMPT_VERSION = "28"
GUARDED_PROMPT_VERSION = "29"
ROUTING_PROMPT_VERSION = "30"
GUARDED_ROUTING_PROMPT_VERSION = "31"
REFINEMENT_PROMPT_VERSION = "32"
GUARDED_REFINEMENT_PROMPT_VERSION = "33"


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
    class_count = {4: "четырём", 5: "пяти", 6: "шести"}.get(len(classes), len(classes))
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


def read_fragment(name: str) -> str:
    return Path(__file__).with_name(name).read_text(encoding="utf-8").rstrip("\n")


def load_prompts(registry: Registry | None = None, *, prompt_injection_guard: bool = False) -> Prompts:
    registry = registry if registry is not None else get_registry()
    base = render_system(read_fragment("system.md"), registry)
    version = PROMPT_VERSION
    if prompt_injection_guard:
        version = GUARDED_PROMPT_VERSION
        base = f"{base}\n\n{read_fragment('injection-guard.md')}"
    policy = read_fragment("context-policy.md")
    return Prompts(
        with_context=f"{base}\n\n{read_fragment('with-context.md')}\n\n{policy}",
        without_context=f"{base}\n\n{read_fragment('without-context.md')}\n\n{policy}",
        retry=render_system(read_fragment("format-retry.md"), registry),
        version=version,
    )


def with_routing(prompts: Prompts, *, guarded: bool, refinement: bool = False) -> Prompts:
    addendum = read_fragment("routing.md")
    if refinement:
        version = GUARDED_REFINEMENT_PROMPT_VERSION if guarded else REFINEMENT_PROMPT_VERSION
        focus = read_fragment("refinement.md")
        addendum += f"\n\n{focus}"
    else:
        version = GUARDED_ROUTING_PROMPT_VERSION if guarded else ROUTING_PROMPT_VERSION
    retry = read_fragment("routing-format-retry.md")
    return replace(
        prompts, version=version, retry=retry,
        with_context=f"{prompts.with_context}\n\n{addendum}",
        without_context=f"{prompts.without_context}\n\n{addendum}",
    )


SCORES_PROMPT_VERSION = "24"
GUARDED_SCORES_PROMPT_VERSION = "25"


def scores_prompt(registry: Registry, guarded: bool) -> str:
    """Reuse the active scales, removing the two inline quote requirements."""
    system = render_system(read_fragment("scores-only.md"), registry)
    system = system.replace("Для 1 или 2 нужна цитата из проверяемой реплики. ", "")
    system = system.replace(
        "При ненулевой оценке процитируй из message.text фрагмент, доказывающий сам\n"
        "выпад по признаку. Одного названия группы в цитате недостаточно. ", "",
    )
    if guarded:
        guard = read_fragment("injection-guard.md").replace(" и подтверждающими их цитатами", "")
        system += f"\n\n{guard}"
    return system


def single_pass_prompts(registry: Registry) -> Prompts:
    system = "\n\n".join((
        render_system(read_fragment("system.md"), registry), read_fragment("injection-guard.md"),
        read_fragment("routing.md"), read_fragment("single-pass.md"),
    ))
    return Prompts(with_context=system, without_context=system, retry=read_fragment("routing-format-retry.md"),
                   version="27")
