.PHONY: up down backend-check

up:
	docker compose up -d postgres redis

down:
	docker compose down

backend-check:
	cd backend && uv run ruff check . && uv run ruff format --check . && uv run mypy && \
	uv run pytest --cov=paperbull --cov-report=term-missing
