#!/usr/bin/env python3
"""Compare a baseline and static ICL on a copy of the same annotated workbook."""

import argparse
import asyncio
import hashlib
import json
import re
from collections import Counter
from dataclasses import dataclass, replace
from pathlib import Path

import httpx
from dotenv import load_dotenv

from contracts.models import ClassifyRequest, Verdict
from llm.config import LLMSettings
from llm.gateway import Gateway, InvalidModelOutput, ProviderFailure
from llm.prompts import PROMPT_VERSION
from moderation.classifier import classify_message
from moderation.profile import ProfileStore, normalize

from icl_workbook import SCORES, PilotRow, append_sheets, load_pilot, preflight, result_sheets


ROOT = Path(__file__).resolve().parents[1]
SEED = Path(__file__).with_name('icl-v10.md')
ICL_VERSION = '10'
RUNS = ('Без ICL', 'С ICL')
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


def gateways(settings: LLMSettings, client: httpx.AsyncClient, seed: str) -> tuple[Gateway, Gateway]:
    base, icl = Gateway(settings, client), Gateway(settings, client)
    if base.prompts.version != PROMPT_VERSION or PROMPT_VERSION != '4' or tuple(base.registry.codes) != tuple(SCORES):
        raise ValueError('Этот эксперимент рассчитан на обычный промпт v4 и встроенную таксономию')
    icl.prompts = replace(icl.prompts, version=ICL_VERSION,
                          with_context=f'{base.prompts.with_context}\n\n{seed}',
                          without_context=f'{base.prompts.without_context}\n\n{seed}')
    return base, icl


async def collect(rows: list[PilotRow], variants: tuple[Gateway, Gateway], concurrency: int = 4) -> dict:
    profiles = ProfileStore()  # Built-in default: level 0 off, no stop lists.
    eligible = [row for row in rows if row.excluded is None]
    stop = asyncio.Event()
    results = {}

    async def pair(index, row):
        message = ClassifyRequest(message_id=row.id, text=row.text, context_expected=False)
        outcomes = [Outcome('не запускался'), Outcome('не запускался')]
        # Alternate order to avoid giving one arm every first request in a pair.
        for variant in (0, 1) if index % 2 == 0 else (1, 0):
            if stop.is_set():
                break
            try:
                verdict = await classify_message(variants[variant], message, profiles)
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
        results.update(await asyncio.gather(*(pair(start + i, row) for i, row in enumerate(batch))))
        if stop.is_set() or len(results) % 40 < concurrency or len(results) == len(eligible):
            print(f'Обработано пар: {len(results)} / {len(eligible)}', flush=True)
        if stop.is_set():
            break
    return results


async def run_comparison(
    rows: list[PilotRow], settings: LLMSettings, seed: str, *, transport: httpx.AsyncBaseTransport | None = None,
):
    async with httpx.AsyncClient(timeout=settings.timeout, trust_env=False, transport=transport) as client:
        variants = gateways(settings, client, seed)
        outcomes = await collect(rows, variants)
        return outcomes, tuple(item.stats.snapshot() for item in variants)


def tables(rows, results, stats, metadata) -> dict[str, list[list]]:
    detail = [['ID', 'Реплика', 'Исключение', 'A · статус', 'B · статус', 'A · JSON ответа', 'B · JSON ответа',
               *[label for field in LABEL_FIELDS for label in (
                   f'{field} · человек', f'{field} · A', f'{field} · B', f'{field} · изменение',
               )]]]
    summary = [['Критерий', 'Значение / A', 'B'], *[[k, v] for k, v in metadata.items()]]
    paired_status = [Counter(), Counter()]
    metric = {name: Counter() for name in LABEL_FIELDS}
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
                for label, score in (('A', left), ('B', right)):
                    count[f'{label} exact'] += int(score == truth)
                    count[f'{label} fp'] += int(score > 0 and truth == 0)
                    count[f'{label} fn'] += int(score == 0 and truth > 0)
        detail.append(values)
    counts = preflight(rows)
    summary.extend([['Строк в исходнике', counts['rows']], ['Допущено к сравнению', counts['eligible']],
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
    return {DETAIL: detail, SUMMARY: summary}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True, help='новый XLSX; исходник не меняется')
    parser.add_argument('--run', action='store_true', help='отправить реплики внешнему провайдеру; без флага только шаблон')
    args = parser.parse_args()
    if args.output.suffix.lower() != '.xlsx' or args.output.exists() or not args.output.parent.is_dir():
        parser.error('--output должен указывать на новый XLSX в существующем каталоге')
    rows = load_pilot(args.input)
    seed = SEED.read_text(encoding='utf-8').strip()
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
    metadata = {'Статус': 'шаблон: модель не запускалась', 'Версия промпта A': PROMPT_VERSION,
                'Версия промпта B': ICL_VERSION, 'SHA-256 примеров': hashlib.sha256(seed.encode()).hexdigest(),
                'SHA-256 исходной книги': hashlib.sha256(args.input.read_bytes()).hexdigest()}
    if args.run:
        load_dotenv(ROOT / '.env')
        settings = replace(LLMSettings.from_env(), prompt_injection_guard=False, refinement_enabled=False)
        if settings.provider == 'mock':
            parser.error('--run требует настроенного внешнего провайдера')
        metadata.update({'Статус': 'внешний прогон', 'Провайдер': settings.provider, 'Модель': settings.model,
                         'Reasoning effort': settings.reasoning_effort, 'Температура': settings.temperature,
                         'Top P': settings.top_p, 'Максимум токенов': settings.max_tokens,
                         'Формат вывода': settings.structured_output, 'Режим': 'без каскада, без контекста, без кэша',
                         'Защита от инъекций': 'off в обоих вариантах', 'Профиль': 'встроенный default',
                         'Таймаут HTTPX и шлюза, с': settings.timeout})

        results, stats = asyncio.run(run_comparison(rows, settings, seed))
    append_sheets(args.input, args.output, result_sheets(tables(rows, results, stats, metadata), detail=DETAIL))
    print(args.output)
    return int(args.run and any(
        row.id not in results or any(result.verdict is None for result in results[row.id])
        for row in rows if row.excluded is None
    ))


if __name__ == '__main__':
    raise SystemExit(main())
