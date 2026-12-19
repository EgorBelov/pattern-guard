import asyncio
import hashlib
import math
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from html import escape

from pguard_tg.db import reports
from pguard_tg.db.sources import connections

from ..app.diagnostics import require_access
from ..clients.common import ApiError
from .dialog import DENIED, PrivatePages, reply
from .render import KINDS, LABELS, REASONS, age, button, keyboard, short, topic

utcnow = partial(datetime.now, UTC)
STOP = keyboard([button('Остановить ленту', '/stream stop')])


@dataclass
class StopMessage:
    mid: int

    async def send(self, conn, telegram, user):
        await telegram.edit(user, self.mid, 'Лента остановлена.', keyboard([button('‹ В меню', 'home')]))
        await conn.execute('DELETE FROM private_redactions WHERE user_id=%s AND message_id=%s', (user, self.mid))


def _line(row, now):
    status = row['status']
    notes = ''
    if row['stale'] or status == 'superseded':
        icon = '🔁'
    elif row['skip_reason']:
        icon, notes = '—', 'Пропущено'
    elif status in ('pending_submit', 'submitted', 'stalled', None):
        icon = '⏳'
    elif row.get('auto_status'):
        icon, notes = {
            'success': ('🗑', 'Удалено автоматически'),
            'unknown': ('❓', 'Проверьте оригинал — исход удаления неизвестен'),
            'gone': ('—', 'Сообщение уже недоступно'),
            'cancelled': ('—', 'Автоудаление отменено'),
        }.get(row['auto_status'], ('⏳', 'Автоудаление'))
    elif row.get('auto_error'):
        icon, notes = '⚠', 'Автоудаление не выполнено'
    elif status == 'completed' and row['recommendation'] in ('allow', 'review'):
        icon = '✅' if row['recommendation'] == 'allow' else '⚠'
        matched = row['matched'] if isinstance(row['matched'], list) else []
        notes = ', '.join(label for code, label in LABELS.items() if code in matched)
        if not notes and row['recommendation'] == 'review':
            notes = 'Локальное правило' if row['reason'] == 'local_rule' else REASONS.get(row['reason'], 'Проверка')
    elif status == 'needs_review':
        icon, notes = '⚠', 'Без оценки'
    else:
        icon, notes = '❌', 'Проверка не завершена'
    received = row['received_at']
    source = KINDS[row['kind']].lower()
    if 'chat_id' in row:
        title = ' '.join((row['title'] or str(row['chat_id'])).split())
        source += f" · {short(title, 24)}{topic(row['message_thread_id'])}"
    body = short(' '.join((row['body'] or '—').split()), 60)
    stamp = age(row.get('tg_date', received), now)
    line = f'{icon} {source} · {stamp}\n{body}'
    if notes:
        line += ' · ' + notes
    if row['finished_at']:
        line += f" · {max(0, (row['finished_at'] - received).total_seconds()):.1f} с"
    return line


def _pages(rows, now=None):
    now = now or utcnow()
    # Count UTF-16 units before HTML escaping, including the newline between rows.
    pages, lines, size = [], [], 0
    for row in rows:
        line = _line(row, now)
        units = len(line.encode('utf-16-le')) // 2 + 2
        if size + units > 4096:
            pages.append(lines)
            lines, size = [], 0
        lines.append(line)
        size += units
    pages.append(lines or ['Событий пока нет.'])
    return PrivatePages([escape('\n\n'.join(page), quote=False) for page in pages])


def _local(hours, data, title):
    latency = '—' if data['median'] is None else f"{max(0, data['median']):.1f} с"
    card = ''
    if data['median_card'] is not None:
        card = f"От результата до карточки: медиана {data['median_card']:.1f} с · p95 {data['p95_card']:.1f} с\n"
    return (f'<b>Бот · {hours} ч · {escape(title)}</b>\n'
            f"Получено: {data['received']} · allow: {data['allowed']} · review: {data['review']} · без оценки: {data['manual']} · ошибок: {data['errors']}\n"
            f"Посты: {data['posts']} · комментарии: {data['comments']} · сообщения чата: {data['chat_messages']}\n"
            f"Создано дел: посты {data['post_cases']} · комментарии {data['comment_cases']} · чат {data['chat_cases']}\n"
            f'Медиана до результата: {latency}\n{card}'
            f"Уникальные решения: оставить {data['kept']}, закрыть {data['closed']}, удалить {data['requested']}\n"
            f"Удалено: {data['deleted']} · исход неизвестен: {data['unknown']}\n"
            f"Причина: пропущено {data['skipped']}, без ответа {data['unanswered']}\n"
            f"Аудит: выбрано allow {data['sampled_allow']}, review {data['sampled_review']}; "
            f"ответов {data['answered']}, unsure {data['unsure']}, allow → review {data['missed']}")


def _count(value):
    if type(value) is not int or not 0 <= value < 2**63:
        raise ValueError('invalid_counter')
    return value


async def _analytics(guard, hours):
    title = f'<b>Ядро · {hours} ч · вся интеграция, live, включая повторы</b>\n'
    try:
        summary, signals, usage = await asyncio.gather(*(
            guard.analytics(report, hours) for report in ('summary', 'signals', 'usage')))
        counts = ', '.join(f'{label}: {_count(signals[key])}' for key, label in LABELS.items() if key in signals)
        cost = usage['known_cost_usd']
        if type(cost) not in (int, float) or not math.isfinite(cost) or cost < 0:
            raise ValueError('invalid_cost')
        return (title + f"Попыток: {_count(summary['classifications'])} · allow: {_count(summary['allowed'])} · "
                f"review: {_count(summary['review'])} · ошибок: {_count(summary['errors'])}\n"
                f"Сигналы: {counts or '—'}\nВызовов модели: {_count(usage['calls'])} · "
                f"известная стоимость: {cost:.6g} USD · без цены: {_count(usage['unpriced_calls'])}")
    except (ApiError, KeyError, TypeError, ValueError, OverflowError):
        return title + 'Аналитика временно недоступна.'


async def prepare(conn, dialog, telegram, settings, guard, now, sources):
    user, command = dialog.user, dialog.command
    if not sources:
        return reply(DENIED)
    channels = [connections.primary_id(p) for p in sources]
    details = command.split()[0] == '/stats_full'
    command = command.replace('/stats_full', '/stats', 1)
    title = 'Все источники'
    selected = re.fullmatch(r'/stats (-[1-9][0-9]{0,17})', command)
    if selected:
        cid = int(selected[1])
        if cid not in channels:
            return reply(DENIED)
        source = sources[channels.index(cid)]
        title = short(source['channel_title'] or source['group_title'] or cid)
        channels = [cid]
    last = re.fullmatch(r'/last(?: ([0-9]{1,2}))?', command)
    if last and not 1 <= int(last[1] or 20) <= 50:
        last = None
    if not last and not selected and command not in ('/stream', '/stream stop', '/stopstream', '/stats'):
        return reply('Используйте /stream, /stream stop, /last N (1–50) или /stats.')

    # No HTTP inside the update transaction. Recheck the local scope before disclosure.
    core = None
    if details and command == '/stats' and user == settings.telegram.owner_id and guard is not None:
        _, all_sources = await reports.scope(conn, user, channels)
        if all_sources:
            core = await asyncio.gather(*(_analytics(guard, hours) for hours in (1, 24)))

    async def handle(conn, now):
        chats, all_sources = await reports.scope(conn, user, channels)
        if not chats:
            return DENIED, None
        if command in ('/stream stop', '/stopstream'):
            mid = await reports.stop(conn, user, message_id=dialog.message_id if dialog.callback and dialog.command != '/stopstream' else None)
            if mid:
                return StopMessage(mid)
            return 'Эта лента уже остановлена.' if dialog.callback else 'Лента остановлена.', None
        if command == '/stream':
            await reports.start(conn, user, now)
            if dialog.callback:
                return 'Лента включена на 15 минут.', keyboard([button('Остановить ленту', '/stopstream'),
                                                              button('‹ В меню', 'home')])
            return None
        if last:
            rows = await reports.recent(conn, chats, now, int(last[1] or 20))
            pages = _pages(rows, now)
            pages.expires_at = min((row['expires_at'] for row in rows if row['body']), default=None)
            return pages
        if not details:
            data = await reports.stats(conn, chats, now, 24)
            text = (f"<b>{escape(title)} · 24 часа</b>\nПолучено: {data['received']}\n"
                    f"На проверку направлено: {data['review'] + data['manual']}\n"
                    f"Из них без оценки: {data['manual']}\nОшибок: {data['errors']}")
            return text, keyboard([button('Технические детали', command.replace('/stats', '/stats_full'))])
        sections = [_local(h, await reports.stats(conn, chats, now, h), title) for h in (1, 24)]
        if core and all_sources:
            sections.extend(core)
        return '\n\n'.join(sections), None

    return handle


async def refresh_once(pool, telegram, settings, clock=utcnow):
    async with pool.connection() as conn:
        view = await reports.claim(conn, clock())
        if not view:
            return 0
        user, token = view['user_id'], view['token']
        sources = await connections.sources(conn, user=user)
    channels = []
    sending = False
    try:
        for source in sources:
            if source['state'] == 'disconnected':
                continue
            try:
                await require_access(telegram, connections.primary_id(source), source['discussion_chat_id'], user)
            except ApiError as exc:
                if exc.retryable:
                    raise
                continue
            channels.append(connections.primary_id(source))
        async with pool.connection() as conn:
            chats, _ = await reports.scope(conn, user, channels)
            if not chats:
                await reports.stop(conn, user, token)
                return 1
            text = _pages(await reports.recent(conn, chats, clock(), 15), clock()).messages[0]
            digest = hashlib.sha256(text.encode()).hexdigest()
            if digest == view['last_render_hash']:
                await reports.finish(conn, view, clock())
                return 1
            if not await reports.ready(conn, view, clock()):
                return 1
        if view['message_id'] is None:
            sending = True
            view['message_id'] = await telegram.send(user, text, STOP)
        else:
            await telegram.edit(user, view['message_id'], text, STOP, parse_mode='HTML')
        view['last_render_hash'] = digest
    except ApiError as exc:
        async with pool.connection() as conn:
            if exc.status == 429 or (exc.retryable and not sending):
                await reports.finish(conn, view, clock(), exc.retry_after)
            else:
                # A timeout on sendMessage may mean it reached the chat. Never send a duplicate.
                await reports.stop(conn, user, token)
        return 1
    async with pool.connection() as conn:
        await reports.finish(conn, view, clock())
    return 1
