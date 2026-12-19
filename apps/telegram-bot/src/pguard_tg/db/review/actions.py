from datetime import timedelta

from psycopg.rows import dict_row

from pguard_tg.db.review import automatic


async def recover(conn, now):
    await conn.execute('''UPDATE moderation_actions SET status=CASE WHEN status='pending' THEN 'cancelled'
                         ELSE 'unknown' END,error_code='restart',finished_at=%s
                         WHERE status IN ('pending','sending')''', (now,))
    for cid, in await (await conn.execute("""
        SELECT case_id FROM moderation_actions WHERE automatic AND status='cancelled' AND error_code='restart'
    """)).fetchall():
        await automatic.reopen(conn, cid, now)
    await conn.execute("""UPDATE notifications SET delete_offered=false,needs_edit=true,confirm_token=NULL,confirm_until=NULL
                          WHERE delete_offered AND delivery_status='sent'""")


async def target(conn, cid, now, settings, *, user=None, pending=False):
    if not settings or not settings.behavior.deletion_enabled:
        return None
    if pending and await (await conn.execute(
            "SELECT 1 FROM moderation_actions WHERE case_id=%s AND automatic", (cid,))).fetchone():
        row = await automatic.target(conn, cid, now, pending=True)
        if row and (row['kind'] == 'chat_message' or settings.behavior.moderate_comments):
            return row
        return None
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute('''
            SELECT t.* FROM moderation_targets t
            WHERE t.id=%s AND t.tg_date>%s AND t.tg_date<=%s AND t.expires_at>%s
              AND ((NOT %s AND t.status='open') OR (%s AND t.decision='delete' AND EXISTS (
                SELECT 1 FROM moderation_actions a JOIN notifications n USING(case_id)
                JOIN recipients r ON r.user_id=n.moderator_id JOIN sources p ON p.source_id=t.source_id
                WHERE a.case_id=t.id AND a.status='pending' AND a.card_id=n.chat_message_id
                  AND n.delivery_status='sent' AND n.delete_offered AND n.offered_revision=t.revision AND n.notification_chat_id=r.private_chat_id
                  AND r.active AND r.private_chat_id=t.decided_by AND r.user_id=t.decided_by
                  AND r.user_id=ANY(p.moderators))))
        ''', (cid, now - timedelta(hours=48), now, now, pending, pending))
        row = await cur.fetchone()
    if not row or (row['decided_by'] if pending else user) not in row['allowed']:
        return None
    enabled = {'post': settings.behavior.moderate_channel_posts, 'comment': settings.behavior.moderate_comments,
               'chat_message': True}[row['kind']]
    return row if enabled else None


async def finish(conn, cid, status, now, error=None):
    expected = 'pending' if status == 'cancelled' else 'sending'
    cur = await conn.execute('''UPDATE moderation_actions SET status=%s,error_code=%s,finished_at=%s
                          WHERE case_id=%s AND status=%s''', (status, error, now, cid, expected))
    if cur.rowcount and status in ('cancelled', 'failed'):
        await automatic.reopen(conn, cid, now)


async def claim(conn, row, settings, clock):
    cid = row['id']
    await conn.execute('SELECT 1 FROM sources WHERE source_id=%s FOR SHARE', (row['source_id'],))
    await conn.execute('SELECT 1 FROM message_heads WHERE chat_id=%s AND message_id=%s FOR UPDATE',
                       (row['chat_id'], row['message_id']))
    await conn.execute('SELECT 1 FROM recipients WHERE user_id=%s FOR SHARE', (row['decided_by'],))
    await conn.execute('SELECT 1 FROM moderation_actions WHERE case_id=%s FOR UPDATE', (cid,))
    await conn.execute('SELECT 1 FROM notifications WHERE case_id=%s AND moderator_id=%s FOR UPDATE',
                       (cid, row['decided_by']))
    now = clock()
    if await target(conn, cid, now, settings, pending=True) != row:
        await finish(conn, cid, 'cancelled', now, 'stale')
        return False
    cur = await conn.execute("""UPDATE moderation_actions SET status='sending',started_at=%s
                                WHERE case_id=%s AND status='pending'""", (now, cid))
    return cur.rowcount == 1
