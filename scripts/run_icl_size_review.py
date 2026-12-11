#!/usr/bin/env python3
"""Compare 0, 4 and 8 fixed examples on the same annotated 300-case workbook."""

import argparse
import asyncio
import hashlib
import json
import re
from collections import Counter
from dataclasses import replace
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory

import httpx
from dotenv import load_dotenv

from contracts.models import ClassifyRequest
from llm.config import LLMSettings
from llm.gateway import Gateway
from moderation.profile import normalize

from icl_workbook import SCORES, PilotRow, append_sheets, load_pilot, preflight, result_sheets
from run_icl_review import (
    DETAIL, FIVE_CLASS_PROMPT_VERSION, LABEL_FIELDS, ROOT, SUMMARY, Outcome, collect, expected, gateways, with_examples,
)


ARMS = ('A · без ICL', 'B · 4 примера', 'C · 8 примеров')
COMPACT_VERSION = '12'
FULL_VERSION = '11'
# One pair of positive signals shares an example: harassment and negativity.
# The other three show profanity without negativity, politics without harassment, and spam.
COMPACT_BLOCKS = (2, 4, 6, 7)  # 1-based positions within v11, in the same order.


def example_blocks(full: str) -> tuple[str, set[str]]:
    header, instructions, *blocks = full.split('\n\n')
    messages = [re.findall(r'^- «([^»]+)»$', block, re.M) for block in blocks]
    if len(blocks) != 8 or any(len(m) != 1 for m in messages):
        raise ValueError('Ожидалось восемь блоков примеров v11')
    compact = '\n\n'.join([header, instructions, *(blocks[index - 1] for index in COMPACT_BLOCKS)])
    examples = {normalize(m[0]) for m in messages}
    if len(examples) != 8:
        raise ValueError('В наборе примеров есть дубликаты')
    return compact, examples


def check_rows(rows: list[PilotRow], allow_missing_profanity: str | None, examples: set[str]) -> None:
    for row in rows:
        if row.excluded is not None:
            raise ValueError(f'{row.id}: {row.excluded}')
        missing = SCORES.keys() - row.labels.keys()
        if missing and not (row.id == allow_missing_profanity and missing == {'profanity'}):
            raise ValueError(f'{row.id}: отсутствуют ручные метки {", ".join(sorted(missing))}')
        ClassifyRequest(message_id=row.id, text=row.text, context_expected=False)
        if normalize(row.text) in examples:
            raise ValueError(f'{row.id}: проверочная реплика совпала с примером ICL')


async def run_comparison(rows, settings, compact, full, *, transport=None):
    async with httpx.AsyncClient(timeout=settings.timeout, trust_env=False, transport=transport) as client:
        plain, expanded = gateways(settings, client, full, icl_version=FULL_VERSION)
        short = with_examples(Gateway(settings, client), plain, compact, COMPACT_VERSION)
        variants = (plain, short, expanded)
        results = await collect(rows, variants, concurrency=min(4, settings.max_concurrency))
        return results, tuple(variant.stats.snapshot() for variant in variants)


def tables(rows, results, stats, metadata):
    detail = [['ID', 'Реплика', *[f'{arm} · статус' for arm in ARMS], *[f'{arm} · JSON ответа' for arm in ARMS],
               *[label for field in LABEL_FIELDS for label in (f'{field} · человек', *(f'{field} · {arm}' for arm in ARMS))]]]
    summary = [['Критерий', *ARMS], *[[key, val] for key, val in metadata.items()], []]
    statuses = [Counter() for _ in ARMS]
    matched = []
    default = tuple(Outcome('не запускался') for _ in ARMS)
    for row in rows:
        arms = results.get(row.id, default)
        for status, arm in zip(statuses, arms, strict=True):
            status[arm.status] += 1
        if all(arm.verdict is not None for arm in arms):
            matched.append((row, arms))
        detail.append([row.id, row.text, *[arm.status for arm in arms],
                       *[arm.verdict.model_dump_json() if arm.verdict is not None else None for arm in arms],
                       *[score for field in LABEL_FIELDS for score in (expected(row, field), *(arm.value(field) for arm in arms))]])

    summary.extend([['Строк для прогона', len(rows)], ['Троек с тремя вердиктами', len(matched)],
                    ['Не включено в сравнение из-за неполных троек', len(rows) - len(matched)]])
    for status in sorted(set().union(*statuses)):
        summary.append([f'Ответы: {status}', *[status_counts[status] for status_counts in statuses]])
    for title, key in (('Вызовы модели', 'model_calls'), ('Повторы формата', 'format_retries')):
        summary.append([title, *[item.get(key) for item in stats]])
    summary.append(['p95 всех HTTP-вызовов, мс', *[item.get('latency_ms', {}).get('p95') for item in stats]])
    for title, key in (('Входные токены', 'prompt_tokens'), ('Выходные токены', 'completion_tokens'),
                       ('Все токены', 'total_tokens')):
        amounts = []
        for index in range(len(ARMS)):
            usage = [arms[index].verdict.usage for _, arms in matched]
            values = [getattr(item, key) if item else None for item in usage]
            amounts.append(sum(values) if values and all(v is not None for v in values) else None)
        summary.append([f'{title} на полных тройках', *amounts])
    latencies = [[arms[index].verdict.latency_ms for _, arms in matched] for index in range(len(ARMS))]
    summary.append(['Медиана задержки вердикта на полных тройках, мс',
                    *[median(v) if v and all(x is not None for x in v) else None for v in latencies]])

    for field in LABEL_FIELDS:
        scored = [(expected(row, field), tuple(arm.value(field) for arm in arms)) for row, arms in matched
                  if expected(row, field) is not None]
        summary.extend([[], [field, *ARMS], ['Троек с ручной оценкой', *[len(scored) for _ in ARMS]]])
        for label, predicate in (('Точные совпадения', lambda t, x: x == t),
                                 ('Лишние срабатывания', lambda t, x: t == 0 and x > 0),
                                 ('Пропуски', lambda t, x: t > 0 and x == 0)):
            summary.append([label, *[sum(predicate(truth, values[i]) for truth, values in scored)
                                     if scored else None for i in range(len(ARMS))]])
        if field == 'politics':
            for truth_level in range(3):
                group = [values for truth, values in scored if truth == truth_level]
                for predicted_level in range(3):
                    summary.append([f'Ручная {truth_level} → оценка модели {predicted_level}',
                                    *[sum(values[i] == predicted_level for values in group) for i in range(len(ARMS))]])
    return {DETAIL: detail, SUMMARY: summary}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True, help='новый XLSX; исходник не меняется')
    parser.add_argument('--allow-missing-profanity', metavar='ID', help='разрешить одну строку без ручной оценки мата')
    parser.add_argument('--run', action='store_true', help='отправить реплики DeepSeek; без флага только шаблон')
    args = parser.parse_args()
    if args.output.suffix.lower() != '.xlsx' or args.output.exists() or not args.output.parent.is_dir():
        parser.error('--output должен указывать на новый XLSX в существующем каталоге')

    full = Path(__file__).with_name('icl-v11.md').read_text(encoding='utf-8').strip()
    compact, examples = example_blocks(full)
    with TemporaryDirectory() as temp_dir:
        # The result stays attached to the exact snapshot read before any network calls.
        source = Path(temp_dir) / 'source.xlsx'
        source_bytes = args.input.read_bytes()
        source.write_bytes(source_bytes)
        rows = load_pilot(source, allow_ellipsis_variant=True)
        if len(rows) != 300:
            parser.error('Ожидалось 300 строк ручной разметки')
        try:
            check_rows(rows, args.allow_missing_profanity, examples)
        except ValueError as exc:
            parser.error(str(exc))
        counts = preflight(rows)
        print(json.dumps(counts, ensure_ascii=False), flush=True)
        missing = [row.id for row in rows if 'profanity' not in row.labels]
        metadata = {'Статус': 'шаблон: модель не запускалась', 'Версия промпта A': FIVE_CLASS_PROMPT_VERSION,
                    'Версия промпта B': COMPACT_VERSION, 'Версия промпта C': FULL_VERSION,
                    'Примеры B из C': ', '.join(map(str, COMPACT_BLOCKS)),
                    'SHA-256 B': hashlib.sha256(compact.encode()).hexdigest(),
                    'SHA-256 C': hashlib.sha256(full.encode()).hexdigest(),
                    'SHA-256 исходной книги': hashlib.sha256(source_bytes).hexdigest(),
                    'Допущенное отличие текста': 'только … ↔ ...',
                    'Без ручной оценки мата и рекомендации': ', '.join(missing) or 'нет',
                    'Метрики качества': 'на одних и тех же полных тройках; формула не считается ручной оценкой'}
        results, stats = {}, tuple({} for _ in ARMS)
        if args.run:
            load_dotenv(ROOT / '.env')
            settings = replace(LLMSettings.from_env(), prompt_injection_guard=False, refinement_enabled=False)
            if settings.provider != 'deepseek':
                parser.error('--run требует LLM_PROVIDER=deepseek')
            metadata.update({'Статус': 'внешний прогон', 'Провайдер': settings.provider, 'Модель': settings.model,
                             'Reasoning effort': settings.reasoning_effort, 'Температура': settings.temperature,
                             'Top P': settings.top_p, 'Максимум токенов': settings.max_tokens,
                             'Формат вывода': settings.structured_output, 'Таймаут HTTPX и шлюза, с': settings.timeout,
                             'Режим': 'default; без уровня 0, каскада, кэша, контекста и защиты'})
            results, stats = asyncio.run(run_comparison(rows, settings, compact, full))
        append_sheets(source, args.output, result_sheets(tables(rows, results, stats, metadata), detail=DETAIL))
    print(args.output)
    return int(args.run and (len(results) != len(rows) or any(
        item.verdict is None for group in results.values() for item in group
    )))


if __name__ == '__main__':
    raise SystemExit(main())
