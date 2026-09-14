.PHONY: up down dev-api dev-web seed-calendar backend-check coverage-market-data frontend-check e2e check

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

backend-check:
	cd backend && uv run ruff check . && uv run ruff format --check . && uv run mypy && \
	uv run pytest --cov=paperbull --cov-report=term-missing

coverage-market-data:
	cd backend && uv run pytest tests/market_data --cov=paperbull.market_data --cov-fail-under=90 -q

frontend-check:
	cd frontend && npm run typecheck && npm test

e2e: up
	cd frontend && npx playwright test

check: backend-check coverage-market-data frontend-check e2e
