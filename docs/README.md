# Документация Pattern Guard

Для запуска и настроек откройте [README сервиса](../README.md), [инструкцию бота](../apps/telegram-bot/README.md) или [руководство по развёртыванию](../deploy/README.md). Структура кода описана рядом с [ядром](../src/README.md) и [адаптером](../apps/telegram-bot/src/pguard_tg/README.md).

| Задача | Материалы |
|---|---|
| Границы ядра, клиентов и источников | [Сервис модерации](moderation-boundary.md) |
| Проверить интеграцию | [Telegram](telegram-bot/README.md), [готовность к пилоту](telegram-readiness.md), [редактор правил](rules-editor.md) |
| Проверить качество | [Разметка](labeling-guide.md), [первый пилот](pilot-results.md), [сравнение моделей](gigachat-vs-deepseek.md), [GigaChat на 400 примерах](gigachat-400.md) |
| Измерить нагрузку | [Методика](load-testing.md), [замеры и CSV](performance.md), [задержка по этапам](latency-2026-12-17.md) |
| Подготовить выпуск | [Схема выпуска и риски](deployment.md), [дорожная карта](ROADMAP.md) |
| Подготовить защиту | [Памятка и презентация](defense-guide.md), [вопросы](defense-questions.html), [исследования модерации](moderation-research.md) |
| Оценить варианты развития | [Агент и RAG](agent-and-rag.md), [варианты очереди](queue-options.md) |

Замеры относятся к датам и конфигурациям конкретных экспериментов. Статус ручной приёмки ведётся [отдельно](telegram-bot/b10-acceptance.md).
