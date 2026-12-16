"""Run via stdin in the dev bot container, never as a periodic healthcheck."""

import asyncio
from uuid import uuid4

from pguard_tg.app.readiness import ready
from pguard_tg.clients.guard import GuardClient
from pguard_tg.config import load_config


async def smoke():
    config = load_config()
    if config.bot_token.get_secret_value() != 'synthetic' or not await ready():
        raise SystemExit('expected a healthy isolated dev bot')
    guard = GuardClient(str(config.settings.service.url), config.api_key)
    try:
        key = str(uuid4())
        payload = dict(event_id=key, message_id=key, version=1, text='Синтетическая проверка')
        job_id = await guard.submit(payload)
        async with asyncio.timeout(30):
            while (job := await guard.get_job(job_id)).status in ('queued', 'running'):
                await asyncio.sleep(0.25)
        if job.message_id != key or job.status != 'completed' or job.verdict.recommendation != 'allow':
            raise SystemExit('unexpected mock verdict')
        if await guard.submit(payload) != job_id:
            raise SystemExit('duplicate delivery created a new job')
        print('OK: polling, HTTP v1, queue, worker, mock verdict, idempotency')
    finally:
        await guard.close()


asyncio.run(smoke())
