import random
from uuid import uuid4

from psycopg.rows import dict_row

from pguard_tg.config import AuditFractions


async def sample(conn, submission, group, behavior):
    if group not in ('allow', 'review'):
        return
    # The job lease and current version are checked by jobs.finish in this transaction.
    behavior = behavior or AuditFractions()
    probability = behavior.audit_allow_fraction if group == 'allow' else behavior.audit_review_fraction
    await conn.execute('''
        INSERT INTO audit_samples(submission_id,sample_class,probability,selected)
        SELECT s.id,%s,%s,%s FROM submissions s JOIN messages m USING(chat_id,message_id,version)
        JOIN source_chats b ON b.chat_id=m.chat_id
        WHERE s.id=%s AND m.link_status IN ('post','linked','chat') ON CONFLICT (submission_id) DO NOTHING
    ''', (group, probability, random.random() < probability, submission))


async def reviewer(conn, user):
    return await (await conn.execute('''
        SELECT 1 FROM sources WHERE %s=ANY(reviewers) AND state IN ('active','paused') LIMIT 1
    ''', (user,))).fetchone() is not None


async def release(conn, pair, user):
    await conn.execute('''
        UPDATE audit_samples a SET reviewer_id=NULL,card_token=NULL,card_chat_id=NULL,card_message_id=NULL
        FROM submissions s WHERE s.id=a.submission_id AND s.chat_id IN (%s,%s)
        AND a.reviewer_id=%s AND a.answer IS NULL
    ''', (pair['channel_id'] or pair['chat_id'], pair['discussion_chat_id'], user))


async def current(conn, user, now, sources, *, token=None, mid=None):
    # Lock the authorization, head and sample until the receipt commits. Only a
    # callback tied to the delivered card can read an already answered sample.
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute('''
            SELECT a.submission_id,a.sample_class,a.answer,s.job_id,s.version,
                   CASE WHEN s.context_expires_at IS NULL OR s.context_expires_at>%(now)s
                        THEN s.context_snapshot END AS context_snapshot,m.body,m.kind,m.message_thread_id
            FROM audit_samples a JOIN submissions s ON s.id=a.submission_id
            JOIN messages m USING(chat_id,message_id,version)
            JOIN message_heads h USING(chat_id,message_id,version)
            JOIN source_chats b ON b.chat_id=m.chat_id JOIN sources p ON p.source_id=b.source_id
            JOIN recipients r ON r.user_id=%(user)s AND r.active AND r.private_chat_id=r.user_id
            WHERE p.source_id=ANY(%(sources)s::bigint[]) AND p.state='active' AND r.user_id=ANY(p.reviewers) AND NOT (r.user_id=ANY(p.moderators))
              AND s.status='completed' AND m.link_status IN ('post','linked','chat') AND m.skip_reason IS NULL
              AND m.body IS NOT NULL AND m.expires_at>%(now)s AND a.selected
              AND ((%(token)s::uuid IS NULL AND a.answer IS NULL AND
                    (a.reviewer_id IS NULL OR a.reviewer_id=r.user_id OR NOT (a.reviewer_id=ANY(p.reviewers))))
                OR (a.card_token=%(token)s AND a.reviewer_id=r.user_id
                    AND a.card_chat_id=r.private_chat_id AND a.card_message_id=%(mid)s))
            ORDER BY (a.reviewer_id=r.user_id) DESC NULLS LAST,a.submission_id LIMIT 1
            FOR SHARE OF p,h,r FOR UPDATE OF a
        ''', dict(user=user, now=now, token=token, mid=mid, sources=sources))
        return await cur.fetchone()


async def assign_sample(conn, user, now, sources):
    row = await current(conn, user, now, sources)
    if row:
        # A retry after an unknown send gets a fresh token and invalidates the old card.
        row['token'] = uuid4()
        await conn.execute('''
            UPDATE audit_samples SET reviewer_id=%s,card_token=%s,card_chat_id=NULL,card_message_id=NULL
            WHERE submission_id=%s
        ''', (user, row['token'], row['submission_id']))
    return row


async def bind(conn, user, token, mid):
    await conn.execute('''
        UPDATE audit_samples SET card_chat_id=%s,card_message_id=%s
        WHERE reviewer_id=%s AND card_token=%s AND answer IS NULL AND card_message_id IS NULL
    ''', (user, mid, user, token))


async def record_answer(conn, row, answer, now):
    await conn.execute('''
        UPDATE audit_samples SET answer=%s,answered_at=%s WHERE submission_id=%s AND answer IS NULL
    ''', (answer, now, row['submission_id']))
