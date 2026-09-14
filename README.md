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
make seed-calendar
```

## Run locally
```bash
make dev-api   # terminal 1: API on http://localhost:8000
make dev-web   # terminal 2: app on http://localhost:5173
```

## Quality gate
```bash
make check     # ruff, mypy --strict, pytest (+coverage), typecheck, vitest, playwright
```
