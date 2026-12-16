import re
from html import escape
from uuid import UUID

from ..app.diagnostics import inspect_pair, require_admin
from ..db import audit as db, connections
from ..queue.feedback import enqueue_control
from .dialog import DENIED, reply
from .render import button, keyboard, short

ANSWERS = {'review': 'Проверить', 'allow': 'Допустить', 'unsure': 'Не уверен'}
CLICK = re.compile(r'a:([0-9a-f]{32}):(review|allow|unsure)')
ROLE = re.compile(r'/(reviewer|unreviewer) (-[1-9][0-9]{0,17}) ([1-9][0-9]{0,17})')


def card(row):
    lines = ['Независимая проверка']
    for item in row['context_snapshot'] or []:
        if isinstance(item, dict) and isinstance(item.get('text'), str):
            lines.append('Контекст: ' + short(item['text'], 500))
    label = 'Пост' if row['kind'] == 'post' else 'Комментарий'
    lines.append(f"{label}: {row['body']}")
    raw = '\n\n'.join(lines).encode('utf-16-le')
    text = raw[:8100].decode('utf-16-le', 'ignore') + ('…' if len(raw) > 8100 else '')
    return escape(text), keyboard([button(label, f"a:{row['token'].hex}:{code}") for code, label in ANSWERS.items()])


async def bind(conn, user, response, mid):
    # Called only after sendMessage returned a verified private message ID.
    _, markup = response
    rows = (markup or {}).get('inline_keyboard')
    if rows and rows[0] and (match := CLICK.fullmatch(rows[0][0].get('callback_data', ''))):
        await db.bind(conn, user, UUID(match[1]), mid)


async def manage(conn, dialog, telegram, settings, match):
    user, channel, target = dialog.user, int(match[2]), int(match[3])
    pairs = await connections.pairs(conn, user=user, chat=channel)
    if not pairs or pairs[0]['channel_id'] != channel or pairs[0]['owner_id'] != user or pairs[0]['state'] == 'disconnected':
        return reply(DENIED)
    pair = pairs[0]
    members = set(pair['reviewers'])
    add = match[1] == 'reviewer'
    if add:
        tg = settings.telegram
        if target == tg.bot_id or tg.can_connect(target) or target in tg.moderators:
            return reply(DENIED)
        await inspect_pair(telegram, settings, channel, pair['discussion_chat_id'], user)
        members.add(target)
        if len(members) > 50:
            return reply('Достигнут лимит проверяющих.')
    else:
        await require_admin(telegram, channel, user)
        members.discard(target)

    async def save(conn, now):
        if add and await connections.pairs(conn, user=target):
            return DENIED, None
        if not await connections.change(conn, pair, reviewers=sorted(members)):
            return 'Настройки изменились. Откройте /connections.', None
        if not add:
            await db.release(conn, pair, target)
            return 'Доступ проверяющего отозван.', None
        return 'Проверяющий назначен. Ему нужно открыть /start и выбрать /audit.', None
    return save


async def prepare(conn, dialog, telegram, settings, guard, now):
    user, command = dialog.user, dialog.command
    if not await db.reviewer(conn, user):
        if command in ('/audit', '/reviewer', '/unreviewer') or command.startswith('a:'):
            return reply(DENIED)
        if not command.startswith(('/reviewer ', '/unreviewer ')):
            return None
        match = ROLE.fullmatch(command)
        if not match or dialog.callback:
            return reply(DENIED)
        if not await (await conn.execute('''SELECT 1 FROM recipients WHERE user_id=%s AND private_chat_id=%s
                                            AND active''', (user, user))).fetchone():
            return reply(DENIED)
        return await manage(conn, dialog, telegram, settings, match)

    # Fail closed if configuration changed since the owner granted access.
    if settings.telegram.can_connect(user) or await connections.pairs(conn, user=user):
        return reply(DENIED)
    if command == '/start':
        async def register(conn, now):
            await conn.execute('''
                INSERT INTO recipients(user_id,private_chat_id) VALUES (%s,%s)
                ON CONFLICT (user_id) DO UPDATE SET active=true,private_chat_id=excluded.private_chat_id
            ''', (user, user))
            return 'Независимая проверка · /audit — получить пример.', keyboard([button('Проверить пример', '/audit')])
        return register
    if command == '/audit':
        async def issue(conn, now):
            row = await db.assign_sample(conn, user, now)
            if not row:
                return 'Нет доступных примеров. Если вы ещё не зарегистрированы, откройте /start.', None
            return card(row)
        return issue
    if dialog.callback and (match := CLICK.fullmatch(command)):
        async def vote(conn, now):
            row = await db.current(conn, user, now, token=UUID(match[1]), mid=dialog.message_id)
            if not row:
                return DENIED, None
            answer = row['answer'] or match[2]
            if not row['answer']:
                await db.record_answer(conn, row, answer, now)
                await enqueue_control(conn, row, answer, now)
            return (f"Ваш ответ: {ANSWERS[answer]}. Рекомендация сервиса: {ANSWERS[row['sample_class']]}.",
                    keyboard([button('Далее', '/audit')]))
        return vote
    return reply(DENIED)
