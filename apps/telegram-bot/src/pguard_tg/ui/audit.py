import re
from datetime import timedelta
from html import escape
from uuid import UUID

from pguard_tg.db.review import audit as db
from pguard_tg.db.sources import connections

from ..app.diagnostics import inspect_saved, require_admin
from ..clients.common import ApiError
from ..queue.feedback import enqueue_control
from .dialog import DENIED, reply
from .render import KINDS, button, keyboard, short, topic

ANSWERS = {'review': 'Проверить', 'allow': 'Допустить', 'unsure': 'Не уверен'}
CLICK = re.compile(r'a:([0-9a-f]{32}):(review|allow|unsure)')
ROLE = re.compile(r'/(reviewer|unreviewer) (-[1-9][0-9]{0,17}) ([1-9][0-9]{0,17})')


def card(row):
    lines = ['Независимая проверка']
    for item in row['context_snapshot'] or []:
        if isinstance(item, dict) and isinstance(item.get('text'), str):
            lines.append('Контекст: ' + short(item['text'], 500))
    label = KINDS[row['kind']] + topic(row['message_thread_id'])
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
    pairs = await connections.sources(conn, user=user, chat=channel)
    if not pairs or connections.primary_id(pairs[0]) != channel or pairs[0]['owner_id'] != user or pairs[0]['state'] == 'disconnected':
        return reply(DENIED)
    pair = pairs[0]
    members = set(pair['reviewers'])
    add = match[1] == 'reviewer'
    if add:
        tg = settings.telegram
        if target == tg.bot_id or tg.configured_operator(target) or target in tg.moderators:
            return reply(DENIED)
        await inspect_saved(telegram, settings, pair, user)
        members.add(target)
        if len(members) > 50:
            return reply('Достигнут лимит проверяющих.')
    else:
        await require_admin(telegram, channel, user)
        members.discard(target)

    async def save(conn, now):
        if add and await connections.sources(conn, user=target):
            return DENIED, None
        if add and not settings.telegram.configured_operator(user) and target not in pair['reviewers']:
            consent = await conn.execute("""
                DELETE FROM reviewer_consents WHERE user_id=%s AND primary_chat_id=%s AND expires_at>%s
            """, (target, channel, now))
            if not consent.rowcount:
                return (f'Попросите проверяющего подтвердить согласие в личке с ботом командой '
                        f'/join_audit {channel}, затем повторите назначение в течение 10 минут.', None)
        if not await connections.change(conn, pair, reviewers=sorted(members)):
            return 'Настройки изменились. Откройте /connections.', None
        if not add:
            await db.release(conn, pair, target)
            return 'Доступ проверяющего отозван.', None
        return 'Проверяющий назначен. Ему нужно открыть /start и выбрать /audit.', None
    return save


async def accessible_samples(conn, telegram, user):
    rows = await (await conn.execute("""
        SELECT source_id,coalesce(channel_id,chat_id),discussion_chat_id FROM sources
        WHERE state='active' AND %s=ANY(reviewers)
    """, (user,))).fetchall()
    allowed = []
    for source_id, primary, discussion in rows:
        try:
            for chat in (primary, discussion):
                if chat is None:
                    continue
                member = await telegram.member(chat, user)
                identity = member.get('user')
                if (not isinstance(identity, dict) or type(identity.get('id')) is not int or identity['id'] != user
                        or member.get('status') not in ('creator', 'administrator', 'member')):
                    break
            else:
                allowed.append(source_id)
        except ApiError:
            continue
    return allowed


async def prepare(conn, dialog, telegram, settings, guard, now):
    user, command = dialog.user, dialog.command
    join = re.fullmatch(r'/join_audit (-[1-9][0-9]{0,17})', command)
    if join and not dialog.callback:
        if settings.telegram.configured_operator(user) or await connections.sources(conn, user=user):
            return reply(DENIED)

        async def consent(conn, now):
            await conn.execute('DELETE FROM reviewer_consents WHERE expires_at<=%s', (now,))
            await conn.execute("""
                INSERT INTO reviewer_consents(user_id,primary_chat_id,expires_at) VALUES (%s,%s,%s)
                ON CONFLICT (user_id) DO UPDATE SET primary_chat_id=excluded.primary_chat_id,
                    expires_at=excluded.expires_at
            """, (user, int(join[1]), now + timedelta(minutes=10)))
            return ('Согласие действует 10 минут. После назначения доступна только независимая проверка. '
                    'Откройте /start после назначения.', None)
        return consent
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
    if settings.telegram.configured_operator(user) or await connections.sources(conn, user=user):
        return reply(DENIED)
    if command in ('/start', '/help', 'home'):
        async def register(conn, now):
            await conn.execute('''
                INSERT INTO recipients(user_id,private_chat_id) VALUES (%s,%s)
                ON CONFLICT (user_id) DO UPDATE SET active=true,private_chat_id=excluded.private_chat_id
            ''', (user, user))
            return 'Независимая проверка · /audit — получить пример.', keyboard([button('Проверить пример', '/audit')])
        return register
    if command == '/audit':
        sources = await accessible_samples(conn, telegram, user)

        async def issue(conn, now):
            row = await db.assign_sample(conn, user, now, sources)
            if not row:
                return 'Нет доступных примеров. Если вы ещё не зарегистрированы, откройте /start.', None
            return card(row)
        return issue
    if dialog.callback and (match := CLICK.fullmatch(command)):
        sources = await accessible_samples(conn, telegram, user)

        async def vote(conn, now):
            row = await db.current(conn, user, now, sources, token=UUID(match[1]), mid=dialog.message_id)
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
