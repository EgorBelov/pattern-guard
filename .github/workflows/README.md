# От проверки до выпуска

[`pipeline.yml`](pipeline.yml) объединяет проверки ядра ([`tests.yml`](tests.yml)), бота ([`telegram-bot.yml`](telegram-bot.yml)), их взаимодействия ([`integration.yml`](integration.yml)) и контейнеров. Публикация проверенных образов привязана к push в main. Условия выпуска и восстановления описаны в [инструкции оператора](../../deploy/README.md).

CI и Docker используют отдельные `requirements.lock` ядра и бота. Для обновления в каталоге каждого приложения выполните `uv pip compile --python-version 3.12 --no-header --upgrade requirements.txt -o requirements.lock`. Обновляйте digest базового образа в обоих Dockerfile после проверки новой версии.

В CI разрешены только добавления SQL-миграций относительно базового коммита PR или предыдущего состояния ветки при push.
