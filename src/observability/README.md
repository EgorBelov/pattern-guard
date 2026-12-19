# Наблюдаемость

[`history.py`](history.py) связывает классификацию с записью результата. [`stats.py`](stats.py) ведёт счётчики процесса, [`timing.py`](timing.py) — замеры этапов, [`economics.py`](economics.py) — расчёт стоимости. Агрегаты по сохранённой истории читает [аналитика](../storage/analytics.py).

`History` готовит обезличенные данные. SQL-запись выполняет `storage.analytics.record_classification`. При ошибке PostgreSQL сохраняется прежний режим работы без обязательной записи истории.
