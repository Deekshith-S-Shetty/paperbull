"""Arena storage: strategies, backtests, champions, model signals, model runs

Revision ID: 0023
Revises: 0022

§7 names three tables (`strategies`, `strategy_backtests`, `strategy_champions`);
the plan's Task 4 (R-L) adds two more this migration also creates,
`model_signals` (§5.6's `not_taken` log plus pending fills, keyed so a
runner's crash-and-retry can never double-write a session's signal for one
instrument) and `arena_model_runs` (one row per processed session, the
runner's own progress marker for Task 6's catch-up-by-construction design).

**`strategies.horizon` stores `'benchmark'` for `nifty50_bh`** (R-L), not a
fifth spec horizon -- it is this table's own slot, kept separate from the
`Horizon` enum's `LONG_TERM` the research code still uses for it, resolving
the M3c-deferred mismatch at the storage layer rather than the class.

**Ratios are `NUMERIC(16,10)`**, matching `research/champion.py`'s `_PLACES
= 10` and this package's own `RATIO_SCALE` (`recommendations/arena/
repository.py`) -- a `from_float(x, RATIO_SCALE)` value always fits exactly.
`equity_curve` is inline JSONB, `[[date, "decimal-string"], ...]` (§7's
`equity_curve_ref` realised as the row itself, per R-L): every `Decimal`
that reaches any JSONB column in this schema is serialised as a string, the
project's unconditional rule for Numeric-in-JSON, never a JSON number.

**`model_signals`'s three CHECKs encode one state machine in SQL**, not
only in the application: `status` is one of `pending`/`filled`/`declined`;
a `declined` row always carries its `decline_reason` and never an
`order_id` (`ck_model_signals_decline_reason`); a `filled` row always
carries its `order_id` (`ck_model_signals_order_id`). A `pending` row
carries neither. The `UNIQUE (portfolio_id, signal_date, instrument_id)`
is what makes a replayed signal-writing step idempotent (R-I: "a replayed
tick processes what is unprocessed").

**`model_signals.order_id` is `ON DELETE RESTRICT`, not the plan's literal
`ON DELETE SET NULL` (T4-R7, a fix-round departure from the DDL).** `SET
NULL` can only ever produce a row `ck_model_signals_order_id` immediately
rejects: that CHECK requires `order_id IS NOT NULL` whenever
`status = 'filled'`, and a `filled` row is the only row ever holding an
`order_id`. So the plan's clause was an obscure, CHECK-reported `RESTRICT`
in practice; `RESTRICT` states the real behaviour plainly. Nothing in
`src/paperbull` deletes an `Order` row today, so this changes no live
path.

**`strategy_champions.horizon` is CHECKed to `research.strategy.Horizon`'s
three values** (`ck_strategy_champions_horizon`, T4-R8, a fix-round
addition) -- **deliberately three, not the four `strategies.horizon`
allows.** `'benchmark'` is `strategies`' own storage-layer slot for
`nifty50_bh` (the paragraph above); no champion slot is ever named
`'benchmark'`, because `nifty50_bh` is excluded from champion evaluation
by code (R-F), never by a horizon value. A champion row carrying
`horizon = 'benchmark'` would be silent nonsense this CHECK now refuses.

**`strategy_champions` is a history table** (R-E: "re-evaluated... twice a
year... and monthly"), one row per evaluation, never updated in place.
`(strategy_code IS NULL) = (since IS NULL)` is Ruling 60's "a `None`
champion is a NULL-code row with its reason" encoded as a CHECK: a slot
with no champion carries no `since` either, and `rationale` (NOT NULL,
unconditionally) is where that reason lives.

**`uq_portfolios_active_model` is a partial unique index on the
pre-existing `portfolios` table**, not a new table of its own -- R-G's "a
partial unique index allows one active model portfolio per code" needs no
new column, only this index, created here because this is the migration
that first needs it. It is dropped explicitly in `downgrade`, since
`portfolios` itself is not being dropped and so cannot carry it away.

**Downgrade order is reverse-dependency**, matching `0021`/`0022`'s own
rule: the partial index first (it depends on `portfolios`, left standing),
then `arena_model_runs` and `model_signals` (each depends only on
pre-existing tables -- `portfolios`, `instruments`, `orders` -- so either
order between the two is safe), then `strategy_champions` (depends on both
`strategies` and `strategy_backtests`), then `strategy_backtests` (depends
on `strategies`), then `strategies` itself. Every table created here is
also new here, so no pre-existing row's foreign key is ever stranded by
this downgrade -- the same reasoning `0022`'s docstring gives for its own
two tables.

**Applying this to `paperbull` is owner-gated (O1).** It is written and
tested on testcontainers only; the controller applies it.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0023"
down_revision = "0022"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "strategies",
        sa.Column("code", sa.String(32), primary_key=True),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("horizon", sa.String(16), nullable=False),
        sa.Column("rebalance", sa.String(16), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("is_ml", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "horizon IN ('swing','positional','long_term','benchmark')",
            name="ck_strategies_horizon",
        ),
    )

    op.create_table(
        "strategy_backtests",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("strategy_code", sa.String(32), sa.ForeignKey("strategies.code"), nullable=False),
        sa.Column("window_kind", sa.String(8), nullable=False),
        sa.Column("run_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("data_snapshot_date", sa.Date(), nullable=False),
        sa.Column("oos_start", sa.Date(), nullable=False),
        sa.Column("oos_end", sa.Date(), nullable=False),
        sa.Column("cagr", sa.Numeric(16, 10), nullable=False),
        sa.Column("max_drawdown", sa.Numeric(16, 10), nullable=False),
        sa.Column("recovery_days", sa.Integer(), nullable=True),
        sa.Column("recovered", sa.Boolean(), nullable=False),
        sa.Column("volatility", sa.Numeric(16, 10), nullable=False),
        sa.Column("sharpe", sa.Numeric(16, 10), nullable=False),
        sa.Column("hit_rate", sa.Numeric(16, 10), nullable=False),
        sa.Column("avg_win", sa.Numeric(16, 10), nullable=False),
        sa.Column("avg_loss", sa.Numeric(16, 10), nullable=False),
        sa.Column("turnover", sa.Numeric(16, 10), nullable=False),
        sa.Column("cost_drag", sa.Numeric(16, 10), nullable=False),
        sa.Column("trades", sa.Integer(), nullable=False),
        sa.Column("final_selection_empty", sa.Boolean(), nullable=False),
        sa.Column("calendar_returns", JSONB(), nullable=False),
        sa.Column("declines", JSONB(), nullable=False),
        sa.Column("equity_curve", JSONB(), nullable=False),
        sa.CheckConstraint(
            "window_kind IN ('oos','extended')", name="ck_strategy_backtests_window_kind"
        ),
        sa.UniqueConstraint(
            "strategy_code",
            "window_kind",
            "oos_start",
            "oos_end",
            name="uq_strategy_backtests_strategy_window",
        ),
    )

    op.create_table(
        "strategy_champions",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("horizon", sa.String(16), nullable=False),
        sa.Column("ranking", sa.String(16), nullable=False),
        sa.Column("strategy_code", sa.String(32), sa.ForeignKey("strategies.code"), nullable=True),
        sa.Column("since", sa.Date(), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("basis", sa.String(16), nullable=False),
        sa.Column(
            "backtest_id", sa.BigInteger(), sa.ForeignKey("strategy_backtests.id"), nullable=True
        ),
        sa.Column("rationale", JSONB(), nullable=False),
        sa.CheckConstraint(
            "horizon IN ('swing','positional','long_term')", name="ck_strategy_champions_horizon"
        ),
        sa.CheckConstraint(
            "ranking IN ('default','max_return')", name="ck_strategy_champions_ranking"
        ),
        sa.CheckConstraint(
            "basis IN ('walk_forward','live_monthly')", name="ck_strategy_champions_basis"
        ),
        sa.CheckConstraint(
            "(strategy_code IS NULL) = (since IS NULL)", name="ck_strategy_champions_code_since"
        ),
    )
    op.create_index(
        "ix_strategy_champions_horizon_ranking_decided_at",
        "strategy_champions",
        ["horizon", "ranking", sa.text("decided_at DESC")],
    )

    op.create_table(
        "model_signals",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column(
            "portfolio_id",
            sa.Integer(),
            sa.ForeignKey("portfolios.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("signal_date", sa.Date(), nullable=False),
        sa.Column("fill_date", sa.Date(), nullable=False),
        sa.Column(
            "instrument_id",
            sa.Integer(),
            sa.ForeignKey("instruments.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("side", sa.String(4), nullable=False),
        sa.Column("qty", sa.Numeric(18, 8), nullable=True),
        sa.Column("whole_position", sa.Boolean(), nullable=False),
        sa.Column("reason", sa.String(16), nullable=False),
        sa.Column("weight", sa.Numeric(12, 6), nullable=True),
        sa.Column("reference_close", sa.Numeric(14, 4), nullable=True),
        sa.Column("dont_chase_limit", sa.Numeric(14, 4), nullable=True),
        sa.Column("reference_open", sa.Numeric(14, 4), nullable=True),
        sa.Column("status", sa.String(10), nullable=False),
        sa.Column("decline_reason", sa.String(24), nullable=True),
        sa.Column("held_at_decline", sa.Numeric(18, 8), nullable=True),
        sa.Column(
            "order_id",
            sa.BigInteger(),
            sa.ForeignKey("orders.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint(
            "portfolio_id",
            "signal_date",
            "instrument_id",
            name="uq_model_signals_portfolio_signal_instrument",
        ),
        sa.CheckConstraint(
            "status IN ('pending','filled','declined')", name="ck_model_signals_status"
        ),
        sa.CheckConstraint(
            "(status = 'declined') = (decline_reason IS NOT NULL)",
            name="ck_model_signals_decline_reason",
        ),
        sa.CheckConstraint(
            "(status = 'filled') = (order_id IS NOT NULL)", name="ck_model_signals_order_id"
        ),
    )

    op.create_table(
        "arena_model_runs",
        sa.Column(
            "portfolio_id",
            sa.Integer(),
            sa.ForeignKey("portfolios.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("session_date", sa.Date(), nullable=False),
        sa.Column("filled", sa.Integer(), nullable=False),
        sa.Column("declined", sa.Integer(), nullable=False),
        sa.Column("signalled", sa.Integer(), nullable=False),
        sa.Column("snapshot", sa.Boolean(), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("portfolio_id", "session_date", name="pk_arena_model_runs"),
    )

    # R-G: "a partial unique index allows one active model portfolio per
    # code." Partial, not plain-unique, so archiving a model portfolio and
    # launching its replacement under the same `strategy_code` is possible
    # at all -- a plain unique index would refuse the second row forever.
    op.create_index(
        "uq_portfolios_active_model",
        "portfolios",
        ["strategy_code"],
        unique=True,
        postgresql_where=sa.text("kind = 'model' AND status = 'active'"),
    )


def downgrade() -> None:
    op.drop_index("uq_portfolios_active_model", table_name="portfolios")
    op.drop_table("arena_model_runs")
    op.drop_table("model_signals")
    op.drop_table("strategy_champions")
    op.drop_table("strategy_backtests")
    op.drop_table("strategies")
