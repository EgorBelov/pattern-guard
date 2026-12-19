# От проверки до выпуска

[`pipeline.yml`](pipeline.yml) объединяет проверки ядра ([`tests.yml`](tests.yml)), бота ([`telegram-bot.yml`](telegram-bot.yml)), их взаимодействия ([`integration.yml`](integration.yml)) и контейнеров. Публикация проверенных образов привязана к push в main. Условия выпуска и восстановления описаны в [инструкции оператора](../../deploy/README.md).
