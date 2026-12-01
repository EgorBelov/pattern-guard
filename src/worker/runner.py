import asyncio
import logging
import random
import signal
from contextlib import asynccontextmanager

import httpx
from psycopg import OperationalError

from contracts.models import MessageVersion
from llm.config import LLMSettings
from llm.gateway import Gateway, InvalidModelOutput, ProviderFailure
from moderation.classifier import classify_message
from moderation.profile import ProfileStore, UnknownProfile
from storage.postgres import MAX_ATTEMPTS, Storage


logger = logging.getLogger(__name__)


async def process_job(storage: Storage, gateway: Gateway, profiles: ProfileStore, job) -> None:
    job_id, attempt = job["id"], job["attempts"]
    message = MessageVersion.model_validate(job["payload"])
    try:
        verdict = await classify_message(gateway, message, profiles)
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
    storage = Storage()
    await storage.initialize()
    profiles = ProfileStore.from_env()
    stopping = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(signum, stopping.set)

    async with httpx.AsyncClient(timeout=settings.timeout) as client:
        gateway = Gateway(settings, client)
        await consume_queue(storage, gateway, profiles, stopping)


@asynccontextmanager
async def background_worker(storage: Storage, gateway: Gateway, profiles: ProfileStore):
    stopping = asyncio.Event()
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(
            consume_queue(storage, gateway, profiles, stopping), name="moderation-worker",
        )
        try:
            yield
        finally:
            stopping.set()


async def consume_queue(
    storage: Storage, gateway: Gateway, profiles: ProfileStore, stopping: asyncio.Event,
) -> None:
    settings = gateway.settings
    # Both the initial call and its one format retry fit inside the lease.
    lease_seconds = 2 * settings.timeout + 10
    logger.info("Worker started provider=%s model=%s", settings.provider, settings.model)
    while not stopping.is_set():
        delay = 0.25
        try:
            job = await storage.claim(lease_seconds)
            if job is not None:
                await process_job(storage, gateway, profiles, job)
                continue
        except OperationalError:
            logger.warning("Database unavailable")
            delay = 2
        try:
            await asyncio.wait_for(stopping.wait(), timeout=delay)
        except TimeoutError:
            pass
