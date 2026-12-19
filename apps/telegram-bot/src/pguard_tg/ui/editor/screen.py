from html import escape
from uuid import uuid4

from pguard_tg.db.sources import rules as db
from pguard_tg.db.sources.connections import primary_id
from pguard_tg.ui.editor import rule_history, rule_lists
from pguard_tg.ui.render import LABELS, button, keyboard, short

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
