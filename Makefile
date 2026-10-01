.PHONY: up down dev-api dev-web dev-worker dev-beat streamer dev-stack dev-stack-logs dev-stack-down dev-stack-build seed-calendar seed-demo backfill backend-check coverage-domain frontend-check e2e check api-types api-types-check cache-prune proto

DEV_STACK = docker compose -f docker-compose.yml -f docker-compose.dev.yml --profile full

up:
	docker compose up -d --wait postgres redis

down:
	docker compose down

dev-api: up
	cd backend && uv run alembic upgrade head && \
	uv run uvicorn --factory paperbull.api.app:create_app --reload --port 8000

dev-web:
	cd frontend && npm run dev

seed-calendar: up
	cd backend && uv run alembic upgrade head && \
	uv run python -m paperbull.market_data.calendar.seed data/nse_calendar_2026.yaml

dev-worker: up
	cd backend && uv run celery -A paperbull.worker.celery_app worker -l INFO --concurrency 2

dev-beat: up
	cd backend && uv run celery -A paperbull.worker.celery_app beat -l INFO --schedule var/celerybeat-schedule

streamer:
	docker compose up -d streamer && docker compose logs -f streamer

# The containerised stack with autoreload: edits under backend/src restart the
# affected service without a rebuild. See docker-compose.dev.yml for how.
dev-stack:
	$(DEV_STACK) up -d
	@echo "api on :8000 -- edits under backend/src reload automatically."
	@echo "logs: make dev-stack-logs   stop: make dev-stack-down"

dev-stack-logs:
	$(DEV_STACK) logs -f

dev-stack-down:
	$(DEV_STACK) down

# Dependencies changed, so the image's venv has to be rebuilt.
dev-stack-build:
	$(DEV_STACK) build

seed-demo: up
	cd backend && uv run alembic upgrade head && uv run python -m paperbull.market_data.demo_seed

backfill: up
	cd backend && uv run alembic upgrade head && \
	uv run python -m paperbull.market_data.backfill $(if $(START),--start $(START)) $(if $(END),--end $(END))

backend-check:
	cd backend && uv run ruff check . && uv run ruff format --check . && uv run mypy && \
	uv run pytest --cov=paperbull --cov-report=term-missing

coverage-domain:
	cd backend && uv run pytest --cov=paperbull.market_data --cov=paperbull.trading \
	  --cov-report=term-missing --cov-fail-under=90

frontend-check:
	cd frontend && npm run typecheck && npm test

e2e: up
	cd frontend && npx playwright test

check: backend-check coverage-domain api-types-check frontend-check e2e

api-types:
	cd backend && uv run python scripts/export_openapi.py ../frontend/src/api/openapi.json
	test -d frontend/tools/openapi-gen/node_modules || npm --prefix frontend/tools/openapi-gen ci
	cd frontend && npm run gen:api

api-types-check: api-types
	git diff --exit-code -- frontend/src/api/openapi.json frontend/src/api/schema.ts

cache-prune:
	mkdir -p backend/var/cache
	find backend/var/cache -type f -mtime +400 -print -delete

proto:
	cd backend && uv run python -m grpc_tools.protoc -I data/upstox \
	  --python_out=src/paperbull/market_data/upstox \
	  --pyi_out=src/paperbull/market_data/upstox \
	  data/upstox/MarketDataFeed.proto
	cd backend && mv src/paperbull/market_data/upstox/MarketDataFeed_pb2.py src/paperbull/market_data/upstox/feed_pb2.py
	cd backend && mv src/paperbull/market_data/upstox/MarketDataFeed_pb2.pyi src/paperbull/market_data/upstox/feed_pb2.pyi
