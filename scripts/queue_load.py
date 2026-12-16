"""Pattern Guard. Run from project root with .venv/bin/python.
Requires PGUARD_TEST_DATABASE_URL (dedicated test DB with CREATE SCHEMA).
Uses a temporary schema, a private loopback HTTP server, and a delayed mock.
"""
import argparse
import asyncio
import json
import math
import os
import socket
import sys
import time
from collections import Counter
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import httpx
import psycopg
import uvicorn
from psycopg.conninfo import make_conninfo

root = Path.cwd()
sys.path[:0] = [str(root), str(root / "src")]
from settings import env_text

clock = time.monotonic


def percentiles(values):
    data = sorted(values)
    return {f"p{p}": round(data[math.ceil(p * len(data) / 100) - 1], 2) if data else None
            for p in (50, 95, 99)}


async def seed_audit(count):
    """Populate only the freshly generated test schema, before consumers start."""
    from storage.postgres import Storage
    from contracts.models import MessageVersion
    storage = Storage()
    try:
        await storage.open()
        await storage.initialize()
        async with storage.pool.connection() as conn:
            ids = [uuid4() for _ in range(count)]
            async with conn.cursor() as cur:
                async with cur.copy("COPY pg_message_versions FROM STDIN") as copy:
                    for i, mid in enumerate(ids):
                        item = MessageVersion(message_id=f"seed:{i}", version=1, text="Аудит", queue="audit")
                        await copy.write_row((mid, "local", "api", item.message_id, 1, item.model_dump_json()))
                async with cur.copy("COPY pg_jobs (id,message_version_id,queue) FROM STDIN") as copy:
                    for mid in ids:
                        await copy.write_row((uuid4(), mid, "audit"))
    finally:
        await storage.close()


async def measure(client, args):
    pending, seen, errors = {}, set(), Counter()
    send_ms, wait_ms, job_ms, visible_ms, lag_ms = [], [], [], [], []
    statuses = Counter()
    peak = audit_peak = batches = 0
    count = args.rate * args.seconds
    start = clock()
    counters = Counter()
    queues, live_ms, audit_ms = {}, [], []

    async def submit(message, duplicate_of=None):
        before = clock()
        try:
            r = await client.post("/v1/messages", json=message)
        except httpx.HTTPError as e:
            errors[type(e).__name__] += 1
            return
        if r.status_code != 202:
            errors[str(r.status_code)] += 1
            return
        key = r.json()["job_id"]
        if duplicate_of:
            if key != duplicate_of:
                errors["redelivery_mismatch"] += 1
            else:
                counters["deduplicated"] += 1
            return
        if key in seen:
            errors["duplicate_job"] += 1
            return
        send_ms.append(1000 * (clock() - before))
        seen.add(key)
        pending[key] = before
        queues[key] = message["queue"]
        return key

    async def send(i):
        lag_ms.append(1000 * (clock() - start - i / args.rate))
        message = {"message_id": f"chat{i % args.channels}:{i}", "event_id": f"event:{i}", "version": 1,
                   "text": "Повтор" if args.same_text else f"Тестовый комментарий {i}",
                   "queue": "audit" if args.audit_every and not (i+1) % args.audit_every else "live",
                   "context": [{"message_id": "channel:1", "text": "Тестовый пост"}]}
        key = await submit(message)
        if key and args.duplicate_every and not (i+1) % args.duplicate_every:
            await submit(message, key)
        if key and args.edit_every and not (i+1) % args.edit_every:
            counters["edits"] += 1
            await submit(dict(message, text=f"Правка {i}", event_id=f"edit:{i}", version=2))

    async def produce():
        async with asyncio.TaskGroup() as group:
            for i in range(count):
                await asyncio.sleep(max(0, start + i / args.rate - clock()))
                group.create_task(send(i))

    async with asyncio.TaskGroup() as group:
        producer = group.create_task(produce())
        audit_pending = args.audit_backlog
        while not producer.done() or pending or audit_pending:
            await asyncio.sleep(args.poll)
            stats = (await client.get("/v1/queue/stats")).raise_for_status().json()
            peak = max(peak, stats["live"]["queued"])
            audit_pending = stats["audit"]["queued"] + stats["audit"]["running"]
            audit_peak = max(audit_peak, stats["audit"]["queued"])
            ids = list(pending)
            for i in range(0, len(ids), 100):
                part = ids[i:i+100]
                response = await client.post("/v1/jobs/batch", json={"job_ids": part})
                rows = response.raise_for_status().json()
                batches += 1
                now = clock()
                if [row["job_id"] for row in rows] != part:
                    raise RuntimeError("Unexpected job IDs in batch")
                for row in rows:
                    if row.get("status") in ("queued", "running"):
                        continue
                    status = row.get("status", "not_found")
                    statuses[status] += 1
                    if row.get("attempts", 0) > 1:
                        counters["retried_jobs"] += 1
                    if row.get("is_current") is False:
                        counters["stale_at_poll"] += 1
                    visible_ms.append(1000 * (now - pending.pop(row["job_id"])))
                    if row.get("finished_at") and row.get("started_at"):
                        created, started, finished = (datetime.fromisoformat(row[k]) for k in
                                                      ("created_at", "started_at", "finished_at"))
                        wait_ms.append(1000 * (started - created).total_seconds())
                        job_ms.append(1000 * (finished - created).total_seconds())
                        (live_ms if queues[row["job_id"]] == "live" else audit_ms).append(job_ms[-1])
            if clock() - start > args.seconds + args.drain:
                break
    final = (await client.get("/v1/queue/stats")).raise_for_status().json()
    totals = (await client.get("/v1/stats")).raise_for_status().json()
    return {"queue_final": final, "config": vars(args), "sent": count + counters["edits"], "checks": dict(counters),
            "live_ms": percentiles(live_ms), "audit_ms": percentiles(audit_ms),
            "peak_audit_sampled": audit_peak, "calls": totals["model_calls"], "cache": totals["cache"],
            "provider_failures": totals["provider_failures"], "accepted": len(send_ms), "submit_errors": dict(errors),
            "terminal": dict(statuses), "pending": len(pending), "peak_queued_sampled": peak,
            "batch_requests": batches, "elapsed_s": round(clock() - start, 2),
            "generator_lag_ms": percentiles(lag_ms), "post_202_ms": percentiles(send_ms),
            "queue_wait_ms": percentiles(wait_ms), "created_to_finished_ms": percentiles(job_ms),
            "post_to_observed_ms": percentiles(visible_ms)}


async def stand(args, dsn):
    token = uuid4().hex
    env = {"DATABASE_URL": dsn, "LLM_PROVIDER": "mock", "PGUARD_CACHE": "off",
           "PGUARD_PROFILES_DIR": "", "PGUARD_API_KEY": token, "PGUARD_DB_POOL_MAX": "10",
           "PGUARD_WORKER_CONCURRENCY": str(args.workers), "LLM_TIMEOUT_SECONDS": "30"}
    env["PGUARD_CACHE"] = "memory" if args.cache else "off"
    with patch.dict(os.environ, env, clear=True):
        from main import create_app
        if args.audit_backlog:
            await seed_audit(args.audit_backlog)
        from llm.gateway import Gateway
        from registry import get_registry
        signals = dict.fromkeys(get_registry().codes, 0)
        signals.update(target=None, evidence=[], needs_context=False)
        calls = 0

        async def handler(request):
            nonlocal calls
            calls += 1
            index = calls
            await asyncio.sleep(args.delay_ms / 1000)
            if args.fault_every and not index % args.fault_every:
                if args.fault == "timeout":
                    raise httpx.ReadTimeout("simulated", request=request)
                return httpx.Response(int(args.fault), headers={"Retry-After": "1"})
            return httpx.Response(200, json={"choices": [{"finish_reason": "stop",
                                  "message": {"content": json.dumps(signals)}}]})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as fake:
            def create_gateway(settings, client):
                # Exercise the actual HTTP/parsing and cache path, with no external transport or credential.
                return Gateway(replace(settings, provider="gigachat", base_url="https://mock.invalid/v1",
                                       model="synthetic", key="fake"), fake)

            with patch("main.Gateway", create_gateway), socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                url = "http://127.0.0.1:" + str(sock.getsockname()[1])
                server = uvicorn.Server(uvicorn.Config(create_app(), log_level="warning", access_log=False))
                task = asyncio.create_task(server.serve(sockets=[sock]))
                try:
                    async with httpx.AsyncClient(base_url=url, trust_env=False, timeout=10,
                                                 headers={"Authorization": f"Bearer {token}"}) as client:
                        async with asyncio.timeout(20):
                            while not server.started:
                                if task.done():
                                    raise RuntimeError("API did not start")
                                await asyncio.sleep(0.05)
                            while (await client.get("/ready")).status_code != 200:
                                await asyncio.sleep(0.1)
                        return await measure(client, args)
                finally:
                    server.should_exit = True
                    await task


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rate", type=int, default=2, help="messages per second, 1..100")
    parser.add_argument("--seconds", type=int, default=20, help="duration of arrivals")
    parser.add_argument("--delay-ms", type=int, default=1000, help="mock time per message")
    parser.add_argument("--workers", type=int, default=4, help="consumer tasks in one API process")
    parser.add_argument("--poll", type=float, default=1, help="seconds between batch polls")
    parser.add_argument("--drain", type=int, default=120, help="extra seconds to drain queued jobs")
    parser.add_argument("--audit-backlog", type=int, default=0, help="prefill audit jobs before API starts")
    parser.add_argument("--channels", type=int, default=1)
    parser.add_argument("--cache", action="store_true")
    parser.add_argument("--same-text", action="store_true")
    parser.add_argument("--fault", choices=["429", "500", "timeout"], default="429")
    for option in ("audit", "duplicate", "edit", "fault"):
        parser.add_argument(f"--{option}-every", type=int, default=0, help="every Nth event or call, 0 disables")
    args = parser.parse_args()
    if not 0 <= args.audit_backlog <= 50000 or args.channels < 1 or min(args.audit_every, args.duplicate_every, args.edit_every, args.fault_every) < 0:
        parser.error("Invalid event frequency or channel count")
    if not (1 <= args.rate <= 100 and 1 <= args.seconds <= 1800 and 1 <= args.workers <= 64
            and 0 <= args.delay_ms <= 10000 and 0.1 <= args.poll <= 10 and 1 <= args.drain <= 1800):
        parser.error("Parameters out of range")
    dsn = env_text("PGUARD_TEST_DATABASE_URL")
    if not dsn or not (root / "src/storage/postgres.py").exists():
        parser.error("Set PGUARD_TEST_DATABASE_URL and run from Pattern Guard root")
    schema = "load_" + uuid4().hex
    async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as db:
        await db.execute(f"CREATE SCHEMA {schema}")
        try:
            data = await stand(args, make_conninfo(dsn, options=f"-csearch_path={schema}"))
        finally:
            await db.execute(f"DROP SCHEMA {schema} CASCADE")
    print(json.dumps(data, ensure_ascii=False, indent=2))
    completed = sum(data["queue_final"][q]["completed_1h"] for q in ("live", "audit"))
    return int(bool(data["submit_errors"]) or data["terminal"].get("completed", 0) != data["sent"]
               or completed != data["sent"] + args.audit_backlog)


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
