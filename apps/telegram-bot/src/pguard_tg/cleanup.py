"""Bot retention CLI and a separate worker for private Telegram copies."""
import logging
from datetime import timedelta

import psycopg

from .clients.common import ApiError
from .db.migrate import check_schema
from .timing import utcnow

logger = logging.getLogger(__name__)

# A child can outlive its context. Process both deadlines independently.
_DUE = """
    WITH candidates AS (
        (SELECT chat_id,message_id,version FROM messages
         WHERE body IS NOT NULL AND expires_at<=%(now)s ORDER BY expires_at LIMIT %(limit)s)
        UNION
        (SELECT chat_id,message_id,version FROM submissions
         WHERE context_snapshot IS NOT NULL AND context_expires_at<=%(now)s
         ORDER BY context_expires_at LIMIT %(limit)s)
    )
    SELECT m.chat_id,m.message_id,m.version,s.id,m.expires_at<=%(now)s AS own,
           s.status='pending_submit' AS unsent
    FROM candidates JOIN messages m USING(chat_id,message_id,version)
    LEFT JOIN submissions s USING(chat_id,message_id,version)
    WHERE (m.body IS NOT NULL AND m.expires_at<=%(now)s)
       OR (s.context_snapshot IS NOT NULL AND s.context_expires_at<=%(now)s)
    ORDER BY least(m.expires_at,s.context_expires_at),m.chat_id,m.message_id,m.version
    LIMIT %(limit)s
"""


async def plan_expiry(conn, now, limit=500, *, lock=False):
    if limit < 1:
        raise ValueError('invalid_limit')
    cur = await conn.execute(_DUE + (' FOR UPDATE OF m SKIP LOCKED' if lock else ''),
                             dict(now=now, limit=limit))
    return await cur.fetchall()


def counts(rows):
    return dict(batch=len(rows), messages=sum(row[4] for row in rows),
                contexts_only=sum(not row[4] for row in rows),
                unsent=sum(bool(row[5]) for row in rows))


async def expire_batch(conn, now, limit=500):
    async with conn.transaction():
        rows = await plan_expiry(conn, now, limit, lock=True)
        if not rows:
            return counts(rows)
        own = [row[:3] for row in rows if row[4]]
        if own:
            await conn.execute("""
                UPDATE messages SET body=NULL,
                    skip_reason=CASE WHEN link_status='pending_link' THEN 'expired' ELSE skip_reason END,
                    link_status=CASE WHEN link_status='pending_link' THEN 'unlinked' ELSE link_status END
                WHERE (chat_id,message_id,version) IN
                    (SELECT * FROM unnest(%s::bigint[],%s::bigint[],%s::integer[]))
            """, tuple(map(list, zip(*own))))
        ids = [row[3] for row in rows if row[3] is not None]
        full = [row[3] for row in rows if row[4] and row[3] is not None]
        await conn.execute("""
            UPDATE submissions SET context_snapshot=NULL,payload=NULL,
                status='expired',result=NULL,lease_token=NULL,lease_until=NULL,
                finished_at=coalesce(finished_at,%s),
                last_error=CASE WHEN status='pending_submit' THEN 'retention' ELSE last_error END
            WHERE id=ANY(%s) OR (id=ANY(%s) AND status='pending_submit')
        """, (now, full, ids))
        await conn.execute("""
            UPDATE submissions SET context_snapshot=NULL,result=without_context(result)
            WHERE id=ANY(%s) AND context_snapshot IS NOT NULL
        """, (ids,))
        await conn.execute("""
            UPDATE review_cases SET status='expired' WHERE submission_id=ANY(%s) AND status='open'
        """, (full,))
        await conn.execute("""
            UPDATE moderation_actions SET status='cancelled',finished_at=%s,error_code='expired'
            WHERE status='pending' AND case_id IN (SELECT id FROM review_cases WHERE submission_id=ANY(%s))
        """, (now, full))
        # Keep in-flight sends identifiable so their eventual message IDs can be redacted.
        await conn.execute("""
            UPDATE notifications n SET needs_edit=n.delivery_status IN ('sent','sending'),
                delivery_status=CASE WHEN n.delivery_status='pending' AND c.submission_id=ANY(%s)
                                     THEN 'cancelled' ELSE n.delivery_status END,
                confirm_token=NULL,confirm_until=NULL,delete_offered=false,offered_revision=NULL
            FROM review_cases c WHERE n.case_id=c.id AND c.submission_id=ANY(%s)
        """, (full, ids))
    report = counts(rows)
    if report['unsent']:
        logger.warning('retention_unsent count=%d', report['unsent'])
    return report


async def cleanup(database_url, *, apply=False):
    async with await psycopg.AsyncConnection.connect(database_url.get_secret_value(), connect_timeout=5) as conn:
        await check_schema(conn)
        now = utcnow()
        report = await expire_batch(conn, now) if apply else counts(await plan_expiry(conn, now))
        return dict(applied=apply, **report)


async def _redact(telegram, user, mid):
    try:
        await telegram.delete_private(user, mid)
    except ApiError as exc:
        if exc.code == 'message_gone':
            return
        if exc.status not in (400, 403):
            raise
        await telegram.edit(user, mid, 'Просмотр завершён.')


async def redact_once(pool, telegram, clock=utcnow):
    now = clock()
    async with pool.connection() as conn:
        cur = await conn.execute("""
            WITH due AS (
                SELECT user_id,message_id FROM private_redactions WHERE NOT failed AND next_at<=%s
                ORDER BY next_at LIMIT 1 FOR UPDATE SKIP LOCKED
            )
            UPDATE private_redactions r SET next_at=%s FROM due d
            WHERE (r.user_id,r.message_id)=(d.user_id,d.message_id) RETURNING r.user_id,r.message_id
        """, (now, now + timedelta(minutes=1)))
        row = await cur.fetchone()
    if not row:
        return 0
    try:
        await _redact(telegram, *row)
    except ApiError as exc:
        logger.warning('private_redaction_failed status=%d', exc.status)
        async with pool.connection() as conn:
            await conn.execute("""
                UPDATE private_redactions SET failed=%s,next_at=%s WHERE user_id=%s AND message_id=%s
            """, (not exc.retryable, clock() + timedelta(seconds=max(60, exc.retry_after)), *row))
        if exc.status == 429:
            raise
    else:
        async with pool.connection() as conn:
            await conn.execute('DELETE FROM private_redactions WHERE user_id=%s AND message_id=%s', row)
    return 1
