from datetime import timedelta

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from pguard_tg.clients.common import ApiError


async def bind_chats(conn, settings):
    tg = settings.telegram
    async with conn.transaction():
        await conn.execute('INSERT INTO polling_state(bot_id) VALUES (%s) ON CONFLICT DO NOTHING', (tg.bot_id,))
        if await (await conn.execute('SELECT bot_id FROM polling_state')).fetchone() != (tg.bot_id,):
            raise ApiError('polling_identity_mismatch')
        cur = await conn.execute("""
            SELECT channel_id,discussion_chat_id FROM connections WHERE state='legacy' FOR UPDATE
        """)
        legacy = await cur.fetchone()
        if legacy:
            if not tg.owner_id:
                raise ApiError("legacy_owner_required")
            if tg.channel_id and legacy != (tg.channel_id, tg.discussion_chat_id):
                raise ApiError('polling_identity_mismatch')
            await conn.execute("""
                UPDATE connections SET state='active',owner_id=%s,moderators=%s,reviewers=%s,profile_id=%s
                WHERE state='legacy'
            """, (tg.owner_id, sorted({tg.owner_id, *tg.moderators}), tg.reviewers, settings.service.profile_id))


async def read_offset(conn, now):
    row = await (await conn.execute('SELECT next_offset,last_update_at FROM polling_state')).fetchone()
    if not row:
        raise ApiError('polling_not_configured')
    offset, last = row
    return None if last and now - last >= timedelta(days=7) else offset


async def record_root(conn, chat, mid, channel, post):
    await conn.execute('''
        INSERT INTO discussion_roots VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING
    ''', (chat, mid, channel, post))
    cur = await conn.execute('''
        SELECT channel_id, post_id FROM discussion_roots WHERE discussion_chat_id=%s AND root_message_id=%s
    ''', (chat, mid))
    return await cur.fetchone() == (channel, post)


async def lock_head(conn, chat, mid):
    await conn.execute('''
        INSERT INTO message_heads(chat_id,message_id) VALUES (%s,%s) ON CONFLICT DO NOTHING
    ''', (chat, mid))
    cur = await conn.execute('''
        SELECT version FROM message_heads WHERE chat_id=%s AND message_id=%s FOR UPDATE
    ''', (chat, mid))
    return (await cur.fetchone())[0]


async def latest(conn, chat, mid):
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute('''
            SELECT m.* FROM messages m JOIN message_heads h USING(chat_id,message_id,version)
            WHERE m.chat_id=%s AND m.message_id=%s
        ''', (chat, mid))
        return await cur.fetchone()


async def ancestry(conn, chat, parent):
    cur = await conn.execute("""
        SELECT root_message_id FROM discussion_roots WHERE discussion_chat_id=%s AND root_message_id=%s
    """, (chat, parent))
    if await cur.fetchone():
        return 'comment', parent
    message = await latest(conn, chat, parent)
    if message and message['link_status'] in ('linked', 'chat'):
        return message['kind'], message['root_message_id']
    return None, None


async def context(conn, message, now):
    parent = message['reply_to_message_id']
    if parent is None:
        return []
    chat = message['chat_id']
    expected_kind = message['kind']
    if parent == message['root_message_id']:
        cur = await conn.execute('''
            SELECT channel_id,post_id FROM discussion_roots WHERE discussion_chat_id=%s AND root_message_id=%s
        ''', (chat, parent))
        chat, parent = await cur.fetchone()
        expected_kind = 'post'
    row = await latest(conn, chat, parent)
    if not row or row['kind'] != expected_kind or row['skip_reason']:
        return []
    if expected_kind == 'comment' and row['root_message_id'] != message['root_message_id']:
        return []
    if row['message_thread_id'] != message['message_thread_id']:
        return []
    if row['body'] and row['expires_at'] > now:
        return [{'message_id': f'{chat}:{parent}', 'text': row['body'], 'expires_at': row['expires_at']}]
    return []


async def insert_message(conn, message, version, event_id, parent, root, skip, now, retention_days, *,
                         pending_chat=False, profile_id=None, profile_version_id=None, auto_revision=None):
    if message.kind == 'comment':
        status = 'linked' if root else 'unlinked' if skip else 'pending_link'
    else:
        status = 'post' if message.kind == 'post' else 'chat'
    await conn.execute('UPDATE message_heads SET version=%s WHERE chat_id=%s AND message_id=%s',
                       (version, message.chat_id, message.message_id))
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute('''
            INSERT INTO messages(chat_id,message_id,version,event_id,kind,reply_to_message_id,
                root_message_id,link_status,skip_reason,body,tg_date,received_at,expires_at,message_thread_id,pending_chat_allowed,
                intake_profile_id,intake_version_id,auto_revision)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *
        ''', (message.chat_id, message.message_id, version, event_id, message.kind, parent, root,
              status, skip, None if skip else message.body, message.date, now, now + timedelta(days=retention_days),
              message.message_thread_id, pending_chat, profile_id, profile_version_id, auto_revision))
        return await cur.fetchone()


async def enqueue(conn, message, payload, now, context_expiry):
    cur = await conn.execute('''
        INSERT INTO submissions(chat_id,message_id,version,status,payload,context_snapshot,next_at,context_expires_at)
        VALUES (%s,%s,%s,'pending_submit',%s,%s,%s,%s) RETURNING id
    ''', (message['chat_id'], message['message_id'], message['version'],
          Jsonb(payload), Jsonb(payload['context']), now, context_expiry))
    return (await cur.fetchone())[0]


async def pending(conn, now):
    # Only lock candidates that can progress so missing parents cannot starve the rest.
    cur = await conn.execute('''
        SELECT h.chat_id,h.message_id,h.version FROM message_heads h
        JOIN messages m USING(chat_id,message_id,version)
        WHERE m.link_status='pending_link' AND (
            m.received_at <= %s OR m.expires_at <= %s OR
            EXISTS (SELECT 1 FROM discussion_roots r WHERE r.discussion_chat_id=m.chat_id
                    AND r.root_message_id=m.reply_to_message_id) OR
            EXISTS (SELECT 1 FROM message_heads p JOIN messages pm USING(chat_id,message_id,version)
                    WHERE p.chat_id=m.chat_id AND p.message_id=m.reply_to_message_id AND pm.link_status IN ('linked','chat')))
        ORDER BY m.received_at LIMIT 50 FOR UPDATE OF h SKIP LOCKED
    ''', (now - timedelta(minutes=10), now))
    return await cur.fetchall()
