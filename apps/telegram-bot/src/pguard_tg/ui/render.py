import re
from html import escape

from pguard_tg.db.review.cases import OPTIONS

from ..clients.contracts import REVIEW_SCHEMAS

KINDS = {'post': 'Пост', 'comment': 'Комментарий', 'chat_message': 'Сообщение'}


def topic(thread):
    if not thread:
        return ''
    return ' · Общая тема' if thread == 1 else f' · Тема №{thread}'


LABELS = {'profanity': 'Мат', 'negative_intensity': 'Негатив', 'spam': 'Спам', 'harassment': 'Травля',
          'politics': 'Политика', 'identity_attack': 'Групповая нападка'}
REASONS = {'uncertain_signals': 'Модель сомневается — нужна проверка',
           'moderation_signal': 'Сработал профиль модерации', 'stop_word': 'Стоп-слово',
           'missing_context': 'Не хватает контекста', 'context_unavailable': 'Контекст недоступен',
           'possible_prompt_injection': 'Возможная попытка повлиять на инструкции модели',
           'unresolved_refinement': 'После уточнения осталась неопределённость'}
RULES = {'stop_word': 'Стоп-слово', 'blocked_domain': 'Запрещённый домен',
         'known_spam_template': 'Шаблон спама'}


def short(value, limit=80):
    text = str(value) if isinstance(value, (str, int, float)) else '—'
    return text if len(text) <= limit else text[:limit - 1] + '…'


def button(text, data):
    return {'text': text, 'callback_data': data}


def keyboard(*rows):
    return {'inline_keyboard': [list(row) for row in rows if row]}


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _items(value):
    return value if isinstance(value, list) else []


def _label(code):
    return LABELS.get(short(code), short(code, 36))


CHECK_ERRORS = {
    'provider_connect_timeout': 'Не удалось вовремя установить соединение с сервисом модели.',
    'provider_timeout': 'Ответ от модели не получен вовремя.',
    'provider_connection': 'Не удалось подключиться к сервису модели.',
    'provider_http_429': 'Сервис модели временно ограничил число запросов.',
    'provider_http_401': 'Сервис модели отклонил ключ доступа.',
    'provider_http_403': 'Сервис модели отказал в доступе.',
    'invalid_model_output': 'Модель ответила, но результат не удалось прочитать.',
    'single_pass_interrupted': 'Проверка прервалась до получения результата.',
    'masking_failed': 'Не удалось скрыть личные данные. Текст не отправлен модели.',
}


def _explain(case, details):
    verdict = _mapping(_mapping(case['result']).get('verdict'))
    if not verdict:
        error = _mapping(case['result']).get('error')
        if error in ('content_filter', 'response_filter'):
            return ['GigaChat не выдал оценку из-за фильтрации. Проверьте сообщение вручную.']
        reason = CHECK_ERRORS.get(error) if isinstance(error, str) else None
        if not reason and isinstance(error, str) and error.startswith('provider_http_'):
            reason = 'Сервис модели вернул ошибку.'
        return [(reason or 'Нет достоверной оценки.') + ' Проверьте оригинал вручную.']
    schema = verdict.get('schema_version')
    if schema not in REVIEW_SCHEMAS:
        return ['Неизвестная схема ответа. Проверьте оригинал вручную и сообщите оператору.']
    lines = []
    if schema == '5':
        lines.append('Локальное правило · вызовов модели: 0')
        for rule in _items(verdict.get('matched_rules'))[:6]:
            rule = _mapping(rule)
            lines.append(f"{RULES.get(short(rule.get('kind')), 'Правило')}: {short(rule.get('value'), 120)}")
    else:
        if schema in ('9', '13'):
            lines.append('GigaChat вернул только оценки, без цитат.')
        signals = _mapping(verdict.get('signals'))
        if schema == '11' and verdict.get('prompt_version') == 'none':
            lines.append('Все классы выключены. Модель не вызывалась.')
        lines.append(REASONS.get(short(verdict.get('reason')), 'Нужна ручная проверка'))
        matched = _items(verdict.get('matched_signals'))
        codes = list(LABELS) + [k for k, v in signals.items() if k not in LABELS and type(v) is int][:6]
        for code in codes:
            score = signals.get(code)
            if details or code in matched or (type(score) is int and score > 0):
                lines.append(f"{_label(code)}: {score if type(score) is int else 'нет оценки'}")
        words = _items(verdict.get('matched_stop_words'))
        if words:
            lines.append('Стоп-слова: ' + ', '.join(short(w, 42) for w in words[:6]))
        refinement = _mapping(verdict.get('refinement'))
        if schema in ('8', '12') and refinement:
            labels = ', '.join(map(_label, _items(refinement.get('classes'))[:6]))
            status = {'resolved': 'завершено', 'unresolved': 'остались сомнения', 'failed': 'ошибка'}
            lines.append(f"Уточнение ({labels}): {status.get(short(refinement.get('status')), 'неизвестно')}")
        for entry in _items(signals.get('evidence'))[:6]:
            entry = _mapping(entry)
            quote = entry.get('quote')
            if (isinstance(quote, str) and quote and quote in (case['body'] or '')
                    and entry.get('source_id') == f"{case['chat_id']}:{case['message_id']}"):
                lines.append(f"{_label(entry.get('signal'))}, эта реплика: «{short(quote, 100)}»")
    if details:
        lines.append(f"Схема {schema} · профиль {short(verdict.get('profile_id'))}")
        if schema != '5':
            hit = verdict.get('cache_hit')
            cache = 'да' if hit is True else 'нет' if hit is False else '—'
            tokens = _mapping(verdict.get('usage')).get('total_tokens')
            lines += [f"Модель: {short(verdict.get('model'))} · промпт: {short(verdict.get('prompt_version'))}",
                      f"Реестр: {short(verdict.get('registry_version'))} · кэш: {cache}",
                      f"Токены: {short(tokens)} · задержка: {short(verdict.get('latency_ms'))} мс"]
    return lines


def age(stamp, now):
    minutes = max(0, int((now - stamp).total_seconds() // 60))
    if minutes < 1:
        return 'только что'
    if minutes < 60:
        return f'{minutes} мин назад'
    if minutes < 1440:
        return f'{minutes // 60} ч назад'
    return f'{minutes // 1440} дн. назад'


def card(case, *, now=None, details=False, username=None, delete=False):
    post = case['kind'] == 'post'
    title = case['channel_title'] if post else case['group_title']
    kind = KINDS[case['kind']]
    cid = case['id']
    lines = [f"#{cid} · {kind} · {short(title or case['chat_id'])}{topic(case.get('message_thread_id'))}", f"{case['tg_date']:%d.%m.%Y %H:%M} UTC"
             if details or not now else f"{age(case['tg_date'], now)} · на {now:%H:%M} UTC"]
    context = _items(case['context_snapshot'])
    if context:
        lines.append('Родитель: ' + short(_mapping(context[0]).get('text'), 200))
    lines += [kind + ': ' + short(case['body'], 700), '', *_explain(case, details)]
    # Telegram counts UTF-16 units after entity decoding. Never slice an escaped entity.
    raw = '\n'.join(lines)
    budget = 7900 if details else 7400
    encoded = raw.encode('utf-16-le')
    if len(encoded) > budget:
        raw = encoded[:budget - 4].decode('utf-16-le', 'ignore') + '…'
    action = button('Завершить проверку', f'r:{cid}:a') if post else button('Оставить', f'r:{cid}:k')
    link = None
    if isinstance(username, str) and re.fullmatch('[a-zA-Z0-9_]{5,32}', username):
        link = username
    elif str(case['chat_id']).startswith('-100'):
        link = 'c/' + str(case['chat_id'])[4:]
    remove = button('Удалить пост', f'r:{cid}:p') if post else button('Удалить…', f'r:{cid}:d')
    if not details:
        raw += '\nПост останется в канале при завершении проверки.' if post else '\n«Оставить» завершит проверку без удаления.'
    markup = keyboard(
                      [action, button('Подробнее', f'r:{cid}:i')],
                      [{'text': 'Перейти к сообщению', 'url': f"https://t.me/{link}/{case['message_id']}"}] if link else [], [remove] if delete else [])
    return escape(raw), None if details else markup


def closed(case):
    if case and case['actionable']:
        return f"Карточка отключена. Для повторной проверки: /case {case['id']}"
    if not case or not case['decision']:
        return 'Карточка устарела или недоступна.'
    if case['decision'] == 'delete':
        kind = KINDS[case['kind']]
        chat = case['kind'] == 'chat_message'
        text = {'success': 'Сообщение удалено.' if chat else f'{kind} удалён.',
                'gone': 'Сообщение не найдено.' if chat else f'{kind} не найден.',
                'failed': 'Telegram отказал в удалении.', 'cancelled': 'Удаление отменено.',
                'unknown': 'Исход удаления неизвестен. Проверьте вручную.'}.get(case['outcome'], 'Удаление ожидается.')
        if case['outcome'] != 'success' and str(case['chat_id']).startswith('-100'):
            text += f"\nhttps://t.me/c/{str(case['chat_id'])[4:]}/{case['message_id']}"
    else:
        text = 'Проверка пропущена.' if case['decision'] == 'skip' else 'Уведомление закрыто.'
        if case['decision'] == 'keep':
            text = 'Сообщение оставлено.' if case['kind'] == 'chat_message' else 'Комментарий оставлен.'
    return text + f"\nРешение: модератор {case['decided_by']}."


def question(case):
    cid = case['id']
    buttons = []
    for code, label in OPTIONS[case['decision']].items():
        buttons.append(button(label, f'r:{cid}:c:{code}'))
    return keyboard(*(buttons[i:i + 2] for i in range(0, len(buttons), 2)))


def confirm_delete(case, token):
    cid = case['id']
    post = case['kind'] == 'post'
    title = short(case['channel_title' if post else 'group_title'] or case['chat_id'])
    kind = KINDS[case['kind']].lower()
    text = (f"Удалить {kind} №{case['message_id']} из «{title}»?\n{short(case['body'], 400)}"
            "\n\nДействие необратимо. На подтверждение есть 2 минуты.")
    return escape(text), keyboard([button('Да, удалить', f'r:{cid}:y:{token}'), button('Отмена', f'r:{cid}:x:{token}')])
