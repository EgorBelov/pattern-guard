import logging
import random
import time
from datetime import UTC, datetime, timedelta
from functools import partial

from psycopg.errors import UniqueViolation

from pguard_tg.db.delivery import jobs

from .. import timing
from ..clients.common import ApiError
from ..clients.contracts import MissingJob

logger = logging.getLogger(__name__)
utcnow = partial(datetime.now, UTC)


async def _finish(pool, job, now, **fields):
    async with pool.connection() as conn, conn.transaction():
        saved = await jobs.finish(conn, job, now, **fields)
    if not saved:
        logger.warning('lost_lease submission=%s', job['id'])
    elif fields['status'] in ('protocol_error', 'failed', 'missing', 'rejected', 'stalled'):
        logger.warning('job_%s submission=%s', fields['status'], job['id'])
    return saved


def _recover(job, exc, now):
    if job['status'] == 'pending_submit' and exc.status in (409, 410, 422):
        return dict(status='expired' if exc.status == 410 else 'rejected', error=exc.code)
    if exc.status in (401, 403, 404) or exc.code == 'queue_disabled':
        delay = 30
    elif exc.retryable:
        delay = min(30, 2 ** min(job['attempts'] - 1, 5) + random.random())
    else:
        return dict(status='protocol_error', error=exc.code)
    return dict(status=job['status'], error=exc.code, next_at=now + timedelta(seconds=max(delay, exc.retry_after)))


def _pause(exc):
    return exc.status in (401, 403, 404, 429) or exc.code in ('queue_disabled', 'unknown_profile')


async def submit_once(pool, guard, clock=utcnow, *, profiles=None):
    async with pool.connection() as conn:
        claimed = await jobs.claim(conn, clock(), submit=True, profiles=profiles)
    if not claimed:
        return 0
    job, = claimed
    if job['expires_at'] <= clock():
        logger.warning('retention_unsent count=1')
        await _finish(pool, job, clock(), status='expired')
        return 1
    try:
        start = time.monotonic()
        job_id = await guard.submit(job['payload'])
    except ApiError as exc:
        now = clock()
        await _finish(pool, job, now, **_recover(job, exc, now))
        if _pause(exc):
            raise
    else:
        now = clock()
        try:
            duration = timing.elapsed(start)
            due = now if guard.supports_wait else now + timedelta(seconds=1)
            if await _finish(pool, job, now, status='submitted', job_id=job_id, next_at=due):
                timing.emit('submit', job['id'], job=str(job_id), api_ms=duration, accepted=round(now.timestamp()*1000))
        except UniqueViolation:
            await _finish(pool, job, now, status='protocol_error', error='duplicate_job_id')
    return 1


def _result(job, results, now, settings, *, waiting=False):
    job_id = job['job_id']
    if job_id not in results:
        return _recover(job, ApiError('batch_incomplete', retryable=True), now)
    item = results[job_id]
    if isinstance(item, MissingJob):
        return dict(status='missing', error='not_found')
    if item is None or item.message_id != f"{job['chat_id']}:{job['message_id']}" or item.version != job['version']:
        return dict(status='protocol_error', error='invalid_job_result')
    if not item.is_current:
        return dict(status='superseded')
    if item.status in ('queued', 'running'):
        stalled = now - job['submitted_at'] >= timedelta(minutes=settings.behavior.stall_minutes)
        delay = 0 if waiting else (1 if job['attempts'] < 10 else 2)
        if stalled:
            delay = 30
        return dict(status='stalled' if stalled else 'submitted', next_at=now + timedelta(seconds=delay))
    return dict(status=item.status, result=item.model_dump(mode='json'), error=item.error)


async def poll_once(pool, guard, settings, limit=50, clock=utcnow, *, notify=None):
    async with pool.connection() as conn:
        claimed = await jobs.claim(conn, clock(), limit=limit)
    if not claimed:
        return 0
    try:
        start = time.monotonic()
        results = await guard.batch([job['job_id'] for job in claimed])
    except ApiError as exc:
        for job in claimed:
            now = clock()
            await _finish(pool, job, now, **_recover(job, exc, now))
        if _pause(exc):
            raise
    else:
        duration = timing.elapsed(start)
        received = round(clock().timestamp() * 1000)
        for job in claimed:
            now = clock()
            fields = _result(job, results, now, settings, waiting=guard.supports_wait)
            saved = await _finish(pool, job, now, behavior=settings.behavior, **fields)
            if saved and (result := fields.get('result')):
                review = (result.get('verdict') or {}).get('recommendation') == 'review'
                if notify and (fields['status'] == 'needs_review' or review):
                    notify()
                timing.emit('result', job['id'], job=str(job['job_id']), status=fields['status'],
                            attempts=result['attempts'], received=received, poll_ms=duration,
                            created=timing.timestamp(result.get('created_at')),
                            started=timing.timestamp(result.get('started_at')),
                            finished=timing.timestamp(result.get('finished_at')))
    return len(claimed)
