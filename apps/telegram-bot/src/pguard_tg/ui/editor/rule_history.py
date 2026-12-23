from datetime import datetime, timezone
from html import escape
from uuid import UUID

from pguard_tg.clients.common import ApiError
from pguard_tg.db.sources import rules as db
from pguard_tg.ui.render import short

PAGE = 5


async def page(conn, guard, source, draft, cursors):
    body = {'before_number': cursors[-1]} if cursors else {}
    result = await guard.rules(source['profile_source_key'], 'history', body)
    try:
        rows = result['versions']
        if not isinstance(rows, list):
            raise ValueError
        items = []
        for row in rows[:PAGE]:
            stamp = datetime.fromisoformat(row['created_at']).astimezone(timezone.utc)
            if type(row['version_no']) is not int or not isinstance(row['profile_id'], str):
                raise ValueError
            items.append(dict(version_id=str(UUID(row['version_id'])), profile_id=row['profile_id'],
                              number=row['version_no'], author=short(row['author_ref'], 48),
                              date=stamp.strftime('%d.%m.%Y %H:%M'), digest=row['profile_digest']))
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
        raise ApiError('api_protocol') from None
    active = await db.activated(conn, source, [UUID(x['version_id']) for x in items])
    for item in items:
        vid = item['version_id']
        item['current'] = vid == str(source['profile_version_id'])
        item['used'] = vid in active
        item['rollback'] = bool(vid in active and active[vid][1])
        if vid in active and active[vid][0]:
            item['applied'] = active[vid][0].astimezone(timezone.utc).strftime('%d.%m.%Y %H:%M')
    draft['history'] = dict(items=items, cursors=cursors, more=len(rows) > PAGE)


def render(history, key, lines, rows):
    lines += ['<b>История частных версий · UTC</b>', 'Выберите версию для сравнения с текущими правилами. '
              'Выбор готового шаблона не создаёт частную версию.']
    if not history['items']:
        lines.append('Частных версий пока нет.')
    for i, item in enumerate(history['items']):
        status = 'сейчас' if item['current'] else 'применялась' if item['used'] else 'нет отметки применения'
        author = 'владелец' if item['author'] == 'owner' else escape(item['author'])
        lines.append(f"№{item['number']} · {item['date']} · {author} · {status}" + (' · откат' if item['rollback'] else ''))
        if item.get('applied'):
            lines[-1] += f"\nПрименена: {item['applied']}"
        rows.append([key(f"№{item['number']} · {short(item['profile_id'], 34)} · сравнить", f'ver{i}')])
    rows.append(([key('‹ Новее', 'newer')] if history['cursors'] else []) +
                ([key('Старее ›', 'older')] if history['more'] else []))
    rows.append([key('‹ Все правила', 'home')])


async def load_estimate(conn, source, draft, guard, body, hours, now, settings):
    samples = await db.samples(conn, source, now, hours, settings.behavior)
    result = await guard.rules(source['profile_source_key'], 'preview', dict(draft=body, samples=samples[:100]))
    keys = ('total', 'eligible', 'excluded', 'before', 'after', 'added', 'removed')
    actions_keys = ('skip', 'review', 'delete')
    if (result.get('digest') != draft['preview'] or any(type(result.get(k)) is not int or not 0 <= result[k] <= 100
                                                        for k in keys)
            or result['total'] != min(len(samples), 100) or result['eligible'] + result['excluded'] != result['total']
            or result['before'] + result['added'] - result['removed'] != result['after']):
        raise ApiError('api_protocol')
    counts = {}
    for side in ('before_actions', 'after_actions'):
        values = result.get(side)
        if (not isinstance(values, dict) or set(values) != set(actions_keys)
                or any(type(values[k]) is not int or not 0 <= values[k] <= 100 for k in actions_keys)
                or sum(values.values()) != result['eligible']):
            raise ApiError('api_protocol')
        counts[side] = values
    missing = result.get('confidence_missing')
    if type(missing) is not int or not 0 <= missing <= result['eligible']:
        raise ApiError('api_protocol')
    lines = [f'<b>Оценка за {hours} ч</b> · ' + ('последние 100' if len(samples) > 100 else f"выборка: {result['total']}"),
             f"Пригодно: {result['eligible']}, исключено: {result['excluded']}."]
    if result['excluded']:
        lines.append('Если класс раньше не проверялся, его оценка неизвестна. Такие записи для новых правил не учитываются.')
    if result['eligible']:
        names = {'skip': 'Пропуск', 'review': 'Проверка', 'delete': 'Удаление'}
        lines.append('; '.join(f"{names[k]}: {counts['before_actions'][k]} → {counts['after_actions'][k]}"
                               for k in actions_keys) + '.')
        if missing:
            lines.append(f'Записей без уверенности модели: {missing}. «Удалить» для них в оценке '
                         'не учитывается.')
    else:
        lines.append('Нет совместимых оценок для сравнения.')
    lines.append('Это действия профиля на сохранённых данных, не точность и не прогноз доставки. '
                 'Без разрешения на автоудаление «Удалить» станет ручной проверкой.')
    return '\n'.join(lines)
