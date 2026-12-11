import os
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass

import pytest
from redis.asyncio import Redis
from sqlalchemy import Date, DateTime, bindparam, create_engine, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from testcontainers.community.postgres import PostgresContainer
from testcontainers.community.redis import RedisContainer

from paperbull.config import Settings, get_settings
from paperbull.platform.db import make_engine, make_sessionmaker, run_migrations

# Live-behaviour switches the owner turns on in the repo-root `.env`. The
# suite must never inherit them: `Settings()` falls back to that file, so a
# developer's flipped switch silently changes which branch a job test takes
# (seen 2026-12-08, the day both were turned on). Environment variables beat
# the env file in pydantic-settings, so pinning them here makes every test
# see the class default unless it opts in explicitly (tests that need a
# switch on pass `Settings(successions_live=True)` themselves).
_PINNED_OFF = (
    "PAPERBULL_SUCCESSIONS_LIVE",
    "PAPERBULL_EXTENDED_ACTIONS_LIVE",
    "PAPERBULL_ARENA_MODELS_LIVE",
)


def pytest_configure(config: pytest.Config) -> None:
    for name in _PINNED_OFF:
        os.environ[name] = "false"
    get_settings.cache_clear()


@dataclass(frozen=True)
class PgUrls:
    async_url: str
    sync_url: str


@pytest.fixture(scope="session")
def pg_urls() -> Iterator[PgUrls]:
    with PostgresContainer(
        "timescale/timescaledb:2.30.0-pg16", username="pb", password="pb", dbname="pb"
    ) as pg:
        host, port = pg.get_container_host_ip(), pg.get_exposed_port(5432)
        base = f"pb:pb@{host}:{port}/pb"
        urls = PgUrls(f"postgresql+asyncpg://{base}", f"postgresql+psycopg://{base}")
        run_migrations(urls.sync_url)
        yield urls


@pytest.fixture(scope="session")
def redis_url() -> Iterator[str]:
    with RedisContainer("redis:7-alpine") as r:
        yield f"redis://{r.get_container_host_ip()}:{r.get_exposed_port(6379)}/0"


@pytest.fixture
def settings(pg_urls: PgUrls, redis_url: str) -> Settings:
    return Settings(env="test", database_url=pg_urls.async_url, redis_url=redis_url)


@pytest.fixture
async def redis_client(redis_url: str) -> AsyncIterator[Redis]:
    client = Redis.from_url(redis_url)
    await client.flushdb()
    yield client
    await client.aclose()


_CHARGE_RATES_INSERT = text(
    "INSERT INTO charge_rates (effective_from, rates, created_at) "
    "VALUES (:effective_from, :rates, :created_at)"
).bindparams(
    bindparam("effective_from", type_=Date()),
    bindparam("rates", type_=JSONB()),
    bindparam("created_at", type_=DateTime(timezone=True)),
)


@pytest.fixture(scope="session")
def _charge_rates_seed(pg_urls: PgUrls) -> list[dict]:
    """The rows migrations seeded into charge_rates, captured once right after

    `run_migrations` so `_truncate_all` can restore them after every test's
    truncate. This gives charge_rates the same per-test isolation as every
    other table, rather than exempting it from truncation — an exemption
    would leave any rate row a test *commits* (the dominant idiom in this
    suite) leaking into later tests with nothing to reclaim it.
    """
    engine = create_engine(pg_urls.sync_url)
    try:
        with engine.connect() as conn:
            rows = conn.execute(
                text("SELECT effective_from, rates, created_at FROM charge_rates")
            ).mappings()
            return [dict(row) for row in rows]
    finally:
        engine.dispose()


def _truncate_all(sync_url: str, charge_rates_seed: list[dict]) -> None:
    engine = create_engine(sync_url)
    with engine.begin() as conn:
        tables = (
            conn.execute(
                text(
                    "SELECT tablename FROM pg_tables WHERE schemaname='public' "
                    "AND tablename <> 'alembic_version'"
                )
            )
            .scalars()
            .all()
        )
        if tables:
            conn.execute(text(f"TRUNCATE {', '.join(tables)} RESTART IDENTITY CASCADE"))
        if charge_rates_seed:
            conn.execute(_CHARGE_RATES_INSERT, charge_rates_seed)
    engine.dispose()


@pytest.fixture
async def db_session(
    pg_urls: PgUrls, _charge_rates_seed: list[dict]
) -> AsyncIterator[AsyncSession]:
    _truncate_all(pg_urls.sync_url, _charge_rates_seed)
    engine = make_engine(pg_urls.async_url)
    async with make_sessionmaker(engine)() as session:
        yield session
    await engine.dispose()


@pytest.fixture
async def db_sessionmaker(
    pg_urls: PgUrls, db_session: AsyncSession
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """A sessionmaker on its own engine/connection, for code under test that

    opens its own sessions (e.g. ReplaySource). Depends on db_session so the
    per-test truncation runs first; rows committed via db_session are then
    visible through this separate connection, matching the `sm` fixture
    pattern used in test_backfill_and_demo.py / test_job_runner.py.
    """
    engine = make_engine(pg_urls.async_url)
    yield make_sessionmaker(engine)
    await engine.dispose()
