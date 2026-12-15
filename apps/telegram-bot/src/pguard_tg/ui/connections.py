from hashlib import blake2s
import re
import secrets
from html import escape

from ..app.diagnostics import inspect_pair, require_admin
from ..clients.common import ApiError
from ..db import cases, connections as db
from .dialog import DENIED, reply
from .render import button, keyboard, short

REMOVE = {'remove_keyboard': True}
EXPIRED = 'Запрос устарел. Начните подключение заново.'
ERRORS = {'missing_post_permission': 'Проверьте право удаления в канале у бота и администратора.',
          'missing_delete_permission': 'У бота нет права удаления в группе.',
          'chats_not_linked': 'Проверьте, что к каналу привязана группа обсуждений.',
          'bot_not_admin': 'Назначьте бота администратором в обоих чатах.',
          'not_admin': 'Нужны ваши права администратора в обоих чатах.',
          'profile_not_found': 'Профиль недоступен. Проверьте настройки сервиса.'}
STATES = {'active': 'работает', 'paused': 'на паузе', 'disconnected': 'отключено'}


def start_selection(user, settings):
    token = secrets.randbelow(2**31 - 1) + 1
    markup = {'keyboard': [[{'text': 'Выбрать канал', 'request_chat': {
        'request_id': token, 'chat_is_channel': True, 'bot_is_member': True,
    }}], [{'text': '/cancel'}]], 'resize_keyboard': True, 'one_time_keyboard': True}

    async def save(conn, now):
        await db.begin(conn, user, token, now)
        return ('Добавьте бота администратором в канал и группу обсуждений. '
                'Выберите канал в течение 5 минут. До подтверждения новые источники не обрабатываются.', markup)
    return save


async def selection(conn, dialog, telegram, settings, guard, now):
    user, command = dialog.user, dialog.command
    if not settings.telegram.can_connect(user):
        return reply(DENIED)
    if command == 'connect':
        return start_selection(user, settings)
    if command == '/cancel':
        async def cancel(conn, now):
            await conn.execute('DELETE FROM connection_requests WHERE user_id=%s', (user,))
            return 'Подключение отменено.', REMOVE
        return cancel
    shared = dialog.shared
    match = re.fullmatch(r'(confirm|cancel):([0-9]{1,10})', command)
    if shared is not None:
        token = shared.get('request_id')
    elif match and dialog.callback:
        token = int(match[2])
    else:
        return reply(DENIED)
    if type(token) is not int or not 0 < token < 2**31:
        return reply(EXPIRED)
    request = await db.request(conn, user, token, now)
    if not request or (shared is not None) != (request['channel_id'] is None):
        return reply(EXPIRED)
    if match and match[1] == 'cancel':
        async def abort(conn, now):
            await db.consume(conn, user, token, now)
            return 'Подключение отменено.', REMOVE
        return abort
    cid = shared.get('chat_id') if shared is not None else request['channel_id']
    if type(cid) is not int or not -(2**63) < cid < 0:
        return reply(DENIED)
    profile = request['profile_id'] or settings.service.profile_id
    try:
        channel, group = await inspect_pair(telegram, settings, cid, request['discussion_chat_id'], user)
        if profile not in (await guard.status()).profiles:
            raise ApiError('profile_not_found')
    except ApiError as exc:
        error = ERRORS.get(exc.code, 'Не удалось проверить доступ. Попробуйте подключить канал ещё раз.')

        async def reject(conn, now):
            await db.consume(conn, user, token, now)
            return error, REMOVE
        return reject

    async def save(conn, now):
        if shared is not None:
            cur = await conn.execute('''
                UPDATE connection_requests SET channel_id=%s,discussion_chat_id=%s,profile_id=%s
                WHERE request_id=%s AND user_id=%s AND private_chat_id=%s AND expires_at>%s AND channel_id IS NULL
            ''', (cid, group['id'], profile, token, user, user, now))
            if not cur.rowcount:
                return EXPIRED, None
            text = (f"Канал: {short(channel.get('title') or cid)}\nГруппа: {short(group.get('title') or group['id'])}"
                    f"\nПрофиль: {profile}\nПолучатель: вы\nРежим: наблюдение без удаления."
                    '\nПосле подтверждения тексты и контекст пойдут в сервис модерации.')
            return escape(text), keyboard([button('Подтвердить подключение', f'confirm:{token}')],
                                          [button('Отмена', f'cancel:{token}')])
        if await db.consume(conn, user, token, now) != request:
            return EXPIRED, None
        if not await db.activate(conn, user, channel, group, profile):
            return 'Источник уже закреплён за подключением.', REMOVE
        await cases.backfill(conn, now, channels=[cid])
        return 'Канал подключён. Управление: /connections', REMOVE
    return save


def profile_code(name):
    return blake2s(name.encode(), digest_size=8).hexdigest()


def panel(pair, settings):
    cid = pair['channel_id']
    prefix = f"c:{cid}:{pair['revision']}:"
    active = pair['state'] == 'active'
    text = (f"{short(pair['channel_title'] or cid)} · {STATES[pair['state']]}\n"
            f"Группа: {short(pair['group_title'] or pair['discussion_chat_id'])}\n"
            f"Профиль: {pair['profile_id']} · общий доступ к удалению: {'вручную' if settings.behavior.deletion_enabled else 'выключено'}\n"
            f"Модераторы: {', '.join(map(str, pair['moderators']))}\n\n"
            f"Сменить профиль: /profile {cid} имя\nДобавить администратора: /add {cid} ID\n"
            f"Убрать модератора: /remove {cid} ID\n"
            f"Удаление постов разрешено: {', '.join(map(str, pair['post_deleters'])) or 'никому'}\n"
            f"Выдать: /grantposts {cid} ID\nОтозвать: /revokeposts {cid} ID")
    rows = [[button('Приостановить' if active else 'Возобновить', prefix + ('pause' if active else 'resume'))]]
    for key, label in [('notify', 'Уведомления'), ('moderate_posts', 'Посты'), ('moderate_comments', 'Комментарии'),
                       ('delete_posts', 'Удаление постов'), ('delete_comments', 'Удаление комментариев')]:
        rows.append([button(f"{label}: {'вкл' if pair[key] else 'выкл'}", prefix + key)])
    rows.append([button('Выбрать профиль', prefix + 'profiles')])
    rows += [[button('Отключить канал', prefix + 'disconnect')], [button('Мои подключения', 'connections')]]
    return reply(escape(text), keyboard(*rows))


async def manage(conn, dialog, telegram, settings, guard):
    user = dialog.user
    click = re.fullmatch(r'c:(-[0-9]{1,18}):([0-9]{1,18}):([a-z_]+|p[0-9a-f]{16})', dialog.command)
    command = re.fullmatch(r'/(profile|add|remove|grantposts|revokeposts) (-[0-9]{1,18}) (\S{1,128})', dialog.command)
    if click and dialog.callback:
        cid, op = int(click[1]), click[3]
    elif command:
        cid, op = int(command[2]), command[1]
    else:
        return reply(DENIED)
    pairs = await db.pairs(conn, user=user, chat=cid)
    if not pairs or pairs[0]['owner_id'] != user or pairs[0]['state'] == 'disconnected':
        return reply(DENIED)
    pair = pairs[0]
    if pair['channel_id'] != cid or (click and int(click[2]) != pair['revision']):
        return reply('Настройки изменились. Откройте /connections.')
    if op in ('pause', 'disconnect', 'off', 'show', 'revokeposts', 'delete_posts', 'delete_comments'):
        await require_admin(telegram, cid, user)
    else:
        await inspect_pair(telegram, settings, cid, pair['discussion_chat_id'], user)
    if op == 'show':
        return panel(pair, settings)
    if op == 'disconnect':
        return reply('Отключить канал и остановить обработку? История останется в БД.',
                     keyboard([button('Да, отключить', f"c:{cid}:{pair['revision']}:off"),
                               button('Назад', 'connections')]))
    if op == 'profiles':
        names = (await guard.status()).profiles
        rows = [[button(short(name, 48), f"c:{cid}:{pair['revision']}:p{profile_code(name)}")] for name in names[:30]]
        return reply('Профиль для новых сообщений. Другие профили доступны через /profile.',
                     keyboard(*rows, [button('Назад', 'connections')]))
    if click and re.fullmatch('p[0-9a-f]{16}', op):
        names = [name for name in (await guard.status()).profiles if profile_code(name) == op[1:]]
        if len(names) != 1:
            return reply(ERRORS['profile_not_found'])
        fields = {'profile_id': names[0]}
    elif op in ('pause', 'resume', 'off'):
        fields = {'state': {'pause': 'paused', 'resume': 'active', 'off': 'disconnected'}[op]}
    elif op in ('delete_posts', 'delete_comments'):
        if not pair[op]:
            if not settings.behavior.deletion_enabled or pair['state'] != 'active':
                return reply('Удаление отключено в конфигурации или подключение неактивно.')
            try:
                await inspect_pair(telegram, settings, cid, pair['discussion_chat_id'], user,
                                   posts=op == 'delete_posts', comments=op == 'delete_comments')
            except ApiError as exc:
                return reply(ERRORS.get(exc.code, DENIED))
        fields = {op: not pair[op]}
        if op == 'delete_posts' and pair[op]:
            fields['post_deleters'] = []
    elif op in ('notify', 'moderate_posts', 'moderate_comments'):
        fields = {op: not pair[op]}
    elif command and op == 'profile':
        if command[3] not in (await guard.status()).profiles:
            return reply(ERRORS['profile_not_found'])
        fields = {'profile_id': command[3]}
    elif command and op in ('grantposts', 'revokeposts') and re.fullmatch('[1-9][0-9]{0,17}', command[3]):
        target = int(command[3])
        allowed = set(pair['post_deleters'])
        if op == 'grantposts':
            if (target not in pair['moderators'] or not settings.behavior.deletion_enabled
                    or not pair['delete_posts'] or pair['state'] != 'active'):
                return reply('Сначала включите удаление постов и добавьте пользователя в модераторы.')
            await inspect_pair(telegram, settings, cid, pair['discussion_chat_id'], target, posts=True)
            allowed.add(target)
        else:
            allowed.discard(target)
        fields = {'post_deleters': sorted(allowed)}
    elif command and op in ('add', 'remove') and re.fullmatch('[1-9][0-9]{0,17}', command[3]):
        target = int(command[3])
        if target == user or target in pair['reviewers'] or target == settings.telegram.bot_id:
            return reply(DENIED)
        members = set(pair['moderators'])
        if op == 'add':
            await require_admin(telegram, cid, target)
            if len(members) >= 50:
                return reply('Достигнут лимит модераторов.')
            members.add(target)
        else:
            members.discard(target)
        fields = {'moderators': sorted(members), 'post_deleters': sorted(members.intersection(pair['post_deleters']))}
    else:
        return reply(DENIED)

    async def save(conn, now):
        if not await db.change(conn, pair, **fields):
            return 'Настройки изменились. Откройте /connections.', None
        await cases.backfill(conn, now, channels=[cid])
        if op in ('delete_posts', 'delete_comments', 'grantposts', 'revokeposts'):
            return 'Сохранено. Для открытых кейсов запросите новую карточку: /case N. Настройки: /connections', None
        return 'Сохранено. Управление: /connections', None
    return save


async def recheck(pool, telegram, settings, chat=None):
    async with pool.connection() as conn:
        pairs = await db.pairs(conn, chat=chat, active=True)
    for pair in pairs:
        try:
            channel, group = await inspect_pair(telegram, settings, pair['channel_id'], pair['discussion_chat_id'],
                                                pair['owner_id'])
        except ApiError:
            changes = {'state': 'paused'}
        else:
            changes = {key: obj['title'] for key, obj in [('channel_title', channel), ('group_title', group)]
                       if obj.get('title') and obj['title'] != pair[key]}
        if changes:
            async with pool.connection() as conn, conn.transaction():
                await db.change(conn, pair, **changes)
