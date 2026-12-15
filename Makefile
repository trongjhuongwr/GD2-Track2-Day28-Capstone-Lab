PYTHON := $(shell command -v python3 2>/dev/null || command -v py 2>/dev/null || echo python)
COMPOSE := docker compose --env-file .env $(if $(wildcard .llm.env),--env-file .llm.env,)

.PHONY: models up up-core up-data test verify stop status down-clean

models:
	$(PYTHON) scripts/download_models.py

up:
	$(PYTHON) scripts/up.py --profiles core,data,agents,observability

up-core:
	$(PYTHON) scripts/up.py --profiles core

up-data:
	$(PYTHON) scripts/up.py --profiles core,data

verify:
	$(PYTHON) scripts/verify_cp.py

test:
	$(PYTHON) tests/run_acceptance.py

stop:
	$(COMPOSE) --profile core --profile data --profile agents --profile observability stop

status:
	$(COMPOSE) --profile core --profile data --profile agents --profile observability ps -a

down-clean:
	$(COMPOSE) --profile core --profile data --profile agents --profile observability down -v
