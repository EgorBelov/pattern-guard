"""Excel workbook for blind annotation and subsequent comparison."""

import json
import os
from datetime import datetime, timezone

from xlsxwriter import Workbook
from xlsxwriter.utility import xl_col_to_name

GUIDE_VERSION = "0.4"
BINARY = ("0", "1")
TOPIC_LEVELS = ("0", "1", "2")
LEVELS = (*TOPIC_LEVELS, "3")
HUMAN = (
    ("profanity", 14, BINARY),
    ("negative_intensity", 20, LEVELS),
    ("spam", 12, BINARY),
    ("harassment", 15, LEVELS),
    ("politics", 14, TOPIC_LEVELS),
    ("identity_attack", 17, LEVELS),
    ("note", 45, ()),
)
SYSTEM = frozenset(key for key, _, values in HUMAN if values)


def write_review(path, cases, outcomes, *, seed, provider, source_hashes):
    options = {"strings_to_formulas": False, "strings_to_urls": False}
    # Exclusive creation protects already annotated workbooks.
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, 'wb') as handle, Workbook(handle, options) as book:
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
            if values and cases:
                human.data_validation(1, col, len(cases), col, {
                    "validate": "integer", "criteria": "between", "minimum": 0, "maximum": int(values[-1]),
                    "error_message": "Введите целое число в пределах шкалы.",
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
                    compare.write(row, dest, signals.get(key))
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
             f"Классификатор Pattern Guard, провайдер {provider}. Успешные вердикты: "
             f"{sum('verdict' in x for x in outcomes.values())} из {len(cases)}."),
            ("Разметка", "Сначала заполняйте зелёные колонки на листе «Разметка», не глядя на ответы модели. "
             "В наборе возможны грубые или тяжёлые по содержанию сообщения."),
            ("Сверка", "После сохранения независимых оценок отобразите скрытый лист «Сверка» через меню вкладок. "
             "Он подтягивает оценки по ID; повторно вводить их не нужно."),
            ("Инструкция и шкалы", f"docs/labeling-guide.md, версия {GUIDE_VERSION}. Мат / спам: 0–1; "
             "негатив / травля / нападка по групповому признаку: 0–3; политика: 0–2. "
             "Ноль — проверенное отсутствие признака, пустое поле — нет оценки."),
            ("Нападка по групповому признаку", "0 — нет; 1 — уничижительное обобщение; 2 — прямое унижение; "
             "3 — дегуманизация, призыв исключить людей или причинить им вред. "
             "Нейтральное упоминание национальности и осуждение чужой нападки — 0."),
            ("Комментарий (необязательно)", "Запишите спорный момент, причину пропуска или короткую цитату для анализа. "
             "Отдельных полей для цитат, объекта негатива и других деталей нет."),
            ("Контекст", "Оценивайте только показанную реплику. Если для какого-то класса недостаточно данных, "
             "оставьте его пустым; при желании поясните в note."),
            ("Сигналы и решение", "allow/review — рекомендация профиля default, а не класс разметки. "
             "При ошибке или непрогнанном запросе сигналы остаются пустыми, это не нули."),
            ("Что значат старые метки", "Темы не равны нарушениям. Toxic 0/1 не задаёт шкалу негатива и не разделяет мат и травлю. "
             "Spam 0/1 близок к нашему, но пока только справочная метка: правила одного чата могут отличаться."),
            ("Выборка", "Для этого пилота частота меток не описывает реальный поток. "
             "Разметка в книге начинается с пустых полей; исходные метки не передаются модели."),
            ("Интерпретация", "Это сбалансированный пилот, не случайная выборка реального трафика. "
             "Качество не измерено до независимой разметки; mock, если указан, проверяет только технику."),
            ("Воспроизводимость", (f"Отбор с seed {seed}. " if seed is not None else "Порядок и ID из исходной книги. ")
             + f"Создано: {datetime.now(timezone.utc).isoformat(timespec='seconds')}."),
        ]
        facts.extend((f"SHA-256 · {source}", digest) for source, digest in source_hashes.items())
        for row, values in enumerate(facts, 1):
            info.set_row(row, 46)
            info.write_row(row, 0, values)
