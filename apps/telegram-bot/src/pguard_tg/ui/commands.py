import asyncio
import re
from html import escape

from ..app.diagnostics import require_admin
from ..clients.common import ApiError
from ..db import cases, connections as db
from . import audit, connections, decisions, stream
from .dialog import DENIED, parse, reply
from .render import button, keyboard, short


async def accessible(conn, telegram, user):
    pairs = []
    for pair in await db.pairs(conn, user=user):
        if pair['state'] == 'disconnected':
            continue
        try:
            await require_admin(telegram, pair['channel_id'], user)
        except ApiError:
            continue
        pairs.append(pair)
    return pairs


async def pending(conn, channels, after, now, channel=None):
    if channel is not None and channel not in channels:
        return reply(DENIED)
    cur = await conn.execute('''
        SELECT id,kind,channel_title,channel_id FROM case_details WHERE channel_id=ANY(%s) AND id>%s
        AND state='active' AND current_version AND expires_at>%s ORDER BY id LIMIT 21
    ''', ([channel] if channel else channels, after, now))
    rows = await cur.fetchall()
    if not rows:
        return reply('Нет открытых кейсов.')
    buttons = [[button(f"#{cid} · {'Пост' if kind == 'post' else 'Комментарий'} · {short(name or source, 36)}",
                       f'/case {cid}')] for cid, kind, name, source in rows[:20]]
    if len(rows) > 20:
        suffix = f' {channel}' if channel else ''
        buttons.append([button('Далее', f'/pending {rows[19][0]}{suffix}')])
    return reply('На проверке · выберите кейс', keyboard(*buttons))


async def status(conn, pairs, guard, now, settings):
    channels = [p['channel_id'] for p in pairs]
    cur = await conn.execute('''
        SELECT count(*), coalesce(extract(epoch FROM %s-min(m.received_at)
            FILTER (WHERE s.status='pending_submit')),0)::bigint FROM submissions s
        JOIN messages m USING(chat_id,message_id,version)
        JOIN connections p ON s.chat_id IN (p.channel_id,p.discussion_chat_id)
        WHERE p.channel_id=ANY(%s) AND s.status IN ('pending_submit','submitted','stalled')
    ''', (now, channels))
    jobs, delay = await cur.fetchone()
    unknown, blocked = await (await conn.execute('''
        SELECT count(*) FILTER (WHERE n.delivery_status='unknown'),count(DISTINCT r.user_id) FILTER (WHERE NOT r.active)
        FROM notifications n JOIN case_details d ON d.id=n.case_id JOIN recipients r ON r.user_id=n.moderator_id
        WHERE d.channel_id=ANY(%s)
    ''', (channels,))).fetchone()
    poll, = await (await conn.execute('SELECT last_poll_at FROM polling_state')).fetchone()
    try:
        info = await guard.status()
        mode = 'принимает' if info.accepting_messages else 'не принимает'
        api = f'API доступен · очередь {mode} задания · воркеров: {info.workers_active}'
        if any(p['profile_id'] not in info.profiles for p in pairs):
            api += '\nВнимание: не все профили доступны.'
    except ApiError:
        api = 'API недоступен'
    profiles = ', '.join(sorted({p['profile_id'] for p in pairs})) or '—'
    paused = sum(p['state'] == 'paused' for p in pairs)
    state = f'Работает: {len(pairs) - paused} · на паузе: {paused}'
    if paused:
        state += '\nВозобновить: /connections → Настроить → Возобновить'
    return reply(escape(f'{state}\n{api}\nПоследний опрос Telegram: {poll or "—"}\nЛокально не завершено: {jobs}'
                        f'\nСтарейшая отправка: {max(0, delay)} с\nДоставка неизвестна: {unknown}'
                        f'\nОтключено получателей: {blocked}\nПрофили: {short(profiles, 500)}\nУдаление: {"вручную" if settings.behavior.deletion_enabled else "выключено"}'))


async def _prepare(conn, dialog, telegram, settings, guard, now):
    user, command = dialog.user, dialog.command
    handler = await audit.prepare(conn, dialog, telegram, settings, guard, now)
    if handler is not None:
        return handler
    setup = settings.telegram.can_connect(user)
    if command.startswith(('r:', '/case ')):
        return await decisions.prepare(conn, dialog, telegram, now, settings)
    started = await (await conn.execute('''SELECT 1 FROM recipients WHERE user_id=%s AND private_chat_id=%s AND active''',
                                       (user, user))).fetchone()
    if command != '/start' and not started:
        return reply(DENIED)
    if command.startswith(('confirm:', 'cancel:')) or command in ('connect', 'shared', '/cancel'):
        return await connections.selection(conn, dialog, telegram, settings, guard, now)
    if command.startswith(('c:', '/profile ', '/add ', '/remove ')):
        return await connections.manage(conn, dialog, telegram, settings, guard)
    pairs = await accessible(conn, telegram, user)
    if not setup and not pairs:
        return reply(DENIED)
    if command.split(' ', 1)[0] in ('/stream', '/stopstream', '/last', '/stats'):
        return await stream.prepare(conn, dialog, telegram, settings, guard, now, pairs)
    channels = [p['channel_id'] for p in pairs]
    connect = [button('Подключить канал', 'connect')] if setup else []
    if command == '/start':
        async def register(conn, now):
            await conn.execute('''
                INSERT INTO recipients(user_id,private_chat_id) VALUES (%s,%s)
                ON CONFLICT (user_id) DO UPDATE SET active=true,private_chat_id=excluded.private_chat_id
            ''', (user, user))
            await cases.backfill(conn, now, user=user, channels=channels)
            count, = await (await conn.execute('''SELECT count(*) FROM case_details WHERE channel_id=ANY(%s)
                AND state='active' AND current_version AND expires_at>%s''', (channels, now))).fetchone()
            return (f'<b>Pattern Guard</b>\nПодключений: {len(pairs)} · на проверке: {count}\n'
                    'Команды доступны в меню рядом с полем ввода.',
                    keyboard(connect, [button('Мои подключения', 'connections')], [button('На проверке', '/pending')],
                             [button('Последние', '/last'), button('Лента', '/stream')],
                             [button('Статистика', '/stats'), button('Статус', '/status')]))
        return register
    if command in ('connections', '/connections'):
        rows = []
        for p in pairs:
            cid = p['channel_id']
            label = f"{short(p['channel_title'] or cid, 34)} · {connections.STATES[p['state']]}"
            row = [button(label, f'/pending 0 {cid}')]
            if p['owner_id'] == user:
                row.append(button('Настроить', f"c:{cid}:{p['revision']}:show"))
            rows.append(row)
        return reply('Мои подключения · нажмите на канал для просмотра очереди.', keyboard(*rows, connect))
    if command == '/status':
        if not pairs:
            return reply('Нет доступных подключений. Откройте /connections.')
        return await status(conn, pairs, guard, now, settings)
    if command == '/case':
        return reply('Введите номер кейса, например /case 123. Открытые кейсы: /pending.')
    if match := re.fullmatch(r'/pending(?: ([0-9]{1,18})(?: (-[0-9]{1,18}))?)?', command):
        return await pending(conn, channels, int(match[1] or 0), now, int(match[2]) if match[2] else None)
    return reply('/start — меню и регистрация уведомлений\n/connections — подключения и настройки\n'
                 '/pending — очередь проверки\n/case 123 — восстановить карточку\n/status — состояние сервиса\n'
                 '/last 20 — последние сообщения (1–50)\n/stream — лента на 15 минут\n'
                 '/stopstream — остановить ленту\n/stats — статистика за час и сутки\n\n'
                 '«Оставить» и «Закрыть» завершают проверку. Причину можно указать в течение 10 минут.')


async def prepare(conn, update, telegram, settings, guard, now):
    """Keep remote checks outside the receipt transaction; the returned handler runs inside it."""
    async def ack():
        query = update.get('callback_query')
        if isinstance(query, dict) and isinstance(query.get('id'), str):
            try:
                async with asyncio.timeout(1):
                    await telegram.answer(query['id'])
            except (ApiError, TimeoutError):
                pass

    async def route():
        dialog = parse(update)
        if not dialog:
            return None, None
        try:
            return dialog.user, await _prepare(conn, dialog, telegram, settings, guard, now)
        except ApiError as exc:
            if exc.retryable:
                return dialog.user, reply('Не удалось проверить доступ. Попробуйте ещё раз.')
            return dialog.user, reply(DENIED)

    if 'callback_query' not in update:
        return await route()
    _, result = await asyncio.gather(ack(), route())
    return result
