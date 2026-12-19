# Хранение в PostgreSQL

[`postgres.py`](postgres.py) управляет пулом, инициализацией, ожиданием результатов, воркерами и обратной связью. В [`queue/`](queue/README.md) находятся операции жизненного цикла задания.

[`rules.py`](rules.py) работает с версиями профилей, [`signals.py`](signals.py) — с кэшем, [`analytics.py`](analytics.py) — с агрегатами, [`cleanup.py`](cleanup.py) — со сроками хранения. [`schema.sql`](schema.sql) задаёт исходную схему, [`migrations/`](migrations/README.md) продолжает её.
