# Ядро Pattern Guard

[main.py](../main.py) собирает приложение. [`settings.py`](settings.py) читает окружение.

**Приём.** [`api/`](api/README.md) связывает HTTP с [`services/`](services/README.md). Входы и ответы определены в [`contracts/`](contracts/README.md). Очередь и версии правил находятся в [`storage/`](storage/README.md), фоновые задания выполняет [`worker/`](worker/README.md).

**Классификация.** Прямой вызов и воркер используют [`moderation/`](moderation/README.md). Шлюз [`llm/`](llm/README.md) получает классы из [`registry/`](registry/README.md). Вспомогательные пакеты отвечают за подготовку текста ([`utils/`](utils/README.md)), повторное использование оценок ([`cache/`](cache/README.md)) и измерения ([`observability/`](observability/README.md)).

**Проверка качества.** [`evaluation/`](evaluation/README.md) сравнивает результаты с разметкой. [Тесты](../tests/README.md) проверяют контракты и поведение приложения.
