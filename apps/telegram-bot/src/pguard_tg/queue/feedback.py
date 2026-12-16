import logging
import random
from datetime import timedelta
from uuid import uuid4

from psycopg.types.json import Jsonb

from ..clients.common import ApiError
from .delivery import utcnow

logger = logging.getLogger(__name__)


async def enqueue_control(conn, sample, answer, now):
    # In the same transaction as the first answer, independent of the moderator's case.
    key = uuid4()
    payload = dict(feedback_id=str(key), job_id=str(sample['job_id']), version=sample['version'],
                   source='control', decision=answer, action_status='not_required')
    await conn.execute('''INSERT INTO feedback_outbox(feedback_id,audit_submission_id,payload,status,next_at)
                          VALUES (%s,%s,%s,'pending',%s)''', (key, sample['submission_id'], Jsonb(payload), now))


async def finalize_once(pool, clock=utcnow):
    now = clock()
    async with pool.connection() as conn, conn.transaction():
        cur = await conn.execute('''
            SELECT c.id,s.job_id,s.version,c.decision,a.status,q.answer
            FROM review_cases c JOIN submissions s ON s.id=c.submission_id
            LEFT JOIN moderation_actions a ON a.case_id=c.id
            LEFT JOIN case_answers q ON q.case_id=c.id AND q.question=c.decision
            WHERE c.feedback_due IS NOT NULL AND (c.feedback_due<=%s OR q.answer IS NOT NULL)
              AND (c.decision<>'delete' OR a.status NOT IN ('pending','sending'))
            ORDER BY c.feedback_due LIMIT 1 FOR UPDATE OF c SKIP LOCKED
        ''', (now,))
        if not (row := await cur.fetchone()):
            return 0
        cid, job, version, decision, status, answer = row
        outcome = 'not_required'
        if decision == 'delete':
            outcome = {'success': 'succeeded', 'unknown': 'unknown'}.get(status, 'failed')
        key = uuid4()
        payload = dict(feedback_id=str(key), job_id=str(job), version=version, source='moderator',
                       decision=decision, action_status=outcome)
        if decision == 'delete' and answer in ('profanity', 'harassment', 'spam', 'other'):
            payload['reason'] = answer
        await conn.execute('''INSERT INTO feedback_outbox(feedback_id,case_id,payload,status,next_at)
                              VALUES (%s,%s,%s,'pending',%s)''', (key, cid, Jsonb(payload), now))
        await conn.execute('UPDATE review_cases SET feedback_due=NULL WHERE id=%s', (cid,))
        return 1


async def send_once(pool, guard, clock=utcnow):
    now, token = clock(), uuid4()
    async with pool.connection() as conn:
        cur = await conn.execute('''
            UPDATE feedback_outbox SET lease_token=%s,lease_until=%s,attempts=attempts+1
            WHERE feedback_id=(SELECT feedback_id FROM feedback_outbox
                WHERE status='pending' AND next_at<=%s AND (lease_until IS NULL OR lease_until<=%s)
                ORDER BY next_at LIMIT 1 FOR UPDATE SKIP LOCKED)
            RETURNING feedback_id,payload,attempts
        ''', (token, now + timedelta(seconds=30), now, now))
        if not (row := await cur.fetchone()):
            return 0
    key, payload, attempts = row
    status, error, delay = 'sent', None, 0
    try:
        await guard.feedback(payload)
    except ApiError as exc:
        error = exc.code
        if exc.status not in (404, 409, 410, 422) and (exc.retryable or exc.status in (401, 403)):
            status = 'pending'
            delay = max(exc.retry_after, 2 ** min(attempts, 8) + random.random(),
                        60 if exc.status in (401, 403) else 0)
        else:
            status = 'rejected'
        logger.warning('feedback_%s code=%s', status, error)
    async with pool.connection() as conn:
        now = clock()
        await conn.execute('''UPDATE feedback_outbox SET status=%s,last_error=%s,next_at=%s,
                            lease_token=NULL,lease_until=NULL WHERE feedback_id=%s AND status='pending'
                            AND lease_token=%s AND lease_until>%s''',
                           (status, error, now + timedelta(seconds=delay), key, token, now))
    return 1
