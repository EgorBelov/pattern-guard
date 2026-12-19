# Проверки Telegram

[`support.py`](support.py) готовит окружение и синтетические обновления из [`fixtures/`](fixtures/README.md). [`ui_support.py`](ui_support.py) помогает проверять диалоги. test_*.py охватывают приём, права, редактор, доставку и очистку. [`http_integration.py`](http_integration.py) вызывается из [сквозного прогона](../../../.github/integration.py). [Команды запуска](../README.md#тесты).
