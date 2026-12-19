# HTTP v1

[`routers/`](routers/README.md) описывает пути. [`dependencies.py`](dependencies.py) проверяет Bearer и доступность хранилища, собирает параметры аналитики из запроса и идентификаторов интеграции. [`signatures.py`](signatures.py) проверяет подпись редактора. [`errors.py`](errors.py) переводит исключения в единый ответ с request_id. [`responses.py`](responses.py) формирует Location принятого задания.

[`probes.py`](probes.py) обслуживает проверки состояния API. [`readiness.py`](readiness.py) запускается со стороны контейнера и проверяет доступность очереди.
