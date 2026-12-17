MODE ?= dev
ifeq ($(MODE),local)
DC = docker compose --env-file deploy/.env -p pgd-local -f deploy/compose.yaml -f deploy/compose.local.yaml
else ifeq ($(MODE),dev)
DC = docker compose --env-file /dev/null -p pgd-dev -f compose.yaml
else
$(error MODE must be dev or local)
endif

.PHONY: dev init-local local up restart status logs timings stop-apps down smoke test age keygen backup restore

dev:
	@$(MAKE) MODE=dev up

init-local:
	@python3 -c 'import os,secrets,pathlib; os.umask(0o077); p=pathlib.Path("deploy/.env"); p.exists() or p.open("x").writelines("PGD_"+k+"_PASSWORD="+secrets.token_hex(32)+"\n" for k in ("ADMIN","CORE","BOT"))'

local: init-local
	@$(MAKE) MODE=local up

up:
	$(DC) up -d --build --wait --wait-timeout 180

restart:
	$(DC) stop telegram-bot api
	$(DC) up -d --no-build --wait --wait-timeout 180

status:
	$(DC) ps -a

logs:
	$(DC) logs -f --tail 50

timings:
	@$(DC) logs --no-color --since 1h api telegram-bot | python3 deploy/timings.py

stop-apps:
	$(DC) stop telegram-bot api

down:
	$(DC) down

smoke:
	docker compose --env-file /dev/null -p pgd-dev -f compose.yaml exec -T telegram-bot python - < deploy/smoke.py

test: age
	python3 deploy/test_stack.py

age:
	docker image inspect pgd-age:1 >/dev/null 2>&1 || docker build -t pgd-age:1 deploy/age

keygen: age
	python3 deploy/backup.py keygen

backup: age
	python3 deploy/backup.py backup --project pgd-$(MODE)

restore: age
	python3 deploy/backup.py restore "$(FILE)"
