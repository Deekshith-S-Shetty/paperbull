# PaperBull

Practice investing on Indian markets (NSE) with real market data and virtual money.
Design: `docs/superpowers/specs/2026-09-14-paperbull-design.md`.

## Prerequisites
- Docker Desktop (running)
- [uv](https://docs.astral.sh/uv/) with Python 3.12 (`uv python install 3.12`)
- Node 20+

## First-time setup
```bash
cp .env.example .env
cd backend && uv sync && cd ..
cd frontend && npm install && npx playwright install chromium && cd ..
npm --prefix frontend/tools/openapi-gen ci
make seed-calendar
```
`frontend/tools/openapi-gen` is a separate, self-contained npm package (its own lockfile) that
generates `frontend/src/api/schema.ts` from the backend's OpenAPI schema. It lives outside
`frontend/` proper because `openapi-typescript`'s `typescript@^5.x` peer range conflicts with this
repo's `typescript@^7.0.2` — isolating it avoids that conflict entirely. `make api-types` (and
therefore `make check`) installs it automatically if missing, so this step is optional but saves
the first `make check` a redundant `npm ci`.

## Run locally
```bash
make dev-api   # terminal 1: API on http://localhost:8000
make dev-web   # terminal 2: app on http://localhost:5173
```

## Quality gate
```bash
make check     # ruff, mypy --strict, pytest (+coverage), typecheck, vitest, playwright
```

## Market data (M1a)

End-of-day data comes from official NSE files: Bhavcopy (prices), full bhavdata (delivery %),
`EQUITY_L.csv` (stock list), and NSE's corporate-action and holiday APIs.

```bash
make seed-demo                                # offline demo: 3 days for 4 stocks (used by e2e)
make backfill START=2016-09-16 END=2026-09-15 # real 10-year backfill (resumable; ~1 request/0.5 s)
make dev-worker                               # Celery worker
make dev-beat                                 # schedules (IST): calendar Mon 07:00, corporate actions 07:30,
                                              # instruments 08:00, EOD ingest 18:30 + retries to 23:00,
                                              # session purge 03:15
make api-types                                # regenerate frontend API types after backend schema changes
```

Every job run is recorded in `job_runs` and shown on **System status**. Rows that fail validation are kept in
`quarantined_rows` and never overwrite good data.
