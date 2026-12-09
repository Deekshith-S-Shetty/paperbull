from alembic import context
from sqlalchemy import create_engine, pool

import paperbull.accounts.models
import paperbull.market_data.calendar.models
import paperbull.market_data.candles.models
import paperbull.market_data.corporate_actions.models
import paperbull.market_data.instruments.models
import paperbull.platform.jobs.models
import paperbull.recommendations.arena.models
import paperbull.sentiment.mood.models
import paperbull.trading.models  # noqa: F401  (register tables)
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
