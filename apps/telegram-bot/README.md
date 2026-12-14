# Telegram-бот Pattern Guard

На этапе B1 доступна локальная проверка настроек. Команда `check-config` не подключается к Telegram, Pattern Guard и PostgreSQL. Приём сообщений и удаление пока не реализованы.

## Первый запуск

Нужен Python 3.11 или 3.12. Выполните команды в каталоге `apps/telegram-bot/`. Пример использует вымышленные значения и сохраняет существующий `config.toml`.

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
cp -n config.example.toml config.toml
TG_BOT_TOKEN=demo PGUARD_API_KEY=demo TG_DATABASE_URL=postgresql://localhost/tgbot \
  PYTHONPATH=src .venv/bin/python -m pguard_tg check-config
```

При успехе команда печатает `OK` и возвращает 0. Она проверяет наличие секретов и структуру настроек. Действительность токена, доступность базы и наличие профиля в API предстоит проверить на следующих этапах.

| Ошибка | Что проверить |
|---|---|
| `missing_config` или `invalid_config` | Наличие и доступность `config.toml`, синтаксис, имена полей и типы значений |
| `invalid_env` | Доступность, кодировку UTF-8 и синтаксис локального `.env` |
| `missing_tg_bot_token`, `missing_pguard_api_key`, `missing_tg_database_url` | Значение соответствующей переменной |
| `invalid_command` | Аргументы командной строки |

Ошибки настроек возвращают 1, ошибка команды возвращает 2.

## Настройки

Для постоянной настройки скопируйте `.env.example` в `.env` рядом с `config.toml`. Значения из окружения процесса имеют приоритет, даже пустые. Подстановка переменных в файле отключена. Родительские каталоги не просматриваются.

| Переменная | Назначение |
|---|---|
| `TG_BOT_TOKEN` | Токен бота, доступен только боту |
| `PGUARD_API_KEY` | Общий с API ключ доступа |
| `TG_DATABASE_URL` | Адрес собственной базы PostgreSQL бота |
| `TG_TEST_DATABASE_URL` | Для будущих интеграционных тестов в отдельной пустой базе бота. На B1 не используется |

В [примере TOML](config.example.toml) замените условные ID. Канал и группа должны иметь разные отрицательные ID. Укажите хотя бы одного модератора. Независимые проверяющие не могут быть модераторами. Оставьте `deletion_enabled = false` для первого стенда.

Используйте HTTPS без учётных данных, параметров и фрагмента URL. HTTP допускается для loopback, частных IP и коротких имён сервисов вроде `api`. Изоляцию сети стенда обеспечивает оператор.

## Тесты

```bash
LLM_PROVIDER=mock PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -v
```

В полном репозитории см. [правила разработки](../../AGENTS.md) и [этапы реализации](../../docs/telegram-bot/implementation.md).
