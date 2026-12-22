import secrets
from datetime import timedelta

from psycopg.rows import dict_row

from pguard_tg.db.review import actions, automatic

OPTIONS = {
    'keep': {'mistake': 'Ошибка модели', 'acceptable': 'Допустимо здесь', 'context': 'Мало контекста',
             'skip': 'Пропустить'},
    'delete': {'profanity': 'Мат', 'harassment': 'Травля', 'spam': 'Спам', 'other': 'Другое',
               'skip': 'Пропустить'},
}


async def supersede(conn, chat_id, message_id):
    # The caller holds the message head. Keep attempted submissions until the
    # response is reconciled: an earlier POST may already have reached the API.
    cur = await conn.execute('''
        UPDATE submissions SET status='superseded',payload=NULL,lease_until=NULL,lease_token=NULL
        WHERE chat_id=%s AND message_id=%s AND
          (status IN ('submitted','stalled','completed','needs_review') OR
           (status='pending_submit' AND attempts=0)) RETURNING id
    ''', (chat_id, message_id))
    ids = [row[0] for row in await cur.fetchall()]
    if not ids:
        return
    cur = await conn.execute('''
        UPDATE review_cases SET status=CASE WHEN status='open' THEN 'superseded' ELSE status END
        WHERE submission_id=ANY(%s) RETURNING id
    ''', (ids,))
    cases = [row[0] for row in await cur.fetchall()]
    if cases:
        await conn.execute('''
            UPDATE moderation_actions SET status='cancelled',error_code='edited',finished_at=now()
            WHERE case_id=ANY(%s) AND status='pending'
        ''', (cases,))
        await conn.execute('''
            UPDATE notifications SET delivery_status=CASE WHEN delivery_status='pending' THEN 'cancelled'
                                                          ELSE delivery_status END,
                                     needs_edit=delivery_status IN ('sent','sending')
            WHERE case_id=ANY(%s)
        ''', (cases,))


async def open_case(conn, submission_id, now):
    cur = await conn.execute("""
        INSERT INTO review_cases(submission_id,status) VALUES (%s,'open')
        ON CONFLICT DO NOTHING RETURNING id
    """, (submission_id,))
    if row := await cur.fetchone():
        if await automatic.schedule(conn, row[0], now):
            return
        await backfill(conn, now, case_id=row[0])
        await conn.execute('''
            UPDATE recipients r SET notice_mode='digest',digest_due=%s
            WHERE notice_mode='each' AND user_id IN (SELECT moderator_id FROM notifications WHERE case_id=%s)
              AND (SELECT count(*) FROM notifications n JOIN review_cases c ON c.id=n.case_id
                   WHERE n.moderator_id=r.user_id AND NOT n.requested
                     AND (n.delivery_status='pending' OR n.sent_at>%s))>=10
        ''', (now, row[0], now - timedelta(minutes=1)))


async def backfill(conn, now, *, case_id=None, user=None, channels=None):
    await conn.execute("""
        INSERT INTO notifications(case_id, moderator_id, notification_chat_id, delivery_status, next_at)
        SELECT d.id,r.user_id,r.private_chat_id,'pending',%s FROM case_details d
        JOIN recipients r ON r.active AND r.user_id=ANY(d.moderators)
        WHERE d.current_version AND d.expires_at>%s AND d.state='active' AND d.notify
            AND (%s::bigint IS NULL OR d.id=%s) AND (%s::bigint IS NULL OR r.user_id=%s)
            AND (%s::bigint[] IS NULL OR d.primary_id=ANY(%s)) ON CONFLICT DO NOTHING
    """, (now, now, case_id, case_id, user, user, channels, channels))


async def get(conn, cid, user, now, *, message=None):
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute("""
            SELECT d.*,review_score(d.result) AS score,s.context_expires_at,c.decided_by,c.feedback_due,
                   a.status AS outcome, (d.current_version AND d.expires_at>%s) AS actionable
            FROM case_details d JOIN submissions s ON s.id=d.submission_id
            JOIN review_cases c ON c.id=d.id LEFT JOIN moderation_actions a ON a.case_id=d.id
            JOIN recipients r ON r.user_id=%s AND r.active AND r.private_chat_id=r.user_id
            WHERE d.id=%s AND d.state='active' AND r.user_id=ANY(d.moderators)
            AND (%s::bigint IS NULL OR EXISTS (
                SELECT 1 FROM notifications n WHERE n.case_id=d.id AND n.moderator_id=r.user_id
                AND n.notification_chat_id=r.private_chat_id AND n.chat_message_id=%s
                AND n.delivery_status='sent' AND NOT n.needs_edit))
        """, (now, user, cid, message, message))
        row = await cur.fetchone()
        if row and row['context_expires_at'] and row['context_expires_at'] <= now:
            row['context_snapshot'] = None
        return row


async def request_card(conn, cid, user, now):
    # Replacing a card invalidates its buttons. Keep its private address for
    # redaction in the same transaction, even if sending the new card fails.
    async with conn.transaction():
        old = await (await conn.execute("""
            SELECT chat_message_id,in_panel FROM notifications
            WHERE case_id=%s AND moderator_id=%s AND notification_chat_id=%s
            FOR UPDATE
        """, (cid, user, user))).fetchone()
        cur = await conn.execute("""
            INSERT INTO notifications(case_id,moderator_id,notification_chat_id,delivery_status,next_at,requested)
            SELECT %s,user_id,private_chat_id,'pending',%s,true FROM recipients WHERE user_id=%s AND active
            ON CONFLICT (case_id,moderator_id) DO UPDATE SET delivery_status='pending',
                chat_message_id=NULL, in_panel=false, sent_at=NULL, needs_edit=false,confirm_token=NULL,confirm_until=NULL,
                delete_offered=false,offered_revision=NULL, next_at=excluded.next_at,requested=true
            WHERE notifications.delivery_status<>'sending'
        """, (cid, now, user))
        if old and old[1] and cur.rowcount:
            await conn.execute('DELETE FROM moderator_panels WHERE user_id=%s AND message_id=%s', (user, old[0]))
        if old and old[0] is not None and cur.rowcount:
            await conn.execute("""
                INSERT INTO private_redactions(user_id,message_id,next_at)
                VALUES (%s,%s,%s) ON CONFLICT DO NOTHING
            """, (user, old[0], now))
    return cur.rowcount


async def decide(conn, case, user, message, action, now, *, settings=None, token=None):
    cid = case['id']
    if action in ('confirm', 'delete'):
        await conn.execute('SELECT 1 FROM sources WHERE source_id=%s FOR SHARE', (case['source_id'],))
    await conn.execute('SELECT version FROM message_heads WHERE chat_id=%s AND message_id=%s FOR UPDATE',
                       (case['chat_id'], case['message_id']))
    await conn.execute('SELECT id FROM submissions WHERE id=%s FOR UPDATE', (case['submission_id'],))
    await conn.execute('SELECT id FROM review_cases WHERE id=%s FOR UPDATE', (cid,))
    cur = await conn.execute('''SELECT delete_offered,offered_revision,confirm_token,confirm_until
                                FROM notifications WHERE case_id=%s AND moderator_id=%s FOR UPDATE''', (cid, user))
    card = await cur.fetchone()
    row = await get(conn, cid, user, now, message=message)
    if not row or not row['actionable'] or not message:
        return False
    if action == 'cancel':
        if not token or card[2] != token:
            return False
        await conn.execute('''UPDATE notifications SET confirm_until=%s,needs_edit=true,next_at=%s
                              WHERE case_id=%s AND moderator_id=%s''', (now, now, cid, user))
        return True
    if action in ('confirm', 'delete'):
        target = await actions.target(conn, cid, now, settings, user=user)
        if not target or not card[0] or card[1] != target['revision']:
            return False
        if action == 'confirm':
            if card[2]:
                return False
            await conn.execute('''UPDATE notifications SET confirm_token=%s,confirm_until=%s,needs_edit=true,next_at=%s
                                  WHERE case_id=%s AND moderator_id=%s''',
                               (secrets.token_hex(12), now + timedelta(minutes=2), now, cid, user))
            return True
        if not token or card[2] != token or card[3] <= now:
            return False
        await conn.execute("INSERT INTO moderation_actions(case_id,status,card_id) VALUES (%s,'pending',%s)",
                           (cid, message))
    elif (row['kind'], action) not in (('post','acknowledge'), ('comment','keep'), ('chat_message','keep')):
        return False
    await conn.execute("""
        UPDATE review_cases SET status='resolved',decision=%s,decided_by=%s,decided_at=%s,feedback_due=%s WHERE id=%s
    """, (action, user, now, now if action == 'acknowledge' else now + timedelta(minutes=10), cid))
    await close_notifications(conn, [cid], now)
    return True


async def close_notifications(conn, ids, now):
    await conn.execute("""
        UPDATE notifications SET needs_edit=delivery_status IN ('sent','sending'),next_at=%s,
               confirm_token=NULL,confirm_until=NULL,
               delivery_status=CASE WHEN delivery_status='pending' THEN 'cancelled' ELSE delivery_status END
        WHERE case_id=ANY(%s)
    """, (now, ids))


async def answer(conn, cid, user, mid, code, now, *, previous=False):
    await conn.execute('SELECT 1 FROM review_cases WHERE id=%s FOR UPDATE', (cid,))
    row = await get(conn, cid, user, now, message=None if previous else mid)
    if not row or code not in OPTIONS.get(row['decision'], {}) or not row['feedback_due']:
        return False
    if previous and row['decided_by'] != user:
        return False
    if min(row['feedback_due'], row['expires_at']) <= now:
        return False
    cur = await conn.execute("""
        INSERT INTO case_answers(case_id,question,author_id,answer,answered_at)
        SELECT case_id,%s,moderator_id,%s,%s FROM notifications
        WHERE case_id=%s AND moderator_id=%s AND (%s OR (chat_message_id=%s AND asking AND NOT needs_edit))
        ON CONFLICT DO NOTHING
    """, (row['decision'], code, now, cid, user, previous, mid))
    if not cur.rowcount:
        return False
    await conn.execute("UPDATE notifications SET needs_edit=true,next_at=%s WHERE case_id=%s AND delivery_status='sent'",
                       (now, cid))
    return True


OPEN = """ FROM case_details WHERE primary_id=ANY(%s) AND state='active'
           AND current_version AND expires_at>%s """


async def queue_page(conn, scope, now, after, size, *, by_time=False):
    # The anchor may already be resolved by another moderator.
    rank = '0::bigint' if by_time else 'coalesce(-review_score(result),1)'
    anchor = 0
    prev = []
    if after:
        if not by_time:
            row = await (await conn.execute('SELECT review_score(result) FROM case_details WHERE id=%s',
                                            (after,))).fetchone()
            anchor = -row[0] if row and row[0] is not None else 1
        prev = await (await conn.execute('SELECT id' + OPEN + f"""
            AND ({rank},id)<=(%s,%s) ORDER BY {rank} DESC,id DESC LIMIT %s
        """, (scope, now, anchor, after, size + 1))).fetchall()
    rows = await (await conn.execute("""
        SELECT id,kind,CASE WHEN kind='post' THEN channel_title ELSE group_title END,
            chat_id,message_thread_id,body,expires_at,tg_date,review_score(result)
    """ + OPEN + f""" AND (%s=0 OR ({rank},id)>(%s,%s)) ORDER BY {rank},id LIMIT %s""",
        (scope, now, after, anchor, after, size + 1))).fetchall()
    earlier = prev[size][0] if len(prev) > size else 0
    return rows[:size], earlier, bool(prev), len(rows) > size


async def skip_snapshot(conn, scope, user, now, *, visible=None, before=None):
    row = await (await conn.execute('SELECT array_agg(id ORDER BY id)' + OPEN + """
        AND %s=ANY(moderators) AND (%s::bigint[] IS NULL OR id=ANY(%s))
        AND (%s::timestamptz IS NULL OR tg_date<%s)
    """, (scope, now, user, visible, visible, before, before))).fetchone()
    return row[0] or []


async def skip(conn, scope, user, now, ids):
    # Lock in the same order for overlapping confirmations, then recheck the live scope.
    await conn.execute("SELECT id FROM review_cases WHERE id=ANY(%s) AND status='open' ORDER BY id FOR UPDATE",
                       (ids,))
    rows = await (await conn.execute("""
        UPDATE review_cases SET status='resolved',decision='skip',decided_by=%s,decided_at=%s
        WHERE status='open' AND id IN (SELECT id""" + OPEN + """
            AND %s=ANY(moderators) AND id=ANY(%s)) RETURNING id
    """, (user, now, scope, now, user, ids))).fetchall()
    if rows:
        await close_notifications(conn, [row[0] for row in rows], now)
    return len(rows)
