"""Local-rule screens. The API, not the bot, canonicalizes entries and detects duplicates."""
import re
import unicodedata
from dataclasses import dataclass
from html import escape
from uuid import UUID, uuid4

from pguard_tg.clients.common import ApiError
from pguard_tg.db.sources import rules as db
from pguard_tg.ui.render import short

NAMES = {'words': 'Стоп-слова', 'domains': 'Домены', 'templates': 'Шаблоны спама'}
HELP = {
    'words': 'Слово или фраза до 64 символов. Звёздочка допустима только в конце: реклам*.',
    'domains': 'Домен без схемы, порта и пути: example.org. Проверяются ссылки http:// и https://. '
               'Поддомены включаются отдельно в карточке домена.',
    'templates': 'Точное совпадение всего сообщения после нормализации регистра и пробелов. До 4096 символов.',
}
PAGE = 5


def checked(local):
    try:
        if type(local['stop_enabled']) is not bool or not isinstance(local['stop_words'], list):
            raise ValueError
        if not all(isinstance(word, str) for word in local['stop_words']):
            raise ValueError
        early = local['level_zero']
        if early is not None:
            if (type(early['enabled']) is not bool or not isinstance(early['blocked_domains'], list)
                    or not isinstance(early['spam_templates'], list)
                    or not all(isinstance(d['domain'], str) and type(d['include_subdomains']) is bool
                               for d in early['blocked_domains'])
                    or not all(isinstance(t['id'], str) and isinstance(t['text'], str) for t in early['spam_templates'])):
                raise ValueError
    except (ValueError, KeyError, TypeError):
        raise ApiError('api_protocol') from None
    return local


def unpack(document):
    return checked(dict(stop_enabled=document['attention']['stop_words'], stop_words=document['stop_words'],
                        level_zero=document['level_zero']))


def zero(local):
    return local['level_zero'] or dict(enabled=False, blocked_domains=[], spam_templates=[])


def entries(local, kind):
    if kind == 'words':
        return local['stop_words']
    return zero(local)['blocked_domains' if kind == 'domains' else 'spam_templates']


def title(kind, item):
    if kind == 'words':
        return item
    if kind == 'domains':
        return ('*.' if item['include_subdomains'] else '') + item['domain']
    return item['text']


def norm(text):
    text = unicodedata.normalize('NFKC', text).casefold().replace('ё', 'е')
    return ' '.join(text.translate(dict.fromkeys(map(ord, '\u200b\u200c\u200d\ufeff'))).split())


def matches(local, view):
    query = norm(view.get('query', ''))
    kind = view['kind']
    return [i for i, item in enumerate(entries(local, kind)) if query in norm(title(kind, item))]


def summary(before, after):
    if before == after:
        return []
    lines = []
    for name, old, new in [('Учёт стоп-слов', before['stop_enabled'], after['stop_enabled']),
                           ('Ранняя проверка', zero(before)['enabled'], zero(after)['enabled'])]:
        if old != new:
            lines.append(f"{name}: {'включить' if new else 'выключить'}")
    for kind, name in NAMES.items():
        old, new = ({title(kind, x) for x in entries(local, kind)} for local in (before, after))
        for sign, values in [('+', new - old), ('−', old - new)]:
            if values:
                sample = ', '.join(escape(short(v, 42)) for v in sorted(values)[:2])
                lines.append(f"{name} {sign}{len(values)}: {sample}" + ('…' if len(values) > 2 else ''))
    if zero(after)['enabled']:
        lines.append('Раннее совпадение → проверка без модели и оценок.')
    return lines or ['Изменились порядок, идентификаторы или представление локальных правил.']


def render(draft, key, lines, rows):
    local, view = draft['local'], draft['list_view']
    kind = view.get('kind')
    if not kind:
        lines += ['<b>Локальные правила</b>', 'Стоп-слова могут вызвать проверку и после оценки модели. '
                  'Домены и шаблоны работают только в раннем режиме. Раннее совпадение отправляет '
                  'сообщение на проверку без вызова модели и без оценок. Если совпадений нет, анализ продолжается.']
        for label, state, op in [('Учёт стоп-слов', local['stop_enabled'], 'stop'),
                                 ('Ранняя проверка', zero(local)['enabled'], 'early')]:
            rows.append([key(f"{label}: {'вкл' if state else 'выкл'}", op)])
        for name, label in NAMES.items():
            rows.append([key(f'{label} · {len(entries(local, name))}/500', name)])
        rows.append([key('‹ Все правила', 'home')])
        return
    items = entries(local, kind)
    lines += [f'<b>{NAMES[kind]}</b>', HELP[kind]]
    if 'item' in view:
        index = view['item']
        text = title(kind, items[index])
        offset = view.get('offset', 0)
        lines.append('<code>' + escape(text[offset:offset+1200]) + '</code>')
        if len(text) > 1200:
            rows.append([key('Далее по тексту ›' if offset+1200 < len(text) else 'К началу текста', 'more')])
        if kind == 'domains':
            rows.append([key('Исключить поддомены' if items[index]['include_subdomains'] else 'Включить поддомены', 'sub')])
        rows += [[key('Убрать из черновика', 'drop')], [key('‹ К списку', 'list')]]
        return
    found = matches(local, view)
    start = view['start'] = min(view.get('start', 0), max(0, (len(found)-1)//PAGE * PAGE))
    lines.append(f'Найдено: {len(found)} из {len(items)}' if 'query' in view else f'Записей: {len(items)}/500')
    for n, index in enumerate(found[start:start+PAGE]):
        rows.append([key(f'{start+n+1}. ' + short(title(kind, items[index]), 46), f'item{n}')])
    rows.append(([key('‹ Ранее', 'prev')] if start else []) + ([key('Далее ›', 'next')] if start+PAGE < len(found) else []))
    rows += [[key('Добавить', 'add'), key('Снять фильтр', 'clear') if 'query' in view else key('Поиск', 'find')],
             [key('‹ Локальные правила', 'local')]]


@dataclass(frozen=True)
class Prompt:
    token: UUID
    text: str

    async def deliver(self, conn, telegram, user):
        mid = await telegram.send(user, self.text, {'force_reply': True})
        await db.bind_input(conn, user, self.token, mid)


def prompt(source, draft, previous, op):
    token = uuid4()
    kind = draft['list_view']['kind']
    draft['input'] = op
    instruction = HELP[kind] if op == 'add' else 'Введите фрагмент для поиска.'

    async def save(conn, now):
        if not await db.save(conn, source, token, draft, now, previous):
            return 'Запрос устарел. Откройте /connections.', None
        return Prompt(token, f'<b>{NAMES[kind]}</b> · {escape(instruction)}\nОтветьте на это сообщение. '
                      'Для возврата ответьте /cancel. Не отправляйте персональные данные.')
    return save


def edit(draft, op, text=None):
    """Apply one allowed transition. Return True only for changes that require API validation."""
    view, local = draft['list_view'], draft['local']
    kind = view.get('kind')
    match op:
        case 'local':
            draft['list_view'] = {}
            return False
        case 'home':
            del draft['list_view']
            return False
        case _ if not kind and op in NAMES:
            draft['list_view'] = {'kind': op}
            return False
        case 'stop' if not kind:
            local['stop_enabled'] = not local['stop_enabled']
            return True
        case 'early' if not kind:
            rules = local['level_zero'] = zero(local)
            rules['enabled'] = not rules['enabled']
            return True
        case _ if not kind:
            raise ApiError('invalid_screen')

    if op == 'input' and text is not None:
        task = draft.pop('input')
        if text == '/cancel':
            return False
        view.clear()
        view['kind'] = kind
        if task == 'find':
            view['query'] = text
        else:
            if kind != 'words':
                local['level_zero'] = zero(local)
            items = entries(local, kind)
            entry = {'words': text, 'domains': dict(domain=text, include_subdomains=False),
                     'templates': dict(id=uuid4().hex, text=text)}[kind]
            items.append(entry)
            view['start'] = (len(items)-1)//PAGE * PAGE
            return True
    elif 'item' in view:
        items = entries(local, kind)
        index = view['item']
        if op == 'more':
            offset = view.get('offset', 0) + 1200
            view['offset'] = offset if offset < len(title(kind, items[index])) else 0
        elif op == 'sub' and kind == 'domains':
            items[index]['include_subdomains'] = not items[index]['include_subdomains']
            return True
        elif op in ('drop', 'list'):
            del view['item']
            view.pop('offset', None)
            if op == 'drop':
                items.pop(index)
                return True
        else:
            raise ApiError('invalid_screen')
    elif re.fullmatch('item[0-4]', op):
        page = matches(local, view)[view['start']:view['start']+PAGE]
        if int(op[-1]) >= len(page):
            raise ApiError('invalid_screen')
        view['item'] = page[int(op[-1])]
    elif op in ('prev', 'next'):
        view['start'] = max(0, view['start'] + (PAGE if op == 'next' else -PAGE))
    elif op == 'clear':
        draft['list_view'] = {'kind': kind}
    else:
        raise ApiError('invalid_screen')
    return False
