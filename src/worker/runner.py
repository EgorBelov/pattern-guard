import asyncio
import logging
import random
import signal
from contextlib import asynccontextmanager

import httpx
from psycopg import OperationalError

from cache.memo import SignalMemo
from cache.store import CacheSettings
from contracts.models import MessageVersion
from llm.config import LLMSettings
from llm.gateway import Gateway, InvalidModelOutput, ProviderFailure, warn_provider_data
from moderation.classifier import classify_message
from moderation.profile import ProfileStore, UnknownProfile
from settings import worker_concurrency
from storage.postgres import MAX_ATTEMPTS, Storage


logger = logging.getLogger(__name__)


async def process_job(
    storage: Storage, gateway: Gateway, profiles: ProfileStore, job: dict, memo: SignalMemo | None = None,
) -> None:
    job_id, attempt = job["id"], job["attempts"]
    message = MessageVersion.model_validate(job["payload"])
    try:
        verdict = await classify_message(gateway, message, profiles, job_id=job_id, memo=memo)
    except UnknownProfile:
        logger.warning("job=%s attempt=%s error=unknown_profile", job_id, attempt)
        await storage.finish(job_id, attempt, "failed", error="unknown_profile")
        return
    except InvalidModelOutput:
        await storage.finish(job_id, attempt, "needs_review", error="invalid_model_output")
        return
    except ProviderFailure as exc:
        logger.warning("job=%s attempt=%s error=%s", job_id, attempt, exc.code)
        if exc.temporary and attempt < MAX_ATTEMPTS:
            delay = max(exc.retry_after, 2**attempt + random.uniform(0, 1))
            await storage.finish(job_id, attempt, "queued", error=exc.code, retry_delay=delay)
        else:
            await storage.finish(job_id, attempt, "failed", error=exc.code)
        return

    await storage.finish(job_id, attempt, "completed", verdict=verdict)


async def run_worker() -> None:
    settings = LLMSettings.from_env()
    cache_settings = CacheSettings()
    storage = Storage()
    profiles = ProfileStore.from_env()
    stopping = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(signum, stopping.set)

    try:
        await storage.open()
        await storage.initialize()
        warn_provider_data(settings)
        async with httpx.AsyncClient(timeout=settings.timeout) as client:
            gateway = Gateway(settings, client)
            async with SignalMemo(cache_settings.create(storage)) as memo:
                await consume_queue(storage, gateway, profiles, stopping, memo)
    finally:
        await storage.close()


@asynccontextmanager
async def background_worker(
    storage: Storage, gateway: Gateway, profiles: ProfileStore, memo: SignalMemo | None = None,
):
    stopping = asyncio.Event()
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(
            consume_queue(storage, gateway, profiles, stopping, memo), name="moderation-worker",
        )
        try:
            yield
        finally:
            stopping.set()


async def consume_queue(
    storage: Storage, gateway: Gateway, profiles: ProfileStore, stopping: asyncio.Event,
    memo: SignalMemo | None = None,
) -> None:
    concurrency = worker_concurrency()
    logger.info("Worker started provider=%s model=%s concurrency=%d",
                gateway.settings.provider, gateway.settings.model, concurrency)
    async with asyncio.TaskGroup() as tasks:
        for index in range(concurrency):
            tasks.create_task(_consume(storage, gateway, profiles, stopping, memo), name=f"consumer-{index + 1}")


async def _consume(
    storage: Storage, gateway: Gateway, profiles: ProfileStore, stopping: asyncio.Event,
    memo: SignalMemo | None,
) -> None:
    # The first pass, its format retry and optional refinement fit inside the lease.
    lease_seconds = gateway.settings.max_calls_per_message * gateway.settings.timeout + 10
    while not stopping.is_set():
        cooldown = gateway.cooldown_remaining()
        if cooldown > 0:
            await wait_or_stop(stopping, cooldown)
            continue
        delay = 0.25
        try:
            job = await storage.claim(lease_seconds)
            if job is not None:
                await process_job(storage, gateway, profiles, job, memo)
                continue
        except OperationalError:
            logger.warning("Database unavailable")
            delay = 2
        await wait_or_stop(stopping, delay)


async def wait_or_stop(stopping: asyncio.Event, delay: float) -> None:
    try:
        await asyncio.wait_for(stopping.wait(), timeout=delay)
    except TimeoutError:
        pass
