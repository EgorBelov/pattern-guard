#!/usr/bin/env python3
"""Compare a baseline and static ICL on a copy of the same annotated workbook."""

import argparse
import asyncio
import hashlib
import json
import re
from collections import Counter
from dataclasses import dataclass, replace
from itertools import permutations
from pathlib import Path

import httpx
from settings import load_config

from contracts.models import ClassifyRequest, Verdict
from llm.config import LLMSettings
from llm.gateway import Gateway, InvalidModelOutput, ProviderFailure
from llm.prompts import Prompts
from llm.prompts.archive.v33.builder import render_system
from moderation.classifier import classify_message
from moderation.profile import ProfileStore, normalize

from icl_workbook import SCORES, PilotRow, append_sheets, load_pilot, new_xlsx, preflight, result_sheets


ROOT = Path(__file__).resolve().parents[1]
FIVE_CLASS_PROMPT_VERSION = '4'
ICL_VERSION = '10'
ICL_VERSIONS = (ICL_VERSION, '11', '13')
POLITICS_ICL_VERSION = '13'
REVISED_POLITICS_VERSIONS = {'14': '15', '16': '17'}
SMALL_PILOT = (
    ('Травля 1', 6), ('Травля 2+', 6), ('Негатив 2–3 без остальных нарушений', 4),
    ('Все четыре оценки 0', 4), ('Спам без травли', 2), ('Мат без травли и спама', 2),
)
DETAIL = 'ICL — сравнение'
SUMMARY = 'ICL — итог'
LABEL_FIELDS = (*SCORES, 'recommendation')
FATAL = {'provider_http_401', 'provider_http_402', 'provider_http_403', 'provider_http_429'}


@dataclass(frozen=True)
class Outcome:
    status: str
    verdict: Verdict | None = None

    def value(self, field: str):
        if self.verdict is None:
            return None
        if field == 'recommendation':
            return int(self.verdict.recommendation == 'review')
        return getattr(self.verdict.signals, field)


def expected(row: PilotRow, field: str) -> int | None:
    if row.excluded is not None:
        return None
    if field != 'recommendation':
        return row.labels.get(field)
    attention = ('profanity', 'spam', 'harassment')
    if all(name in row.labels for name in attention):
        return int(any(row.labels[name] > 0 for name in attention))
    return None


def delta(truth, a, b) -> str:
    if truth is None:
        return 'нет ручной оценки'
    if a is None or b is None:
        return 'нет пары ответов'
    if a == truth:
        return 'без ошибки' if b == truth else 'новая ошибка'
    return 'исправлено' if b == truth else 'ошибка в обоих'


def select_small_pilot(rows: list[PilotRow]) -> list[PilotRow]:
    groups = [[] for _ in SMALL_PILOT]
    ranked = sorted(rows, key=lambda row: hashlib.sha256(f'icl-small-v1:{row.id}'.encode()).digest())
    for row in ranked:
        labels = row.labels
        if row.excluded is not None or not {'harassment', 'negative_intensity', 'spam', 'profanity'} <= labels.keys():
            continue
        harassment, negative, spam, profanity = (labels[k] for k in ('harassment', 'negative_intensity', 'spam', 'profanity'))
        if harassment == 1:
            groups[0].append(row)
        elif harassment >= 2:
            groups[1].append(row)
        elif spam:
            groups[4].append(row)
        elif profanity:
            groups[5].append(row)
        elif negative >= 2:
            groups[2].append(row)
        elif negative == 0:
            groups[3].append(row)
    selected = []
    for group, (title, count) in zip(groups, SMALL_PILOT, strict=True):
        if len(group) < count:
            raise ValueError(f'В группе «{title}» недостаточно строк: {len(group)} из {count}')
        selected.extend(group[:count])
    selected_ids = {row.id for row in selected}
    return [row for row in ranked if row.id in selected_ids]


def with_examples(variant: Gateway, base: Gateway, seed: str, version: str) -> Gateway:
    variant.prompts = replace(variant.prompts, version=version,
                              with_context=f'{base.prompts.with_context}\n\n{seed}',
                              without_context=f'{base.prompts.without_context}\n\n{seed}')
    return variant


def archived_prompts(registry, version):
    archive = ROOT / 'src/llm/prompts/archive'
    def read(name):
        return (archive / name).read_text(encoding='utf-8').rstrip('\n')

    system = render_system(read('v2/system.md'), registry)
    return Prompts(with_context=system + '\n\n' + read('v2/with-context.md'),
                   without_context=system + '\n\n' + read('v2/without-context.md'),
                   retry=render_system(read('v4/format-retry.md'), registry), version=version)


def gateways(
    settings: LLMSettings, client: httpx.AsyncClient, seed: str, *, icl_version: str = ICL_VERSION,
    revised_politics: str | None = None, politics_version: str = '14',
) -> tuple[Gateway, Gateway]:
    base, icl = Gateway(settings, client), Gateway(settings, client)
    if (settings.prompt_injection_guard or settings.refinement_enabled
            or base.registry.version != '2' or tuple(base.registry.codes) != tuple(SCORES)):
        raise ValueError('Для старого эксперимента задайте PGUARD_REGISTRY_PATH=src/llm/prompts/archive/v4/registry.json')
    base.prompts = archived_prompts(base.registry, FIVE_CLASS_PROMPT_VERSION)
    if revised_politics is not None:
        if icl_version != POLITICS_ICL_VERSION:
            raise ValueError('Уточнённая инструкция рассчитана на набор примеров v13')
        fragments = tuple(revised_politics if item.code == 'politics' else fragment for item, fragment in
                          zip(base.registry.classes, base.registry.fragments, strict=True))
        experimental_registry = replace(base.registry, fragments=fragments)
        base.prompts = archived_prompts(experimental_registry, politics_version)
        icl_version = REVISED_POLITICS_VERSIONS[politics_version]
    return base, with_examples(icl, base, seed, icl_version)


async def collect(rows: list[PilotRow], variants: tuple[Gateway, ...], concurrency: int = 4) -> dict:
    profiles = ProfileStore()  # Built-in default: level 0 off, no stop lists.
    eligible = [row for row in rows if row.excluded is None]
    stop = asyncio.Event()
    results = {}
    orders = tuple(permutations(range(len(variants))))

    async def process_row(index, row):
        message = ClassifyRequest(message_id=row.id, text=row.text, context_expected=False)
        outcomes = [Outcome('не запускался') for _ in variants]
        # Cycle all orders so each arm appears equally often in each position.
        for variant in orders[index % len(orders)]:
            if stop.is_set():
                break
            try:
                verdict = await classify_message(variants[variant], message, profiles, all_classes=True)
            except InvalidModelOutput:
                outcomes[variant] = Outcome('invalid_model_output')
            except ProviderFailure as exc:
                status = f'{exc.code}_{exc.timeout_source}' if exc.timeout_source is not None else exc.code
                outcomes[variant] = Outcome(status)
                if exc.code in FATAL:
                    stop.set()
            else:
                outcomes[variant] = Outcome('ok', verdict)
        return row.id, tuple(outcomes)

    for start in range(0, len(eligible), concurrency):
        batch = eligible[start:start + concurrency]
        results.update(await asyncio.gather(*(process_row(start + i, row) for i, row in enumerate(batch))))
        if stop.is_set() or len(results) % 40 < concurrency or len(results) == len(eligible):
            print(f'Обработано строк: {len(results)} / {len(eligible)}', flush=True)
        if stop.is_set():
            break
    return results


async def run_comparison(
    rows: list[PilotRow], settings: LLMSettings, seed: str, *, icl_version: str = ICL_VERSION,
    revised_politics: str | None = None, politics_version: str = '14', transport: httpx.AsyncBaseTransport | None = None,
):
    async with httpx.AsyncClient(timeout=settings.timeout, trust_env=False, transport=transport) as client:
        variants = gateways(settings, client, seed, icl_version=icl_version,
                            revised_politics=revised_politics, politics_version=politics_version)
        outcomes = await collect(rows, variants, concurrency=min(4, settings.max_concurrency))
        return outcomes, tuple(item.stats.snapshot() for item in variants)


def tables(rows, results, stats, metadata) -> dict[str, list[list]]:
    detail = [['ID', 'Реплика', 'Исключение', 'A · статус', 'B · статус', 'A · JSON ответа', 'B · JSON ответа',
               *[label for field in LABEL_FIELDS for label in (
                   f'{field} · человек', f'{field} · A', f'{field} · B', f'{field} · изменение',
               )]]]
    summary = [['Критерий', 'Значение / A', 'B'], *[[k, v] for k, v in metadata.items()]]
    paired_status = [Counter(), Counter()]
    metric = {name: Counter() for name in LABEL_FIELDS}
    politics_matrix = [Counter(), Counter()]
    for row in rows:
        a, b = results.get(row.id, (Outcome('не запускался'), Outcome('не запускался')))
        if row.excluded is None:
            for i, outcome in enumerate((a, b)):
                paired_status[i][outcome.status] += 1
        serialized = [outcome.verdict.model_dump_json() if outcome.verdict is not None else None for outcome in (a, b)]
        values = [row.id, row.text, row.excluded, a.status, b.status, *serialized]
        for field in LABEL_FIELDS:
            truth, left, right = expected(row, field), a.value(field), b.value(field)
            change = delta(truth, left, right)
            values.extend((truth, left, right, None if row.excluded else change))
            if truth is not None and left is not None and right is not None:
                count = metric[field]
                count['n'] += 1
                count[change] += 1
                if field == 'politics':
                    politics_matrix[0][truth, left] += 1
                    politics_matrix[1][truth, right] += 1
                for label, score in (('A', left), ('B', right)):
                    count[f'{label} exact'] += int(score == truth)
                    count[f'{label} fp'] += int(score > 0 and truth == 0)
                    count[f'{label} fn'] += int(score == 0 and truth > 0)
        detail.append(values)
    counts = preflight(rows)
    summary.extend([['Строк на листе сравнения', counts['rows']], ['Допущено к сравнению', counts['eligible']],
                    *[[f'Исключено: {k}', v] for k, v in counts['excluded'].items()],
                    ['Проверочная выборка', 'Ручные значения из обоих листов по ID; формулы не считаются разметкой'],
                    ['Рекомендация', '0 = allow, 1 = review; эталон по мату, спаму и травле для default'],
                    ['Политическая тематика', 'Если нет ручных меток, сравнение качества не рассчитывается'], []])
    for status in sorted(paired_status[0].keys() | paired_status[1].keys()):
        summary.append([f'Ответы: {status}', paired_status[0][status], paired_status[1][status]])
    for title, key in (('Вызовы модели', 'model_calls'), ('Повторы формата', 'format_retries')):
        summary.append([title, *[item.get(key) for item in stats]])
    for title, key in (('Известные входные токены', 'prompt_tokens'), ('Известные выходные токены', 'completion_tokens')):
        summary.append([title, *[item.get('tokens', {}).get(key) for item in stats]])
    summary.append(['p95 HTTP-вызова, мс', *[item.get('latency_ms', {}).get('p95') for item in stats]])
    costs = []
    for arm in (0, 1):
        verdicts = [pair[arm].verdict for pair in results.values()]
        costs.append(sum(v.estimated_cost_usd for v in verdicts) if len(verdicts) == counts['eligible'] and verdicts
                     and all(v is not None and v.estimated_cost_usd is not None for v in verdicts) else None)
    summary.append(['Оценка стоимости USD (полный прогон)', *costs])
    summary.extend([[], ['Поле', 'Пар с ручной оценкой', 'A · точно', 'B · точно', 'ICL исправил', 'ICL добавил ошибку',
                         'A · ложные срабатывания', 'B · ложные срабатывания', 'A · пропуски', 'B · пропуски']])
    for name in LABEL_FIELDS:
        c = metric[name]
        summary.append([name, c['n'], *[c[key] if c['n'] else None for key in (
            'A exact', 'B exact', 'исправлено', 'новая ошибка', 'A fp', 'B fp', 'A fn', 'B fn',
        )]])
    if metric['politics']['n']:
        levels = range(SCORES['politics'] + 1)
        summary.extend([[], ['Политика: ручная оценка → оценка модели', 'A', 'B']])
        summary.extend([f'{human} → {predicted}', *[matrix[human, predicted] for matrix in politics_matrix]]
                       for human in levels for predicted in levels)
    return {DETAIL: detail, SUMMARY: summary}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input', type=Path, required=True)
    parser.add_argument('--output', type=new_xlsx, required=True, help='новый XLSX; исходник не меняется')
    parser.add_argument('--icl-version', choices=ICL_VERSIONS,
                        help='набор примеров B: 10 — травля (по умолчанию); 11 — все классы; 13 — политика')
    parser.add_argument('--revise-politics', nargs='?', const='14', choices=REVISED_POLITICS_VERSIONS,
                        metavar='{14,16}', help='инструкция politics для обоих вариантов; без номера — v14')
    parser.add_argument('--allow-ellipsis-variant', action='store_true',
                        help='на листах допускается отличие только между … и ...')
    parser.add_argument('--small-pilot', action='store_true', help='выбрать 24 строки по ручным меткам')
    parser.add_argument('--run', action='store_true', help='отправить реплики внешнему провайдеру; без флага только шаблон')
    args = parser.parse_args()
    rows = load_pilot(args.input, allow_ellipsis_variant=args.allow_ellipsis_variant)
    source_row_count = len(rows)
    if args.small_pilot:
        try:
            rows = select_small_pilot(rows)
        except ValueError as exc:
            parser.error(str(exc))
    icl_version = args.icl_version or (POLITICS_ICL_VERSION if args.revise_politics else ICL_VERSION)
    if args.revise_politics and icl_version != POLITICS_ICL_VERSION:
        parser.error('--revise-politics требует примеры v13')
    revised_politics = (Path(__file__).with_name(f'politics-v{args.revise_politics}.md').read_text(encoding='utf-8').strip()
                        if args.revise_politics else None)
    seed = Path(__file__).with_name(f'icl-v{icl_version}.md').read_text(encoding='utf-8').strip()
    examples = {normalize(text) for text in re.findall(r'^- «([^»]+)»', seed, re.M)}
    if not examples:
        raise ValueError('Не найдены размеченные примеры в файле ICL')
    for row in rows:
        if row.excluded is None:
            ClassifyRequest(message_id=row.id, text=row.text, context_expected=False)
            if normalize(row.text) in examples:
                raise ValueError('Проверочная реплика совпала с примером ICL')
    counts = preflight(rows)
    print(json.dumps(counts, ensure_ascii=False))
    results, stats = {}, ({}, {})
    metadata = {'Статус': 'шаблон: модель не запускалась',
                'Версия промпта A': args.revise_politics or FIVE_CLASS_PROMPT_VERSION,
                'Версия промпта B': REVISED_POLITICS_VERSIONS[args.revise_politics] if args.revise_politics else icl_version,
                'Число примеров B': len(examples),
                'SHA-256 примеров': hashlib.sha256(seed.encode()).hexdigest(),
                'SHA-256 исходной книги': hashlib.sha256(args.input.read_bytes()).hexdigest()}
    if revised_politics is not None:
        metadata['SHA-256 инструкции politics'] = hashlib.sha256(revised_politics.encode()).hexdigest()
    if args.allow_ellipsis_variant:
        metadata['Допущенное отличие текста'] = 'только … ↔ ...'
    if args.small_pilot:
        metadata.update({'Выборка': 'малый пилот v1: фиксированный отбор по ручным меткам, не реальный поток',
                         'Строк в исходнике': source_row_count,
                         **{f'Страта: {title}': amount for title, amount in SMALL_PILOT}})
    if args.run:
        load_config(ROOT)
        settings = replace(LLMSettings.from_env(), prompt_injection_guard=False, refinement_enabled=False)
        if settings.provider == 'mock':
            parser.error('--run требует настроенного внешнего провайдера')
        metadata.update({'Статус': 'внешний прогон', 'Провайдер': settings.provider, 'Модель': settings.model,
                         'Reasoning effort': settings.reasoning_effort, 'Температура': settings.temperature,
                         'Top P': settings.top_p, 'Максимум токенов': settings.max_tokens,
                         'Формат вывода': settings.structured_output, 'Режим': 'без каскада, без контекста, без кэша',
                         'Защита от инъекций': 'off в обоих вариантах', 'Профиль': 'встроенный default',
                         'Таймаут HTTPX и шлюза, с': settings.timeout})

        results, stats = asyncio.run(run_comparison(rows, settings, seed, icl_version=icl_version,
                                                   revised_politics=revised_politics,
                                                   politics_version=args.revise_politics or '14'))
    append_sheets(args.input, args.output, result_sheets(tables(rows, results, stats, metadata), detail=DETAIL))
    print(args.output)
    return int(args.run and any(
        row.id not in results or any(result.verdict is None for result in results[row.id])
        for row in rows if row.excluded is None
    ))


if __name__ == '__main__':
    raise SystemExit(main())
