from datetime import timedelta

from psycopg.rows import dict_row


async def scope(conn, user, channels):
    # Intersect Telegram admin checks with current local roles. Disconnected
    # pairs still have historical data in integration-wide analytics.
    cur = await conn.execute('''
        SELECT channel_id,discussion_chat_id,
               source_kind='pair' AND channel_id=ANY(%s) AND state<>'disconnected' AND %s=ANY(moderators)
        FROM sources WHERE EXISTS (SELECT 1 FROM recipients
            WHERE user_id=%s AND private_chat_id=user_id AND active)
    ''', (channels, user, user))
    rows = await cur.fetchall()
    chats = [chat for channel, group, allowed in rows if allowed for chat in (channel, group)]
    return chats, bool(rows) and len(chats) == 2 * len(rows)


async def recent(conn, chats, now, limit):
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute('''
            SELECT m.kind,m.received_at,m.skip_reason,
                   CASE WHEN m.expires_at>%s THEN left(m.body, 256) END AS body,
                   h.version<>m.version AS stale,s.status,s.finished_at,
                   s.result->'verdict'->>'recommendation' AS recommendation,
                   s.result->'verdict'->'matched_signals' AS matched,
                   s.result->'verdict'->>'reason' AS reason,
                   coalesce(s.last_error,s.result->>'error') AS error
            FROM messages m JOIN message_heads h USING(chat_id,message_id)
            LEFT JOIN submissions s ON (s.chat_id,s.message_id,s.version)=(m.chat_id,m.message_id,m.version)
            WHERE m.chat_id=ANY(%s) AND m.link_status IN ('post','linked')
            ORDER BY m.received_at DESC,m.chat_id,m.message_id,m.version DESC LIMIT %s
        ''', (now, chats, limit))
        return await cur.fetchall()


async def stats(conn, chats, now, hours):
    # Decisions have their own clock: a moderator may resolve yesterday's case today.
    start = now - timedelta(hours=hours)
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute('''
            SELECT count(*) received,
                count(*) FILTER (WHERE s.status='completed' AND s.result->'verdict'->>'recommendation'='allow') allowed,
                count(*) FILTER (WHERE s.status='completed' AND s.result->'verdict'->>'recommendation'='review') review,
                count(*) FILTER (WHERE s.status IN ('needs_review','failed','rejected','missing','protocol_error','expired')) errors,
                percentile_cont(0.5) WITHIN GROUP (ORDER BY extract(epoch FROM s.finished_at-m.received_at))
                    FILTER (WHERE s.status='completed') median,
                count(*) FILTER (WHERE a.selected AND a.sample_class='allow') sampled_allow,
                count(*) FILTER (WHERE a.selected AND a.sample_class='review') sampled_review,
                count(*) FILTER (WHERE a.selected AND a.answer IS NOT NULL) answered,
                count(*) FILTER (WHERE a.selected AND a.answer='unsure') unsure,
                count(*) FILTER (WHERE a.selected AND a.sample_class='allow' AND a.answer='review') missed
            FROM messages m LEFT JOIN submissions s USING(chat_id,message_id,version)
            LEFT JOIN audit_samples a ON a.submission_id=s.id
            WHERE m.chat_id=ANY(%s) AND m.link_status IN ('post','linked') AND m.received_at BETWEEN %s AND %s
        ''', (chats, start, now))
        events = await cur.fetchone()
        await cur.execute('''
            SELECT count(*) FILTER (WHERE c.decision='keep') kept,
                   count(*) FILTER (WHERE c.decision='delete') requested,
                   count(*) FILTER (WHERE c.decision='delete' AND a.status='success') deleted,
                   count(*) FILTER (WHERE c.decision='delete' AND a.status='unknown') unknown,
                   count(*) FILTER (WHERE c.decision='acknowledge') closed,
                   count(*) FILTER (WHERE r.answer='skip') skipped,
                   count(*) FILTER (WHERE c.decision IN ('keep','delete') AND r.answer IS NULL) unanswered
            FROM review_cases c JOIN submissions s ON s.id=c.submission_id
            LEFT JOIN moderation_actions a ON a.case_id=c.id
            LEFT JOIN case_answers r ON r.case_id=c.id AND r.question=c.decision
            WHERE s.chat_id=ANY(%s) AND c.status='resolved' AND c.decided_at BETWEEN %s AND %s
        ''', (chats, start, now))
        decisions = await cur.fetchone()
        await cur.execute('''
            SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY extract(epoch FROM n.first_sent_at-s.finished_at)) median_card,
                   percentile_cont(0.95) WITHIN GROUP (ORDER BY extract(epoch FROM n.first_sent_at-s.finished_at)) p95_card
            FROM notifications n JOIN review_cases c ON c.id=n.case_id
            JOIN submissions s ON s.id=c.submission_id
            WHERE s.chat_id=ANY(%s) AND n.first_sent_at BETWEEN %s AND %s
        ''', (chats, start, now))
        return events | decisions | await cur.fetchone()


async def start(conn, user, now):
    await conn.execute('DELETE FROM stream_views WHERE user_id=%s AND active_until<=%s', (user, now))
    await conn.execute('''
        INSERT INTO stream_views(user_id,active_until,next_at) VALUES (%s,%s,%s)
        ON CONFLICT (user_id) DO UPDATE SET active_until=excluded.active_until
    ''', (user, now + timedelta(minutes=15), now))


async def stop(conn, user, token=None, *, message_id=None):
    cur = await conn.execute('''
        DELETE FROM stream_views WHERE user_id=%s AND (%s::uuid IS NULL OR token=%s)
            AND (%s::bigint IS NULL OR message_id=%s) RETURNING message_id
    ''', (user, token, token, message_id, message_id))
    row = await cur.fetchone()
    return row[0] if row else None


async def claim(conn, now):
    await conn.execute('DELETE FROM stream_views WHERE active_until<=%s', (now,))
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute('''
            WITH due AS (SELECT user_id FROM stream_views WHERE next_at<=%s
                         ORDER BY next_at,user_id LIMIT 1 FOR UPDATE SKIP LOCKED)
            UPDATE stream_views v SET next_at=%s,token=gen_random_uuid() FROM due
            WHERE v.user_id=due.user_id RETURNING v.user_id,v.message_id,v.last_render_hash,v.token
        ''', (now, now + timedelta(seconds=30)))
        return await cur.fetchone()


async def ready(conn, view, now):
    # Do not repeat an ambiguous first send after a process crash. Edits are idempotent.
    cur = await conn.execute('''
        UPDATE stream_views SET next_at=CASE WHEN message_id IS NULL THEN 'infinity'::timestamptz ELSE %s END
        WHERE user_id=%s AND token=%s AND active_until>%s
    ''', (now + timedelta(seconds=30), view['user_id'], view['token'], now))
    return bool(cur.rowcount)


async def finish(conn, view, now, delay=3):
    await conn.execute('''
        UPDATE stream_views SET next_at=%s,message_id=%s,last_render_hash=%s WHERE user_id=%s AND token=%s
    ''', (now + timedelta(seconds=max(3, delay)), view['message_id'], view['last_render_hash'],
          view['user_id'], view['token']))
