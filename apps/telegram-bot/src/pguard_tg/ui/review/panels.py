"""Private queue screens. Only IDs and allowed actions live beyond the current render."""
import asyncio
import re
import secrets
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from html import escape

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from pguard_tg.app.diagnostics import check_delete, require_access
from pguard_tg.clients.common import ApiError
from pguard_tg.db.review import actions, cases
from pguard_tg.ui import render
from pguard_tg.ui.dialog import DENIED, reply
from pguard_tg.ui.render import button, keyboard

# One polling process. Never let a delayed expiry edit race the next screen.
locks = [asyncio.Lock() for _ in range(64)]


def lock(user):
    return locks[user % len(locks)]


async def detach(conn, user, mid):
    await conn.execute("""
        UPDATE notifications n SET in_panel=false,delivery_status='cancelled',chat_message_id=NULL,
            confirm_token=NULL,confirm_until=NULL,asking=false,needs_edit=false,delete_offered=false
        WHERE moderator_id=%s AND chat_message_id=%s AND in_panel AND NOT EXISTS (
            SELECT 1 FROM moderation_actions a WHERE a.case_id=n.case_id AND a.status IN ('pending','sending'))
    """, (user, mid))


async def retire(conn, user, now):
    old = await (await conn.execute('DELETE FROM moderator_panels WHERE user_id=%s RETURNING message_id',
                                    (user,))).fetchone()
    if old:
        await detach(conn, user, old[0])
        await conn.execute("""INSERT INTO private_redactions(user_id,message_id,next_at)
                              VALUES (%s,%s,%s) ON CONFLICT DO NOTHING""", (user, old[0], now))


@dataclass
class Screen:
    text: str
    markup: dict
    after: int = 0
    channel: int | None = None
    ids: list = field(default_factory=list)
    deadline: datetime | None = None
    revision: str = field(default_factory=lambda: secrets.token_hex(10))

    pending_delete: bool = False

    async def bind(self, conn, user, mid, now, *, staging=False):
        allowed = ['outcome'] if self.pending_delete else []
        for row in self.markup['inline_keyboard']:
            for key in row:
                if 'callback_data' in key:
                    allowed.append(key['callback_data'])
                    key['callback_data'] = f'q:{self.revision}:{len(allowed)-1}'
        await conn.execute("""
            INSERT INTO moderator_panels(user_id,message_id,revision,actions,page_after,channel,visible,expires_at,check_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT(user_id) DO UPDATE SET message_id=excluded.message_id,revision=excluded.revision,
                actions=excluded.actions,page_after=excluded.page_after,channel=excluded.channel,
                visible=excluded.visible,
                expires_at=CASE WHEN %s THEN least(moderator_panels.expires_at,excluded.expires_at)
                                ELSE excluded.expires_at END,check_at=excluded.check_at
        """, (user, mid, self.revision, Jsonb(allowed), self.after, self.channel, self.ids, self.deadline, now, staging))


async def page(conn, channels, after, now, channel=None):
    if channel is not None and channel not in channels:
        return Screen(DENIED, keyboard([button('В меню', 'home')]))
    scope = [channel] if channel else channels
    base = """ FROM case_details WHERE primary_id=ANY(%s) AND state='active'
               AND current_version AND expires_at>%s """
    prev = await (await conn.execute('SELECT id' + base + 'AND id<=%s ORDER BY id DESC LIMIT 6',
                                     (scope, now, after))).fetchall()
    rows = await (await conn.execute("""
        SELECT id,kind,CASE WHEN kind='post' THEN channel_title ELSE group_title END,
            chat_id,message_thread_id,body,expires_at,tg_date
    """ + base + 'AND id>%s ORDER BY id LIMIT 6', (scope, now, after))).fetchall()
    earlier = prev[5][0] if len(prev) > 5 else 0
    if not rows and after:
        return await page(conn, channels, earlier, now, channel)
    lines = [f'<b>На проверке</b> · на {now:%H:%M} UTC' if rows else 'Нет открытых сообщений.']
    numbers, nav = [], []
    for i, (cid, kind, title, chat, thread, body, expires, date) in enumerate(rows[:5], 1):
        header = f'{i}. {render.KINDS[kind]} · {render.short(title or chat, 36)}{render.topic(thread)}'
        preview = render.short(' '.join((body or '—').split()), 85)
        lines.append(f'{escape(header)} · {render.age(date, now)}\n{escape(preview)}')
        numbers.append(button(str(i), f'open:{cid}'))
    if prev:
        nav.append(button('‹ Ранее', f'page:{earlier}'))
    if len(rows) > 5:
        nav.append(button('Далее ›', f'page:{rows[4][0]}'))
    if not rows:
        nav.append(button('Обновить', 'page:0'))
    back = [button('‹ Назад', f'source:{channel}')] if channel else []
    return Screen('\n\n'.join(lines), keyboard(numbers, nav, back + [button('В меню', 'home')]), after,
                  channel, [r[0] for r in rows[:5]], min((r[6] for r in rows[:5]), default=None))


async def prepare(conn, dialog, telegram, settings, now):
    match = re.fullmatch(r'q:([a-f0-9]{20}):(\d{1,2})', dialog.command)
    if not match or not dialog.callback:
        return None
    user, mid = dialog.user, dialog.message_id
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute("""SELECT * FROM moderator_panels WHERE user_id=%s AND message_id=%s AND revision=%s
                             AND (expires_at IS NULL OR expires_at>%s)""", (user, mid, match[1], now))
        view = await cur.fetchone()
    if not view or int(match[2]) >= len(view['actions']):
        return None
    operation = view['actions'][int(match[2])]
    if operation == 'outcome':
        return None
    return view, operation


async def card(conn, dialog, telegram, settings, now, view, op, channels):
    user, mid = dialog.user, dialog.message_id
    after, channel = view['page_after'], view['channel']
    parts = op.split(':')
    cid = int(parts[1])
    case = await cases.get(conn, cid, user, now)
    back = button('‹ К очереди', f'page:{after}')
    home = button('В меню', 'home')
    if not case or case['primary_id'] not in channels:
        return reply(DENIED, keyboard([home]))
    offer = await actions.target(conn, cid, now, settings, user=user)
    if offer:
        try:
            await check_delete(telegram, settings, offer, user)
        except ApiError:
            offer = None
    action = parts[2] if parts[0] == 'r' else 'open'
    if action in ('d', 'p', 'y') and not offer:
        return reply('Удаление недоступно. Проверьте права и настройки источника.', keyboard([back, home]))

    async def save(conn, now):
        def result(text, markup, visible=False):
            deadline = None
            if visible:
                deadline = case['expires_at']
                if case['context_snapshot'] and case['context_expires_at']:
                    deadline = min(deadline, case['context_expires_at'])
            return Screen(text, markup, after, channel, [cid] if visible else [], deadline)

        def stale():
            return result('Проверка уже завершена или сообщение изменилось.', keyboard([back, home]))

        if not await (await conn.execute("""SELECT 1 FROM moderator_panels WHERE user_id=%s AND message_id=%s
                AND revision=%s AND (expires_at IS NULL OR expires_at>%s) FOR UPDATE""",
                (user, mid, view['revision'], now))).fetchone():
            return None
        row = await cases.get(conn, cid, user, now)
        if not row:
            return stale()
        if action == 'open':
            if not row['actionable']:
                return stale()
            await detach(conn, user, mid)
            if await (await conn.execute("""SELECT 1 FROM notifications WHERE moderator_id=%s AND chat_message_id=%s""",
                                         (user, mid))).fetchone():
                return result('Дождитесь результата удаления.', keyboard([back, home]))
            if not await cases.request_card(conn, cid, user, now):
                return result('Карточка отправляется. Повторите позже.', keyboard([back, home]))
            await conn.execute("""UPDATE notifications SET delivery_status='sent',chat_message_id=%s,in_panel=true,
                   asking=false,sent_at=%s,delete_offered=%s,offered_revision=%s WHERE case_id=%s AND moderator_id=%s""",
                   (mid, now, bool(offer), offer and offer['revision'], cid, user))
        elif action == 'c':
            accepted = await cases.answer(conn, cid, user, mid, parts[3], now)
            return result('Спасибо.' if accepted else 'Ответ уже получен или время истекло.',
                          keyboard([button('Следующее', 'next'), home]))
        elif action not in ('i', 'return'):
            choice = {'k': 'keep', 'a': 'acknowledge', 'p': 'confirm', 'd': 'confirm',
                      'y': 'delete', 'x': 'cancel'}[action]
            if not await cases.decide(conn, row, user, mid, choice, now, settings=settings,
                                      token=parts[3] if len(parts) == 4 else None):
                return stale()
            token, = await (await conn.execute("""UPDATE notifications SET needs_edit=false,
                asking=%s WHERE moderator_id=%s AND case_id=%s RETURNING confirm_token""",
                (choice in ('keep', 'delete'), user, cid))).fetchone()
            if choice == 'confirm':
                text, markup = render.confirm_delete(row, token)
                prompt = result(text, markup, True)
                prompt.deadline = min(prompt.deadline, now + timedelta(minutes=2))
                return prompt
            if choice == 'cancel':
                await conn.execute("""UPDATE notifications SET confirm_token=NULL,confirm_until=NULL
                                      WHERE moderator_id=%s AND case_id=%s""", (user, cid))
            else:
                row = await cases.get(conn, cid, user, now)
                if choice == 'acknowledge':
                    return result('Проверка завершена. Пост оставлен.', keyboard([button('Следующее', 'next'), home]))
                markup = render.question(row)
                markup['inline_keyboard'].append([back, home])
                question = result(render.closed(row) + '\nУкажите причину или пропустите.', markup)
                question.pending_delete = choice == 'delete'
                return question
        if not row['actionable']:
            return stale()
        text, markup = render.card(row, details=action == 'i', delete=bool(offer), now=now)
        if not markup:
            markup = keyboard([button('‹ Назад', f'r:{cid}:return')])
        markup['inline_keyboard'].append([back, home])
        return result(text, markup, True)
    return save


async def navigation(conn, user, mid, now):
    if not await (await conn.execute('SELECT 1 FROM recipients WHERE user_id=%s AND active', (user,))).fetchone():
        return
    async with conn.transaction():
        old = await (await conn.execute('SELECT message_id FROM moderator_panels WHERE user_id=%s', (user,))).fetchone()
        if old and old[0] != mid:
            await retire(conn, user, now)
        await detach(conn, user, mid)
        await Screen('', keyboard()).bind(conn, user, mid, now)


async def display(conn, telegram, dialog, screen, now):
    user = dialog.user
    current = await (await conn.execute('SELECT message_id FROM moderator_panels WHERE user_id=%s',
                                        (user,))).fetchone()
    mid = current[0] if current else None
    if dialog.command == 'digest' and dialog.message_id != mid:
        await conn.execute('''INSERT INTO private_redactions(user_id,message_id,next_at)
                              VALUES (%s,%s,%s) ON CONFLICT DO NOTHING''', (user, dialog.message_id, now))
    if mid is None:
        mid = await telegram.send(user, 'Загружаю очередь…')
    async with conn.transaction():
        if not any(key.get('callback_data', '').startswith('r:') for row in screen.markup['inline_keyboard'] for key in row):
            await detach(conn, user, mid)
        # If interrupted before Telegram acknowledges the edit, retain the earlier
        # privacy deadline. A stale cleanup task still has to match this revision.
        await screen.bind(conn, user, mid, now, staging=True)
    try:
        await telegram.edit(user, mid, screen.text, screen.markup, parse_mode='HTML')
        await conn.execute('UPDATE moderator_panels SET expires_at=%s WHERE user_id=%s AND revision=%s',
                           (screen.deadline, user, screen.revision))
    except ApiError as exc:
        await retire(conn, user, now)
        if exc.status != 400:
            raise
        await telegram.send(user, 'Панель недоступна.', keyboard([button('Открыть очередь', '/pending')]))


async def cleanup_once(pool, telegram, clock=lambda: datetime.now(UTC)):
    now = clock()
    async with pool.connection() as conn:
        item = await (await conn.execute("""
            SELECT user_id,message_id,revision,visible,expires_at FROM moderator_panels
            WHERE expires_at IS NOT NULL AND (check_at<=%s OR expires_at<=%s)
            ORDER BY least(expires_at,check_at) LIMIT 1
        """, (now, now))).fetchone()
        if not item:
            return 0
        user, mid, rev, visible, deadline = item
        rows = await (await conn.execute("""
            SELECT d.primary_id,s.discussion_chat_id FROM case_details d JOIN sources s USING(source_id)
            WHERE d.id=ANY(%s) AND d.current_version AND d.state='active' AND %s=ANY(d.moderators)
              AND d.expires_at>%s
        """, (visible, user, now))).fetchall()
        valid = len(rows) == len(visible) and deadline > now
        if valid:
            for chat, linked in set(rows):
                try:
                    await require_access(telegram, chat, linked, user)
                except ApiError:
                    valid = False
                    break
        async with lock(user):
            result = await conn.execute("""UPDATE moderator_panels SET check_at=%s
                WHERE user_id=%s AND revision=%s""", (now + timedelta(seconds=30), user, rev))
            if not result.rowcount or valid:
                return 1
            async with conn.transaction():
                await retire(conn, user, now)
    return 1


async def result_once(pool, telegram, clock=lambda: datetime.now(UTC)):
    """Refresh a pending deletion only while the matching question is on screen."""
    async with pool.connection() as conn:
        item = await (await conn.execute("""
            SELECT p.user_id,p.message_id,p.revision,p.page_after,p.channel,n.case_id
            FROM moderator_panels p JOIN notifications n ON n.moderator_id=p.user_id AND n.chat_message_id=p.message_id
            JOIN moderation_actions a ON a.case_id=n.case_id
            WHERE n.in_panel AND n.asking AND a.status NOT IN ('pending','sending')
              AND p.actions->>0='outcome' AND p.check_at<=%s LIMIT 1
        """, (clock(),))).fetchone()
        if not item:
            return 0
        user, mid, rev, after, channel, cid = item
        row = await cases.get(conn, cid, user, clock())
        if row:
            try:
                await require_access(telegram, row['channel_id'], row['chat_id'], user)
            except ApiError:
                row = None
        async with lock(user):
            async with conn.transaction():
                checked = await conn.execute("""SELECT 1 FROM moderator_panels WHERE user_id=%s AND revision=%s
                                                FOR UPDATE""", (user, rev))
                if not await checked.fetchone():
                    return 1
                if not row:
                    await retire(conn, user, clock())
                    return 1
                markup = render.question(row)
                markup['inline_keyboard'].append([button('‹ К очереди', f'page:{after}'), button('В меню', 'home')])
                screen = Screen(render.closed(row) + '\nУкажите причину или пропустите.', markup, after, channel)
                await screen.bind(conn, user, mid, clock())
            try:
                await telegram.edit(user, mid, screen.text, markup, parse_mode='HTML')
            except ApiError as exc:
                await retire(conn, user, clock())
                if exc.status == 429:
                    raise
    return 1
