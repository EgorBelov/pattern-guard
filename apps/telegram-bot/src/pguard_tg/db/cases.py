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


async def open_case(conn, submission_id, moderators):
    cur = await conn.execute('''
        INSERT INTO review_cases(submission_id,status) VALUES (%s,'open')
        ON CONFLICT DO NOTHING RETURNING id
    ''', (submission_id,))
    row = await cur.fetchone()
    if row:
        await conn.execute('''
            INSERT INTO notifications(case_id, moderator_id, notification_chat_id, delivery_status)
            SELECT %s,user_id,private_chat_id,'pending' FROM recipients
            WHERE active AND user_id=ANY(%s) ON CONFLICT DO NOTHING
        ''', (row[0], moderators))
