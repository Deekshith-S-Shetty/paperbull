from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase

BACKEND_ROOT = Path(__file__).resolve().parents[3]


class Base(DeclarativeBase):
    pass


def make_engine(url: str) -> AsyncEngine:
    return create_async_engine(url, pool_pre_ping=True)


def make_sessionmaker(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


def alembic_config(sync_url: str) -> Config:
    """The `Config` every alembic entry point in this codebase shares.

    Factored out of `run_migrations` so the migration round-trip test harness
    (`tests/alembic/test_migrations.py`) can call `command.upgrade` /
    `command.downgrade` with arbitrary revisions against its own throwaway
    database, instead of duplicating this construction with a second
    mechanism.
    """
    cfg = Config(str(BACKEND_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_ROOT / "alembic"))
    cfg.set_main_option("sqlalchemy.url", sync_url)
    return cfg


def run_migrations(sync_url: str) -> None:
    command.upgrade(alembic_config(sync_url), "head")
