# Пакет pguard_tg

[`__main__.py`](__main__.py) передаёт управление в [`app/`](app/README.md). Параметры читает [`config.py`](config.py). Внешние вызовы изолированы в [`clients/`](clients/README.md).

Обычный путь события проходит через [`intake/`](intake/README.md), [`db/`](db/README.md) и [`queue/`](queue/README.md). Личные команды и результаты обрабатывает [`ui/`](ui/README.md). Сроки хранения контролирует [`cleanup.py`](cleanup.py), длительность этапов измеряет [`timing.py`](timing.py).

[Сценарии взаимодействия](../../../../docs/telegram-bot/architecture.md)
