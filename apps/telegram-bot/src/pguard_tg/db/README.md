# База бота

[`pool.py`](pool.py) управляет подключениями и блокировкой экземпляра, [`migrate.py`](migrate.py) сверяет [миграции](../../../migrations/README.md).

[`sources/`](sources/README.md) хранит настройки и роли, [`delivery/`](delivery/README.md) — поток сообщений, [`review/`](review/README.md) — решения модерации. [`dashboard.py`](dashboard.py) обслуживает меню и статус, [`reports.py`](reports.py) — отчёты и выборки. Переданная транзакция остаётся у вызывающего кода.
