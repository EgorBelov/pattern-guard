# Промпт для агента: закрыть расхождения с планом

**Версия:** 0.1 · 01.12.2026
**Для чего:** передать агенту (Claude Code, Codex и т. п.) в корне репозитория `pattern-guard`. Копировать нужно всё между линиями «НАЧАЛО ПРОМПТА» и «КОНЕЦ ПРОМПТА».

## Для вас (в промпт не копировать)

Соответствие пунктам оценки:

| Пункт оценки | Задача в промпте |
|--------------|------------------|
| 1. Нет шага D, учёта токенов, задержки, стоимости | Задача 1 (только токены, задержка, стоимость и счётчики; скрипт оценки D не входит) |
| 2. Реестр классов не реализован | Задача 2 |
| 3. Нет кэша и уровня 0 | Задача 3 (кэш сигналов и дедупликация; правила-префильтр отложены до данных шага D) |
| 4. Производительность воркера и БД | Задача 4 |
| 5. Устойчивость разбора ответа модели | Задача 5 |
| 6. Мелочи, CI, данные | Задача 6 |

Порядок выполнения: 2 → 1 → 5 → 3 → 4 → 6 (задача 2 меняет контракты, остальные опираются на неё).

Два проектных решения заложены в промпт, при желании поменяйте до запуска:

- классы собираются в модели через `pydantic.create_model` из реестра (JSON ответа остаётся плоским);
- кэшируются сигналы модели, а не вердикт, чтобы разные профили делили один кэш.

---

## НАЧАЛО ПРОМПТА

Ты — инженер, который дорабатывает репозиторий Pattern Guard: Python 3.11+, FastAPI, pydantic v2, psycopg 3, PostgreSQL, тесты на unittest. Перед работой полностью прочитай `README.md` и весь код в `src/` и `tests/`. Каталог `docs/` не меняй: это план проекта, он ведётся отдельно.

**Цель:** закрыть шесть расхождений между реализацией и планом (задачи 1–6 ниже).

### Общие правила

1. Порядок задач: 2 → 1 → 5 → 3 → 4 → 6. Каждая задача — отдельный коммит с понятным сообщением. После каждой задачи прогоняй тесты.
2. Команда тестов: `PYTHONPATH=src python -m unittest discover -s tests -v`. Тесты с PostgreSQL выполняются при заданной `PGUARD_TEST_DATABASE_URL` (пустая база). Если базы нет, перечисли в отчёте, какие тесты не выполнялись.
3. Публичный HTTP-контракт меняй только добавлением необязательных полей. Прежние запросы и профили должны работать без изменений. Вердикты, уже сохранённые в БД, должны читаться: новые поля `Verdict` необязательные со значением по умолчанию `None`.
4. `Verdict.schema_version` поднимается до `"3"` один раз, в задаче 2. Остальные задачи добавляют поля внутри версии 3.
5. Единственная новая зависимость — `psycopg-pool` (задача 4), в `requirements.txt` в том же стиле (диапазоном версий).
6. Не логируй тексты сообщений, цитаты и ключи. В логах только идентификаторы, коды ошибок и числа.
7. Всё, что касается параметров API провайдеров, проверяй в официальной документации и добавляй ссылку в README. Не угадывай.
8. Стиль как в репозитории: аннотации типов, небольшие модули, комментарии только для неочевидного. README обновляй по ходу работы, на русском. Все новые переменные окружения добавляй в `.env.example` с комментариями.
9. Не делай: скрипт оценки и метрик, ICL, мультиарендность, API политик, эндпоинты examples/feedback, правила-префильтр до LLM, пакетный API провайдера, правки в `docs/`.

### Шаг 0. Снимки до рефакторинга

```bash
mkdir -p tests/fixtures
PYTHONPATH=src python - <<'PY'
from moderation.profile import ProfileStore
from llm.prompts import load_prompts
print("default digest:", ProfileStore().resolve("default").digest)
p = load_prompts()
for name, args in (("with_context", (True,)), ("without_context", (False,)), ("retry", (False, True))):
    open(f"tests/fixtures/prompt_{name}.txt", "w", encoding="utf-8").write(p.for_request(*args))
PY
PYTHONPATH=src python -c "import json, main; json.dump(main.app.openapi(), open('tests/fixtures/openapi_before.json','w'), ensure_ascii=False, indent=1, sort_keys=True)"
```

Запиши значение `default digest` в тест (константа). Фикстуры закоммить отдельным коммитом.

### Задача 2. Реестр классов (раздел 5.2 плана)

**Проблема.** Четыре сигнала зашиты в `contracts/models.py` (`Signals`, `SignalName`, `Evidence`), `moderation/profile.py` (`Attention`), `moderation/attention.py` (`decide`), в промпте `llm/prompts/v2/system.md` и в mock-ветке `Gateway`. Новый класс требует правок во всех этих местах. Нужен один реестр как единственный источник.

**Что сделать**

1. Создать пакет `src/registry/`:
   - `classes.json`: поле `version` (строка) и массив `classes` в порядке следования в промпте и в JSON-ответе. Поля класса: `code` (латиница, snake_case, уникален), `title` (по-русски), `scale` (`binary` или `ordinal_0_3`), `status` (`mvp` или `planned`; `planned` игнорируется), `key_line` (описание ключа для списка в начале промпта, например «целое 0 или 1 — есть ли в реплике мат»), `prompt_file` (имя файла-фрагмента), `evidence_from` (минимальное значение, с которого нужна цитата), `has_target` (true только у `negative_intensity`), `attention_default` (для `binary`: `{"enabled": bool}`; для `ordinal_0_3`: `{"enabled": bool, "from_level": 1..3}`).
   - Заполнить четырьмя классами MVP ровно с теми параметрами, что сейчас: `profanity` (binary, evidence_from 1, enabled true), `negative_intensity` (ordinal, evidence_from 2, has_target true, enabled false, from_level 3), `spam` (binary, evidence_from 1, enabled true), `harassment` (ordinal, evidence_from 1, enabled true, from_level 1).
   - `loader.py`: `Registry` (frozen dataclass: `version`, `digest` — первые 12 символов sha256 канонического JSON, активные классы), `load_registry(path)`, `get_registry()` (кэшируется; путь из `PGUARD_REGISTRY_PATH`, по умолчанию `classes.json` рядом с модулем). Валидация при загрузке: уникальные коды; допустимый `scale`; `has_target` не более чем у одного класса; `attention_default` соответствует шкале; файл фрагмента существует; активных классов не более 16. Ошибки — понятные `ValueError` при старте приложения.
2. Промпт. Вынести определения классов из `llm/prompts/v2/system.md` в файлы `src/llm/prompts/v2/classes/<code>.md` (разделы «Мат», «Уровень негатива», «Спам», «Травля» дословно). В `system.md` оставить шапку и общие разделы (target, evidence, needs_context) с двумя маркерами `{{CLASS_KEYS}}` и `{{CLASS_SECTIONS}}`. `load_prompts(registry)` подставляет строки ключей (по `key_line`, в порядке реестра) и склеивает разделы. **Цель: итоговые промпты побайтово совпадают со снимками шага 0.** Если из-за абзаца про цитаты (он перечисляет классы) этого нельзя добиться без потери читаемости, сгенерируй этот абзац из `evidence_from`, создай каталог `v3` с `PROMPT_VERSION = "3"` (каталог `v2` оставь) и отметь это в README.
3. Модели. В `contracts/` (новый `signals.py` или в `models.py`): `SignalsBase(Contract)` с полями `target`, `evidence`, `needs_context` и общими проверками: `target` равен `null` ровно тогда, когда класс с `has_target` имеет значение 0 (если такого класса нет, `target` всегда `null`); цитата обязательна при значении ≥ `evidence_from`; для нулевых значений цитат нет; `verify_quotes`. Поля классов добавлять через `pydantic.create_model(__base__=SignalsBase, ...)`: `binary` → `Binary`, `ordinal_0_3` → `Severity`, порядок полей — порядок реестра. `Signals = build_signals_model(get_registry())`. `Evidence.signal` и `Verdict.matched_signals` становятся строками, проверяемыми по кодам реестра. JSON ответа остаётся плоским, как сейчас.
4. Профили. `Attention` строить так же из реестра: `binary` → `bool`, `ordinal_0_3` → `AttentionRule`, значения по умолчанию из `attention_default`, плюс `stop_words: bool = True`. Формат JSON-профилей не меняется, неизвестный ключ в `attention` — по-прежнему ошибка (`extra="forbid"`). Отпечаток профиля `default` обязан остаться равным значению из шага 0.
5. `moderation/attention.py::decide`: цикл по классам реестра в зависимости от шкалы, без упоминания конкретных кодов. Порядок `matched_signals` — порядок реестра.
6. `Gateway`: получает реестр через конструктор; mock-ветка возвращает нули по всем активным классам.
7. `Verdict`: поля `registry_version: str | None = None` и `registry_digest: str | None = None`, `schema_version` по умолчанию `"3"`. Заполнять в `classify_message`.
8. README, раздел «Реестр классов»: формат файла; как добавить класс (запись в реестре, файл фрагмента, определение в инструкции разметки, порог в профиле, прогон тестов); ограничение (до 16 классов, один вызов модели на сообщение; качество и стоимость при росте числа классов проверять отдельно).

**Критерии приёмки**

- Все прежние тесты проходят (допустимы правки импортов).
- Промпты совпадают со снимками (или создан `v3` по правилу выше).
- Отпечаток профиля `default` не изменился.
- Свойства ответа `/v1/classify` для четырёх классов прежние: сравни `app.openapi()` с `tests/fixtures/openapi_before.json`, допустимы только добавленные необязательные поля.
- `tests/test_registry_extension.py` запускает подпроцесс с `PGUARD_REGISTRY_PATH` на временный реестр из пяти классов (пятый — `ordinal_0_3` со своим фрагментом промпта) и проверяет без правок кода: загрузку; сборку промпта (фрагмент на месте, порядок реестра); модель `Signals` (поле пятого класса есть, проверки цитат работают); mock-`Gateway` (нули по пяти классам); `decide` с профилем, где у пятого класса порог 2 (срабатывает при 2, не при 1); `registry_digest` пятиклассового реестра в `Verdict`.
- Тесты валидации реестра: дубликат кода, два `has_target`, binary с `from_level`, отсутствующий файл фрагмента, 17 классов.

### Задача 1. Токены, задержка, стоимость (пункт 1, без скрипта оценки)

**Где:** `llm/gateway.py`, `llm/config.py`, `contracts/models.py`, `moderation/classifier.py`, `worker/runner.py`, новый `api/routers/stats.py`, новый `observability/stats.py`.

**Что сделать**

1. `Gateway`: из ответа провайдера читать `usage`: `prompt_tokens`, `completion_tokens`, `total_tokens` и, если провайдер отдаёт, число токенов промпта из кэша провайдера. Точные имена полей проверь в документации DeepSeek и Groq, при отсутствии значение `None`. Задержку каждого HTTP-вызова измерять через `time.monotonic()`.
2. `Gateway.classify` возвращает `ModelResult(signals, usage, latency_ms)`. `classify_message` суммирует usage и задержку по двум попыткам (повтор формата) и считает `model_calls` (1 или 2). Адаптируй существующие тесты.
3. `Verdict`: необязательные поля `usage: Usage | None`, `latency_ms: int | None`, `model_calls: int | None`, `estimated_cost_usd: float | None`. `Usage`: `prompt_tokens`, `completion_tokens`, `total_tokens`, `cached_prompt_tokens` (все целые или `None`).
4. Стоимость: необязательные переменные `LLM_PRICE_INPUT_PER_1M`, `LLM_PRICE_OUTPUT_PER_1M`, `LLM_PRICE_CACHED_INPUT_PER_1M` (USD за миллион токенов). Цены в коде не хардкодить. Если не заданы входная и выходная цены, `estimated_cost_usd = None`. Проверять неотрицательность при старте.
5. На каждое выполненное задание и прямой вызов писать одну строку лога: `job=… provider=… model=… latency_ms=… prompt_tokens=… completion_tokens=… calls=… cache=hit|miss|off`.
6. Маршрут `GET /v1/stats` (с авторизацией): счётчики процесса с момента запуска: `model_calls`, `format_retries`, `invalid_output` по причинам (задача 5), `provider_failures` по кодам, `cache` hits и misses (после задачи 3), суммы токенов, задержки последних 1000 вызовов (count, mean, p50, p95). Хранение в памяти. В README указать: данные сбрасываются при перезапуске, это помощь разработчику, а не замена метрикам.

**Критерии приёмки.** Тесты на `MockTransport` с `usage` в ответе: суммирование по двум вызовам, отсутствие `usage` даёт `None`, стоимость считается или `None`. Старые вердикты без новых полей читаются (тест). `/v1/stats` отражает вызовы. В логах нет текстов (тест с перехватом логов).

### Задача 5. Устойчивость разбора ответа модели (пункт 5)

**Где:** `llm/gateway.py`, `contracts/` (проверка цитат), `llm/config.py`, новый `contracts/quotes.py`.

**Что сделать**

1. `InvalidModelOutput(reason)` с кодами: `incomplete_completion` (`finish_reason` не `stop` или `content` не строка), `bad_response_shape` (нет `choices`, `message` или `content`), `malformed_json`, `schema_violation`, `quote_mismatch`. JSON и схему различай через `ValidationError.errors()[0]["type"] == "json_invalid"`. Причину писать в лог (`invalid_model_output reason=… provider=… model=… attempt=…`) и в счётчики `stats`. Строка `error` задания (`invalid_model_output`) и коды HTTP не меняются.
2. Терпимая проверка цитат: `contracts/quotes.py::locate_quote(quote, text) -> str | None`. Порядок: точное вхождение, иначе нормализованное сравнение с картой индексов. Нормализация: `ё`/`Ё` → `е`/`Е`; любые пробельные символы (включая U+00A0, U+202F, табуляцию, переводы строк) и их серии → один пробел; символы нулевой ширины игнорировать; **регистр не сворачивать**. При нормализованном совпадении возвращать точный фрагмент исходного текста и записывать его в `Evidence.quote`: сохранённая цитата всегда дословная подстрока сообщения. Отклонять: пустую после нормализации, длиннее 300 символов после восстановления, несовпадающую, с чужим `source_id`. `verify_quotes` использует `locate_quote`.
3. Режим структурированного вывода: `LLM_STRUCTURED_OUTPUT=json_object|json_schema`, по умолчанию `json_object`. Для `json_schema` отправлять `response_format` со схемой из `Signals.model_json_schema()` в strict-виде (все поля required, `additionalProperties: false`; подгони под требования провайдера). Разрешай режим только для комбинаций провайдер/модель, поддержку которых подтверждает официальная документация (проверь, ссылку в README). Для остальных — ошибка при старте с понятным текстом. По умолчанию не включать.
4. `LLM_MAX_TOKENS` (необязательно, целое ≥ 1): передавать как `max_tokens`, если задано. В README предупредить: при включённом рассуждении лимит расходуется и на рассуждение.
5. README, раздел «Разбор ответа модели»: причины отказов и как читать `/v1/stats`.

**Критерии приёмки.** Принимаются с восстановлением точной подстроки: ё/е, NBSP, двойные пробелы, перевод строки вместо пробела. Отклоняются с `reason=quote_mismatch`: изменённый регистр, выдуманная цитата, цитата из контекста, цитата длиннее 300 символов. Каждая причина воспроизводится тестом и попадает в `stats`. `json_schema` без поддержки даёт ошибку старта, с поддержкой тело запроса содержит схему (проверка через `MockTransport`).

### Задача 3. Кэш сигналов и дедупликация (пункт 3)

**Где:** новый `src/cache/` (`keys.py`, `store.py`), `moderation/classifier.py`, `storage/postgres.py`, `storage/schema.sql`, `main.py`, `worker/runner.py`.

**Принцип.** Кэшируем сигналы модели (`Signals`), а не вердикт: профиль применяется после кэша через `decide`, поэтому разные профили используют один кэш.

**Что сделать**

1. Ключ (`keys.py::signals_cache_key`): sha256 канонического JSON от `text` (как пришёл), текстов контекста по порядку (без `message_id`), `has_context`, `provider`, `model`, `prompt_version`, `registry_digest`, `schema_version`, `reasoning_effort`, `temperature`, `top_p`, `structured_output`, `max_tokens`. Не включать `profile_id`, `message_id`, `author_ref`, `queue`, `version`.
2. Хранилище (`store.py`): протокол `SignalCache` (`async get(key) -> dict | None`, `async put(key, signals_json)`). `MemorySignalCache` (LRU, размер `PGUARD_CACHE_SIZE`, по умолчанию 1000). `PostgresSignalCache`: таблица `pg_signal_cache(key text primary key, signals jsonb not null, created_at timestamptz not null default now())` в `schema.sql`; TTL `PGUARD_CACHE_TTL_SECONDS` (0 — без истечения), просроченные записи игнорировать при чтении и удалять лениво. Режим `PGUARD_CACHE=off|memory|postgres`, по умолчанию `memory`; `postgres` без доступной БД: запуск с предупреждением и откат на `memory`.
3. Интеграция в `classify_message`: после выбора профиля и до вызова `Gateway` — поиск в кэше. При попадании восстановить `Signals`, у всех `evidence[].source_id` поставить `message.message_id`, выполнить `verify_quotes` (при провале считать промахом), вызов провайдера пропустить. После успешного вызова — запись. Не кэшировать ошибки, невалидные ответы и ответы mock-провайдера. В `Verdict`: `cache_hit: bool | None`; при попадании `usage = None`, `model_calls = 0`.
4. Дедупликация внутри процесса: если ключ уже вычисляется, ждать тот же результат (словарь ключ → `Future`). При ошибке вычисления ожидающие получают ту же ошибку и не запускают повторных вызовов.
5. README: в цитатах кэша лежат фрагменты пользовательских текстов, в режиме `postgres` они хранятся так же долго, как сообщения; рекомендовать TTL.

**Критерии приёмки.** Два запроса с одним текстом, разными `message_id` и профилями дают один вызов провайдера (счётчик в `MockTransport`), `source_id` цитат второго равен его `message_id`, рекомендации по профилям различаются. Смена модели, версии промпта или `registry_digest` даёт промах. Невалидный ответ и mock не кэшируются. 10 параллельных одинаковых запросов дают один вызов. TTL проверяется с подменой времени. Вариант Postgres — под флагом DSN.

### Задача 4. Производительность воркера и БД (пункт 4)

**Где:** `storage/postgres.py`, `worker/runner.py`, `main.py`, `llm/gateway.py`, `requirements.txt`.

**Что сделать**

1. Пул соединений: `psycopg_pool.AsyncConnectionPool` (`open=False`, `kwargs={"row_factory": dict_row, "connect_timeout": 3}`, размер `PGUARD_DB_POOL_MAX`, по умолчанию 10, минимум 1). Добавить `Storage.open()` и `Storage.close()`, вызывать в `lifespan`. Метод `connect()` заменить на `pool.connection()`; транзакционная семантика (одна транзакция на метод, как сейчас) и блокировка в `initialize()` сохраняются. Недоступность БД при старте (включая `PoolTimeout`; убедись, что он наследует `OperationalError`) по-прежнему даёт запуск без очереди; `/health` и 503 не меняются.
2. Параллельные воркеры: `PGUARD_WORKER_CONCURRENCY` (по умолчанию 4, диапазон 1–64). `consume_queue` запускает N независимых потребителей в одном `TaskGroup`, каждый выполняет прежний цикл claim → process. `claim()` уже безопасен для конкуренции (`SKIP LOCKED`), семантику аренды и попыток не менять. Корректная остановка по `stopping`.
3. Ограничитель вызовов к провайдеру: `LLM_MAX_CONCURRENCY` (по умолчанию равен `PGUARD_WORKER_CONCURRENCY`). `asyncio.Semaphore` в `Gateway` вокруг HTTP-вызова; ожидание семафора включено в `asyncio.timeout(settings.timeout)`, иначе аренда задания может истечь. Касается и `/v1/classify`.
4. Общая пауза при 429: при `ProviderFailure` с `retry_after > 0` `Gateway` запоминает `cooldown_until`. Потребитель перед `claim()` ждёт оставшееся время (с проверкой `stopping`), чтобы не тратить попытки заданий на заведомо отклонённые вызовы.
5. README, раздел «Производительность»: параметры и их связь (воркеры, семафор, пул, лимиты провайдера), стартовые значения, оговорка, что пакетный API провайдера не используется.

**Критерии приёмки** (с PostgreSQL под флагом). 20 заданий и поддельный `Gateway` с задержкой 0,2 с при `concurrency=4` завершаются заметно быстрее последовательной обработки (допуск в тесте с запасом). Ни одно задание не обработано дважды. Остановка не теряет задания. Число открытых соединений не больше `max`. При 429 с `Retry-After` потребители не берут новые задания до конца паузы. Прежние тесты очереди проходят. Без БД: юнит-тесты семафора (число одновременных вызовов не больше лимита) и `cooldown`.

### Задача 6. Мелочи, CI, данные (пункт 6)

1. **README и код про `LLM_REASONING_EFFORT` для DeepSeek.** Поправь README: перечисли `none`, `low`, `high`, `max` и укажи, что `minimal`, `medium`, `xhigh` принимаются как псевдонимы (по документации DeepSeek отображаются в `low` или `high`). Сверь формулировку с документацией, дай ссылку. Код не менять.
2. **`ClassifyRequest.message_id`.** Значение по умолчанию генерировать через `default_factory` (`msg-` + 12 hex-символов от `uuid4`), чтобы оно не конфликтовало с идентификаторами контекста. Тест: контекст с `message_id="message"` и запрос без `message_id` проходит.
3. **`author_ref`.** Оставить как зарезервированное поле для профиля автора. README: не передаётся модели, не влияет на вердикт, хранится в payload. Тест: в теле запроса к провайдеру нет `author_ref`.
4. **CI.** Создать `.github/workflows/tests.yml`:

```yaml
name: tests
on: [push, pull_request]
jobs:
  test:
    runs-on: ubuntu-latest
    strategy:
      matrix:
        python-version: ["3.11", "3.12"]
    services:
      postgres:
        image: postgres:16
        env:
          POSTGRES_PASSWORD: postgres
          POSTGRES_DB: pattern_guard_test
        ports: ["5432:5432"]
        options: >-
          --health-cmd "pg_isready -U postgres"
          --health-interval 5s
          --health-timeout 5s
          --health-retries 10
    env:
      PGUARD_TEST_DATABASE_URL: postgresql://postgres:postgres@localhost:5432/pattern_guard_test
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: ${{ matrix.python-version }}
      - run: python -m pip install -r requirements.txt
      - run: PYTHONPATH=src python -m unittest discover -s tests -v
```

5. **Данные и провайдеры.** README, раздел «Передача данных провайдеру»: что уходит провайдеру (текст сообщения и контекст), чего нет (`author_ref`, `profile_id`, идентификаторы); чек-лист до пилота (обучение на данных, срок хранения, регион обработки, договор); при старте с провайдером не `mock` — одно предупреждение в лог. Маскирование данных не реализовывать: ссылки и контакты являются признаками спама, влияние на качество сначала нужно измерить на данных.

### Финальная проверка

1. Полный прогон тестов командой из общих правил (с `PGUARD_TEST_DATABASE_URL`, если есть база).
2. Запуск приложения с `LLM_PROVIDER=mock` без БД и с БД; запросы к `/v1/classify`, `/v1/messages`, `/v1/jobs/{id}`, `/v1/stats`, `/health`.
3. Сравнение `app.openapi()` с `tests/fixtures/openapi_before.json`: только добавленные необязательные поля и новый маршрут `/v1/stats`.
4. Все новые переменные окружения присутствуют в `.env.example` и README.

### Отчёт

В конце ответа дай отчёт: по каждой задаче что сделано и какие файлы изменены; новые переменные окружения; изменения схемы БД и `Verdict`; какие тесты выполнены и какие пропущены (и почему); отклонения от этого задания с причинами; открытые вопросы. Отдельным списком — что нужно отразить в `docs/` (сами документы не менять).

## КОНЕЦ ПРОМПТА

---

## Журнал изменений

- **0.1** · первая версия: шесть задач по пунктам оценки репозитория (реестр классов, токены и задержка, устойчивость разбора, кэш сигналов, воркеры и пул, мелочи и CI), порядок выполнения, критерии приёмки, отчёт.
