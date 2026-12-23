# Документация Pattern Guard

Для запуска и настроек откройте [README сервиса](../README.md), [инструкцию бота](../apps/telegram-bot/README.md) или [руководство по развёртыванию](../deploy/README.md). Структура кода описана рядом с [ядром](../src/README.md) и [адаптером](../apps/telegram-bot/src/pguard_tg/README.md).

| Задача | Материалы |
|---|---|
| Познакомиться с ботом и настроить модерацию | [Публичное руководство](user-guide.html) · [Публикация на VPS](../deploy/server/README.md) |
| Границы ядра, клиентов и источников | [Сервис модерации](moderation-boundary.md) |
| Проверить интеграцию | [Telegram](telegram-bot/README.md), [готовность к пилоту](telegram-readiness.md), [редактор правил](rules-editor.md) |
| Проверить PostgreSQL и GigaChat | [422 теста, реальные запросы и проверка кэша](test-results.md) |
| Проверить качество | [Разметка](labeling-guide.md), [первый пилот](pilot-results.md), [сравнение моделей](gigachat-vs-deepseek.md), [GigaChat на 400 примерах](gigachat-400.md) |
| Измерить нагрузку | [Методика](load-testing.md), [замеры и CSV](performance.md), [очередь P4](p4-load.md), [расширение реестра](registry-load.md), [задержка по этапам](latency-2026-12-17.md) |
| Подготовить выпуск | [Схема выпуска и риски](deployment.md), [дорожная карта](ROADMAP.md) |
| Подготовить защиту | [Презентация](defense/defense-presentation.html), [речь по ролям](defense/speech.md), [отчёт](defense/Отчет_Pattern_Guard.docx), [памятка](defense/defense-guide.md), [вопросы](defense-questions.html), [исследования модерации](moderation-research.md) |
| Оценить варианты развития | [Агент и RAG](agent-and-rag.md), [варианты очереди](queue-options.md) |

Замеры относятся к датам и конфигурациям конкретных экспериментов. Статус ручной приёмки ведётся [отдельно](telegram-bot/b10-acceptance.md).

## От решения к реализации

### Очередь PostgreSQL и повторная доставка

[Выбор очереди](queue-options.md) и [замер P4](p4-load.md) относятся к разным вопросам: где хранить задания и как будить обработчики. [Приём события](../src/storage/queue/intake.py) отвечает за повторную доставку, а `consume_queue` и `run_leased` в [воркере](../src/worker/runner.py) — за обработку и аренду.

### GigaChat и кэш сигналов

[Проверка точного повтора](test-results.md#повтор-текста-с-другим-id) относится к `signals_cache_key` и `SignalMemo` в [кэше ядра](../src/cache/README.md). [План P6](performance.md#p6-модель-и-кэширование) также затрагивает кэш провайдера: `read_usage` и `estimate_cost` в [учёте расхода](../src/llm/usage.py) не управляют содержимым [запроса](../src/llm/request.py).

### Правила источника и действия в Telegram

[Версию правил](rules-editor.md) загружает `load_version` из [хранилища](../src/storage/rules.py). `classify_message` в [ядре](../src/moderation/classifier.py) рассчитывает вердикт. [Исполнение действия](../apps/telegram-bot/src/pguard_tg/ui/review/decisions.py) остаётся у бота, как описано в [границах сервиса](moderation-boundary.md) и [правилах источников](telegram-bot/sources.md).
