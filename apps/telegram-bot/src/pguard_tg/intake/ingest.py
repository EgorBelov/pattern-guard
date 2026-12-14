from datetime import datetime, timedelta, timezone

from ..clients.common import ApiError
from ..db import cases, inbox
from .normalize import build_event, parse_update


def utcnow():
    return datetime.now(timezone.utc)


async def _enqueue(conn, row, settings, now):
    context = await inbox.context(conn, row, now)
    payload = build_event(row, context, settings.service.profile_id)
    await inbox.enqueue(conn, row, payload, now)


async def _ingest(conn, settings, message, update_id, now):
    if isinstance(message, str):
        return message
    channel = settings.telegram.channel_id
    chat, mid = message.chat_id, message.message_id
    if message.automatic:
        verified = await inbox.record_root(conn, chat, mid, channel, message.root_post)
        return 'root' if verified else 'root_conflict'

    version = await inbox.lock_head(conn, chat, mid)
    previous = await inbox.latest(conn, chat, mid) if version else None
    if previous:
        await cases.supersede(conn, chat, mid)
        if previous['link_status'] == 'pending_link':
            await conn.execute('''UPDATE messages SET link_status='unlinked',body=NULL,skip_reason='edited'
                                  WHERE chat_id=%s AND message_id=%s AND version=%s''', (chat, mid, version))
    parent, skip, root = message.parent, message.skip, None
    if message.kind == 'comment':
        if not parent and not previous:
            # A standalone edit with no previously tracked version is not a comment.
            await conn.execute('DELETE FROM message_heads WHERE chat_id=%s AND message_id=%s AND version=0',
                               (chat, mid))
            return skip or 'unrelated'
        if message.root_post and not await inbox.record_root(conn, chat, parent, channel, message.root_post):
            skip = 'root_conflict'
        if previous and parent is None:
            parent = previous['reply_to_message_id']
        if parent is not None:
            root = await inbox.linked_root(conn, chat, parent)
        if previous and previous['root_message_id'] is not None:
            if previous['reply_to_message_id'] != parent or (root and root != previous['root_message_id']):
                skip = 'root_conflict'
            else:
                root = previous['root_message_id']
        if skip in ('invalid_parent', 'root_conflict'):
            root = None
    row = await inbox.insert_message(conn, message, version + 1, f'{chat}:{update_id}', parent, root,
                                     skip, now, settings.behavior.retention_days)
    if skip:
        return skip
    if row['link_status'] == 'pending_link':
        return 'pending_link'
    await _enqueue(conn, row, settings, now)
    return 'enqueued'


async def apply_update(conn, settings, update, now, *, advance=False):
    uid = update.get('update_id') if isinstance(update, dict) else None
    if type(uid) is not int or not 0 <= uid < 2**63 - 1:
        raise ApiError('invalid_update_id')
    bot = settings.telegram.bot_id
    message = parse_update(update, settings)
    async with conn.transaction():
        cur = await conn.execute('''
            INSERT INTO telegram_updates(bot_id,update_id,outcome,received_at) VALUES (%s,%s,'received',%s)
            ON CONFLICT DO NOTHING RETURNING update_id
        ''', (bot, uid, now))
        outcome = 'duplicate'
        if await cur.fetchone():
            outcome = await _ingest(conn, settings, message, uid, now)
            await conn.execute('UPDATE telegram_updates SET outcome=%s WHERE bot_id=%s AND update_id=%s',
                               (outcome, bot, uid))
        if advance:
            cur = await conn.execute('''
                UPDATE polling_state SET next_offset=CASE
                    WHEN last_update_at IS NULL OR last_update_at <= %s THEN %s
                    ELSE greatest(next_offset,%s) END, last_update_at=%s,last_poll_at=%s
                WHERE bot_id=%s
            ''', (now - timedelta(days=7), uid + 1, uid + 1, now, now, bot))
            if cur.rowcount != 1:
                raise ApiError('polling_identity_mismatch')
    return outcome


async def receive_once(pool, telegram, settings, clock=utcnow):
    async with pool.connection() as conn:
        offset = await inbox.read_offset(conn, clock())
    updates = await telegram.get_updates(offset)
    async with pool.connection() as conn:
        if not updates:
            await conn.execute('UPDATE polling_state SET last_poll_at=%s', (clock(),))
        for update in updates:
            await apply_update(conn, settings, update, clock(), advance=True)
    return len(updates)


async def resolve_links_once(pool, settings, clock=utcnow):
    now = clock()
    async with pool.connection() as conn, conn.transaction():
        pending = await inbox.pending(conn, now)
        for chat, mid, version in pending:
            row = await inbox.latest(conn, chat, mid)
            if row['version'] != version or row['link_status'] != 'pending_link':
                continue
            if row['received_at'] + timedelta(minutes=10) <= now or row['expires_at'] <= now:
                await conn.execute('''
                    UPDATE messages SET link_status='unlinked',body=NULL,skip_reason='link_timeout'
                    WHERE chat_id=%s AND message_id=%s AND version=%s
                ''', (chat, mid, version))
                continue
            root = await inbox.linked_root(conn, chat, row['reply_to_message_id'])
            if root:
                await conn.execute('''
                    UPDATE messages SET link_status='linked',root_message_id=%s
                    WHERE chat_id=%s AND message_id=%s AND version=%s
                ''', (root, chat, mid, version))
                row['root_message_id'] = root
                await _enqueue(conn, row, settings, now)
    return len(pending)
