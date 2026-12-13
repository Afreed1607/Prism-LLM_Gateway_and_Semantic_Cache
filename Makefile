# Prism developer commands. `make help` lists them.
PY ?= python3
URL ?= http://localhost:8080
ADMIN_TOKEN ?= prism-admin-dev-token

.PHONY: help install mocks run up down test eval smoke load verify lint docker-up docker-down clean

help:  ## Show this help
	@grep -E '^[a-z-]+:.*##' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  \033[36m%-12s\033[0m %s\n", $$1, $$2}'

install:  ## Install runtime + dev dependencies
	$(PY) -m pip install -r requirements.txt -r requirements-dev.txt

up:  ## Start both mock providers and the gateway in the background (logs in var/)
	./scripts/dev_up.sh start

down:  ## Stop everything started by `make up`
	./scripts/dev_up.sh stop

run:  ## Run the gateway in the foreground (start mocks separately)
	$(PY) -m prism

test:  ## Unit + integration tests (no network, ~1s)
	$(PY) -m pytest

eval:  ## Routing eval over data/routing_eval.jsonl
	$(PY) scripts/routing_eval.py

smoke:  ## Provided smoke test against a running gateway
	$(PY) scripts/smoke_test.py --url $(URL) --key prism-sk-search-1a2b3c --model fast

load:  ## Provided load test (rate-limit over-admission + accounting)
	$(PY) scripts/load_test.py --url $(URL) --key prism-sk-free-7g8h9i --model fast --requests 30 --concurrency 10 --rpm-limit 10

verify:  ## Full verification run: tests, eval, live smoke/load/failover, writes reports/
	./scripts/verify.sh

lint:  ## Static checks
	$(PY) -m ruff check prism tests scripts

docker-up:  ## Full stack in Docker (gateway + 2 mocks)
	docker compose up --build -d

docker-down:
	docker compose down

clean:  ## Remove local database and reports
	rm -rf var reports .pytest_cache
