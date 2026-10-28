"""Every migration must survive a downgrade and a re-upgrade.

`0016` shipped a downgrade its own upgrade could not re-enter: it dropped
`exit_plans` while leaving every `orders.exit_plan_id` M2b wrote pointing at
it, and `upgrade()` re-creates `fk_orders_exit_plan` with Alembic's default
validation (no `NOT VALID`) -- so the *next* upgrade failed with
`Key (exit_plan_id)=(1) is not present in table "exit_plans"`. Nothing in the
suite ran a downgrade, so a migration only had to work forwards, and a
reviewer caught this one by hand against a throwaway container. This file is
the automated replacement for that hand check: `upgrade(revision)` ->
`downgrade(-1)` -> `upgrade(revision)`, parametrised over every revision on
disk so a new migration (0017+) is covered the day it lands rather than only
the newest.

**Why this needs its own database, not `pg_urls.sync_url` directly:**
`pg_urls` (`tests/conftest.py`) is a *session-scoped single container* on
database `pb`, migrated to head exactly once for the whole suite via
`run_migrations`; `_truncate_all` only truncates rows between tests, it never
recreates the schema. A test that ran `downgrade` against `pb` would leave
the schema wrong for every test that runs after it in the same session --
the harness would corrupt the suite it lives in. So `migration_db` below
creates its own `CREATE DATABASE pb_migrations_<unique>` on the *same*
container (`pg_urls.sync_url` is only used as the admin connection that
issues that statement, never migrated itself) and drops it in teardown: one
container, as the plan asks, with complete schema isolation per case.
`CREATE DATABASE`/`DROP DATABASE` cannot run inside a transaction, hence the
AUTOCOMMIT connection.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

import pytest
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

from paperbull.platform.db import alembic_config
from tests.conftest import PgUrls

# Read once at collection time, straight off the migration files on disk --
# no database needed, so a new revision is parametrised in automatically the
# day its file lands. walk_revisions() yields head-to-base; reversed so test
# ids read in the order the migrations were written.
ALL_REVISIONS: list[str] = [
    rev.revision
    for rev in ScriptDirectory.from_config(alembic_config("")).walk_revisions(
        base="base", head="head"
    )
][::-1]


@pytest.fixture
def migration_db(pg_urls: PgUrls) -> Iterator[str]:
    """A throwaway database on the shared container -- see module docstring.

    Never touches `pb`: it is only the admin connection used to CREATE/DROP
    the throwaway database this fixture yields a sync URL for.
    """
    name = f"pb_migrations_{uuid4().hex[:12]}"
    admin_base, _, _ = pg_urls.sync_url.rpartition("/")

    admin = create_engine(pg_urls.sync_url).execution_options(isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as conn:
            conn.execute(text(f'CREATE DATABASE "{name}"'))
    finally:
        admin.dispose()

    try:
        yield f"{admin_base}/{name}"
    finally:
        admin = create_engine(pg_urls.sync_url).execution_options(isolation_level="AUTOCOMMIT")
        try:
            with admin.connect() as conn:
                # FORCE drops any connection Alembic's own NullPool left
                # half-closed rather than failing teardown on it.
                conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        finally:
            admin.dispose()


def _seed_minimal_rows(engine: Engine, revision: str) -> None:
    """Seed just enough data to exercise *this* revision's own foreign keys.

    `0016` is the only revision, of the sixteen that exist today, whose
    downgrade can strand data: it adds a foreign key from the pre-existing
    `orders` table to a brand-new `exit_plans` table, then drops
    `exit_plans` on the way down while leaving `orders.exit_plan_id`
    populated -- the exact defect this file exists to catch. Every other
    revision's downgrade either drops only tables it created in that same
    revision (the rows disappear with the table; nothing can be left
    dangling) or drops a bare column/extension with no foreign key of its
    own, so seeding them proves nothing an empty database wouldn't already
    prove. When a future migration (0017+) adds a similar hazard -- a new FK
    from an old table onto a table its own downgrade drops -- add its seed
    here; an empty-database round trip cannot catch that class of bug.
    """
    if revision != "0016":
        return

    now = datetime.now(UTC)
    with engine.begin() as conn:
        user_id = conn.execute(
            text(
                "INSERT INTO users (id, email, password_hash, created_at) "
                "VALUES (:id, :email, 'x', :now) RETURNING id"
            ),
            {"id": uuid4(), "email": "round-trip@example.test", "now": now},
        ).scalar_one()

        portfolio_id = conn.execute(
            text(
                "INSERT INTO portfolios "
                "(user_id, kind, name, starting_capital, status, created_at) "
                "VALUES (:user_id, 'user', 'round-trip', :capital, 'active', :now) "
                "RETURNING id"
            ),
            {"user_id": user_id, "capital": Decimal("100000.00"), "now": now},
        ).scalar_one()

        instrument_id = conn.execute(
            text(
                "INSERT INTO instruments "
                "(isin, symbol, name, series, symbol_as_of, created_at, updated_at) "
                "VALUES ('INE000A01999', 'RTTEST', 'Round Trip Ltd', 'EQ', "
                ":today, :now, :now) RETURNING id"
            ),
            {"today": now.date(), "now": now},
        ).scalar_one()

        holding_id = conn.execute(
            text(
                "INSERT INTO holdings "
                "(portfolio_id, instrument_id, qty, avg_cost, opened_at, updated_at) "
                "VALUES (:portfolio_id, :instrument_id, :qty, :avg_cost, :now, :now) "
                "RETURNING id"
            ),
            {
                "portfolio_id": portfolio_id,
                "instrument_id": instrument_id,
                "qty": Decimal("10"),
                "avg_cost": Decimal("1234.5600"),
                "now": now,
            },
        ).scalar_one()

        exit_plan_id = conn.execute(
            text(
                "INSERT INTO exit_plans (holding_id, stop_loss, created_at, updated_at) "
                "VALUES (:holding_id, :stop_loss, :now, :now) RETURNING id"
            ),
            {"holding_id": holding_id, "stop_loss": Decimal("1100.0000"), "now": now},
        ).scalar_one()

        # The row that exercises the bug: a pending trigger order whose
        # exit_plan_id still points at the plan above when the downgrade
        # that drops `exit_plans` runs.
        conn.execute(
            text(
                "INSERT INTO orders "
                "(portfolio_id, instrument_id, side, type, qty, validity, status, "
                " exit_plan_id, placed_at) "
                "VALUES (:portfolio_id, :instrument_id, 'sell', 'market', :qty, 'DAY', "
                " 'pending', :exit_plan_id, :now)"
            ),
            {
                "portfolio_id": portfolio_id,
                "instrument_id": instrument_id,
                "qty": Decimal("10"),
                "exit_plan_id": exit_plan_id,
                "now": now,
            },
        )


@pytest.mark.parametrize("revision", ALL_REVISIONS, ids=ALL_REVISIONS)
def test_every_migration_can_be_downgraded_and_re_upgraded(
    revision: str, migration_db: str
) -> None:
    """0016 passed its own upgrade and failed the one after a downgrade.

    The failure was `Key (exit_plan_id)=(1) is not present in table
    "exit_plans"` -- see the module docstring. Seeding before the downgrade
    is what makes this a test rather than a smoke check: that defect was
    invisible on an empty database, and so is any migration like it.
    """
    cfg = alembic_config(migration_db)
    command.upgrade(cfg, revision)

    engine = create_engine(migration_db)
    try:
        _seed_minimal_rows(engine, revision)
    finally:
        engine.dispose()

    command.downgrade(cfg, "-1")
    command.upgrade(cfg, revision)
