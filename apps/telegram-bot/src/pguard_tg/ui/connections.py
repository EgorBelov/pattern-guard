import logging
from hashlib import blake2s
import re
import secrets
from html import escape

from ..app.diagnostics import inspect_pair, require_admin
from ..clients.common import ApiError
from ..db import cases, connections as db
from .dialog import DENIED, reply
from .render import button, keyboard, short

logger = logging.getLogger(__name__)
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


def panel(pair, settings, notice=None):
    cid = pair['channel_id']
    prefix = f"c:{cid}:{pair['revision']}:"
    active = pair['state'] == 'active'
    state = '🟢 Работает' if active else '⏸ На паузе'
    lines = [f"<b>{escape(short(pair['channel_title'] or cid))}</b> · {state}",
             f"Обсуждение: {escape(short(pair['group_title'] or pair['discussion_chat_id']))}",
             f"Профиль: <b>{escape(pair['profile_id'])}</b>"]
    if not active:
        lines.append(ERRORS.get(pair.get('pause_reason'), 'Приём остановлен. Для запуска нажмите «Возобновить».'))
    if not settings.behavior.deletion_enabled:
        lines.append('Удаление выключено в конфигурации бота.')
    if notice:
        lines.append('\n' + escape(notice))
    rows = []
    for key, label in [('notify', 'Уведомления'), ('moderate_posts', 'Проверять посты'),
                       ('moderate_comments', 'Проверять комментарии'), ('delete_posts', 'Удаление постов'),
                       ('delete_comments', 'Удаление комментариев')]:
        rows.append([button(f"{label}: {'✅ вкл' if pair[key] else '◻ выкл'}", prefix + key)])
    rows += [[button('Выбрать профиль', prefix + 'profiles'), button('Команда', prefix + 'team')],
             [button('Приостановить' if active else 'Возобновить', prefix + ('pause' if active else 'resume')),
              button('Отключить канал', prefix + 'disconnect')],
             [button('‹ Мои подключения', 'connections'), button('Обновить', prefix + 'show')]]
    return '\n'.join(lines), keyboard(*rows)


async def manage(conn, dialog, telegram, settings, guard):
    user = dialog.user
    click = re.fullmatch(r'c:(-[0-9]{1,18}):([0-9]{1,18}):([a-z_]+|p[0-9a-f]{16})', dialog.command)
    command = re.fullmatch(r'/(profile|add|remove) (-[0-9]{1,18}) (\S{1,128})', dialog.command)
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
    if pair['channel_id'] != cid:
        return reply(DENIED)
    if click and int(click[2]) != pair['revision']:
        await require_admin(telegram, cid, user)
        return reply(*panel(pair, settings, 'Настройки изменились. Показаны текущие значения.'))
    if op in ('pause', 'disconnect', 'off', 'show', 'team', 'delete_posts', 'delete_comments'):
        await require_admin(telegram, cid, user)
    else:
        await inspect_pair(telegram, settings, cid, pair['discussion_chat_id'], user)
    back = button('‹ Настройки', f"c:{cid}:{pair['revision']}:show")
    if op == 'show':
        return reply(*panel(pair, settings))
    if op == 'team':
        return reply(f"Модераторы: {', '.join(map(str, pair['moderators']))}\n"
                     f"Проверяющие: {short(', '.join(map(str, pair['reviewers'])) or 'нет', 1100)}\n\n"
                     'Модераторы с правами Telegram могут удалять сообщения при включённых переключателях.\n'
                     f'Добавить: /add {cid} ID\nУбрать: /remove {cid} ID\n\n'
                     f'Независимая проверка: /reviewer {cid} ID\nСнять: /unreviewer {cid} ID', keyboard([back]))
    if op == 'disconnect':
        return reply('Отключить канал и остановить обработку? История останется в БД.',
                     keyboard([button('Да, отключить', f"c:{cid}:{pair['revision']}:off"),
                               back]))
    if op == 'profiles':
        names = (await guard.status()).profiles
        rows = [[button(short(name, 48), f"c:{cid}:{pair['revision']}:p{profile_code(name)}")] for name in names[:30]]
        return reply('Профиль для новых сообщений. Другие профили доступны через /profile.',
                     keyboard(*rows, [back]))
    if click and re.fullmatch('p[0-9a-f]{16}', op):
        names = [name for name in (await guard.status()).profiles if profile_code(name) == op[1:]]
        if len(names) != 1:
            return reply(ERRORS['profile_not_found'])
        fields = {'profile_id': names[0]}
    elif op in ('pause', 'resume', 'off'):
        fields = {'state': {'pause': 'paused', 'resume': 'active', 'off': 'disconnected'}[op],
                  'pause_reason': 'manual' if op == 'pause' else None}
    elif op in ('delete_posts', 'delete_comments'):
        if not pair[op]:
            if not settings.behavior.deletion_enabled or pair['state'] != 'active':
                return reply(*panel(pair, settings, 'Удаление отключено в конфигурации или подключение неактивно.'))
            try:
                await inspect_pair(telegram, settings, cid, pair['discussion_chat_id'], user,
                                   posts=op == 'delete_posts', comments=op == 'delete_comments')
            except ApiError as exc:
                return reply(*panel(pair, settings, ERRORS.get(exc.code, 'Права не подтверждены. Повторите попытку.')))
        fields = {op: not pair[op]}
    elif op in ('notify', 'moderate_posts', 'moderate_comments'):
        fields = {op: not pair[op]}
    elif command and op == 'profile':
        if command[3] not in (await guard.status()).profiles:
            return reply(ERRORS['profile_not_found'])
        fields = {'profile_id': command[3]}
    elif command and op in ('add', 'remove') and re.fullmatch('[1-9][0-9]{0,17}', command[3]):
        target = int(command[3])
        if target == user or target in pair['reviewers'] or target == settings.telegram.bot_id:
            return reply(DENIED)
        members = set(pair['moderators'])
        if op == 'add':
            if await (await conn.execute('SELECT 1 FROM connections WHERE %s=ANY(reviewers)', (target,))).fetchone():
                return reply(DENIED)
            await require_admin(telegram, cid, target)
            if len(members) >= 50:
                return reply('Достигнут лимит модераторов.')
            members.add(target)
        else:
            members.discard(target)
        fields = {'moderators': sorted(members)}
    else:
        return reply(DENIED)

    async def save(conn, now):
        if not await db.change(conn, pair, **fields):
            fresh = await db.pairs(conn, user=user, chat=cid)
            if fresh and fresh[0]['owner_id'] == user and fresh[0]['state'] != 'disconnected':
                return panel(fresh[0], settings, 'Настройки уже изменились. Показаны текущие значения.')
            return DENIED, None
        await cases.backfill(conn, now, channels=[cid])
        if op == 'off':
            return 'Канал отключён.', keyboard([button('Мои подключения', 'connections')])
        fresh, = await db.pairs(conn, user=user, chat=cid)
        notice = 'Сохранено. Для открытого кейса обновите карточку: /case N.' if op.startswith('delete_') else 'Сохранено.'
        return panel(fresh, settings, notice)
    return save


async def recheck(pool, telegram, settings, chat=None):
    async with pool.connection() as conn:
        pairs = await db.pairs(conn, chat=chat, active=True)
    for pair in pairs:
        try:
            channel, group = await inspect_pair(telegram, settings, pair['channel_id'], pair['discussion_chat_id'],
                                                pair['owner_id'])
        except ApiError as exc:
            if exc.retryable:
                logger.warning('pair_check_deferred code=%s', exc.code)
                continue
            changes = {'state': 'paused', 'pause_reason': exc.code}
        else:
            changes = {key: obj['title'] for key, obj in [('channel_title', channel), ('group_title', group)]
                       if obj.get('title') and obj['title'] != pair[key]}
        if changes:
            async with pool.connection() as conn, conn.transaction():
                await db.change(conn, pair, **changes)
