import logging
import re
import secrets
from hashlib import blake2s
from html import escape

from pguard_tg.app.diagnostics import (
    inspect_saved,
    inspect_source,
    require_access,
    require_admin,
)
from pguard_tg.clients.common import ApiError
from pguard_tg.db.review import cases
from pguard_tg.db.sources import connections as db
from pguard_tg.db.sources import registration
from pguard_tg.ui.dialog import DENIED, reply
from pguard_tg.ui.editor import rules
from pguard_tg.ui.editor.screen import action_summary
from pguard_tg.ui.render import button, keyboard, short

logger = logging.getLogger(__name__)
REMOVE = {'remove_keyboard': True}
EXPIRED = 'Запрос устарел. Начните подключение заново.'
TYPES = {'pair': 'Канал с обсуждениями', 'channel': 'Канал', 'group': 'Группа',
         'supergroup': 'Супергруппа', 'forum': 'Форум'}
ERRORS = {'linked_group': 'Группа связана с каналом. Откройте /connections и выберите канал для настройки пары.',
          'wrong_source': 'Тип источника не совпадает с выбором. Откройте /connections.',
          'source_changed': 'Связь или тип источника изменились. Проверьте подключение.',
          'missing_post_permission': 'Проверьте право удаления в канале у бота и администратора.',
          'missing_delete_permission': 'Проверьте право удаления в группе у бота и администратора.',
          'chats_not_linked': 'Проверьте, что к каналу привязана группа обсуждений.',
          'bot_not_admin': 'Назначьте бота администратором во всех выбранных чатах.',
          'not_admin': 'Нужны ваши права администратора во всех выбранных чатах.',
          'profile_not_found': 'Профиль недоступен. Проверьте настройки сервиса.'}
STATES = {'active': 'работает', 'paused': 'на паузе', 'disconnected': 'отключено'}


def start_selection(user, pick_chat):
    name = 'чат' if pick_chat else 'канал'
    token = secrets.randbelow(2**31 - 1) + 1
    markup = {'keyboard': [[{'text': f'Выбрать {name}', 'request_chat': {
        'request_id': token, 'chat_is_channel': not pick_chat, 'bot_is_member': True,
    }}], [{'text': 'Отмена'}]], 'resize_keyboard': True, 'one_time_keyboard': True}

    async def save(conn, now):
        await conn.execute("DELETE FROM team_requests WHERE owner_id=%s AND stage='pick'", (user,))
        await db.begin(conn, user, token, now, pick_chat)
        return ('Назначьте бота администратором источника и связанной группы, если она есть. '
                f'Выберите {name} в течение 5 минут. До подтверждения новые источники не обрабатываются.', markup)
    return save


async def cancel_selection(conn, user):
    result = await conn.execute("""
        WITH source AS (DELETE FROM connection_requests WHERE user_id=%s RETURNING profile_id),
             member AS (DELETE FROM team_requests WHERE owner_id=%s AND stage='pick' RETURNING owner_id)
        SELECT EXISTS (SELECT FROM source WHERE profile_id IS NULL) OR EXISTS (SELECT FROM member)
    """, (user, user))
    return (await result.fetchone())[0]


async def selection(conn, dialog, telegram, settings, guard, now):
    user, command = dialog.user, dialog.command
    if not await registration.allowed(conn, settings.telegram, user):
        return reply(DENIED)
    if command in ('connect', 'connect_chat'):
        return start_selection(user, command == 'connect_chat')
    if command == '/cancel':
        async def cancel(conn, now):
            await cancel_selection(conn, user)
            return 'Выбор отменён.', REMOVE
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
    if not request or (shared is not None) != (request['profile_id'] is None):
        return reply(EXPIRED)
    if match and match[1] == 'cancel':
        async def abort(conn, now):
            await db.consume(conn, user, token, now)
            return 'Подключение отменено.', REMOVE
        return abort
    cid = shared.get('chat_id') if shared is not None else db.primary_id(request)
    if type(cid) is not int or not -(2**63) < cid < 0:
        return reply(DENIED)
    profile = request['profile_id'] or settings.service.profile_id
    try:
        channel, group, chat_type = await inspect_source(
            telegram, settings, cid, user, pick_chat=request['pick_chat'], expected=None if shared else request)
        if profile not in (await guard.status()).profiles:
            raise ApiError('profile_not_found')
    except ApiError as exc:
        error = ERRORS.get(exc.code, 'Не удалось проверить доступ. Попробуйте выбрать источник ещё раз.')

        async def reject(conn, now):
            await db.consume(conn, user, token, now)
            return error, REMOVE
        return reject

    async def save(conn, now):
        if shared is not None:
            cur = await conn.execute("""
                UPDATE connection_requests SET channel_id=%s,discussion_chat_id=%s,chat_id=%s,chat_type=%s,profile_id=%s
                WHERE request_id=%s AND user_id=%s AND private_chat_id=%s AND expires_at>%s
                  AND profile_id IS NULL AND pick_chat=%s
            """, (cid if channel else None, group['id'] if channel and group else None,
                  cid if chat_type else None, chat_type, profile, token, user, user, now, request['pick_chat']))
            if not cur.rowcount:
                return EXPIRED, None
            kind = chat_type or ('pair' if group else 'channel')
            text = f"{TYPES[kind]}: {short((channel or group).get('title') or cid)}"
            if kind == 'pair':
                text += f"\nГруппа: {short(group.get('title') or group['id'])}"
                text += '\nАнализ: посты и комментарии, без обычной переписки.'
            else:
                text += '\nОхват: ' + ('обычная переписка чата' if chat_type else 'только посты')
                text += '.'
            text += (f"\nПрофиль: {profile}\nПолучатель: вы\nРежим: наблюдение без удаления."
                     '\nПодтверждая, вы разрешаете отправку текста и контекста в сервис модерации.')
            return escape(text), keyboard([button('Подтвердить подключение', f'confirm:{token}')],
                                          [button('Отмена', f'cancel:{token}')])
        if await db.consume(conn, user, token, now) != request:
            return EXPIRED, None
        tg = settings.telegram
        if not await registration.allowed(conn, tg, user, lock=True):
            return DENIED, REMOVE
        if not tg.configured_operator(user):
            # Serialize quota checks with source creation and reactivation.
            await conn.execute('SELECT singleton FROM polling_state FOR UPDATE')
            count, = await (await conn.execute("""
                SELECT count(*) FROM sources WHERE owner_id=%s AND state<>'disconnected'
            """, (user,))).fetchone()
            if count >= tg.max_sources_per_owner:
                return 'Достигнут лимит источников. Отключите один из них в /connections.', REMOVE
        if not await db.activate(conn, user, channel, group, profile, chat_type=chat_type):
            return 'Источник уже закреплён за подключением.', REMOVE
        await cases.backfill(conn, now, channels=[cid])
        source, = await db.sources(conn, user=user, chat=cid)
        return ('Канал подключён.' if channel else 'Чат подключён.',
                keyboard([button('Открыть настройки', f"c:{cid}:{source['revision']}:show")],
                         [button('‹ В меню', 'home')]))
    return save


def profile_code(name):
    return blake2s(name.encode(), digest_size=8).hexdigest()


def label(source):
    kind = source['chat_type'] or source['source_kind']
    name = source['channel_title'] or source['group_title'] or db.primary_id(source)
    return f'{TYPES[kind]}: {short(name, 34)}'


def switches(source):
    yield 'notify', 'Уведомления'
    if source['channel_id']:
        yield 'moderate_posts', 'Проверять посты'
    if source['discussion_chat_id']:
        yield 'moderate_comments', 'Проверять комментарии'
    if source['source_kind'] != 'channel':
        yield 'moderate_chat', 'Обычная переписка'
    if source['channel_id']:
        yield 'delete_posts', 'Удаление постов'
    if source['discussion_chat_id']:
        yield 'delete_comments', 'Удаление комментариев'
    if source['source_kind'] != 'channel':
        yield 'delete_chat', 'Удаление сообщений чата'


AUTO = {'auto_posts': 'Автоудаление постов',
        'auto_comments': 'Автоудаление комментариев', 'auto_chat': 'Автоудаление переписки'}


def supports_auto(pair, code):
    return code.replace('auto_', 'delete_') in dict(switches(pair))


def automation_blocker(pair, settings, code):
    if not settings.behavior.deletion_enabled:
        return 'Удаление выключено в конфигурации бота.'
    if pair['state'] != 'active':
        return 'Возобновите работу источника.'
    if code == 'auto_posts' and not settings.behavior.moderate_channel_posts:
        return 'Проверка постов выключена в конфигурации бота.'
    if code == 'auto_comments' and not settings.behavior.moderate_comments:
        return 'Проверка комментариев выключена в конфигурации бота.'
    if not pair[code.replace('auto_', 'moderate_')]:
        return 'Включите проверку в «Что проверять».'
    if not pair[code.replace('auto_', 'delete_')]:
        return 'Разрешите ручное удаление в «Настроить разрешения».'
    return None


async def automation_rules(pair, guard):
    if not guard.rules_key:
        return ['Для просмотра и изменения правил настройте ключ редактора в API и боте.']
    try:
        draft = await rules.current(pair, guard)
    except ApiError:
        return ['Не удалось загрузить правила. Откройте раздел ещё раз.']
    return list(action_summary(draft))


def panel(pair, settings, notice=None, section="show", summary=()):
    cid = db.primary_id(pair)
    prefix = f"c:{cid}:{pair['revision']}:"
    active = pair['state'] == 'active'
    state = '🟢 Работает' if active else '⏸ На паузе'
    lines = [f"<b>{escape(label(pair))}</b> · {state}", f"Профиль: <b>{escape(pair['profile_id'])}</b>"]
    if pair.get('profile_version_id'):
        lines[-1] += ' · свои правила'
    if pair['discussion_chat_id']:
        lines.append(f"Обсуждение: {escape(short(pair['group_title'] or pair['discussion_chat_id']))}")
    if not active:
        lines.append(ERRORS.get(pair.get('pause_reason'), 'Приём остановлен. Для запуска нажмите «Возобновить».'))
    if section != 'automation' and not settings.behavior.deletion_enabled:
        lines.append('Удаление выключено в конфигурации бота.')
    if notice:
        lines.append('\n' + escape(notice))
    def key(title, op):
        return button(title, prefix + op)

    rows = []
    if section == 'show':
        rows = [[key('Что проверять', 'scope'), key('Правила', 'rules')],
                [key('Команда', 'team'), key('Удаление', 'deletion')],
                [key('Автоудаление', 'automation')], [key('Управление', 'manage')],
                [button('‹ К источнику', f'source:{cid}')]]
    elif section == 'automation':
        lines.append('\n<b>Автоудаление</b>')
        for code, title in AUTO.items():
            if not supports_auto(pair, code):
                continue
            blocker = automation_blocker(pair, settings, code)
            if blocker:
                lines.append(f'{title}: выкл. {blocker}')
            if pair[code] or not blocker:
                state = 'Отозвать согласие' if blocker else '✅ вкл' if pair[code] else '◻ выкл'
                rows.append([key(f'{title}: {state}', code)])
        lines.extend(['\n<b>Правила по уровням</b>', *summary,
                      '«Удалить» действует только для новых сообщений при включённом автоудалении. '
                      'При сомнении модели нужна ручная проверка.'])
        rows.extend([[key('Изменить правила', 'edit_rules')], [key('Настроить разрешения', 'deletion')],
                     [key('Что проверять', 'scope')]])
    elif section == 'manage':
        rows = [[key('Приостановить' if active else 'Возобновить', 'pause' if active else 'resume')],
                [key('Отключить источник…', 'disconnect')]]
    else:
        for code, title in switches(pair):
            if code.startswith('delete_') == (section == 'deletion'):
                rows.append([key(f"{title}: {'✅ вкл' if pair[code] else '◻ выкл'}", code)])
    if section == 'deletion':
        lines.append('Ручное удаление требует подтверждения.')
        rows.append([key('Автоудаление', 'automation')])
    if section != 'show':
        rows.append([key('‹ Настройки', 'show')])
    return '\n'.join(lines), keyboard(*rows)


async def manage(conn, dialog, telegram, settings, guard, now=None):
    user = dialog.user
    click = re.fullmatch(r'c:(-[0-9]{1,18}):([0-9]{1,18}):([a-z_]+|[py][0-9a-f]{16})', dialog.command)
    command = re.fullmatch(r'/(profile|add|remove) (-[0-9]{1,18}) (\S{1,128})', dialog.command)
    if click and dialog.callback:
        cid, op = int(click[1]), click[3]
    elif command:
        cid, op = int(command[2]), command[1]
    else:
        return reply(DENIED)
    pairs = await db.sources(conn, user=user, chat=cid)
    if not pairs or pairs[0]['owner_id'] != user or pairs[0]['state'] == 'disconnected':
        return reply(DENIED)
    pair = pairs[0]
    if db.primary_id(pair) != cid:
        return reply(DENIED)
    grant = op.startswith(('grant_delete_', 'grant_auto_'))
    if grant:
        op = op[6:]
    if op.startswith(('moderate_', 'delete_')) and op not in dict(switches(pair)):
        return reply(DENIED)
    if click and int(click[2]) != pair['revision']:
        await require_access(telegram, cid, pair['discussion_chat_id'], user)
        return reply(*panel(pair, settings, 'Настройки изменились. Показаны текущие значения.'))
    if op in ('pause', 'disconnect', 'off', 'show', 'team', 'delete_posts', 'delete_comments', 'delete_chat'):
        await require_access(telegram, cid, pair['discussion_chat_id'], user)
    else:
        await inspect_saved(telegram, settings, pair, user)
    back = button('‹ Настройки', f"c:{cid}:{pair['revision']}:show")
    if op in ('show', 'scope', 'deletion', 'manage'):
        return reply(*panel(pair, settings, section=op))
    if op == 'automation' or op in AUTO:
        if op in AUTO and not supports_auto(pair, op):
            return reply(DENIED)
        summary = await automation_rules(pair, guard)
        if op == 'automation' or (grant and pair[op]):
            return reply(*panel(pair, settings, section='automation', summary=summary))
    if grant and op not in AUTO and op not in dict(switches(pair)):
        return reply(DENIED)
    if grant and pair[op]:
        return reply(*panel(pair, settings, section='deletion'))
    if op.startswith('delete_') and not grant and not pair[op]:
        return reply(f'Разрешить модераторам действие «{dict(switches(pair))[op]}» после подтверждения?',
                     keyboard([button('Да, разрешить', rules.link(pair, 'grant_' + op)), back]))
    if op in ('team', 'add_mod', 'add_rev'):
        from pguard_tg.ui.sources import team
        if op == 'team':
            return await team.screen(conn, pair, now)
        return team.begin(pair, op == 'add_rev')
    if op == 'disconnect':
        return reply('Отключить источник и остановить обработку? История останется в БД.',
                     keyboard([button('Да, отключить', f"c:{cid}:{pair['revision']}:off"),
                               back]))
    if op == 'rules':
        return reply(f"Правила · {escape(pair['profile_id'])}",
                     keyboard([button('Изменить', rules.link(pair, 'edit_rules'))],
                              [button('Шаблоны', rules.link(pair, 'profiles')), button('История', rules.link(pair, 'history'))],
                              [back]))
    if op in ('edit_rules', 'history'):
        return await rules.open_editor(pair, guard, conn=conn, history=op == 'history')
    if op == 'standard':
        if not settings.telegram.configured_operator(user) and settings.service.profile_id != 'default':
            return reply('Стандартный шаблон недоступен для этого профиля.')
        return await rules.template(pair, guard, 'default')
    if op in ('profiles', 'profile') or re.fullmatch('p[0-9a-f]{16}', op):
        names = (await guard.status()).profiles
        operator = settings.telegram.configured_operator(user)
        if not operator:
            names = [name for name in names if name == settings.service.profile_id]
        if op == 'profiles':
            rows = [[button(short(name, 48), f"c:{cid}:{pair['revision']}:p{profile_code(name)}")]
                    for name in names[:30]]
            text = ('Профиль для новых сообщений. Другие профили доступны через /profile.' if operator
                    else 'Начальный шаблон. Свои правила можно задать в редакторе.')
            if 'default' in names:
                rows.append([button('Вернуть стандартные правила', rules.link(pair, 'standard'))])
            return reply(text, keyboard(*rows, [back]))
        if command:
            names = [name for name in names if name == command[3]]
        else:
            names = [name for name in names if profile_code(name) == op[1:]]
        if len(names) != 1:
            return reply(ERRORS['profile_not_found'])
        return await rules.template(pair, guard, names[0])
    elif op in AUTO:
        if not pair[op]:
            if automation_blocker(pair, settings, op):
                return reply(*panel(pair, settings, section='automation', summary=summary))
            if not grant:
                text = '\n'.join([f'<b>{AUTO[op]} без подтверждения?</b>', *summary,
                                  'Бот необратимо удалит новые сообщения с действием «Удалить», если модель уверена. '
                                  'Изменения правил также будут действовать автоматически. Модель может ошибиться.'])
                return reply(text, keyboard([button('Да, включить автоудаление', rules.link(pair, 'grant_' + op))],
                                            [button('‹ Автоудаление', rules.link(pair, 'automation'))]))
            await inspect_saved(telegram, settings, pair, user, posts=op == 'auto_posts',
                                comments=op != 'auto_posts')
        fields = {op: None if pair[op] else now}
    elif op in ('pause', 'resume', 'off'):
        fields = {'state': {'pause': 'paused', 'resume': 'active', 'off': 'disconnected'}[op],
                  'pause_reason': 'manual' if op == 'pause' else None}
    elif op in ('delete_posts', 'delete_comments', 'delete_chat'):
        if not pair[op]:
            if op == 'delete_chat' and not pair['moderate_chat']:
                return reply(*panel(pair, settings, 'Сначала разрешите проверку переписки.'))
            if not settings.behavior.deletion_enabled or pair['state'] != 'active':
                return reply(*panel(pair, settings, 'Удаление отключено в конфигурации или подключение неактивно.'))
            try:
                await inspect_saved(telegram, settings, pair, user, posts=op == 'delete_posts',
                                    comments=op != 'delete_posts')
            except ApiError as exc:
                return reply(*panel(pair, settings, ERRORS.get(exc.code, 'Права не подтверждены. Повторите попытку.')))
        fields = {op: not pair[op]}
    elif op == 'moderate_chat' and not pair[op]:
        token = secrets.token_hex(8)

        async def consent(conn, now):
            await db.ask_consent(conn, pair, token, now)
            return ('Разрешить анализ обычной переписки и контекста с доступом команды модерации? '
                    'Удаление настраивается отдельно. Подтверждение действует 5 минут.',
                    keyboard([button('Да, разрешить', f"c:{cid}:{pair['revision']}:y{token}")],
                             [button('Отмена', f"c:{cid}:{pair['revision']}:decline")]))
        return consent
    elif op == 'decline':
        async def decline(conn, now):
            await conn.execute('DELETE FROM chat_consent_requests WHERE source_id=%s AND revision=%s',
                               (pair['source_id'], pair['revision']))
            return panel(pair, settings)
        return decline
    elif re.fullmatch('y[0-9a-f]{16}', op) and pair['source_kind'] != 'channel':
        fields = {'moderate_chat': True}
    elif op in ('notify', 'moderate_posts', 'moderate_comments', 'moderate_chat'):
        fields = {op: not pair[op]}
        if op == 'moderate_chat':
            fields['delete_chat'] = False
    elif command and op in ('add', 'remove') and re.fullmatch('[1-9][0-9]{0,17}', command[3]):
        target = int(command[3])
        if target == user or target in pair['reviewers'] or target == settings.telegram.bot_id:
            return reply(DENIED)
        members = set(pair['moderators'])
        if op == 'add':
            if await (await conn.execute('SELECT 1 FROM sources WHERE %s=ANY(reviewers)', (target,))).fetchone():
                return reply(DENIED)
            await require_admin(telegram, cid, target)
            if pair['discussion_chat_id'] and pair['moderate_chat']:
                await require_admin(telegram, pair['discussion_chat_id'], target)
            if len(members) >= 50:
                return reply('Достигнут лимит модераторов.')
            members.add(target)
        else:
            members.discard(target)
        fields = {'moderators': sorted(members)}
    else:
        return reply(DENIED)

    async def save(conn, now):
        if fields.get('moderate_chat') and not await db.consume_consent(conn, pair, op[1:], now):
            return panel(pair, settings, 'Подтверждение недействительно. Выберите режим заново.')
        if not await db.change(conn, pair, **fields):
            fresh = await db.sources(conn, user=user, chat=cid)
            if fresh and fresh[0]['owner_id'] == user and fresh[0]['state'] != 'disconnected':
                return panel(fresh[0], settings, 'Настройки уже изменились. Показаны текущие значения.')
            return DENIED, None
        await cases.backfill(conn, now, channels=[cid])
        if op == 'off':
            return 'Источник отключён.', keyboard([button('Источники', 'connections')])
        fresh, = await db.sources(conn, user=user, chat=cid)
        notice = 'Сохранено. Снова откройте сообщение из очереди, чтобы обновить кнопки.' if op.startswith('delete_') else 'Сохранено.'
        if op in AUTO:
            return panel(fresh, settings, notice, 'automation', summary)
        section = 'deletion' if op.startswith('delete_') else 'scope' if op in dict(switches(pair)) else 'show'
        return panel(fresh, settings, notice, section)
    return save


async def recheck(pool, telegram, settings, chat=None):
    async with pool.connection() as conn:
        pairs = await db.sources(conn, chat=chat, active=True)
    for pair in pairs:
        try:
            channel, group, _ = await inspect_saved(telegram, settings, pair, pair['owner_id'])
        except ApiError as exc:
            if exc.retryable:
                logger.warning('source_check_deferred code=%s', exc.code)
                continue
            changes = {'state': 'paused', 'pause_reason': exc.code}
        else:
            changes = {key: obj['title'] for key, obj in [('channel_title', channel), ('group_title', group)]
                       if obj and obj.get('title') and obj['title'] != pair[key]}
        if changes:
            async with pool.connection() as conn, conn.transaction():
                await db.change(conn, pair, **changes)
