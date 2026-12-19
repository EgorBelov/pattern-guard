import asyncio
import logging

from ..clients.common import ApiError
from .render import button, keyboard

logger = logging.getLogger(__name__)

MODERATOR = (
    ('pending', 'На проверке'),
    ('last', 'Последние сообщения'),
    ('stream', 'Включить живую ленту'),
    ('stopstream', 'Остановить ленту'),
    ('stats', 'Статистика за час и сутки'),
    ('connections', 'Источники и настройки'),
    ('status', 'Состояние сервиса'),
    ('help', 'Подсказки по командам'),
)
REVIEWER = (('audit', 'Независимая проверка'),)
START = (('start', 'Начать / Главное меню'),)


def home(sources, connect, counts):
    if not sources:
        return ('<b>Подключите первый источник</b>\n'
                'Вы и бот должны быть администраторами. Для канала с обсуждениями '
                'проверьте права и в связанной группе. Право удаления не требуется.',
                keyboard(*([item] for item in connect)))
    count = sum(counts.values())
    title = f'На проверке · {count}' if count else 'Всё проверено'
    summary = ' · '.join(f'{name} {counts[key]}' for key, name in
                         [('post', 'Посты'), ('comment', 'Комментарии'), ('chat_message', 'Чат')]
                         if counts.get(key))
    queue = button(f'Разобрать очередь ({count})', '/pending') if count else button('Обновить очередь', 'home')
    rows = [[queue]]
    rows.extend([[button(f'Источники ({len(sources)})', 'connections'), button('Статистика', '/stats')],
                 [button('Ещё', 'more')]])
    return f'<b>{title}</b>' + (f'\n{summary}' if summary else ''), keyboard(*rows)


def more():
    return keyboard([button('Последние сообщения', '/last'), button('Лента', '/stream')],
                    [button('Состояние сервиса', '/status'), button('Помощь', '/help')])


async def sync(pool, telegram, settings, installed):
    async with pool.connection() as conn:
        rows = await (await conn.execute('''
            SELECT user_id,
                EXISTS (SELECT 1 FROM sources WHERE user_id=ANY(moderators) AND state<>'disconnected'),
                EXISTS (SELECT 1 FROM sources WHERE user_id=ANY(reviewers) AND state<>'disconnected'),
                EXISTS (SELECT 1 FROM registration_invites WHERE claimed_by=user_id)
            FROM recipients WHERE active AND user_id=private_chat_id
        ''')).fetchall()
    for user in installed.keys() - {row[0] for row in rows}:
        del installed[user]
    for user, moderator, reviewer, invited in rows:
        commands = START
        if reviewer:
            commands = START + REVIEWER
        elif (moderator or settings.telegram.configured_operator(user)
              or settings.telegram.registration == 'public'
              or (settings.telegram.registration == 'invite' and invited)):
            commands = START + MODERATOR
        if installed.get(user) == commands:
            continue
        try:
            await telegram.menu(user, commands)
        except ApiError as exc:
            logger.warning('menu_unavailable code=%s', exc.code)
            if exc.status == 429:
                await asyncio.sleep(max(1, exc.retry_after))
                break
        else:
            installed[user] = commands
