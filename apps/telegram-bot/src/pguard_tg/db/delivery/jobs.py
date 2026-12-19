from uuid import uuid4

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from pguard_tg.db.review import audit, cases


async def claim(conn, now, *, submit=False, limit=50, profiles=None):
    available = None if profiles is None else list(profiles)
    statuses = ['pending_submit'] if submit else ['submitted', 'stalled']
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute('''
            WITH picked AS (
                SELECT s.id, least(m.expires_at, CASE WHEN s.status='pending_submit'
                    THEN s.context_expires_at END) AS expires_at FROM submissions s JOIN messages m USING(chat_id,message_id,version)
                JOIN intake_routes r ON r.chat_id=m.chat_id AND r.kind=m.kind
                WHERE (r.enabled OR s.status<>'pending_submit') AND m.link_status IN ('post','linked','chat')
                AND m.skip_reason IS NULL AND s.status=ANY(%s) AND s.next_at<=%s
                AND (%s::text[] IS NULL OR s.payload ? 'profile_ref' OR s.payload->>'profile_id'=ANY(%s::text[]))
                AND (s.status <> 'pending_submit' OR NOT EXISTS (
                    SELECT 1 FROM submissions prior WHERE prior.chat_id=s.chat_id
                    AND prior.message_id=s.message_id AND prior.version<s.version
                    AND prior.status='pending_submit'))
                AND (s.lease_until IS NULL OR s.lease_until<=now())
                ORDER BY s.next_at,s.id LIMIT %s FOR UPDATE OF s SKIP LOCKED
            )
            UPDATE submissions s SET lease_token=%s, lease_until=now()+interval '30 seconds',
                attempts=attempts+1 FROM picked p WHERE s.id=p.id RETURNING s.*,p.expires_at
        ''', (statuses, now, available, available, 1 if submit else min(50, limit), uuid4()))
        return await cur.fetchall()


async def finish(conn, job, now, *, status, next_at=None, job_id=None, result=None, error=None, behavior=None):
    # One short transaction per response. The caller must not hold locks over HTTP.
    cur = await conn.execute('''
        SELECT version FROM message_heads WHERE chat_id=%s AND message_id=%s FOR UPDATE
    ''', (job['chat_id'], job['message_id']))
    head = await cur.fetchone()
    if head is None:
        return False
    if head[0] != job['version']:
        status = 'superseded'
    if job['expires_at'] <= now:
        status, result, error = 'expired', None, 'retention'
    stored = Jsonb(result) if result is not None else None
    terminal = status not in ('pending_submit', 'submitted', 'stalled')
    cur = await conn.execute('''
        UPDATE submissions SET status=%s, next_at=%s, lease_until=NULL,lease_token=NULL,
            payload=CASE WHEN %s THEN payload END, job_id=coalesce(%s,job_id),
            submitted_at=CASE WHEN %s THEN %s ELSE submitted_at END,
            attempts=CASE WHEN %s THEN 0 ELSE attempts END,
            result=CASE WHEN context_expires_at<=%s OR (context_expires_at IS NOT NULL AND context_snapshot IS NULL)
                        THEN without_context(incoming.data) ELSE incoming.data END, last_error=%s,finished_at=%s
        FROM (SELECT %s::jsonb AS data) incoming
        WHERE id=%s AND status=%s AND lease_token=%s AND lease_until>clock_timestamp()
    ''', (status, next_at or now, status == 'pending_submit', job_id, job_id is not None, now,
          job_id is not None, now, error, now if terminal else None, stored,
          job['id'], job['status'], job['lease_token']))
    if not cur.rowcount:
        return False
    if status == 'completed' and job['expires_at'] > now:
        await audit.sample(conn, job['id'], result['verdict']['recommendation'], behavior)
    if status == 'needs_review' or (status == 'completed' and result['verdict']['recommendation'] == 'review'):
        await cases.open_case(conn, job['id'], now)
    return True
