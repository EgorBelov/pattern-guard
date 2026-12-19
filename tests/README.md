# Проверки ядра

Запуск из корня — `PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -v`. Для полного прогона задайте PGUARD_TEST_DATABASE_URL отдельной пустой базы.

test_baseline и test_services проверяют HTTP и границы модулей. test_queue, test_migrations и test_rule_versions проверяют PostgreSQL. Остальные test_*.py сгруппированы по режимам модели и политикам. В [`fixtures/`](fixtures/README.md) лежат эталонные данные.
