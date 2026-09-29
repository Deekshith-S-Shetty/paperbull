from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass

import pytest
from redis.asyncio import Redis
from sqlalchemy import create_engine, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from testcontainers.community.postgres import PostgresContainer
from testcontainers.community.redis import RedisContainer

from paperbull.config import Settings
from paperbull.platform.db import make_engine, make_sessionmaker, run_migrations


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


def _truncate_all(sync_url: str) -> None:
    # charge_rates holds migration-seeded reference data (like alembic_version,
    # not per-test fixtures) that fills look up by effective date; truncating
    # it every test would erase the seeded row the app relies on always being
    # present.
    engine = create_engine(sync_url)
    with engine.begin() as conn:
        tables = (
            conn.execute(
                text(
                    "SELECT tablename FROM pg_tables WHERE schemaname='public' "
                    "AND tablename NOT IN ('alembic_version', 'charge_rates')"
                )
            )
            .scalars()
            .all()
        )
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
