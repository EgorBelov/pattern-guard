# Маршруты FastAPI

[`__init__.py`](__init__.py) подключает публичные проверки [`health.py`](health.py) отдельно от /v1. [`capabilities.py`](capabilities.py) сообщает о классах и лимитах, [`integration.py`](integration.py) — о профилях и состоянии интеграции.

[`classify.py`](classify.py) возвращает вердикт сразу. [`messages.py`](messages.py) принимает событие, [`jobs.py`](jobs.py) обслуживает результаты, повтор и обратную связь. [`rules.py`](rules.py) принимает подписанные запросы. [`stats.py`](stats.py) показывает состояние процесса и очереди, [`analytics.py`](analytics.py) — историю за период.

Здесь оставляем параметры HTTP, зависимости, заголовки и вызов [сценария](../../services/README.md). SQL находится в [хранилище](../../storage/README.md).
