# Запуск и диагностика

[`cli.py`](cli.py) разбирает команды. [`runtime.py`](runtime.py) создаёт клиентов и запускает фоновые циклы. [`readiness.py`](readiness.py) отвечает за готовность, [`diagnostics.py`](diagnostics.py) проверяет API, источники и права. [`retry.py`](retry.py) обслуживает ручной повтор задания.
