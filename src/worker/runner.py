import asyncio
import logging
import signal
from contextlib import asynccontextmanager, suppress
from uuid import uuid4

import httpx
from psycopg import OperationalError

from cache.memo import SignalMemo
from cache.store import CacheSettings
from contracts.models import FilteredVerdict, MessageVersion
from llm.config import LLMSettings
from llm.gateway import Gateway, InvalidModelOutput, ProviderFailure, warn_provider_data
from moderation.classifier import classify_message
from moderation.profile import ProfileStore, UnknownProfile
from observability import timing
from observability.history import History, observed_classification
from settings import worker_concurrency
from storage.postgres import Storage
from storage.rules import load_version


logger = logging.getLogger(__name__)


async def process_job(
    storage: Storage, gateway: Gateway, profiles: ProfileStore, job: dict, memo: SignalMemo | None = None,
) -> None:
    job_id, attempt = job["id"], job["attempts"]

    async def finish(status, **kwargs):
        if not await storage.finish(job_id, attempt, status, **kwargs):
            record_lost_attempt(gateway, job, "finish")

    message = MessageVersion.model_validate(job["payload"])
    if message.single_pass and attempt > 1:
        # A previous worker may have sent the request before losing its lease.
        await finish("needs_review", error="single_pass_interrupted")
        return
    single = message.single_pass
    try:
        pinned = None
        if job.get("rule_id"):
            async with storage.pool.connection() as conn:
                pinned = await load_version(conn, job["tenant_id"], job["integration_id"], message, job["rule_id"])
        profile = pinned
        if profile is None and not message.profile_ref:
            profile = profiles.resolve(message.profile_id)
        if profile is not None and profile.profile.actions is not None:
            single = True
        if single and attempt > 1:
            # Action profiles also use one-pass classification even when the
            # source has not enabled auto-deletion and did not set single_pass.
            await finish("needs_review", error="single_pass_interrupted")
            return
        history = (History(storage, job["tenant_id"], job["integration_id"], job["queue"])
                   if "tenant_id" in job else None)
        verdict = await observed_classification(classify_message, gateway, message, profiles,
                                                history=history, job_id=job_id, memo=memo, pinned=pinned)
    except UnknownProfile:
        logger.warning("job=%s attempt=%s error=unknown_profile", job_id, attempt)
        await finish("failed", error="unknown_profile")
        return
    except InvalidModelOutput:
        await finish("needs_review", error="invalid_model_output")
        return
    except ProviderFailure as exc:
        # Gateway has already used the configured retry budget for this job.
        logger.warning("job=%s attempt=%s error=%s", job_id, attempt, exc.code)
        await finish(
            "needs_review" if single else "failed", error=exc.code,
        )
        return

    if isinstance(verdict, FilteredVerdict):
        await finish("needs_review", error=verdict.reason)
        return
    await finish("completed", verdict=verdict)


async def connect_storage(storage: Storage) -> Storage | None:
    try:
        await storage.open()
        await storage.initialize()
    except OperationalError:
        await storage.close()
        logger.warning("PostgreSQL unavailable, retrying connection")
        return None
    except BaseException:
        await storage.close()
        raise
    return storage


async def reconnect(stopping: asyncio.Event) -> Storage | None:
    delay = 1
    while not stopping.is_set():
        await wait_or_stop(stopping, delay)
        if stopping.is_set():
            break
        storage = await connect_storage(Storage())
        if storage is not None:
            return storage
        delay = min(delay * 2, 30)
    return None


async def run_worker() -> None:
    settings = LLMSettings.from_env()
    cache_settings = CacheSettings()
    profiles = ProfileStore.from_env()
    stopping = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(signum, stopping.set)

    storage = await connect_storage(Storage()) or await reconnect(stopping)
    if storage is None:
        return
    try:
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
    logger.info("Worker started provider=%s model=%s concurrency=%d limiter=%s",
                gateway.settings.provider, gateway.settings.model, concurrency, gateway.limiter.snapshot())
    async with asyncio.TaskGroup() as tasks:
        listener = tasks.create_task(storage.listen_for_jobs(), name="queue-listener")
        tasks.create_task(_heartbeat(storage, gateway, stopping), name="worker-heartbeat")
        for index in range(concurrency):
            tasks.create_task(_consume(storage, gateway, profiles, stopping, memo, index), name=f"consumer-{index + 1}")
        try:
            # One fallback poll per process, even with many idle consumers.
            while not stopping.is_set():
                await wait_or_stop(stopping, 0.25)
                storage.wake_consumers()
        finally:
            listener.cancel()
            storage.wake_consumers(all_idle=True)


async def _heartbeat(storage: Storage, gateway: Gateway, stopping: asyncio.Event) -> None:
    worker_id = uuid4()
    try:
        while not stopping.is_set():
            try:
                await storage.heartbeat(worker_id, gateway.cooldown_remaining())
            except OperationalError:
                logger.warning("Cannot record worker heartbeat")
            await wait_or_stop(stopping, 5)
    finally:
        with suppress(OperationalError):
            await storage.unregister(worker_id)


def record_lost_attempt(gateway, job, stage):
    gateway.stats.lost_attempts += 1
    logger.warning("job=%s attempt=%s lease_lost stage=%s", job["id"], job["attempts"], stage)


async def run_leased(storage, gateway, profiles, job, memo, lease_seconds):
    task = asyncio.create_task(process_job(storage, gateway, profiles, job, memo))
    try:
        # Retry-After can exceed the initial lease. No connection is held while waiting.
        while not task.done():
            done, _ = await asyncio.wait({task}, timeout=lease_seconds / 3)
            if done:
                break
            async with asyncio.timeout(lease_seconds / 3):
                renewed = await storage.renew(job["id"], job["attempts"], lease_seconds)
            if not renewed and not task.done():
                record_lost_attempt(gateway, job, "renew")
                return
        await task
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def _consume(
    storage: Storage, gateway: Gateway, profiles: ProfileStore, stopping: asyncio.Event,
    memo: SignalMemo | None, index: int,
) -> None:
    lease_seconds = gateway.settings.message_lease_seconds
    while not stopping.is_set():
        if gateway.limiter.adaptive and index >= gateway.limiter.limit:
            await wait_or_stop(stopping, 0.25)
            continue
        cooldown = gateway.cooldown_remaining()
        if cooldown > 0:
            await wait_or_stop(stopping, cooldown)
            continue
        try:
            job = await storage.claim_or_wait(lease_seconds, stopping)
            if job is not None:
                with timing.attempt(job["id"], job["attempts"]):
                    await run_leased(storage, gateway, profiles, job, memo, lease_seconds)
                continue
        except (OperationalError, TimeoutError):
            logger.warning("Database unavailable")
            await wait_or_stop(stopping, 2)


async def wait_or_stop(stopping: asyncio.Event, delay: float) -> None:
    try:
        await asyncio.wait_for(stopping.wait(), timeout=delay)
    except TimeoutError:
        pass
