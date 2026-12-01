# Pattern Guard

API классифицирует русскоязычные комментарии по мату, уровню негатива, спаму и травле. Вердикт можно получить сразу по HTTP или через очередь PostgreSQL, которую обрабатывает встроенный воркер.

## Структура

- `main.py` собирает FastAPI-приложение и управляет запуском воркера.
- `src/api/routers/` содержит отдельные маршруты классификации, приёма сообщений, статуса заданий и проверки состояния.
- `src/worker/` обрабатывает очередь в фоновой задаче приложения.
- `src/llm/` содержит шлюз и настройки DeepSeek и Groq.
- `src/llm/prompts/` хранит версии промптов в Markdown.
- `src/moderation/` формирует вердикты для обоих режимов.
- `src/contracts/` описывает входные данные и вердикт.
- `src/storage/` содержит очередь и схему PostgreSQL.
- `docs/` содержит концепцию, план MVP и инструкцию разметки.

## Локальный запуск

Нужен Python 3.11+. Подготовьте окружение из корня репозитория и создайте `.env` на основе `.env.example`:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```

### Прямая классификация

Запустите API в терминале:

```bash
set -a
source .env
set +a
unset DATABASE_URL
.venv/bin/python -m uvicorn --app-dir src main:app
```

Отправьте запрос из другого терминала:

```bash
curl http://127.0.0.1:8000/v1/classify \
  -H 'Authorization: Bearer local-dev' \
  -H 'Content-Type: application/json' \
  -d '{"text":"Спасибо, работает!"}'
```

Ответ `200 OK` содержит вердикт с сигналами, рекомендацией и версиями. Можно передать `message_id` для цитат и `context` как массив реплик с полями `message_id` и `text`. После двух некорректных ответов модели API возвращает `502` с `detail: invalid_model_output`.

### Запуск с очередью

Создайте отдельную базу PostgreSQL для прототипа. Например, если ваш локальный пользователь PostgreSQL может создавать базы:

```bash
createdb pattern_guard
```

Укажите `DATABASE_URL` для своей базы в `.env` или в окружении. Роль БД должна иметь права на создание таблиц в используемой схеме. Приложение создаёт таблицы и запускает воркер после подключения к PostgreSQL.

Запустите приложение:

```bash
set -a
source .env
set +a
.venv/bin/python -m uvicorn --app-dir src main:app
```

Если PostgreSQL недоступен при старте, `/v1/classify` продолжит работать, а маршруты очереди вернут `503`. После восстановления базы перезапустите приложение для запуска воркера.

API по умолчанию слушает `127.0.0.1:8000`. `GET /health` проверяет доступность БД, если указан `DATABASE_URL`. OpenAPI-схема доступна по `/openapi.json`.

## Провайдер модели

По умолчанию `LLM_PROVIDER=mock`. Заглушка всегда возвращает нули. Для реальной классификации задайте переменные приложения и перезапустите его. `/v1/classify` и встроенный воркер используют эту конфигурацию.

| `LLM_PROVIDER` | Модель по умолчанию | Документация |
| --- | --- | --- |
| `deepseek` | `deepseek-flash` | [Chat Completions](https://api-docs.deepseek.com/api/create-chat-completion/) |
| `groq` | `openai/gpt-oss-20b` | [Chat Completions](https://console.groq.com/docs/api-reference#chat) |

Укажите ключ выбранного провайдера в `LLM_API_KEY`. `LLM_MODEL` позволяет переопределить модель, `LLM_TIMEOUT_SECONDS` задаёт таймаут одного запроса. Для пробных вызовов используйте тестовые или обезличенные комментарии. Текст сообщения и переданный контекст уходят провайдеру. `PGUARD_API_KEY` — отдельный ключ доступа к API Pattern Guard.

Параметры модели в `.env`:

| Переменная | Значение |
| --- | --- |
| `LLM_REASONING_EFFORT` | DeepSeek принимает `none`, `low`, `high`, `max`. Groq GPT-OSS принимает `low`, `medium`, `high`. При пустом значении DeepSeek работает с отключённым рассуждением, а Groq GPT-OSS использует `low`. |
| `LLM_TEMPERATURE` | Число от `0` до `2`. При пустом значении используется настройка провайдера. |
| `LLM_TOP_P` | Число от `0` до `1`. Для DeepSeek нижняя граница исключена. При пустом значении используется настройка провайдера. |

Поддержка параметров зависит от модели. Например, у `deepseek-flash` температура фиксирована. [Параметры DeepSeek](https://api-docs.deepseek.com/api/create-chat-completion/) · [Параметры Groq](https://console.groq.com/docs/api-reference#chat)

## Промпты

Базовый текст лежит в `src/llm/prompts/v1/system.md`. При повторном запросе после ошибки формата добавляется `format-retry.md` из той же версии. Приложение загружает промпты при старте. Чтобы сохранить историю экспериментов, фиксируйте изменения в новом каталоге версии и обновляйте `PROMPT_VERSION` в `src/llm/prompts/__init__.py`. В вердикте сохраняется `prompt_version`.

## Запрос через очередь

```bash
curl -i http://127.0.0.1:8000/v1/messages \
  -H "Authorization: Bearer $PGUARD_API_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"event_id":"delivery-1","message_id":"comment-42","version":1,"text":"Спасибо, работает!"}'
```

Ответ `202 Accepted` содержит `job_id`, а заголовок `Location` указывает на результат. Подставьте этот идентификатор в запрос:

```bash
curl http://127.0.0.1:8000/v1/jobs/JOB_ID \
  -H "Authorization: Bearer $PGUARD_API_KEY"
```

- Повторная доставка возвращает тот же `job_id`. Изменённый текст требует нового `event_id` и увеличенного `version`. Старый результат получает `is_current: false`.
- Воркер сначала берёт готовые задания `live`, затем `audit`. После истечения аренды задание снова доступно для обработки.
- `completed` содержит сигналы и рекомендацию `allow` или `review`. Два некорректных ответа модели дают `needs_review`. После исчерпания попыток при сбое провайдера результат получает статус `failed`.

## Проверки

```bash
PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -v
```

Чтобы включить проверку сквозного сценария с воркером, передайте DSN пустой тестовой базы через `PGUARD_TEST_DATABASE_URL`.
