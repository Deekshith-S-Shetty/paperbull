# M0 review follow-ups (carry into M1/M2 plans)

Deferred from the M0 task reviews and final whole-branch review. None block M0; each should be scheduled explicitly.

## Before M1 work lands
- Pin the `timescale/timescaledb` image tag (currently `latest-pg16`) before the first hypertable migration.
- First hypertable migration must run `CREATE EXTENSION IF NOT EXISTS timescaledb` (today only the test fixture does).
- Request-ID regex in `api/middleware.py` uses `$`; switch to `\Z` when structured JSON logging lands.
- Expired sessions are never deleted in the API path (delete is rolled back with the 401). Add a cleanup job alongside `job_runs`.

## M1/M2 planning decisions
- **Muhurat / untimed special sessions:** `next_trading_day` returns the day but `session()` is `None`. Decide explicitly how EOD job gating, "15:20 IST on last trading day ≤ exit date", and DAY-order expiry treat such days (consider an `is_regular_session_day` query).
- **Unit-of-work convention for M2:** services flush, the outermost caller commits, `SELECT … FOR UPDATE` lives in the trading service.
- **App shell gaps vs spec §8.1:** global stock search, portfolio switcher, data-status badge, mobile bottom tab bar.
- **Frontend:** global 401 handler (drop to anonymous on expired session); start using TanStack Query; adopt openapi-typescript before the API grows; logout click should clear local auth state in a `finally`.

## Before any public/deployed mode
- Proxy-aware client IP for rate limiting (currently `request.client.host`).
- Signup rate limit and per-IP limit across emails (password spraying); `Retry-After` header on 429.
- Dockerfile: non-root user, pinned `uv` image, fuller `.dockerignore`.
- Playwright `reuseExistingServer` gated on `!process.env.CI`; E2E emails need a collision-proof suffix if workers > 1.

## Low-priority polish
- `apiFetch` returns `null as T` for 2xx non-JSON bodies.
- Redirect-after-login drops query string/hash; no `aria-busy` on submit; no automated redirect round-trip test.
- `logout` `delete_cookie` doesn't mirror `secure`/`samesite` attributes.
- `sync_database_url` silently no-ops for non-asyncpg URLs; TRUNCATE in test fixture doesn't quote identifiers; Alembic has no offline mode.
