#!/usr/bin/env python3
"""Run the current six-class baseline on an existing review book and export a blind sheet."""

import argparse
import asyncio
import hashlib
from collections import Counter
from dataclasses import replace
from pathlib import Path

import httpx
from dotenv import load_dotenv

from contracts.models import ClassifyRequest
from llm.config import LLMSettings
from llm.gateway import Gateway
from registry import get_registry
from icl_workbook import load_pilot
from review_xlsx import HUMAN, write_review
from run_icl_review import collect
from run_review import ROOT, Case


async def classify_rows(rows, settings, *, transport=None):
    async with httpx.AsyncClient(timeout=settings.timeout, trust_env=False, transport=transport) as client:
        gateway = Gateway(settings, client)
        results = await collect(rows, (gateway,), concurrency=min(4, settings.max_concurrency))
        outcomes = {}
        for key, (outcome,) in results.items():
            record = {'state': outcome.status}
            if outcome.verdict is not None:
                record['verdict'] = outcome.verdict.model_dump(mode='json')
            outcomes[key] = record
        return outcomes, gateway.stats.snapshot()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input', type=Path, required=True, help='исходная книга на 300 кейсов')
    parser.add_argument('--output', type=Path, required=True, help='новый XLSX')
    parser.add_argument('--run', action='store_true', help='сделать внешний прогон на DeepSeek, не только шаблон')
    args = parser.parse_args()
    if args.output.suffix.lower() != '.xlsx' or args.output.exists() or not args.output.parent.is_dir():
        parser.error('--output должен указывать на новый XLSX в существующем каталоге')
    if get_registry().codes != tuple(key for key, _, levels in HUMAN if levels):
        parser.error('Для прогона нужен текущий встроенный реестр с шестью классами')
    source_hash = hashlib.sha256(args.input.read_bytes()).hexdigest()
    rows = load_pilot(args.input, allow_ellipsis_variant=True)
    if len(rows) != 300 or any(row.excluded is not None for row in rows):
        parser.error('Ожидалось 300 сопоставимых реплик из исходной книги')
    for row in rows:
        ClassifyRequest(message_id=row.id, text=row.text, context_expected=False)
    cases = [Case(row.id, 'исходная книга', None, row.text) for row in rows]
    provider, outcomes = None, {}
    if args.run:
        load_dotenv(ROOT / '.env')
        settings = replace(LLMSettings.from_env(), prompt_injection_guard=False, refinement_enabled=False)
        if settings.provider != 'deepseek':
            parser.error('--run требует LLM_PROVIDER=deepseek')
        provider = settings.provider
        outcomes, stats = asyncio.run(classify_rows(rows, settings))
        print('Итоги:', dict(Counter(item['state'] for item in outcomes.values())),
              'не прогнано:', len(rows) - len(outcomes), 'вызовов:', stats['model_calls'],
              'повторов формата:', stats['format_retries'])
    write_review(args.output, cases, outcomes, seed=None, provider=provider,
                 source_hashes={'исходная книга': source_hash})
    print(args.output)
    return int(args.run and any('verdict' not in outcomes.get(row.id, {}) for row in rows))


if __name__ == '__main__':
    raise SystemExit(main())
