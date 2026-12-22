"""One private, single-use team request per owner. Role checks stay in the command handlers."""
import re
import secrets
from dataclasses import replace
from datetime import timedelta
from html import escape

from psycopg.rows import dict_row

from pguard_tg.app.diagnostics import require_access
from pguard_tg.db.sources import connections as db
from pguard_tg.ui import audit
from pguard_tg.ui.dialog import DENIED, reply
from pguard_tg.ui.editor import rules
from pguard_tg.ui.render import button, keyboard
from pguard_tg.ui.sources import connections

EXPIRED = 'Приглашение устарело. Откройте раздел «Команда» заново.'


def begin(pair, reviewer):
    request = secrets.randbelow(2**31 - 1) + 1
    pick = {'request_id': request, 'user_is_bot': False, 'max_quantity': 1}
    markup = {'keyboard': [[{'text': 'Выбрать человека', 'request_users': pick}],
                           [{'text': '/teamlink'}, {'text': 'Отмена'}]],
              'resize_keyboard': True, 'one_time_keyboard': True}

    async def save(conn, now):
        await conn.execute('DELETE FROM connection_requests WHERE user_id=%s', (pair['owner_id'],))
        await conn.execute('DELETE FROM team_requests WHERE owner_id=%s', (pair['owner_id'],))
        await conn.execute("""
            INSERT INTO team_requests(owner_id,source_id,revision,request_id,reviewer,token,stage,expires_at)
            VALUES (%s,%s,%s,%s,%s,%s,'pick',%s)
        """, (pair['owner_id'], pair['source_id'], pair['revision'], request, reviewer,
              secrets.token_hex(16), now + timedelta(minutes=5)))
        role = 'проверяющего' if reviewer else 'модератора'
        return f'Выберите {role}. Если выбор недоступен, нажмите /teamlink для ссылки на подачу заявки.', markup
    return save


async def screen(conn, pair, now):
    rows = [[button('Добавить модератора', rules.link(pair, 'add_mod'))],
            [button('Добавить проверяющего', rules.link(pair, 'add_rev'))]]
    pending = await (await conn.execute("""
        SELECT candidate,token,reviewer FROM team_requests
        WHERE owner_id=%s AND source_id=%s AND revision=%s AND expires_at>%s AND stage='ready'
    """, (pair['owner_id'], pair['source_id'], pair['revision'], now))).fetchone()
    if pending:
        target, token, reviewer = pending
        role = 'проверяющим' if reviewer else 'модератором'
        rows.insert(0, [button(f'Назначить {target} {role}', f't:approve:{token}')])
    for key, label, action in [('moderators', 'Модератор', 'remove'), ('reviewers', 'Проверяющий', 'unreviewer')]:
        for member in pair[key]:
            if member != pair['owner_id']:
                rows.append([button(f'{label} {member} · убрать…', f"t:{action}:{db.primary_id(pair)}:{pair['revision']}:{member}")])
    rows.append([button('‹ Настройки', rules.link(pair, 'show'))])
    return reply('Команда · ' + escape(connections.label(pair)) +
                 '\nПодтверждайте только знакомые заявки. У модераторов может быть право удаления.',
                 keyboard(*rows))


async def prepare(conn, dialog, telegram, settings, guard, now):
    user, cmd = dialog.user, dialog.command
    removal = re.fullmatch(r't:(yes)?(remove|unreviewer):(-\d{1,18}):(\d{1,12}):(\d{1,18})', cmd)
    if removal and dialog.callback:
        yes, action, cid, revision, target = removal.groups()
        pairs = await db.sources(conn, user=user, chat=int(cid))
        if not pairs or pairs[0]['owner_id'] != user or pairs[0]['revision'] != int(revision):
            return reply(DENIED)
        if not yes:
            return reply(f'Убрать участника {target}?', keyboard(
                [button('Да, убрать', cmd.replace('t:', 't:yes', 1)), button('Отмена', rules.link(pairs[0], 'team'))]))
        return await role(conn, dialog, telegram, settings, guard, now, action, cid, target)
    start = re.fullmatch(r'/start team_([0-9a-f]{32})', cmd) if not dialog.callback else None
    click = re.fullmatch(r't:(accept|approve|check|cancel):([0-9a-f]{32})', cmd) if dialog.callback else None
    token = start[1] if start else click[2] if click else None
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute("""SELECT * FROM team_requests WHERE expires_at>%s AND
            ((%s::text IS NULL AND owner_id=%s) OR token=%s)""", (now, token, user, token))
        req = await cur.fetchone()
    if not req:
        return reply(EXPIRED, connections.REMOVE if not dialog.callback else None)
    token, owner = req['token'], req['owner_id']
    pairs = await db.sources(conn, user=owner)
    pair = next((p for p in pairs if p['source_id'] == req['source_id'] and p['owner_id'] == owner
                 and p['revision'] == req['revision'] and p['state'] != 'disconnected'), None)
    if not pair:
        return reply(EXPIRED)
    cid, target = db.primary_id(pair), req['candidate']
    reviewer = req['reviewer']
    if start or (click and click[1] == 'accept'):
        if target not in (None, user) or user == owner:
            return reply(DENIED)
        if start and req['stage'] == 'link':
            async def claim(conn, now):
                if not await advance(conn, req, user, 'consent', now):
                    return EXPIRED, None
                text = ('Согласны стать независимым проверяющим? Вы не сможете подключать источники.'
                        if reviewer else 'Подать заявку модератора? Потребуются права администратора.')
                return text, keyboard([button('Согласен', f't:accept:{token}')])
            return claim
        if not click or req['stage'] != 'consent' or target != user:
            return reply(EXPIRED)
        consent = None
        if reviewer:
            consent = await audit.prepare(conn, replace(dialog, command=f'/join_audit {cid}', callback=False),
                                          telegram, settings, guard, now)
        async def accept(conn, now):
            if reviewer and (await consent(conn, now))[0] == DENIED:
                return DENIED, None
            if not await advance(conn, req, user, 'ready', now):
                return EXPIRED, None
            return 'Заявка отправлена. Попросите владельца подтвердить её, затем откройте /start.', None
        return accept
    if user != owner:
        return reply(DENIED)
    await require_access(telegram, cid, pair['discussion_chat_id'], owner)
    if click:
        if click[1] == 'cancel':
            async def cancel(conn, now):
                await conn.execute('DELETE FROM team_requests WHERE token=%s', (token,))
                return 'Приглашение отменено.', keyboard([button('Команда', rules.link(pair, 'team'))])
            return cancel
        if click[1] == 'check':
            if req['stage'] != 'ready':
                return reply('Ожидаем согласия участника.', controls(token))
            return await screen(conn, pair, now)
        if click[1] != 'approve' or req['stage'] != 'ready':
            return reply(EXPIRED)
        if not reviewer:
            await require_access(telegram, cid, pair['discussion_chat_id'], target)
        handler = await role(conn, dialog, telegram, settings, guard, now,
                             'reviewer' if reviewer else 'add', cid, target)

        async def approve(conn, now):
            result = await conn.execute("DELETE FROM team_requests WHERE token=%s AND stage='ready' AND expires_at>%s",
                                        (token, now))
            if not result.rowcount:
                return EXPIRED, None
            return await handler(conn, now)
        return approve
    if req['stage'] != 'pick' or dialog.callback:
        return reply(EXPIRED)
    if cmd == 'users_shared':
        data = dialog.shared
        users = data.get('users')
        if (type(data.get('request_id')) is not int or data['request_id'] != req['request_id']
                or not isinstance(users, list) or len(users) != 1 or not isinstance(users[0], dict)):
            return reply(DENIED)
        target = users[0].get('user_id')
        if type(target) is not int or not 0 < target < 2**53 or target in (owner, settings.telegram.bot_id):
            return reply(DENIED)
    elif cmd != '/teamlink':
        return reply(DENIED)
    name = (await telegram.get_me()).get('username')
    if not isinstance(name, str) or not re.fullmatch('[a-zA-Z0-9_]{5,32}', name):
        return reply('Не удалось получить имя бота. Повторите выбор.')

    async def invite(conn, now):
        if not await advance(conn, req, target, 'link', now):
            return EXPIRED, None
        scope = f'для {target}' if target else 'для одной заявки'
        return (f'Передайте ссылку {scope} на 10 минут. После согласия нажмите «Проверить заявку».\n'
                f'https://t.me/{name}?start=team_{token}', controls(token))
    return invite


def controls(token):
    return keyboard([button('Проверить заявку', f't:check:{token}'), button('Отмена', f't:cancel:{token}')])


async def advance(conn, req, target, stage, now):
    result = await conn.execute("""UPDATE team_requests SET stage=%s,candidate=%s,expires_at=%s
        WHERE token=%s AND stage=%s AND expires_at>%s""",
        (stage, target, now + timedelta(minutes=10), req['token'], req['stage'], now))
    return result.rowcount == 1


async def role(conn, dialog, telegram, settings, guard, now, action, cid, target):
    request = replace(dialog, command=f'/{action} {cid} {target}', callback=False)
    if action in ('reviewer', 'unreviewer'):
        return await audit.prepare(conn, request, telegram, settings, guard, now)
    return await connections.manage(conn, request, telegram, settings, guard)
