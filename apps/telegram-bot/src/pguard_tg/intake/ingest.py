import time
from dataclasses import dataclass, replace
from datetime import timedelta

from pguard_tg.db.delivery import inbox
from pguard_tg.db.review import cases
from pguard_tg.db.sources import connections
from pguard_tg.ui import audit, commands
from pguard_tg.ui.editor.rule_lists import Prompt
from pguard_tg.ui.review import panels
from pguard_tg.ui.sources.connections import REMOVE, cancel_selection, recheck

from .. import timing
from ..clients.common import ApiError
from ..ui.dialog import DENIED, parse
from ..ui.render import button, keyboard
from .normalize import build_event, parse_update


@dataclass(frozen=True)
class Enqueued:
    submission: int
    stamp: int | None


async def _enqueue(conn, row, scope, now):
    post_parent = row['kind'] == 'comment' and row['reply_to_message_id'] == row['root_message_id']
    context = [] if post_parent and not scope.posts else await inbox.context(conn, row, now)
    expiry = context[0].pop("expires_at") if context else None
    payload = build_event(row, context, scope.profile_source_key)
    if row.get('auto_revision') is not None:
        payload['single_pass'] = True
    return await inbox.enqueue(conn, row, payload, now, expiry)


async def _discussion(conn, scope, message, previous):
    parent = message.parent
    if previous and parent is None:
        parent = previous['reply_to_message_id']
    if previous and parent != previous['reply_to_message_id']:
        return replace(message, kind=previous['kind'], skip='invalid_parent', body=None), None
    if not parent:
        if previous and previous['kind'] != 'chat_message':
            return replace(message, skip='invalid_parent', body=None), None
        return replace(message, kind='chat_message'), None
    if message.root_post and not await inbox.record_root(conn, message.chat_id, parent, scope.channel_id,
                                                        message.root_post):
        return replace(message, skip='root_conflict', body=None), None
    kind, root = await inbox.ancestry(conn, message.chat_id, parent)
    if previous and previous['link_status'] in ('chat', 'linked'):
        if kind and (kind, root) != (previous['kind'], previous['root_message_id']):
            return replace(message, skip='root_conflict', body=None), None
        kind, root = previous['kind'], previous['root_message_id']
    return replace(message, kind=kind or 'comment', parent=parent), root


async def _ingest(conn, scope, message, update_id, now, stamp):
    if isinstance(message, str):
        return message
    chat, mid = message.chat_id, message.message_id
    if message.automatic:
        verified = await inbox.record_root(conn, chat, mid, scope.channel_id, message.root_post)
        return 'root' if verified else 'root_conflict'

    version = await inbox.lock_head(conn, chat, mid)
    previous = await inbox.latest(conn, chat, mid) if version else None
    if previous:
        await cases.supersede(conn, chat, mid)
        if previous['link_status'] == 'pending_link':
            await conn.execute("""UPDATE messages SET link_status='unlinked',body=NULL,skip_reason='edited'
                                  WHERE chat_id=%s AND message_id=%s AND version=%s""", (chat, mid, version))
    root = None
    if scope.role == 'discussion':
        if message.edited and not message.parent and not previous:
            await conn.execute('DELETE FROM message_heads WHERE chat_id=%s AND message_id=%s AND version=0',
                               (chat, mid))
            return message.skip or 'unrelated'
        message, root = await _discussion(conn, scope, message, previous)
    elif previous and message.kind == 'chat_message':
        if message.message_thread_id != previous['message_thread_id']:
            message = replace(message, skip='invalid_thread', message_thread_id=previous['message_thread_id'])
        if message.parent is not None and message.parent != previous['reply_to_message_id']:
            message = replace(message, skip='invalid_parent')
        message = replace(message, parent=previous['reply_to_message_id'])

    skip = message.skip
    pending = message.kind == 'comment' and not root and not skip
    if pending:
        # An unknown reply could belong to either mode. Never retain its text on partial consent.
        if not (scope.comments and scope.chat):
            message = replace(message, body=None)
        if not (scope.comments or scope.chat):
            skip = 'disabled'
    elif (root and not scope.comments) or (message.kind == 'chat_message' and not scope.chat):
        skip = skip or 'disabled'
    since = {'post': scope.auto_posts, 'comment': scope.auto_comments,
             'chat_message': scope.auto_chat}.get(message.kind)
    auto = scope.auto_revision if since and message.date > since else None
    row = await inbox.insert_message(conn, message, version + 1, f'{chat}:{update_id}', message.parent,
                                     root, skip, now, scope.retention_days, pending_chat=pending and scope.chat,
                                     profile_id=scope.profile_id, profile_version_id=scope.profile_version_id,
                                     auto_revision=auto)
    if skip:
        return skip
    if row['link_status'] == 'pending_link':
        return 'pending_link'
    return Enqueued(await _enqueue(conn, row, scope, now), stamp)


async def _source(conn, settings, update, uid, now):
    fields = [k for k in ('channel_post', 'edited_channel_post', 'message', 'edited_message') if k in update]
    if len(fields) != 1 or not isinstance(update[fields[0]], dict):
        return 'unsupported'
    raw = update[fields[0]]
    chat = raw.get('chat')
    chat_id = chat.get('id') if isinstance(chat, dict) else None
    if fields == ['message'] and isinstance(chat, dict):
        if chat.get('type') == 'group' and 'migrate_to_chat_id' in raw:
            await connections.record_migration(conn, chat_id, raw['migrate_to_chat_id'])
            return 'group_migration'
        if chat.get('type') == 'supergroup' and 'migrate_from_chat_id' in raw:
            await connections.record_migration(conn, raw['migrate_from_chat_id'], chat_id)
            return 'group_migration'
    scoped = await connections.scoped_settings(conn, settings, chat_id)
    if not scoped:
        # Never restore an old actionable version after an edit during a pause.
        mid = raw.get('message_id')
        if (fields[0].startswith('edited_') and type(chat_id) is int and -(2**63) < chat_id < 0
                and type(mid) is int and 0 < mid < 2**63):
            cur = await conn.execute('SELECT 1 FROM message_heads WHERE chat_id=%s AND message_id=%s FOR UPDATE',
                                     (chat_id, mid))
            if await cur.fetchone():
                await cases.supersede(conn, chat_id, mid)
                await conn.execute("""UPDATE message_heads SET version=version+1
                                      WHERE chat_id=%s AND message_id=%s""", (chat_id, mid))
                await conn.execute("""UPDATE messages SET body=NULL,skip_reason='paused_edit',link_status='unlinked'
                    WHERE chat_id=%s AND message_id=%s AND link_status='pending_link'""", (chat_id, mid))
        return 'other_chat'
    stamp = raw.get('edit_date' if fields[0].startswith('edited_') else 'date')
    return await _ingest(conn, scoped, parse_update(update, scoped), uid, now, stamp)


async def apply_update(conn, settings, update, now, *, advance=False, handler=None, received=None):
    uid = update.get('update_id') if isinstance(update, dict) else None
    if type(uid) is not int or not 0 <= uid < 2**63 - 1:
        raise ApiError('invalid_update_id')
    bot = settings.telegram.bot_id
    response = event = None
    started = time.monotonic()
    async with conn.transaction():
        cur = await conn.execute('''
            INSERT INTO telegram_updates(bot_id,update_id,outcome,received_at) VALUES (%s,%s,'received',%s)
            ON CONFLICT DO NOTHING RETURNING update_id
        ''', (bot, uid, now))
        outcome = 'duplicate'
        if await cur.fetchone():
            if handler:
                response = await handler(conn, now)
                outcome = 'private'
            else:
                outcome = await _source(conn, settings, update, uid, now)
                if isinstance(outcome, Enqueued):
                    event, outcome = outcome, 'enqueued'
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
    if event is not None:
        stamp = event.stamp
        start = (received or now).timestamp()
        age = round((start - stamp) * 1000) if type(stamp) is int and 0 < stamp <= start else None
        timing.emit('intake', event.submission, start=round(start * 1000), age_ms=age, db_ms=timing.elapsed(started))
    return response if handler else outcome


async def respond(conn, telegram, user, update, response, now):
    dialog = parse(update)
    if dialog:
        markup = (response[1] or {}) if isinstance(response, tuple) else {}
        if dialog.command in ('shared', 'users_shared', '/teamlink'):
            if 'inline_keyboard' in markup:
                text = 'Источник выбран.' if dialog.command == 'shared' else 'Приглашение подготовлено.'
                await telegram.send(user, text, REMOVE)
        elif 'keyboard' not in markup and 'remove_keyboard' not in markup and await cancel_selection(conn, user):
            await telegram.send(user, 'Выбор отменён.', REMOVE)
    if isinstance(response, panels.Screen):
        return await panels.display(conn, telegram, dialog, response, now)
    if isinstance(response, Prompt):
        return await response.deliver(conn, telegram, user)
    if not isinstance(response, tuple):
        await response.send(conn, telegram, user)
        return
    if dialog:
        text, markup = response
        command = dialog.command.split(' ', 1)[0]
        navigation = command.startswith('source:') or command in ('connections', '/connections', 'more', '/status', '/status_full', '/pending', '/stats', '/stats_full', '/help')
        if navigation and text != DENIED:
            rows = markup['inline_keyboard'] if markup else []
            back = {'/stats_full': dialog.command.replace('/stats_full', '/stats'), '/status_full': '/status',
                    '/status': 'more', '/help': 'more'}.get(command)
            if command == '/stats' and ' ' in dialog.command:
                back = 'source:' + dialog.command.split()[-1]
            nav = [button('‹ Назад', back)] if back else []
            markup = keyboard(*rows, nav + [button('‹ В меню', 'home')])
            response = text, markup
        if command.startswith('q:') and text.startswith('Кнопка устарела'):
            return
        if command.startswith('q:') and text == DENIED:
            markup = keyboard([button('‹ В меню', 'home')])
            response = text, markup
        if dialog.callback and markup and 'inline_keyboard' in markup and (navigation or command == 'home' or command.startswith(('c:', 'e:', 't:', 'notices', 'digest', 'q:', '/stream'))):
            try:
                mid = dialog.message_id
                if await (await conn.execute('SELECT 1 FROM private_redactions WHERE user_id=%s AND message_id=%s',
                                             (user, mid))).fetchone():
                    current = await (await conn.execute('SELECT message_id FROM moderator_panels WHERE user_id=%s',
                                                        (user,))).fetchone()
                    if not current:
                        mid = await telegram.send(user, text, markup)
                    else:
                        mid = current[0]
                await telegram.edit(user, mid, text, markup, parse_mode='HTML')
                await panels.navigation(conn, user, mid, now)
                return
            except ApiError as exc:
                if exc.status != 400:
                    raise
    if dialog and dialog.callback and dialog.command.startswith(('confirm:', 'cancel:')):
        try:
            await telegram.clear_buttons(user, dialog.message_id)
        except ApiError:
            pass  # The single-use request has already been consumed.
    mid = await telegram.send(user, *response)
    if dialog and response[1] and 'inline_keyboard' in response[1] and (
            navigation or command in ('/start', 'home') or command.startswith(('q:', 'source:'))):
        await panels.navigation(conn, user, mid, now)
    await audit.bind(conn, user, response, mid)


async def receive_once(pool, telegram, settings, clock=timing.utcnow, *, guard=None):
    async with pool.connection() as conn:
        offset = await inbox.read_offset(conn, clock())
    updates = await telegram.get_updates(offset)
    received = clock()
    async with pool.connection() as conn:
        now = clock()
        await conn.execute("""UPDATE polling_state SET delete_after=%s WHERE last_poll_at<=%s
                              AND (delete_after IS NULL OR delete_after<last_poll_at)""",
                           (now, now - timedelta(hours=24)))
        if not updates:
            await conn.execute('UPDATE polling_state SET last_poll_at=%s', (clock(),))
        for update in updates:
            handler = user = None
            if isinstance(update, dict):
                membership = update.get('my_chat_member')
                chat = membership.get('chat') if isinstance(membership, dict) else None
                if isinstance(chat, dict) and type(chat.get('id')) is int and -(2**63) < chat['id'] < 0:
                    await recheck(pool, telegram, settings, chat['id'])
                user, handler = await commands.prepare(conn, update, telegram, settings, guard, clock())
            response = await apply_update(conn, settings, update, clock(), advance=True, handler=handler, received=received)
            if handler and response:
                try:
                    async with panels.lock(user):
                        await respond(conn, telegram, user, update, response, clock())
                except ApiError as exc:
                    if exc.status == 403:
                        await conn.execute('UPDATE recipients SET active=false WHERE user_id=%s', (user,))
    return len(updates)


async def resolve_links_once(pool, settings, clock=timing.utcnow):
    now = clock()
    async with pool.connection() as conn, conn.transaction():
        pending = await inbox.pending(conn, now)
        for chat, mid, version in pending:
            row = await inbox.latest(conn, chat, mid)
            if not row or row['version'] != version or row['link_status'] != 'pending_link':
                continue
            if row['received_at'] + timedelta(minutes=10) <= now or row['expires_at'] <= now:
                await conn.execute('''
                    UPDATE messages SET link_status='unlinked',body=NULL,skip_reason='link_timeout'
                    WHERE chat_id=%s AND message_id=%s AND version=%s
                ''', (chat, mid, version))
                continue
            kind, root = await inbox.ancestry(conn, chat, row['reply_to_message_id'])
            if not kind:
                continue
            scope = await connections.scoped_settings(conn, settings, chat)
            enabled = scope and (scope.comments if root else scope.chat and row['pending_chat_allowed'])
            skip = 'disabled' if not enabled else 'ambiguous_scope' if not row['body'] else None
            await conn.execute("""
                UPDATE messages SET kind=%s,link_status=%s,root_message_id=%s,skip_reason=%s,
                    body=CASE WHEN %s THEN body END
                WHERE chat_id=%s AND message_id=%s AND version=%s
            """, (kind, 'linked' if root else 'chat', root, skip, not skip, chat, mid, version))
            if not skip:
                row.update(kind=kind, root_message_id=root)
                submission = await _enqueue(conn, row, scope, now)
                timing.emit('intake', submission, start=round(row['received_at'].timestamp() * 1000),
                            age_ms=None, db_ms=None)
    return len(pending)
