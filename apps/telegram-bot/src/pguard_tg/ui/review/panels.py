"""Private queue screens. Only IDs and allowed actions live beyond the current render."""
import asyncio
import re
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from html import escape

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from pguard_tg.app.diagnostics import accessible, check_delete, require_access
from pguard_tg.clients.common import ApiError
from pguard_tg.config import Settings
from pguard_tg.db.review import actions, cases
from pguard_tg.db.sources.connections import primary_id
from pguard_tg.timing import utcnow
from pguard_tg.ui import render
from pguard_tg.ui.dialog import DENIED, Dialog, reply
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
    by_time: bool = False
    skip_ids: list = field(default_factory=list)

    async def bind(self, conn, user, mid, now, *, staging=False):
        allowed = ['outcome'] if self.pending_delete else []
        for row in self.markup['inline_keyboard']:
            for key in row:
                if 'callback_data' in key:
                    allowed.append(key['callback_data'])
                    key['callback_data'] = f'q:{self.revision}:{len(allowed)-1}'
        await conn.execute("""
            INSERT INTO moderator_panels(user_id,message_id,revision,actions,page_after,channel,visible,expires_at,check_at,by_time,skip_ids)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT(user_id) DO UPDATE SET message_id=excluded.message_id,revision=excluded.revision,
                actions=excluded.actions,page_after=excluded.page_after,channel=excluded.channel,
                visible=excluded.visible,by_time=excluded.by_time,skip_ids=excluded.skip_ids,
                expires_at=CASE WHEN %s THEN least(moderator_panels.expires_at,excluded.expires_at)
                                ELSE excluded.expires_at END,check_at=excluded.check_at
        """, (user, mid, self.revision, Jsonb(allowed), self.after, self.channel, self.ids, self.deadline, now, self.by_time, self.skip_ids, staging))


async def page(conn, channels, after, now, channel=None, *, by_time=False):
    if channel is not None and channel not in channels:
        return Screen(DENIED, keyboard([button('В меню', 'home')]))
    scope = [channel] if channel else channels
    rows, earlier, has_previous, has_next = await cases.queue_page(conn, scope, now, after, size=5, by_time=by_time)
    if not rows and after:
        return await page(conn, channels, 0, now, channel, by_time=by_time)
    lines = [f'<b>На проверке</b> · на {now:%H:%M} UTC' if rows else 'Нет открытых сообщений.']
    numbers, nav = [], []
    ids, deadlines = [], []
    for i, (cid, kind, title, chat, thread, body, expires, date, score) in enumerate(rows, 1):
        ids.append(cid)
        deadlines.append(expires)
        header = f'{i}. {points(score)} · {render.KINDS[kind]} · {render.short(title or chat, 36)}{render.topic(thread)}'
        preview = render.short(' '.join((body or '—').split()), 85)
        lines.append(f'{escape(header)} · {render.age(date, now)}\n{escape(preview)}')
        numbers.append(button(str(i), f'open:{cid}'))
    if has_previous:
        nav.append(button('‹ Ранее', f'page:{earlier}'))
    if has_next:
        nav.append(button('Далее ›', f'page:{ids[-1]}'))
    if not rows:
        nav.append(button('Обновить', 'page:0'))
    controls = []
    if rows:
        controls = [button('По баллам' if by_time else 'По времени', 'sort'),
                    button('Массовый пропуск', 'bulk')]
        lines[0] += ' · ' + ('по времени' if by_time else 'по баллам')
    back = [button('‹ Назад', f'source:{channel}')] if channel else []
    return Screen('\n\n'.join(lines), keyboard(numbers, nav, controls, back + [button('В меню', 'home')]), after,
                  channel, ids, min(deadlines, default=None), by_time=by_time)


def points(score):
    return 'Без оценки' if score is None else f'🔥 {score}'


async def current(conn, user, mid, view, now):
    return await (await conn.execute("""SELECT 1 FROM moderator_panels WHERE user_id=%s AND message_id=%s
        AND revision=%s AND (expires_at IS NULL OR expires_at>%s) FOR UPDATE""",
        (user, mid, view['revision'], now))).fetchone()


BULK = {'page': 'Текущая страница', 'day': 'Старше 24 часов', 'week': 'Старше 7 дней', 'all': 'Все сообщения'}


def bulk(dialog, view, channels):
    async def save(conn, now):
        user = dialog.user
        if not await current(conn, user, dialog.message_id, view, now):
            return None
        channel, after, by_time = view['channel'], view['page_after'], view['by_time']
        if channel is not None and channel not in channels:
            return DENIED, None
        scope = [channel] if channel else channels
        back = [button('Отмена', f'page:{after}')]
        title = f'Источник: {channel}' if channel else 'Все доступные источники'
        mode = dialog.command.partition(':')[2]
        if not mode:
            rows = [[button(label, f'bulk:{key}')] for key, label in BULK.items()]
            return Screen(f'<b>Массовый пропуск</b> · {title}', keyboard(*rows, back), after, channel,
                          view['visible'], view['expires_at'], by_time=by_time)
        if mode == 'confirm':
            count = await cases.skip(conn, scope, user, now, view['skip_ids'])
            screen = await page(conn, channels, after, now, channel, by_time=by_time)
            screen.text = f'Пропущено: {count} из {len(view["skip_ids"])}.\n\n' + screen.text
            return screen
        days = {'day': 1, 'week': 7}.get(mode)
        ids = await cases.skip_snapshot(conn, scope, user, now,
            visible=view['visible'] if mode == 'page' else None, before=now - timedelta(days=days) if days else None)
        text = f'{title} · {BULK[mode]}\n\n'
        confirm = []
        if ids:
            text += (f'Пропустить сообщений: {len(ids)}? Проверка завершится для всей команды. '
                     'Оригиналы останутся в чатах. Отзыв модели не отправится.')
            confirm = [button(f'Да, пропустить ({len(ids)})', 'bulk:confirm')]
        else:
            text += 'Нет подходящих сообщений.'
        return Screen(text, keyboard(confirm, back), after, channel, deadline=now + timedelta(minutes=2),
                      by_time=by_time, skip_ids=ids)
    return save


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


@dataclass
class Advance:
    view: dict
    channels: list
    settings: Settings | None
    now: datetime
    previous: dict | None = None

    async def send(self, conn, telegram, user):
        view = self.view
        dialog = Dialog(user, 'next', view['message_id'], callback=True)
        row = self.previous
        if row and row['feedback_due'] and min(row['feedback_due'], row['expires_at']) > self.now:
            text = f'#{row["id"]} · {render.closed(row)}\n\nУкажите причину решения или нажмите «Пропустить».'
            screen = Screen(text, render.question(row), view['page_after'], view['channel'],
                            deadline=min(row['feedback_due'], row['expires_at']), by_time=view['by_time'])
            await display(conn, telegram, dialog, screen, self.now)
            return
        screen = await page(conn, self.channels, view['page_after'], self.now, view['channel'], by_time=view['by_time'])
        if screen.ids:
            view['page_after'] = screen.after
            open_card = await card(conn, dialog, telegram, self.settings, self.now, view,
                                   f'open:{screen.ids[0]}', self.channels)
            async with conn.transaction():
                opened = await open_card(conn, self.now)
            if opened is None:
                return
            if isinstance(opened, Screen):
                screen = opened
        if row:
            screen.text = f'#{row["id"]} · {render.closed(row)}\n\n' + screen.text
        await display(conn, telegram, dialog, screen, self.now)


async def previous(conn, dialog, telegram, settings, now, view, channels):
    # Panels issued before the separate feedback screen still carry previous: callbacks.
    _, cid, code = dialog.command.split(':')
    cid = int(cid)
    user, mid = dialog.user, dialog.message_id
    restore = None
    if view['visible']:
        restore = await card(conn, dialog, telegram, settings, now, view, f"r:{view['visible'][0]}:return", channels)

    async def save(conn, now):
        if not await current(conn, user, mid, view, now):
            return None
        row = await cases.get(conn, cid, user, now)
        accepted = (row and row['primary_id'] in channels and
                    await cases.answer(conn, cid, user, mid, code, now, previous=True))
        screen = (await restore(conn, now) if restore else
                  await page(conn, channels, view['page_after'], now, view['channel'], by_time=view['by_time']))
        if isinstance(screen, Screen):
            screen.text = ('Спасибо.' if accepted else 'Ответ недоступен.') + '\n\n' + screen.text
        return screen
    return save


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
            return Screen(text, markup, after, channel, [cid] if visible else [], deadline, by_time=view['by_time'])

        def stale():
            return result('Проверка уже завершена или сообщение изменилось.', keyboard([back, home]))

        if not await current(conn, user, mid, view, now):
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
            await cases.answer(conn, cid, user, mid, parts[3], now)
            return Advance(view, channels, settings, now)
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
                if choice == 'acknowledge':
                    return Advance(view, channels, settings, now)
                row = await cases.get(conn, cid, user, now)
                if choice == 'keep':
                    return Advance(view, channels, settings, now, row)
                waiting = result(render.closed(row), keyboard([back, home]))
                waiting.pending_delete = True
                return waiting
        if not row['actionable']:
            return stale()
        text, markup = render.card(row, details=action == 'i', delete=bool(offer), now=now)
        if not markup:
            markup = keyboard([button('‹ Назад', f'r:{cid}:return')])
        markup['inline_keyboard'].append([back, home])
        return result(points(row['score']) + ' · ' + text, markup, True)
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
    mid = current[0] if current and dialog.callback else None
    if dialog.command == 'digest' and dialog.message_id != mid:
        await conn.execute('''INSERT INTO private_redactions(user_id,message_id,next_at)
                              VALUES (%s,%s,%s) ON CONFLICT DO NOTHING''', (user, dialog.message_id, now))
    if mid is None:
        mid = await telegram.send(user, 'Загружаю очередь…')
    async with conn.transaction():
        if current and current[0] != mid:
            await retire(conn, user, now)
        card_visible = any(key.get('callback_data', '').startswith('r:')
                           for row in screen.markup['inline_keyboard'] for key in row)
        if not screen.pending_delete and not card_visible:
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


async def cleanup_once(pool, telegram, clock=utcnow):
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


async def result_once(pool, telegram, clock=utcnow, *, settings=None):
    """Advance only if the moderator is still waiting for this deletion."""
    async with pool.connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute("""
                SELECT p.*,n.case_id FROM moderator_panels p JOIN notifications n
                  ON n.moderator_id=p.user_id AND n.chat_message_id=p.message_id
                JOIN moderation_actions a ON a.case_id=n.case_id
                WHERE n.in_panel AND n.asking AND a.status NOT IN ('pending','sending')
                  AND p.actions->>0='outcome' AND p.check_at<=%s LIMIT 1
            """, (clock(),))
            view = await cur.fetchone()
        if not view:
            return 0
        user = view['user_id']
        channels = [primary_id(s) for s in await accessible(conn, telegram, user)]
        async with lock(user):
            now = clock()
            if not await current(conn, user, view['message_id'], view, now):
                return 1
            row = await cases.get(conn, view['case_id'], user, now)
            if not row or row['primary_id'] not in channels:
                async with conn.transaction():
                    await retire(conn, user, now)
                return 1
            await Advance(view, channels, settings, now, row).send(conn, telegram, user)
    return 1
