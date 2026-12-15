from psycopg.rows import dict_row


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
            UPDATE moderation_actions SET status='cancelled',error_code='edited'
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
        await backfill(conn, now, case_id=row[0])


async def backfill(conn, now, *, case_id=None, user=None, channels=None):
    await conn.execute("""
        INSERT INTO notifications(case_id, moderator_id, notification_chat_id, delivery_status, next_at)
        SELECT d.id,r.user_id,r.private_chat_id,'pending',%s FROM case_details d
        JOIN recipients r ON r.active AND r.user_id=ANY(d.moderators)
        WHERE d.current_version AND d.expires_at>%s AND d.state='active' AND d.notify
            AND (%s::bigint IS NULL OR d.id=%s) AND (%s::bigint IS NULL OR r.user_id=%s)
            AND (%s::bigint[] IS NULL OR d.channel_id=ANY(%s)) ON CONFLICT DO NOTHING
    """, (now, now, case_id, case_id, user, user, channels, channels))


async def get(conn, cid, user, now, *, message=None):
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute("""
            SELECT d.*, (d.current_version AND d.expires_at>%s) AS actionable
            FROM case_details d JOIN recipients r ON r.user_id=%s AND r.active AND r.private_chat_id=r.user_id
            WHERE d.id=%s AND d.state='active' AND r.user_id=ANY(d.moderators)
            AND (%s::bigint IS NULL OR EXISTS (
                SELECT 1 FROM notifications n WHERE n.case_id=d.id AND n.moderator_id=r.user_id
                AND n.notification_chat_id=r.private_chat_id AND n.chat_message_id=%s
                AND n.delivery_status='sent' AND NOT n.needs_edit))
        """, (now, user, cid, message, message))
        return await cur.fetchone()


async def request_card(conn, cid, user, now):
    cur = await conn.execute("""
        INSERT INTO notifications(case_id,moderator_id,notification_chat_id,delivery_status,next_at,requested)
        SELECT %s,user_id,private_chat_id,'pending',%s,true FROM recipients WHERE user_id=%s AND active
        ON CONFLICT (case_id,moderator_id) DO UPDATE SET delivery_status='pending',
            chat_message_id=NULL, sent_at=NULL, needs_edit=false, next_at=excluded.next_at,requested=true
        WHERE notifications.delivery_status<>'sending'
    """, (cid, now, user))
    return cur.rowcount


async def decide(conn, case, user, message, action, now):
    cid = case['id']
    await conn.execute('SELECT version FROM message_heads WHERE chat_id=%s AND message_id=%s FOR UPDATE',
                       (case['chat_id'], case['message_id']))
    await conn.execute('SELECT id FROM submissions WHERE id=%s FOR UPDATE', (case['submission_id'],))
    await conn.execute('SELECT id FROM review_cases WHERE id=%s FOR UPDATE', (cid,))
    await conn.execute('SELECT case_id FROM notifications WHERE case_id=%s AND moderator_id=%s FOR UPDATE', (cid, user))
    row = await get(conn, cid, user, now, message=message)
    if not row or not row['actionable'] or (row['kind'], action) not in (('post','acknowledge'), ('comment','keep')):
        return False
    await conn.execute("""
        UPDATE review_cases SET status='resolved',decision=%s,decided_by=%s,decided_at=%s WHERE id=%s
    """, (action, user, now, cid))
    await conn.execute("""
        UPDATE notifications SET needs_edit=delivery_status IN ('sent','sending'),next_at=%s,
               delivery_status=CASE WHEN delivery_status='pending' THEN 'cancelled' ELSE delivery_status END
        WHERE case_id=%s
    """, (now, cid))
    return True
