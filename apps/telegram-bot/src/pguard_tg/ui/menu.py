import asyncio
import logging

from ..clients.common import ApiError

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
START = (('start', 'Главное меню'),)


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
            commands = REVIEWER + START
        elif (moderator or settings.telegram.configured_operator(user)
              or settings.telegram.registration == 'public'
              or (settings.telegram.registration == 'invite' and invited)):
            commands = MODERATOR + START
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
