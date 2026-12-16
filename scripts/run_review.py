#!/usr/bin/env python3
"""Select three local datasets and optionally collect Pattern Guard API verdicts."""

import argparse
import asyncio
import csv
import hashlib
import sys
import random
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from review_xlsx import write_review

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT / "src"))
from settings import env_text

SOURCES = (
    ("sensitive_topics", "sensitive_topics.csv", "text", None),
    ("toxic_comments", "labeled.csv", "comment", "toxic"),
    ("spam_classification", "messages.csv", "message", "label"),
)


@dataclass(frozen=True)
class Case:
    key: str
    source: str
    record: int | None
    text: str


def select_cases(data_dir, count, seed):
    rng = random.Random(seed)
    selected, hashes, used = [], {}, set()
    for source, filename, text_key, binary in SOURCES:
        path = data_dir / source / filename
        hashes[source] = hashlib.sha256(path.read_bytes()).hexdigest()
        rows = []
        seen = set()
        with path.open(encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            if text_key not in (reader.fieldnames or ()) or (binary and binary not in reader.fieldnames):
                raise ValueError(f"Неожиданные колонки: {source}")
            topics = [name for name in reader.fieldnames if name != text_key] if not binary else []
            for record, row in enumerate(reader, 1):
                text = row[text_key]
                if text is None or not text.strip() or len(text) > 4000 or "\0" in text:
                    continue
                if text in seen or text in used:
                    continue
                seen.add(text)
                rows.append((record, row))
        rng.shuffle(rows)
        take = {}
        if binary:
            for label, quota in ((0, count // 2), (1, count - count // 2)):
                group = [(i, row) for i, row in rows if float(row[binary]) == label]
                if len(group) < quota:
                    raise ValueError(f"В {source} не хватает строк с меткой {label}")
                take.update(group[:quota])
        else:
            quota = count // (len(topics) + 2)
            for key in topics:
                group = [(i, row) for i, row in rows if i not in take and float(row[key]) == 1]
                if len(group) < quota:
                    raise ValueError(f"В {source} не хватает строк по теме {key}")
                take.update(group[:quota])
            remaining = [(i, row) for i, row in rows if i not in take]
            take.update(remaining[:count - len(take)])
        if len(take) != count:
            raise ValueError(f"В {source} не хватает подходящих строк")
        selected.extend((source, i, row[text_key]) for i, row in take.items())
        used.update(row[text_key] for row in take.values())
    rng.shuffle(selected)
    return [Case(f"CASE-{index:03}", source, record, text)
            for index, (source, record, text) in enumerate(selected, 1)], hashes


def local_api(url):
    parsed = urlsplit(url)
    if (parsed.scheme != "http" or parsed.hostname not in ("127.0.0.1", "::1", "localhost")
            or parsed.username or parsed.password or parsed.path not in ("", "/")
            or parsed.query or parsed.fragment):
        raise argparse.ArgumentTypeError("Адрес API должен быть локальным (например, http://127.0.0.1:8000)")
    return url.rstrip("/")


async def collect(cases, base_url, key, provider, concurrency):
    async with httpx.AsyncClient(base_url=base_url, timeout=150, trust_env=False,
                                 headers={"Authorization": f"Bearer {key}"}) as client:
        try:
            stats = await client.get("/v1/stats", timeout=5)
        except httpx.RequestError as exc:
            raise ValueError(f"Локальный API недоступен: {type(exc).__name__}") from None
        if stats.status_code != 200:
            raise ValueError(f"Проверка доступа к API не прошла: HTTP {stats.status_code}")

        async def submit(case):
            try:
                response = await client.post("/v1/classify", json={"message_id": case.key, "text": case.text,
                                                                  "profile_id": "default", "context_expected": False})
            except httpx.RequestError as exc:
                return {"state": type(exc).__name__}
            try:
                body = response.json()
            except ValueError:
                body = None
            status = response.status_code
            if status == 200 and isinstance(body, dict):
                if body.get("reason") == "local_rule" and "signals" in body and body["signals"] is None:
                    return {"http": status, "state": "local_rule", "verdict": body}
                if isinstance(body.get("signals"), dict):
                    if body.get("provider") != provider:
                        return {"http": status, "state": "provider_mismatch"}
                    return {"http": status, "state": "ok", "verdict": body}
            detail = body.get("detail") if isinstance(body, dict) else None
            safe_detail = detail if isinstance(detail, str) and re.fullmatch(
                r"invalid_model_output|provider_[a-z0-9_]{1,80}", detail) else f"HTTP_{status}"
            return {"http": status, "state": safe_detail}

        results = {}
        while len(results) < len(cases):
            start = len(results)
            batch = cases[start:start + (1 if start == 0 else concurrency)]
            outputs = await asyncio.gather(*(submit(case) for case in batch))
            results.update((case.key, value) for case, value in zip(batch, outputs, strict=True))
            if start == 0 or len(results) % 25 < len(batch) or len(results) == len(cases):
                print(f"Запросов: {len(results)} / {len(cases)}", flush=True)
            fatal = {"provider_mismatch", "provider_http_401", "provider_http_402", "provider_http_403"}
            if any(r["state"] in fatal or r.get("http") in (401, 403) for r in outputs):
                break
        return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=ROOT / "data")
    parser.add_argument("--per-source", type=int, default=100)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--api-url", type=local_api, help="без адреса создаётся шаблон, без запросов к API")
    parser.add_argument("--provider", choices=("deepseek", "groq", "mock"), help="ожидаемый провайдер локального API")
    parser.add_argument("--concurrency", type=int, choices=range(1, 9), default=4)
    args = parser.parse_args()
    if not 1 <= args.per_source <= 1000:
        parser.error("--per-source должен быть в пределах 1–1000")
    if bool(args.api_url) != bool(args.provider):
        parser.error("--api-url и --provider задаются вместе")
    if args.output.suffix.lower() != ".xlsx" or args.output.exists():
        parser.error("--output должен указывать на новый файл .xlsx")
    key = env_text("PGUARD_API_KEY")
    if args.api_url and not key:
        parser.error("Для запуска нужен PGUARD_API_KEY локального API")
    try:
        cases, hashes = select_cases(args.data_dir, args.per_source, args.seed)
        print("Отобрано:", dict(sorted(Counter(case.source for case in cases).items())), flush=True)
        outcomes = asyncio.run(collect(cases, args.api_url, key, args.provider, args.concurrency)) if args.api_url else {}
        args.output.parent.mkdir(exist_ok=True, parents=True)
        write_review(args.output, cases, outcomes, seed=args.seed, provider=args.provider, source_hashes=hashes)
    except (OSError, ValueError, csv.Error) as exc:
        parser.exit(1, f"Ошибка: {exc}\n")
    if args.api_url:
        counts = Counter(row["state"] for row in outcomes.values())
        print("Итоги:", dict(counts), "не прогнано:", len(cases) - len(outcomes))
    print(args.output)
    return int(bool(args.api_url and any("verdict" not in outcomes.get(case.key, {}) for case in cases)))


if __name__ == "__main__":
    raise SystemExit(main())
