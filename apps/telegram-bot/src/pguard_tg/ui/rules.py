import re
from copy import deepcopy
from html import escape
from uuid import UUID, uuid4

from ..app.diagnostics import inspect_saved
from ..clients.common import ApiError
from ..db import rules as db
from ..db.connections import primary_id, sources
from . import rule_history, rule_lists
from .dialog import DENIED, reply
from .render import LABELS, button, keyboard, short

ACTIONS = ('skip', 'review', 'delete')
ACTION_TITLES = {'skip': 'Пропустить', 'review': 'Проверить', 'delete': 'Удалить'}
OPTIONS = {
    'profanity': ('Нецензурная лексика.', ('1 — реплика с матерным ругательством',)),
    'spam': ('Навязчивая реклама и массовые призывы.', ('1 — «Заработай за час, пиши в личку!»',)),
    'negative_intensity': ('Сила недовольства.', ('1 — «Не очень удобно»', '2 — «Как же это раздражает!»',
                                                  '3 — «Ненавижу этот сервис, всё ужасно!»')),
    'harassment': ('Выпад против человека.', ('1 — «Ну ты и умник»', '2 — «Ты идиот»',
                                              '3 — «Затравим тебя, пока не уйдёшь»')),
    'politics': ('Политическая тематика, не оценка позиции.', ('1 — «После выборов пошли в кафе»',
                                                               '2 — «Обсудим программу кандидата»')),
    'identity_attack': ('Нападка по признаку принадлежности к группе. Вымышленная группа.',
                        ('1 — «Опять эти северяне…»', '2 — «Все северяне ничтожны»', '3 — «Изгоним всех северян!»')),
}
CODES = tuple(OPTIONS)
LIMITS = {code: len(notes) for code, (_, notes) in OPTIONS.items()}
STALE = 'Черновик устарел или закрыт. Выберите источник в /connections → Настройки → Правила.'


def heading(source):
    name = source['channel_title'] or source['group_title'] or primary_id(source)
    area = {'pair': 'Посты, комментарии и обычная переписка', 'channel': 'Посты', 'chat': 'Сообщения чата'}
    return f'<b>{escape(short(name))}</b> · {area[source["source_kind"]]} (включённые режимы)'


def link(source, op):
    return f"c:{primary_id(source)}:{source['revision']}:{op}"


def action(token, op):
    return f'e:{token.hex}:{op}'


def valid_actions(actions):
    return (isinstance(actions, dict) and set(actions) == set(CODES)
            and all(isinstance(levels, list) and len(levels) == LIMITS[code]
                    and all(action in ACTIONS for action in levels)
                    for code, levels in actions.items()))


def differences(old, new):
    lines = []
    for code in CODES:
        for level, (before, after) in enumerate(zip(old[code], new[code]), start=1):
            if before != after:
                lines.append(f'{LABELS[code]}, ур. {level}: {ACTION_TITLES[before]} → {ACTION_TITLES[after]}')
    return lines


def new_deletions(old, new):
    return [f'{LABELS[code]}, ур. {level}' for code in CODES
            for level, (before, after) in enumerate(zip(old[code], new[code]), start=1)
            if after == 'delete' and before != 'delete']


def changed(draft):
    return draft['actions'] != draft['original'] or draft.get('local') != draft.get('original_local')


def screen(source, draft, previous=None, notice=None):
    token = uuid4()

    def key(title, op):
        return button(title, action(token, op))

    lines = [heading(source)]
    rows = []
    if notice:
        lines.append(notice)
    if 'list_view' in draft:
        rule_lists.render(draft, key, lines, rows)
    elif 'history' in draft:
        rule_history.render(draft['history'], key, lines, rows)
    elif 'template' in draft:
        lines += [f"Перейти на шаблон <b>{escape(draft['template'])}</b> вместо «{escape(source['profile_id'])}»?",
                  'Собственные действия по уровням и локальные правила будут заменены настройками шаблона '
                  'для новых сообщений.']
        rows.append([key('Применить шаблон', 'apply')])
    elif 'preview' in draft:
        lines += ['<b>Изменения для новых сообщений</b>',
                  *(differences(draft['original'], draft['actions']) or ['Действия совпадают.'])]
        additions = new_deletions(draft['original'], draft['actions'])
        if additions:
            lines.append('<b>Новые основания удаления:</b> ' + escape(', '.join(additions)) + '.')
        lines.append('Старые решения и права удаления не изменятся.')
        if 'local' in draft:
            lines += rule_lists.summary(draft['original_local'], draft['local'])
        if 'restore' in draft:
            lines.append(f"Сравнение с версией №{draft['restore_number']}.")
            if 'blocked' not in draft:
                lines.append('Откат создаст новую версию.')
        if 'estimate' in draft:
            lines.append(draft['estimate'])
        if 'blocked' in draft:
            lines.append(draft['blocked'])
        else:
            rows.append([key('Оценить за час', 'hour'), key('Оценить за сутки', 'day')])
            rows.append([key('Подтвердить откат' if 'restore' in draft else 'Применить', 'apply')])
        rows.append([key('‹ К истории' if 'restore' in draft else '‹ Изменить', 'back')])
    elif 'selected' in draft:
        code = draft['selected']
        description, notes = OPTIONS[code]
        lines += [f'<b>{LABELS[code]}</b> · {escape(description)}', 'Действие для каждого уровня:']
        for level, note in enumerate(notes, start=1):
            current = draft['actions'][code][level - 1]
            lines.append(f'{escape(note)} — <b>{ACTION_TITLES[current]}</b>')
        lines.append('«Пропустить» не создаёт проверку. «Удалить» сработает только при разрешённом автоудалении.')
        for level in range(1, LIMITS[code] + 1):
            current = draft['actions'][code][level - 1]
            row = []
            for i, verb in enumerate(ACTIONS):
                label = f'{level}: {ACTION_TITLES[verb]}' + (' ✓' if current == verb else '')
                row.append(key(label, f's{CODES.index(code)}{level}{i}'))
            rows.append(row)
        if changed(draft):
            rows.append([key('Проверить изменения', 'check')])
        rows.append([key('‹ Категории', 'back')])
    else:
        lines += ['<b>Правила · черновик на 5 минут</b>',
                  'Выберите категорию. Для каждого уровня можно пропустить, проверить или удалить сообщение.',
                  '«Удалить» исполняется только при разрешённом автоудалении.']
        for code in CODES:
            actions = draft['actions'][code]
            lines.append(f'{LABELS[code]}: ' + ', '.join(
                f'{level} — {ACTION_TITLES[action]}' for level, action in enumerate(actions, start=1)))
        for i, code in enumerate(CODES):
            mark = ' •' if draft['actions'][code] != draft['original'][code] else ''
            rows.append([key(f'{LABELS[code]}{mark}', f'pick{i}')])
        rows.append([key('Локальные правила' + (' •' if draft.get('local') != draft.get('original_local') else ''),
                         'local')])
        if changed(draft):
            rows.append([key('Проверить изменения', 'check')])

    rows.append([key('Отмена', 'cancel')])

    async def save(conn, now):
        if not await db.save(conn, source, token, draft, now, previous):
            return STALE, None
        deadline = await (await conn.execute('SELECT expires_at FROM rule_drafts WHERE token=%s', (token,))).fetchone()
        if deadline:
            lines.append(f'До конца редактирования · {max(0, int((deadline[0]-now).total_seconds()))} с')
        return '\n\n'.join(lines), keyboard(*rows)
    return save


def base(source):
    version = source['profile_version_id']
    return dict(profile_id=source['profile_id'], version_id=str(version) if version else None)


async def current(source, guard, *, expected_request=None):
    result = await guard.rules(source['profile_source_key'], 'read', base(source))
    actions = result.get('actions')
    if ((expected_request and result.get('request_id') != str(expected_request))
            or any(result.get(k) != v for k, v in base(source).items()) or not valid_actions(actions)
            or not all(isinstance(result.get(k), str) and result[k] for k in ('digest', 'registry_digest'))):
        raise ApiError('api_protocol')
    draft = dict(original=deepcopy(actions), actions=deepcopy(actions),
                 base_digest=result['digest'], registry_digest=result['registry_digest'])
    if 'document' in result:
        try:
            local = rule_lists.unpack(result['document'])
        except (KeyError, TypeError):
            raise ApiError('api_protocol') from None
        draft.update(original_local=local, local=deepcopy(local))
    return draft


async def open_editor(source, guard, *, conn=None, history=False):
    if not guard.rules_key:
        return reply('Редактор не настроен. Нужен отдельный ключ управления в API и боте.',
                     keyboard([button('‹ Настройки', link(source, 'show'))]))
    try:
        draft = await current(source, guard)
    except ApiError as exc:
        if exc.status in (403, 404) or exc.code == 'api_protocol':
            return reply('Правила недоступны. Проверьте ключ редактора, версию API и профиль.',
                         keyboard([button('‹ Настройки', link(source, 'show'))]))
        raise
    if history:
        return await browse(conn, source, guard, draft, None, 'history')
    return screen(source, draft)


async def template(source, guard, name, previous=None):
    if previous and name not in (await guard.status()).profiles:
        return reply('Шаблон недоступен. Откройте /connections.')
    return screen(source, dict(template=name), previous)


def payload(source, draft):
    data = dict(base(source), actions=draft['actions'], base_digest=draft['base_digest'],
                registry_digest=draft['registry_digest'])
    if 'restore' in draft:
        data['restore'] = draft['restore']
    elif draft.get('local') != draft.get('original_local'):
        data['local'] = draft['local']
    return data


async def publish(source, guard, token, draft):
    key = source['profile_source_key']
    body = dict(payload(source, draft), author_ref='owner', request_id=str(token))
    result = await guard.rules(key, 'versions', body)
    if (result.get('request_id') != str(token) or result.get('profile_id') != source['profile_id']
            or result.get('digest') != draft['preview']):
        raise ApiError('api_protocol')
    try:
        version = UUID(result['version_id'])
    except (KeyError, AttributeError, ValueError, TypeError):
        raise ApiError('api_protocol') from None
    verified = await current(dict(source, profile_version_id=version), guard, expected_request=token)
    if (verified['base_digest'] != draft['preview'] or verified['actions'] != draft['actions']
            or verified['registry_digest'] != draft['registry_digest'] or verified.get('local') != draft.get('local')):
        raise ApiError('api_protocol')
    return version


async def conflict(source, guard, draft):
    lines = [heading(source), 'Настройки изменились. Черновик не применён.',
             f"Сейчас: {escape(source['profile_id'])}" + (' · свои правила' if source['profile_version_id'] else '')]
    if 'actions' in draft:
        fresh = await current(source, guard)
        lines += ['Сравнение: сейчас → прежний черновик',
                  *(differences(fresh['actions'], draft['actions']) or ['Действия совпадают.'])]
        if 'local' in draft and 'local' in fresh:
            lines += rule_lists.summary(fresh['local'], draft['local'])
    return reply('\n'.join(lines), keyboard([button('Открыть текущие правила', link(source, 'rules'))],
                                            [button('‹ Настройки', link(source, 'show'))]))


async def browse(conn, source, guard, draft, token, op):
    history = draft.get('history', {})
    cursors = history.get('cursors', [])
    if op == 'home':
        draft.pop('history', None)
    elif op in ('history', 'older', 'newer'):
        if changed(draft):
            return screen(source, draft, token, 'Сначала примените или отмените изменения в черновике.')
        if op == 'older' and history.get('more'):
            cursors.append(history['items'][-1]['number'])
        elif op == 'newer' and cursors:
            cursors.pop()
        await rule_history.page(conn, guard, source, draft, cursors)
    elif re.fullmatch('ver[0-4]', op) and int(op[-1]) < len(history.get('items', [])):
        item = history['items'][int(op[-1])]
        ref = dict(profile_id=item['profile_id'], version_id=item['version_id'])
        try:
            target = await current(dict(source, profile_id=ref['profile_id'], profile_version_id=ref['version_id']), guard)
        except ApiError as exc:
            if exc.status == 404:
                return screen(source, draft, token, 'Версия не найдена или несовместима с реестром.')
            raise
        if target['base_digest'] != item['digest'] or 'local' not in target or 'local' not in draft:
            raise ApiError('api_protocol')
        draft.pop('history')
        draft.update(restore=ref, restore_number=item['number'], actions=deepcopy(target['actions']),
                     local=target['local'], preview=item['digest'], cursors=cursors)
        if item['current'] or draft['base_digest'] == item['digest']:
            draft['blocked'] = 'Совпадает с действующими правилами.'
        elif not item['used']:
            draft['blocked'] = 'Применение не подтверждено. Доступно только сравнение.'
        else:
            result = await guard.rules(source['profile_source_key'], 'validate', payload(source, draft))
            if result.get('digest') != draft['preview']:
                raise ApiError('api_protocol')
    else:
        return reply(DENIED)
    return screen(source, draft, token)


async def lists(source, guard, draft, token, op, text):
    if 'local' not in draft:
        return reply('Обновите API для работы с локальными правилами.')
    if 'input' in draft and op != 'input':
        return reply(DENIED)
    view = draft.setdefault('list_view', {})
    if op in ('add', 'find') and view.get('kind') and 'item' not in view:
        return rule_lists.prompt(source, draft, token, op)
    if rule_lists.edit(draft, op, text):
        result = await guard.rules(source['profile_source_key'], 'validate', payload(source, draft))
        if result.get('actions') != draft['actions']:
            raise ApiError('api_protocol')
        draft['local'] = rule_lists.checked(result.get('local'))
    return screen(source, draft, token)


async def prepare(conn, dialog, telegram, settings, guard, now):
    text = None
    if dialog.command == 'rule_input':
        if dialog.shared['bot'] != settings.telegram.bot_id:
            return reply(DENIED)
        token = dialog.shared.get('token')
        if not token:
            return reply(STALE)
        op, text = 'input', dialog.shared['text'].strip()
        if not text or '\x00' in text or any(0xd800 <= ord(c) <= 0xdfff for c in text):
            return reply('Неверный ввод. Ответьте на исходный запрос ещё раз.')
    else:
        match = re.fullmatch(r'e:([0-9a-f]{32}):([a-z]+[0-9]{0,4})', dialog.command)
        if not match:
            return reply(DENIED)
        token, op = UUID(match[1]), match[2]
    source = await db.lookup(conn, dialog.user, token, now)
    if not source:
        return reply(STALE)
    await inspect_saved(telegram, settings, source, dialog.user)
    draft = source['draft']
    if source['revision'] != source['draft_revision']:
        return await conflict(source, guard, draft)
    if 'actions' not in draft and 'levels' in draft:
        return reply(STALE)
    if op == 'cancel' and 'actions' in draft and changed(draft):
        return reply('Выйти без сохранения изменений?', keyboard(
            [button('Да, выйти', action(token, 'discard')), button('Продолжить', action(token, 'resume'))]))
    if op == 'resume':
        return screen(source, draft, token)
    if op in ('cancel', 'discard'):
        async def cancel(conn, now):
            if not await db.consume(conn, source, token, now):
                return STALE, None
            return 'Изменения отменены.', keyboard([button('‹ Настройки', link(source, 'show'))])
        return cancel
    try:
        if 'list_view' in draft or (op == 'local' and not any(k in draft for k in ('selected','preview','template','history'))):
            return await lists(source, guard, deepcopy(draft), token, op, text)
        if 'history' in draft or (op == 'history' and not any(k in draft for k in ('selected','preview','template'))):
            return await browse(conn, source, guard, deepcopy(draft), token, op)
        if 'preview' in draft and op in ('hour', 'day') and 'blocked' not in draft:
            if source['state'] != 'active':
                return screen(source, draft, token, 'Оценка доступна только для работающего источника.')
            draft['estimate'] = await rule_history.load_estimate(
                conn, source, draft, guard, payload(source, draft), 1 if op == 'hour' else 24, now, settings)
            return screen(source, draft, token)
        if op == 'back' and 'restore' in draft:
            clean = await current(source, guard)
            await rule_history.page(conn, guard, source, clean, draft['cursors'])
            return screen(source, clean, token)
    except ApiError as exc:
        if exc.status == 422 and op == 'input':
            draft.pop('input', None)
            return screen(source, draft, token, 'Запись не добавлена. Проверьте формат, дубликаты и лимит списка.')
        if exc.status == 409:
            return await conflict(source, guard, draft)
        raise
    if op == 'apply' and 'blocked' not in draft and ('template' in draft or 'preview' in draft):
        try:
            if 'template' in draft:
                profile, version = draft['template'], None
                if not settings.telegram.configured_operator(dialog.user) and profile != settings.service.profile_id:
                    return reply(DENIED)
                if profile not in (await guard.status()).profiles:
                    return reply('Шаблон недоступен. Откройте /connections.')
            else:
                profile, version = source['profile_id'], await publish(source, guard, token, draft)
        except ApiError as exc:
            if exc.retryable or exc.status >= 500:
                return reply('Не удалось подтвердить сохранение. Повторите с тем же черновиком.',
                             keyboard([button('Повторить', action(token, 'apply')), button('Отмена', action(token, 'cancel'))]))
            if exc.status == 409:
                return await conflict(source, guard, draft)
            raise
        await inspect_saved(telegram, settings, source, dialog.user)

        async def activate(conn, now):
            if not await db.activate(conn, source, token, now, profile, version):
                rows = await sources(conn, user=dialog.user, chat=primary_id(source))
                if rows and rows[0]['owner_id'] == dialog.user and rows[0]['state'] != 'disconnected':
                    fresh = rows[0]
                    text = f"Не применено. Проверьте текущий профиль: {escape(fresh['profile_id'])}."
                    return text, keyboard([button('Текущие правила', link(fresh, 'rules'))])
                return STALE, None
            fresh = dict(source, revision=source['revision'] + 1)
            return ('Правила сохранены для новых сообщений.',
                    keyboard([button('Правила', link(fresh, 'rules')), button('‹ Настройки', link(fresh, 'show'))]))
        return activate
    if 'template' in draft:
        return reply(DENIED)
    if op == 'back':
        draft.pop('selected', None)
        draft.pop('preview', None)
        draft.pop('estimate', None)
    elif 'preview' in draft:
        return reply(DENIED)
    elif op == 'check' and changed(draft):
        try:
            result = await guard.rules(source['profile_source_key'], 'validate', payload(source, draft))
        except ApiError as exc:
            if exc.status == 409:
                return await conflict(source, guard, draft)
            raise
        if (result.get('actions') != draft['actions'] or not isinstance(result.get('digest'), str)
                or not result['digest'] or result.get('local') != draft.get('local')):
            raise ApiError('api_protocol')
        draft['preview'] = result['digest']
    elif 'selected' in draft:
        code = draft['selected']
        match = re.fullmatch(r's([0-5])([1-3])([0-2])', op)
        if not match:
            return reply(DENIED)
        index, level, choice = int(match[1]), int(match[2]), int(match[3])
        if CODES[index] != code or level > LIMITS[code]:
            return reply(DENIED)
        draft['actions'][code][level - 1] = ACTIONS[choice]
    elif op == 'reset':
        if not settings.telegram.configured_operator(dialog.user) and settings.service.profile_id != 'default':
            return reply('Возврат к стандартным правилам недоступен для этого профиля.')
        return await template(source, guard, 'default', token)
    elif re.fullmatch('pick[0-5]', op):
        draft['selected'] = CODES[int(op[-1])]
    else:
        return reply(DENIED)
    return screen(source, draft, token)
