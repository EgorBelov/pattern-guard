"""Join timing lines from one stack. Never forward raw log lines to the terminal."""
import argparse
import json
import sys
from collections import defaultdict


def delta(end, start):
    if end is not None and start is not None and end >= start:
        return end - start


def reports(lines):
    workers = defaultdict(dict)
    submissions = defaultdict(dict)
    for line in lines:
        _, marker, raw = line.partition('pg_timing ')
        if not marker:
            continue
        try:
            event = json.loads(raw)
            stage = event['stage']
            if stage == 'worker':
                workers[event['job']][event['attempt']] = event
            elif stage in ('intake', 'submit', 'result', 'card'):
                if type(event['submission']) is not int:
                    continue
                group = submissions[event['submission']]
                if stage != 'card' or stage not in group or event['sent'] < group[stage]['sent']:
                    group[stage] = event
        except (ValueError, KeyError, TypeError):
            continue
    for sid, group in sorted(submissions.items()):
        if 'result' not in group:
            continue
        intake, submit, result, card = (group.get(k, {}) for k in ('intake', 'submit', 'result', 'card'))
        start = intake.get('start')
        received, sent = result['received'], card.get('sent')
        attempts = workers[result['job']]
        row = dict(submission=sid, status=result['status'], attempts=result['attempts'],
                   age_ms=intake.get('age_ms'), db_ms=intake.get('db_ms'), api_ms=submit.get('api_ms'),
                   to_accept_ms=delta(submit.get('accepted'), start),
                   queue_ms=delta(result['started'], result['created']),
                   work_ms=delta(result['finished'], result['started']),
                   result_ms=delta(received, result['finished']), poll_ms=result['poll_ms'],
                   to_result_ms=delta(received, start), card_wait_ms=delta(card.get('checking'), received),
                   card_ms=delta(sent, card.get('checking')), send_ms=card.get('send_ms'),
                   preflight_failures=card.get('checks'), total_ms=delta(sent, start))
        for field in ('limiter_ms', 'provider_ms', 'validation_ms', 'calls', 'throttled'):
            row[field] = (sum(a[field] for a in attempts.values())
                          if attempts and len(attempts) == result['attempts'] else None)
        yield row


LABELS = {
    'age_ms': 'Возраст события Telegram (≈)', 'to_accept_ms': 'От приёма до ответа API',
    'db_ms': '  Сохранение в PostgreSQL',
    'api_ms': '  Передача в API', 'queue_ms': 'Очередь до первого запуска',
    'work_ms': 'Ядро с повторами', 'limiter_ms': '  Ожидание лимитера',
    'provider_ms': '  HTTP модели', 'validation_ms': '  Проверка ответа',
    'result_ms': 'От готовности до бота', 'poll_ms': '  HTTP опроса пакета',
    'to_result_ms': 'Итого до результата', 'card_wait_ms': 'Ожидание карточки',
    'card_ms': 'Подготовка и отправка', 'send_ms': '  Отправка Telegram',
    'total_ms': 'Итого до первой карточки',
}


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args()
    for row in reports(sys.stdin):
        if args.json:
            print(json.dumps(row))
            continue
        calls = row['calls'] if row['calls'] is not None else '—'
        throttled = row['throttled'] if row['throttled'] is not None else '—'
        print(f"\nЗаявка {row['submission']} · {row['status']} · попыток: {row['attempts']} · "
              f"HTTP модели: {calls} · 429: {throttled}")
        for key, label in LABELS.items():
            if row[key] is not None:
                print(f'{label:32} {row[key]:7} мс')
