# PaperBull M0 — Foundations Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A runnable PaperBull skeleton: Docker Compose infra, typed Python backend with config, injectable clock, NSE market calendar, email/password auth with sessions + CSRF + login rate limiting, a React app shell with login/signup and sidebar, and a single `make check` quality gate.

**Architecture:** Modular monolith. `backend/src/paperbull/` holds modules (`platform`, `market_data`, `accounts`, `api`), each exposing a small service interface. FastAPI app built by `create_app(settings)`; async SQLAlchemy against PostgreSQL+TimescaleDB; Redis for rate limiting. Frontend is a Vite React SPA that proxies `/api` to the backend.

**Tech Stack:** Python 3.12, uv, FastAPI, Pydantic v2 + pydantic-settings, SQLAlchemy 2 (asyncpg / psycopg), Alembic, argon2-cffi, redis-py, PyYAML, pytest + pytest-asyncio + testcontainers + httpx, ruff, mypy --strict; React + TypeScript + Vite, react-router, TanStack Query, Tailwind CSS v4, Vitest + React Testing Library, Playwright.

**Spec:** `docs/superpowers/specs/2026-09-14-paperbull-design.md` (§2 Architecture, §2.4 Conventions, §3.2 calendar, §8.1 app shell, §9.2 Security, §9.3 Testing, §10 M0)

## Global Constraints

- Python `>=3.12,<3.13`; package manager `uv`; lint/format `ruff`; types `mypy --strict` must pass.
- Free / open-source libraries only.
- Time: store UTC, display IST (`Asia/Kolkata`). All "now" comes from the injected `Clock` — never call `datetime.now()` in domain code.
- Money: `NUMERIC` / `Decimal`, never floats (no money in M0, but do not introduce float money types).
- Modules never query another module's tables directly; they call the owning module's service.
- NSE regular session: 09:15–15:30 IST, Monday–Friday, except exchange holidays; special sessions (e.g. Muhurat) are explicit calendar rows.
- Security: argon2id password hashing; httpOnly, SameSite=Lax session cookie; CSRF token required on mutating requests; login rate limiting via Redis; secrets only in env vars, documented in `.env.example`.
- Error response shape: `{"error": {"code": str, "message": str, "request_id": str}}`.
- API prefix `/api/v1`.
- `make check` = ruff + mypy --strict + pytest + frontend typecheck + vitest + playwright; ≥ 90 % line coverage on `paperbull.market_data`.
- Commit messages end with:
  ```
  Co-Authored-By: Claude Opus 5 <noreply@anthropic.com>
  Claude-Session: https://claude.ai/code/session_01Akw4MgAtd8Q7iq58aWWMTy
  ```

## Prerequisites (once, on the dev machine)

- Docker Desktop running (`docker info` succeeds). Testcontainers and Compose need it.
- `uv python install 3.12`
- Node ≥ 20 and npm available.

## File Structure

```
paperbull/
├── Makefile                          # up/down/check/e2e targets
├── docker-compose.yml                # postgres(timescale), redis, api
├── .env.example                      # documented env vars
├── README.md                         # how to run
├── backend/
│   ├── pyproject.toml                # deps + ruff/mypy/pytest config
│   ├── Dockerfile
│   ├── alembic.ini
│   ├── alembic/
│   │   ├── env.py
│   │   └── versions/
│   │       ├── 0001_market_calendar.py
│   │       └── 0002_users_sessions.py
│   ├── data/nse_calendar_2026.yaml   # official 2026 NSE holidays + special sessions
│   ├── src/paperbull/
│   │   ├── __init__.py
│   │   ├── config.py                 # Settings
│   │   ├── platform/
│   │   │   ├── __init__.py
│   │   │   ├── clock.py              # Clock, SystemClock, FakeClock, IST
│   │   │   ├── db.py                 # Base, engine/session factories
│   │   │   └── errors.py             # DomainError + handlers
│   │   ├── market_data/
│   │   │   ├── __init__.py
│   │   │   └── calendar/
│   │   │       ├── __init__.py
│   │   │       ├── domain.py         # TradingCalendar (pure)
│   │   │       ├── models.py         # CalendarRow ORM
│   │   │       ├── repository.py     # load/upsert + YAML parsing
│   │   │       └── seed.py           # CLI: load YAML into DB
│   │   ├── accounts/
│   │   │   ├── __init__.py
│   │   │   ├── models.py             # User, UserSession ORM
│   │   │   ├── passwords.py          # argon2 hash/verify
│   │   │   ├── errors.py
│   │   │   ├── service.py            # AccountsService
│   │   │   ├── rate_limit.py         # LoginRateLimiter (Redis)
│   │   │   └── routes.py             # /auth endpoints
│   │   └── api/
│   │       ├── __init__.py
│   │       ├── app.py                # create_app
│   │       ├── deps.py               # request-scoped dependencies
│   │       ├── errors.py             # error envelope + exception handlers
│   │       └── middleware.py         # request id
│   └── tests/
│       ├── conftest.py               # containers, migrations, app client
│       ├── test_config.py
│       ├── platform/test_clock.py
│       ├── market_data/test_calendar_domain.py
│       ├── market_data/test_calendar_repository.py
│       ├── accounts/test_passwords.py
│       ├── accounts/test_service.py
│       ├── accounts/test_rate_limit.py
│       ├── api/conftest.py           # app + client fixtures
│       ├── api/test_app.py           # health, request id, error envelope
│       └── api/test_auth_api.py
└── frontend/
    ├── package.json
    ├── tsconfig.json
    ├── vite.config.ts
    ├── playwright.config.ts
    ├── index.html
    ├── e2e/auth.spec.ts
    └── src/
        ├── main.tsx
        ├── index.css
        ├── App.tsx                   # routes
        ├── test/setup.ts
        ├── test/fetchMock.ts         # route-based fetch stub for tests
        ├── api/client.ts             # fetch wrapper + CSRF
        ├── api/client.test.ts
        ├── api/auth.ts               # typed auth endpoints
        ├── auth/AuthContext.tsx      # current user + csrf
        ├── auth/RequireAuth.tsx
        ├── auth/LoginPage.tsx
        ├── auth/SignupPage.tsx
        ├── auth/LoginPage.test.tsx
        ├── layout/AppShell.tsx       # sidebar + outlet
        ├── layout/AppShell.test.tsx
        ├── pages/DashboardPage.tsx
        └── pages/ComingSoonPage.tsx  # sidebar destinations built in later milestones
```

---

### Task 1: Backend project scaffold and settings

**Files:**
- Create: `.gitignore` (modify existing), `backend/pyproject.toml`, `backend/src/paperbull/__init__.py`, `backend/src/paperbull/config.py`, `backend/tests/__init__.py`, `backend/tests/test_config.py`

**Interfaces:**
- Produces: `paperbull.config.Settings` (pydantic-settings, env prefix `PAPERBULL_`) with fields `env: Literal["dev","test","prod"]`, `database_url: str`, `redis_url: str`, `session_ttl_days: int`, `cookie_secure: bool`, `login_max_attempts: int`, `login_window_seconds: int`, property `sync_database_url: str`; `get_settings() -> Settings`.

- [ ] **Step 1: Create pyproject**

`backend/pyproject.toml`:
```toml
[project]
name = "paperbull"
version = "0.1.0"
requires-python = ">=3.12,<3.13"
dependencies = [
  "fastapi>=0.115",
  "uvicorn[standard]>=0.30",
  "pydantic[email]>=2.8",
  "pydantic-settings>=2.4",
  "sqlalchemy[asyncio]>=2.0.30",
  "asyncpg>=0.29",
  "psycopg[binary]>=3.2",
  "alembic>=1.13",
  "argon2-cffi>=23.1",
  "redis>=5.0",
  "pyyaml>=6.0",
  "tzdata>=2024.1",
]

[dependency-groups]
dev = [
  "pytest>=8.3",
  "pytest-asyncio>=0.24",
  "pytest-cov>=5.0",
  "httpx>=0.27",
  "testcontainers[postgres,redis]>=4.8",
  "hypothesis>=6.100",
  "ruff>=0.6",
  "mypy>=1.11",
  "types-pyyaml>=6.0",
]

[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"

[tool.hatch.build.targets.wheel]
packages = ["src/paperbull"]

[tool.ruff]
line-length = 100
target-version = "py312"

[tool.ruff.lint]
select = ["E", "F", "I", "B", "UP", "SIM", "ASYNC", "RUF"]

[tool.mypy]
strict = true
python_version = "3.12"
mypy_path = "src"
packages = ["paperbull"]

[[tool.mypy.overrides]]
module = ["testcontainers.*"]
ignore_missing_imports = true

[[tool.mypy.overrides]]
module = ["redis.*"]
follow_imports = "skip"

[tool.pytest.ini_options]
testpaths = ["tests"]
asyncio_mode = "auto"
asyncio_default_fixture_loop_scope = "function"
addopts = "-ra"
```

- [ ] **Step 2: Write the failing test**

`backend/tests/__init__.py`: empty file.

`backend/tests/test_config.py`:
```python
import pytest

from paperbull.config import Settings


def test_defaults_are_dev_friendly(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("PAPERBULL_ENV", "PAPERBULL_DATABASE_URL", "PAPERBULL_REDIS_URL"):
        monkeypatch.delenv(key, raising=False)
    s = Settings()
    assert s.env == "dev"
    assert s.database_url.startswith("postgresql+asyncpg://")
    assert s.session_ttl_days == 14
    assert s.cookie_secure is False
    assert s.login_max_attempts == 5
    assert s.login_window_seconds == 900


def test_env_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PAPERBULL_ENV", "test")
    monkeypatch.setenv("PAPERBULL_DATABASE_URL", "postgresql+asyncpg://u:p@db:5432/x")
    s = Settings()
    assert s.env == "test"
    assert s.sync_database_url == "postgresql+psycopg://u:p@db:5432/x"
```

- [ ] **Step 3: Run test to verify it fails**

Run: `cd backend && uv sync && uv run pytest tests/test_config.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'paperbull'` (or `paperbull.config`).

- [ ] **Step 4: Write minimal implementation**

`backend/src/paperbull/__init__.py`:
```python
"""PaperBull: practice investing on Indian markets."""
```

`backend/src/paperbull/config.py`:
```python
from functools import lru_cache
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="PAPERBULL_", env_file=".env", extra="ignore")

    env: Literal["dev", "test", "prod"] = "dev"
    database_url: str = "postgresql+asyncpg://paperbull:paperbull@localhost:5432/paperbull"
    redis_url: str = "redis://localhost:6379/0"
    session_ttl_days: int = 14
    cookie_secure: bool = False
    login_max_attempts: int = 5
    login_window_seconds: int = 900

    @property
    def sync_database_url(self) -> str:
        return self.database_url.replace("+asyncpg", "+psycopg", 1)


@lru_cache
def get_settings() -> Settings:
    return Settings()
```

Append to repo-root `.gitignore`:
```
.venv/
.pytest_cache/
.mypy_cache/
.ruff_cache/
.coverage
htmlcov/
frontend/dist/
frontend/playwright-report/
frontend/test-results/
```

- [ ] **Step 5: Run tests, lint, types**

Run: `cd backend && uv run pytest tests/test_config.py -v && uv run ruff check . && uv run ruff format --check . && uv run mypy`
Expected: 2 passed; ruff and mypy report no issues (run `uv run ruff format .` first if format check fails).

- [ ] **Step 6: Commit**

```bash
git add .gitignore backend/pyproject.toml backend/uv.lock backend/src backend/tests
git commit -m "feat(backend): scaffold paperbull package with settings"
```

---

### Task 2: Docker Compose infrastructure and Makefile

**Files:**
- Create: `docker-compose.yml`, `.env.example`, `backend/Dockerfile`, `backend/.dockerignore`, `Makefile`

**Interfaces:**
- Produces: `make up` (postgres on 5432, redis on 6379), `make down`, `make backend-check` (ruff, format check, mypy, pytest). `make check`/`make e2e` are completed in Task 13.

- [ ] **Step 1: Create compose file**

`docker-compose.yml`:
```yaml
services:
  postgres:
    image: timescale/timescaledb:latest-pg16
    environment:
      POSTGRES_USER: paperbull
      POSTGRES_PASSWORD: paperbull
      POSTGRES_DB: paperbull
    ports: ["5432:5432"]
    volumes: [pgdata:/var/lib/postgresql/data]
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U paperbull"]
      interval: 5s
      retries: 20

  redis:
    image: redis:7-alpine
    ports: ["6379:6379"]
    healthcheck:
      test: ["CMD", "redis-cli", "ping"]
      interval: 5s
      retries: 20

  api:
    build: ./backend
    env_file: .env
    environment:
      PAPERBULL_DATABASE_URL: postgresql+asyncpg://paperbull:paperbull@postgres:5432/paperbull
      PAPERBULL_REDIS_URL: redis://redis:6379/0
    ports: ["8000:8000"]
    depends_on:
      postgres: {condition: service_healthy}
      redis: {condition: service_healthy}
    profiles: ["full"]

volumes:
  pgdata:
```

`.env.example`:
```dotenv
# Runtime environment: dev | test | prod
PAPERBULL_ENV=dev
# Async SQLAlchemy URL (asyncpg driver)
PAPERBULL_DATABASE_URL=postgresql+asyncpg://paperbull:paperbull@localhost:5432/paperbull
PAPERBULL_REDIS_URL=redis://localhost:6379/0
# Session cookie lifetime in days
PAPERBULL_SESSION_TTL_DAYS=14
# Set true behind HTTPS
PAPERBULL_COOKIE_SECURE=false
# Login rate limit: attempts per window (seconds), per email+IP
PAPERBULL_LOGIN_MAX_ATTEMPTS=5
PAPERBULL_LOGIN_WINDOW_SECONDS=900
```

`backend/Dockerfile`:
```dockerfile
FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY . .
RUN uv sync --frozen --no-dev
EXPOSE 8000
CMD ["sh", "-c", "uv run alembic upgrade head && uv run uvicorn --factory paperbull.api.app:create_app --host 0.0.0.0 --port 8000"]
```

`backend/.dockerignore`:
```
.venv
.pytest_cache
.mypy_cache
.ruff_cache
tests
```

`Makefile`:
```makefile
.PHONY: up down backend-check

up:
	docker compose up -d postgres redis

down:
	docker compose down

backend-check:
	cd backend && uv run ruff check . && uv run ruff format --check . && uv run mypy && \
	uv run pytest --cov=paperbull --cov-report=term-missing
```

- [ ] **Step 2: Verify infra starts**

Run: `cp .env.example .env && make up && docker compose ps`
Expected: `postgres` and `redis` both `healthy` within ~30 s.

- [ ] **Step 3: Verify TimescaleDB is available**

Run: `docker compose exec postgres psql -U paperbull -c "CREATE EXTENSION IF NOT EXISTS timescaledb; SELECT extversion FROM pg_extension WHERE extname='timescaledb';"`
Expected: one row with a version string.

- [ ] **Step 4: Verify backend gate**

Run: `make backend-check`
Expected: ruff/mypy clean, 2 tests passed.

- [ ] **Step 5: Commit**

```bash
git add docker-compose.yml .env.example backend/Dockerfile backend/.dockerignore Makefile
git commit -m "chore: add docker compose infra and makefile"
```

---

### Task 3: Injectable clock

**Files:**
- Create: `backend/src/paperbull/platform/__init__.py`, `backend/src/paperbull/platform/clock.py`, `backend/tests/platform/__init__.py`, `backend/tests/platform/test_clock.py`

**Interfaces:**
- Produces: `IST: ZoneInfo`; `class Clock(Protocol): def now(self) -> datetime` (tz-aware UTC); `SystemClock()`; `FakeClock(start: datetime)` with `.set(at: datetime) -> None` and `.advance(delta: timedelta) -> None`. Naive datetimes raise `ValueError`.

- [ ] **Step 1: Write the failing test**

`backend/tests/platform/__init__.py`: empty.

`backend/tests/platform/test_clock.py`:
```python
from datetime import UTC, datetime, timedelta

import pytest

from paperbull.platform.clock import IST, FakeClock, SystemClock


def test_system_clock_returns_aware_utc() -> None:
    now = SystemClock().now()
    assert now.tzinfo is not None
    assert now.utcoffset() == timedelta(0)


def test_fake_clock_normalises_to_utc() -> None:
    clock = FakeClock(datetime(2026, 9, 15, 9, 15, tzinfo=IST))
    assert clock.now() == datetime(2026, 9, 15, 3, 45, tzinfo=UTC)
    assert clock.now().tzinfo == UTC


def test_fake_clock_set_and_advance() -> None:
    clock = FakeClock(datetime(2026, 9, 15, 3, 45, tzinfo=UTC))
    clock.advance(timedelta(minutes=30))
    assert clock.now() == datetime(2026, 9, 15, 4, 15, tzinfo=UTC)
    clock.set(datetime(2026, 9, 16, 10, 0, tzinfo=IST))
    assert clock.now() == datetime(2026, 9, 16, 4, 30, tzinfo=UTC)


def test_fake_clock_rejects_naive() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        FakeClock(datetime(2026, 9, 15, 9, 15))
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd backend && uv run pytest tests/platform/test_clock.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'paperbull.platform'`.

- [ ] **Step 3: Write minimal implementation**

`backend/src/paperbull/platform/__init__.py`: empty.

`backend/src/paperbull/platform/clock.py`:
```python
from datetime import UTC, datetime, timedelta
from typing import Protocol
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")


class Clock(Protocol):
    def now(self) -> datetime: ...


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(UTC)


def _to_utc(at: datetime) -> datetime:
    if at.tzinfo is None:
        raise ValueError("FakeClock requires timezone-aware datetimes")
    return at.astimezone(UTC)


class FakeClock:
    def __init__(self, start: datetime) -> None:
        self._now = _to_utc(start)

    def now(self) -> datetime:
        return self._now

    def set(self, at: datetime) -> None:
        self._now = _to_utc(at)

    def advance(self, delta: timedelta) -> None:
        self._now += delta
```

- [ ] **Step 4: Run test to verify it passes**

Run: `cd backend && uv run pytest tests/platform/test_clock.py -v && uv run mypy`
Expected: 4 passed; mypy clean.

- [ ] **Step 5: Commit**

```bash
git add backend/src/paperbull/platform backend/tests/platform
git commit -m "feat(platform): add injectable clock with fake for tests"
```

---

### Task 4: Database base, Alembic, and test containers

**Files:**
- Create: `backend/src/paperbull/platform/db.py`, `backend/alembic.ini`, `backend/alembic/env.py`, `backend/alembic/script.py.mako`, `backend/alembic/versions/.gitkeep`, `backend/tests/conftest.py`, `backend/tests/platform/test_db.py`

**Interfaces:**
- Consumes: `Settings.sync_database_url`, `Settings.database_url` (Task 1).
- Produces:
  - `paperbull.platform.db.Base` (SQLAlchemy `DeclarativeBase`)
  - `make_engine(url: str) -> AsyncEngine`, `make_sessionmaker(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]`
  - `run_migrations(sync_url: str) -> None` (alembic upgrade head)
  - pytest fixtures: `pg_urls` (session scope, `PgUrls(async_url: str, sync_url: str)`), `redis_url` (session scope, `str`), `settings` (`Settings` pointing at containers), `db_session` (`AsyncSession`, tables truncated before each test). Every later test module relies on these names.

- [ ] **Step 1: Write the failing test**

`backend/tests/platform/test_db.py`:
```python
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


async def test_database_reachable_with_timescale(db_session: AsyncSession) -> None:
    result = await db_session.execute(
        text("SELECT extname FROM pg_extension WHERE extname = 'timescaledb'")
    )
    assert result.scalar_one() == "timescaledb"


async def test_session_can_round_trip(db_session: AsyncSession) -> None:
    result = await db_session.execute(text("SELECT 1 + 1"))
    assert result.scalar_one() == 2
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd backend && uv run pytest tests/platform/test_db.py -v`
Expected: FAIL/ERROR — `fixture 'db_session' not found`.

- [ ] **Step 3: Implement db module**

`backend/src/paperbull/platform/db.py`:
```python
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

BACKEND_ROOT = Path(__file__).resolve().parents[3]


class Base(DeclarativeBase):
    pass


def make_engine(url: str) -> AsyncEngine:
    return create_async_engine(url, pool_pre_ping=True)


def make_sessionmaker(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


def run_migrations(sync_url: str) -> None:
    cfg = Config(str(BACKEND_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_ROOT / "alembic"))
    cfg.set_main_option("sqlalchemy.url", sync_url)
    command.upgrade(cfg, "head")
```

- [ ] **Step 4: Configure Alembic**

`backend/alembic.ini`:
```ini
[alembic]
script_location = alembic
file_template = %%(rev)s_%%(slug)s

[loggers]
keys = root

[handlers]
keys = console

[formatters]
keys = generic

[logger_root]
level = WARNING
handlers = console

[handler_console]
class = StreamHandler
args = (sys.stderr,)
formatter = generic

[formatter_generic]
format = %%(levelname)s %%(name)s %%(message)s
```

`backend/alembic/env.py`:
```python
from alembic import context
from sqlalchemy import create_engine, pool

from paperbull.config import get_settings
from paperbull.platform.db import Base

target_metadata = Base.metadata


def _url() -> str:
    configured = context.config.get_main_option("sqlalchemy.url")
    return configured or get_settings().sync_database_url


def run_migrations_online() -> None:
    engine = create_engine(_url(), poolclass=pool.NullPool)
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()


run_migrations_online()
```

`backend/alembic/script.py.mako`:
```mako
"""${message}

Revision ID: ${up_revision}
Revises: ${down_revision | comma,n}
"""
from alembic import op
import sqlalchemy as sa
${imports if imports else ""}

revision = ${repr(up_revision)}
down_revision = ${repr(down_revision)}
branch_labels = None
depends_on = None


def upgrade() -> None:
    ${upgrades if upgrades else "pass"}


def downgrade() -> None:
    ${downgrades if downgrades else "pass"}
```

`backend/alembic/versions/.gitkeep`: empty.

- [ ] **Step 5: Implement shared fixtures**

`backend/tests/conftest.py`:
```python
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.ext.asyncio import AsyncSession
from testcontainers.postgres import PostgresContainer
from testcontainers.redis import RedisContainer

from paperbull.config import Settings
from paperbull.platform.db import make_engine, make_sessionmaker, run_migrations


@dataclass(frozen=True)
class PgUrls:
    async_url: str
    sync_url: str


@pytest.fixture(scope="session")
def pg_urls() -> Iterator[PgUrls]:
    with PostgresContainer(
        "timescale/timescaledb:latest-pg16", username="pb", password="pb", dbname="pb"
    ) as pg:
        host, port = pg.get_container_host_ip(), pg.get_exposed_port(5432)
        base = f"pb:pb@{host}:{port}/pb"
        urls = PgUrls(f"postgresql+asyncpg://{base}", f"postgresql+psycopg://{base}")
        engine = create_engine(urls.sync_url)
        with engine.begin() as conn:
            conn.execute(text("CREATE EXTENSION IF NOT EXISTS timescaledb"))
        engine.dispose()
        run_migrations(urls.sync_url)
        yield urls


@pytest.fixture(scope="session")
def redis_url() -> Iterator[str]:
    with RedisContainer("redis:7-alpine") as r:
        yield f"redis://{r.get_container_host_ip()}:{r.get_exposed_port(6379)}/0"


@pytest.fixture
def settings(pg_urls: PgUrls, redis_url: str) -> Settings:
    return Settings(env="test", database_url=pg_urls.async_url, redis_url=redis_url)


def _truncate_all(sync_url: str) -> None:
    engine = create_engine(sync_url)
    with engine.begin() as conn:
        tables = conn.execute(
            text(
                "SELECT tablename FROM pg_tables WHERE schemaname='public' "
                "AND tablename <> 'alembic_version'"
            )
        ).scalars().all()
        if tables:
            conn.execute(text(f"TRUNCATE {', '.join(tables)} RESTART IDENTITY CASCADE"))
    engine.dispose()


@pytest.fixture
async def db_session(pg_urls: PgUrls) -> AsyncIterator[AsyncSession]:
    _truncate_all(pg_urls.sync_url)
    engine = make_engine(pg_urls.async_url)
    async with make_sessionmaker(engine)() as session:
        yield session
    await engine.dispose()
```

- [ ] **Step 6: Run test to verify it passes**

Run: `cd backend && uv run pytest tests/platform/test_db.py -v`
Expected: 2 passed (first run pulls images; may take a minute).

- [ ] **Step 7: Lint, types, commit**

Run: `cd backend && uv run ruff check . && uv run ruff format --check . && uv run mypy`
Expected: clean.

```bash
git add backend/alembic.ini backend/alembic backend/src/paperbull/platform/db.py backend/tests/conftest.py backend/tests/platform/test_db.py
git commit -m "feat(platform): add database base, alembic, and testcontainer fixtures"
```

---

### Task 5: Trading calendar domain (pure)

**Files:**
- Create: `backend/src/paperbull/market_data/__init__.py`, `backend/src/paperbull/market_data/calendar/__init__.py`, `backend/src/paperbull/market_data/calendar/domain.py`, `backend/tests/market_data/__init__.py`, `backend/tests/market_data/test_calendar_domain.py`

**Interfaces:**
- Consumes: `IST` from `paperbull.platform.clock`.
- Produces (in `paperbull.market_data.calendar.domain`):
  - `REGULAR_OPEN = time(9, 15)`, `REGULAR_CLOSE = time(15, 30)`
  - `@dataclass(frozen=True) class CalendarDay: day: date; is_trading: bool; open_time: time | None = None; close_time: time | None = None; note: str = ""` — an override of the default weekday rule.
  - `@dataclass(frozen=True) class Session: day: date; opens_at: datetime; closes_at: datetime` (tz-aware UTC)
  - `class TradingCalendar(overrides: Iterable[CalendarDay])` with `is_trading_day(day: date) -> bool`, `session(day: date) -> Session | None`, `is_market_open(at: datetime) -> bool`, `next_trading_day(after: date) -> date`, `previous_trading_day(before: date) -> date`, `next_session_open(at: datetime) -> datetime`.
  - Rules: no override → Mon–Fri trading 09:15–15:30 IST, Sat/Sun closed. Override with `is_trading=False` → holiday. Override with `is_trading=True` and both times → special session. Override with `is_trading=True` and missing times → trading day whose session timings are not yet announced: `session()` returns `None`, market never reported open, skipped by `next_session_open`. Searches are bounded to 366 days and raise `LookupError` beyond that.

- [ ] **Step 1: Write the failing tests**

`backend/tests/market_data/__init__.py`: empty.

`backend/tests/market_data/test_calendar_domain.py`:
```python
from datetime import UTC, date, datetime, time, timedelta

import pytest
from hypothesis import given
from hypothesis import strategies as st

from paperbull.market_data.calendar.domain import CalendarDay, TradingCalendar
from paperbull.platform.clock import IST

HOLIDAYS_2026 = [
    CalendarDay(date(2026, 1, 26), False, note="Republic Day"),
    CalendarDay(date(2026, 3, 3), False, note="Holi"),
    CalendarDay(date(2026, 4, 3), False, note="Good Friday"),
]
MUHURAT_KNOWN = CalendarDay(date(2026, 11, 8), True, time(18, 0), time(19, 0), "Muhurat")
MUHURAT_UNKNOWN = CalendarDay(date(2026, 11, 8), True, note="Muhurat")


def ist(y: int, m: int, d: int, hh: int, mm: int, ss: int = 0) -> datetime:
    return datetime(y, m, d, hh, mm, ss, tzinfo=IST)


@pytest.fixture
def cal() -> TradingCalendar:
    return TradingCalendar([*HOLIDAYS_2026, MUHURAT_KNOWN])


def test_weekdays_trade_and_weekends_do_not(cal: TradingCalendar) -> None:
    assert cal.is_trading_day(date(2026, 9, 15))  # Tuesday
    assert not cal.is_trading_day(date(2026, 9, 19))  # Saturday
    assert not cal.is_trading_day(date(2026, 9, 20))  # Sunday


def test_holiday_is_closed(cal: TradingCalendar) -> None:
    assert not cal.is_trading_day(date(2026, 1, 26))
    assert cal.session(date(2026, 1, 26)) is None


def test_regular_session_times_in_utc(cal: TradingCalendar) -> None:
    s = cal.session(date(2026, 9, 15))
    assert s is not None
    assert s.opens_at == datetime(2026, 9, 15, 3, 45, tzinfo=UTC)
    assert s.closes_at == datetime(2026, 9, 15, 10, 0, tzinfo=UTC)


def test_special_session_on_sunday(cal: TradingCalendar) -> None:
    s = cal.session(date(2026, 11, 8))
    assert s is not None
    assert s.opens_at == ist(2026, 11, 8, 18, 0).astimezone(UTC)
    assert cal.is_market_open(ist(2026, 11, 8, 18, 30))


def test_special_session_without_timings_is_trading_but_never_open() -> None:
    cal = TradingCalendar([MUHURAT_UNKNOWN])
    assert cal.is_trading_day(date(2026, 11, 8))
    assert cal.session(date(2026, 11, 8)) is None
    assert not cal.is_market_open(ist(2026, 11, 8, 18, 30))


@pytest.mark.parametrize(
    ("at", "expected"),
    [
        (ist(2026, 9, 15, 9, 14, 59), False),
        (ist(2026, 9, 15, 9, 15, 0), True),
        (ist(2026, 9, 15, 15, 29, 59), True),
        (ist(2026, 9, 15, 15, 30, 0), False),
        (ist(2026, 9, 19, 11, 0, 0), False),
    ],
)
def test_is_market_open_boundaries(cal: TradingCalendar, at: datetime, expected: bool) -> None:
    assert cal.is_market_open(at) is expected


def test_is_market_open_accepts_utc_input(cal: TradingCalendar) -> None:
    assert cal.is_market_open(datetime(2026, 9, 15, 4, 0, tzinfo=UTC))


def test_next_trading_day_skips_holiday_and_weekend(cal: TradingCalendar) -> None:
    assert cal.next_trading_day(date(2026, 4, 2)) == date(2026, 4, 6)


def test_previous_trading_day_skips_holiday(cal: TradingCalendar) -> None:
    assert cal.previous_trading_day(date(2026, 3, 4)) == date(2026, 3, 2)


def test_next_session_open_after_close_goes_to_next_session(cal: TradingCalendar) -> None:
    assert cal.next_session_open(ist(2026, 4, 2, 16, 0)) == ist(2026, 4, 6, 9, 15).astimezone(UTC)


def test_next_session_open_before_open_is_same_day(cal: TradingCalendar) -> None:
    assert cal.next_session_open(ist(2026, 9, 15, 8, 0)) == ist(2026, 9, 15, 9, 15).astimezone(UTC)


def test_next_session_open_skips_unannounced_special_session() -> None:
    cal = TradingCalendar([MUHURAT_UNKNOWN])
    # Friday 6 Nov after close -> Sunday special (no timings) skipped -> Monday 9 Nov
    assert cal.next_session_open(ist(2026, 11, 6, 16, 0)) == ist(2026, 11, 9, 9, 15).astimezone(UTC)


def test_search_is_bounded() -> None:
    start = date(2026, 1, 1)
    closed = [CalendarDay(start + timedelta(days=i), False) for i in range(1, 400)]
    cal = TradingCalendar(closed)
    with pytest.raises(LookupError):
        cal.next_trading_day(start)


@given(st.dates(min_value=date(2020, 1, 1), max_value=date(2035, 12, 31)))
def test_next_and_previous_are_trading_days(day: date) -> None:
    cal = TradingCalendar(HOLIDAYS_2026)
    nxt = cal.next_trading_day(day)
    prev = cal.previous_trading_day(day)
    assert prev < day < nxt
    assert cal.is_trading_day(nxt) and cal.is_trading_day(prev)
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd backend && uv run pytest tests/market_data/test_calendar_domain.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'paperbull.market_data'`.

- [ ] **Step 3: Write minimal implementation**

`backend/src/paperbull/market_data/__init__.py`: empty.
`backend/src/paperbull/market_data/calendar/__init__.py`: empty.

`backend/src/paperbull/market_data/calendar/domain.py`:
```python
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta

from paperbull.platform.clock import IST

REGULAR_OPEN = time(9, 15)
REGULAR_CLOSE = time(15, 30)
_MAX_SEARCH_DAYS = 366


@dataclass(frozen=True)
class CalendarDay:
    day: date
    is_trading: bool
    open_time: time | None = None
    close_time: time | None = None
    note: str = ""


@dataclass(frozen=True)
class Session:
    day: date
    opens_at: datetime
    closes_at: datetime


def _ist_to_utc(day: date, at: time) -> datetime:
    return datetime.combine(day, at, tzinfo=IST).astimezone(UTC)


class TradingCalendar:
    def __init__(self, overrides: Iterable[CalendarDay]) -> None:
        self._overrides = {o.day: o for o in overrides}

    def is_trading_day(self, day: date) -> bool:
        override = self._overrides.get(day)
        if override is not None:
            return override.is_trading
        return day.weekday() < 5

    def session(self, day: date) -> Session | None:
        if not self.is_trading_day(day):
            return None
        override = self._overrides.get(day)
        if override is None:
            open_t, close_t = REGULAR_OPEN, REGULAR_CLOSE
        elif override.open_time is None or override.close_time is None:
            return None  # special session announced without timings yet
        else:
            open_t, close_t = override.open_time, override.close_time
        return Session(day, _ist_to_utc(day, open_t), _ist_to_utc(day, close_t))

    def is_market_open(self, at: datetime) -> bool:
        s = self.session(at.astimezone(IST).date())
        return s is not None and s.opens_at <= at < s.closes_at

    def next_trading_day(self, after: date) -> date:
        return self._search(after, step=1)

    def previous_trading_day(self, before: date) -> date:
        return self._search(before, step=-1)

    def next_session_open(self, at: datetime) -> datetime:
        day = at.astimezone(IST).date()
        for offset in range(_MAX_SEARCH_DAYS + 1):
            s = self.session(day + timedelta(days=offset))
            if s is not None and s.opens_at >= at:
                return s.opens_at
        raise LookupError(f"no session opening within {_MAX_SEARCH_DAYS} days of {at}")

    def _search(self, start: date, step: int) -> date:
        for offset in range(1, _MAX_SEARCH_DAYS + 1):
            candidate = start + timedelta(days=offset * step)
            if self.is_trading_day(candidate):
                return candidate
        raise LookupError(f"no trading day within {_MAX_SEARCH_DAYS} days of {start}")
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd backend && uv run pytest tests/market_data/test_calendar_domain.py -v && uv run mypy`
Expected: all pass (15 test cases incl. parametrised and Hypothesis); mypy clean.

- [ ] **Step 5: Commit**

```bash
git add backend/src/paperbull/market_data backend/tests/market_data
git commit -m "feat(market_data): add pure NSE trading calendar"
```

---

### Task 6: Calendar persistence, 2026 NSE data, and seed command

**Files:**
- Create: `backend/src/paperbull/market_data/calendar/models.py`, `backend/src/paperbull/market_data/calendar/repository.py`, `backend/src/paperbull/market_data/calendar/seed.py`, `backend/alembic/versions/0001_market_calendar.py`, `backend/data/nse_calendar_2026.yaml`, `backend/tests/market_data/test_calendar_repository.py`
- Modify: `backend/alembic/env.py` (import models so metadata is populated)

**Interfaces:**
- Consumes: `Base` (Task 4); `CalendarDay`, `TradingCalendar` (Task 5); fixture `db_session`, `pg_urls` (Task 4).
- Produces:
  - ORM `CalendarRow` → table `market_calendar(day DATE PK, is_trading BOOL NOT NULL, open_time TIME NULL, close_time TIME NULL, session_note TEXT NOT NULL DEFAULT '')`
  - `parse_calendar_yaml(text: str) -> list[CalendarDay]`
  - `async def upsert_days(session: AsyncSession, days: Sequence[CalendarDay]) -> int` (returns count; commits nothing — caller commits)
  - `async def load_calendar(session: AsyncSession) -> TradingCalendar`
  - CLI: `uv run python -m paperbull.market_data.calendar.seed data/nse_calendar_2026.yaml`

- [ ] **Step 1: Add the official 2026 calendar data**

`backend/data/nse_calendar_2026.yaml` (source: NSE equity holiday list for 2026 as published via exchange circulars; 15 Jan added by separate circular; Muhurat timings to be updated when NSE announces them):
```yaml
year: 2026
holidays:
  - {date: 2026-01-15, note: "Municipal Corporation elections, Maharashtra"}
  - {date: 2026-01-26, note: "Republic Day"}
  - {date: 2026-03-03, note: "Holi"}
  - {date: 2026-03-26, note: "Shri Ram Navami"}
  - {date: 2026-03-31, note: "Shri Mahavir Jayanti"}
  - {date: 2026-04-03, note: "Good Friday"}
  - {date: 2026-04-14, note: "Dr. Baba Saheb Ambedkar Jayanti"}
  - {date: 2026-05-01, note: "Maharashtra Day"}
  - {date: 2026-05-28, note: "Bakri Id"}
  - {date: 2026-06-26, note: "Muharram"}
  - {date: 2026-09-14, note: "Ganesh Chaturthi"}
  - {date: 2026-10-02, note: "Mahatma Gandhi Jayanti"}
  - {date: 2026-10-20, note: "Dussehra"}
  - {date: 2026-11-10, note: "Diwali Balipratipada"}
  - {date: 2026-11-24, note: "Prakash Gurpurb Sri Guru Nanak Dev"}
  - {date: 2026-12-25, note: "Christmas"}
special_sessions:
  - {date: 2026-11-08, note: "Muhurat trading (Diwali Laxmi Pujan)", open: null, close: null}
```

- [ ] **Step 2: Write the failing tests**

`backend/tests/market_data/test_calendar_repository.py`:
```python
from datetime import date, time
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.calendar.domain import CalendarDay
from paperbull.market_data.calendar.models import CalendarRow
from paperbull.market_data.calendar.repository import (
    load_calendar,
    parse_calendar_yaml,
    upsert_days,
)

DATA_FILE = Path(__file__).resolve().parents[2] / "data" / "nse_calendar_2026.yaml"


def test_parse_yaml_holidays_and_special_sessions() -> None:
    text = """
year: 2026
holidays:
  - {date: 2026-01-26, note: "Republic Day"}
special_sessions:
  - {date: 2026-11-08, note: "Muhurat", open: "18:00", close: "19:00"}
  - {date: 2027-10-29, note: "Muhurat", open: null, close: null}
  - {date: 2028-10-17, note: "Muhurat", open: 18:15, close: 19:15}
"""
    days = parse_calendar_yaml(text)
    assert days == [
        CalendarDay(date(2026, 1, 26), False, note="Republic Day"),
        CalendarDay(date(2026, 11, 8), True, time(18, 0), time(19, 0), "Muhurat"),
        CalendarDay(date(2027, 10, 29), True, None, None, "Muhurat"),
        CalendarDay(date(2028, 10, 17), True, time(18, 15), time(19, 15), "Muhurat"),
    ]


def test_official_2026_file_has_16_weekday_holidays() -> None:
    days = parse_calendar_yaml(DATA_FILE.read_text())
    holidays = [d for d in days if not d.is_trading]
    assert len(holidays) == 16
    assert all(d.day.weekday() < 5 for d in holidays)
    assert all(d.day.year == 2026 for d in days)


async def test_upsert_is_idempotent_and_updates(db_session: AsyncSession) -> None:
    muhurat = CalendarDay(date(2026, 11, 8), True, note="Muhurat")
    assert await upsert_days(db_session, [muhurat]) == 1
    await upsert_days(db_session, [muhurat])
    timed = CalendarDay(date(2026, 11, 8), True, time(18, 0), time(19, 0), "Muhurat")
    await upsert_days(db_session, [timed])
    await db_session.commit()

    count = await db_session.scalar(select(func.count()).select_from(CalendarRow))
    assert count == 1
    row = await db_session.get(CalendarRow, date(2026, 11, 8))
    assert row is not None and row.open_time == time(18, 0)


async def test_load_calendar_uses_rows(db_session: AsyncSession) -> None:
    await upsert_days(db_session, parse_calendar_yaml(DATA_FILE.read_text()))
    await db_session.commit()
    cal = await load_calendar(db_session)
    assert not cal.is_trading_day(date(2026, 9, 14))  # Ganesh Chaturthi
    assert cal.next_trading_day(date(2026, 9, 11)) == date(2026, 9, 15)
    assert cal.is_trading_day(date(2026, 11, 8))  # Muhurat Sunday
```

- [ ] **Step 3: Run tests to verify they fail**

Run: `cd backend && uv run pytest tests/market_data/test_calendar_repository.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'paperbull.market_data.calendar.models'`.

- [ ] **Step 4: Implement ORM model**

`backend/src/paperbull/market_data/calendar/models.py`:
```python
from datetime import date, time

from sqlalchemy import Date, String, Time
from sqlalchemy.orm import Mapped, mapped_column

from paperbull.platform.db import Base


class CalendarRow(Base):
    __tablename__ = "market_calendar"

    day: Mapped[date] = mapped_column(Date, primary_key=True)
    is_trading: Mapped[bool]
    open_time: Mapped[time | None] = mapped_column(Time, nullable=True)
    close_time: Mapped[time | None] = mapped_column(Time, nullable=True)
    session_note: Mapped[str] = mapped_column(String, default="", server_default="")
```

- [ ] **Step 5: Implement repository**

`backend/src/paperbull/market_data/calendar/repository.py`:
```python
from collections.abc import Sequence
from datetime import date, datetime, time
from typing import Any

import yaml
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.calendar.domain import CalendarDay, TradingCalendar
from paperbull.market_data.calendar.models import CalendarRow


def _as_time(value: Any) -> time | None:
    if value is None:
        return None
    if isinstance(value, int):  # PyYAML reads unquoted 18:00 as sexagesimal minutes
        return time(value // 60, value % 60)
    return datetime.strptime(str(value), "%H:%M").time()


def _as_date(value: Any) -> date:
    return value if isinstance(value, date) else date.fromisoformat(str(value))


def parse_calendar_yaml(text: str) -> list[CalendarDay]:
    doc = yaml.safe_load(text) or {}
    days = [
        CalendarDay(_as_date(h["date"]), False, note=str(h.get("note", "")))
        for h in doc.get("holidays", [])
    ]
    days += [
        CalendarDay(
            _as_date(s["date"]),
            True,
            _as_time(s.get("open")),
            _as_time(s.get("close")),
            str(s.get("note", "")),
        )
        for s in doc.get("special_sessions", [])
    ]
    return days


async def upsert_days(session: AsyncSession, days: Sequence[CalendarDay]) -> int:
    if not days:
        return 0
    stmt = insert(CalendarRow).values(
        [
            {
                "day": d.day,
                "is_trading": d.is_trading,
                "open_time": d.open_time,
                "close_time": d.close_time,
                "session_note": d.note,
            }
            for d in days
        ]
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=[CalendarRow.day],
        set_={
            "is_trading": stmt.excluded.is_trading,
            "open_time": stmt.excluded.open_time,
            "close_time": stmt.excluded.close_time,
            "session_note": stmt.excluded.session_note,
        },
    )
    await session.execute(stmt)
    return len(days)


async def load_calendar(session: AsyncSession) -> TradingCalendar:
    rows = (await session.scalars(select(CalendarRow))).all()
    return TradingCalendar(
        CalendarDay(r.day, r.is_trading, r.open_time, r.close_time, r.session_note) for r in rows
    )
```

- [ ] **Step 6: Add migration and register models with Alembic**

`backend/alembic/versions/0001_market_calendar.py`:
```python
"""market calendar

Revision ID: 0001
Revises:
"""

import sqlalchemy as sa
from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "market_calendar",
        sa.Column("day", sa.Date(), primary_key=True),
        sa.Column("is_trading", sa.Boolean(), nullable=False),
        sa.Column("open_time", sa.Time(), nullable=True),
        sa.Column("close_time", sa.Time(), nullable=True),
        sa.Column("session_note", sa.String(), nullable=False, server_default=""),
    )


def downgrade() -> None:
    op.drop_table("market_calendar")
```

In `backend/alembic/env.py`, add below the existing `from paperbull.platform.db import Base` import:
```python
import paperbull.market_data.calendar.models  # noqa: F401  (register tables)
```

- [ ] **Step 7: Implement seed CLI**

`backend/src/paperbull/market_data/calendar/seed.py`:
```python
import asyncio
import sys
from pathlib import Path

from paperbull.config import get_settings
from paperbull.market_data.calendar.repository import parse_calendar_yaml, upsert_days
from paperbull.platform.db import make_engine, make_sessionmaker


async def seed(path: Path) -> int:
    engine = make_engine(get_settings().database_url)
    try:
        async with make_sessionmaker(engine)() as session:
            count = await upsert_days(session, parse_calendar_yaml(path.read_text()))
            await session.commit()
            return count
    finally:
        await engine.dispose()


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("usage: python -m paperbull.market_data.calendar.seed <calendar.yaml>")
    count = asyncio.run(seed(Path(sys.argv[1])))
    print(f"upserted {count} calendar days")


if __name__ == "__main__":
    main()
```

- [ ] **Step 8: Run tests to verify they pass**

Run: `cd backend && uv run pytest tests/market_data -v && uv run mypy && uv run ruff check .`
Expected: all market_data tests pass; mypy and ruff clean.

- [ ] **Step 9: Verify seed against local compose DB**

Run: `make up && cd backend && uv run alembic upgrade head && uv run python -m paperbull.market_data.calendar.seed data/nse_calendar_2026.yaml`
Expected: `upserted 17 calendar days`.

- [ ] **Step 10: Commit**

```bash
git add backend/src/paperbull/market_data/calendar backend/alembic backend/data backend/tests/market_data
git commit -m "feat(market_data): persist calendar with 2026 NSE holidays and seed command"
```

---

### Task 7: Accounts core — users, password hashing, sessions

**Files:**
- Create: `backend/src/paperbull/platform/errors.py`, `backend/src/paperbull/accounts/__init__.py`, `backend/src/paperbull/accounts/models.py`, `backend/src/paperbull/accounts/passwords.py`, `backend/src/paperbull/accounts/errors.py`, `backend/src/paperbull/accounts/service.py`, `backend/alembic/versions/0002_users_sessions.py`, `backend/tests/accounts/__init__.py`, `backend/tests/accounts/test_passwords.py`, `backend/tests/accounts/test_service.py`
- Modify: `backend/alembic/env.py` (register accounts models)

**Interfaces:**
- Consumes: `Base` (Task 4); `Clock`, `FakeClock` (Task 3); fixture `db_session` (Task 4).
- Produces:
  - `paperbull.platform.errors.DomainError(message: str)` with class attrs `code: str`, `status_code: int`, instance attr `message`.
  - `paperbull.accounts.errors`: `EmailAlreadyRegistered` (409, `email_taken`), `WeakPassword` (422, `weak_password`), `InvalidCredentials` (401, `invalid_credentials`), `NotAuthenticated` (401, `not_authenticated`), `CsrfFailed` (403, `csrf_failed`), `TooManyAttempts` (429, `too_many_attempts`).
  - ORM `User(id: UUID, email: str, password_hash: str, created_at: datetime)` → table `users`; `UserSession(token_hash: str, user_id: UUID, csrf_token: str, created_at: datetime, expires_at: datetime)` → table `sessions`.
  - `passwords.hash_password(password: str) -> str`, `verify_password(password_hash: str, password: str) -> bool`, `needs_rehash(password_hash: str) -> bool`, `DUMMY_HASH: str`.
  - `service.MIN_PASSWORD_LENGTH = 10`; `hash_token(token: str) -> str`; `IssuedSession(token: str, csrf_token: str, expires_at: datetime)`; `SessionContext(user: User, csrf_token: str, token_hash: str)`; `AccountsService(db: AsyncSession, clock: Clock, session_ttl: timedelta)` with `signup(email, password) -> User`, `authenticate(email, password) -> User`, `create_session(user) -> IssuedSession`, `resolve_session(token: str) -> SessionContext | None`, `revoke_session(token_hash: str) -> None`. Service methods flush but never commit.

- [ ] **Step 1: Write the failing password tests**

`backend/tests/accounts/__init__.py`: empty.

`backend/tests/accounts/test_passwords.py`:
```python
from paperbull.accounts.passwords import DUMMY_HASH, hash_password, needs_rehash, verify_password


def test_hash_is_argon2id_and_verifies() -> None:
    h = hash_password("correct horse battery")
    assert h.startswith("$argon2id$")
    assert verify_password(h, "correct horse battery")
    assert not verify_password(h, "wrong password!!")


def test_verify_tolerates_garbage_hash() -> None:
    assert not verify_password("not-a-hash", "anything")


def test_fresh_hash_does_not_need_rehash() -> None:
    assert not needs_rehash(hash_password("another password"))


def test_dummy_hash_is_valid_argon2() -> None:
    assert DUMMY_HASH.startswith("$argon2id$")
```

- [ ] **Step 2: Run to verify failure**

Run: `cd backend && uv run pytest tests/accounts/test_passwords.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'paperbull.accounts'`.

- [ ] **Step 3: Implement errors and passwords**

`backend/src/paperbull/platform/errors.py`:
```python
class DomainError(Exception):
    code: str = "domain_error"
    status_code: int = 400

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message
```

`backend/src/paperbull/accounts/__init__.py`: empty.

`backend/src/paperbull/accounts/errors.py`:
```python
from paperbull.platform.errors import DomainError


class EmailAlreadyRegistered(DomainError):
    code, status_code = "email_taken", 409


class WeakPassword(DomainError):
    code, status_code = "weak_password", 422


class InvalidCredentials(DomainError):
    code, status_code = "invalid_credentials", 401


class NotAuthenticated(DomainError):
    code, status_code = "not_authenticated", 401


class CsrfFailed(DomainError):
    code, status_code = "csrf_failed", 403


class TooManyAttempts(DomainError):
    code, status_code = "too_many_attempts", 429
```

`backend/src/paperbull/accounts/passwords.py`:
```python
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

_hasher = PasswordHasher()  # argon2id with library-recommended parameters


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return _hasher.verify(password_hash, password)
    except (VerificationError, InvalidHashError):
        return False


def needs_rehash(password_hash: str) -> bool:
    return _hasher.check_needs_rehash(password_hash)


# Verified against when an email is unknown so response time doesn't reveal account existence.
DUMMY_HASH = hash_password("paperbull-timing-equaliser")
```

- [ ] **Step 4: Run password tests**

Run: `cd backend && uv run pytest tests/accounts/test_passwords.py -v`
Expected: 4 passed.

- [ ] **Step 5: Write the failing service tests**

`backend/tests/accounts/test_service.py`:
```python
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.accounts.errors import EmailAlreadyRegistered, InvalidCredentials, WeakPassword
from paperbull.accounts.service import AccountsService, hash_token
from paperbull.platform.clock import FakeClock

START = datetime(2026, 9, 15, 4, 0, tzinfo=UTC)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(START)


@pytest.fixture
def svc(db_session: AsyncSession, clock: FakeClock) -> AccountsService:
    return AccountsService(db_session, clock, session_ttl=timedelta(days=14))


async def test_signup_normalises_email(svc: AccountsService) -> None:
    user = await svc.signup("  Trader@Example.COM ", "long enough pw")
    assert user.email == "trader@example.com"
    assert user.created_at == START
    assert user.password_hash.startswith("$argon2id$")


async def test_signup_rejects_short_password(svc: AccountsService) -> None:
    with pytest.raises(WeakPassword):
        await svc.signup("a@example.com", "short")


async def test_signup_rejects_duplicate_email(svc: AccountsService) -> None:
    await svc.signup("a@example.com", "long enough pw")
    with pytest.raises(EmailAlreadyRegistered):
        await svc.signup("A@example.com", "another long pw")


async def test_authenticate(svc: AccountsService) -> None:
    await svc.signup("a@example.com", "long enough pw")
    assert (await svc.authenticate("A@EXAMPLE.com", "long enough pw")).email == "a@example.com"
    with pytest.raises(InvalidCredentials):
        await svc.authenticate("a@example.com", "wrong password")
    with pytest.raises(InvalidCredentials):
        await svc.authenticate("nobody@example.com", "long enough pw")


async def test_session_lifecycle(
    svc: AccountsService, db_session: AsyncSession, clock: FakeClock
) -> None:
    user = await svc.signup("a@example.com", "long enough pw")
    issued = await svc.create_session(user)
    await db_session.commit()
    assert issued.expires_at == START + timedelta(days=14)
    assert len(issued.token) >= 40 and len(issued.csrf_token) >= 40

    ctx = await svc.resolve_session(issued.token)
    assert ctx is not None
    assert ctx.user.id == user.id
    assert ctx.csrf_token == issued.csrf_token
    assert ctx.token_hash == hash_token(issued.token)

    assert await svc.resolve_session("not-a-real-token") is None

    await svc.revoke_session(ctx.token_hash)
    await db_session.commit()
    assert await svc.resolve_session(issued.token) is None


async def test_expired_session_is_rejected_and_deleted(
    svc: AccountsService, db_session: AsyncSession, clock: FakeClock
) -> None:
    user = await svc.signup("a@example.com", "long enough pw")
    issued = await svc.create_session(user)
    await db_session.commit()
    clock.advance(timedelta(days=14, seconds=1))
    assert await svc.resolve_session(issued.token) is None
    await db_session.commit()
    clock.set(START)
    assert await svc.resolve_session(issued.token) is None  # row was deleted
```

- [ ] **Step 6: Run to verify failure**

Run: `cd backend && uv run pytest tests/accounts/test_service.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'paperbull.accounts.service'`.

- [ ] **Step 7: Implement models and migration**

`backend/src/paperbull/accounts/models.py`:
```python
import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, String, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from paperbull.platform.db import Base


class User(Base):
    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    email: Mapped[str] = mapped_column(String(320), unique=True)
    password_hash: Mapped[str] = mapped_column(String)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class UserSession(Base):
    __tablename__ = "sessions"

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    csrf_token: Mapped[str] = mapped_column(String)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
```

`backend/alembic/versions/0002_users_sessions.py`:
```python
"""users and sessions

Revision ID: 0002
Revises: 0001
"""

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "users",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("email", sa.String(320), nullable=False, unique=True),
        sa.Column("password_hash", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "sessions",
        sa.Column("token_hash", sa.String(64), primary_key=True),
        sa.Column(
            "user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("csrf_token", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_sessions_user_id", "sessions", ["user_id"])


def downgrade() -> None:
    op.drop_index("ix_sessions_user_id", table_name="sessions")
    op.drop_table("sessions")
    op.drop_table("users")
```

In `backend/alembic/env.py`, add next to the calendar models import:
```python
import paperbull.accounts.models  # noqa: F401  (register tables)
```

- [ ] **Step 8: Implement the service**

`backend/src/paperbull/accounts/service.py`:
```python
import hashlib
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.accounts.errors import EmailAlreadyRegistered, InvalidCredentials, WeakPassword
from paperbull.accounts.models import User, UserSession
from paperbull.accounts.passwords import DUMMY_HASH, hash_password, needs_rehash, verify_password
from paperbull.platform.clock import Clock

MIN_PASSWORD_LENGTH = 10


@dataclass(frozen=True)
class IssuedSession:
    token: str
    csrf_token: str
    expires_at: datetime


@dataclass(frozen=True)
class SessionContext:
    user: User
    csrf_token: str
    token_hash: str


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _normalise_email(email: str) -> str:
    return email.strip().lower()


class AccountsService:
    def __init__(self, db: AsyncSession, clock: Clock, session_ttl: timedelta) -> None:
        self._db = db
        self._clock = clock
        self._ttl = session_ttl

    async def signup(self, email: str, password: str) -> User:
        email = _normalise_email(email)
        if len(password) < MIN_PASSWORD_LENGTH:
            raise WeakPassword(f"Password must be at least {MIN_PASSWORD_LENGTH} characters")
        if await self._find_by_email(email) is not None:
            raise EmailAlreadyRegistered("An account with this email already exists")
        user = User(
            id=uuid.uuid4(),
            email=email,
            password_hash=hash_password(password),
            created_at=self._clock.now(),
        )
        self._db.add(user)
        try:
            await self._db.flush()
        except IntegrityError as exc:  # concurrent signup with same email
            await self._db.rollback()
            raise EmailAlreadyRegistered("An account with this email already exists") from exc
        return user

    async def authenticate(self, email: str, password: str) -> User:
        user = await self._find_by_email(_normalise_email(email))
        if user is None:
            verify_password(DUMMY_HASH, password)
            raise InvalidCredentials("Incorrect email or password")
        if not verify_password(user.password_hash, password):
            raise InvalidCredentials("Incorrect email or password")
        if needs_rehash(user.password_hash):
            user.password_hash = hash_password(password)
        return user

    async def create_session(self, user: User) -> IssuedSession:
        token = secrets.token_urlsafe(32)
        csrf_token = secrets.token_urlsafe(32)
        now = self._clock.now()
        expires_at = now + self._ttl
        self._db.add(
            UserSession(
                token_hash=hash_token(token),
                user_id=user.id,
                csrf_token=csrf_token,
                created_at=now,
                expires_at=expires_at,
            )
        )
        await self._db.flush()
        return IssuedSession(token, csrf_token, expires_at)

    async def resolve_session(self, token: str) -> SessionContext | None:
        token_hash = hash_token(token)
        row = (
            await self._db.execute(
                select(UserSession, User)
                .join(User, User.id == UserSession.user_id)
                .where(UserSession.token_hash == token_hash)
            )
        ).first()
        if row is None:
            return None
        session, user = row.tuple()
        if session.expires_at <= self._clock.now():
            await self.revoke_session(token_hash)
            return None
        return SessionContext(user, session.csrf_token, token_hash)

    async def revoke_session(self, token_hash: str) -> None:
        await self._db.execute(delete(UserSession).where(UserSession.token_hash == token_hash))

    async def _find_by_email(self, email: str) -> User | None:
        return await self._db.scalar(select(User).where(User.email == email))
```

- [ ] **Step 9: Run tests to verify they pass**

Run: `cd backend && uv run pytest tests/accounts -v && uv run mypy && uv run ruff check .`
Expected: 10 passed; mypy and ruff clean.

- [ ] **Step 10: Commit**

```bash
git add backend/src/paperbull/platform/errors.py backend/src/paperbull/accounts backend/alembic backend/tests/accounts
git commit -m "feat(accounts): add users, argon2 passwords, and server-side sessions"
```

---

### Task 8: Login rate limiter

**Files:**
- Create: `backend/src/paperbull/accounts/rate_limit.py`, `backend/tests/accounts/test_rate_limit.py`

**Interfaces:**
- Consumes: `TooManyAttempts` (Task 7); fixture `redis_url` (Task 4).
- Produces: `login_key(email: str, client_ip: str) -> str`; `LoginRateLimiter(redis: Redis, max_attempts: int, window_seconds: int)` with `async check(key: str) -> None` (raises `TooManyAttempts` when failures ≥ max), `async record_failure(key: str) -> None`, `async reset(key: str) -> None`. Fixed window starting at the first failure.

- [ ] **Step 1: Write the failing tests**

`backend/tests/accounts/test_rate_limit.py`:
```python
from collections.abc import AsyncIterator

import pytest
from redis.asyncio import Redis

from paperbull.accounts.errors import TooManyAttempts
from paperbull.accounts.rate_limit import LoginRateLimiter, login_key


@pytest.fixture
async def redis(redis_url: str) -> AsyncIterator[Redis]:
    client = Redis.from_url(redis_url)
    await client.flushdb()
    yield client
    await client.aclose()


def test_login_key_normalises_email() -> None:
    assert login_key(" A@Example.com ", "1.2.3.4") == "ratelimit:login:a@example.com:1.2.3.4"


async def test_blocks_after_max_failures(redis: Redis) -> None:
    limiter = LoginRateLimiter(redis, max_attempts=3, window_seconds=60)
    key = login_key("a@example.com", "1.2.3.4")
    for _ in range(3):
        await limiter.check(key)
        await limiter.record_failure(key)
    with pytest.raises(TooManyAttempts, match="Try again in"):
        await limiter.check(key)


async def test_window_expiry_is_set_on_first_failure(redis: Redis) -> None:
    limiter = LoginRateLimiter(redis, max_attempts=3, window_seconds=60)
    key = login_key("a@example.com", "1.2.3.4")
    await limiter.record_failure(key)
    await limiter.record_failure(key)
    ttl = await redis.ttl(key)
    assert 0 < ttl <= 60


async def test_reset_clears_failures(redis: Redis) -> None:
    limiter = LoginRateLimiter(redis, max_attempts=1, window_seconds=60)
    key = login_key("a@example.com", "1.2.3.4")
    await limiter.record_failure(key)
    await limiter.reset(key)
    await limiter.check(key)  # does not raise


async def test_keys_are_independent(redis: Redis) -> None:
    limiter = LoginRateLimiter(redis, max_attempts=1, window_seconds=60)
    await limiter.record_failure(login_key("a@example.com", "1.1.1.1"))
    await limiter.check(login_key("a@example.com", "2.2.2.2"))
    await limiter.check(login_key("b@example.com", "1.1.1.1"))
```

- [ ] **Step 2: Run to verify failure**

Run: `cd backend && uv run pytest tests/accounts/test_rate_limit.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'paperbull.accounts.rate_limit'`.

- [ ] **Step 3: Implement**

`backend/src/paperbull/accounts/rate_limit.py`:
```python
from redis.asyncio import Redis

from paperbull.accounts.errors import TooManyAttempts


def login_key(email: str, client_ip: str) -> str:
    return f"ratelimit:login:{email.strip().lower()}:{client_ip}"


class LoginRateLimiter:
    def __init__(self, redis: Redis, max_attempts: int, window_seconds: int) -> None:
        self._redis = redis
        self._max = max_attempts
        self._window = window_seconds

    async def check(self, key: str) -> None:
        failures = int(await self._redis.get(key) or 0)
        if failures >= self._max:
            retry_in = max(int(await self._redis.ttl(key)), 1)
            raise TooManyAttempts(f"Too many login attempts. Try again in {retry_in} seconds.")

    async def record_failure(self, key: str) -> None:
        if int(await self._redis.incr(key)) == 1:
            await self._redis.expire(key, self._window)

    async def reset(self, key: str) -> None:
        await self._redis.delete(key)
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd backend && uv run pytest tests/accounts/test_rate_limit.py -v && uv run mypy`
Expected: 5 passed; mypy clean.

- [ ] **Step 5: Commit**

```bash
git add backend/src/paperbull/accounts/rate_limit.py backend/tests/accounts/test_rate_limit.py
git commit -m "feat(accounts): add redis-backed login rate limiter"
```

---

### Task 9: API application, error envelope, and auth endpoints

**Files:**
- Create: `backend/src/paperbull/api/__init__.py`, `backend/src/paperbull/api/middleware.py`, `backend/src/paperbull/api/errors.py`, `backend/src/paperbull/api/deps.py`, `backend/src/paperbull/api/app.py`, `backend/src/paperbull/accounts/routes.py`, `backend/tests/api/__init__.py`, `backend/tests/api/conftest.py`, `backend/tests/api/test_app.py`, `backend/tests/api/test_auth_api.py`

**Interfaces:**
- Consumes: `Settings` (Task 1); `Clock`, `SystemClock`, `FakeClock` (Task 3); `make_engine`, `make_sessionmaker` (Task 4); `DomainError` + accounts errors, `AccountsService`, `SessionContext` (Task 7); `LoginRateLimiter`, `login_key` (Task 8); fixtures `settings`, `db_session`, `redis_url`.
- Produces:
  - `create_app(settings: Settings | None = None, clock: Clock | None = None) -> FastAPI`; `app.state` has `settings`, `engine`, `sessionmaker`, `redis`, `clock`.
  - `deps.SESSION_COOKIE = "pb_session"`, `deps.CSRF_HEADER = "X-CSRF-Token"`, dependencies `get_db`, `get_clock`, `get_app_settings`, `get_accounts`, `get_login_limiter`, `current_session -> SessionContext`, `require_csrf -> SessionContext`. Later modules protect routes with `Depends(current_session)` (reads) and `Depends(require_csrf)` (writes).
  - Endpoints: `GET /api/v1/health` → `{"status": "ok"}`; `POST /api/v1/auth/signup` (201) and `POST /api/v1/auth/login` (200) → `{"user": {"id", "email"}, "csrf_token"}` + `pb_session` cookie; `GET /api/v1/auth/me` → same body; `POST /api/v1/auth/logout` (204, requires CSRF header).
  - Every response carries `X-Request-ID`; every error uses `{"error": {"code", "message", "request_id"}}`.
  - Test fixtures `api` (`ApiHarness(client: AsyncClient, clock: FakeClock, app: FastAPI)`) and helper `signup(client, email, password) -> dict[str, Any]` in `tests/api/conftest.py`.

- [ ] **Step 1: Write the test fixtures**

`backend/tests/api/__init__.py`: empty.

`backend/tests/api/conftest.py`:
```python
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.api.app import create_app
from paperbull.config import Settings
from paperbull.platform.clock import FakeClock

PASSWORD = "long enough pw"


@dataclass
class ApiHarness:
    client: AsyncClient
    clock: FakeClock
    app: FastAPI


@pytest.fixture
async def api(
    settings: Settings, db_session: AsyncSession, redis_url: str
) -> AsyncIterator[ApiHarness]:
    r = Redis.from_url(redis_url)
    await r.flushdb()
    await r.aclose()
    clock = FakeClock(datetime(2026, 9, 15, 4, 0, tzinfo=UTC))
    app = create_app(settings.model_copy(update={"login_max_attempts": 3}), clock=clock)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield ApiHarness(client, clock, app)
    await app.state.redis.aclose()
    await app.state.engine.dispose()


async def signup(client: AsyncClient, email: str, password: str = PASSWORD) -> dict[str, Any]:
    resp = await client.post("/api/v1/auth/signup", json={"email": email, "password": password})
    assert resp.status_code == 201, resp.text
    body: dict[str, Any] = resp.json()
    return body
```

- [ ] **Step 2: Write the failing app tests**

`backend/tests/api/test_app.py`:
```python
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from tests.api.conftest import ApiHarness


async def test_health(api: ApiHarness) -> None:
    resp = await api.client.get("/api/v1/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


async def test_request_id_generated_and_echoed(api: ApiHarness) -> None:
    generated = await api.client.get("/api/v1/health")
    assert len(generated.headers["X-Request-ID"]) == 32
    echoed = await api.client.get("/api/v1/health", headers={"X-Request-ID": "abc123"})
    assert echoed.headers["X-Request-ID"] == "abc123"


async def test_validation_error_envelope(api: ApiHarness) -> None:
    resp = await api.client.post("/api/v1/auth/login", json={"email": "not-an-email"})
    assert resp.status_code == 422
    err = resp.json()["error"]
    assert err["code"] == "validation_error"
    assert err["request_id"] == resp.headers["X-Request-ID"]


async def test_unhandled_error_envelope(api: ApiHarness) -> None:
    app: FastAPI = api.app

    @app.get("/boom")
    async def boom() -> None:
        raise RuntimeError("secret detail")

    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        resp = await client.get("/boom")
    assert resp.status_code == 500
    body = resp.json()
    assert body["error"]["code"] == "internal_error"
    assert "secret detail" not in resp.text
```

- [ ] **Step 3: Write the failing auth API tests**

`backend/tests/api/test_auth_api.py`:
```python
from datetime import timedelta

from tests.api.conftest import PASSWORD, ApiHarness, signup


async def test_signup_sets_http_only_cookie_and_returns_csrf(api: ApiHarness) -> None:
    resp = await api.client.post(
        "/api/v1/auth/signup", json={"email": "Trader@Example.com", "password": PASSWORD}
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["user"]["email"] == "trader@example.com"
    assert len(body["csrf_token"]) >= 40
    cookie = resp.headers["set-cookie"].lower()
    assert "pb_session=" in cookie and "httponly" in cookie and "samesite=lax" in cookie


async def test_me_requires_session(api: ApiHarness) -> None:
    resp = await api.client.get("/api/v1/auth/me")
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "not_authenticated"


async def test_me_returns_user_and_csrf(api: ApiHarness) -> None:
    created = await signup(api.client, "a@example.com")
    resp = await api.client.get("/api/v1/auth/me")
    assert resp.status_code == 200
    assert resp.json() == created


async def test_duplicate_signup_conflict(api: ApiHarness) -> None:
    await signup(api.client, "a@example.com")
    resp = await api.client.post(
        "/api/v1/auth/signup", json={"email": "a@example.com", "password": PASSWORD}
    )
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "email_taken"


async def test_weak_password(api: ApiHarness) -> None:
    resp = await api.client.post(
        "/api/v1/auth/signup", json={"email": "a@example.com", "password": "short"}
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "weak_password"


async def test_login_and_logout_flow(api: ApiHarness) -> None:
    await signup(api.client, "a@example.com")
    api.client.cookies.clear()

    login = await api.client.post(
        "/api/v1/auth/login", json={"email": "a@example.com", "password": PASSWORD}
    )
    assert login.status_code == 200
    csrf = login.json()["csrf_token"]

    no_csrf = await api.client.post("/api/v1/auth/logout")
    assert no_csrf.status_code == 403
    assert no_csrf.json()["error"]["code"] == "csrf_failed"

    logout = await api.client.post("/api/v1/auth/logout", headers={"X-CSRF-Token": csrf})
    assert logout.status_code == 204
    assert (await api.client.get("/api/v1/auth/me")).status_code == 401


async def test_wrong_password_then_rate_limited(api: ApiHarness) -> None:
    await signup(api.client, "a@example.com")
    api.client.cookies.clear()
    bad = {"email": "a@example.com", "password": "wrong password!"}
    for _ in range(3):
        resp = await api.client.post("/api/v1/auth/login", json=bad)
        assert resp.status_code == 401
        assert resp.json()["error"]["code"] == "invalid_credentials"
    good = {"email": "a@example.com", "password": PASSWORD}
    blocked = await api.client.post("/api/v1/auth/login", json=good)
    assert blocked.status_code == 429
    assert blocked.json()["error"]["code"] == "too_many_attempts"


async def test_successful_login_resets_failures(api: ApiHarness) -> None:
    await signup(api.client, "a@example.com")
    bad = {"email": "a@example.com", "password": "wrong password!"}
    good = {"email": "a@example.com", "password": PASSWORD}
    for _ in range(2):
        await api.client.post("/api/v1/auth/login", json=bad)
    assert (await api.client.post("/api/v1/auth/login", json=good)).status_code == 200
    for _ in range(2):
        await api.client.post("/api/v1/auth/login", json=bad)
    assert (await api.client.post("/api/v1/auth/login", json=good)).status_code == 200


async def test_session_expires(api: ApiHarness) -> None:
    await signup(api.client, "a@example.com")
    api.clock.advance(timedelta(days=14, seconds=1))
    assert (await api.client.get("/api/v1/auth/me")).status_code == 401
```

- [ ] **Step 4: Run to verify failure**

Run: `cd backend && uv run pytest tests/api -v`
Expected: ERROR — `ModuleNotFoundError: No module named 'paperbull.api'`.

- [ ] **Step 5: Implement middleware and error handlers**

`backend/src/paperbull/api/__init__.py`: empty.

`backend/src/paperbull/api/middleware.py`:
```python
import uuid

from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import Response

REQUEST_ID_HEADER = "X-Request-ID"


class RequestIdMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        request_id = request.headers.get(REQUEST_ID_HEADER) or uuid.uuid4().hex
        request.state.request_id = request_id
        response = await call_next(request)
        response.headers[REQUEST_ID_HEADER] = request_id
        return response
```

`backend/src/paperbull/api/errors.py`:
```python
import logging
import uuid

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from paperbull.api.middleware import REQUEST_ID_HEADER
from paperbull.platform.errors import DomainError

log = logging.getLogger("paperbull.api")


def _request_id(request: Request) -> str:
    rid = getattr(request.state, "request_id", None)
    return rid if isinstance(rid, str) else uuid.uuid4().hex


def error_response(request: Request, status: int, code: str, message: str) -> JSONResponse:
    rid = _request_id(request)
    return JSONResponse(
        status_code=status,
        content={"error": {"code": code, "message": message, "request_id": rid}},
        headers={REQUEST_ID_HEADER: rid},
    )


async def _domain_error(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, DomainError)
    return error_response(request, exc.status_code, exc.code, exc.message)


async def _validation_error(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, RequestValidationError)
    first = exc.errors()[0] if exc.errors() else {"msg": "Invalid request"}
    location = ".".join(str(p) for p in first.get("loc", ()) if p != "body")
    message = f"{location}: {first['msg']}" if location else str(first["msg"])
    return error_response(request, 422, "validation_error", message)


async def _unhandled_error(request: Request, exc: Exception) -> JSONResponse:
    log.exception("unhandled error", extra={"request_id": _request_id(request)})
    return error_response(request, 500, "internal_error", "Something went wrong")


def register_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(DomainError, _domain_error)
    app.add_exception_handler(RequestValidationError, _validation_error)
    app.add_exception_handler(Exception, _unhandled_error)
```

- [ ] **Step 6: Implement dependencies**

`backend/src/paperbull/api/deps.py`:
```python
import hmac
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Annotated

from fastapi import Depends, Request
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.accounts.errors import CsrfFailed, NotAuthenticated
from paperbull.accounts.rate_limit import LoginRateLimiter
from paperbull.accounts.service import AccountsService, SessionContext
from paperbull.config import Settings
from paperbull.platform.clock import Clock

SESSION_COOKIE = "pb_session"
CSRF_HEADER = "X-CSRF-Token"


def get_app_settings(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


def get_clock(request: Request) -> Clock:
    clock: Clock = request.app.state.clock
    return clock


def get_redis(request: Request) -> Redis:
    return request.app.state.redis


async def get_db(request: Request) -> AsyncIterator[AsyncSession]:
    async with request.app.state.sessionmaker() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise


DbSession = Annotated[AsyncSession, Depends(get_db)]
AppSettings = Annotated[Settings, Depends(get_app_settings)]


def get_accounts(
    db: DbSession, clock: Annotated[Clock, Depends(get_clock)], settings: AppSettings
) -> AccountsService:
    return AccountsService(db, clock, timedelta(days=settings.session_ttl_days))


def get_login_limiter(
    redis: Annotated[Redis, Depends(get_redis)], settings: AppSettings
) -> LoginRateLimiter:
    return LoginRateLimiter(redis, settings.login_max_attempts, settings.login_window_seconds)


Accounts = Annotated[AccountsService, Depends(get_accounts)]


async def current_session(request: Request, accounts: Accounts) -> SessionContext:
    token = request.cookies.get(SESSION_COOKIE)
    ctx = await accounts.resolve_session(token) if token else None
    if ctx is None:
        raise NotAuthenticated("Please log in")
    return ctx


async def require_csrf(
    request: Request, ctx: Annotated[SessionContext, Depends(current_session)]
) -> SessionContext:
    sent = request.headers.get(CSRF_HEADER, "")
    if not hmac.compare_digest(sent, ctx.csrf_token):
        raise CsrfFailed("Missing or invalid CSRF token")
    return ctx
```

- [ ] **Step 7: Implement auth routes**

`backend/src/paperbull/accounts/routes.py`:
```python
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, EmailStr, Field

from paperbull.accounts.errors import InvalidCredentials
from paperbull.accounts.models import User
from paperbull.accounts.rate_limit import LoginRateLimiter, login_key
from paperbull.accounts.service import IssuedSession, SessionContext
from paperbull.api.deps import (
    SESSION_COOKIE,
    Accounts,
    AppSettings,
    DbSession,
    current_session,
    get_login_limiter,
    require_csrf,
)
from paperbull.config import Settings

router = APIRouter(prefix="/auth", tags=["auth"])


class Credentials(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=256)


class UserOut(BaseModel):
    id: uuid.UUID
    email: str


class AuthOut(BaseModel):
    user: UserOut
    csrf_token: str


def _auth_out(user: User, csrf_token: str) -> AuthOut:
    return AuthOut(user=UserOut(id=user.id, email=user.email), csrf_token=csrf_token)


def _set_session_cookie(response: Response, issued: IssuedSession, settings: Settings) -> None:
    response.set_cookie(
        SESSION_COOKIE,
        issued.token,
        expires=issued.expires_at,
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
        path="/",
    )


@router.post("/signup", status_code=201)
async def signup(
    body: Credentials, response: Response, db: DbSession, accounts: Accounts, settings: AppSettings
) -> AuthOut:
    user = await accounts.signup(body.email, body.password)
    issued = await accounts.create_session(user)
    await db.commit()
    _set_session_cookie(response, issued, settings)
    return _auth_out(user, issued.csrf_token)


@router.post("/login")
async def login(
    body: Credentials,
    request: Request,
    response: Response,
    db: DbSession,
    accounts: Accounts,
    settings: AppSettings,
    limiter: Annotated[LoginRateLimiter, Depends(get_login_limiter)],
) -> AuthOut:
    key = login_key(body.email, request.client.host if request.client else "unknown")
    await limiter.check(key)
    try:
        user = await accounts.authenticate(body.email, body.password)
    except InvalidCredentials:
        await limiter.record_failure(key)
        raise
    await limiter.reset(key)
    issued = await accounts.create_session(user)
    await db.commit()
    _set_session_cookie(response, issued, settings)
    return _auth_out(user, issued.csrf_token)


@router.get("/me")
async def me(ctx: Annotated[SessionContext, Depends(current_session)]) -> AuthOut:
    return _auth_out(ctx.user, ctx.csrf_token)


@router.post("/logout", status_code=204)
async def logout(
    response: Response,
    db: DbSession,
    accounts: Accounts,
    ctx: Annotated[SessionContext, Depends(require_csrf)],
) -> Response:
    await accounts.revoke_session(ctx.token_hash)
    await db.commit()
    response.status_code = 204
    response.delete_cookie(SESSION_COOKIE, path="/")
    return response
```

- [ ] **Step 8: Implement the app factory**

`backend/src/paperbull/api/app.py`:
```python
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import APIRouter, FastAPI
from redis.asyncio import Redis

from paperbull.accounts.routes import router as auth_router
from paperbull.api.errors import register_error_handlers
from paperbull.api.middleware import RequestIdMiddleware
from paperbull.config import Settings, get_settings
from paperbull.platform.clock import Clock, SystemClock
from paperbull.platform.db import make_engine, make_sessionmaker


def create_app(settings: Settings | None = None, clock: Clock | None = None) -> FastAPI:
    settings = settings or get_settings()
    engine = make_engine(settings.database_url)
    redis = Redis.from_url(settings.redis_url)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        await redis.aclose()
        await engine.dispose()

    app = FastAPI(title="PaperBull", lifespan=lifespan)
    app.state.settings = settings
    app.state.engine = engine
    app.state.sessionmaker = make_sessionmaker(engine)
    app.state.redis = redis
    app.state.clock = clock or SystemClock()

    app.add_middleware(RequestIdMiddleware)
    register_error_handlers(app)

    api = APIRouter(prefix="/api/v1")

    @api.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    api.include_router(auth_router)
    app.include_router(api)
    return app
```

- [ ] **Step 9: Run tests to verify they pass**

Run: `cd backend && uv run pytest tests/api -v`
Expected: 13 passed.

- [ ] **Step 10: Full backend gate**

Run: `make backend-check`
Expected: ruff, format, mypy clean; all backend tests pass.

- [ ] **Step 11: Smoke-run the real server**

Run: `make up && cd backend && uv run alembic upgrade head && (uv run uvicorn --factory paperbull.api.app:create_app --port 8000 > /tmp/pb-api.log 2>&1 &) && sleep 5 && curl -s localhost:8000/api/v1/health; pkill -f "paperbull.api.app:create_app"`
Expected: `{"status":"ok"}`.

- [ ] **Step 12: Commit**

```bash
git add backend/src/paperbull/api backend/src/paperbull/accounts/routes.py backend/tests/api
git commit -m "feat(api): add app factory, error envelope, request ids, and auth endpoints"
```

---

### Task 10: Frontend scaffold and API client

**Files:**
- Create: `frontend/package.json`, `frontend/tsconfig.json`, `frontend/vite.config.ts`, `frontend/index.html`, `frontend/src/index.css`, `frontend/src/main.tsx`, `frontend/src/App.tsx`, `frontend/src/test/setup.ts`, `frontend/src/test/fetchMock.ts`, `frontend/src/api/client.ts`, `frontend/src/api/client.test.ts`, `frontend/src/api/auth.ts`

**Interfaces:**
- Produces:
  - `api/client.ts`: `class ApiError extends Error { status: number; code: string; requestId?: string }`; `setCsrfToken(token: string | null): void`; `apiFetch<T>(path: string, init?: { method?: "GET" | "POST" | "PUT" | "DELETE"; body?: unknown }): Promise<T>` — prefixes `/api/v1`, sends cookies, adds `X-CSRF-Token` on non-GET when a token is set, maps the error envelope to `ApiError`, returns `undefined` for 204.
  - `api/auth.ts`: `interface User { id: string; email: string }`, `interface AuthResponse { user: User; csrf_token: string }`, `authApi.me()`, `authApi.login(email, password)`, `authApi.signup(email, password)`, `authApi.logout()`.
  - `test/fetchMock.ts`: `mockFetch(routes: Record<string, Handler>)` where keys are `"METHOD /api/v1/path"` and `Handler = (init?: RequestInit) => { status: number; body?: unknown }`; returns the `vi.fn`.
  - npm scripts: `dev`, `build`, `typecheck`, `test`, `e2e`.

- [ ] **Step 1: Create package and install dependencies**

`frontend/package.json`:
```json
{
  "name": "paperbull-frontend",
  "private": true,
  "type": "module",
  "scripts": {
    "dev": "vite",
    "build": "tsc --noEmit && vite build",
    "typecheck": "tsc --noEmit",
    "test": "vitest run",
    "e2e": "playwright test"
  }
}
```

Run:
```bash
cd frontend
npm install react react-dom react-router @tanstack/react-query
npm install -D typescript vite @vitejs/plugin-react tailwindcss @tailwindcss/vite \
  vitest jsdom @testing-library/react @testing-library/user-event @testing-library/jest-dom \
  @types/react @types/react-dom @playwright/test
npx playwright install chromium
```
Expected: `package.json` gains `dependencies`/`devDependencies`; `package-lock.json` created.

- [ ] **Step 2: Add config and entry files**

`frontend/tsconfig.json`:
```json
{
  "compilerOptions": {
    "target": "ES2022",
    "lib": ["ES2022", "DOM", "DOM.Iterable"],
    "module": "ESNext",
    "moduleResolution": "bundler",
    "jsx": "react-jsx",
    "strict": true,
    "noUnusedLocals": true,
    "noUnusedParameters": true,
    "noFallthroughCasesInSwitch": true,
    "isolatedModules": true,
    "skipLibCheck": true,
    "noEmit": true
  },
  "include": ["src", "e2e", "vite.config.ts", "playwright.config.ts"]
}
```

`frontend/vite.config.ts`:
```ts
/// <reference types="vitest/config" />
import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

export default defineConfig({
  plugins: [react(), tailwindcss()],
  server: { port: 5173, proxy: { "/api": "http://localhost:8000" } },
  test: {
    environment: "jsdom",
    setupFiles: ["./src/test/setup.ts"],
    include: ["src/**/*.test.{ts,tsx}"],
  },
});
```

`frontend/index.html`:
```html
<!doctype html>
<html lang="en">
  <head>
    <meta charset="UTF-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1.0" />
    <title>PaperBull</title>
  </head>
  <body class="bg-slate-50 text-slate-900">
    <div id="root"></div>
    <script type="module" src="/src/main.tsx"></script>
  </body>
</html>
```

`frontend/src/index.css`:
```css
@import "tailwindcss";
```

`frontend/src/App.tsx` (temporary; replaced in Task 11):
```tsx
export default function App() {
  return <p>PaperBull</p>;
}
```

`frontend/src/main.tsx`:
```tsx
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { BrowserRouter } from "react-router";
import App from "./App";
import "./index.css";

const queryClient = new QueryClient();

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <QueryClientProvider client={queryClient}>
      <BrowserRouter>
        <App />
      </BrowserRouter>
    </QueryClientProvider>
  </StrictMode>,
);
```

`frontend/src/test/setup.ts`:
```ts
import "@testing-library/jest-dom/vitest";
import { cleanup } from "@testing-library/react";
import { afterEach, vi } from "vitest";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});
```

`frontend/src/test/fetchMock.ts`:
```ts
import { vi } from "vitest";

export type Handler = (init?: RequestInit) => { status: number; body?: unknown };

export function mockFetch(routes: Record<string, Handler>) {
  const fn = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = typeof input === "string" ? input : input.toString();
    const key = `${init?.method ?? "GET"} ${url}`;
    const handler = routes[key];
    if (!handler) throw new Error(`Unmocked fetch: ${key}`);
    const { status, body } = handler(init);
    return new Response(status === 204 ? null : JSON.stringify(body ?? {}), {
      status,
      headers: { "Content-Type": "application/json" },
    });
  });
  vi.stubGlobal("fetch", fn);
  return fn;
}
```

- [ ] **Step 3: Write the failing client tests**

`frontend/src/api/client.test.ts`:
```ts
import { afterEach, describe, expect, it } from "vitest";
import { mockFetch } from "../test/fetchMock";
import { ApiError, apiFetch, setCsrfToken } from "./client";

afterEach(() => setCsrfToken(null));

describe("apiFetch", () => {
  it("prefixes the API path and parses JSON", async () => {
    mockFetch({ "GET /api/v1/health": () => ({ status: 200, body: { status: "ok" } }) });
    await expect(apiFetch<{ status: string }>("/health")).resolves.toEqual({ status: "ok" });
  });

  it("adds the CSRF header on writes but not reads", async () => {
    setCsrfToken("tok");
    const fn = mockFetch({
      "GET /api/v1/auth/me": () => ({ status: 200, body: {} }),
      "POST /api/v1/auth/logout": () => ({ status: 204 }),
    });
    await apiFetch("/auth/me");
    await apiFetch("/auth/logout", { method: "POST" });
    const getHeaders = fn.mock.calls[0][1]?.headers as Record<string, string>;
    const postHeaders = fn.mock.calls[1][1]?.headers as Record<string, string>;
    expect(getHeaders["X-CSRF-Token"]).toBeUndefined();
    expect(postHeaders["X-CSRF-Token"]).toBe("tok");
  });

  it("returns undefined for 204", async () => {
    mockFetch({ "POST /api/v1/auth/logout": () => ({ status: 204 }) });
    await expect(apiFetch("/auth/logout", { method: "POST" })).resolves.toBeUndefined();
  });

  it("maps the error envelope to ApiError", async () => {
    mockFetch({
      "POST /api/v1/auth/login": () => ({
        status: 401,
        body: { error: { code: "invalid_credentials", message: "Incorrect email or password", request_id: "r1" } },
      }),
    });
    const err = await apiFetch("/auth/login", { method: "POST", body: {} }).catch((e) => e);
    expect(err).toBeInstanceOf(ApiError);
    expect(err).toMatchObject({ status: 401, code: "invalid_credentials", requestId: "r1" });
    expect(err.message).toBe("Incorrect email or password");
  });
});
```

- [ ] **Step 4: Run to verify failure**

Run: `cd frontend && npm test`
Expected: FAIL — cannot resolve `./client`.

- [ ] **Step 5: Implement client and auth API**

`frontend/src/api/client.ts`:
```ts
export class ApiError extends Error {
  constructor(
    public readonly status: number,
    public readonly code: string,
    message: string,
    public readonly requestId?: string,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

let csrfToken: string | null = null;

export function setCsrfToken(token: string | null): void {
  csrfToken = token;
}

type Method = "GET" | "POST" | "PUT" | "DELETE";

export async function apiFetch<T>(
  path: string,
  init: { method?: Method; body?: unknown } = {},
): Promise<T> {
  const method = init.method ?? "GET";
  const headers: Record<string, string> = {};
  if (init.body !== undefined) headers["Content-Type"] = "application/json";
  if (method !== "GET" && csrfToken) headers["X-CSRF-Token"] = csrfToken;

  const res = await fetch(`/api/v1${path}`, {
    method,
    headers,
    credentials: "same-origin",
    body: init.body === undefined ? undefined : JSON.stringify(init.body),
  });
  if (res.status === 204) return undefined as T;

  const data: unknown = await res.json().catch(() => null);
  if (!res.ok) {
    const envelope = (data as { error?: { code?: string; message?: string; request_id?: string } } | null)?.error;
    throw new ApiError(
      res.status,
      envelope?.code ?? "http_error",
      envelope?.message ?? `Request failed (${res.status})`,
      envelope?.request_id,
    );
  }
  return data as T;
}
```

`frontend/src/api/auth.ts`:
```ts
import { apiFetch } from "./client";

export interface User {
  id: string;
  email: string;
}

export interface AuthResponse {
  user: User;
  csrf_token: string;
}

export const authApi = {
  me: () => apiFetch<AuthResponse>("/auth/me"),
  login: (email: string, password: string) =>
    apiFetch<AuthResponse>("/auth/login", { method: "POST", body: { email, password } }),
  signup: (email: string, password: string) =>
    apiFetch<AuthResponse>("/auth/signup", { method: "POST", body: { email, password } }),
  logout: () => apiFetch<void>("/auth/logout", { method: "POST" }),
};
```

- [ ] **Step 6: Run tests and typecheck**

Run: `cd frontend && npm test && npm run typecheck && npm run build`
Expected: 4 tests pass; typecheck and build succeed.

- [ ] **Step 7: Commit**

```bash
git add frontend/package.json frontend/package-lock.json frontend/tsconfig.json frontend/vite.config.ts frontend/index.html frontend/src
git commit -m "feat(frontend): scaffold vite react app with typed api client"
```

---

### Task 11: Auth pages and app shell

**Files:**
- Create: `frontend/src/auth/AuthContext.tsx`, `frontend/src/auth/RequireAuth.tsx`, `frontend/src/auth/LoginPage.tsx`, `frontend/src/auth/SignupPage.tsx`, `frontend/src/auth/LoginPage.test.tsx`, `frontend/src/layout/AppShell.tsx`, `frontend/src/layout/AppShell.test.tsx`, `frontend/src/pages/DashboardPage.tsx`, `frontend/src/pages/ComingSoonPage.tsx`
- Modify: `frontend/src/App.tsx` (replace), `frontend/src/main.tsx` (wrap with `AuthProvider`)

**Interfaces:**
- Consumes: `authApi`, `AuthResponse`, `User` (Task 10); `ApiError`, `setCsrfToken` (Task 10); `mockFetch` (Task 10).
- Produces:
  - `AuthProvider` component; `useAuth(): { state: AuthState; login(email, password): Promise<void>; signup(email, password): Promise<void>; logout(): Promise<void> }` where `AuthState = { status: "loading" } | { status: "anonymous" } | { status: "authenticated"; user: User }`.
  - `<RequireAuth />` route guard (redirects to `/login`).
  - `<AppShell />` layout: sidebar links `Dashboard (/)`, `Recommendations (/recommendations)`, `Portfolio (/portfolio)`, `Orders (/orders)`, `Watchlist (/watchlist)`, `Track record (/track-record)`, `System status (/system)`; header with user email and "Log out".
  - `App` routes: `/login`, `/signup`, and guarded shell routes above.

- [ ] **Step 1: Write the failing UI tests**

`frontend/src/auth/LoginPage.test.tsx`:
```tsx
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router";
import { describe, expect, it } from "vitest";
import App from "../App";
import { mockFetch } from "../test/fetchMock";
import { AuthProvider } from "./AuthContext";

const unauthenticated = () => ({
  status: 401,
  body: { error: { code: "not_authenticated", message: "Please log in", request_id: "r" } },
});

function renderAt(path: string) {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <AuthProvider>
        <App />
      </AuthProvider>
    </MemoryRouter>,
  );
}

describe("login", () => {
  it("redirects anonymous users to login", async () => {
    mockFetch({ "GET /api/v1/auth/me": unauthenticated });
    renderAt("/portfolio");
    expect(await screen.findByRole("heading", { name: "Log in to PaperBull" })).toBeInTheDocument();
  });

  it("logs in and lands on the dashboard", async () => {
    const fetchFn = mockFetch({
      "GET /api/v1/auth/me": unauthenticated,
      "POST /api/v1/auth/login": () => ({
        status: 200,
        body: { user: { id: "u1", email: "a@example.com" }, csrf_token: "csrf" },
      }),
    });
    renderAt("/login");
    const user = userEvent.setup();
    await user.type(await screen.findByLabelText("Email"), "a@example.com");
    await user.type(screen.getByLabelText("Password"), "long enough pw");
    await user.click(screen.getByRole("button", { name: "Log in" }));

    expect(await screen.findByRole("heading", { name: "Dashboard" })).toBeInTheDocument();
    const loginCall = fetchFn.mock.calls.find(([url]) => url === "/api/v1/auth/login");
    expect(JSON.parse(String(loginCall?.[1]?.body))).toEqual({
      email: "a@example.com",
      password: "long enough pw",
    });
  });

  it("shows the server error message", async () => {
    mockFetch({
      "GET /api/v1/auth/me": unauthenticated,
      "POST /api/v1/auth/login": () => ({
        status: 401,
        body: { error: { code: "invalid_credentials", message: "Incorrect email or password", request_id: "r" } },
      }),
    });
    renderAt("/login");
    const user = userEvent.setup();
    await user.type(await screen.findByLabelText("Email"), "a@example.com");
    await user.type(screen.getByLabelText("Password"), "wrong password");
    await user.click(screen.getByRole("button", { name: "Log in" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Incorrect email or password");
  });
});
```

`frontend/src/layout/AppShell.test.tsx`:
```tsx
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router";
import { describe, expect, it } from "vitest";
import App from "../App";
import { AuthProvider } from "../auth/AuthContext";
import { mockFetch } from "../test/fetchMock";

const me = () => ({
  status: 200,
  body: { user: { id: "u1", email: "a@example.com" }, csrf_token: "csrf-123" },
});

function renderAt(path: string) {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <AuthProvider>
        <App />
      </AuthProvider>
    </MemoryRouter>,
  );
}

describe("app shell", () => {
  it("shows sidebar navigation and the signed-in email", async () => {
    mockFetch({ "GET /api/v1/auth/me": me });
    renderAt("/");
    const nav = await screen.findByRole("navigation", { name: "Main" });
    for (const label of [
      "Dashboard",
      "Recommendations",
      "Portfolio",
      "Orders",
      "Watchlist",
      "Track record",
      "System status",
    ]) {
      expect(within(nav).getByRole("link", { name: label })).toBeInTheDocument();
    }
    expect(screen.getByText("a@example.com")).toBeInTheDocument();
  });

  it("navigates to a later-milestone page", async () => {
    mockFetch({ "GET /api/v1/auth/me": me });
    renderAt("/");
    await userEvent.setup().click(await screen.findByRole("link", { name: "Track record" }));
    expect(await screen.findByRole("heading", { name: "Track record" })).toBeInTheDocument();
    expect(screen.getByText(/milestone M3/)).toBeInTheDocument();
  });

  it("logs out with the CSRF token and returns to login", async () => {
    const fetchFn = mockFetch({
      "GET /api/v1/auth/me": me,
      "POST /api/v1/auth/logout": () => ({ status: 204 }),
    });
    renderAt("/");
    await userEvent.setup().click(await screen.findByRole("button", { name: "Log out" }));
    expect(await screen.findByRole("heading", { name: "Log in to PaperBull" })).toBeInTheDocument();
    const logoutCall = fetchFn.mock.calls.find(([url]) => url === "/api/v1/auth/logout");
    expect((logoutCall?.[1]?.headers as Record<string, string>)["X-CSRF-Token"]).toBe("csrf-123");
  });
});
```

- [ ] **Step 2: Run to verify failure**

Run: `cd frontend && npm test`
Expected: FAIL — cannot resolve `./AuthContext` / `../auth/AuthContext`.

- [ ] **Step 3: Implement auth context and guard**

`frontend/src/auth/AuthContext.tsx`:
```tsx
import { createContext, useCallback, useContext, useEffect, useMemo, useState, type ReactNode } from "react";
import { authApi, type AuthResponse, type User } from "../api/auth";
import { setCsrfToken } from "../api/client";

export type AuthState =
  | { status: "loading" }
  | { status: "anonymous" }
  | { status: "authenticated"; user: User };

interface AuthContextValue {
  state: AuthState;
  login(email: string, password: string): Promise<void>;
  signup(email: string, password: string): Promise<void>;
  logout(): Promise<void>;
}

const AuthContext = createContext<AuthContextValue | null>(null);

export function AuthProvider({ children }: { children: ReactNode }) {
  const [state, setState] = useState<AuthState>({ status: "loading" });

  const accept = useCallback((res: AuthResponse) => {
    setCsrfToken(res.csrf_token);
    setState({ status: "authenticated", user: res.user });
  }, []);

  useEffect(() => {
    let cancelled = false;
    authApi
      .me()
      .then((res) => !cancelled && accept(res))
      .catch(() => !cancelled && setState({ status: "anonymous" }));
    return () => {
      cancelled = true;
    };
  }, [accept]);

  const value = useMemo<AuthContextValue>(
    () => ({
      state,
      login: async (email, password) => accept(await authApi.login(email, password)),
      signup: async (email, password) => accept(await authApi.signup(email, password)),
      logout: async () => {
        await authApi.logout();
        setCsrfToken(null);
        setState({ status: "anonymous" });
      },
    }),
    [state, accept],
  );

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth(): AuthContextValue {
  const ctx = useContext(AuthContext);
  if (!ctx) throw new Error("useAuth must be used inside AuthProvider");
  return ctx;
}
```

`frontend/src/auth/RequireAuth.tsx`:
```tsx
import { Navigate, Outlet, useLocation } from "react-router";
import { useAuth } from "./AuthContext";

export function RequireAuth() {
  const { state } = useAuth();
  const location = useLocation();
  if (state.status === "loading") return <p className="p-8 text-slate-500">Loading…</p>;
  if (state.status === "anonymous") return <Navigate to="/login" replace state={{ from: location.pathname }} />;
  return <Outlet />;
}
```

- [ ] **Step 4: Implement login and signup pages**

`frontend/src/auth/LoginPage.tsx`:
```tsx
import { useState, type FormEvent, type ReactNode } from "react";
import { Link, Navigate, useLocation, useNavigate } from "react-router";
import { ApiError } from "../api/client";
import { useAuth } from "./AuthContext";

export function AuthForm(props: {
  title: string;
  submitLabel: string;
  passwordHint?: string;
  onSubmit(email: string, password: string): Promise<void>;
  footer: ReactNode;
}) {
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  async function handle(e: FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      await props.onSubmit(email, password);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Something went wrong");
    } finally {
      setBusy(false);
    }
  }

  return (
    <main className="flex min-h-screen items-center justify-center p-4">
      <form onSubmit={handle} className="w-full max-w-sm space-y-4 rounded-xl border border-slate-200 bg-white p-6 shadow-sm">
        <h1 className="text-xl font-semibold">{props.title}</h1>
        {error && (
          <p role="alert" className="rounded-md bg-red-50 px-3 py-2 text-sm text-red-700">
            {error}
          </p>
        )}
        <label className="block text-sm">
          <span className="mb-1 block font-medium">Email</span>
          <input
            type="email"
            required
            autoComplete="email"
            value={email}
            onChange={(e) => setEmail(e.target.value)}
            className="w-full rounded-md border border-slate-300 px-3 py-2"
          />
        </label>
        <label className="block text-sm">
          <span className="mb-1 block font-medium">Password</span>
          <input
            type="password"
            required
            autoComplete="current-password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            className="w-full rounded-md border border-slate-300 px-3 py-2"
          />
          {props.passwordHint && <span className="mt-1 block text-xs text-slate-500">{props.passwordHint}</span>}
        </label>
        <button
          type="submit"
          disabled={busy}
          className="w-full rounded-md bg-emerald-600 px-3 py-2 font-medium text-white hover:bg-emerald-700 disabled:opacity-60"
        >
          {props.submitLabel}
        </button>
        <p className="text-center text-sm text-slate-600">{props.footer}</p>
      </form>
    </main>
  );
}

export function LoginPage() {
  const { state, login } = useAuth();
  const navigate = useNavigate();
  const from = (useLocation().state as { from?: string } | null)?.from ?? "/";
  if (state.status === "authenticated") return <Navigate to={from} replace />;
  return (
    <AuthForm
      title="Log in to PaperBull"
      submitLabel="Log in"
      onSubmit={async (email, password) => {
        await login(email, password);
        navigate(from, { replace: true });
      }}
      footer={
        <>
          New here? <Link to="/signup" className="text-emerald-700 underline">Create an account</Link>
        </>
      }
    />
  );
}
```

`frontend/src/auth/SignupPage.tsx`:
```tsx
import { Link, Navigate, useNavigate } from "react-router";
import { useAuth } from "./AuthContext";
import { AuthForm } from "./LoginPage";

export function SignupPage() {
  const { state, signup } = useAuth();
  const navigate = useNavigate();
  if (state.status === "authenticated") return <Navigate to="/" replace />;
  return (
    <AuthForm
      title="Create your PaperBull account"
      submitLabel="Create account"
      passwordHint="At least 10 characters"
      onSubmit={async (email, password) => {
        await signup(email, password);
        navigate("/", { replace: true });
      }}
      footer={
        <>
          Already have an account? <Link to="/login" className="text-emerald-700 underline">Log in</Link>
        </>
      }
    />
  );
}
```

- [ ] **Step 5: Implement shell, pages, and routes**

`frontend/src/layout/AppShell.tsx`:
```tsx
import { NavLink, Outlet } from "react-router";
import { useAuth } from "../auth/AuthContext";

const LINKS = [
  { to: "/", label: "Dashboard", icon: "🏠" },
  { to: "/recommendations", label: "Recommendations", icon: "✨" },
  { to: "/portfolio", label: "Portfolio", icon: "💼" },
  { to: "/orders", label: "Orders", icon: "🧾" },
  { to: "/watchlist", label: "Watchlist", icon: "⭐" },
  { to: "/track-record", label: "Track record", icon: "📈" },
  { to: "/system", label: "System status", icon: "🩺" },
];

export function AppShell() {
  const { state, logout } = useAuth();
  const email = state.status === "authenticated" ? state.user.email : "";

  return (
    <div className="flex min-h-screen flex-col md:flex-row">
      <aside className="border-b border-slate-200 bg-white md:w-56 md:border-b-0 md:border-r">
        <div className="px-4 py-4 text-lg font-bold">PaperBull</div>
        <nav aria-label="Main" className="flex gap-1 overflow-x-auto px-2 pb-2 md:flex-col md:pb-4">
          {LINKS.map((l) => (
            <NavLink
              key={l.to}
              to={l.to}
              end={l.to === "/"}
              className={({ isActive }) =>
                `whitespace-nowrap rounded-md px-3 py-2 text-sm ${
                  isActive ? "bg-emerald-50 font-semibold text-emerald-700" : "text-slate-600 hover:bg-slate-100"
                }`
              }
            >
              <span aria-hidden="true" className="mr-2">{l.icon}</span>
              {l.label}
            </NavLink>
          ))}
        </nav>
      </aside>
      <div className="flex flex-1 flex-col">
        <header className="flex items-center justify-end gap-3 border-b border-slate-200 bg-white px-4 py-3">
          <span className="text-sm text-slate-600">{email}</span>
          <button onClick={() => void logout()} className="rounded-md border border-slate-300 px-3 py-1 text-sm hover:bg-slate-100">
            Log out
          </button>
        </header>
        <main className="flex-1 p-4 md:p-6">
          <Outlet />
        </main>
      </div>
    </div>
  );
}
```

`frontend/src/pages/DashboardPage.tsx`:
```tsx
import { useAuth } from "../auth/AuthContext";

export function DashboardPage() {
  const { state } = useAuth();
  return (
    <section className="space-y-2">
      <h1 className="text-2xl font-semibold">Dashboard</h1>
      <p className="text-slate-600">
        Welcome{state.status === "authenticated" ? `, ${state.user.email}` : ""}. Your practice portfolio will
        appear here once paper trading is available (milestone M2).
      </p>
    </section>
  );
}
```

`frontend/src/pages/ComingSoonPage.tsx`:
```tsx
export function ComingSoonPage({ title, milestone }: { title: string; milestone: string }) {
  return (
    <section className="space-y-2">
      <h1 className="text-2xl font-semibold">{title}</h1>
      <p className="text-slate-600">This page is built in milestone {milestone}.</p>
    </section>
  );
}
```

`frontend/src/App.tsx` (replace whole file):
```tsx
import { Route, Routes } from "react-router";
import { LoginPage } from "./auth/LoginPage";
import { RequireAuth } from "./auth/RequireAuth";
import { SignupPage } from "./auth/SignupPage";
import { AppShell } from "./layout/AppShell";
import { ComingSoonPage } from "./pages/ComingSoonPage";
import { DashboardPage } from "./pages/DashboardPage";

export default function App() {
  return (
    <Routes>
      <Route path="/login" element={<LoginPage />} />
      <Route path="/signup" element={<SignupPage />} />
      <Route element={<RequireAuth />}>
        <Route element={<AppShell />}>
          <Route index element={<DashboardPage />} />
          <Route path="recommendations" element={<ComingSoonPage title="Recommendations" milestone="M3" />} />
          <Route path="portfolio" element={<ComingSoonPage title="Portfolio" milestone="M2" />} />
          <Route path="orders" element={<ComingSoonPage title="Orders" milestone="M2" />} />
          <Route path="watchlist" element={<ComingSoonPage title="Watchlist" milestone="M2" />} />
          <Route path="track-record" element={<ComingSoonPage title="Track record" milestone="M3" />} />
          <Route path="system" element={<ComingSoonPage title="System status" milestone="M1" />} />
        </Route>
      </Route>
    </Routes>
  );
}
```

In `frontend/src/main.tsx`, add `import { AuthProvider } from "./auth/AuthContext";` and wrap `<App />`:
```tsx
      <BrowserRouter>
        <AuthProvider>
          <App />
        </AuthProvider>
      </BrowserRouter>
```

- [ ] **Step 6: Run tests, typecheck, build**

Run: `cd frontend && npm test && npm run typecheck && npm run build`
Expected: 10 tests pass (4 client + 3 login + 3 shell); typecheck and build succeed.

- [ ] **Step 7: Commit**

```bash
git add frontend/src
git commit -m "feat(frontend): add auth flow and sidebar app shell"
```

---

### Task 12: End-to-end test, full quality gate, and README

**Files:**
- Create: `frontend/playwright.config.ts`, `frontend/e2e/auth.spec.ts`, `README.md`
- Modify: `Makefile`

**Interfaces:**
- Consumes: all previous tasks.
- Produces: `make check` (backend gate + market_data coverage ≥ 90 % + frontend typecheck/tests + Playwright), `make e2e`, `make dev-api`, `make dev-web`, `make seed-calendar`.

- [ ] **Step 1: Write the Playwright config and failing E2E test**

`frontend/playwright.config.ts`:
```ts
import { defineConfig, devices } from "@playwright/test";

export default defineConfig({
  testDir: "e2e",
  timeout: 30_000,
  use: { baseURL: "http://localhost:5173", trace: "retain-on-failure" },
  projects: [{ name: "chromium", use: { ...devices["Desktop Chrome"] } }],
  webServer: [
    {
      command:
        "cd ../backend && uv run alembic upgrade head && uv run uvicorn --factory paperbull.api.app:create_app --port 8000",
      url: "http://localhost:8000/api/v1/health",
      reuseExistingServer: true,
      timeout: 60_000,
    },
    { command: "npm run dev", url: "http://localhost:5173", reuseExistingServer: true, timeout: 60_000 },
  ],
});
```

`frontend/e2e/auth.spec.ts`:
```ts
import { expect, test } from "@playwright/test";

test("sign up, navigate, log out, log back in, survive reload", async ({ page }) => {
  const email = `e2e-${Date.now()}@example.com`;
  const password = "long enough pw";

  await page.goto("/");
  await expect(page.getByRole("heading", { name: "Log in to PaperBull" })).toBeVisible();

  await page.getByRole("link", { name: "Create an account" }).click();
  await page.getByLabel("Email").fill(email);
  await page.getByLabel("Password").fill(password);
  await page.getByRole("button", { name: "Create account" }).click();

  await expect(page.getByRole("heading", { name: "Dashboard" })).toBeVisible();
  await expect(page.getByText(email).first()).toBeVisible();

  await page.getByRole("navigation", { name: "Main" }).getByRole("link", { name: "Track record" }).click();
  await expect(page.getByRole("heading", { name: "Track record" })).toBeVisible();

  await page.getByRole("button", { name: "Log out" }).click();
  await expect(page.getByRole("heading", { name: "Log in to PaperBull" })).toBeVisible();

  await page.getByLabel("Email").fill(email);
  await page.getByLabel("Password").fill(password);
  await page.getByRole("button", { name: "Log in" }).click();
  await expect(page.getByRole("heading", { name: "Dashboard" })).toBeVisible();

  await page.reload();
  await expect(page.getByRole("heading", { name: "Dashboard" })).toBeVisible();
});

test("wrong password shows an error", async ({ page }) => {
  await page.goto("/login");
  await page.getByLabel("Email").fill(`nobody-${Date.now()}@example.com`);
  await page.getByLabel("Password").fill("wrong password");
  await page.getByRole("button", { name: "Log in" }).click();
  await expect(page.getByRole("alert")).toHaveText("Incorrect email or password");
});
```

- [ ] **Step 2: Run E2E to verify it passes against the real stack**

Run: `make up && cd frontend && npx playwright test`
Expected: 2 passed. (If it fails, open `frontend/playwright-report` / trace and fix the app, not the test, unless the test contradicts the spec.)

- [ ] **Step 3: Complete the Makefile**

Replace `Makefile` with:
```makefile
.PHONY: up down dev-api dev-web seed-calendar backend-check coverage-market-data frontend-check e2e check

up:
	docker compose up -d postgres redis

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
```

- [ ] **Step 4: Write README**

`README.md`:
````markdown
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
````

- [ ] **Step 5: Run the full gate**

Run: `make check`
Expected: every stage passes; `coverage-market-data` reports ≥ 90 %.

- [ ] **Step 6: Commit**

```bash
git add Makefile README.md frontend/playwright.config.ts frontend/e2e
git commit -m "test: add playwright auth e2e, full make check gate, and readme"
```

---

## M0 Done Criteria (user review checkpoint)

- `make check` passes from a clean clone (after first-time setup).
- `make dev-api` + `make dev-web`: sign up, see the sidebar shell, navigate, log out, log back in.
- `make seed-calendar` loads 17 rows; `market_calendar` shows 16 holidays and the Muhurat special session.
- Review with the user, then write the M1 (Market data) plan against the code as built.

**Deliberately carried into the M1 plan** (spec items first needed by background jobs): structured JSON logging with request/job ids, `job_runs` table, Celery worker + Beat, System status page content. shadcn/ui is introduced in M2 when tables/dialogs are needed; M0 uses plain Tailwind.
