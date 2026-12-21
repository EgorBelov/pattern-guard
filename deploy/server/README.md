# Выпуск на сервере

## Публичное руководство `/guide/`

[HTML](../../docs/user-guide.html) входит в проверяемый образ API. Нужен штатный pipeline с `DEPLOY_ENABLED=true`. При наличии каталога `/srv/pattern-guard-guide` после успешного запуска и проверки готовности `deploy.py` под блокировкой извлекает файл из контейнера API, подставляет SHA выпуска и атомарно заменяет `index.html`. При ошибке публикации приложение остаётся обновлённым, предыдущий HTML сохраняется, задание сообщает об ошибке. Повтор выпуска с тем же SHA снова публикует HTML. Правки текста попадают на сервер из `main`; из кода текст не генерируется.

### Однократная установка

Сверьте SSH-ключ хоста с панелью VPS. Проверьте `ss -ltn` и действующую конфигурацию веб-сервера. Если порт 80 занят, добавьте только блоки `location` для `/guide`, `/guide/` и внутреннего файла из [guide.conf](guide.conf) в существующий виртуальный хост, выбрав уникальный внутренний путь вместо `/index.html`. Не заменяйте существующий сайт. Используйте HTTPS, если есть домен и сертификат.

Для свободного порта 80 и VPS со штатным Docker из корня репозитория скопируйте файлы в новый временный каталог:

```sh
export VPS=root@HOST
stage=$(ssh "$VPS" 'mktemp -d') && scp deploy/server/deploy.py deploy/server/guide.conf docs/user-guide.html "$VPS:$stage/"
printf '%s\n' "$stage"
```

На VPS задайте `stage` равным напечатанному пути. Сравните установленный скрипт с новой версией (`diff -u /opt/pattern-guard/deploy.py "$stage/deploy.py"`). Сохраните локальные изменения, если они есть. Вне активного деплоя выполните от root, только если каталог публикации и контейнер ещё не существуют:

```sh
set -eu
cd /opt/pattern-guard
exec 9>deploy.lock
flock -n 9
python3 -m py_compile "$stage/deploy.py"
mkdir -m 755 /srv/pattern-guard-guide
install -m 644 "$stage/guide.conf" guide.conf
install -m 644 "$stage/user-guide.html" /srv/pattern-guard-guide/index.html
docker run --rm -v "$PWD/guide.conf:/etc/nginx/conf.d/default.conf:ro" nginx:stable-alpine nginx -t
docker run -d --name pgd-guide --restart unless-stopped -p 80:80 \
  -v "$PWD/guide.conf:/etc/nginx/conf.d/default.conf:ro" \
  -v /srv/pattern-guard-guide:/srv/pattern-guard-guide:ro nginx:stable-alpine
cp -p deploy.py "$stage/deploy.previous.py"
install -m 755 "$stage/deploy.py" deploy.py.new
mv deploy.py.new deploy.py
flock -u 9
curl -fsS http://127.0.0.1/guide/ | grep -F '<title>Pattern Guard'
```

Проверьте с внешнего устройства `/guide/` (200) и `/index.html` (404 для отдельного контейнера). До первого выпуска подпись будет «локальная версия». После push в `main` сверьте короткий SHA внизу страницы с выпуском. При откате на старый образ без HTML временно переименуйте каталог публикации перед запуском деплоя: старые образы не содержат руководства. Не публикуйте весь каталог `docs` или `/opt/pattern-guard`.

## Обновление приложения

[`deploy.py`](deploy.py) управляет обновлением контейнеров на сервере. Порядок подготовки окружения, резервного копирования и отката приведён в [инструкции эксплуатации](../README.md).
