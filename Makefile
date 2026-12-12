.PHONY: up down dev-api dev-web dev-worker dev-beat streamer dev-stack dev-stack-logs dev-stack-down dev-stack-build seed-calendar seed-demo backfill flow-history pcr-history global-history mood-history successions corporate-actions-history backend-check coverage-domain frontend-check e2e check api-types api-types-check cache-prune proto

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

# FII/DII history from Trendlyne: insert-only, never replaces an NSE row.
# Fetch-only unless WRITE=1. Re-run over any window to repair a missed night.
flow-history:
	cd backend && uv run python -m paperbull.market_data.flow_history \
	  $(if $(START),--start $(START)) $(if $(END),--end $(END)) $(if $(WRITE),--write)

# Nifty PCR history from NSE's legacy F&O archive, before FO_UDIFF_FROM
# (2024-01-01). Insert-only: never replaces a row the nightly UDiFF job
# wrote. Fetch-only unless WRITE=1. Sequential, paced like every other NSE
# ingest -- the default window is about 1,850 requests, roughly 15 minutes.
pcr-history:
	cd backend && uv run python -m paperbull.market_data.pcr_history \
	  $(if $(START),--start $(START)) $(if $(END),--end $(END)) $(if $(WRITE),--write)

# Global cues (S&P 500, Nasdaq, USD/INR, Brent, US 10Y) history from
# yfinance. Upserts (Ruling R-O): a settled bar replaces the nightly job's
# partial snapshot from the same source. Fetch-only unless WRITE=1.
global-history:
	cd backend && uv run python -m paperbull.market_data.global_history \
	  $(if $(START),--start $(START)) $(if $(END),--end $(END)) $(if $(WRITE),--write)

# Market mood score, recomputed over history (Task 7, M3b). Dry run by
# default, inside a READ ONLY transaction so a bug cannot write; WRITE=1
# persists. Without START it is a full run: every half-year fold is refit
# and rewritten and every session rescored (REFIT=1 says so explicitly and
# refuses a START). With START it is a windowed repair: [START, END] is
# rescored with the *stored* folds, and no stored fold is rewritten
# (RULING 16) -- rewriting a fold must rescore every day it governs.
# Not gated on `up`: by the time this is ever run against `paperbull`, the
# owner's containers are already the live stack, not something this
# target should start.
mood-history:
	cd backend && uv run python -m paperbull.sentiment.mood.history \
	  $(if $(START),--start $(START)) $(if $(END),--end $(END)) $(if $(WRITE),--write) \
	  $(if $(REFIT),--refit)

# ISIN successions (market_data/instruments/successions.py): which listings
# continue which. Dry run by default, inside a READ ONLY transaction, printing
# the auto/needs_factor/review counts, the factor proposals and a paste-ready
# UNREVIEWED block for successions_reviewed.yaml. Once alembic 0022 exists the
# dry run also reads instrument_successions, to preview what WRITE=1 would
# insert, promote, clear or change (plan_store) and what the linker's pass 2
# would re-point (plan_link). WRITE=1 reconciles the table, not insert-only
# (RULING 1): it inserts, promotes a needs_factor row, clears a reviewed factor
# an ingested action now covers, and changes a row the scan no longer
# reproduces. It never deletes a row and never re-links corporate actions.
# Not gated on `up`, for the same reason as mood-history. Needs alembic 0022.
successions:
	cd backend && uv run python -m paperbull.market_data.instruments.successions \
	  $(if $(WRITE),--write)

# NSE's ETF (mf) and SME corporate actions, 2016-11 to 90 days ahead, at the
# backfill's yearly windows (corporate_actions/history.py; ISIN-successions
# Task 3b). About 22 paced NSE requests. The dry run fetches, then reads the
# DB READ ONLY: what would be stored, linked (pass 3 included), which reviewed
# succession factors it would refuse, and which portfolios the next 08:45
# sweep would reach. WRITE=1 stores and links in one transaction. Not gated on
# `up`, for the same reason as mood-history. INDEX=mf or INDEX=sme limits it.
corporate-actions-history:
	cd backend && uv run python -m paperbull.market_data.corporate_actions.history \
	  $(if $(START),--start $(START)) $(if $(END),--end $(END)) \
	  $(if $(INDEX),--index $(INDEX)) $(if $(WRITE),--write)

# M3e Task 5: every Arena entrant's out-of-sample backtest
# (recommendations/arena/backtests.py). Dry run by default: each entrant's
# simulation runs inside its own READ ONLY transaction, rolled back
# unconditionally. WINDOW=oos|extended|both (default both) picks which of
# R-D's two windows to run; END=YYYY-MM-DD overrides the default (the
# latest session in candles_daily). WRITE=1 stores strategies and
# strategy_backtests in one further transaction, after every simulation has
# finished, and refuses unless alembic_version >= 0022, instrument_successions
# is non-empty (the succession milestone has landed, R-A) and
# settings.arena_ranking_window is set (R-D). Not gated on `up`, for the
# same reason as mood-history. Migration 0023 is applied to `paperbull`
# (O1, 2026-12-10); WRITE=1's first real run against it (O2) is a
# controller step after this task's review, not something this task runs.
arena-backtest:
	cd backend && uv run python -m paperbull.recommendations.arena.backtests \
	  $(if $(WRITE),--write) $(if $(WINDOW),--window $(WINDOW)) $(if $(END),--end $(END))

# M3e Task 6. Owner-gated (O5): launch only once M3e is reviewed.
arena-launch:
	cd backend && uv run python -m paperbull.recommendations.arena.launch $(if $(WRITE),--write)

arena-run:
	cd backend && uv run python -m paperbull.recommendations.arena.runner $(if $(WRITE),--write)

# M3e Task 7: evaluate the champion per horizon and ranking. Dry run by
# default, inside a READ ONLY transaction, printing each slot's standings.
# WRITE=1 appends one strategy_champions row per (horizon, ranking) and
# refuses while settings.arena_ranking_window is unset (R-D).
# BASIS=walk_forward (default) | live_monthly. The first write (O3) is a
# controller step after review. `make arena-backtest WRITE=1` also ends by
# appending a walk_forward evaluation.
arena-champions:
	cd backend && uv run python -m paperbull.recommendations.arena.champions \
	  $(if $(WRITE),--write) $(if $(BASIS),--basis $(BASIS))

backend-check:
	cd backend && uv run ruff check . && uv run ruff format --check . && uv run mypy && \
	uv run pytest --cov=paperbull --cov-report=term-missing

# The domain packages carry a 90% floor **each**, not one floor over their union.
# A union cannot express "every package carries its weight": `research` is 9% of
# the three, so at today's figures (research 98.72%, trading 98.17%, market_data
# 92.43%, union 94.94%) it could regress to ~42% and the union would still report
# a passing 90%. The `coverage report` calls read the data file the pytest run
# above has already written, so they add assertions and no test time.
# `research` is held to the same 90 as its neighbours: a gate that relaxes to
# admit each new package measures nothing. `sentiment` (M3b Ruling R-J) and
# `recommendations` (M3e Task 4, R-M) join the loop the same way, each added
# rather than given its own lower bar.
coverage-domain:
	cd backend && uv run pytest --cov=paperbull.market_data --cov=paperbull.trading \
	  --cov=paperbull.research --cov=paperbull.sentiment --cov=paperbull.recommendations \
	  --cov-report=term-missing --cov-fail-under=90
	@cd backend && for pkg in market_data trading research sentiment recommendations; do \
	  printf '%-12s ' "$$pkg"; \
	  uv run coverage report --fail-under=90 --format=total --precision=2 \
	    --include="src/paperbull/$$pkg/*" || exit 1; \
	done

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
