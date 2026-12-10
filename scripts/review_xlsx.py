"""Excel workbook for blind annotation and subsequent comparison."""

import json
from datetime import datetime, timezone

from xlsxwriter import Workbook
from xlsxwriter.utility import xl_col_to_name

GUIDE_VERSION = "0.3"
BINARY = ("0", "1")
TOPIC_LEVELS = ("0", "1", "2")
LEVELS = (*TOPIC_LEVELS, "3")
YES_NO = ("да", "нет")
HUMAN = (
    ("profanity", 14, BINARY),
    ("profanity_form", 17, ("direct", "masked")),
    ("negative_intensity", 20, LEVELS),
    ("target", 24, ("product_or_situation", "idea_or_decision", "person", "group", "other", "unclear")),
    ("spam", 12, BINARY),
    ("spam_reason", 17, ("ad", "mass_mailing", "scam", "self_promo", "other")),
    ("harassment", 15, LEVELS),
    ("politics", 14, TOPIC_LEVELS),
    ("evidence", 48, ()),
    ("needs_context", 16, YES_NO),
    ("uncertain", 14, YES_NO),
    ("other_concern", 18, ("none", "hate", "threat", "self_harm", "religion", "other")),
    ("skip_reason", 17, ("not_russian", "unreadable", "empty", "duplicate")),
    ("note", 45, ()),
    ("annotator", 14, ()),
)
SYSTEM = frozenset(("profanity", "negative_intensity", "target", "spam", "harassment", "politics", "evidence", "needs_context"))


def system_value(signals, key):
    value = signals.get(key)
    if key == "evidence" and value is not None:
        return "\n".join(f'{item["signal"]}: {item["quote"]}' for item in value)
    if key == "needs_context" and value is not None:
        return "да" if value else "нет"
    return value


def write_review(path, cases, outcomes, *, seed, provider, source_hashes):
    options = {"strings_to_formulas": False, "strings_to_urls": False}
    # Exclusive creation protects already annotated workbooks.
    with path.open("xb") as handle, Workbook(handle, options) as book:
        human = book.add_worksheet("Разметка")
        compare = book.add_worksheet("Сверка")
        info = book.add_worksheet("Инструкция")
        compare.hide()
        base = {"font_name": "Calibri", "valign": "top", "text_wrap": True}
        cell = book.add_format(base)
        editable = book.add_format({**base, "bg_color": "#EBF6EE"})
        head = book.add_format({**base, "bold": True, "font_color": "#FFFFFF", "bg_color": "#203A53"})
        human_head = book.add_format({**base, "bold": True, "font_color": "#FFFFFF", "bg_color": "#20694E"})

        def setup(ws, columns, rows, freeze=2):
            ws.freeze_panes(1, freeze)
            ws.set_row(0, 34)
            if rows:
                ws.autofilter(0, 0, rows, len(columns) - 1)
            for i, (name, width, manual) in enumerate(columns):
                ws.set_column(i, i, width, editable if manual else cell)
                ws.write(0, i, name, human_head if manual else head)

        shared = [("ID", 14, False), ("Текст реплики", 65, False)]
        setup(human, shared + [(key, width, True) for key, width, _ in HUMAN], len(cases))
        for col, (_, _, values) in enumerate(HUMAN, 2):
            if values in (BINARY, TOPIC_LEVELS, LEVELS):
                human.data_validation(1, col, len(cases), col, {
                    "validate": "integer", "criteria": "between", "minimum": 0, "maximum": int(values[-1]),
                    "error_message": "Введите целое число в пределах шкалы.",
                })
            elif values:
                human.data_validation(1, col, len(cases), col, {
                    "validate": "list", "source": list(values), "error_message": "Выберите значение из списка.",
                })
        paired = []
        for key, width, _ in HUMAN:
            if key in SYSTEM:
                paired.append((f"Система · {key}", width, False))
            paired.append((f"Разметчик · {key}", width, True))
        detail = [("HTTP", 12, False), ("Состояние / ошибка", 28, False), ("Рекомендация", 16, False),
                  ("Причина", 24, False), ("Датасет", 21, False), ("Запись CSV №", 14, False),
                  ("Ответ API целиком (JSON)", 66, False)]
        setup(compare, shared + paired + detail, len(cases))
        # Join on stable ID, so sorting either sheet cannot misalign people and model results.
        last = len(cases) + 1
        for row, case in enumerate(cases, 1):
            for ws in (human, compare):
                ws.set_row(row, min(160, 40 + 15 * (len(case.text) // 75 + case.text.count("\n"))))
                ws.write_string(row, 0, case.key)
                ws.write_string(row, 1, case.text)
            result = outcomes.get(case.key, {})
            verdict = result.get("verdict") or {}
            signals = verdict.get("signals") or {}
            match = f"MATCH($A{row + 1},'Разметка'!$A$2:$A${last},0)"
            dest = 2
            for col, (key, _, _) in enumerate(HUMAN, 2):
                if key in SYSTEM:
                    compare.write(row, dest, system_value(signals, key))
                    dest += 1
                letter = xl_col_to_name(col)
                index = f"INDEX('Разметка'!${letter}$2:${letter}${last},{match})"
                compare.write_formula(row, dest, f'=IFERROR(IF(ISBLANK({index}),"",{index}),"")', editable, "")
                dest += 1
            compare.write_row(row, dest, (result.get("http"), result.get("state", "не прогнано"),
                                         verdict.get("recommendation"), verdict.get("reason"), case.source,
                                         case.record, json.dumps(verdict, ensure_ascii=False) if verdict else None))

        setup(info, [("Что важно", 32, False), ("Подробности", 103, False)], 0, freeze=0)
        facts = [
            ("Статус", "Шаблон: модель не запускалась, результаты отсутствуют." if provider is None else
             f"Прямой API /v1/classify, провайдер {provider}. Успешные вердикты: "
             f"{sum('verdict' in x for x in outcomes.values())} из {len(cases)}."),
            ("Разметка", "Сначала заполняйте зелёные колонки на листе «Разметка», не глядя на ответы модели. "
             "В наборе возможны грубые или тяжёлые по содержанию сообщения."),
            ("Сверка", "После сохранения независимых оценок отобразите скрытый лист «Сверка» через меню вкладок. "
             "Он подтягивает оценки по ID; повторно вводить их не нужно."),
            ("Инструкция и шкалы", f"docs/labeling-guide.md, версия {GUIDE_VERSION}. Мат / спам: 0–1; негатив / травля: 0–3; политика: 0–2. "
             "Ноль — проверенное отсутствие признака, пустое поле — нет оценки."),
            ("Дословная цитата", "Обязательна при травле или политике от 1, негативе от 2. При сомнении отметьте uncertain "
             "и объясните в note. При other_concern, отличном от none, поясните его в note."),
            ("Нет родительской реплики", "Родительских сообщений в CSV нет. Для API context_expected=false: "
             "одна лишь нехватка контекста не ведёт к review. Человек всё равно отмечает needs_context по смыслу."),
            ("Сигналы и решение", "allow/review — рекомендация профиля default, а не класс разметки. "
             "При ошибке или непрогнанном запросе сигналы остаются пустыми, это не нули."),
            ("Что значат старые метки", "Темы не равны нарушениям. Toxic 0/1 не задаёт шкалу негатива и не разделяет мат и травлю. "
             "Spam 0/1 близок к нашему, но пока только справочная метка: правила одного чата могут отличаться."),
            ("Как отбирали", "Спам и токсичность: поровну исходных 0/1. Чувствительные темы: квота на каждую тему, "
             "затем случайный добор. Порядок перемешан; исходные метки не показаны и не переданы модели."),
            ("Интерпретация", "Это сбалансированный пилот, не случайная выборка реального трафика. "
             "Качество не измерено до независимой разметки; mock, если указан, проверяет только технику."),
            ("Воспроизводимость", f"Фиксированное начальное число: {seed}. Создано: {datetime.now(timezone.utc).isoformat(timespec='seconds')}. "
             "Номер записи CSV начинается с 1 и не учитывает заголовок; это не номер строки файла."),
        ]
        facts.extend((f"SHA-256 · {source}", digest) for source, digest in source_hashes.items())
        for row, values in enumerate(facts, 1):
            info.set_row(row, 46)
            info.write_row(row, 0, values)
