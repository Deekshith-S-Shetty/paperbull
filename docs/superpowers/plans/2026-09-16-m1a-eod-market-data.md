# PaperBull M1a — End-of-Day Market Data Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Every NSE equity (listed or delisted over 10 years) with official daily OHLCV + delivery data, corporate-action-adjusted price history, scheduled idempotent background jobs that keep it current, and a UI to search any stock, view its chart, and see pipeline health.

**Architecture:** New `market_data` sub-packages (`nse` HTTP/URLs/parsers, `instruments`, `corporate_actions`, `candles`) own their tables and expose services; `platform/jobs` provides an idempotent job runner recorded in `job_runs`; Celery worker + Beat (Asia/Kolkata crontabs) call async job functions via `asyncio.run`. Daily candles live in a TimescaleDB hypertable. The frontend adds typed API clients generated from OpenAPI, TanStack Query data fetching, a global stock search, a stock page with TradingView Lightweight Charts, and the System status page.

**Tech Stack:** Python 3.12, FastAPI, SQLAlchemy 2 async, Alembic, TimescaleDB 2.30 (pg16), httpx + respx, Celery 5 (Redis broker); React 19, react-router 8, TanStack Query 5, lightweight-charts 5, openapi-typescript 7, Vitest, Playwright.

**Spec:** `docs/superpowers/specs/2026-09-14-paperbull-design.md` (§3 Market data layer, §5.1 survivorship note, §7 Data model, §8.1 screens, §9 error handling/testing, §10 M1). Follow-ups: `docs/superpowers/notes/2026-09-14-m0-review-followups.md`.

**Scope split:** M1 is delivered as **M1a (this plan: EOD data)** and **M1b (live prices: Upstox adapter + WebSocket, SourceRouter/circuit breakers, yfinance fallback, price streamer + 1-min candles, ReplaySource, market series — indices/VIX/FII-DII/PCR/global cues, surveillance flags, data-status badge, Upstox token banner)**. M1b's plan is written after M1a lands.

## Global Constraints

- Python `>=3.12,<3.13`; `uv`; `ruff` + `mypy --strict` must pass. Frontend TypeScript strict; `npm run typecheck` must pass.
- Free / open-source libraries only.
- Time: store UTC, display IST (`Asia/Kolkata`). All "now" comes from the injected `Clock`; never call `datetime.now()`/`date.today()` in domain or job code.
- Money and prices: `NUMERIC` / `Decimal`, never floats. API responses serialise `Decimal` as JSON strings; the frontend converts with `Number()` only for display/charting.
- Modules never query another module's tables directly (sub-packages inside `market_data` may join each other's tables).
- NSE regular session 09:15–15:30 IST Mon–Fri except exchange holidays; special sessions are explicit calendar rows.
- **EOD job gating (ruling for M0 follow-up):** jobs that depend on a trading day gate on `TradingCalendar.is_trading_day(day)`, which includes untimed special sessions such as Muhurat (NSE publishes a bhavcopy for them). Order/exit semantics for such days are decided in M2.
- Data sources (§3): daily candles primary = **NSE Bhavcopy**; instruments from NSE `EQUITY_L.csv` plus discovery from Bhavcopy rows (covers SME and delisted stocks); corporate actions and holidays from NSE JSON APIs. **ISIN is the stable instrument key.** Upstox/yfinance fallbacks are M1b.
- NSE access etiquette: browser-like `User-Agent` and `Referer: https://www.nseindia.com/` headers, ≥ 0.5 s between requests, every dated archive file cached on disk, 404 means "not published".
- Validation (§3.5): reject non-positive prices, high < low, open/close outside [low, high]; flag |close / prev_close − 1| > 20 %; failed rows go to `quarantined_rows`; good data is never overwritten by failed data.
- Jobs are idempotent, keyed by `(job_name, trading_date)` in `job_runs`; succeeded/skipped runs are never re-run; failed runs are retried by the next schedule tick.
- Security: every new data endpoint requires an authenticated session (`Depends(current_session)`); mutating endpoints require CSRF (`Depends(require_csrf)`).
- Error response shape: `{"error": {"code": str, "message": str, "request_id": str}}`. API prefix `/api/v1`.
- Structured JSON logs to stdout with `request_id` (API) or `job` (jobs) fields.
- `make check` passes; ≥ 90 % line coverage on `paperbull.market_data`.
- Commit messages end with:
  ```
  Co-Authored-By: Claude Opus 5 <noreply@anthropic.com>
  Claude-Session: https://claude.ai/code/session_01Akw4MgAtd8Q7iq58aWWMTy
  ```

## Verified NSE facts (checked 2026-09-16; fixtures below are real rows)

| Resource | URL | Notes |
|---|---|---|
| CM Bhavcopy (UDiFF) | `https://nsearchives.nseindia.com/content/cm/BhavCopy_NSE_CM_0_0_0_{YYYYMMDD}_F_0000.csv.zip` | Available from 2024-01-01; legacy CSV discontinued from 2024-07-08. Columns start `TradDt,BizDt,Sgmt,Src,FinInstrmTp,FinInstrmId,ISIN,TckrSymb,SctySrs,…,FinInstrmNm,OpnPric,HghPric,LwPric,ClsPric,LastPric,PrvsClsgPric,…,TtlTradgVol,TtlTrfVal,TtlNbOfTxsExctd,…` |
| CM Bhavcopy (legacy) | `https://nsearchives.nseindia.com/content/historical/EQUITIES/{YYYY}/{MON}/cm{DD}{MON}{YYYY}bhav.csv.zip` (MON = `JAN`…`DEC`) | Available back to at least 2016 and up to 2024-07-05. Columns `SYMBOL,SERIES,OPEN,HIGH,LOW,CLOSE,LAST,PREVCLOSE,TOTTRDQTY,TOTTRDVAL,TIMESTAMP,TOTALTRADES,ISIN,` (trailing comma) |
| Delivery (full bhavdata) | `https://nsearchives.nseindia.com/products/content/sec_bhavdata_full_{DDMMYYYY}.csv` | Headers/values padded with spaces; `DELIV_QTY`/`DELIV_PER` are `-` for T2T series; not available for some older dates (404 → no delivery data) |
| Equity master | `https://nsearchives.nseindia.com/content/equities/EQUITY_L.csv` | `SYMBOL,NAME OF COMPANY, SERIES, DATE OF LISTING, PAID UP VALUE, MARKET LOT, ISIN NUMBER, FACE VALUE` (main board only; SME appear via Bhavcopy) |
| Corporate actions | `https://www.nseindia.com/api/corporates-corporateActions?index=equities&from_date={DD-MM-YYYY}&to_date={DD-MM-YYYY}` | JSON list with `symbol, series, isin, faceVal, subject, exDate ("21-Aug-2026"), recDate, comp`; works without cookies; year-long ranges work (2016: 2,106 rows) |
| Holidays | `https://www.nseindia.com/api/holiday-master?type=trading` | JSON object; key `CM` → list of `{tradingDate: "15-Jan-2026", weekDay, description, …}`; includes weekend holidays |

Equity series kept: `EQ, BE, BZ, SM, ST` (T2T = `BE, BZ`; SME = `SM, ST`). Corporate-action subjects seen: `Bonus 2:1`, `Face Value Split (Sub-Division) - From Rs 10/- Per Share To Rs 2/- Per Share`, `Dividend - Rs 12 Per Share`, `Interim Dividend - Rs  3 Per Share`, `Annual General Meeting/ Final Dividend - Rs 7/- + Special Dividend -Rs 3/- Per Share`, `Final Dividend Rs 6/- Plus Special Dividend Rs 4/- Per Share`, and non-equity `Scheme Of Arrangement - Bonus Ncrps 4:1` (must NOT adjust prices).

## File Structure

```
paperbull/
├── docker-compose.yml                      # MODIFY: pin timescale tag; worker + beat services
├── Makefile                                # MODIFY: dev-worker, dev-beat, seed-demo, backfill, api-types(-check)
├── README.md                               # MODIFY: data pipeline section
├── .gitignore                              # MODIFY: backend/var/
├── backend/
│   ├── pyproject.toml                      # MODIFY: httpx, celery deps; respx dev dep
│   ├── scripts/export_openapi.py           # dump OpenAPI JSON for the frontend
│   ├── data/demo/                          # real NSE rows used by demo seed + tests
│   │   ├── EQUITY_L.csv
│   │   ├── BhavCopy_NSE_CM_0_0_0_20260909_F_0000.csv
│   │   ├── BhavCopy_NSE_CM_0_0_0_20260910_F_0000.csv
│   │   └── BhavCopy_NSE_CM_0_0_0_20260911_F_0000.csv
│   ├── alembic/versions/
│   │   ├── 0003_timescaledb.py
│   │   ├── 0004_job_runs.py
│   │   ├── 0005_instruments.py
│   │   ├── 0006_corporate_actions.py
│   │   └── 0007_candles_daily.py
│   ├── src/paperbull/
│   │   ├── config.py                       # MODIFY: log_level, cache_dir, nse_min_interval_seconds, celery_broker_url
│   │   ├── platform/logging.py             # JSON formatter + context vars
│   │   ├── platform/jobs/{__init__,models,runner}.py
│   │   ├── api/middleware.py               # MODIFY: fullmatch + request_id context var
│   │   ├── api/app.py                      # MODIFY: logging, new routers
│   │   ├── api/system_routes.py            # GET /system/status
│   │   ├── accounts/service.py             # MODIFY: purge_expired_sessions
│   │   ├── accounts/jobs.py                # scheduled session purge
│   │   ├── market_data/
│   │   │   ├── nse/{__init__,urls,http,parsers}.py
│   │   │   ├── calendar/sync.py            # holiday-master → calendar
│   │   │   ├── instruments/{__init__,models,service}.py
│   │   │   ├── corporate_actions/{__init__,models,parser,service}.py
│   │   │   ├── candles/{__init__,models,validation,ingest,queries}.py
│   │   │   ├── status.py                   # data freshness
│   │   │   ├── jobs.py                     # job functions (EOD, syncs, backfill day)
│   │   │   ├── backfill.py                 # CLI: 10-year backfill
│   │   │   ├── demo_seed.py                # CLI: offline demo data
│   │   │   └── routes.py                   # instruments + candles API
│   │   └── worker/{__init__,celery_app,runtime,tasks}.py
│   └── tests/
│       ├── conftest.py                     # MODIFY: pinned image, no manual extension
│       ├── fixtures/nse/{legacy_20190101.csv,sec_bhavdata_full_11092026.csv,corporate_actions.json,holiday_master.json}
│       ├── platform/{test_logging,test_job_runner,test_timescale}.py
│       ├── market_data/{test_nse_urls,test_nse_http,test_nse_parsers,test_instruments,
│       │                test_corporate_actions,test_candles_ingest,test_candle_queries,
│       │                test_calendar_sync,test_jobs,test_backfill_and_demo}.py
│       ├── accounts/test_session_purge.py
│       ├── worker/test_worker.py
│       └── api/{test_market_data_api,test_system_api}.py
└── frontend/
    ├── package.json                        # MODIFY: lightweight-charts, openapi-typescript, gen:api
    ├── playwright.config.ts                # MODIFY: demo seed before API start
    ├── e2e/market-data.spec.ts
    └── src/
        ├── App.tsx                         # MODIFY: stock + system routes
        ├── api/{client.ts (MODIFY), openapi.json, schema.ts, types.ts, marketData.ts}
        ├── auth/AuthContext.tsx            # MODIFY: 401 handler, logout finally
        ├── layout/AppShell.tsx             # MODIFY: header search
        ├── lib/{format.ts,ranges.ts,ranges.test.ts,useDebouncedValue.ts}
        ├── components/{StockSearch.tsx,StockSearch.test.tsx,PriceChart.tsx,PriceChart.test.tsx}
        ├── pages/{StockPage.tsx,StockPage.test.tsx,SystemStatusPage.tsx,SystemStatusPage.test.tsx}
        └── test/renderApp.tsx
```

---

### Task 1: Platform hardening — pinned TimescaleDB, extension migration, JSON logging, request-id context

**Files:**
- Modify: `docker-compose.yml`, `backend/tests/conftest.py`, `backend/src/paperbull/config.py`, `backend/src/paperbull/api/middleware.py`, `backend/src/paperbull/api/app.py`, `.gitignore`
- Create: `backend/alembic/versions/0003_timescaledb.py`, `backend/src/paperbull/platform/logging.py`, `backend/tests/platform/test_logging.py`, `backend/tests/platform/test_timescale.py`
- Test: `backend/tests/api/test_app.py` (add one test)

**Interfaces:**
- Consumes: `create_app`, `RequestIdMiddleware`, fixtures `pg_urls`, `db_session`, `api` (M0).
- Produces:
  - `paperbull.platform.logging`: `request_id_var: ContextVar[str | None]`, `job_var: ContextVar[str | None]`, `class JsonFormatter(logging.Formatter)`, `configure_logging(level: str) -> None`.
  - `Settings.log_level: str = "INFO"`, `Settings.cache_dir: Path` (default `<backend>/var/cache`), `Settings.nse_min_interval_seconds: float = 0.5`, `Settings.celery_broker_url: str = "redis://localhost:6379/1"`.
  - Alembic revision `0003` creates the `timescaledb` extension.

- [ ] **Step 1: Write failing tests**

`backend/tests/platform/test_logging.py`:
```python
import json
import logging

from paperbull.platform.logging import JsonFormatter, job_var, request_id_var


def _record(msg: str, **extra: object) -> logging.LogRecord:
    record = logging.LogRecord("paperbull.test", logging.INFO, __file__, 1, msg, None, None)
    for key, value in extra.items():
        setattr(record, key, value)
    return record


def test_formats_json_with_extras() -> None:
    record = _record("hello %s", rows=3)
    record.args = ("world",)
    payload = json.loads(JsonFormatter().format(record))
    assert payload["message"] == "hello world"
    assert payload["level"] == "INFO"
    assert payload["logger"] == "paperbull.test"
    assert payload["rows"] == 3
    assert payload["ts"].endswith("+00:00")


def test_includes_context_vars() -> None:
    rid = request_id_var.set("req-1")
    job = job_var.set("eod_ingest")
    try:
        payload = json.loads(JsonFormatter().format(_record("x")))
    finally:
        request_id_var.reset(rid)
        job_var.reset(job)
    assert payload["request_id"] == "req-1"
    assert payload["job"] == "eod_ingest"


def test_exception_info_is_serialised() -> None:
    try:
        raise ValueError("boom")
    except ValueError:
        import sys

        record = _record("failed")
        record.exc_info = sys.exc_info()
    payload = json.loads(JsonFormatter().format(record))
    assert "ValueError: boom" in payload["exc_info"]
```

`backend/tests/platform/test_timescale.py`:
```python
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


async def test_timescaledb_extension_created_by_migrations(db_session: AsyncSession) -> None:
    version = await db_session.scalar(
        text("SELECT extversion FROM pg_extension WHERE extname = 'timescaledb'")
    )
    assert version == "2.30.0"
```

Append to `backend/tests/api/test_app.py`:
```python
async def test_request_id_with_trailing_newline_is_replaced(api: ApiHarness) -> None:
    resp = await api.client.get("/api/v1/health", headers={"X-Request-ID": "abc123\n"})
    assert resp.headers["X-Request-ID"] != "abc123\n"
    assert len(resp.headers["X-Request-ID"]) == 32
```
(If httpx refuses to send a header containing `\n`, replace the value with `"abc 123"` and keep the assertions; note it in the report.)

- [ ] **Step 2: Run to verify failure**

Run: `cd backend && uv run pytest tests/platform/test_logging.py tests/platform/test_timescale.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'paperbull.platform.logging'`.

- [ ] **Step 3: Pin the TimescaleDB image and move extension creation into a migration**

In `docker-compose.yml` change `image: timescale/timescaledb:latest-pg16` to `image: timescale/timescaledb:2.30.0-pg16`.

In `backend/tests/conftest.py`: change the container image string to `"timescale/timescaledb:2.30.0-pg16"` and delete the block that creates the extension manually (the `engine = create_engine(urls.sync_url)` … `engine.dispose()` lines inside `pg_urls`), so migrations alone create it. Remove now-unused imports if ruff reports them.

`backend/alembic/versions/0003_timescaledb.py`:
```python
"""timescaledb extension

Revision ID: 0003
Revises: 0002
"""

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS timescaledb")


def downgrade() -> None:
    op.execute("DROP EXTENSION IF EXISTS timescaledb")
```

- [ ] **Step 4: Implement JSON logging**

`backend/src/paperbull/platform/logging.py`:
```python
import json
import logging
from contextvars import ContextVar
from datetime import UTC, datetime

request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)
job_var: ContextVar[str | None] = ContextVar("job", default=None)

_RESERVED = set(vars(logging.LogRecord("", 0, "", 0, "", None, None))) | {"message", "asctime"}


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, object] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if (request_id := request_id_var.get()) is not None:
            payload["request_id"] = request_id
        if (job := job_var.get()) is not None:
            payload["job"] = job
        for key, value in vars(record).items():
            if key not in _RESERVED and not key.startswith("_"):
                payload[key] = value
        if record.exc_info:
            payload["exc_info"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str)


def configure_logging(level: str) -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
```

- [ ] **Step 5: Settings, middleware, app wiring**

In `backend/src/paperbull/config.py` add below `_REPO_ROOT_ENV_FILE`:
```python
_BACKEND_ROOT = Path(__file__).resolve().parents[2]
```
and add these fields to `Settings` (after `login_window_seconds`):
```python
    log_level: str = "INFO"
    cache_dir: Path = _BACKEND_ROOT / "var" / "cache"
    nse_min_interval_seconds: float = 0.5
    celery_broker_url: str = "redis://localhost:6379/1"
```

Replace `backend/src/paperbull/api/middleware.py` with:
```python
import re
import uuid

from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import Response

from paperbull.platform.logging import request_id_var

REQUEST_ID_HEADER = "X-Request-ID"
_VALID_REQUEST_ID = re.compile(r"[A-Za-z0-9-]{1,64}")


class RequestIdMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        supplied = request.headers.get(REQUEST_ID_HEADER)
        valid = supplied is not None and _VALID_REQUEST_ID.fullmatch(supplied) is not None
        request_id = supplied if valid and supplied is not None else uuid.uuid4().hex
        request.state.request_id = request_id
        token = request_id_var.set(request_id)
        try:
            response = await call_next(request)
        finally:
            request_id_var.reset(token)
        response.headers[REQUEST_ID_HEADER] = request_id
        return response
```

In `backend/src/paperbull/api/app.py`, import `from paperbull.platform.logging import configure_logging` and, as the first statement after `settings = settings or get_settings()`, add:
```python
    if settings.env != "test":
        configure_logging(settings.log_level)
```

Append to repo-root `.gitignore`:
```
backend/var/
```

- [ ] **Step 6: Run tests**

Run: `cd backend && uv run pytest tests/platform tests/api -v`
Expected: all pass (new: 3 logging, 1 timescale, 1 request-id).

- [ ] **Step 7: Verify compose DB runs the pinned image**

Run: `cd .. && docker compose up -d --wait postgres redis && docker compose exec postgres psql -U paperbull -tc "select extversion from pg_extension where extname='timescaledb'" && cd backend && uv run alembic upgrade head`
Expected: `2.30.0`; alembic upgrades to `0003` without error.

- [ ] **Step 8: Full gate + commit**

Run: `make -C .. backend-check`
Expected: clean.

```bash
git add docker-compose.yml .gitignore backend/tests/conftest.py backend/alembic/versions/0003_timescaledb.py backend/src/paperbull/platform/logging.py backend/src/paperbull/config.py backend/src/paperbull/api/middleware.py backend/src/paperbull/api/app.py backend/tests/platform/test_logging.py backend/tests/platform/test_timescale.py backend/tests/api/test_app.py
git commit -m "feat(platform): pin timescaledb, json logging, request-id context"
```

---

### Task 2: Job runs table and idempotent job runner

**Files:**
- Create: `backend/src/paperbull/platform/jobs/__init__.py`, `backend/src/paperbull/platform/jobs/models.py`, `backend/src/paperbull/platform/jobs/runner.py`, `backend/alembic/versions/0004_job_runs.py`, `backend/tests/platform/test_job_runner.py`
- Modify: `backend/alembic/env.py` (register model)

**Interfaces:**
- Consumes: `Base`, `make_engine`, `make_sessionmaker` (M0); `Clock`, `FakeClock`; `job_var` (Task 1); fixtures `pg_urls`, `db_session`.
- Produces (`paperbull.platform.jobs.runner`):
  - `class JobStatus(StrEnum)`: `RUNNING="running"`, `SUCCEEDED="succeeded"`, `FAILED="failed"`, `SKIPPED="skipped"`.
  - `class SkipJob(Exception)` — raise inside a job to record `skipped` with the message as detail.
  - `@dataclass(frozen=True) class JobOutcome: job_name: str; trading_date: date; status: JobStatus; attempts: int; detail: str; ran: bool`
  - `JobFn = Callable[[AsyncSession], Awaitable[str]]` (returns a human-readable detail string)
  - `async def run_job(sessionmaker: async_sessionmaker[AsyncSession], clock: Clock, job_name: str, trading_date: date, fn: JobFn) -> JobOutcome` — never raises for job errors.
  - `async def latest_runs(session: AsyncSession) -> list[JobRun]` — newest run per job name.
  - `STALE_AFTER = timedelta(hours=2)`, `MAX_DETAIL = 2000`.
  - ORM `JobRun` (table `job_runs`): `id, job_name, trading_date, status, attempts, started_at, finished_at, detail`; unique `(job_name, trading_date)`.

- [ ] **Step 1: Write failing tests**

`backend/tests/platform/test_job_runner.py`:
```python
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from paperbull.platform.clock import FakeClock
from paperbull.platform.db import make_engine, make_sessionmaker
from paperbull.platform.jobs.models import JobRun
from paperbull.platform.jobs.runner import (
    MAX_DETAIL,
    JobStatus,
    SkipJob,
    latest_runs,
    run_job,
)
from paperbull.platform.logging import job_var
from tests.conftest import PgUrls

DAY = date(2026, 9, 15)


@pytest.fixture
async def sm(pg_urls: PgUrls, db_session: AsyncSession) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = make_engine(pg_urls.async_url)
    yield make_sessionmaker(engine)
    await engine.dispose()


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(datetime(2026, 9, 15, 13, 0, tzinfo=UTC))


async def _row(sm: async_sessionmaker[AsyncSession], name: str = "demo") -> JobRun:
    async with sm() as s:
        row = await s.scalar(select(JobRun).where(JobRun.job_name == name))
        assert row is not None
        return row


async def test_success_records_detail(sm: async_sessionmaker[AsyncSession], clock: FakeClock) -> None:
    seen_job: list[str | None] = []

    async def job(session: AsyncSession) -> str:
        seen_job.append(job_var.get())
        return "wrote 5"

    outcome = await run_job(sm, clock, "demo", DAY, job)
    assert outcome.status is JobStatus.SUCCEEDED and outcome.ran and outcome.attempts == 1
    assert seen_job == ["demo"]
    row = await _row(sm)
    assert row.status == "succeeded" and row.detail == "wrote 5"
    assert row.finished_at == clock.now()


async def test_succeeded_job_is_not_rerun(sm: async_sessionmaker[AsyncSession], clock: FakeClock) -> None:
    calls = 0

    async def job(session: AsyncSession) -> str:
        nonlocal calls
        calls += 1
        return "ok"

    await run_job(sm, clock, "demo", DAY, job)
    second = await run_job(sm, clock, "demo", DAY, job)
    assert calls == 1
    assert second.ran is False and second.status is JobStatus.SUCCEEDED


async def test_skip_is_terminal(sm: async_sessionmaker[AsyncSession], clock: FakeClock) -> None:
    async def job(session: AsyncSession) -> str:
        raise SkipJob("not a trading day")

    first = await run_job(sm, clock, "demo", DAY, job)
    second = await run_job(sm, clock, "demo", DAY, job)
    assert first.status is JobStatus.SKIPPED and first.detail == "not a trading day"
    assert second.ran is False


async def test_failure_is_recorded_then_retried(
    sm: async_sessionmaker[AsyncSession], clock: FakeClock
) -> None:
    attempts = 0

    async def flaky(session: AsyncSession) -> str:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("upstream down")
        return "recovered"

    failed = await run_job(sm, clock, "demo", DAY, flaky)
    assert failed.status is JobStatus.FAILED and failed.detail == "RuntimeError: upstream down"
    clock.advance(timedelta(minutes=30))
    ok = await run_job(sm, clock, "demo", DAY, flaky)
    assert ok.status is JobStatus.SUCCEEDED and ok.attempts == 2


async def test_failed_job_rolls_back_its_writes(
    sm: async_sessionmaker[AsyncSession], clock: FakeClock
) -> None:
    async def job(session: AsyncSession) -> str:
        session.add(JobRun(job_name="side-effect", trading_date=DAY, status="succeeded",
                           attempts=1, started_at=clock.now(), detail=""))
        await session.flush()
        raise RuntimeError("fail after write")

    await run_job(sm, clock, "demo", DAY, job)
    async with sm() as s:
        assert await s.scalar(select(JobRun).where(JobRun.job_name == "side-effect")) is None


async def test_running_job_not_stale_is_left_alone(
    sm: async_sessionmaker[AsyncSession], clock: FakeClock
) -> None:
    async with sm() as s:
        s.add(JobRun(job_name="demo", trading_date=DAY, status="running", attempts=1,
                     started_at=clock.now() - timedelta(minutes=10), detail=""))
        await s.commit()

    async def job(session: AsyncSession) -> str:
        raise AssertionError("must not run")

    outcome = await run_job(sm, clock, "demo", DAY, job)
    assert outcome.ran is False and outcome.status is JobStatus.RUNNING


async def test_stale_running_job_is_reclaimed(
    sm: async_sessionmaker[AsyncSession], clock: FakeClock
) -> None:
    async with sm() as s:
        s.add(JobRun(job_name="demo", trading_date=DAY, status="running", attempts=1,
                     started_at=clock.now() - timedelta(hours=3), detail=""))
        await s.commit()

    async def job(session: AsyncSession) -> str:
        return "reclaimed"

    outcome = await run_job(sm, clock, "demo", DAY, job)
    assert outcome.status is JobStatus.SUCCEEDED and outcome.attempts == 2


async def test_detail_is_truncated(sm: async_sessionmaker[AsyncSession], clock: FakeClock) -> None:
    async def job(session: AsyncSession) -> str:
        return "x" * (MAX_DETAIL + 50)

    await run_job(sm, clock, "demo", DAY, job)
    assert len((await _row(sm)).detail) == MAX_DETAIL


async def test_latest_runs_returns_newest_per_job(
    sm: async_sessionmaker[AsyncSession], clock: FakeClock
) -> None:
    async def job(session: AsyncSession) -> str:
        return "ok"

    await run_job(sm, clock, "a", date(2026, 9, 14), job)
    await run_job(sm, clock, "a", date(2026, 9, 15), job)
    await run_job(sm, clock, "b", date(2026, 9, 10), job)
    async with sm() as s:
        runs = await latest_runs(s)
    assert [(r.job_name, r.trading_date) for r in runs] == [
        ("a", date(2026, 9, 15)),
        ("b", date(2026, 9, 10)),
    ]
```

- [ ] **Step 2: Run to verify failure**

Run: `cd backend && uv run pytest tests/platform/test_job_runner.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'paperbull.platform.jobs'`.

- [ ] **Step 3: Implement model and migration**

`backend/src/paperbull/platform/jobs/__init__.py`: empty.

`backend/src/paperbull/platform/jobs/models.py`:
```python
from datetime import date, datetime

from sqlalchemy import BigInteger, Date, DateTime, Identity, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from paperbull.platform.db import Base


class JobRun(Base):
    __tablename__ = "job_runs"
    __table_args__ = (UniqueConstraint("job_name", "trading_date", name="uq_job_runs_job_date"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    job_name: Mapped[str] = mapped_column(String(64))
    trading_date: Mapped[date] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(16))
    attempts: Mapped[int] = mapped_column(Integer)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    detail: Mapped[str] = mapped_column(Text, default="", server_default="")
```

`backend/alembic/versions/0004_job_runs.py`:
```python
"""job runs

Revision ID: 0004
Revises: 0003
"""

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "job_runs",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("job_name", sa.String(64), nullable=False),
        sa.Column("trading_date", sa.Date(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("detail", sa.Text(), nullable=False, server_default=""),
        sa.UniqueConstraint("job_name", "trading_date", name="uq_job_runs_job_date"),
    )


def downgrade() -> None:
    op.drop_table("job_runs")
```

In `backend/alembic/env.py` add an import next to the other model imports:
```python
import paperbull.platform.jobs.models
```

- [ ] **Step 4: Implement the runner**

`backend/src/paperbull/platform/jobs/runner.py`:
```python
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, timedelta
from enum import StrEnum

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from paperbull.platform.clock import Clock
from paperbull.platform.jobs.models import JobRun
from paperbull.platform.logging import job_var

log = logging.getLogger("paperbull.jobs")

STALE_AFTER = timedelta(hours=2)
MAX_DETAIL = 2000


class JobStatus(StrEnum):
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    SKIPPED = "skipped"


_TERMINAL = {JobStatus.SUCCEEDED, JobStatus.SKIPPED}


class SkipJob(Exception):
    pass


@dataclass(frozen=True)
class JobOutcome:
    job_name: str
    trading_date: date
    status: JobStatus
    attempts: int
    detail: str
    ran: bool


JobFn = Callable[[AsyncSession], Awaitable[str]]


def _outcome(row: JobRun, *, ran: bool) -> JobOutcome:
    return JobOutcome(
        row.job_name, row.trading_date, JobStatus(row.status), row.attempts, row.detail, ran
    )


async def _claim(
    sm: async_sessionmaker[AsyncSession], clock: Clock, job_name: str, trading_date: date
) -> JobOutcome | None:
    now = clock.now()
    async with sm() as session, session.begin():
        await session.execute(
            insert(JobRun)
            .values(
                job_name=job_name,
                trading_date=trading_date,
                status=JobStatus.RUNNING,
                attempts=0,
                started_at=now,
                detail="",
            )
            .on_conflict_do_nothing(index_elements=["job_name", "trading_date"])
        )
        row = await session.scalar(
            select(JobRun)
            .where(JobRun.job_name == job_name, JobRun.trading_date == trading_date)
            .with_for_update()
        )
        assert row is not None
        status = JobStatus(row.status)
        if status in _TERMINAL:
            return _outcome(row, ran=False)
        if status is JobStatus.RUNNING and row.attempts > 0 and now - row.started_at < STALE_AFTER:
            return _outcome(row, ran=False)
        row.status = JobStatus.RUNNING
        row.attempts += 1
        row.started_at = now
        row.finished_at = None
        row.detail = ""
    return None


async def _finish(
    sm: async_sessionmaker[AsyncSession],
    clock: Clock,
    job_name: str,
    trading_date: date,
    status: JobStatus,
    detail: str,
) -> JobOutcome:
    async with sm() as session, session.begin():
        row = await session.scalar(
            select(JobRun)
            .where(JobRun.job_name == job_name, JobRun.trading_date == trading_date)
            .with_for_update()
        )
        assert row is not None
        row.status = status
        row.detail = detail[:MAX_DETAIL]
        row.finished_at = clock.now()
        return _outcome(row, ran=True)


async def run_job(
    sm: async_sessionmaker[AsyncSession],
    clock: Clock,
    job_name: str,
    trading_date: date,
    fn: JobFn,
) -> JobOutcome:
    token = job_var.set(job_name)
    try:
        claimed = await _claim(sm, clock, job_name, trading_date)
        if claimed is not None:
            return claimed
        async with sm() as session:
            try:
                detail = await fn(session)
                await session.commit()
                status = JobStatus.SUCCEEDED
            except SkipJob as exc:
                await session.rollback()
                detail, status = str(exc), JobStatus.SKIPPED
            except Exception as exc:
                await session.rollback()
                log.exception("job failed", extra={"trading_date": trading_date.isoformat()})
                detail, status = f"{type(exc).__name__}: {exc}", JobStatus.FAILED
        outcome = await _finish(sm, clock, job_name, trading_date, status, detail)
        log.info("job finished", extra={"status": outcome.status, "attempts": outcome.attempts})
        return outcome
    finally:
        job_var.reset(token)


async def latest_runs(session: AsyncSession) -> list[JobRun]:
    rows = await session.scalars(
        select(JobRun)
        .distinct(JobRun.job_name)
        .order_by(JobRun.job_name, JobRun.trading_date.desc(), JobRun.started_at.desc())
    )
    return list(rows)
```

- [ ] **Step 5: Run tests**

Run: `cd backend && uv run pytest tests/platform/test_job_runner.py -v && uv run mypy && uv run ruff check . && uv run ruff format --check .`
Expected: 9 passed; mypy/ruff clean.

- [ ] **Step 6: Commit**

```bash
git add backend/src/paperbull/platform/jobs backend/alembic/versions/0004_job_runs.py backend/alembic/env.py backend/tests/platform/test_job_runner.py
git commit -m "feat(platform): add job_runs table and idempotent job runner"
```

---

### Task 3: NSE URLs and polite HTTP client

**Files:**
- Modify: `backend/pyproject.toml` (add `httpx>=0.28` to dependencies, `respx>=0.23` to dev), `backend/uv.lock`
- Create: `backend/src/paperbull/market_data/nse/__init__.py`, `backend/src/paperbull/market_data/nse/urls.py`, `backend/src/paperbull/market_data/nse/http.py`, `backend/tests/market_data/test_nse_urls.py`, `backend/tests/market_data/test_nse_http.py`

**Interfaces:**
- Consumes: `Settings.cache_dir`, `Settings.nse_min_interval_seconds` (Task 1).
- Produces:
  - `paperbull.market_data.nse.urls`: `UDIFF_CUTOVER = date(2024, 7, 8)`, `bhavcopy_url(day: date) -> str`, `delivery_url(day: date) -> str`, `EQUITY_LIST_URL: str`, `HOLIDAY_MASTER_URL: str`, `corporate_actions_url(start: date, end: date) -> str`, `uses_udiff(day: date) -> bool`.
  - `paperbull.market_data.nse.http`: `class NotPublished(Exception)` (attr `url`), `class NseBlocked(Exception)`, `class NseHttp` async context manager: `NseHttp(cache_dir: Path, *, min_interval: float = 0.5, max_attempts: int = 3, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep, monotonic: Callable[[], float] = time.monotonic)`, methods `async get_bytes(url: str, *, cache: bool) -> bytes`, `async get_json(url: str) -> Any`.

- [ ] **Step 1: Add dependencies**

Run: `cd backend && uv add "httpx>=0.28" && uv add --dev "respx>=0.23"`
Expected: `pyproject.toml` and `uv.lock` updated.

- [ ] **Step 2: Write failing tests**

`backend/tests/market_data/test_nse_urls.py`:
```python
from datetime import date

from paperbull.market_data.nse.urls import (
    bhavcopy_url,
    corporate_actions_url,
    delivery_url,
    uses_udiff,
)


def test_udiff_url_from_cutover() -> None:
    assert uses_udiff(date(2024, 7, 8))
    assert bhavcopy_url(date(2026, 9, 11)) == (
        "https://nsearchives.nseindia.com/content/cm/BhavCopy_NSE_CM_0_0_0_20260911_F_0000.csv.zip"
    )


def test_legacy_url_before_cutover_uses_uppercase_month() -> None:
    assert not uses_udiff(date(2024, 7, 5))
    assert bhavcopy_url(date(2019, 1, 1)) == (
        "https://nsearchives.nseindia.com/content/historical/EQUITIES/2019/JAN/cm01JAN2019bhav.csv.zip"
    )
    assert bhavcopy_url(date(2016, 9, 15)).endswith("/2016/SEP/cm15SEP2016bhav.csv.zip")


def test_delivery_url() -> None:
    assert delivery_url(date(2026, 9, 11)) == (
        "https://nsearchives.nseindia.com/products/content/sec_bhavdata_full_11092026.csv"
    )


def test_corporate_actions_url() -> None:
    assert corporate_actions_url(date(2026, 8, 1), date(2026, 9, 15)) == (
        "https://www.nseindia.com/api/corporates-corporateActions"
        "?index=equities&from_date=01-08-2026&to_date=15-09-2026"
    )
```

`backend/tests/market_data/test_nse_http.py`:
```python
from pathlib import Path

import httpx
import pytest
import respx

from paperbull.market_data.nse.http import NotPublished, NseBlocked, NseHttp

URL = "https://nsearchives.nseindia.com/content/cm/file.csv.zip"


class FakeTime:
    def __init__(self) -> None:
        self.now = 100.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def make(tmp_path: Path, t: FakeTime, **kw: float) -> NseHttp:
    return NseHttp(tmp_path, sleep=t.sleep, monotonic=t.monotonic, **kw)  # type: ignore[arg-type]


@respx.mock
async def test_get_bytes_sends_browser_headers_and_caches(tmp_path: Path) -> None:
    route = respx.get(URL).mock(return_value=httpx.Response(200, content=b"data"))
    t = FakeTime()
    async with make(tmp_path, t) as http:
        assert await http.get_bytes(URL, cache=True) == b"data"
        assert await http.get_bytes(URL, cache=True) == b"data"
    assert route.call_count == 1
    sent = route.calls[0].request
    assert "Mozilla" in sent.headers["User-Agent"]
    assert sent.headers["Referer"] == "https://www.nseindia.com/"
    assert (tmp_path / "nse" / "file.csv.zip").read_bytes() == b"data"


@respx.mock
async def test_uncached_requests_always_hit_network(tmp_path: Path) -> None:
    route = respx.get(URL).mock(return_value=httpx.Response(200, content=b"x"))
    async with make(tmp_path, FakeTime()) as http:
        await http.get_bytes(URL, cache=False)
        await http.get_bytes(URL, cache=False)
    assert route.call_count == 2
    assert not (tmp_path / "nse" / "file.csv.zip").exists()


@respx.mock
async def test_404_raises_not_published(tmp_path: Path) -> None:
    respx.get(URL).mock(return_value=httpx.Response(404))
    async with make(tmp_path, FakeTime()) as http:
        with pytest.raises(NotPublished) as exc:
            await http.get_bytes(URL, cache=True)
    assert exc.value.url == URL


@respx.mock
async def test_403_raises_blocked(tmp_path: Path) -> None:
    respx.get(URL).mock(return_value=httpx.Response(403))
    async with make(tmp_path, FakeTime()) as http:
        with pytest.raises(NseBlocked):
            await http.get_bytes(URL, cache=False)


@respx.mock
async def test_retries_server_errors_with_backoff(tmp_path: Path) -> None:
    respx.get(URL).mock(
        side_effect=[httpx.Response(503), httpx.ConnectTimeout("t"), httpx.Response(200, content=b"ok")]
    )
    t = FakeTime()
    async with make(tmp_path, t, min_interval=0.0) as http:
        assert await http.get_bytes(URL, cache=False) == b"ok"
    assert [s for s in t.sleeps if s >= 1] == [1.0, 2.0]


@respx.mock
async def test_gives_up_after_max_attempts(tmp_path: Path) -> None:
    respx.get(URL).mock(return_value=httpx.Response(500))
    async with make(tmp_path, FakeTime(), min_interval=0.0) as http:
        with pytest.raises(httpx.HTTPStatusError):
            await http.get_bytes(URL, cache=False)


@respx.mock
async def test_enforces_min_interval_between_requests(tmp_path: Path) -> None:
    respx.get(URL).mock(return_value=httpx.Response(200, content=b"x"))
    t = FakeTime()
    async with make(tmp_path, t, min_interval=0.5) as http:
        await http.get_bytes(URL, cache=False)
        await http.get_bytes(URL, cache=False)
    assert t.sleeps == [0.5]


@respx.mock
async def test_get_json(tmp_path: Path) -> None:
    api = "https://www.nseindia.com/api/holiday-master?type=trading"
    respx.get(api).mock(return_value=httpx.Response(200, json={"CM": []}))
    async with make(tmp_path, FakeTime()) as http:
        assert await http.get_json(api) == {"CM": []}
```

- [ ] **Step 3: Run to verify failure**

Run: `cd backend && uv run pytest tests/market_data/test_nse_urls.py tests/market_data/test_nse_http.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'paperbull.market_data.nse'`.

- [ ] **Step 4: Implement URLs**

`backend/src/paperbull/market_data/nse/__init__.py`: empty.

`backend/src/paperbull/market_data/nse/urls.py`:
```python
from datetime import date

ARCHIVES = "https://nsearchives.nseindia.com"
WWW = "https://www.nseindia.com"
UDIFF_CUTOVER = date(2024, 7, 8)
_MONTHS = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")

EQUITY_LIST_URL = f"{ARCHIVES}/content/equities/EQUITY_L.csv"
HOLIDAY_MASTER_URL = f"{WWW}/api/holiday-master?type=trading"


def uses_udiff(day: date) -> bool:
    return day >= UDIFF_CUTOVER


def bhavcopy_url(day: date) -> str:
    if uses_udiff(day):
        return f"{ARCHIVES}/content/cm/BhavCopy_NSE_CM_0_0_0_{day:%Y%m%d}_F_0000.csv.zip"
    mon = _MONTHS[day.month - 1]
    return (
        f"{ARCHIVES}/content/historical/EQUITIES/{day.year}/{mon}/"
        f"cm{day.day:02d}{mon}{day.year}bhav.csv.zip"
    )


def delivery_url(day: date) -> str:
    return f"{ARCHIVES}/products/content/sec_bhavdata_full_{day:%d%m%Y}.csv"


def corporate_actions_url(start: date, end: date) -> str:
    return (
        f"{WWW}/api/corporates-corporateActions"
        f"?index=equities&from_date={start:%d-%m-%Y}&to_date={end:%d-%m-%Y}"
    )
```

- [ ] **Step 5: Implement the HTTP client**

`backend/src/paperbull/market_data/nse/http.py`:
```python
import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from types import TracebackType
from typing import Any, Self
from urllib.parse import urlparse

import httpx

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
    ),
    "Accept": "*/*",
    "Referer": "https://www.nseindia.com/",
}


class NotPublished(Exception):
    def __init__(self, url: str) -> None:
        super().__init__(f"not published: {url}")
        self.url = url


class NseBlocked(Exception):
    pass


class NseHttp:
    def __init__(
        self,
        cache_dir: Path,
        *,
        min_interval: float = 0.5,
        max_attempts: int = 3,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._cache = cache_dir / "nse"
        self._min_interval = min_interval
        self._max_attempts = max_attempts
        self._sleep = sleep
        self._monotonic = monotonic
        self._last_request: float | None = None
        self._client: httpx.AsyncClient | None = None

    async def __aenter__(self) -> Self:
        self._client = httpx.AsyncClient(headers=_HEADERS, timeout=30.0, follow_redirects=True)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if self._client is not None:
            await self._client.aclose()

    async def get_bytes(self, url: str, *, cache: bool) -> bytes:
        path = self._cache / Path(urlparse(url).path).name
        if cache and path.exists():
            return await asyncio.to_thread(path.read_bytes)
        body = (await self._request(url)).content
        if cache:
            await asyncio.to_thread(self._write, path, body)
        return body

    async def get_json(self, url: str) -> Any:
        response = await self._request(url)
        return json.loads(response.content)

    @staticmethod
    def _write(path: Path, body: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)

    async def _throttle(self) -> None:
        if self._last_request is not None:
            wait = self._min_interval - (self._monotonic() - self._last_request)
            if wait > 0:
                await self._sleep(wait)
        self._last_request = self._monotonic()

    async def _request(self, url: str) -> httpx.Response:
        assert self._client is not None, "use NseHttp as an async context manager"
        for attempt in range(1, self._max_attempts + 1):
            await self._throttle()
            try:
                response = await self._client.get(url)
            except httpx.TransportError:
                if attempt == self._max_attempts:
                    raise
            else:
                if response.status_code == 404:
                    raise NotPublished(url)
                if response.status_code == 403:
                    raise NseBlocked(f"NSE refused the request (403): {url}")
                if response.status_code < 500:
                    response.raise_for_status()
                    return response
                if attempt == self._max_attempts:
                    response.raise_for_status()
            await self._sleep(float(2 ** (attempt - 1)))
        raise AssertionError("unreachable")
```

- [ ] **Step 6: Run tests**

Run: `cd backend && uv run pytest tests/market_data/test_nse_urls.py tests/market_data/test_nse_http.py -v && uv run mypy && uv run ruff check . && uv run ruff format --check .`
Expected: 12 passed; mypy/ruff clean. (If mypy rejects the `# type: ignore[arg-type]` in the test helper as unused, remove it.)

- [ ] **Step 7: Smoke-test against real NSE (network)**

Run:
```bash
cd backend && uv run python -c "
import asyncio, pathlib
from datetime import date
from paperbull.market_data.nse.http import NseHttp
from paperbull.market_data.nse.urls import bhavcopy_url
async def main():
    async with NseHttp(pathlib.Path('var/cache')) as h:
        print(len(await h.get_bytes(bhavcopy_url(date(2026, 9, 11)), cache=True)))
asyncio.run(main())"
```
Expected: a byte count around 200000. (If the network is unavailable, record that in the report; unit tests are the gate.)

- [ ] **Step 8: Commit**

```bash
git add backend/pyproject.toml backend/uv.lock backend/src/paperbull/market_data/nse backend/tests/market_data/test_nse_urls.py backend/tests/market_data/test_nse_http.py
git commit -m "feat(market_data): add NSE archive URLs and polite cached http client"
```

---

### Task 4: NSE file parsers with real fixtures

**Files:**
- Create: `backend/data/demo/EQUITY_L.csv`, `backend/data/demo/BhavCopy_NSE_CM_0_0_0_20260909_F_0000.csv`, `backend/data/demo/BhavCopy_NSE_CM_0_0_0_20260910_F_0000.csv`, `backend/data/demo/BhavCopy_NSE_CM_0_0_0_20260911_F_0000.csv`, `backend/tests/fixtures/nse/legacy_20190101.csv`, `backend/tests/fixtures/nse/sec_bhavdata_full_11092026.csv`, `backend/src/paperbull/market_data/nse/parsers.py`, `backend/tests/market_data/test_nse_parsers.py`

**Interfaces:**
- Consumes: `uses_udiff` (Task 3).
- Produces (`paperbull.market_data.nse.parsers`):
  - `EQUITY_SERIES`, `T2T_SERIES`, `SME_SERIES`: `frozenset[str]`.
  - `class ParseError(ValueError)`.
  - `parse_nse_date(value: str) -> date` — accepts `2026-09-11`, `11-Sep-2026`, `01-JAN-2019`.
  - `@dataclass(frozen=True) class BhavRow: trade_date: date; isin: str; symbol: str; series: str; name: str | None; open: Decimal; high: Decimal; low: Decimal; close: Decimal; prev_close: Decimal; volume: int; turnover: Decimal; trades: int | None`
  - `@dataclass(frozen=True) class MalformedRow: raw: dict[str, str]; reason: str`
  - `@dataclass(frozen=True) class ParsedBhavcopy: rows: list[BhavRow]; malformed: list[MalformedRow]`
  - `@dataclass(frozen=True) class DeliveryRow: symbol: str; series: str; delivery_qty: int | None; delivery_pct: Decimal | None`
  - `@dataclass(frozen=True) class EquityListing: symbol: str; name: str; series: str; isin: str; listing_date: date | None; face_value: Decimal | None; market_lot: int | None`
  - `read_zip_csv(data: bytes) -> str`, `parse_udiff(text: str) -> ParsedBhavcopy`, `parse_legacy(text: str) -> ParsedBhavcopy`, `parse_bhavcopy(day: date, data: bytes) -> ParsedBhavcopy`, `parse_delivery(text: str) -> dict[tuple[str, str], DeliveryRow]`, `parse_equity_list(text: str) -> list[EquityListing]`, `dedupe_by_isin(rows: Sequence[BhavRow]) -> list[BhavRow]` (keeps one row per ISIN, preferring series EQ > BE > BZ > SM > ST).

- [ ] **Step 1: Add fixture files (real NSE rows, verbatim)**

`backend/data/demo/EQUITY_L.csv`:
```
SYMBOL,NAME OF COMPANY, SERIES, DATE OF LISTING, PAID UP VALUE, MARKET LOT, ISIN NUMBER, FACE VALUE
3IINFOLTD,3i Infotech Limited,BE,22-OCT-2021,10,1,INE748C01038,10
INFY,Infosys Limited,EQ,08-FEB-1995,5,1,INE009A01021,5
RELIANCE,Reliance Industries Limited,EQ,29-NOV-1995,10,1,INE002A01018,10
```

`backend/data/demo/BhavCopy_NSE_CM_0_0_0_20260909_F_0000.csv`:
```
TradDt,BizDt,Sgmt,Src,FinInstrmTp,FinInstrmId,ISIN,TckrSymb,SctySrs,XpryDt,FininstrmActlXpryDt,StrkPric,OptnTp,FinInstrmNm,OpnPric,HghPric,LwPric,ClsPric,LastPric,PrvsClsgPric,UndrlygPric,SttlmPric,OpnIntrst,ChngInOpnIntrst,TtlTradgVol,TtlTrfVal,TtlNbOfTxsExctd,SsnId,NewBrdLotQty,Rmks,Rsvd1,Rsvd2,Rsvd3,Rsvd4
2026-09-09,2026-09-09,CM,NSE,STK,19078,IN0020200104,SGBJUN28,GB,,,,,2.5%GOLDBONDS2028SR-III,14955.11,15222.00,14955.11,15143.33,15150.00,15070.00,,15143.33,,,120,1817718.30,17,F1,1,,,,,
2026-09-09,2026-09-09,CM,NSE,STK,6240,INE748C01038,3IINFOLTD,BE,,,,,3I INFOTECH LIMITED,22.32,22.58,22.10,22.50,22.49,22.32,,22.50,,,150908,3393068.65,405,F1,1,,,,,
2026-09-09,2026-09-09,CM,NSE,STK,757579,INE1GYP01013,AAKAAR,SM,,,,,AAKAAR MEDICAL TECHNO LTD,63.00,63.00,63.00,63.00,63.00,64.80,,63.00,,,3200,201600.00,2,F1,1600,,,,,
2026-09-09,2026-09-09,CM,NSE,STK,1594,INE009A01021,INFY,EQ,,,,,INFOSYS LIMITED,1059.00,1059.00,1026.50,1035.00,1035.00,1082.00,,1035.00,,,13530457,14048385874.80,248758,F1,1,,,,,
2026-09-09,2026-09-09,CM,NSE,STK,2885,INE002A01018,RELIANCE,EQ,,,,,RELIANCE INDUSTRIES LTD,1283.50,1294.70,1277.20,1279.00,1279.00,1294.90,,1279.02,,,12152819,15627965472.10,248577,F1,1,,,,,
```

`backend/data/demo/BhavCopy_NSE_CM_0_0_0_20260910_F_0000.csv`:
```
TradDt,BizDt,Sgmt,Src,FinInstrmTp,FinInstrmId,ISIN,TckrSymb,SctySrs,XpryDt,FininstrmActlXpryDt,StrkPric,OptnTp,FinInstrmNm,OpnPric,HghPric,LwPric,ClsPric,LastPric,PrvsClsgPric,UndrlygPric,SttlmPric,OpnIntrst,ChngInOpnIntrst,TtlTradgVol,TtlTrfVal,TtlNbOfTxsExctd,SsnId,NewBrdLotQty,Rmks,Rsvd1,Rsvd2,Rsvd3,Rsvd4
2026-09-10,2026-09-10,CM,NSE,STK,19078,IN0020200104,SGBJUN28,GB,,,,,2.5%GOLDBONDS2028SR-III,15150.00,15200.00,15125.00,15155.28,15165.00,15143.33,,15151.73,,,35,530766.24,11,F1,1,,,,,
2026-09-10,2026-09-10,CM,NSE,STK,6240,INE748C01038,3IINFOLTD,BE,,,,,3I INFOTECH LIMITED,22.44,22.55,22.36,22.40,22.40,22.50,,22.11,,,303343,6818790.46,477,F1,1,,,,,
2026-09-10,2026-09-10,CM,NSE,STK,757579,INE1GYP01013,AAKAAR,SM,,,,,AAKAAR MEDICAL TECHNO LTD,63.00,63.50,63.00,63.00,63.00,63.00,,63.00,,,8000,504800.00,3,F1,1600,,,,,
2026-09-10,2026-09-10,CM,NSE,STK,1594,INE009A01021,INFY,EQ,,,,,INFOSYS LIMITED,1039.60,1046.60,1027.30,1036.50,1036.50,1035.00,,1036.29,,,8998529,9314245718.70,132817,F1,1,,,,,
2026-09-10,2026-09-10,CM,NSE,STK,2885,INE002A01018,RELIANCE,EQ,,,,,RELIANCE INDUSTRIES LTD,1278.50,1285.30,1266.30,1274.00,1274.00,1279.00,,1274.11,,,9296079,11838269882.30,179169,F1,1,,,,,
```

`backend/data/demo/BhavCopy_NSE_CM_0_0_0_20260911_F_0000.csv`:
```
TradDt,BizDt,Sgmt,Src,FinInstrmTp,FinInstrmId,ISIN,TckrSymb,SctySrs,XpryDt,FininstrmActlXpryDt,StrkPric,OptnTp,FinInstrmNm,OpnPric,HghPric,LwPric,ClsPric,LastPric,PrvsClsgPric,UndrlygPric,SttlmPric,OpnIntrst,ChngInOpnIntrst,TtlTradgVol,TtlTrfVal,TtlNbOfTxsExctd,SsnId,NewBrdLotQty,Rmks,Rsvd1,Rsvd2,Rsvd3,Rsvd4
2026-09-11,2026-09-11,CM,NSE,STK,19078,IN0020200104,SGBJUN28,GB,,,,,2.5%GOLDBONDS2028SR-III,15044.98,15099.00,15030.00,15030.00,15030.00,15155.28,,15030.00,,,13,195642.96,8,F1,1,,,,,
2026-09-11,2026-09-11,CM,NSE,STK,6240,INE748C01038,3IINFOLTD,BE,,,,,3I INFOTECH LIMITED,22.37,22.97,21.78,22.85,22.90,22.40,,22.88,,,374143,8393408.01,762,F1,1,,,,,
2026-09-11,2026-09-11,CM,NSE,STK,757579,INE1GYP01013,AAKAAR,SM,,,,,AAKAAR MEDICAL TECHNO LTD,63.00,63.00,63.00,63.00,63.00,63.00,,63.00,,,3200,201600.00,2,F1,1600,,,,,
2026-09-11,2026-09-11,CM,NSE,STK,1594,INE009A01021,INFY,EQ,,,,,INFOSYS LIMITED,1032.00,1047.30,1029.70,1037.70,1037.70,1036.50,,1037.70,,,6168088,6412929953.10,145206,F1,1,,,,,
2026-09-11,2026-09-11,CM,NSE,STK,2885,INE002A01018,RELIANCE,EQ,,,,,RELIANCE INDUSTRIES LTD,1267.00,1267.40,1253.00,1257.50,1257.50,1274.00,,1257.51,,,8777736,11053501876.90,231742,F1,1,,,,,
```

`backend/tests/fixtures/nse/legacy_20190101.csv`:
```
SYMBOL,SERIES,OPEN,HIGH,LOW,CLOSE,LAST,PREVCLOSE,TOTTRDQTY,TOTTRDVAL,TIMESTAMP,TOTALTRADES,ISIN,
AGRITECH,BE,62.1,64.4,60.8,61.05,61,62.45,14916,914037.9,01-JAN-2019,145,INE449G01018,
BLUEDART,N3,10.9,10.9,10.9,10.9,10.9,10.22,3000,32700,01-JAN-2019,4,INE233B08103,
INFY,EQ,660.95,666.3,654.15,665.05,665.95,658.95,2943390,1944579422.55,01-JAN-2019,45422,INE009A01021,
RELIANCE,EQ,1125.25,1127.3,1110.1,1121,1120.5,1121.25,4455850,4986129073.4,01-JAN-2019,76742,INE002A01018,
```

`backend/tests/fixtures/nse/sec_bhavdata_full_11092026.csv`:
```
SYMBOL, SERIES, DATE1, PREV_CLOSE, OPEN_PRICE, HIGH_PRICE, LOW_PRICE, LAST_PRICE, CLOSE_PRICE, AVG_PRICE, TTL_TRD_QNTY, TURNOVER_LACS, NO_OF_TRADES, DELIV_QTY, DELIV_PER
3IINFOLTD, BE, 11-Sep-2026, 22.40, 22.37, 22.97, 21.78, 22.90, 22.85, 22.43, 374143, 83.93, 762, -, -
AAKAAR, SM, 11-Sep-2026, 63.00, 63.00, 63.00, 63.00, 63.00, 63.00, 63.00, 3200, 2.02, 2, 3200, 100.00
INFY, EQ, 11-Sep-2026, 1036.50, 1032.00, 1047.30, 1029.70, 1037.70, 1037.70, 1039.69, 6168088, 64129.30, 145206, 3109903, 56.59
RELIANCE, EQ, 11-Sep-2026, 1274.00, 1267.00, 1267.40, 1253.00, 1257.50, 1257.50, 1259.27, 8777736, 110535.02, 231742, 4061266, 54.50
```

- [ ] **Step 2: Write failing tests**

`backend/tests/market_data/test_nse_parsers.py`:
```python
import io
import zipfile
from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from paperbull.market_data.nse.parsers import (
    BhavRow,
    DeliveryRow,
    ParseError,
    dedupe_by_isin,
    parse_bhavcopy,
    parse_delivery,
    parse_equity_list,
    parse_legacy,
    parse_nse_date,
    parse_udiff,
    read_zip_csv,
)

BACKEND = Path(__file__).resolve().parents[2]
DEMO = BACKEND / "data" / "demo"
FIXTURES = BACKEND / "tests" / "fixtures" / "nse"
UDIFF_0911 = DEMO / "BhavCopy_NSE_CM_0_0_0_20260911_F_0000.csv"


def _zip(name: str, text: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(name, text)
    return buf.getvalue()


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("2026-09-11", date(2026, 9, 11)), ("11-Sep-2026", date(2026, 9, 11)), ("01-JAN-2019", date(2019, 1, 1))],
)
def test_parse_nse_date(raw: str, expected: date) -> None:
    assert parse_nse_date(f" {raw} ") == expected


def test_parse_nse_date_rejects_garbage() -> None:
    with pytest.raises(ParseError):
        parse_nse_date("Sept 11")


def test_udiff_keeps_equity_series_only() -> None:
    parsed = parse_udiff(UDIFF_0911.read_text())
    assert parsed.malformed == []
    assert sorted(r.symbol for r in parsed.rows) == ["3IINFOLTD", "AAKAAR", "INFY", "RELIANCE"]
    reliance = next(r for r in parsed.rows if r.symbol == "RELIANCE")
    assert reliance == BhavRow(
        trade_date=date(2026, 9, 11),
        isin="INE002A01018",
        symbol="RELIANCE",
        series="EQ",
        name="RELIANCE INDUSTRIES LTD",
        open=Decimal("1267.00"),
        high=Decimal("1267.40"),
        low=Decimal("1253.00"),
        close=Decimal("1257.50"),
        prev_close=Decimal("1274.00"),
        volume=8777736,
        turnover=Decimal("11053501876.90"),
        trades=231742,
    )


def test_legacy_format() -> None:
    parsed = parse_legacy((FIXTURES / "legacy_20190101.csv").read_text())
    assert sorted(r.symbol for r in parsed.rows) == ["AGRITECH", "INFY", "RELIANCE"]
    infy = next(r for r in parsed.rows if r.symbol == "INFY")
    assert infy.trade_date == date(2019, 1, 1)
    assert infy.close == Decimal("665.05") and infy.prev_close == Decimal("658.95")
    assert infy.volume == 2943390 and infy.trades == 45422 and infy.name is None


def test_malformed_numbers_are_reported_not_raised() -> None:
    text = UDIFF_0911.read_text().replace("1267.00,1267.40", "abc,1267.40")
    parsed = parse_udiff(text)
    assert [r.symbol for r in parsed.rows if r.symbol == "RELIANCE"] == []
    assert len(parsed.malformed) == 1
    assert parsed.malformed[0].raw["TckrSymb"] == "RELIANCE"
    assert "OpnPric" in parsed.malformed[0].reason


def test_parse_bhavcopy_picks_format_by_date() -> None:
    udiff = parse_bhavcopy(date(2026, 9, 11), _zip("a.csv", UDIFF_0911.read_text()))
    legacy = parse_bhavcopy(
        date(2019, 1, 1), _zip("cm01JAN2019bhav.csv", (FIXTURES / "legacy_20190101.csv").read_text())
    )
    assert len(udiff.rows) == 4 and len(legacy.rows) == 3


def test_read_zip_csv_requires_exactly_one_csv() -> None:
    with pytest.raises(ParseError):
        read_zip_csv(_zip("readme.txt", "x"))


def test_delivery_parses_dashes_as_missing() -> None:
    rows = parse_delivery((FIXTURES / "sec_bhavdata_full_11092026.csv").read_text())
    assert rows[("RELIANCE", "EQ")] == DeliveryRow("RELIANCE", "EQ", 4061266, Decimal("54.50"))
    assert rows[("3IINFOLTD", "BE")] == DeliveryRow("3IINFOLTD", "BE", None, None)
    assert len(rows) == 4


def test_equity_list() -> None:
    listings = parse_equity_list((DEMO / "EQUITY_L.csv").read_text())
    infy = next(item for item in listings if item.symbol == "INFY")
    assert infy.name == "Infosys Limited"
    assert infy.isin == "INE009A01021"
    assert infy.series == "EQ"
    assert infy.listing_date == date(1995, 2, 8)
    assert infy.face_value == Decimal("5") and infy.market_lot == 1
    assert len(listings) == 3


def test_dedupe_prefers_eq_series() -> None:
    base = parse_udiff(UDIFF_0911.read_text()).rows
    reliance = next(r for r in base if r.symbol == "RELIANCE")
    be_copy = replace(reliance, series="BE", close=Decimal("1"))
    result = dedupe_by_isin([be_copy, reliance])
    assert result == [reliance]
```

- [ ] **Step 3: Run to verify failure**

Run: `cd backend && uv run pytest tests/market_data/test_nse_parsers.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'paperbull.market_data.nse.parsers'`.

- [ ] **Step 4: Implement parsers**

`backend/src/paperbull/market_data/nse/parsers.py`:
```python
import csv
import io
import zipfile
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation

from paperbull.market_data.nse.urls import uses_udiff

EQUITY_SERIES = frozenset({"EQ", "BE", "BZ", "SM", "ST"})
T2T_SERIES = frozenset({"BE", "BZ"})
SME_SERIES = frozenset({"SM", "ST"})
_SERIES_RANK = {"EQ": 0, "BE": 1, "BZ": 2, "SM": 3, "ST": 4}
_MONTHS = {
    m: i + 1
    for i, m in enumerate(
        ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")
    )
}


class ParseError(ValueError):
    pass


@dataclass(frozen=True)
class BhavRow:
    trade_date: date
    isin: str
    symbol: str
    series: str
    name: str | None
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    prev_close: Decimal
    volume: int
    turnover: Decimal
    trades: int | None


@dataclass(frozen=True)
class MalformedRow:
    raw: dict[str, str]
    reason: str


@dataclass(frozen=True)
class ParsedBhavcopy:
    rows: list[BhavRow]
    malformed: list[MalformedRow]


@dataclass(frozen=True)
class DeliveryRow:
    symbol: str
    series: str
    delivery_qty: int | None
    delivery_pct: Decimal | None


@dataclass(frozen=True)
class EquityListing:
    symbol: str
    name: str
    series: str
    isin: str
    listing_date: date | None
    face_value: Decimal | None
    market_lot: int | None


def parse_nse_date(value: str) -> date:
    text = value.strip()
    try:
        if len(text) == 10 and text[4] == "-":
            return date.fromisoformat(text)
        day, mon, year = text.split("-")
        return date(int(year), _MONTHS[mon.upper()], int(day))
    except (ValueError, KeyError) as exc:
        raise ParseError(f"unrecognised NSE date: {value!r}") from exc


def _decimal(raw: dict[str, str], column: str) -> Decimal:
    try:
        return Decimal(raw[column])
    except (InvalidOperation, KeyError) as exc:
        raise ParseError(f"{column}: invalid number {raw.get(column)!r}") from exc


def _optional_int(value: str) -> int | None:
    return None if value in ("", "-") else int(Decimal(value))


def _optional_decimal(value: str) -> Decimal | None:
    return None if value in ("", "-") else Decimal(value)


def _records(text: str) -> Iterator[dict[str, str]]:
    reader = csv.reader(io.StringIO(text.lstrip("﻿")))
    header = [h.strip() for h in next(reader, [])]
    for values in reader:
        if not any(v.strip() for v in values):
            continue
        yield {h: v.strip() for h, v in zip(header, values, strict=False) if h}


def read_zip_csv(data: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        names = [n for n in archive.namelist() if n.lower().endswith(".csv")]
        if len(names) != 1:
            raise ParseError(f"expected exactly one CSV in archive, found {names}")
        return archive.read(names[0]).decode("utf-8-sig")


def _collect(
    records: Iterator[dict[str, str]], build: Callable[[dict[str, str]], BhavRow | None]
) -> ParsedBhavcopy:
    rows: list[BhavRow] = []
    malformed: list[MalformedRow] = []
    for raw in records:
        try:
            row = build(raw)
        except (ParseError, ValueError) as exc:
            malformed.append(MalformedRow(raw, str(exc)))
            continue
        if row is not None:
            rows.append(row)
    return ParsedBhavcopy(rows, malformed)


def _udiff_row(raw: dict[str, str]) -> BhavRow | None:
    if raw.get("FinInstrmTp") != "STK" or raw.get("SctySrs") not in EQUITY_SERIES:
        return None
    return BhavRow(
        trade_date=parse_nse_date(raw["TradDt"]),
        isin=raw["ISIN"],
        symbol=raw["TckrSymb"],
        series=raw["SctySrs"],
        name=raw.get("FinInstrmNm") or None,
        open=_decimal(raw, "OpnPric"),
        high=_decimal(raw, "HghPric"),
        low=_decimal(raw, "LwPric"),
        close=_decimal(raw, "ClsPric"),
        prev_close=_decimal(raw, "PrvsClsgPric"),
        volume=int(_decimal(raw, "TtlTradgVol")),
        turnover=_decimal(raw, "TtlTrfVal"),
        trades=_optional_int(raw.get("TtlNbOfTxsExctd", "")),
    )


def _legacy_row(raw: dict[str, str]) -> BhavRow | None:
    if raw.get("SERIES") not in EQUITY_SERIES:
        return None
    return BhavRow(
        trade_date=parse_nse_date(raw["TIMESTAMP"]),
        isin=raw["ISIN"],
        symbol=raw["SYMBOL"],
        series=raw["SERIES"],
        name=None,
        open=_decimal(raw, "OPEN"),
        high=_decimal(raw, "HIGH"),
        low=_decimal(raw, "LOW"),
        close=_decimal(raw, "CLOSE"),
        prev_close=_decimal(raw, "PREVCLOSE"),
        volume=int(_decimal(raw, "TOTTRDQTY")),
        turnover=_decimal(raw, "TOTTRDVAL"),
        trades=_optional_int(raw.get("TOTALTRADES", "")),
    )


def parse_udiff(text: str) -> ParsedBhavcopy:
    return _collect(_records(text), _udiff_row)


def parse_legacy(text: str) -> ParsedBhavcopy:
    return _collect(_records(text), _legacy_row)


def parse_bhavcopy(day: date, data: bytes) -> ParsedBhavcopy:
    text = read_zip_csv(data)
    return parse_udiff(text) if uses_udiff(day) else parse_legacy(text)


def parse_delivery(text: str) -> dict[tuple[str, str], DeliveryRow]:
    result: dict[tuple[str, str], DeliveryRow] = {}
    for raw in _records(text):
        series = raw.get("SERIES", "")
        if series not in EQUITY_SERIES:
            continue
        symbol = raw["SYMBOL"]
        result[(symbol, series)] = DeliveryRow(
            symbol,
            series,
            _optional_int(raw.get("DELIV_QTY", "")),
            _optional_decimal(raw.get("DELIV_PER", "")),
        )
    return result


def parse_equity_list(text: str) -> list[EquityListing]:
    listings: list[EquityListing] = []
    for raw in _records(text):
        listing_raw = raw.get("DATE OF LISTING", "")
        listings.append(
            EquityListing(
                symbol=raw["SYMBOL"],
                name=raw["NAME OF COMPANY"],
                series=raw["SERIES"],
                isin=raw["ISIN NUMBER"],
                listing_date=parse_nse_date(listing_raw) if listing_raw else None,
                face_value=_optional_decimal(raw.get("FACE VALUE", "")),
                market_lot=_optional_int(raw.get("MARKET LOT", "")),
            )
        )
    return listings


def dedupe_by_isin(rows: Sequence[BhavRow]) -> list[BhavRow]:
    best: dict[str, BhavRow] = {}
    for row in rows:
        current = best.get(row.isin)
        if current is None or _SERIES_RANK[row.series] < _SERIES_RANK[current.series]:
            best[row.isin] = row
    return list(best.values())
```

(Add `Callable` to the `from collections.abc import ...` line.)

- [ ] **Step 5: Run tests**

Run: `cd backend && uv run pytest tests/market_data/test_nse_parsers.py -v && uv run mypy && uv run ruff check . && uv run ruff format --check .`
Expected: 12 passed (incl. parametrised); mypy/ruff clean.

- [ ] **Step 6: Commit**

```bash
git add backend/data/demo backend/tests/fixtures/nse backend/src/paperbull/market_data/nse/parsers.py backend/tests/market_data/test_nse_parsers.py
git commit -m "feat(market_data): parse NSE bhavcopy (UDiFF + legacy), delivery and equity list"
```

---

### Task 5: Instruments table and service

**Files:**
- Create: `backend/src/paperbull/market_data/instruments/__init__.py`, `backend/src/paperbull/market_data/instruments/models.py`, `backend/src/paperbull/market_data/instruments/service.py`, `backend/alembic/versions/0005_instruments.py`, `backend/tests/market_data/test_instruments.py`
- Modify: `backend/alembic/env.py`

**Interfaces:**
- Consumes: `Base`; `Clock`, `FakeClock`; `BhavRow`, `EquityListing`, `parse_udiff`, `parse_equity_list`, `T2T_SERIES`, `SME_SERIES` (Task 4); fixture `db_session`.
- Produces:
  - ORM `Instrument` (table `instruments`): `id: int`, `isin: str` (unique), `symbol: str`, `name: str`, `series: str`, `listing_date: date | None`, `face_value: Decimal | None`, `market_lot: int | None`, `in_equity_master: bool`, `symbol_as_of: date`, `last_traded_on: date | None`, `created_at`, `updated_at`; properties `is_t2t: bool`, `is_sme: bool`.
  - ORM `InstrumentSymbolChange` (table `instrument_symbol_changes`): `id, instrument_id, old_symbol, new_symbol, changed_on: date`.
  - `@dataclass(frozen=True) class MasterSyncResult: created: int; updated: int; symbol_changes: int; removed_from_master: int`
  - `InstrumentsService(session: AsyncSession, clock: Clock)` with:
    - `async sync_equity_master(listings: Sequence[EquityListing], as_of: date) -> MasterSyncResult`
    - `async ensure_from_bhavcopy(rows: Sequence[BhavRow], day: date) -> tuple[dict[str, int], int]` (ISIN → id, number created)
    - `async mark_traded(instrument_ids: Collection[int], day: date) -> None` (only moves `last_traded_on` forward)
    - `async get(instrument_id: int) -> Instrument | None`
    - `async by_isins(isins: Collection[str]) -> dict[str, Instrument]`
    - `async search(query: str, limit: int) -> list[Instrument]`
    - `async count() -> int`
  - Rule: symbol/series from Bhavcopy only overwrite when `day > symbol_as_of` (so backfilling old dates never reverts a renamed symbol); names from Bhavcopy are only used on creation.

- [ ] **Step 1: Write failing tests**

`backend/tests/market_data/test_instruments.py`:
```python
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.instruments.models import Instrument, InstrumentSymbolChange
from paperbull.market_data.instruments.service import InstrumentsService
from paperbull.market_data.nse.parsers import BhavRow, EquityListing, parse_equity_list, parse_udiff
from paperbull.platform.clock import FakeClock

DEMO = Path(__file__).resolve().parents[2] / "data" / "demo"
TODAY = date(2026, 9, 15)


@pytest.fixture
def svc(db_session: AsyncSession) -> InstrumentsService:
    return InstrumentsService(db_session, FakeClock(datetime(2026, 9, 15, 3, 0, tzinfo=UTC)))


def listings() -> list[EquityListing]:
    return parse_equity_list((DEMO / "EQUITY_L.csv").read_text())


def udiff_rows(day: str) -> list[BhavRow]:
    return parse_udiff((DEMO / f"BhavCopy_NSE_CM_0_0_0_{day}_F_0000.csv").read_text()).rows


async def test_master_sync_creates_then_is_stable(svc: InstrumentsService, db_session: AsyncSession) -> None:
    first = await svc.sync_equity_master(listings(), TODAY)
    await db_session.commit()
    assert (first.created, first.updated, first.symbol_changes) == (3, 0, 0)
    second = await svc.sync_equity_master(listings(), TODAY)
    assert (second.created, second.updated) == (0, 0)
    infy = (await svc.by_isins(["INE009A01021"]))["INE009A01021"]
    assert infy.name == "Infosys Limited" and infy.in_equity_master and not infy.is_t2t


async def test_master_sync_records_symbol_change_and_removal(
    svc: InstrumentsService, db_session: AsyncSession
) -> None:
    await svc.sync_equity_master(listings(), TODAY)
    renamed = [replace(item, symbol="INFOSYS") if item.symbol == "INFY" else item for item in listings()]
    result = await svc.sync_equity_master([x for x in renamed if x.symbol != "3IINFOLTD"], date(2026, 9, 16))
    await db_session.commit()
    assert result.symbol_changes == 1 and result.removed_from_master == 1
    change = await db_session.scalar(select(InstrumentSymbolChange))
    assert change is not None and (change.old_symbol, change.new_symbol) == ("INFY", "INFOSYS")
    three_i = (await svc.by_isins(["INE748C01038"]))["INE748C01038"]
    assert three_i.in_equity_master is False and three_i.is_t2t


async def test_bhavcopy_discovers_sme_instrument(svc: InstrumentsService, db_session: AsyncSession) -> None:
    ids, created = await svc.ensure_from_bhavcopy(udiff_rows("20260911"), date(2026, 9, 11))
    await db_session.commit()
    assert created == 4 and set(ids) == {"INE748C01038", "INE1GYP01013", "INE009A01021", "INE002A01018"}
    aakaar = await svc.get(ids["INE1GYP01013"])
    assert aakaar is not None and aakaar.is_sme and aakaar.name == "AAKAAR MEDICAL TECHNO LTD"


async def test_old_bhavcopy_never_reverts_symbol(svc: InstrumentsService, db_session: AsyncSession) -> None:
    await svc.sync_equity_master(listings(), TODAY)
    old = [replace(r, symbol="OLDINFY") if r.symbol == "INFY" else r for r in udiff_rows("20260911")]
    await svc.ensure_from_bhavcopy(old, date(2026, 9, 11))
    infy = (await svc.by_isins(["INE009A01021"]))["INE009A01021"]
    assert infy.symbol == "INFY" and infy.name == "Infosys Limited"


async def test_newer_bhavcopy_updates_series(svc: InstrumentsService, db_session: AsyncSession) -> None:
    await svc.sync_equity_master(listings(), date(2026, 9, 10))
    newer = [replace(r, series="BE") if r.symbol == "INFY" else r for r in udiff_rows("20260911")]
    await svc.ensure_from_bhavcopy(newer, date(2026, 9, 11))
    infy = (await svc.by_isins(["INE009A01021"]))["INE009A01021"]
    assert infy.series == "BE" and infy.is_t2t


async def test_mark_traded_only_moves_forward(svc: InstrumentsService, db_session: AsyncSession) -> None:
    ids, _ = await svc.ensure_from_bhavcopy(udiff_rows("20260911"), date(2026, 9, 11))
    reliance = ids["INE002A01018"]
    await svc.mark_traded([reliance], date(2026, 9, 11))
    await svc.mark_traded([reliance], date(2026, 9, 9))
    await db_session.commit()
    inst = await svc.get(reliance)
    assert inst is not None
    await db_session.refresh(inst)
    assert inst.last_traded_on == date(2026, 9, 11)


async def test_search_ranks_exact_then_prefix_then_name(
    svc: InstrumentsService, db_session: AsyncSession
) -> None:
    await svc.sync_equity_master(listings(), TODAY)
    await svc.ensure_from_bhavcopy(udiff_rows("20260911"), date(2026, 9, 11))
    await db_session.commit()
    assert [i.symbol for i in await svc.search("infy", 10)] == ["INFY"]
    assert [i.symbol for i in await svc.search("rel", 10)] == ["RELIANCE"]
    assert [i.symbol for i in await svc.search("limited", 10)] == ["3IINFOLTD", "INFY", "RELIANCE"]
    assert await svc.search("%", 10) == []
    assert await svc.count() == 4


def test_instrument_flags() -> None:
    assert Instrument(series="BZ").is_t2t and Instrument(series="ST").is_sme
```

- [ ] **Step 2: Run to verify failure**

Run: `cd backend && uv run pytest tests/market_data/test_instruments.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'paperbull.market_data.instruments'`.

- [ ] **Step 3: Implement models and migration**

`backend/src/paperbull/market_data/instruments/__init__.py`: empty.

`backend/src/paperbull/market_data/instruments/models.py`:
```python
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Identity,
    Integer,
    Numeric,
    String,
    Text,
    false,
)
from sqlalchemy.orm import Mapped, mapped_column

from paperbull.market_data.nse.parsers import SME_SERIES, T2T_SERIES
from paperbull.platform.db import Base


class Instrument(Base):
    __tablename__ = "instruments"

    id: Mapped[int] = mapped_column(Integer, Identity(), primary_key=True)
    isin: Mapped[str] = mapped_column(String(12), unique=True)
    symbol: Mapped[str] = mapped_column(String(32), index=True)
    name: Mapped[str] = mapped_column(Text)
    series: Mapped[str] = mapped_column(String(4))
    listing_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    face_value: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)
    market_lot: Mapped[int | None] = mapped_column(Integer, nullable=True)
    in_equity_master: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    symbol_as_of: Mapped[date] = mapped_column(Date)
    last_traded_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    @property
    def is_t2t(self) -> bool:
        return self.series in T2T_SERIES

    @property
    def is_sme(self) -> bool:
        return self.series in SME_SERIES


class InstrumentSymbolChange(Base):
    __tablename__ = "instrument_symbol_changes"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    instrument_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("instruments.id", ondelete="CASCADE"), index=True
    )
    old_symbol: Mapped[str] = mapped_column(String(32))
    new_symbol: Mapped[str] = mapped_column(String(32))
    changed_on: Mapped[date] = mapped_column(Date)
```

`backend/alembic/versions/0005_instruments.py`:
```python
"""instruments

Revision ID: 0005
Revises: 0004
"""

import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "instruments",
        sa.Column("id", sa.Integer(), sa.Identity(), primary_key=True),
        sa.Column("isin", sa.String(12), nullable=False, unique=True),
        sa.Column("symbol", sa.String(32), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("series", sa.String(4), nullable=False),
        sa.Column("listing_date", sa.Date(), nullable=True),
        sa.Column("face_value", sa.Numeric(12, 2), nullable=True),
        sa.Column("market_lot", sa.Integer(), nullable=True),
        sa.Column("in_equity_master", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("symbol_as_of", sa.Date(), nullable=False),
        sa.Column("last_traded_on", sa.Date(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_instruments_symbol", "instruments", ["symbol"])
    op.create_table(
        "instrument_symbol_changes",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column(
            "instrument_id",
            sa.Integer(),
            sa.ForeignKey("instruments.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("old_symbol", sa.String(32), nullable=False),
        sa.Column("new_symbol", sa.String(32), nullable=False),
        sa.Column("changed_on", sa.Date(), nullable=False),
    )
    op.create_index(
        "ix_instrument_symbol_changes_instrument_id", "instrument_symbol_changes", ["instrument_id"]
    )


def downgrade() -> None:
    op.drop_table("instrument_symbol_changes")
    op.drop_table("instruments")
```

In `backend/alembic/env.py` add `import paperbull.market_data.instruments.models`.

- [ ] **Step 4: Implement the service**

`backend/src/paperbull/market_data/instruments/service.py`:
```python
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any, cast

from sqlalchemy import func, or_, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.instruments.models import Instrument, InstrumentSymbolChange
from paperbull.market_data.nse.parsers import BhavRow, EquityListing
from paperbull.platform.clock import Clock


@dataclass(frozen=True)
class MasterSyncResult:
    created: int
    updated: int
    symbol_changes: int
    removed_from_master: int


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class InstrumentsService:
    def __init__(self, session: AsyncSession, clock: Clock) -> None:
        self._db = session
        self._clock = clock

    async def by_isins(self, isins: Collection[str]) -> dict[str, Instrument]:
        if not isins:
            return {}
        rows = await self._db.scalars(select(Instrument).where(Instrument.isin.in_(list(isins))))
        return {row.isin: row for row in rows}

    async def get(self, instrument_id: int) -> Instrument | None:
        return await self._db.get(Instrument, instrument_id)

    async def count(self) -> int:
        return int(await self._db.scalar(select(func.count()).select_from(Instrument)) or 0)

    def _rename(self, inst: Instrument, symbol: str, day: date) -> bool:
        if inst.symbol == symbol:
            return False
        self._db.add(
            InstrumentSymbolChange(
                instrument_id=inst.id, old_symbol=inst.symbol, new_symbol=symbol, changed_on=day
            )
        )
        inst.symbol = symbol
        return True

    async def sync_equity_master(
        self, listings: Sequence[EquityListing], as_of: date
    ) -> MasterSyncResult:
        now = self._clock.now()
        existing = await self.by_isins([item.isin for item in listings])
        created = updated = changes = 0
        for item in listings:
            inst = existing.get(item.isin)
            if inst is None:
                self._db.add(
                    Instrument(
                        isin=item.isin, symbol=item.symbol, name=item.name, series=item.series,
                        listing_date=item.listing_date, face_value=item.face_value,
                        market_lot=item.market_lot, in_equity_master=True, symbol_as_of=as_of,
                        created_at=now, updated_at=now,
                    )
                )
                created += 1
                continue
            changed = self._rename(inst, item.symbol, as_of)
            changes += int(changed)
            fields = {
                "name": item.name, "series": item.series, "listing_date": item.listing_date,
                "face_value": item.face_value, "market_lot": item.market_lot,
                "in_equity_master": True,
            }
            for key, value in fields.items():
                if getattr(inst, key) != value:
                    setattr(inst, key, value)
                    changed = True
            if as_of > inst.symbol_as_of:
                inst.symbol_as_of = as_of
            if changed:
                inst.updated_at = now
                updated += 1
        await self._db.flush()
        master_isins = [item.isin for item in listings]
        removed = cast(
            "CursorResult[Any]",
            await self._db.execute(
                update(Instrument)
                .where(Instrument.in_equity_master.is_(True), Instrument.isin.not_in(master_isins))
                .values(in_equity_master=False, updated_at=now)
            ),
        )
        return MasterSyncResult(created, updated, changes, removed.rowcount or 0)

    async def ensure_from_bhavcopy(
        self, rows: Sequence[BhavRow], day: date
    ) -> tuple[dict[str, int], int]:
        now = self._clock.now()
        existing = await self.by_isins([row.isin for row in rows])
        created = 0
        for row in rows:
            inst = existing.get(row.isin)
            if inst is None:
                inst = Instrument(
                    isin=row.isin, symbol=row.symbol, name=row.name or row.symbol,
                    series=row.series, in_equity_master=False, symbol_as_of=day,
                    created_at=now, updated_at=now,
                )
                self._db.add(inst)
                existing[row.isin] = inst
                created += 1
            elif day > inst.symbol_as_of:
                self._rename(inst, row.symbol, day)
                inst.series = row.series
                inst.symbol_as_of = day
                inst.updated_at = now
        await self._db.flush()
        return {isin: inst.id for isin, inst in existing.items()}, created

    async def mark_traded(self, instrument_ids: Collection[int], day: date) -> None:
        if not instrument_ids:
            return
        await self._db.execute(
            update(Instrument)
            .where(
                Instrument.id.in_(list(instrument_ids)),
                or_(Instrument.last_traded_on.is_(None), Instrument.last_traded_on < day),
            )
            .values(last_traded_on=day)
        )

    async def search(self, query: str, limit: int) -> list[Instrument]:
        text = query.strip()
        if not text:
            return []
        pattern = _escape_like(text)
        prefix = Instrument.symbol.ilike(f"{pattern}%", escape="\\")
        rows = await self._db.scalars(
            select(Instrument)
            .where(or_(prefix, Instrument.name.ilike(f"%{pattern}%", escape="\\")))
            .order_by(
                (func.upper(Instrument.symbol) == text.upper()).desc(),
                prefix.desc(),
                Instrument.symbol,
            )
            .limit(limit)
        )
        return list(rows)
```

- [ ] **Step 5: Run tests**

Run: `cd backend && uv run pytest tests/market_data/test_instruments.py -v && uv run mypy && uv run ruff check . && uv run ruff format --check .`
Expected: 8 passed; mypy/ruff clean.

- [ ] **Step 6: Commit**

```bash
git add backend/src/paperbull/market_data/instruments backend/alembic backend/tests/market_data/test_instruments.py
git commit -m "feat(market_data): add instruments keyed by ISIN with master sync and discovery"
```

---

### Task 6: Corporate actions — subject parser, storage, NSE upsert

**Files:**
- Create: `backend/tests/fixtures/nse/corporate_actions.json`, `backend/src/paperbull/market_data/corporate_actions/__init__.py`, `backend/src/paperbull/market_data/corporate_actions/models.py`, `backend/src/paperbull/market_data/corporate_actions/parser.py`, `backend/src/paperbull/market_data/corporate_actions/service.py`, `backend/alembic/versions/0006_corporate_actions.py`, `backend/tests/market_data/test_corporate_actions.py`
- Modify: `backend/alembic/env.py`

**Interfaces:**
- Consumes: `Base`; `Clock`; `parse_nse_date`, `ParseError` (Task 4); `InstrumentsService.by_isins`, `Instrument` (Task 5); fixture `db_session`.
- Produces:
  - `class ActionKind(StrEnum)`: `SPLIT="split"`, `BONUS="bonus"`, `DIVIDEND="dividend"`, `OTHER="other"`.
  - `@dataclass(frozen=True) class ParsedAction: kind: ActionKind; price_factor: Decimal | None; dividend_amount: Decimal | None` — `price_factor` multiplies prices dated before the ex-date (1:1 bonus → `0.5`; split ₹10→₹2 → `0.2`).
  - `parse_subject(subject: str) -> ParsedAction`.
  - ORM `CorporateAction` (table `corporate_actions`): `id, instrument_id: int | None, isin, symbol, ex_date: date, record_date: date | None, kind: str, price_factor: Decimal | None, dividend_amount: Decimal | None, subject: str, created_at`; unique `(isin, ex_date, subject)`.
  - `CorporateActionsService(session: AsyncSession, clock: Clock)`: `async upsert_from_nse(records: Sequence[Mapping[str, Any]]) -> int`, `async link_instruments() -> int`, `async price_factors(instrument_id: int) -> list[tuple[date, Decimal]]` (split/bonus only, ascending ex_date).

- [ ] **Step 1: Add the fixture (real NSE records)**

`backend/tests/fixtures/nse/corporate_actions.json`:
```json
[
  {"symbol": "GOODLUCK", "series": "EQ", "isin": "INE127I01024", "faceVal": "2", "subject": "Bonus 2:1", "exDate": "21-Aug-2026", "recDate": "21-Aug-2026", "comp": "Goodluck India Limited"},
  {"symbol": "TCC", "series": "EQ", "isin": "INE887D01016", "faceVal": "2", "subject": "Face Value Split (Sub-Division) - From Rs 10/- Per Share To Rs 2/- Per Share", "exDate": "04-Sep-2026", "recDate": "04-Sep-2026", "comp": "TCC Concept Limited"},
  {"symbol": "ICICIBANK", "series": "EQ", "isin": "INE090A01013", "faceVal": "2", "subject": "Dividend - Rs 12 Per Share", "exDate": "03-Aug-2026", "recDate": "03-Aug-2026", "comp": "ICICI Bank Limited"},
  {"symbol": "TRANSRAILL", "series": "EQ", "isin": "INE454P01035", "faceVal": "2", "subject": "Interim Dividend - Rs  3 Per Share", "exDate": "03-Aug-2026", "recDate": "03-Aug-2026", "comp": "Transrail Lighting Limited"},
  {"symbol": "SIYSIL", "series": "EQ", "isin": "INE076B01010", "faceVal": "2", "subject": "Scheme Of Arrangement - Bonus Ncrps 4:1", "exDate": "21-Aug-2026", "recDate": "22-Aug-2026", "comp": "Siyaram Silk Mills Limited"}
]
```

- [ ] **Step 2: Write failing tests**

`backend/tests/market_data/test_corporate_actions.py`:
```python
import json
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.corporate_actions.models import CorporateAction
from paperbull.market_data.corporate_actions.parser import ActionKind, ParsedAction, parse_subject
from paperbull.market_data.corporate_actions.service import CorporateActionsService
from paperbull.market_data.instruments.models import Instrument
from paperbull.platform.clock import FakeClock

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "nse" / "corporate_actions.json"
CLOCK = FakeClock(datetime(2026, 9, 15, 3, 0, tzinfo=UTC))


@pytest.mark.parametrize(
    ("subject", "expected"),
    [
        ("Bonus 2:1", ParsedAction(ActionKind.BONUS, Decimal(1) / Decimal(3), None)),
        ("Bonus 1:1", ParsedAction(ActionKind.BONUS, Decimal("0.5"), None)),
        (
            "Face Value Split (Sub-Division) - From Rs 10/- Per Share To Rs 2/- Per Share",
            ParsedAction(ActionKind.SPLIT, Decimal("0.2"), None),
        ),
        (
            "Face Value Split (Sub-Division) - From Rs 10/- Per Share To Re 1/- Per Share",
            ParsedAction(ActionKind.SPLIT, Decimal("0.1"), None),
        ),
        ("Dividend - Rs 12 Per Share", ParsedAction(ActionKind.DIVIDEND, None, Decimal("12"))),
        ("Interim Dividend - Rs  3 Per Share", ParsedAction(ActionKind.DIVIDEND, None, Decimal("3"))),
        ("Dividend - Re 0.50 Per Share", ParsedAction(ActionKind.DIVIDEND, None, Decimal("0.50"))),
        (
            "Annual General Meeting/ Final Dividend - Rs 7/- + Special Dividend -Rs 3/- Per Share",
            ParsedAction(ActionKind.DIVIDEND, None, Decimal("10")),
        ),
        (
            "Final Dividend Rs 6/- Plus Special Dividend Rs 4/- Per Share",
            ParsedAction(ActionKind.DIVIDEND, None, Decimal("10")),
        ),
        ("Scheme Of Arrangement - Bonus Ncrps 4:1", ParsedAction(ActionKind.OTHER, None, None)),
        ("Annual General Meeting", ParsedAction(ActionKind.OTHER, None, None)),
        ("Rights 1:5 @ Premium Rs 100/-", ParsedAction(ActionKind.OTHER, None, None)),
    ],
)
def test_parse_subject(subject: str, expected: ParsedAction) -> None:
    assert parse_subject(subject) == expected


def records() -> list[dict[str, Any]]:
    data: list[dict[str, Any]] = json.loads(FIXTURE.read_text())
    return data


async def test_upsert_is_idempotent(db_session: AsyncSession) -> None:
    svc = CorporateActionsService(db_session, CLOCK)
    assert await svc.upsert_from_nse(records()) == 5
    assert await svc.upsert_from_nse(records()) == 5
    await db_session.commit()
    total = await db_session.scalar(select(func.count()).select_from(CorporateAction))
    assert total == 5
    tcc = await db_session.scalar(select(CorporateAction).where(CorporateAction.symbol == "TCC"))
    assert tcc is not None
    assert (tcc.kind, tcc.price_factor, tcc.ex_date) == ("split", Decimal("0.2"), date(2026, 9, 4))


async def test_skips_records_without_isin_or_ex_date(db_session: AsyncSession) -> None:
    svc = CorporateActionsService(db_session, CLOCK)
    bad = [{**records()[0], "isin": ""}, {**records()[1], "exDate": "-"}]
    assert await svc.upsert_from_nse(bad) == 0


async def test_links_instruments_and_returns_price_factors(db_session: AsyncSession) -> None:
    svc = CorporateActionsService(db_session, CLOCK)
    await svc.upsert_from_nse(records())
    inst = Instrument(isin="INE127I01024", symbol="GOODLUCK", name="Goodluck India Limited",
                      series="EQ", symbol_as_of=date(2026, 9, 15),
                      created_at=CLOCK.now(), updated_at=CLOCK.now())
    db_session.add(inst)
    await db_session.flush()
    assert await svc.link_instruments() == 1
    await db_session.commit()
    factors = await svc.price_factors(inst.id)
    assert len(factors) == 1
    assert factors[0][0] == date(2026, 8, 21)
    assert factors[0][1].quantize(Decimal("0.0000000001")) == Decimal("0.3333333333")


async def test_upsert_links_known_instruments_immediately(db_session: AsyncSession) -> None:
    db_session.add(Instrument(isin="INE090A01013", symbol="ICICIBANK", name="ICICI Bank Limited",
                              series="EQ", symbol_as_of=date(2026, 9, 15),
                              created_at=CLOCK.now(), updated_at=CLOCK.now()))
    await db_session.flush()
    svc = CorporateActionsService(db_session, CLOCK)
    await svc.upsert_from_nse(records())
    icici = await db_session.scalar(select(CorporateAction).where(CorporateAction.symbol == "ICICIBANK"))
    assert icici is not None and icici.instrument_id is not None
    assert icici.dividend_amount == Decimal("12")
```

- [ ] **Step 3: Run to verify failure**

Run: `cd backend && uv run pytest tests/market_data/test_corporate_actions.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'paperbull.market_data.corporate_actions'`.

- [ ] **Step 4: Implement the parser**

`backend/src/paperbull/market_data/corporate_actions/__init__.py`: empty.

`backend/src/paperbull/market_data/corporate_actions/parser.py`:
```python
import re
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum


class ActionKind(StrEnum):
    SPLIT = "split"
    BONUS = "bonus"
    DIVIDEND = "dividend"
    OTHER = "other"


@dataclass(frozen=True)
class ParsedAction:
    kind: ActionKind
    price_factor: Decimal | None
    dividend_amount: Decimal | None


_BONUS = re.compile(r"^\s*Bonus\s+(\d+)\s*:\s*(\d+)\s*$", re.IGNORECASE)
_SPLIT = re.compile(
    r"From\s+R[se]\.?\s*(\d+(?:\.\d+)?)\s*/?-?\s*Per\s+Share\s+To\s+R[se]\.?\s*(\d+(?:\.\d+)?)",
    re.IGNORECASE,
)
_DIVIDEND = re.compile(r"Dividend\s*-?\s*R[se]\.?\s*(\d+(?:\.\d+)?)", re.IGNORECASE)


def parse_subject(subject: str) -> ParsedAction:
    if bonus := _BONUS.match(subject):
        new, held = Decimal(bonus.group(1)), Decimal(bonus.group(2))
        return ParsedAction(ActionKind.BONUS, held / (new + held), None)
    if "split" in subject.lower() and (split := _SPLIT.search(subject)):
        old, new = Decimal(split.group(1)), Decimal(split.group(2))
        return ParsedAction(ActionKind.SPLIT, new / old, None)
    amounts = [Decimal(value) for value in _DIVIDEND.findall(subject)]
    if amounts:
        return ParsedAction(ActionKind.DIVIDEND, None, sum(amounts, Decimal(0)))
    return ParsedAction(ActionKind.OTHER, None, None)
```

- [ ] **Step 5: Implement model, migration, service**

`backend/src/paperbull/market_data/corporate_actions/models.py`:
```python
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import BigInteger, Date, DateTime, ForeignKey, Identity, Integer, Numeric, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from paperbull.platform.db import Base


class CorporateAction(Base):
    __tablename__ = "corporate_actions"
    __table_args__ = (
        UniqueConstraint("isin", "ex_date", "subject", name="uq_corporate_actions_isin_ex_subject"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    instrument_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("instruments.id", ondelete="SET NULL"), nullable=True, index=True
    )
    isin: Mapped[str] = mapped_column(String(12))
    symbol: Mapped[str] = mapped_column(String(32))
    ex_date: Mapped[date] = mapped_column(Date, index=True)
    record_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    kind: Mapped[str] = mapped_column(String(16))
    price_factor: Mapped[Decimal | None] = mapped_column(Numeric(20, 10), nullable=True)
    dividend_amount: Mapped[Decimal | None] = mapped_column(Numeric(14, 4), nullable=True)
    subject: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
```

`backend/alembic/versions/0006_corporate_actions.py`:
```python
"""corporate actions

Revision ID: 0006
Revises: 0005
"""

import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "corporate_actions",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column(
            "instrument_id",
            sa.Integer(),
            sa.ForeignKey("instruments.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("isin", sa.String(12), nullable=False),
        sa.Column("symbol", sa.String(32), nullable=False),
        sa.Column("ex_date", sa.Date(), nullable=False),
        sa.Column("record_date", sa.Date(), nullable=True),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("price_factor", sa.Numeric(20, 10), nullable=True),
        sa.Column("dividend_amount", sa.Numeric(14, 4), nullable=True),
        sa.Column("subject", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("isin", "ex_date", "subject", name="uq_corporate_actions_isin_ex_subject"),
    )
    op.create_index("ix_corporate_actions_instrument_id", "corporate_actions", ["instrument_id"])
    op.create_index("ix_corporate_actions_ex_date", "corporate_actions", ["ex_date"])


def downgrade() -> None:
    op.drop_table("corporate_actions")
```

In `backend/alembic/env.py` add `import paperbull.market_data.corporate_actions.models`.

`backend/src/paperbull/market_data/corporate_actions/service.py`:
```python
from collections.abc import Mapping, Sequence
from datetime import date
from decimal import Decimal
from typing import Any, cast

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.corporate_actions.models import CorporateAction
from paperbull.market_data.corporate_actions.parser import ActionKind, parse_subject
from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.instruments.service import InstrumentsService
from paperbull.market_data.nse.parsers import ParseError, parse_nse_date
from paperbull.platform.clock import Clock


def _optional_date(value: object) -> date | None:
    text = str(value or "").strip()
    if text in ("", "-"):
        return None
    try:
        return parse_nse_date(text)
    except ParseError:
        return None


class CorporateActionsService:
    def __init__(self, session: AsyncSession, clock: Clock) -> None:
        self._db = session
        self._clock = clock

    async def upsert_from_nse(self, records: Sequence[Mapping[str, Any]]) -> int:
        now = self._clock.now()
        values: list[dict[str, Any]] = []
        for record in records:
            isin = str(record.get("isin") or "").strip()
            ex_date = _optional_date(record.get("exDate"))
            subject = " ".join(str(record.get("subject") or "").split())
            if not isin or ex_date is None or not subject:
                continue
            parsed = parse_subject(str(record.get("subject")))
            values.append(
                {
                    "isin": isin,
                    "symbol": str(record.get("symbol") or "").strip(),
                    "ex_date": ex_date,
                    "record_date": _optional_date(record.get("recDate")),
                    "kind": parsed.kind.value,
                    "price_factor": parsed.price_factor,
                    "dividend_amount": parsed.dividend_amount,
                    "subject": subject,
                    "created_at": now,
                }
            )
        if not values:
            return 0
        known = await InstrumentsService(self._db, self._clock).by_isins({v["isin"] for v in values})
        for value in values:
            inst = known.get(value["isin"])
            value["instrument_id"] = inst.id if inst else None
        stmt = insert(CorporateAction).values(values)
        stmt = stmt.on_conflict_do_update(
            constraint="uq_corporate_actions_isin_ex_subject",
            set_={
                "instrument_id": stmt.excluded.instrument_id,
                "symbol": stmt.excluded.symbol,
                "record_date": stmt.excluded.record_date,
                "kind": stmt.excluded.kind,
                "price_factor": stmt.excluded.price_factor,
                "dividend_amount": stmt.excluded.dividend_amount,
            },
        )
        await self._db.execute(stmt)
        return len(values)

    async def link_instruments(self) -> int:
        result = cast(
            "CursorResult[Any]",
            await self._db.execute(
                update(CorporateAction)
                .where(
                    CorporateAction.instrument_id.is_(None), CorporateAction.isin == Instrument.isin
                )
                .values(instrument_id=Instrument.id)
            ),
        )
        return result.rowcount or 0

    async def price_factors(self, instrument_id: int) -> list[tuple[date, Decimal]]:
        rows = await self._db.execute(
            select(CorporateAction.ex_date, CorporateAction.price_factor)
            .where(
                CorporateAction.instrument_id == instrument_id,
                CorporateAction.kind.in_([ActionKind.SPLIT.value, ActionKind.BONUS.value]),
                CorporateAction.price_factor.is_not(None),
            )
            .order_by(CorporateAction.ex_date)
        )
        return [(ex_date, factor) for ex_date, factor in rows.tuples() if factor is not None]
```
Note: subjects are whitespace-normalised before storage (so `Rs  3` and `Rs 3` are the same action) but parsed from the original text.

- [ ] **Step 6: Run tests**

Run: `cd backend && uv run pytest tests/market_data/test_corporate_actions.py -v && uv run mypy && uv run ruff check . && uv run ruff format --check .`
Expected: 16 passed (12 parametrised + 4); mypy/ruff clean. If `rows.tuples()` typing fails under mypy, iterate `rows.all()` and unpack.

- [ ] **Step 7: Commit**

```bash
git add backend/tests/fixtures/nse/corporate_actions.json backend/src/paperbull/market_data/corporate_actions backend/alembic backend/tests/market_data/test_corporate_actions.py
git commit -m "feat(market_data): parse and store NSE corporate actions with price factors"
```

---

### Task 7: Daily candles hypertable, validation, quarantine, and day ingest

**Files:**
- Create: `backend/src/paperbull/market_data/candles/__init__.py`, `backend/src/paperbull/market_data/candles/models.py`, `backend/src/paperbull/market_data/candles/validation.py`, `backend/src/paperbull/market_data/candles/ingest.py`, `backend/alembic/versions/0007_candles_daily.py`, `backend/tests/market_data/test_candles_ingest.py`
- Modify: `backend/alembic/env.py`

**Interfaces:**
- Consumes: `Base`; `Clock`, `FakeClock`; `BhavRow`, `ParsedBhavcopy`, `MalformedRow`, `DeliveryRow`, `dedupe_by_isin`, `parse_udiff`, `parse_delivery` (Task 4); `InstrumentsService.ensure_from_bhavcopy`, `InstrumentsService.mark_traded` (Task 5); fixture `db_session`.
- Produces:
  - ORM `CandleDaily` (hypertable `candles_daily`, PK `(instrument_id, trade_date)`): `open, high, low, close, prev_close: Decimal`, `volume: int`, `turnover: Decimal`, `trades: int | None`, `delivery_qty: int | None`, `delivery_pct: Decimal | None`, `source: str`.
  - ORM `QuarantinedRow` (table `quarantined_rows`): `id, source, trade_date, isin: str | None, kind ("rejected" | "flagged"), reason, payload: dict (JSONB), created_at`.
  - `validation.rejection_reason(row: BhavRow) -> str | None`, `validation.flag_reason(row: BhavRow) -> str | None`, `FLAG_MOVE = Decimal("0.20")`.
  - `@dataclass(frozen=True) class IngestResult: trade_date: date; written: int; rejected: int; flagged: int; new_instruments: int` with `summary() -> str` → `"written=4 rejected=0 flagged=0 new_instruments=4"`.
  - `async def ingest_day(session: AsyncSession, clock: Clock, day: date, parsed: ParsedBhavcopy, delivery: Mapping[tuple[str, str], DeliveryRow], source: str) -> IngestResult` — idempotent per `(source, day)`; never overwrites a stored candle with a rejected row.

- [ ] **Step 1: Write failing tests**

`backend/tests/market_data/test_candles_ingest.py`:
```python
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.candles.ingest import ingest_day
from paperbull.market_data.candles.models import CandleDaily, QuarantinedRow
from paperbull.market_data.candles.validation import flag_reason, rejection_reason
from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.nse.parsers import (
    BhavRow,
    DeliveryRow,
    MalformedRow,
    ParsedBhavcopy,
    parse_delivery,
    parse_udiff,
)
from paperbull.platform.clock import FakeClock

BACKEND = Path(__file__).resolve().parents[2]
DAY = date(2026, 9, 11)
CLOCK = FakeClock(datetime(2026, 9, 11, 13, 0, tzinfo=UTC))


def parsed() -> ParsedBhavcopy:
    return parse_udiff((BACKEND / "data/demo/BhavCopy_NSE_CM_0_0_0_20260911_F_0000.csv").read_text())


def delivery() -> dict[tuple[str, str], DeliveryRow]:
    return parse_delivery((BACKEND / "tests/fixtures/nse/sec_bhavdata_full_11092026.csv").read_text())


def reliance(p: ParsedBhavcopy) -> BhavRow:
    return next(r for r in p.rows if r.symbol == "RELIANCE")


def with_reliance(p: ParsedBhavcopy, row: BhavRow) -> ParsedBhavcopy:
    return ParsedBhavcopy([row if r.symbol == "RELIANCE" else r for r in p.rows], p.malformed)


async def candle_for(session: AsyncSession, symbol: str) -> CandleDaily:
    row = await session.scalar(
        select(CandleDaily).join(Instrument, Instrument.id == CandleDaily.instrument_id)
        .where(Instrument.symbol == symbol)
    )
    assert row is not None
    return row


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"low": Decimal("0")}, "low must be positive"),
        ({"high": Decimal("1200")}, "high below low"),
        ({"open": Decimal("1300")}, "open outside day range"),
        ({"close": Decimal("1250")}, "close outside day range"),
        ({"volume": -1}, "negative volume"),
    ],
)
def test_rejection_rules(changes: dict[str, object], reason: str) -> None:
    assert rejection_reason(replace(reliance(parsed()), **changes)) == reason  # type: ignore[arg-type]


def test_valid_row_and_flag_rule() -> None:
    row = reliance(parsed())
    assert rejection_reason(row) is None and flag_reason(row) is None
    spike = replace(row, high=Decimal("1600"), close=Decimal("1600"))
    assert flag_reason(spike) == "close moved 25.6% from previous close"


async def test_ingests_day_with_delivery(db_session: AsyncSession) -> None:
    result = await ingest_day(db_session, CLOCK, DAY, parsed(), delivery(), "nse_bhavcopy")
    await db_session.commit()
    assert result.summary() == "written=4 rejected=0 flagged=0 new_instruments=4"
    rel = await candle_for(db_session, "RELIANCE")
    assert (rel.close, rel.prev_close, rel.volume) == (Decimal("1257.50"), Decimal("1274.00"), 8777736)
    assert (rel.delivery_qty, rel.delivery_pct, rel.source) == (4061266, Decimal("54.50"), "nse_bhavcopy")
    three_i = await candle_for(db_session, "3IINFOLTD")
    assert three_i.delivery_qty is None and three_i.delivery_pct is None
    inst = await db_session.scalar(select(Instrument).where(Instrument.symbol == "RELIANCE"))
    assert inst is not None and inst.last_traded_on == DAY


async def test_reingest_is_idempotent(db_session: AsyncSession) -> None:
    bad = ParsedBhavcopy(parsed().rows, [MalformedRow({"ISIN": "X"}, "OpnPric: invalid number 'abc'")])
    await ingest_day(db_session, CLOCK, DAY, bad, delivery(), "nse_bhavcopy")
    second = await ingest_day(db_session, CLOCK, DAY, bad, delivery(), "nse_bhavcopy")
    await db_session.commit()
    assert (second.written, second.rejected, second.new_instruments) == (4, 1, 0)
    assert await db_session.scalar(select(func.count()).select_from(CandleDaily)) == 4
    assert await db_session.scalar(select(func.count()).select_from(QuarantinedRow)) == 1


async def test_rejected_row_never_overwrites_good_candle(db_session: AsyncSession) -> None:
    await ingest_day(db_session, CLOCK, DAY, parsed(), delivery(), "nse_bhavcopy")
    broken = replace(reliance(parsed()), high=Decimal("1"), low=Decimal("2"))
    result = await ingest_day(db_session, CLOCK, DAY, with_reliance(parsed(), broken), {}, "nse_bhavcopy")
    await db_session.commit()
    assert (result.written, result.rejected) == (3, 1)
    assert (await candle_for(db_session, "RELIANCE")).high == Decimal("1267.40")
    q = await db_session.scalar(select(QuarantinedRow))
    assert q is not None and q.kind == "rejected" and q.reason == "high below low"
    assert q.isin == "INE002A01018" and q.payload["high"] == "1"


async def test_wrong_trade_date_is_rejected(db_session: AsyncSession) -> None:
    moved = replace(reliance(parsed()), trade_date=date(2026, 9, 10))
    result = await ingest_day(db_session, CLOCK, DAY, with_reliance(parsed(), moved), {}, "nse_bhavcopy")
    assert result.rejected == 1
    q = await db_session.scalar(select(QuarantinedRow))
    assert q is not None and q.reason == "trade date does not match file date"


async def test_flagged_row_is_written_and_recorded(db_session: AsyncSession) -> None:
    spike = replace(reliance(parsed()), high=Decimal("1600"), close=Decimal("1600"))
    result = await ingest_day(db_session, CLOCK, DAY, with_reliance(parsed(), spike), {}, "nse_bhavcopy")
    await db_session.commit()
    assert (result.written, result.flagged, result.rejected) == (4, 1, 0)
    assert (await candle_for(db_session, "RELIANCE")).close == Decimal("1600")
    q = await db_session.scalar(select(QuarantinedRow))
    assert q is not None and q.kind == "flagged"
```
- [ ] **Step 2: Run to verify failure**

Run: `cd backend && uv run pytest tests/market_data/test_candles_ingest.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'paperbull.market_data.candles'`.

- [ ] **Step 3: Implement models and migration**

`backend/src/paperbull/market_data/candles/__init__.py`: empty.

`backend/src/paperbull/market_data/candles/models.py`:
```python
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import BigInteger, Date, DateTime, ForeignKey, Identity, Integer, Numeric, String, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from paperbull.platform.db import Base


class CandleDaily(Base):
    __tablename__ = "candles_daily"

    instrument_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("instruments.id", ondelete="CASCADE"), primary_key=True
    )
    trade_date: Mapped[date] = mapped_column(Date, primary_key=True)
    open: Mapped[Decimal] = mapped_column(Numeric(14, 4))
    high: Mapped[Decimal] = mapped_column(Numeric(14, 4))
    low: Mapped[Decimal] = mapped_column(Numeric(14, 4))
    close: Mapped[Decimal] = mapped_column(Numeric(14, 4))
    prev_close: Mapped[Decimal] = mapped_column(Numeric(14, 4))
    volume: Mapped[int] = mapped_column(BigInteger)
    turnover: Mapped[Decimal] = mapped_column(Numeric(20, 2))
    trades: Mapped[int | None] = mapped_column(Integer, nullable=True)
    delivery_qty: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    delivery_pct: Mapped[Decimal | None] = mapped_column(Numeric(6, 2), nullable=True)
    source: Mapped[str] = mapped_column(String(16))


class QuarantinedRow(Base):
    __tablename__ = "quarantined_rows"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    source: Mapped[str] = mapped_column(String(32))
    trade_date: Mapped[date] = mapped_column(Date, index=True)
    isin: Mapped[str | None] = mapped_column(String(12), nullable=True)
    kind: Mapped[str] = mapped_column(String(16))
    reason: Mapped[str] = mapped_column(Text)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
```

`backend/alembic/versions/0007_candles_daily.py`:
```python
"""daily candles hypertable and quarantine

Revision ID: 0007
Revises: 0006
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "candles_daily",
        sa.Column(
            "instrument_id",
            sa.Integer(),
            sa.ForeignKey("instruments.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("trade_date", sa.Date(), nullable=False),
        sa.Column("open", sa.Numeric(14, 4), nullable=False),
        sa.Column("high", sa.Numeric(14, 4), nullable=False),
        sa.Column("low", sa.Numeric(14, 4), nullable=False),
        sa.Column("close", sa.Numeric(14, 4), nullable=False),
        sa.Column("prev_close", sa.Numeric(14, 4), nullable=False),
        sa.Column("volume", sa.BigInteger(), nullable=False),
        sa.Column("turnover", sa.Numeric(20, 2), nullable=False),
        sa.Column("trades", sa.Integer(), nullable=True),
        sa.Column("delivery_qty", sa.BigInteger(), nullable=True),
        sa.Column("delivery_pct", sa.Numeric(6, 2), nullable=True),
        sa.Column("source", sa.String(16), nullable=False),
        sa.PrimaryKeyConstraint("instrument_id", "trade_date"),
    )
    op.execute("SELECT create_hypertable('candles_daily', by_range('trade_date', INTERVAL '1 year'))")
    op.create_table(
        "quarantined_rows",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("source", sa.String(32), nullable=False),
        sa.Column("trade_date", sa.Date(), nullable=False),
        sa.Column("isin", sa.String(12), nullable=True),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("payload", JSONB(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_quarantined_rows_trade_date", "quarantined_rows", ["trade_date"])
    op.create_index("ix_quarantined_rows_created_at", "quarantined_rows", ["created_at"])


def downgrade() -> None:
    op.drop_table("quarantined_rows")
    op.drop_table("candles_daily")
```

In `backend/alembic/env.py` add `import paperbull.market_data.candles.models`.

- [ ] **Step 4: Implement validation and ingest**

`backend/src/paperbull/market_data/candles/validation.py`:
```python
from decimal import Decimal

from paperbull.market_data.nse.parsers import BhavRow

FLAG_MOVE = Decimal("0.20")


def rejection_reason(row: BhavRow) -> str | None:
    for name in ("open", "high", "low", "close"):
        if getattr(row, name) <= 0:
            return f"{name} must be positive"
    if row.high < row.low:
        return "high below low"
    if not row.low <= row.open <= row.high:
        return "open outside day range"
    if not row.low <= row.close <= row.high:
        return "close outside day range"
    if row.volume < 0:
        return "negative volume"
    return None


def flag_reason(row: BhavRow) -> str | None:
    if row.prev_close <= 0:
        return None
    move = abs(row.close / row.prev_close - 1)
    return f"close moved {move:.1%} from previous close" if move > FLAG_MOVE else None
```

`backend/src/paperbull/market_data/candles/ingest.py`:
```python
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import date
from decimal import Decimal
from itertools import batched
from typing import Any

from sqlalchemy import delete
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.candles.models import CandleDaily, QuarantinedRow
from paperbull.market_data.candles.validation import flag_reason, rejection_reason
from paperbull.market_data.instruments.service import InstrumentsService
from paperbull.market_data.nse.parsers import BhavRow, DeliveryRow, ParsedBhavcopy, dedupe_by_isin
from paperbull.platform.clock import Clock

_BATCH = 1000
_UPDATABLE = (
    "open", "high", "low", "close", "prev_close", "volume", "turnover",
    "trades", "delivery_qty", "delivery_pct", "source",
)


@dataclass(frozen=True)
class IngestResult:
    trade_date: date
    written: int
    rejected: int
    flagged: int
    new_instruments: int

    def summary(self) -> str:
        return (
            f"written={self.written} rejected={self.rejected} "
            f"flagged={self.flagged} new_instruments={self.new_instruments}"
        )


def _payload(row: BhavRow) -> dict[str, Any]:
    return {
        key: str(value) if isinstance(value, Decimal | date) else value
        for key, value in asdict(row).items()
    }


async def ingest_day(
    session: AsyncSession,
    clock: Clock,
    day: date,
    parsed: ParsedBhavcopy,
    delivery: Mapping[tuple[str, str], DeliveryRow],
    source: str,
) -> IngestResult:
    now = clock.now()
    await session.execute(
        delete(QuarantinedRow).where(QuarantinedRow.source == source, QuarantinedRow.trade_date == day)
    )
    quarantine: list[dict[str, Any]] = [
        {"source": source, "trade_date": day, "isin": bad.raw.get("ISIN") or None,
         "kind": "rejected", "reason": bad.reason, "payload": bad.raw, "created_at": now}
        for bad in parsed.malformed
    ]
    valid: list[BhavRow] = []
    for row in dedupe_by_isin(parsed.rows):
        reason = (
            "trade date does not match file date" if row.trade_date != day else rejection_reason(row)
        )
        if reason is not None:
            quarantine.append(
                {"source": source, "trade_date": day, "isin": row.isin, "kind": "rejected",
                 "reason": reason, "payload": _payload(row), "created_at": now}
            )
        else:
            valid.append(row)

    instruments = InstrumentsService(session, clock)
    ids, created = await instruments.ensure_from_bhavcopy(valid, day)

    flagged = 0
    candles: list[dict[str, Any]] = []
    for row in valid:
        if (flag := flag_reason(row)) is not None:
            flagged += 1
            quarantine.append(
                {"source": source, "trade_date": day, "isin": row.isin, "kind": "flagged",
                 "reason": flag, "payload": _payload(row), "created_at": now}
            )
        deliv = delivery.get((row.symbol, row.series))
        candles.append(
            {
                "instrument_id": ids[row.isin], "trade_date": day, "open": row.open,
                "high": row.high, "low": row.low, "close": row.close, "prev_close": row.prev_close,
                "volume": row.volume, "turnover": row.turnover, "trades": row.trades,
                "delivery_qty": deliv.delivery_qty if deliv else None,
                "delivery_pct": deliv.delivery_pct if deliv else None,
                "source": source,
            }
        )

    for chunk in batched(candles, _BATCH):
        stmt = insert(CandleDaily).values(list(chunk))
        stmt = stmt.on_conflict_do_update(
            index_elements=["instrument_id", "trade_date"],
            set_={name: stmt.excluded[name] for name in _UPDATABLE},
        )
        await session.execute(stmt)
    for chunk in batched(quarantine, _BATCH):
        await session.execute(insert(QuarantinedRow).values(list(chunk)))
    await instruments.mark_traded([ids[row.isin] for row in valid], day)

    return IngestResult(day, len(candles), len(quarantine) - flagged, flagged, created)
```

- [ ] **Step 5: Run tests**

Run: `cd backend && uv run pytest tests/market_data/test_candles_ingest.py -v && uv run mypy && uv run ruff check . && uv run ruff format --check .`
Expected: 12 passed (5 parametrised + 7); mypy/ruff clean.

- [ ] **Step 6: Commit**

```bash
git add backend/src/paperbull/market_data/candles backend/alembic backend/tests/market_data/test_candles_ingest.py
git commit -m "feat(market_data): add daily candles hypertable with validated, idempotent ingest"
```

---

### Task 8: Adjusted candle queries and data freshness

**Files:**
- Create: `backend/src/paperbull/market_data/candles/queries.py`, `backend/src/paperbull/market_data/status.py`, `backend/tests/market_data/test_candle_queries.py`

**Interfaces:**
- Consumes: `CandleDaily`, `QuarantinedRow`, `ingest_day` (Task 7); `CorporateActionsService.upsert_from_nse`, `.price_factors` (Task 6); `InstrumentsService.count` (Task 5); `IST`, `Clock`.
- Produces:
  - `@dataclass(frozen=True) class Candle: trade_date: date; open: Decimal; high: Decimal; low: Decimal; close: Decimal; volume: int; delivery_pct: Decimal | None`
  - `apply_price_factors(candles: Sequence[Candle], factors: Sequence[tuple[date, Decimal]]) -> list[Candle]` — pure; prices × product of factors with `ex_date > trade_date`, quantised to 4 dp; volume ÷ same product, rounded half-up.
  - `async def load_candles(session: AsyncSession, clock: Clock, instrument_id: int, start: date, end: date, *, adjusted: bool) -> list[Candle]` — ascending; adjustments ignore actions with `ex_date` after today (IST).
  - `@dataclass(frozen=True) class DataFreshness: latest_candle_date: date | None; candles_on_latest_date: int; instruments: int; rejected_last_7d: int; flagged_last_7d: int`
  - `async def data_freshness(session: AsyncSession, clock: Clock) -> DataFreshness`

- [ ] **Step 1: Write failing tests**

`backend/tests/market_data/test_candle_queries.py`:
```python
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.candles.ingest import ingest_day
from paperbull.market_data.candles.queries import Candle, apply_price_factors, load_candles
from paperbull.market_data.corporate_actions.service import CorporateActionsService
from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.nse.parsers import parse_udiff
from paperbull.market_data.status import data_freshness
from paperbull.platform.clock import FakeClock

DEMO = Path(__file__).resolve().parents[2] / "data" / "demo"
CLOCK = FakeClock(datetime(2026, 9, 15, 13, 0, tzinfo=UTC))


def c(day: int, close: str, volume: int = 1000) -> Candle:
    price = Decimal(close)
    return Candle(date(2026, 9, day), price, price, price, price, volume, None)


def test_apply_price_factors_before_ex_date_only() -> None:
    out = apply_price_factors([c(9, "1279.00"), c(11, "1257.50")], [(date(2026, 9, 11), Decimal("0.5"))])
    assert out[0].close == Decimal("639.5000") and out[0].volume == 2000
    assert out[1] == c(11, "1257.50")


def test_apply_price_factors_multiplies_actions() -> None:
    factors = [(date(2026, 9, 11), Decimal("0.5")), (date(2026, 9, 10), Decimal("0.2"))]
    out = apply_price_factors([c(9, "100"), c(10, "100")], factors)
    assert out[0].close == Decimal("10.0000") and out[0].volume == 10000
    assert out[1].close == Decimal("50.0000") and out[1].volume == 2000


async def _seed(session: AsyncSession) -> int:
    for day in ("20260909", "20260910", "20260911"):
        parsed = parse_udiff((DEMO / f"BhavCopy_NSE_CM_0_0_0_{day}_F_0000.csv").read_text())
        await ingest_day(session, CLOCK, parsed.rows[0].trade_date, parsed, {}, "nse_bhavcopy")
    inst = await session.scalar(select(Instrument).where(Instrument.symbol == "RELIANCE"))
    assert inst is not None
    return inst.id


def _bonus(ex: str) -> dict[str, str]:
    return {"symbol": "RELIANCE", "isin": "INE002A01018", "subject": "Bonus 1:1", "exDate": ex, "recDate": ex}


async def test_load_candles_raw_and_adjusted(db_session: AsyncSession) -> None:
    reliance = await _seed(db_session)
    await CorporateActionsService(db_session, CLOCK).upsert_from_nse([_bonus("11-Sep-2026")])
    await db_session.commit()
    raw = await load_candles(db_session, CLOCK, reliance, date(2026, 9, 1), date(2026, 9, 30), adjusted=False)
    adj = await load_candles(db_session, CLOCK, reliance, date(2026, 9, 1), date(2026, 9, 30), adjusted=True)
    assert [x.close for x in raw] == [Decimal("1279.0000"), Decimal("1274.0000"), Decimal("1257.5000")]
    assert [x.close for x in adj] == [Decimal("639.5000"), Decimal("637.0000"), Decimal("1257.5000")]
    assert adj[0].volume == 12152819 * 2


async def test_future_actions_are_not_applied_and_range_filters(db_session: AsyncSession) -> None:
    reliance = await _seed(db_session)
    await CorporateActionsService(db_session, CLOCK).upsert_from_nse([_bonus("20-Oct-2026")])
    await db_session.commit()
    adj = await load_candles(db_session, CLOCK, reliance, date(2026, 9, 10), date(2026, 9, 10), adjusted=True)
    assert [(x.trade_date, x.close) for x in adj] == [(date(2026, 9, 10), Decimal("1274.0000"))]


async def test_data_freshness(db_session: AsyncSession) -> None:
    empty = await data_freshness(db_session, CLOCK)
    assert empty.latest_candle_date is None and empty.instruments == 0
    await _seed(db_session)
    await db_session.commit()
    fresh = await data_freshness(db_session, CLOCK)
    assert fresh.latest_candle_date == date(2026, 9, 11)
    assert (fresh.candles_on_latest_date, fresh.instruments) == (4, 4)
    assert (fresh.rejected_last_7d, fresh.flagged_last_7d) == (0, 0)
```

- [ ] **Step 2: Run to verify failure**

Run: `cd backend && uv run pytest tests/market_data/test_candle_queries.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'paperbull.market_data.candles.queries'`.

- [ ] **Step 3: Implement queries and status**

`backend/src/paperbull/market_data/candles/queries.py`:
```python
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.corporate_actions.service import CorporateActionsService
from paperbull.platform.clock import IST, Clock

_PRICE = Decimal("0.0001")


@dataclass(frozen=True)
class Candle:
    trade_date: date
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int
    delivery_pct: Decimal | None


def apply_price_factors(
    candles: Sequence[Candle], factors: Sequence[tuple[date, Decimal]]
) -> list[Candle]:
    adjusted: list[Candle] = []
    for candle in candles:
        factor = Decimal(1)
        for ex_date, value in factors:
            if ex_date > candle.trade_date:
                factor *= value
        if factor == 1:
            adjusted.append(candle)
            continue
        adjusted.append(
            replace(
                candle,
                open=(candle.open * factor).quantize(_PRICE),
                high=(candle.high * factor).quantize(_PRICE),
                low=(candle.low * factor).quantize(_PRICE),
                close=(candle.close * factor).quantize(_PRICE),
                volume=int((Decimal(candle.volume) / factor).to_integral_value(ROUND_HALF_UP)),
            )
        )
    return adjusted


async def load_candles(
    session: AsyncSession,
    clock: Clock,
    instrument_id: int,
    start: date,
    end: date,
    *,
    adjusted: bool,
) -> list[Candle]:
    rows = await session.scalars(
        select(CandleDaily)
        .where(
            CandleDaily.instrument_id == instrument_id,
            CandleDaily.trade_date >= start,
            CandleDaily.trade_date <= end,
        )
        .order_by(CandleDaily.trade_date)
    )
    candles = [
        Candle(r.trade_date, r.open, r.high, r.low, r.close, r.volume, r.delivery_pct) for r in rows
    ]
    if not adjusted or not candles:
        return candles
    today = clock.now().astimezone(IST).date()
    factors = [
        (ex_date, factor)
        for ex_date, factor in await CorporateActionsService(session, clock).price_factors(instrument_id)
        if ex_date <= today
    ]
    return apply_price_factors(candles, factors)
```

`backend/src/paperbull/market_data/status.py`:
```python
from dataclasses import dataclass
from datetime import date, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.candles.models import CandleDaily, QuarantinedRow
from paperbull.market_data.instruments.service import InstrumentsService
from paperbull.platform.clock import Clock


@dataclass(frozen=True)
class DataFreshness:
    latest_candle_date: date | None
    candles_on_latest_date: int
    instruments: int
    rejected_last_7d: int
    flagged_last_7d: int


async def data_freshness(session: AsyncSession, clock: Clock) -> DataFreshness:
    latest = await session.scalar(select(func.max(CandleDaily.trade_date)))
    on_latest = 0
    if latest is not None:
        on_latest = int(
            await session.scalar(
                select(func.count()).select_from(CandleDaily).where(CandleDaily.trade_date == latest)
            )
            or 0
        )
    since = clock.now() - timedelta(days=7)
    counts = dict(
        (
            await session.execute(
                select(QuarantinedRow.kind, func.count())
                .where(QuarantinedRow.created_at >= since)
                .group_by(QuarantinedRow.kind)
            )
        ).tuples()
    )
    return DataFreshness(
        latest_candle_date=latest,
        candles_on_latest_date=on_latest,
        instruments=await InstrumentsService(session, clock).count(),
        rejected_last_7d=int(counts.get("rejected", 0)),
        flagged_last_7d=int(counts.get("flagged", 0)),
    )
```

- [ ] **Step 4: Run tests**

Run: `cd backend && uv run pytest tests/market_data/test_candle_queries.py -v && uv run mypy && uv run ruff check . && uv run ruff format --check .`
Expected: 5 passed; mypy/ruff clean.

- [ ] **Step 5: Commit**

```bash
git add backend/src/paperbull/market_data/candles/queries.py backend/src/paperbull/market_data/status.py backend/tests/market_data/test_candle_queries.py
git commit -m "feat(market_data): corporate-action adjusted candle queries and data freshness"
```

---

### Task 9: Job functions — calendar, instruments, corporate actions, EOD ingest, backfill day, session purge

**Files:**
- Create: `backend/tests/fixtures/nse/holiday_master.json`, `backend/src/paperbull/market_data/calendar/sync.py`, `backend/src/paperbull/market_data/jobs.py`, `backend/src/paperbull/accounts/jobs.py`, `backend/tests/market_data/test_calendar_sync.py`, `backend/tests/market_data/test_jobs.py`, `backend/tests/accounts/test_session_purge.py`
- Modify: `backend/src/paperbull/accounts/service.py` (add `purge_expired_sessions`)

**Interfaces:**
- Consumes: `CalendarDay`, `CalendarRow`, `load_calendar`, `upsert_days` (M0); `NseHttp`, `NotPublished`, URL helpers (Task 3); parsers (Task 4); `InstrumentsService` (Task 5); `CorporateActionsService` (Task 6); `ingest_day` (Task 7); `SkipJob` (Task 2); `AccountsService` (M0).
- Produces:
  - `paperbull.market_data.calendar.sync`: `parse_holiday_master(data: Mapping[str, Any]) -> list[CalendarDay]` (weekday holidays only), `async upsert_holidays(session: AsyncSession, days: Sequence[CalendarDay]) -> int` (never overwrites a row whose `is_trading` is true).
  - `paperbull.market_data.jobs`: `@dataclass(frozen=True) class JobDeps: http: NseHttp; clock: Clock`; `MarketJob = Callable[[AsyncSession, JobDeps, date], Awaitable[str]]`; `EOD_SOURCE = "nse_bhavcopy"`; jobs `sync_calendar`, `sync_instruments`, `sync_corporate_actions`, `eod_ingest`, `backfill_day` — all `MarketJob`.
    - `eod_ingest`: `SkipJob` on non-trading days; propagates `NotPublished` (so the job is `failed` and retried by the next schedule tick).
    - `backfill_day`: `SkipJob` on weekends and when the Bhavcopy is not published (historical holidays).
  - `AccountsService.purge_expired_sessions() -> int`; `paperbull.accounts.jobs.purge_expired_sessions(session: AsyncSession, clock: Clock) -> str`.

- [ ] **Step 1: Add the holiday fixture (real format)**

`backend/tests/fixtures/nse/holiday_master.json`:
```json
{
  "CM": [
    {"tradingDate": "15-Jan-2026", "weekDay": "Thursday", "description": "Municipal Corporation Election - Maharashtra", "morning_session": null, "evening_session": null, "Sr_no": 1},
    {"tradingDate": "26-Jan-2026", "weekDay": "Monday", "description": "Republic Day", "morning_session": null, "evening_session": null, "Sr_no": 2},
    {"tradingDate": "15-Feb-2026", "weekDay": "Sunday", "description": "Mahashivratri", "morning_session": null, "evening_session": null, "Sr_no": 3},
    {"tradingDate": "03-Mar-2026", "weekDay": "Tuesday", "description": "Holi", "morning_session": null, "evening_session": null, "Sr_no": 4}
  ],
  "FO": []
}
```

- [ ] **Step 2: Write failing tests**

`backend/tests/market_data/test_calendar_sync.py`:
```python
import json
from datetime import date, time
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.calendar.domain import CalendarDay
from paperbull.market_data.calendar.models import CalendarRow
from paperbull.market_data.calendar.repository import upsert_days
from paperbull.market_data.calendar.sync import parse_holiday_master, upsert_holidays

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "nse" / "holiday_master.json"


def test_parse_holiday_master_keeps_weekday_holidays() -> None:
    days = parse_holiday_master(json.loads(FIXTURE.read_text()))
    assert [d.day for d in days] == [date(2026, 1, 15), date(2026, 1, 26), date(2026, 3, 3)]
    assert all(not d.is_trading for d in days)
    assert days[1].note == "Republic Day"


async def test_upsert_holidays_preserves_special_sessions(db_session: AsyncSession) -> None:
    special = CalendarDay(date(2026, 3, 3), True, time(18, 0), time(19, 0), "Special session")
    await upsert_days(db_session, [special])
    days = parse_holiday_master(json.loads(FIXTURE.read_text()))
    assert await upsert_holidays(db_session, days) == 3
    await db_session.commit()
    row = await db_session.get(CalendarRow, date(2026, 3, 3))
    assert row is not None and row.is_trading and row.session_note == "Special session"
    assert (await db_session.get(CalendarRow, date(2026, 1, 26))) is not None
```

`backend/tests/market_data/test_jobs.py`:
```python
import io
import json
import zipfile
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime
from pathlib import Path

import httpx
import pytest
import respx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.calendar.models import CalendarRow
from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.corporate_actions.models import CorporateAction
from paperbull.market_data.jobs import (
    JobDeps,
    backfill_day,
    eod_ingest,
    sync_calendar,
    sync_corporate_actions,
    sync_instruments,
)
from paperbull.market_data.nse.http import NotPublished, NseHttp
from paperbull.market_data.nse.urls import (
    EQUITY_LIST_URL,
    HOLIDAY_MASTER_URL,
    bhavcopy_url,
    corporate_actions_url,
    delivery_url,
)
from paperbull.platform.clock import FakeClock
from paperbull.platform.jobs.runner import SkipJob

BACKEND = Path(__file__).resolve().parents[2]
DEMO = BACKEND / "data" / "demo"
FIX = BACKEND / "tests" / "fixtures" / "nse"
DAY = date(2026, 9, 11)


def zipped(path: Path) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(path.name, path.read_text())
    return buf.getvalue()


@pytest.fixture
async def deps(tmp_path: Path) -> AsyncIterator[JobDeps]:
    async with NseHttp(tmp_path, min_interval=0.0) as http:
        yield JobDeps(http=http, clock=FakeClock(datetime(2026, 9, 11, 13, 0, tzinfo=UTC)))


@respx.mock
async def test_sync_calendar(db_session: AsyncSession, deps: JobDeps) -> None:
    respx.get(HOLIDAY_MASTER_URL).mock(return_value=httpx.Response(200, json=json.loads((FIX / "holiday_master.json").read_text())))
    assert await sync_calendar(db_session, deps, DAY) == "holidays=3"
    assert await db_session.scalar(select(func.count()).select_from(CalendarRow)) == 3


@respx.mock
async def test_sync_instruments(db_session: AsyncSession, deps: JobDeps) -> None:
    respx.get(EQUITY_LIST_URL).mock(return_value=httpx.Response(200, content=(DEMO / "EQUITY_L.csv").read_bytes()))
    detail = await sync_instruments(db_session, deps, DAY)
    assert detail == "created=3 updated=0 symbol_changes=0 removed_from_master=0 linked_actions=0"


@respx.mock
async def test_sync_corporate_actions_uses_window(db_session: AsyncSession, deps: JobDeps) -> None:
    url = corporate_actions_url(date(2026, 8, 12), date(2026, 12, 10))
    route = respx.get(url).mock(return_value=httpx.Response(200, content=(FIX / "corporate_actions.json").read_bytes()))
    assert await sync_corporate_actions(db_session, deps, DAY) == "actions=5"
    assert route.called
    assert await db_session.scalar(select(func.count()).select_from(CorporateAction)) == 5


async def test_eod_ingest_skips_non_trading_day(db_session: AsyncSession, deps: JobDeps) -> None:
    with pytest.raises(SkipJob, match="not a trading day"):
        await eod_ingest(db_session, deps, date(2026, 9, 12))


@respx.mock
async def test_eod_ingest_writes_candles_with_delivery(db_session: AsyncSession, deps: JobDeps) -> None:
    respx.get(bhavcopy_url(DAY)).mock(return_value=httpx.Response(200, content=zipped(DEMO / "BhavCopy_NSE_CM_0_0_0_20260911_F_0000.csv")))
    respx.get(delivery_url(DAY)).mock(return_value=httpx.Response(200, content=(FIX / "sec_bhavdata_full_11092026.csv").read_bytes()))
    detail = await eod_ingest(db_session, deps, DAY)
    assert detail == "written=4 rejected=0 flagged=0 new_instruments=4 delivery_rows=4"
    assert await db_session.scalar(select(func.count()).select_from(CandleDaily)) == 4


@respx.mock
async def test_eod_ingest_without_delivery_file(db_session: AsyncSession, deps: JobDeps) -> None:
    respx.get(bhavcopy_url(DAY)).mock(return_value=httpx.Response(200, content=zipped(DEMO / "BhavCopy_NSE_CM_0_0_0_20260911_F_0000.csv")))
    respx.get(delivery_url(DAY)).mock(return_value=httpx.Response(404))
    assert (await eod_ingest(db_session, deps, DAY)).endswith("delivery_rows=0")


@respx.mock
async def test_eod_ingest_not_published_propagates(db_session: AsyncSession, deps: JobDeps) -> None:
    respx.get(bhavcopy_url(DAY)).mock(return_value=httpx.Response(404))
    with pytest.raises(NotPublished):
        await eod_ingest(db_session, deps, DAY)


@respx.mock
async def test_backfill_day_skips_weekend_and_unpublished(db_session: AsyncSession, deps: JobDeps) -> None:
    with pytest.raises(SkipJob, match="weekend"):
        await backfill_day(db_session, deps, date(2019, 1, 5))
    respx.get(bhavcopy_url(date(2019, 1, 4))).mock(return_value=httpx.Response(404))
    with pytest.raises(SkipJob, match="no bhavcopy published"):
        await backfill_day(db_session, deps, date(2019, 1, 4))


@respx.mock
async def test_backfill_day_ingests_legacy_format(db_session: AsyncSession, deps: JobDeps) -> None:
    day = date(2019, 1, 1)
    respx.get(bhavcopy_url(day)).mock(return_value=httpx.Response(200, content=zipped(FIX / "legacy_20190101.csv")))
    respx.get(delivery_url(day)).mock(return_value=httpx.Response(404))
    assert (await backfill_day(db_session, deps, day)).startswith("written=3")
```

`backend/tests/accounts/test_session_purge.py`:
```python
from datetime import UTC, datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.accounts.jobs import purge_expired_sessions
from paperbull.accounts.service import AccountsService
from paperbull.platform.clock import FakeClock


async def test_purges_only_expired_sessions(db_session: AsyncSession) -> None:
    clock = FakeClock(datetime(2026, 9, 1, 4, 0, tzinfo=UTC))
    svc = AccountsService(db_session, clock, session_ttl=timedelta(days=14))
    user = await svc.signup("a@example.com", "long enough pw")
    old = await svc.create_session(user)
    clock.advance(timedelta(days=10))
    fresh = await svc.create_session(user)
    await db_session.commit()
    clock.advance(timedelta(days=5))
    assert await purge_expired_sessions(db_session, clock) == "purged=1"
    await db_session.commit()
    assert await svc.resolve_session(old.token) is None
    assert await svc.resolve_session(fresh.token) is not None
```

- [ ] **Step 3: Run to verify failure**

Run: `cd backend && uv run pytest tests/market_data/test_calendar_sync.py tests/market_data/test_jobs.py tests/accounts/test_session_purge.py -v`
Expected: FAIL — `ModuleNotFoundError` for `paperbull.market_data.calendar.sync`, `paperbull.market_data.jobs`, `paperbull.accounts.jobs`.

- [ ] **Step 4: Implement calendar sync**

`backend/src/paperbull/market_data/calendar/sync.py`:
```python
from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.calendar.domain import CalendarDay
from paperbull.market_data.calendar.models import CalendarRow
from paperbull.market_data.nse.parsers import parse_nse_date


def parse_holiday_master(data: Mapping[str, Any]) -> list[CalendarDay]:
    days: list[CalendarDay] = []
    for entry in data.get("CM", []):
        day = parse_nse_date(str(entry["tradingDate"]))
        if day.weekday() >= 5:
            continue
        days.append(CalendarDay(day, False, note=str(entry.get("description") or "").strip()))
    return days


async def upsert_holidays(session: AsyncSession, days: Sequence[CalendarDay]) -> int:
    if not days:
        return 0
    stmt = insert(CalendarRow).values(
        [{"day": d.day, "is_trading": False, "session_note": d.note} for d in days]
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=[CalendarRow.day],
        set_={"session_note": stmt.excluded.session_note},
        where=CalendarRow.is_trading.is_(False),
    )
    await session.execute(stmt)
    return len(days)
```

- [ ] **Step 5: Implement market data jobs**

`backend/src/paperbull/market_data/jobs.py`:
```python
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.calendar.repository import load_calendar
from paperbull.market_data.calendar.sync import parse_holiday_master, upsert_holidays
from paperbull.market_data.candles.ingest import ingest_day
from paperbull.market_data.corporate_actions.service import CorporateActionsService
from paperbull.market_data.instruments.service import InstrumentsService
from paperbull.market_data.nse.http import NotPublished, NseHttp
from paperbull.market_data.nse.parsers import (
    DeliveryRow,
    parse_bhavcopy,
    parse_delivery,
    parse_equity_list,
)
from paperbull.market_data.nse.urls import (
    EQUITY_LIST_URL,
    HOLIDAY_MASTER_URL,
    bhavcopy_url,
    corporate_actions_url,
    delivery_url,
)
from paperbull.platform.clock import Clock
from paperbull.platform.jobs.runner import SkipJob

EOD_SOURCE = "nse_bhavcopy"


@dataclass(frozen=True)
class JobDeps:
    http: NseHttp
    clock: Clock


MarketJob = Callable[[AsyncSession, JobDeps, date], Awaitable[str]]


async def sync_calendar(session: AsyncSession, deps: JobDeps, day: date) -> str:
    data = await deps.http.get_json(HOLIDAY_MASTER_URL)
    if not isinstance(data, dict):
        raise ValueError("unexpected holiday-master payload")
    count = await upsert_holidays(session, parse_holiday_master(data))
    return f"holidays={count}"


async def sync_instruments(session: AsyncSession, deps: JobDeps, day: date) -> str:
    text = (await deps.http.get_bytes(EQUITY_LIST_URL, cache=False)).decode("utf-8-sig")
    result = await InstrumentsService(session, deps.clock).sync_equity_master(
        parse_equity_list(text), day
    )
    linked = await CorporateActionsService(session, deps.clock).link_instruments()
    return (
        f"created={result.created} updated={result.updated} "
        f"symbol_changes={result.symbol_changes} "
        f"removed_from_master={result.removed_from_master} linked_actions={linked}"
    )


async def sync_corporate_actions(session: AsyncSession, deps: JobDeps, day: date) -> str:
    records = await deps.http.get_json(
        corporate_actions_url(day - timedelta(days=30), day + timedelta(days=90))
    )
    if not isinstance(records, list):
        raise ValueError("unexpected corporate actions payload")
    count = await CorporateActionsService(session, deps.clock).upsert_from_nse(records)
    return f"actions={count}"


async def _ingest(session: AsyncSession, deps: JobDeps, day: date, *, missing_is_skip: bool) -> str:
    try:
        data = await deps.http.get_bytes(bhavcopy_url(day), cache=True)
    except NotPublished:
        if missing_is_skip:
            raise SkipJob(f"no bhavcopy published for {day}") from None
        raise
    parsed = parse_bhavcopy(day, data)
    try:
        raw: bytes | None = await deps.http.get_bytes(delivery_url(day), cache=True)
    except NotPublished:
        raw = None
    delivery: dict[tuple[str, str], DeliveryRow] = (
        parse_delivery(raw.decode("utf-8-sig")) if raw is not None else {}
    )
    result = await ingest_day(session, deps.clock, day, parsed, delivery, EOD_SOURCE)
    await CorporateActionsService(session, deps.clock).link_instruments()
    return f"{result.summary()} delivery_rows={len(delivery)}"


async def eod_ingest(session: AsyncSession, deps: JobDeps, day: date) -> str:
    calendar = await load_calendar(session)
    if not calendar.is_trading_day(day):
        raise SkipJob(f"{day} is not a trading day")
    return await _ingest(session, deps, day, missing_is_skip=False)


async def backfill_day(session: AsyncSession, deps: JobDeps, day: date) -> str:
    if day.weekday() >= 5:
        raise SkipJob(f"{day} is a weekend")
    return await _ingest(session, deps, day, missing_is_skip=True)
```

- [ ] **Step 6: Implement session purge**

Add to `AccountsService` in `backend/src/paperbull/accounts/service.py` (after `revoke_session`):
```python
    async def purge_expired_sessions(self) -> int:
        result = cast(
            "CursorResult[Any]",
            await self._db.execute(
                delete(UserSession).where(UserSession.expires_at <= self._clock.now())
            ),
        )
        return result.rowcount or 0
```
and add imports `from typing import Any, cast` and `from sqlalchemy.engine import CursorResult`.

`backend/src/paperbull/accounts/jobs.py`:
```python
from datetime import timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.accounts.service import AccountsService
from paperbull.platform.clock import Clock


async def purge_expired_sessions(session: AsyncSession, clock: Clock) -> str:
    # session_ttl is irrelevant for purging; expiry is stored per session row.
    purged = await AccountsService(session, clock, timedelta(0)).purge_expired_sessions()
    return f"purged={purged}"
```

- [ ] **Step 7: Run tests**

Run: `cd backend && uv run pytest tests/market_data/test_calendar_sync.py tests/market_data/test_jobs.py tests/accounts/test_session_purge.py -v && uv run mypy && uv run ruff check . && uv run ruff format --check .`
Expected: 12 passed; mypy/ruff clean. (Reformat the long `respx...mock(...)` lines in `test_jobs.py` with `uv run ruff format` if the format check fails.)

- [ ] **Step 8: Commit**

```bash
git add backend/tests/fixtures/nse/holiday_master.json backend/src/paperbull/market_data/calendar/sync.py backend/src/paperbull/market_data/jobs.py backend/src/paperbull/accounts backend/tests/market_data/test_calendar_sync.py backend/tests/market_data/test_jobs.py backend/tests/accounts/test_session_purge.py
git commit -m "feat(market_data): add EOD ingest, backfill-day, calendar/instrument/action sync and session purge jobs"
```

---

### Task 10: Celery worker + Beat schedule, backfill CLI, demo seed CLI

**Files:**
- Modify: `backend/pyproject.toml` + `backend/uv.lock` (add `celery[redis]>=5.6`; mypy overrides), `docker-compose.yml` (worker, beat), `Makefile` (dev-worker, dev-beat, seed-demo, backfill)
- Create: `backend/src/paperbull/worker/__init__.py`, `backend/src/paperbull/worker/celery_app.py`, `backend/src/paperbull/worker/runtime.py`, `backend/src/paperbull/worker/tasks.py`, `backend/src/paperbull/market_data/backfill.py`, `backend/src/paperbull/market_data/demo_seed.py`, `backend/tests/worker/__init__.py`, `backend/tests/worker/test_worker.py`, `backend/tests/market_data/test_backfill_and_demo.py`

**Interfaces:**
- Consumes: `run_job`, `JobOutcome`, `JobStatus` (Task 2); `NseHttp` (Task 3); parsers (Task 4); `InstrumentsService` (Task 5); `CorporateActionsService` (Task 6); `ingest_day` (Task 7); `JobDeps`, `MarketJob`, jobs, `EOD_SOURCE` (Task 9); `accounts.jobs.purge_expired_sessions` (Task 9); `upsert_days`, `parse_calendar_yaml` (M0); `Settings` (Task 1).
- Produces:
  - `paperbull.worker.celery_app.celery_app: Celery` (broker `Settings.celery_broker_url`, timezone `Asia/Kolkata`) and `BEAT_SCHEDULE` with entries: `calendar-sync-weekly` (Mon 07:00), `corporate-actions-daily` (07:30), `instruments-daily` (08:00), `eod-ingest-1830` (18:30), `eod-ingest-retries` (:00 and :30, 19–22h), `eod-ingest-2300` (23:00), `purge-sessions-daily` (03:15).
  - `paperbull.worker.tasks.JOBS: dict[str, MarketJob]` keyed `calendar_sync, corporate_actions_sync, instruments_sync, eod_ingest, purge_sessions`; Celery tasks named `paperbull.<job name>`.
  - `paperbull.worker.runtime.run_scheduled(job_name: str, job: MarketJob, *, day: date | None = None, settings: Settings | None = None, clock: Clock | None = None) -> JobOutcome` — trading date defaults to today in IST.
  - `paperbull.market_data.backfill`: `@dataclass(frozen=True) class BackfillSummary: succeeded: int; skipped: int; failed: int; already_done: int`; `async run_backfill(sm, clock, http, start: date, end: date, *, include_reference_data: bool) -> BackfillSummary`; CLI `python -m paperbull.market_data.backfill [--start YYYY-MM-DD] [--end YYYY-MM-DD] [--skip-reference-data]` (defaults: end = today IST, start = end − 10 years).
  - `paperbull.market_data.demo_seed`: `async seed_demo(sm, clock) -> list[JobOutcome]`; CLI `python -m paperbull.market_data.demo_seed` (offline: 2026 calendar, `data/demo/EQUITY_L.csv`, three demo Bhavcopy days recorded as `eod_ingest` job runs).

- [ ] **Step 1: Add Celery and typing config**

Run: `cd backend && uv add "celery[redis]>=5.6"`

Append to `backend/pyproject.toml`:
```toml
[[tool.mypy.overrides]]
module = ["celery.*", "kombu.*"]
ignore_missing_imports = true

[[tool.mypy.overrides]]
module = ["paperbull.worker.*"]
disallow_untyped_decorators = false
disallow_any_unimported = false
```

- [ ] **Step 2: Write failing tests**

`backend/tests/worker/__init__.py`: empty.

`backend/tests/worker/test_worker.py`:
```python
from datetime import UTC, date, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.config import Settings
from paperbull.market_data.jobs import JobDeps
from paperbull.platform.clock import FakeClock
from paperbull.platform.jobs.models import JobRun
from paperbull.platform.jobs.runner import JobStatus
from paperbull.worker.celery_app import BEAT_SCHEDULE, celery_app
from paperbull.worker.runtime import run_scheduled
from paperbull.worker.tasks import JOBS


def test_every_job_has_a_registered_task_and_schedule() -> None:
    scheduled = {entry["task"] for entry in BEAT_SCHEDULE.values()}
    assert scheduled == {f"paperbull.{name}" for name in JOBS}
    for task_name in scheduled:
        assert task_name in celery_app.tasks


def test_eod_ingest_retries_until_2300_ist() -> None:
    assert celery_app.conf.timezone == "Asia/Kolkata"
    retries = BEAT_SCHEDULE["eod-ingest-retries"]["schedule"]
    assert retries.hour == set(range(19, 23)) and retries.minute == {0, 30}
    assert BEAT_SCHEDULE["eod-ingest-1830"]["schedule"].hour == {18}
    assert BEAT_SCHEDULE["eod-ingest-2300"]["schedule"].hour == {23}


async def test_run_scheduled_records_job_for_ist_date(settings: Settings, db_session: AsyncSession) -> None:
    clock = FakeClock(datetime(2026, 9, 15, 20, 0, tzinfo=UTC))  # 01:30 IST on the 16th
    seen: list[date] = []

    async def job(session: AsyncSession, deps: JobDeps, day: date) -> str:
        seen.append(day)
        assert deps.clock is clock
        return "done"

    outcome = await run_scheduled("demo_job", job, settings=settings, clock=clock)
    assert outcome.status is JobStatus.SUCCEEDED and seen == [date(2026, 9, 16)]
    row = await db_session.scalar(select(JobRun).where(JobRun.job_name == "demo_job"))
    assert row is not None and row.trading_date == date(2026, 9, 16)
```

`backend/tests/market_data/test_backfill_and_demo.py`:
```python
import io
import zipfile
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime
from pathlib import Path

import httpx
import pytest
import respx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from paperbull.market_data.backfill import BackfillSummary, run_backfill
from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.demo_seed import seed_demo
from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.nse.http import NseHttp
from paperbull.market_data.nse.urls import bhavcopy_url, delivery_url
from paperbull.platform.clock import FakeClock
from paperbull.platform.db import make_engine, make_sessionmaker
from paperbull.platform.jobs.runner import JobStatus
from tests.conftest import PgUrls

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "nse"
CLOCK = FakeClock(datetime(2026, 9, 15, 13, 0, tzinfo=UTC))


@pytest.fixture
async def sm(pg_urls: PgUrls, db_session: AsyncSession) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = make_engine(pg_urls.async_url)
    yield make_sessionmaker(engine)
    await engine.dispose()


def legacy_zip() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("cm01JAN2019bhav.csv", (FIX / "legacy_20190101.csv").read_text())
    return buf.getvalue()


@respx.mock
async def test_backfill_counts_and_is_resumable(sm: async_sessionmaker[AsyncSession], tmp_path: Path) -> None:
    respx.get(bhavcopy_url(date(2019, 1, 1))).mock(return_value=httpx.Response(200, content=legacy_zip()))
    for day in (2, 3, 4):
        respx.get(bhavcopy_url(date(2019, 1, day))).mock(return_value=httpx.Response(404))
    respx.get(delivery_url(date(2019, 1, 1))).mock(return_value=httpx.Response(404))

    async with NseHttp(tmp_path, min_interval=0.0) as http:
        first = await run_backfill(sm, CLOCK, http, date(2019, 1, 1), date(2019, 1, 6), include_reference_data=False)
        again = await run_backfill(sm, CLOCK, http, date(2019, 1, 1), date(2019, 1, 6), include_reference_data=False)

    assert first == BackfillSummary(succeeded=1, skipped=5, failed=0, already_done=0)
    assert again == BackfillSummary(succeeded=0, skipped=0, failed=0, already_done=6)
    async with sm() as s:
        assert await s.scalar(select(func.count()).select_from(CandleDaily)) == 3


async def test_demo_seed_is_offline_and_idempotent(sm: async_sessionmaker[AsyncSession]) -> None:
    outcomes = await seed_demo(sm, CLOCK)
    assert [(o.trading_date, o.status) for o in outcomes] == [
        (date(2026, 9, 9), JobStatus.SUCCEEDED),
        (date(2026, 9, 10), JobStatus.SUCCEEDED),
        (date(2026, 9, 11), JobStatus.SUCCEEDED),
    ]
    again = await seed_demo(sm, CLOCK)
    assert all(not o.ran for o in again)
    async with sm() as s:
        assert await s.scalar(select(func.count()).select_from(CandleDaily)) == 12
        reliance = await s.scalar(select(Instrument).where(Instrument.symbol == "RELIANCE"))
        assert reliance is not None and reliance.name == "Reliance Industries Limited"
```

- [ ] **Step 3: Run to verify failure**

Run: `cd backend && uv run pytest tests/worker tests/market_data/test_backfill_and_demo.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'paperbull.worker'` / `paperbull.market_data.backfill`.

- [ ] **Step 4: Implement worker runtime, app, tasks**

`backend/src/paperbull/worker/__init__.py`: empty.

`backend/src/paperbull/worker/runtime.py`:
```python
from datetime import date
from functools import partial

from paperbull.config import Settings, get_settings
from paperbull.market_data.jobs import JobDeps, MarketJob
from paperbull.market_data.nse.http import NseHttp
from paperbull.platform.clock import IST, Clock, SystemClock
from paperbull.platform.db import make_engine, make_sessionmaker
from paperbull.platform.jobs.runner import JobOutcome, run_job


async def run_scheduled(
    job_name: str,
    job: MarketJob,
    *,
    day: date | None = None,
    settings: Settings | None = None,
    clock: Clock | None = None,
) -> JobOutcome:
    settings = settings or get_settings()
    clock = clock or SystemClock()
    trading_date = day or clock.now().astimezone(IST).date()
    engine = make_engine(settings.database_url)
    try:
        async with NseHttp(settings.cache_dir, min_interval=settings.nse_min_interval_seconds) as http:
            deps = JobDeps(http=http, clock=clock)
            return await run_job(
                make_sessionmaker(engine),
                clock,
                job_name,
                trading_date,
                partial(job, deps=deps, day=trading_date),
            )
    finally:
        await engine.dispose()
```
(`MarketJob` functions are declared `(session, deps, day)`; calling `partial(job, deps=..., day=...)(session)` passes `session` positionally.)

`backend/src/paperbull/worker/celery_app.py`:
```python
from typing import Any

from celery import Celery
from celery.schedules import crontab
from celery.signals import setup_logging

from paperbull.config import get_settings
from paperbull.platform.logging import configure_logging

BEAT_SCHEDULE: dict[str, dict[str, Any]] = {
    "calendar-sync-weekly": {
        "task": "paperbull.calendar_sync",
        "schedule": crontab(minute=0, hour=7, day_of_week="mon"),
    },
    "corporate-actions-daily": {
        "task": "paperbull.corporate_actions_sync",
        "schedule": crontab(minute=30, hour=7),
    },
    "instruments-daily": {"task": "paperbull.instruments_sync", "schedule": crontab(minute=0, hour=8)},
    "eod-ingest-1830": {"task": "paperbull.eod_ingest", "schedule": crontab(minute=30, hour=18)},
    "eod-ingest-retries": {
        "task": "paperbull.eod_ingest",
        "schedule": crontab(minute="0,30", hour="19-22"),
    },
    "eod-ingest-2300": {"task": "paperbull.eod_ingest", "schedule": crontab(minute=0, hour=23)},
    "purge-sessions-daily": {"task": "paperbull.purge_sessions", "schedule": crontab(minute=15, hour=3)},
}


def create_celery() -> Celery:
    settings = get_settings()
    app = Celery("paperbull", broker=settings.celery_broker_url, include=["paperbull.worker.tasks"])
    app.conf.update(
        timezone="Asia/Kolkata",
        enable_utc=True,
        task_acks_late=True,
        worker_prefetch_multiplier=1,
        task_ignore_result=True,
        broker_connection_retry_on_startup=True,
        beat_schedule=BEAT_SCHEDULE,
    )
    return app


celery_app = create_celery()


@setup_logging.connect
def _configure_logging(**_: Any) -> None:
    configure_logging(get_settings().log_level)
```

`backend/src/paperbull/worker/tasks.py`:
```python
import asyncio
from datetime import date

from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.accounts.jobs import purge_expired_sessions
from paperbull.market_data.jobs import (
    JobDeps,
    MarketJob,
    eod_ingest,
    sync_calendar,
    sync_corporate_actions,
    sync_instruments,
)
from paperbull.worker.celery_app import celery_app
from paperbull.worker.runtime import run_scheduled


async def _purge_sessions(session: AsyncSession, deps: JobDeps, day: date) -> str:
    return await purge_expired_sessions(session, deps.clock)


JOBS: dict[str, MarketJob] = {
    "calendar_sync": sync_calendar,
    "corporate_actions_sync": sync_corporate_actions,
    "instruments_sync": sync_instruments,
    "eod_ingest": eod_ingest,
    "purge_sessions": _purge_sessions,
}


def _run(job_name: str) -> str:
    outcome = asyncio.run(run_scheduled(job_name, JOBS[job_name]))
    return f"{outcome.status}: {outcome.detail}"


@celery_app.task(name="paperbull.calendar_sync")
def calendar_sync_task() -> str:
    return _run("calendar_sync")


@celery_app.task(name="paperbull.corporate_actions_sync")
def corporate_actions_sync_task() -> str:
    return _run("corporate_actions_sync")


@celery_app.task(name="paperbull.instruments_sync")
def instruments_sync_task() -> str:
    return _run("instruments_sync")


@celery_app.task(name="paperbull.eod_ingest")
def eod_ingest_task() -> str:
    return _run("eod_ingest")


@celery_app.task(name="paperbull.purge_sessions")
def purge_sessions_task() -> str:
    return _run("purge_sessions")
```

- [ ] **Step 5: Implement backfill and demo seed CLIs**

`backend/src/paperbull/market_data/backfill.py`:
```python
import argparse
import asyncio
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, timedelta
from functools import partial

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from paperbull.config import get_settings
from paperbull.market_data.corporate_actions.service import CorporateActionsService
from paperbull.market_data.jobs import JobDeps, backfill_day, sync_instruments
from paperbull.market_data.nse.http import NseHttp
from paperbull.market_data.nse.urls import corporate_actions_url
from paperbull.platform.clock import IST, Clock, SystemClock
from paperbull.platform.db import make_engine, make_sessionmaker
from paperbull.platform.jobs.runner import JobStatus, run_job
from paperbull.platform.logging import configure_logging


@dataclass(frozen=True)
class BackfillSummary:
    succeeded: int
    skipped: int
    failed: int
    already_done: int


def _days(start: date, end: date) -> Iterator[date]:
    day = start
    while day <= end:
        yield day
        day += timedelta(days=1)


async def _actions_range(session: AsyncSession, deps: JobDeps, start: date, end: date) -> str:
    records = await deps.http.get_json(corporate_actions_url(start, end))
    if not isinstance(records, list):
        raise ValueError("unexpected corporate actions payload")
    return f"actions={await CorporateActionsService(session, deps.clock).upsert_from_nse(records)}"


async def run_backfill(
    sm: async_sessionmaker[AsyncSession],
    clock: Clock,
    http: NseHttp,
    start: date,
    end: date,
    *,
    include_reference_data: bool,
) -> BackfillSummary:
    deps = JobDeps(http=http, clock=clock)
    if include_reference_data:
        today = clock.now().astimezone(IST).date()
        await run_job(sm, clock, "instruments_sync", today, partial(sync_instruments, deps=deps, day=today))
        for year in range(start.year, end.year + 1):
            window = (max(start, date(year, 1, 1)), min(end, date(year, 12, 31)))
            await run_job(
                sm, clock, "corporate_actions_backfill", date(year, 1, 1),
                partial(_actions_range, deps=deps, start=window[0], end=window[1]),
            )
    counts = {JobStatus.SUCCEEDED: 0, JobStatus.SKIPPED: 0, JobStatus.FAILED: 0}
    already_done = 0
    for day in _days(start, end):
        outcome = await run_job(sm, clock, "bhavcopy_backfill", day, partial(backfill_day, deps=deps, day=day))
        if not outcome.ran:
            already_done += 1
        elif outcome.status in counts:
            counts[outcome.status] += 1
        print(f"{day} {outcome.status} {outcome.detail}", flush=True)
    return BackfillSummary(
        counts[JobStatus.SUCCEEDED], counts[JobStatus.SKIPPED], counts[JobStatus.FAILED], already_done
    )


async def _main(start: date, end: date, include_reference_data: bool) -> BackfillSummary:
    settings = get_settings()
    engine = make_engine(settings.database_url)
    try:
        async with NseHttp(settings.cache_dir, min_interval=settings.nse_min_interval_seconds) as http:
            return await run_backfill(
                make_sessionmaker(engine), SystemClock(), http, start, end,
                include_reference_data=include_reference_data,
            )
    finally:
        await engine.dispose()


def main() -> None:
    today = SystemClock().now().astimezone(IST).date()
    parser = argparse.ArgumentParser(description="Backfill NSE daily candles")
    parser.add_argument("--start", type=date.fromisoformat, default=today - timedelta(days=3652))
    parser.add_argument("--end", type=date.fromisoformat, default=today)
    parser.add_argument("--skip-reference-data", action="store_true")
    args = parser.parse_args()
    configure_logging(get_settings().log_level)
    summary = asyncio.run(_main(args.start, args.end, not args.skip_reference_data))
    print(summary)


if __name__ == "__main__":
    main()
```
`backend/src/paperbull/market_data/demo_seed.py`:
```python
import asyncio
from datetime import date
from functools import partial
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from paperbull.config import get_settings
from paperbull.market_data.calendar.repository import parse_calendar_yaml, upsert_days
from paperbull.market_data.candles.ingest import ingest_day
from paperbull.market_data.instruments.service import InstrumentsService
from paperbull.market_data.jobs import EOD_SOURCE
from paperbull.market_data.nse.parsers import ParsedBhavcopy, parse_equity_list, parse_udiff
from paperbull.platform.clock import Clock, SystemClock
from paperbull.platform.db import make_engine, make_sessionmaker
from paperbull.platform.jobs.runner import JobOutcome, run_job

BACKEND_ROOT = Path(__file__).resolve().parents[3]
DEMO_DIR = BACKEND_ROOT / "data" / "demo"
CALENDAR_FILE = BACKEND_ROOT / "data" / "nse_calendar_2026.yaml"
MASTER_AS_OF = date(2026, 9, 11)


def _read_demo_files() -> tuple[str, str, list[str]]:
    bhavcopies = [p.read_text() for p in sorted(DEMO_DIR.glob("BhavCopy_NSE_CM_*.csv"))]
    return CALENDAR_FILE.read_text(), (DEMO_DIR / "EQUITY_L.csv").read_text(), bhavcopies


async def _ingest(session: AsyncSession, *, clock: Clock, day: date, parsed: ParsedBhavcopy) -> str:
    return (await ingest_day(session, clock, day, parsed, {}, EOD_SOURCE)).summary()


async def seed_demo(sm: async_sessionmaker[AsyncSession], clock: Clock) -> list[JobOutcome]:
    calendar_text, master_text, bhavcopies = await asyncio.to_thread(_read_demo_files)
    async with sm() as session:
        await upsert_days(session, parse_calendar_yaml(calendar_text))
        await InstrumentsService(session, clock).sync_equity_master(
            parse_equity_list(master_text), MASTER_AS_OF
        )
        await session.commit()
    outcomes: list[JobOutcome] = []
    for text in bhavcopies:
        parsed = parse_udiff(text)
        day = parsed.rows[0].trade_date
        outcomes.append(
            await run_job(sm, clock, "eod_ingest", day, partial(_ingest, clock=clock, day=day, parsed=parsed))
        )
    return outcomes


async def _main() -> list[JobOutcome]:
    engine = make_engine(get_settings().database_url)
    try:
        return await seed_demo(make_sessionmaker(engine), SystemClock())
    finally:
        await engine.dispose()


def main() -> None:
    for outcome in asyncio.run(_main()):
        print(f"{outcome.trading_date} {outcome.status} {outcome.detail}")


if __name__ == "__main__":
    main()
```

- [ ] **Step 6: Compose services and Make targets**

Add to `docker-compose.yml` under `services:` (after `api`):
```yaml
  worker:
    build: ./backend
    env_file: .env
    environment:
      PAPERBULL_DATABASE_URL: postgresql+asyncpg://paperbull:paperbull@postgres:5432/paperbull
      PAPERBULL_REDIS_URL: redis://redis:6379/0
      PAPERBULL_CELERY_BROKER_URL: redis://redis:6379/1
    command: ["uv", "run", "--no-dev", "celery", "-A", "paperbull.worker.celery_app", "worker", "-l", "INFO", "--concurrency", "2"]
    volumes: [nsecache:/app/var/cache]
    depends_on:
      postgres: {condition: service_healthy}
      redis: {condition: service_healthy}
    profiles: ["full"]

  beat:
    build: ./backend
    env_file: .env
    environment:
      PAPERBULL_CELERY_BROKER_URL: redis://redis:6379/1
    command: ["uv", "run", "--no-dev", "celery", "-A", "paperbull.worker.celery_app", "beat", "-l", "INFO", "--schedule", "/tmp/celerybeat-schedule"]
    depends_on:
      redis: {condition: service_healthy}
    profiles: ["full"]
```
and add `nsecache:` under the top-level `volumes:` key.

Add to `.env.example`:
```dotenv
# Celery broker (separate Redis DB from app data)
PAPERBULL_CELERY_BROKER_URL=redis://localhost:6379/1
PAPERBULL_LOG_LEVEL=INFO
# Minimum seconds between NSE requests
PAPERBULL_NSE_MIN_INTERVAL_SECONDS=0.5
```

In `Makefile`, add the new names to `.PHONY` and these targets:
```makefile
dev-worker: up
	cd backend && uv run celery -A paperbull.worker.celery_app worker -l INFO --concurrency 2

dev-beat: up
	cd backend && uv run celery -A paperbull.worker.celery_app beat -l INFO --schedule var/celerybeat-schedule

seed-demo: up
	cd backend && uv run alembic upgrade head && uv run python -m paperbull.market_data.demo_seed

backfill: up
	cd backend && uv run alembic upgrade head && \
	uv run python -m paperbull.market_data.backfill $(if $(START),--start $(START)) $(if $(END),--end $(END))
```

- [ ] **Step 7: Run tests**

Run: `cd backend && uv run pytest tests/worker tests/market_data/test_backfill_and_demo.py -v && uv run mypy && uv run ruff check . && uv run ruff format --check .`
Expected: 5 passed; mypy/ruff clean. If Celery's `crontab.hour`/`.minute` attributes are exposed under different names in the installed version, assert on `crontab._orig_hour`/`_orig_minute` strings instead and note it in the report.

- [ ] **Step 8: Smoke-run worker and beat (local)**

Run: `make seed-demo` (expect three `succeeded` lines), then in two terminals `make dev-worker` and `make dev-beat`; confirm both start without errors and the worker lists the 5 `paperbull.*` tasks. Stop both. Optionally run a one-day real backfill: `make backfill START=2026-09-11 END=2026-09-11` (network) and confirm `succeeded`.

- [ ] **Step 9: Commit**

```bash
git add backend/pyproject.toml backend/uv.lock docker-compose.yml .env.example Makefile backend/src/paperbull/worker backend/src/paperbull/market_data/backfill.py backend/src/paperbull/market_data/demo_seed.py backend/tests/worker backend/tests/market_data/test_backfill_and_demo.py
git commit -m "feat(worker): celery worker + beat schedule, backfill and demo seed commands"
```

---

### Task 11: Market data and system status API, OpenAPI export

**Files:**
- Create: `backend/src/paperbull/market_data/errors.py`, `backend/src/paperbull/market_data/routes.py`, `backend/src/paperbull/api/system_routes.py`, `backend/scripts/export_openapi.py`, `backend/tests/api/test_market_data_api.py`, `backend/tests/api/test_system_api.py`
- Modify: `backend/src/paperbull/api/deps.py` (add `ClockDep`, `Authed`), `backend/src/paperbull/api/app.py` (include routers)

**Interfaces:**
- Consumes: `DbSession`, `current_session`, `get_clock` (M0 deps); `InstrumentsService` (Task 5); `load_candles` (Task 8); `data_freshness` (Task 8); `latest_runs` (Task 2); `seed_demo` (Task 10); fixture `api` and helper `signup` (M0 `tests/api/conftest.py`).
- Produces (all require a session; 401 envelope otherwise):
  - `GET /api/v1/instruments?search=<1..40 chars>&limit=<1..50, default 20>` → `list[InstrumentOut]`
  - `GET /api/v1/instruments/{id}` → `InstrumentOut`; 404 code `instrument_not_found`
  - `GET /api/v1/instruments/{id}/candles?from=YYYY-MM-DD&to=YYYY-MM-DD&adjusted=true` → `CandlesOut`; defaults `to` = today IST, `from` = `to` − 365 days; 422 code `invalid_range` when `from > to` or span > 12 years (4,392 days)
  - `GET /api/v1/system/status` → `SystemStatusOut`
  - Schemas (names matter — the frontend generates types from them):
    - `InstrumentOut {id:int, isin:str, symbol:str, name:str, series:str, is_sme:bool, is_t2t:bool, in_equity_master:bool, last_traded_on:date|null}`
    - `CandleOut {trade_date:date, open:Decimal, high:Decimal, low:Decimal, close:Decimal, volume:int, delivery_pct:Decimal|null}`
    - `CandlesOut {instrument_id:int, adjusted:bool, start:date, end:date, candles:list[CandleOut]}`
    - `JobRunOut {job_name, trading_date, status, attempts, started_at, finished_at|null, detail}`
    - `DataFreshnessOut {latest_candle_date|null, candles_on_latest_date, instruments, rejected_last_7d, flagged_last_7d}`
    - `SystemStatusOut {server_time:datetime, jobs:list[JobRunOut], data:DataFreshnessOut}`
  - `api.deps`: `ClockDep = Annotated[Clock, Depends(get_clock)]`, `Authed = Annotated[SessionContext, Depends(current_session)]`.
  - `python scripts/export_openapi.py <path>` writes the OpenAPI JSON (sorted keys, 2-space indent, trailing newline).

- [ ] **Step 1: Write failing tests**

`backend/tests/api/test_market_data_api.py`:
```python
from sqlalchemy import select

from paperbull.market_data.demo_seed import seed_demo
from paperbull.market_data.instruments.models import Instrument
from tests.api.conftest import ApiHarness, signup


async def _seeded(api: ApiHarness) -> int:
    await seed_demo(api.app.state.sessionmaker, api.clock)
    await signup(api.client, "a@example.com")
    async with api.app.state.sessionmaker() as s:
        reliance = await s.scalar(select(Instrument).where(Instrument.symbol == "RELIANCE"))
        assert reliance is not None
        return reliance.id


async def test_requires_login(api: ApiHarness) -> None:
    resp = await api.client.get("/api/v1/instruments", params={"search": "rel"})
    assert resp.status_code == 401 and resp.json()["error"]["code"] == "not_authenticated"


async def test_search(api: ApiHarness) -> None:
    reliance_id = await _seeded(api)
    resp = await api.client.get("/api/v1/instruments", params={"search": "rel"})
    assert resp.status_code == 200
    assert resp.json() == [
        {
            "id": reliance_id, "isin": "INE002A01018", "symbol": "RELIANCE",
            "name": "Reliance Industries Limited", "series": "EQ", "is_sme": False,
            "is_t2t": False, "in_equity_master": True, "last_traded_on": "2026-09-11",
        }
    ]


async def test_search_requires_query(api: ApiHarness) -> None:
    await _seeded(api)
    resp = await api.client.get("/api/v1/instruments")
    assert resp.status_code == 422 and resp.json()["error"]["code"] == "validation_error"


async def test_instrument_not_found(api: ApiHarness) -> None:
    await _seeded(api)
    resp = await api.client.get("/api/v1/instruments/999999")
    assert resp.status_code == 404 and resp.json()["error"]["code"] == "instrument_not_found"


async def test_candles_default_range(api: ApiHarness) -> None:
    reliance_id = await _seeded(api)
    resp = await api.client.get(f"/api/v1/instruments/{reliance_id}/candles")
    assert resp.status_code == 200
    body = resp.json()
    assert (body["start"], body["end"], body["adjusted"]) == ("2025-09-15", "2026-09-15", True)
    assert [c["trade_date"] for c in body["candles"]] == ["2026-09-09", "2026-09-10", "2026-09-11"]
    last = body["candles"][-1]
    assert float(last["close"]) == 1257.5 and last["volume"] == 8777736


async def test_candles_invalid_range(api: ApiHarness) -> None:
    reliance_id = await _seeded(api)
    resp = await api.client.get(
        f"/api/v1/instruments/{reliance_id}/candles", params={"from": "2026-09-12", "to": "2026-09-01"}
    )
    assert resp.status_code == 422 and resp.json()["error"]["code"] == "invalid_range"
    too_long = await api.client.get(
        f"/api/v1/instruments/{reliance_id}/candles", params={"from": "2010-01-01", "to": "2026-09-01"}
    )
    assert too_long.json()["error"]["code"] == "invalid_range"
```

`backend/tests/api/test_system_api.py`:
```python
from paperbull.market_data.demo_seed import seed_demo
from tests.api.conftest import ApiHarness, signup


async def test_system_status_requires_login(api: ApiHarness) -> None:
    assert (await api.client.get("/api/v1/system/status")).status_code == 401


async def test_system_status_reports_jobs_and_data(api: ApiHarness) -> None:
    await seed_demo(api.app.state.sessionmaker, api.clock)
    await signup(api.client, "a@example.com")
    resp = await api.client.get("/api/v1/system/status")
    assert resp.status_code == 200
    body = resp.json()
    assert body["server_time"].startswith("2026-09-15T04:00")
    [eod] = [job for job in body["jobs"] if job["job_name"] == "eod_ingest"]
    assert (eod["trading_date"], eod["status"], eod["attempts"]) == ("2026-09-11", "succeeded", 1)
    assert body["data"] == {
        "latest_candle_date": "2026-09-11", "candles_on_latest_date": 4, "instruments": 4,
        "rejected_last_7d": 0, "flagged_last_7d": 0,
    }
```

- [ ] **Step 2: Run to verify failure**

Run: `cd backend && uv run pytest tests/api/test_market_data_api.py tests/api/test_system_api.py -v`
Expected: FAIL — 404s (routes not registered) or import errors.

- [ ] **Step 3: Implement errors, deps aliases, routes**

`backend/src/paperbull/market_data/errors.py`:
```python
from paperbull.platform.errors import DomainError


class InstrumentNotFound(DomainError):
    code, status_code = "instrument_not_found", 404


class InvalidDateRange(DomainError):
    code, status_code = "invalid_range", 422
```

Append to `backend/src/paperbull/api/deps.py`:
```python
ClockDep = Annotated[Clock, Depends(get_clock)]
Authed = Annotated[SessionContext, Depends(current_session)]
```

`backend/src/paperbull/market_data/routes.py`:
```python
from datetime import date, timedelta
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Query
from pydantic import BaseModel, ConfigDict

from paperbull.api.deps import Authed, ClockDep, DbSession
from paperbull.market_data.candles.queries import load_candles
from paperbull.market_data.errors import InstrumentNotFound, InvalidDateRange
from paperbull.market_data.instruments.service import InstrumentsService
from paperbull.platform.clock import IST

router = APIRouter(tags=["market-data"])
MAX_RANGE_DAYS = 366 * 12


class InstrumentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    isin: str
    symbol: str
    name: str
    series: str
    is_sme: bool
    is_t2t: bool
    in_equity_master: bool
    last_traded_on: date | None


class CandleOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    trade_date: date
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int
    delivery_pct: Decimal | None


class CandlesOut(BaseModel):
    instrument_id: int
    adjusted: bool
    start: date
    end: date
    candles: list[CandleOut]


@router.get("/instruments")
async def search_instruments(
    db: DbSession,
    clock: ClockDep,
    _: Authed,
    search: Annotated[str, Query(min_length=1, max_length=40)],
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
) -> list[InstrumentOut]:
    found = await InstrumentsService(db, clock).search(search, limit)
    return [InstrumentOut.model_validate(item) for item in found]


@router.get("/instruments/{instrument_id}")
async def get_instrument(
    instrument_id: int, db: DbSession, clock: ClockDep, _: Authed
) -> InstrumentOut:
    inst = await InstrumentsService(db, clock).get(instrument_id)
    if inst is None:
        raise InstrumentNotFound(f"No instrument with id {instrument_id}")
    return InstrumentOut.model_validate(inst)


@router.get("/instruments/{instrument_id}/candles")
async def get_candles(
    instrument_id: int,
    db: DbSession,
    clock: ClockDep,
    _: Authed,
    start: Annotated[date | None, Query(alias="from")] = None,
    end: Annotated[date | None, Query(alias="to")] = None,
    adjusted: bool = True,
) -> CandlesOut:
    if await InstrumentsService(db, clock).get(instrument_id) is None:
        raise InstrumentNotFound(f"No instrument with id {instrument_id}")
    end = end or clock.now().astimezone(IST).date()
    start = start or end - timedelta(days=365)
    if start > end:
        raise InvalidDateRange("'from' must be on or before 'to'")
    if (end - start).days > MAX_RANGE_DAYS:
        raise InvalidDateRange("Date range cannot exceed 12 years")
    candles = await load_candles(db, clock, instrument_id, start, end, adjusted=adjusted)
    return CandlesOut(
        instrument_id=instrument_id,
        adjusted=adjusted,
        start=start,
        end=end,
        candles=[CandleOut.model_validate(c) for c in candles],
    )
```

`backend/src/paperbull/api/system_routes.py`:
```python
from dataclasses import asdict
from datetime import date, datetime

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict

from paperbull.api.deps import Authed, ClockDep, DbSession
from paperbull.market_data.status import data_freshness
from paperbull.platform.jobs.runner import latest_runs

router = APIRouter(tags=["system"])


class JobRunOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    job_name: str
    trading_date: date
    status: str
    attempts: int
    started_at: datetime
    finished_at: datetime | None
    detail: str


class DataFreshnessOut(BaseModel):
    latest_candle_date: date | None
    candles_on_latest_date: int
    instruments: int
    rejected_last_7d: int
    flagged_last_7d: int


class SystemStatusOut(BaseModel):
    server_time: datetime
    jobs: list[JobRunOut]
    data: DataFreshnessOut


@router.get("/system/status")
async def system_status(db: DbSession, clock: ClockDep, _: Authed) -> SystemStatusOut:
    runs = await latest_runs(db)
    fresh = await data_freshness(db, clock)
    return SystemStatusOut(
        server_time=clock.now(),
        jobs=[JobRunOut.model_validate(run) for run in runs],
        data=DataFreshnessOut(**asdict(fresh)),
    )
```

In `backend/src/paperbull/api/app.py` add imports:
```python
from paperbull.api.system_routes import router as system_router
from paperbull.market_data.routes import router as market_data_router
```
and after `api.include_router(auth_router)`:
```python
    api.include_router(market_data_router)
    api.include_router(system_router)
```

`backend/scripts/export_openapi.py`:
```python
import json
import sys
from pathlib import Path

from paperbull.api.app import create_app
from paperbull.config import Settings


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("usage: python scripts/export_openapi.py <output.json>")
    app = create_app(Settings(env="test"))
    Path(sys.argv[1]).write_text(json.dumps(app.openapi(), indent=2, sort_keys=True) + "\n")


if __name__ == "__main__":
    main()
```

- [ ] **Step 4: Run tests**

Run: `cd backend && uv run pytest tests/api -v && uv run mypy && uv run ruff check . && uv run ruff format --check .`
Expected: all API tests pass (8 new); mypy/ruff clean.

- [ ] **Step 5: Export OpenAPI once to confirm it works**

Run: `cd backend && uv run python scripts/export_openapi.py /tmp/pb-openapi.json && python3 -c "import json;d=json.load(open('/tmp/pb-openapi.json'));print(sorted(d['components']['schemas']))"`
Expected: list includes `CandleOut`, `CandlesOut`, `DataFreshnessOut`, `InstrumentOut`, `JobRunOut`, `SystemStatusOut`.

- [ ] **Step 6: Full backend gate and commit**

Run: `make backend-check`
Expected: clean.

```bash
git add backend/src/paperbull/market_data/errors.py backend/src/paperbull/market_data/routes.py backend/src/paperbull/api backend/scripts/export_openapi.py backend/tests/api/test_market_data_api.py backend/tests/api/test_system_api.py
git commit -m "feat(api): instruments search, adjusted candles and system status endpoints"
```

---

### Task 12: Frontend foundation — generated API types, global 401 handling, shared test renderers

**Files:**
- Modify: `frontend/package.json` + `package-lock.json` (dev dep `openapi-typescript`, script `gen:api`), `Makefile` (api-types, api-types-check), `frontend/src/api/client.ts`, `frontend/src/api/client.test.ts`, `frontend/src/auth/AuthContext.tsx`, `frontend/src/layout/AppShell.tsx` (logout catch), `frontend/src/auth/LoginPage.test.tsx`, `frontend/src/layout/AppShell.test.tsx`
- Create: `frontend/src/api/openapi.json` (generated), `frontend/src/api/schema.ts` (generated), `frontend/src/api/types.ts`, `frontend/src/api/marketData.ts`, `frontend/src/test/renderApp.tsx`, `frontend/src/auth/AuthContext.test.tsx`

**Interfaces:**
- Consumes: backend OpenAPI schemas from Task 11; `apiFetch`, `ApiError`, `setCsrfToken`, `mockFetch` (M0).
- Produces:
  - `client.ts`: `setUnauthorizedHandler(handler: (() => void) | null): void` — `apiFetch` calls it on any 401 whose path does not start with `/auth/`.
  - `AuthProvider` registers that handler (clears CSRF token, state → `anonymous`); `logout()` always ends anonymous even if the request fails (rethrows the error after clearing).
  - `types.ts`: `Instrument`, `CandleOut`, `Candles`, `SystemStatus`, `JobRun` (aliases of generated `components["schemas"][...]`).
  - `marketData.ts`: `marketDataApi.search(query: string, limit?: number)`, `.instrument(id: number)`, `.candles(id: number, from: string, to: string)`, `.systemStatus()`.
  - `test/renderApp.tsx`: `renderApp(path: string)` (QueryClient with `retry: false` + MemoryRouter + AuthProvider + App) and `renderWithProviders(ui: ReactElement, path?: string)` (QueryClient + MemoryRouter only).
  - Make targets: `api-types` (export OpenAPI → generate `schema.ts`), `api-types-check` (regenerate then `git diff --exit-code` on both files).

- [ ] **Step 1: Install generator, add script and Make targets**

Run: `cd frontend && npm install -D openapi-typescript`

In `frontend/package.json` `scripts`, add:
```json
"gen:api": "openapi-typescript src/api/openapi.json -o src/api/schema.ts"
```

In the root `Makefile`, add `api-types api-types-check` to `.PHONY` and:
```makefile
api-types:
	cd backend && uv run python scripts/export_openapi.py ../frontend/src/api/openapi.json
	cd frontend && npm run gen:api

api-types-check: api-types
	git diff --exit-code -- frontend/src/api/openapi.json frontend/src/api/schema.ts
```

Run: `make api-types`
Expected: `frontend/src/api/openapi.json` and `frontend/src/api/schema.ts` created; `grep -c InstrumentOut frontend/src/api/schema.ts` ≥ 1.

- [ ] **Step 2: Write failing tests**

Append inside the `describe("apiFetch", ...)` block of `frontend/src/api/client.test.ts` (add `vi` to the vitest import and `setUnauthorizedHandler` to the client import):
```ts
  it("notifies the unauthorized handler for non-auth 401s only", async () => {
    const handler = vi.fn();
    setUnauthorizedHandler(handler);
    const envelope = { error: { code: "not_authenticated", message: "Please log in", request_id: "r" } };
    mockFetch({
      "GET /api/v1/system/status": () => ({ status: 401, body: envelope }),
      "POST /api/v1/auth/login": () => ({ status: 401, body: envelope }),
    });
    await expect(apiFetch("/system/status")).rejects.toBeInstanceOf(ApiError);
    await expect(apiFetch("/auth/login", { method: "POST", body: {} })).rejects.toBeInstanceOf(ApiError);
    expect(handler).toHaveBeenCalledTimes(1);
    setUnauthorizedHandler(null);
  });
```

`frontend/src/auth/AuthContext.test.tsx`:
```tsx
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import { apiFetch } from "../api/client";
import { mockFetch } from "../test/fetchMock";
import { AuthProvider, useAuth } from "./AuthContext";

const me = () => ({ status: 200, body: { user: { id: "u1", email: "a@example.com" }, csrf_token: "csrf" } });

function Probe() {
  const { state, logout } = useAuth();
  return (
    <div>
      <p data-testid="status">{state.status}</p>
      <button onClick={() => void apiFetch("/system/status").catch(() => undefined)}>Load</button>
      <button onClick={() => void logout().catch(() => undefined)}>Out</button>
    </div>
  );
}

describe("AuthProvider", () => {
  it("drops to anonymous when any API call returns 401", async () => {
    mockFetch({
      "GET /api/v1/auth/me": me,
      "GET /api/v1/system/status": () => ({
        status: 401,
        body: { error: { code: "not_authenticated", message: "Please log in", request_id: "r" } },
      }),
    });
    render(<AuthProvider><Probe /></AuthProvider>);
    expect(await screen.findByText("authenticated")).toBeInTheDocument();
    await userEvent.setup().click(screen.getByRole("button", { name: "Load" }));
    expect(await screen.findByText("anonymous")).toBeInTheDocument();
  });

  it("ends anonymous even when the logout request fails", async () => {
    mockFetch({
      "GET /api/v1/auth/me": me,
      "POST /api/v1/auth/logout": () => ({ status: 500, body: { error: { code: "internal_error", message: "x", request_id: "r" } } }),
    });
    render(<AuthProvider><Probe /></AuthProvider>);
    expect(await screen.findByText("authenticated")).toBeInTheDocument();
    await userEvent.setup().click(screen.getByRole("button", { name: "Out" }));
    expect(await screen.findByText("anonymous")).toBeInTheDocument();
  });
});
```

- [ ] **Step 3: Run to verify failure**

Run: `cd frontend && npm test`
Expected: FAIL — `setUnauthorizedHandler` is not exported; AuthContext tests stay `authenticated`.

- [ ] **Step 4: Implement client, auth, API modules, test renderers**

In `frontend/src/api/client.ts`, below `setCsrfToken`, add:
```ts
let unauthorizedHandler: (() => void) | null = null;

export function setUnauthorizedHandler(handler: (() => void) | null): void {
  unauthorizedHandler = handler;
}
```
and at the top of the `if (!res.ok) {` block add:
```ts
    if (res.status === 401 && !path.startsWith("/auth/")) unauthorizedHandler?.();
```

In `frontend/src/auth/AuthContext.tsx`: import `setUnauthorizedHandler` alongside `setCsrfToken`; add this effect after the existing `me()` effect:
```tsx
  useEffect(() => {
    setUnauthorizedHandler(() => {
      setCsrfToken(null);
      setState({ status: "anonymous" });
    });
    return () => setUnauthorizedHandler(null);
  }, []);
```
and replace the `logout` implementation with:
```tsx
      logout: async () => {
        try {
          await authApi.logout();
        } finally {
          setCsrfToken(null);
          setState({ status: "anonymous" });
        }
      },
```

In `frontend/src/layout/AppShell.tsx` change the first line of `handleLogout` to:
```tsx
    await logout().catch(() => undefined);
```

`frontend/src/api/types.ts`:
```ts
import type { components } from "./schema";

export type Instrument = components["schemas"]["InstrumentOut"];
export type CandleOut = components["schemas"]["CandleOut"];
export type Candles = components["schemas"]["CandlesOut"];
export type JobRun = components["schemas"]["JobRunOut"];
export type SystemStatus = components["schemas"]["SystemStatusOut"];
```

`frontend/src/api/marketData.ts`:
```ts
import { apiFetch } from "./client";
import type { Candles, Instrument, SystemStatus } from "./types";

export const marketDataApi = {
  search: (query: string, limit = 10) =>
    apiFetch<Instrument[]>(`/instruments?search=${encodeURIComponent(query)}&limit=${limit}`),
  instrument: (id: number) => apiFetch<Instrument>(`/instruments/${id}`),
  candles: (id: number, from: string, to: string) =>
    apiFetch<Candles>(`/instruments/${id}/candles?from=${from}&to=${to}`),
  systemStatus: () => apiFetch<SystemStatus>("/system/status"),
};
```

`frontend/src/test/renderApp.tsx`:
```tsx
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render } from "@testing-library/react";
import type { ReactElement } from "react";
import { MemoryRouter } from "react-router";
import App from "../App";
import { AuthProvider } from "../auth/AuthContext";

function testQueryClient(): QueryClient {
  return new QueryClient({ defaultOptions: { queries: { retry: false } } });
}

export function renderApp(path: string) {
  return render(
    <QueryClientProvider client={testQueryClient()}>
      <MemoryRouter initialEntries={[path]}>
        <AuthProvider>
          <App />
        </AuthProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

export function renderWithProviders(ui: ReactElement, path = "/") {
  return render(
    <QueryClientProvider client={testQueryClient()}>
      <MemoryRouter initialEntries={[path]}>{ui}</MemoryRouter>
    </QueryClientProvider>,
  );
}
```

Migrate the existing page tests to the shared renderer (Task 13 adds a query-powered search box to the shell, which needs a `QueryClientProvider`):
- In `frontend/src/auth/LoginPage.test.tsx` and `frontend/src/layout/AppShell.test.tsx`: delete the local `renderAt` function and the now-unused imports (`render`, `MemoryRouter`, `App`, `AuthProvider`); add `import { renderApp } from "../test/renderApp";`; replace every `renderAt(` call with `renderApp(`.

- [ ] **Step 5: Run tests and typecheck**

Run: `cd frontend && npm test && npm run typecheck && npm run build`
Expected: 13 tests pass (10 existing + 1 client + 2 auth); typecheck and build clean.

- [ ] **Step 6: Verify the drift check and commit**

Run: `git add frontend/src/api/openapi.json frontend/src/api/schema.ts && make api-types-check`
Expected: exit 0 (no diff after regeneration).

```bash
git add Makefile frontend/package.json frontend/package-lock.json frontend/src/api frontend/src/auth frontend/src/layout/AppShell.tsx frontend/src/layout/AppShell.test.tsx frontend/src/test/renderApp.tsx
git commit -m "feat(frontend): generated api types, global 401 handling, shared test renderers"
```

---

### Task 13: Global stock search and stock page with price chart

**Files:**
- Modify: `frontend/package.json` + `package-lock.json` (`lightweight-charts`), `frontend/src/layout/AppShell.tsx` (header search), `frontend/src/App.tsx` (route)
- Create: `frontend/src/lib/format.ts`, `frontend/src/lib/format.test.ts`, `frontend/src/lib/ranges.ts`, `frontend/src/lib/ranges.test.ts`, `frontend/src/lib/useDebouncedValue.ts`, `frontend/src/components/StockSearch.tsx`, `frontend/src/components/StockSearch.test.tsx`, `frontend/src/components/PriceChart.tsx`, `frontend/src/components/PriceChart.test.tsx`, `frontend/src/pages/StockPage.tsx`, `frontend/src/pages/StockPage.test.tsx`

**Interfaces:**
- Consumes: `marketDataApi`, `Instrument`, `CandleOut` (Task 12); `renderApp`, `renderWithProviders`, `mockFetch`.
- Produces:
  - `lib/format.ts`: `formatInr(value: number): string` (`₹1,257.50`), `formatChange(last: number, prev: number): { text: string; direction: "up" | "down" | "flat" }` (`-16.50 (-1.30%)`).
  - `lib/ranges.ts`: `type RangeKey = "3M" | "1Y" | "5Y" | "MAX"`, `RANGES: RangeKey[]`, `rangeStart(range: RangeKey, today: string): string`, `todayIst(now?: Date): string`.
  - `lib/useDebouncedValue.ts`: `useDebouncedValue<T>(value: T, delayMs: number): T`.
  - `<StockSearch debounceMs?: number />` — combobox labelled "Search stocks"; options "SYMBOL Name"; Enter/click navigates to `/stocks/:id`.
  - `<PriceChart candles: ChartCandle[] />` with `data-testid="price-chart"`; `toChartData(candles: CandleOut[]): ChartCandle[]`; `interface ChartCandle { time: string; open: number; high: number; low: number; close: number; volume: number }`.
  - Route `/stocks/:instrumentId` → `<StockPage />`: `h1` = symbol, name, badges (`SME`, `T2T`), last close + change, range buttons `3M 1Y 5Y MAX` (group "Chart range"), chart.

- [ ] **Step 1: Install the chart library**

Run: `cd frontend && npm install lightweight-charts`
Expected: `lightweight-charts` 5.x in `dependencies`. Its v5 API (`createChart`, `chart.addSeries(CandlestickSeries | HistogramSeries, options, paneIndex?)`, `series.setData`, `chart.timeScale().fitContent()`, `chart.remove()`) is what this task uses; if the installed version differs, adapt `PriceChart.tsx` only and note it.

- [ ] **Step 2: Write failing tests**

`frontend/src/lib/format.test.ts`:
```ts
import { describe, expect, it } from "vitest";
import { formatChange, formatInr } from "./format";

describe("format", () => {
  it("formats rupees with Indian grouping", () => {
    expect(formatInr(1257.5)).toBe("₹1,257.50");
    expect(formatInr(123456.789)).toBe("₹1,23,456.79");
  });

  it("formats change with sign and percent", () => {
    expect(formatChange(1257.5, 1274)).toEqual({ text: "-16.50 (-1.30%)", direction: "down" });
    expect(formatChange(1036.5, 1035)).toEqual({ text: "+1.50 (+0.14%)", direction: "up" });
    expect(formatChange(63, 63)).toEqual({ text: "0.00 (0.00%)", direction: "flat" });
  });
});
```

`frontend/src/lib/ranges.test.ts`:
```ts
import { describe, expect, it } from "vitest";
import { rangeStart, todayIst } from "./ranges";

describe("ranges", () => {
  it("computes range starts", () => {
    expect(rangeStart("3M", "2026-09-15")).toBe("2026-06-15");
    expect(rangeStart("1Y", "2026-09-15")).toBe("2025-09-15");
    expect(rangeStart("5Y", "2026-09-15")).toBe("2021-09-15");
    expect(rangeStart("MAX", "2026-09-15")).toBe("2014-09-16");
  });

  it("uses the IST calendar date", () => {
    expect(todayIst(new Date("2026-09-15T20:00:00Z"))).toBe("2026-09-16");
    expect(todayIst(new Date("2026-09-15T10:00:00Z"))).toBe("2026-09-15");
  });
});
```

`frontend/src/components/StockSearch.test.tsx`:
```tsx
import { fireEvent, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { Route, Routes } from "react-router";
import { describe, expect, it } from "vitest";
import { mockFetch } from "../test/fetchMock";
import { renderWithProviders } from "../test/renderApp";
import { StockSearch } from "./StockSearch";

const instruments = [
  { id: 7, isin: "INE002A01018", symbol: "RELIANCE", name: "Reliance Industries Limited", series: "EQ", is_sme: false, is_t2t: false, in_equity_master: true, last_traded_on: "2026-09-11" },
  { id: 9, isin: "INE1GYP01013", symbol: "AAKAAR", name: "AAKAAR MEDICAL TECHNO LTD", series: "SM", is_sme: true, is_t2t: false, in_equity_master: false, last_traded_on: "2026-09-11" },
];

function renderSearch() {
  return renderWithProviders(
    <Routes>
      <Route path="/" element={<StockSearch debounceMs={0} />} />
      <Route path="/stocks/:instrumentId" element={<p>stock page</p>} />
    </Routes>,
  );
}

describe("StockSearch", () => {
  it("lists matches and navigates on click", async () => {
    mockFetch({ "GET /api/v1/instruments?search=re&limit=10": () => ({ status: 200, body: instruments }) });
    renderSearch();
    fireEvent.change(screen.getByRole("combobox", { name: "Search stocks" }), { target: { value: "re" } });
    await userEvent.setup().click(await screen.findByRole("option", { name: /RELIANCE/ }));
    expect(await screen.findByText("stock page")).toBeInTheDocument();
  });

  it("supports keyboard selection", async () => {
    mockFetch({ "GET /api/v1/instruments?search=a&limit=10": () => ({ status: 200, body: instruments }) });
    renderSearch();
    const input = screen.getByRole("combobox", { name: "Search stocks" });
    fireEvent.change(input, { target: { value: "a" } });
    await screen.findByRole("option", { name: /AAKAAR/ });
    fireEvent.keyDown(input, { key: "ArrowDown" });
    expect(screen.getByRole("option", { name: /AAKAAR/ })).toHaveAttribute("aria-selected", "true");
    fireEvent.keyDown(input, { key: "Enter" });
    expect(await screen.findByText("stock page")).toBeInTheDocument();
  });

  it("shows an empty state and ignores whitespace", async () => {
    const fetchFn = mockFetch({ "GET /api/v1/instruments?search=zzz&limit=10": () => ({ status: 200, body: [] }) });
    renderSearch();
    const input = screen.getByRole("combobox", { name: "Search stocks" });
    fireEvent.change(input, { target: { value: "   " } });
    expect(fetchFn).not.toHaveBeenCalled();
    fireEvent.change(input, { target: { value: "zzz" } });
    expect(await screen.findByText("No matches")).toBeInTheDocument();
  });
});
```

`frontend/src/components/PriceChart.test.tsx`:
```tsx
import { render } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { PriceChart, toChartData } from "./PriceChart";

const chart = vi.hoisted(() => {
  const price = { setData: vi.fn() };
  const volume = { setData: vi.fn() };
  const api = {
    addSeries: vi.fn((kind: string) => (kind === "CandlestickSeries" ? price : volume)),
    timeScale: vi.fn(() => ({ fitContent: vi.fn() })),
    remove: vi.fn(),
  };
  return { api, price, volume };
});

vi.mock("lightweight-charts", () => ({
  createChart: vi.fn(() => chart.api),
  CandlestickSeries: "CandlestickSeries",
  HistogramSeries: "HistogramSeries",
}));

const candles = [
  { trade_date: "2026-09-09", open: "1283.5000", high: "1294.7000", low: "1277.2000", close: "1279.0000", volume: 12152819, delivery_pct: null },
  { trade_date: "2026-09-10", open: "1278.5000", high: "1285.3000", low: "1266.3000", close: "1274.0000", volume: 9296079, delivery_pct: null },
];

describe("PriceChart", () => {
  it("converts API candles to numbers", () => {
    expect(toChartData(candles)[0]).toEqual({ time: "2026-09-09", open: 1283.5, high: 1294.7, low: 1277.2, close: 1279, volume: 12152819 });
  });

  it("feeds price and volume series and cleans up", () => {
    const { unmount, getByTestId } = render(<PriceChart candles={toChartData(candles)} />);
    expect(getByTestId("price-chart")).toBeInTheDocument();
    expect(chart.price.setData).toHaveBeenCalledWith([
      { time: "2026-09-09", open: 1283.5, high: 1294.7, low: 1277.2, close: 1279 },
      { time: "2026-09-10", open: 1278.5, high: 1285.3, low: 1266.3, close: 1274 },
    ]);
    expect(chart.volume.setData.mock.calls[0][0][0]).toEqual({ time: "2026-09-09", value: 12152819, color: "#fca5a5" });
    unmount();
    expect(chart.api.remove).toHaveBeenCalled();
  });
});
```

`frontend/src/pages/StockPage.test.tsx`:
```tsx
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { mockFetch } from "../test/fetchMock";
import { renderApp } from "../test/renderApp";

vi.mock("lightweight-charts", () => {
  const series = { setData: vi.fn() };
  return {
    createChart: vi.fn(() => ({ addSeries: vi.fn(() => series), timeScale: () => ({ fitContent: vi.fn() }), remove: vi.fn() })),
    CandlestickSeries: "CandlestickSeries",
    HistogramSeries: "HistogramSeries",
  };
});

const me = () => ({ status: 200, body: { user: { id: "u1", email: "a@example.com" }, csrf_token: "csrf" } });
const reliance = { id: 7, isin: "INE002A01018", symbol: "RELIANCE", name: "Reliance Industries Limited", series: "EQ", is_sme: false, is_t2t: false, in_equity_master: true, last_traded_on: "2026-09-11" };
const candles = (start: string) => ({
  status: 200,
  body: {
    instrument_id: 7, adjusted: true, start, end: "2026-09-15",
    candles: [
      { trade_date: "2026-09-10", open: "1278.5000", high: "1285.3000", low: "1266.3000", close: "1274.0000", volume: 9296079, delivery_pct: null },
      { trade_date: "2026-09-11", open: "1267.0000", high: "1267.4000", low: "1253.0000", close: "1257.5000", volume: 8777736, delivery_pct: "54.50" },
    ],
  },
});

describe("StockPage", () => {
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date("2026-09-15T06:00:00Z"));
  });
  afterEach(() => vi.useRealTimers());

  it("shows the header, last close, change and chart; changes range", async () => {
    const fetchFn = mockFetch({
      "GET /api/v1/auth/me": me,
      "GET /api/v1/instruments/7": () => ({ status: 200, body: reliance }),
      "GET /api/v1/instruments/7/candles?from=2025-09-15&to=2026-09-15": () => candles("2025-09-15"),
      "GET /api/v1/instruments/7/candles?from=2021-09-15&to=2026-09-15": () => candles("2021-09-15"),
    });
    renderApp("/stocks/7");
    expect(await screen.findByRole("heading", { name: "RELIANCE" })).toBeInTheDocument();
    expect(screen.getByText("Reliance Industries Limited")).toBeInTheDocument();
    expect(await screen.findByText("₹1,257.50")).toBeInTheDocument();
    expect(screen.getByTestId("price-change")).toHaveTextContent("-16.50 (-1.30%)");
    expect(screen.getByTestId("price-chart")).toBeInTheDocument();
    expect(screen.queryByText("T2T")).not.toBeInTheDocument();

    await userEvent.setup().click(screen.getByRole("button", { name: "5Y" }));
    await waitFor(() =>
      expect(fetchFn.mock.calls.map(([url]) => url)).toContain("/api/v1/instruments/7/candles?from=2021-09-15&to=2026-09-15"),
    );
    expect(screen.getByRole("button", { name: "5Y" })).toHaveAttribute("aria-pressed", "true");
  });

  it("shows the API error for an unknown instrument", async () => {
    mockFetch({
      "GET /api/v1/auth/me": me,
      "GET /api/v1/instruments/99": () => ({ status: 404, body: { error: { code: "instrument_not_found", message: "No instrument with id 99", request_id: "r" } } }),
      "GET /api/v1/instruments/99/candles?from=2025-09-15&to=2026-09-15": () => ({ status: 404, body: { error: { code: "instrument_not_found", message: "No instrument with id 99", request_id: "r" } } }),
    });
    renderApp("/stocks/99");
    expect(await screen.findByRole("alert")).toHaveTextContent("No instrument with id 99");
  });
});
```

- [ ] **Step 3: Run to verify failure**

Run: `cd frontend && npm test`
Expected: FAIL — cannot resolve `./format`, `./ranges`, `./StockSearch`, `./PriceChart`; StockPage route missing.

- [ ] **Step 4: Implement helpers**

`frontend/src/lib/format.ts`:
```ts
const inr = new Intl.NumberFormat("en-IN", {
  style: "currency",
  currency: "INR",
  minimumFractionDigits: 2,
  maximumFractionDigits: 2,
});

export function formatInr(value: number): string {
  return inr.format(value);
}

export function formatChange(last: number, prev: number): { text: string; direction: "up" | "down" | "flat" } {
  const diff = Math.round((last - prev) * 100) / 100;
  const pct = prev === 0 ? 0 : (diff / prev) * 100;
  const direction = diff > 0 ? "up" : diff < 0 ? "down" : "flat";
  const sign = direction === "up" ? "+" : direction === "down" ? "-" : "";
  return { text: `${sign}${Math.abs(diff).toFixed(2)} (${sign}${Math.abs(pct).toFixed(2)}%)`, direction };
}
```

`frontend/src/lib/ranges.ts`:
```ts
export type RangeKey = "3M" | "1Y" | "5Y" | "MAX";
export const RANGES: RangeKey[] = ["3M", "1Y", "5Y", "MAX"];

const MONTHS_BACK: Record<RangeKey, number> = { "3M": 3, "1Y": 12, "5Y": 60, MAX: 144 };

export function rangeStart(range: RangeKey, today: string): string {
  const d = new Date(`${today}T00:00:00Z`);
  d.setUTCMonth(d.getUTCMonth() - MONTHS_BACK[range]);
  if (range === "MAX") d.setUTCDate(d.getUTCDate() + 1); // stay within the API's 12-year limit
  return d.toISOString().slice(0, 10);
}

export function todayIst(now: Date = new Date()): string {
  return new Intl.DateTimeFormat("en-CA", {
    timeZone: "Asia/Kolkata",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  }).format(now);
}
```

`frontend/src/lib/useDebouncedValue.ts`:
```ts
import { useEffect, useState } from "react";

export function useDebouncedValue<T>(value: T, delayMs: number): T {
  const [debounced, setDebounced] = useState(value);
  useEffect(() => {
    if (delayMs <= 0) return;
    const timer = setTimeout(() => setDebounced(value), delayMs);
    return () => clearTimeout(timer);
  }, [value, delayMs]);
  return delayMs <= 0 ? value : debounced;
}
```

- [ ] **Step 5: Implement components and page**

`frontend/src/components/StockSearch.tsx`:
```tsx
import { useQuery } from "@tanstack/react-query";
import { useState, type KeyboardEvent } from "react";
import { useNavigate } from "react-router";
import { marketDataApi } from "../api/marketData";
import type { Instrument } from "../api/types";
import { useDebouncedValue } from "../lib/useDebouncedValue";

export function StockSearch({ debounceMs = 250 }: { debounceMs?: number }) {
  const [text, setText] = useState("");
  const [open, setOpen] = useState(false);
  const [active, setActive] = useState(0);
  const query = useDebouncedValue(text.trim(), debounceMs);
  const navigate = useNavigate();
  const { data = [], isFetching } = useQuery({
    queryKey: ["instrument-search", query],
    queryFn: () => marketDataApi.search(query),
    enabled: query.length > 0,
    staleTime: 60_000,
  });

  function choose(instrument: Instrument) {
    setText("");
    setOpen(false);
    navigate(`/stocks/${instrument.id}`);
  }

  function onKeyDown(event: KeyboardEvent<HTMLInputElement>) {
    if (event.key === "ArrowDown") {
      event.preventDefault();
      setActive((i) => Math.min(i + 1, Math.max(data.length - 1, 0)));
    } else if (event.key === "ArrowUp") {
      event.preventDefault();
      setActive((i) => Math.max(i - 1, 0));
    } else if (event.key === "Enter" && data[active]) {
      event.preventDefault();
      choose(data[active]);
    } else if (event.key === "Escape") {
      setOpen(false);
    }
  }

  const showList = open && query.length > 0;
  return (
    <div className="relative w-full max-w-md">
      <input
        role="combobox"
        aria-label="Search stocks"
        aria-expanded={showList}
        aria-controls="stock-search-results"
        placeholder="Search any NSE stock…"
        value={text}
        onChange={(e) => {
          setText(e.target.value);
          setOpen(true);
          setActive(0);
        }}
        onKeyDown={onKeyDown}
        onBlur={() => setOpen(false)}
        className="w-full rounded-md border border-slate-300 px-3 py-1.5 text-sm"
      />
      {showList && (
        <ul
          id="stock-search-results"
          role="listbox"
          className="absolute z-20 mt-1 max-h-80 w-full overflow-auto rounded-md border border-slate-200 bg-white shadow-lg"
        >
          {data.map((instrument, index) => (
            <li
              key={instrument.id}
              role="option"
              aria-selected={index === active}
              onMouseDown={(e) => {
                e.preventDefault();
                choose(instrument);
              }}
              className={`flex cursor-pointer justify-between gap-3 px-3 py-2 text-sm ${index === active ? "bg-emerald-50" : ""}`}
            >
              <span className="font-semibold">{instrument.symbol}</span>
              <span className="truncate text-slate-500">{instrument.name}</span>
            </li>
          ))}
          {!isFetching && data.length === 0 && <li className="px-3 py-2 text-sm text-slate-500">No matches</li>}
        </ul>
      )}
    </div>
  );
}
```

`frontend/src/components/PriceChart.tsx`:
```tsx
import { CandlestickSeries, HistogramSeries, createChart, type IChartApi, type ISeriesApi } from "lightweight-charts";
import { useEffect, useRef } from "react";
import type { CandleOut } from "../api/types";

export interface ChartCandle {
  time: string;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
}

const UP = "#059669";
const DOWN = "#dc2626";

export function toChartData(candles: CandleOut[]): ChartCandle[] {
  return candles.map((c) => ({
    time: c.trade_date,
    open: Number(c.open),
    high: Number(c.high),
    low: Number(c.low),
    close: Number(c.close),
    volume: c.volume,
  }));
}

export function PriceChart({ candles }: { candles: ChartCandle[] }) {
  const container = useRef<HTMLDivElement>(null);
  const chartRef = useRef<IChartApi | null>(null);
  const priceRef = useRef<ISeriesApi<"Candlestick"> | null>(null);
  const volumeRef = useRef<ISeriesApi<"Histogram"> | null>(null);

  useEffect(() => {
    if (!container.current) return;
    const chart = createChart(container.current, {
      autoSize: true,
      layout: { background: { color: "#ffffff" }, textColor: "#334155" },
      grid: { vertLines: { color: "#f1f5f9" }, horzLines: { color: "#f1f5f9" } },
      rightPriceScale: { borderVisible: false },
      timeScale: { borderVisible: false },
    });
    priceRef.current = chart.addSeries(CandlestickSeries, {
      upColor: UP,
      downColor: DOWN,
      borderVisible: false,
      wickUpColor: UP,
      wickDownColor: DOWN,
    });
    volumeRef.current = chart.addSeries(HistogramSeries, { priceFormat: { type: "volume" } }, 1);
    chartRef.current = chart;
    return () => {
      chart.remove();
      chartRef.current = null;
    };
  }, []);

  useEffect(() => {
    priceRef.current?.setData(candles.map(({ time, open, high, low, close }) => ({ time, open, high, low, close })));
    volumeRef.current?.setData(
      candles.map((c) => ({ time: c.time, value: c.volume, color: c.close >= c.open ? "#6ee7b7" : "#fca5a5" })),
    );
    chartRef.current?.timeScale().fitContent();
  }, [candles]);

  return <div ref={container} data-testid="price-chart" className="h-[420px] w-full" />;
}
```

`frontend/src/pages/StockPage.tsx`:
```tsx
import { useQuery } from "@tanstack/react-query";
import { useMemo, useState } from "react";
import { useParams } from "react-router";
import { marketDataApi } from "../api/marketData";
import { PriceChart, toChartData } from "../components/PriceChart";
import { formatChange, formatInr } from "../lib/format";
import { RANGES, rangeStart, todayIst, type RangeKey } from "../lib/ranges";

export function StockPage() {
  const params = useParams();
  const id = Number(params.instrumentId);
  const valid = Number.isInteger(id) && id > 0;
  const [range, setRange] = useState<RangeKey>("1Y");
  const today = todayIst();
  const from = rangeStart(range, today);

  const instrument = useQuery({
    queryKey: ["instrument", id],
    queryFn: () => marketDataApi.instrument(id),
    enabled: valid,
  });
  const candles = useQuery({
    queryKey: ["candles", id, from, today],
    queryFn: () => marketDataApi.candles(id, from, today),
    enabled: valid,
  });
  const chartData = useMemo(() => toChartData(candles.data?.candles ?? []), [candles.data]);

  if (!valid) return <p role="alert">Unknown stock</p>;
  if (instrument.isError) return <p role="alert">{(instrument.error as Error).message}</p>;
  if (!instrument.data) return <p className="text-slate-500">Loading…</p>;

  const inst = instrument.data;
  const rows = candles.data?.candles ?? [];
  const last = rows.at(-1);
  const prev = rows.at(-2);
  const change = last && prev ? formatChange(Number(last.close), Number(prev.close)) : null;
  const changeColor = change?.direction === "up" ? "text-emerald-700" : change?.direction === "down" ? "text-red-700" : "text-slate-600";

  return (
    <section className="space-y-4">
      <div className="flex flex-wrap items-baseline gap-3">
        <h1 className="text-2xl font-semibold">{inst.symbol}</h1>
        <span className="text-slate-600">{inst.name}</span>
        <span className="rounded bg-slate-100 px-2 py-0.5 text-xs">{inst.series}</span>
        {inst.is_sme && <span className="rounded bg-amber-100 px-2 py-0.5 text-xs text-amber-800">SME</span>}
        {inst.is_t2t && <span className="rounded bg-amber-100 px-2 py-0.5 text-xs text-amber-800">T2T</span>}
      </div>
      {last && (
        <div className="flex flex-wrap items-baseline gap-3">
          <span className="text-3xl font-semibold">{formatInr(Number(last.close))}</span>
          {change && (
            <span data-testid="price-change" className={changeColor}>
              {change.text}
            </span>
          )}
          <span className="text-xs text-slate-500">Close on {last.trade_date}</span>
        </div>
      )}
      <div role="group" aria-label="Chart range" className="flex gap-2">
        {RANGES.map((key) => (
          <button
            key={key}
            aria-pressed={key === range}
            onClick={() => setRange(key)}
            className={`rounded-md border px-3 py-1 text-sm ${key === range ? "border-emerald-600 bg-emerald-50 text-emerald-700" : "border-slate-300"}`}
          >
            {key}
          </button>
        ))}
      </div>
      {candles.isLoading ? (
        <p className="text-slate-500">Loading chart…</p>
      ) : rows.length === 0 ? (
        <p className="text-slate-500">No price history for this range yet.</p>
      ) : (
        <PriceChart candles={chartData} />
      )}
      <p className="text-xs text-slate-500">End-of-day NSE data. Prices adjusted for splits and bonuses.</p>
    </section>
  );
}
```

In `frontend/src/App.tsx` import `StockPage` and add inside the `AppShell` route block:
```tsx
          <Route path="stocks/:instrumentId" element={<StockPage />} />
```

In `frontend/src/layout/AppShell.tsx` import `StockSearch` and replace the `<header ...>` element with:
```tsx
        <header className="flex items-center justify-between gap-3 border-b border-slate-200 bg-white px-4 py-3">
          <StockSearch />
          <div className="flex items-center gap-3">
            <span className="text-sm text-slate-600">{email}</span>
            <button onClick={() => void handleLogout()} className="rounded-md border border-slate-300 px-3 py-1 text-sm hover:bg-slate-100">
              Log out
            </button>
          </div>
        </header>
```

- [ ] **Step 6: Run tests, typecheck, build**

Run: `cd frontend && npm test && npm run typecheck && npm run build`
Expected: 24 tests pass (13 existing + 2 format + 2 ranges + 3 search + 2 chart + 2 page), output free of warnings; typecheck and build clean. If `ISeriesApi<"Candlestick">` generic names differ in the installed typings, use the types the package exports and note it.

- [ ] **Step 7: Commit**

```bash
git add frontend/package.json frontend/package-lock.json frontend/src/lib frontend/src/components frontend/src/pages/StockPage.tsx frontend/src/pages/StockPage.test.tsx frontend/src/App.tsx frontend/src/layout/AppShell.tsx
git commit -m "feat(frontend): global stock search and stock page with lightweight charts"
```

---

### Task 14: System status page, end-to-end test, gate and docs

**Files:**
- Create: `frontend/src/pages/SystemStatusPage.tsx`, `frontend/src/pages/SystemStatusPage.test.tsx`, `frontend/e2e/market-data.spec.ts`
- Modify: `frontend/src/App.tsx` (system route), `frontend/playwright.config.ts` (demo seed), `Makefile` (coverage target, check), `README.md`

**Interfaces:**
- Consumes: `marketDataApi.systemStatus`, `SystemStatus`, `JobRun` (Task 12); `renderWithProviders`, `mockFetch`; `demo_seed` CLI (Task 10); `StockSearch`, `StockPage` (Task 13).
- Produces: route `/system` → `<SystemStatusPage />` with heading "System status", cards "Latest candles", "Instruments", "Rejected rows (7 days)", "Flagged rows (7 days)", table captioned "Background jobs" (columns Job, Trading date, Status, Attempts, Finished, Detail; job cell shows the raw job name). `make check` = backend-check + coverage-market-data (whole suite, ≥ 90 % on `paperbull.market_data`) + api-types-check + frontend-check + e2e.

- [ ] **Step 1: Write failing tests**

`frontend/src/pages/SystemStatusPage.test.tsx`:
```tsx
import { screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { mockFetch } from "../test/fetchMock";
import { renderWithProviders } from "../test/renderApp";
import { SystemStatusPage } from "./SystemStatusPage";

const status = {
  server_time: "2026-09-15T04:00:00Z",
  jobs: [
    { job_name: "eod_ingest", trading_date: "2026-09-11", status: "succeeded", attempts: 1, started_at: "2026-09-11T13:00:00Z", finished_at: "2026-09-11T13:01:00Z", detail: "written=2650 rejected=0 flagged=3 new_instruments=1 delivery_rows=2980" },
    { job_name: "instruments_sync", trading_date: "2026-09-15", status: "failed", attempts: 2, started_at: "2026-09-15T02:30:00Z", finished_at: "2026-09-15T02:30:05Z", detail: "NseBlocked: NSE refused the request (403)" },
  ],
  data: { latest_candle_date: "2026-09-11", candles_on_latest_date: 2650, instruments: 3120, rejected_last_7d: 0, flagged_last_7d: 3 },
};

describe("SystemStatusPage", () => {
  it("shows data freshness and job runs", async () => {
    mockFetch({ "GET /api/v1/system/status": () => ({ status: 200, body: status }) });
    renderWithProviders(<SystemStatusPage />);
    expect(await screen.findByRole("heading", { name: "System status" })).toBeInTheDocument();
    expect(screen.getAllByText("2026-09-11")).toHaveLength(2); // card + eod_ingest row
    expect(screen.getByText("2,650 stocks")).toBeInTheDocument();
    expect(screen.getByText("3,120")).toBeInTheDocument();
    const table = screen.getByRole("table", { name: "Background jobs" });
    const failedRow = within(table).getByRole("row", { name: /instruments_sync/ });
    expect(within(failedRow).getByText("failed")).toBeInTheDocument();
    expect(within(failedRow).getByText(/NseBlocked/)).toBeInTheDocument();
  });

  it("shows empty states", async () => {
    mockFetch({
      "GET /api/v1/system/status": () => ({
        status: 200,
        body: { ...status, jobs: [], data: { latest_candle_date: null, candles_on_latest_date: 0, instruments: 0, rejected_last_7d: 0, flagged_last_7d: 0 } },
      }),
    });
    renderWithProviders(<SystemStatusPage />);
    expect(await screen.findByText("No data yet")).toBeInTheDocument();
    expect(screen.getByText("No jobs have run yet.")).toBeInTheDocument();
  });
});
```

`frontend/e2e/market-data.spec.ts`:
```ts
import { expect, test } from "@playwright/test";

test("search a stock, view its chart, and check pipeline health", async ({ page }) => {
  await page.goto("/signup");
  await page.getByLabel("Email").fill(`e2e-md-${Date.now()}-${Math.floor(Math.random() * 1e6)}@example.com`);
  await page.getByLabel("Password").fill("long enough pw");
  await page.getByRole("button", { name: "Create account" }).click();
  await expect(page.getByRole("heading", { name: "Dashboard" })).toBeVisible();

  await page.getByRole("combobox", { name: "Search stocks" }).fill("RELI");
  await page.getByRole("option", { name: /RELIANCE/ }).click();
  await expect(page.getByRole("heading", { name: "RELIANCE" })).toBeVisible();
  await page.getByRole("button", { name: "MAX" }).click();
  await expect(page.getByTestId("price-chart")).toBeVisible();

  await page.getByRole("navigation", { name: "Main" }).getByRole("link", { name: "System status" }).click();
  await expect(page.getByRole("heading", { name: "System status" })).toBeVisible();
  await expect(page.getByRole("cell", { name: "eod_ingest" })).toBeVisible();
});
```

- [ ] **Step 2: Run to verify failure**

Run: `cd frontend && npm test`
Expected: FAIL — cannot resolve `./SystemStatusPage`.

- [ ] **Step 3: Implement the page and route**

`frontend/src/pages/SystemStatusPage.tsx`:
```tsx
import { useQuery } from "@tanstack/react-query";
import { marketDataApi } from "../api/marketData";
import type { JobRun } from "../api/types";

const number = new Intl.NumberFormat("en-IN");
const STATUS_STYLE: Record<string, string> = {
  succeeded: "bg-emerald-50 text-emerald-700",
  skipped: "bg-slate-100 text-slate-600",
  running: "bg-sky-50 text-sky-700",
  failed: "bg-red-50 text-red-700",
};

function formatTime(value: string | null | undefined): string {
  if (!value) return "—";
  return new Date(value).toLocaleString("en-IN", { timeZone: "Asia/Kolkata", dateStyle: "medium", timeStyle: "short" });
}

function Card({ label, value, sub }: { label: string; value: string; sub?: string }) {
  return (
    <div className="rounded-lg border border-slate-200 bg-white p-4">
      <p className="text-xs uppercase tracking-wide text-slate-500">{label}</p>
      <p className="mt-1 text-xl font-semibold">{value}</p>
      {sub && <p className="text-sm text-slate-500">{sub}</p>}
    </div>
  );
}

function JobRow({ job }: { job: JobRun }) {
  return (
    <tr className="border-t border-slate-100 align-top">
      <td className="px-3 py-2 font-mono text-xs">{job.job_name}</td>
      <td className="px-3 py-2">{job.trading_date}</td>
      <td className="px-3 py-2">
        <span className={`rounded px-2 py-0.5 text-xs ${STATUS_STYLE[job.status] ?? "bg-slate-100"}`}>{job.status}</span>
      </td>
      <td className="px-3 py-2">{job.attempts}</td>
      <td className="px-3 py-2 whitespace-nowrap">{formatTime(job.finished_at)}</td>
      <td className="px-3 py-2 text-xs text-slate-600">{job.detail}</td>
    </tr>
  );
}

export function SystemStatusPage() {
  const status = useQuery({ queryKey: ["system-status"], queryFn: marketDataApi.systemStatus, refetchInterval: 30_000 });

  return (
    <section className="space-y-4">
      <h1 className="text-2xl font-semibold">System status</h1>
      {status.isError && <p role="alert">{(status.error as Error).message}</p>}
      {status.data && (
        <>
          <div className="grid grid-cols-2 gap-3 md:grid-cols-4">
            <Card
              label="Latest candles"
              value={status.data.data.latest_candle_date ?? "No data yet"}
              sub={`${number.format(status.data.data.candles_on_latest_date)} stocks`}
            />
            <Card label="Instruments" value={number.format(status.data.data.instruments)} />
            <Card label="Rejected rows (7 days)" value={number.format(status.data.data.rejected_last_7d)} />
            <Card label="Flagged rows (7 days)" value={number.format(status.data.data.flagged_last_7d)} />
          </div>
          <div className="overflow-x-auto rounded-lg border border-slate-200 bg-white">
            <table className="w-full text-left text-sm">
              <caption className="px-3 py-2 text-left font-medium">Background jobs</caption>
              <thead className="bg-slate-50 text-xs uppercase text-slate-500">
                <tr>
                  <th className="px-3 py-2">Job</th>
                  <th className="px-3 py-2">Trading date</th>
                  <th className="px-3 py-2">Status</th>
                  <th className="px-3 py-2">Attempts</th>
                  <th className="px-3 py-2">Finished</th>
                  <th className="px-3 py-2">Detail</th>
                </tr>
              </thead>
              <tbody>
                {status.data.jobs.map((job) => (
                  <JobRow key={job.job_name} job={job} />
                ))}
              </tbody>
            </table>
            {status.data.jobs.length === 0 && <p className="px-3 py-4 text-sm text-slate-500">No jobs have run yet.</p>}
          </div>
        </>
      )}
    </section>
  );
}
```

In `frontend/src/App.tsx` import `SystemStatusPage` and replace the `system` route element:
```tsx
          <Route path="system" element={<SystemStatusPage />} />
```

- [ ] **Step 4: Run unit tests**

Run: `cd frontend && npm test && npm run typecheck`
Expected: all pass (2 new); typecheck clean.

- [ ] **Step 5: Seed demo data for E2E and update the gate**

In `frontend/playwright.config.ts`, change the backend `webServer.command` to:
```ts
        "cd ../backend && uv run alembic upgrade head && uv run python -m paperbull.market_data.demo_seed && uv run uvicorn --factory paperbull.api.app:create_app --port 8000",
```

In the root `Makefile` replace the `coverage-market-data` recipe and `check` line with:
```makefile
coverage-market-data:
	cd backend && uv run pytest --cov=paperbull.market_data --cov-fail-under=90 -q

check: backend-check coverage-market-data api-types-check frontend-check e2e
```

Run: `make up && (pkill -f "paperbull.api.app:create_app" || true) && cd frontend && npx playwright test`
Expected: 3 passed (2 existing auth + 1 market-data). A dev API already running without demo data would be reused by Playwright; the `pkill` avoids that.

- [ ] **Step 6: Document the data pipeline**

Append to `README.md`:
````markdown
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
````

- [ ] **Step 7: Full gate**

Run: `make check`
Expected: every stage passes; coverage ≥ 90 % on `paperbull.market_data`; no uvicorn/vite processes left running afterwards.

- [ ] **Step 8: Commit**

```bash
git add frontend/src/pages/SystemStatusPage.tsx frontend/src/pages/SystemStatusPage.test.tsx frontend/src/App.tsx frontend/e2e/market-data.spec.ts frontend/playwright.config.ts Makefile README.md
git commit -m "feat: system status page, market data e2e, full gate and pipeline docs"
```

---

## M1a Done Criteria (user review checkpoint)

- `make check` passes from a clean clone.
- `make seed-demo` + `make dev-api` + `make dev-web`: search "RELIANCE", open its chart, see System status with job runs.
- `make backfill START=<recent weekday> END=<same day>` fetches a real Bhavcopy and the day appears on the chart; re-running reports `already_done`.
- Worker and Beat start cleanly; the Beat schedule lists all 7 entries.

## Carried to M1b (not in this plan)

Upstox adapter (instruments, historical, WebSocket V3) and Analytics Token expiry banner; `SourceRouter` with per-capability circuit breakers and yfinance fallback; price streamer, Redis ticks, 1-min candles (hypertable + compression); `ReplaySource`; market series (Nifty indices, India VIX, FII/DII, PCR, global cues); ASM/GSM surveillance flags; data-status badge and `/ws` WebSocket; portfolio switcher (M2) and mobile bottom tab bar (M2 UI pass).
