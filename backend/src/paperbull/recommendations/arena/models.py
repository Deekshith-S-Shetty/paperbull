"""ORM models for the Arena tables (migration `0023`).

Schema per the plan's Task 4 DDL (R-L), transcribed from `alembic/versions/
0023_arena.py` rather than the other way around -- the migration is what
actually builds the testcontainer schema these models are read and written
against, so every named constraint and index below exists first in that
file, and these `__table_args__` are a second, checked copy of it, in the
same spirit `sentiment/mood/models.py`'s `MarketMoodDay` keeps for `0021`.

**`Strategy.horizon` stores `'benchmark'` for `nifty50_bh`** (R-L): this
column's own slot, distinct from the `research.champion.Horizon` enum's
`LONG_TERM` the research code still carries for it.

**Every `Decimal`-shaped value inside a JSONB column here is a string**,
never a JSON number -- `repository.py`'s serialisers are the one place
that turns a `Decimal` into JSON, and they always go through `str()`.
"""

from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    Numeric,
    PrimaryKeyConstraint,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from paperbull.platform.db import Base


class Strategy(Base):
    __tablename__ = "strategies"
    __table_args__ = (
        CheckConstraint(
            "horizon IN ('swing','positional','long_term','benchmark')",
            name="ck_strategies_horizon",
        ),
    )

    code: Mapped[str] = mapped_column(String(32), primary_key=True)
    name: Mapped[str] = mapped_column(Text)
    horizon: Mapped[str] = mapped_column(String(16))
    rebalance: Mapped[str] = mapped_column(String(16))
    description: Mapped[str] = mapped_column(Text)
    is_ml: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    enabled: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class StrategyBacktest(Base):
    __tablename__ = "strategy_backtests"
    __table_args__ = (
        CheckConstraint(
            "window_kind IN ('oos','extended')", name="ck_strategy_backtests_window_kind"
        ),
        UniqueConstraint(
            "strategy_code",
            "window_kind",
            "oos_start",
            "oos_end",
            name="uq_strategy_backtests_strategy_window",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    strategy_code: Mapped[str] = mapped_column(String(32), ForeignKey("strategies.code"))
    #: 'oos' is the ranking window (R-D); 'extended' is display-only.
    window_kind: Mapped[str] = mapped_column(String(8))
    run_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    data_snapshot_date: Mapped[date] = mapped_column(Date)
    oos_start: Mapped[date] = mapped_column(Date)
    oos_end: Mapped[date] = mapped_column(Date)
    cagr: Mapped[Decimal] = mapped_column(Numeric(16, 10))
    max_drawdown: Mapped[Decimal] = mapped_column(Numeric(16, 10))
    #: R-K: days count even when the peak is never regained (`recovered`
    #: below is `False`, and the days run to the window's end) -- NULL is
    #: not "unrecovered", it is "no drawdown to measure in this window at
    #: all" (a curve with no trough below a prior peak). `recovered` is
    #: the explicit flag for the first case; this column's nullability is
    #: only ever about the second. (Fixed, F4: this comment previously
    #: said the opposite -- that NULL meant unrecovered.)
    recovery_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    recovered: Mapped[bool] = mapped_column(Boolean)
    volatility: Mapped[Decimal] = mapped_column(Numeric(16, 10))
    sharpe: Mapped[Decimal] = mapped_column(Numeric(16, 10))
    hit_rate: Mapped[Decimal] = mapped_column(Numeric(16, 10))
    avg_win: Mapped[Decimal] = mapped_column(Numeric(16, 10))
    avg_loss: Mapped[Decimal] = mapped_column(Numeric(16, 10))
    turnover: Mapped[Decimal] = mapped_column(Numeric(16, 10))
    cost_drag: Mapped[Decimal] = mapped_column(Numeric(16, 10))
    trades: Mapped[int] = mapped_column(Integer)
    #: R-F's `holds_cash`: the last rebalance's `select` output was empty.
    final_selection_empty: Mapped[bool] = mapped_column(Boolean)
    #: Per calendar year, partial years flagged (R-K). Shape is Task 5's.
    calendar_returns: Mapped[Any] = mapped_column(JSONB)
    #: Counted by (reason, held > 0) (Task 5). Shape is Task 5's.
    declines: Mapped[Any] = mapped_column(JSONB)
    #: `[[date, "decimal-string"], ...]` -- §7's `equity_curve_ref` realised
    #: as the row itself (R-L).
    equity_curve: Mapped[Any] = mapped_column(JSONB)


class StrategyChampion(Base):
    """A history table (R-E): one row per (horizon, ranking) evaluation,

    never updated in place. A `None` champion is a NULL-`strategy_code`
    row with its reason in `rationale` (Ruling 60), and
    `ck_strategy_champions_code_since` ties `since` to the same NULL-ness
    so the two can never disagree.
    """

    __tablename__ = "strategy_champions"
    __table_args__ = (
        # Deliberately three values, not `strategies.horizon`'s four: no
        # champion slot is ever named `'benchmark'` (nifty50_bh is excluded
        # from champion evaluation by code, R-F, never by a horizon value).
        CheckConstraint(
            "horizon IN ('swing','positional','long_term')",
            name="ck_strategy_champions_horizon",
        ),
        CheckConstraint(
            "ranking IN ('default','max_return')", name="ck_strategy_champions_ranking"
        ),
        CheckConstraint(
            "basis IN ('walk_forward','live_monthly')", name="ck_strategy_champions_basis"
        ),
        CheckConstraint(
            "(strategy_code IS NULL) = (since IS NULL)", name="ck_strategy_champions_code_since"
        ),
        Index(
            "ix_strategy_champions_horizon_ranking_decided_at",
            "horizon",
            "ranking",
            text("decided_at DESC"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    horizon: Mapped[str] = mapped_column(String(16))
    ranking: Mapped[str] = mapped_column(String(16))
    strategy_code: Mapped[str | None] = mapped_column(
        String(32), ForeignKey("strategies.code"), nullable=True
    )
    since: Mapped[date | None] = mapped_column(Date, nullable=True)
    decided_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    basis: Mapped[str] = mapped_column(String(16))
    backtest_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("strategy_backtests.id"), nullable=True
    )
    rationale: Mapped[Any] = mapped_column(JSONB)


class ModelSignal(Base):
    """§5.6's `not_taken` log plus pending/filled fills for a model portfolio

    (R-H). The three CHECKs below encode one state machine: `pending`
    carries neither `decline_reason` nor `order_id`; `declined` always
    carries `decline_reason` and never `order_id`; `filled` always carries
    `order_id`. The unique key is what makes the signalling step
    idempotent under a replayed tick (R-I).
    """

    __tablename__ = "model_signals"
    __table_args__ = (
        UniqueConstraint(
            "portfolio_id",
            "signal_date",
            "instrument_id",
            name="uq_model_signals_portfolio_signal_instrument",
        ),
        CheckConstraint(
            "status IN ('pending','filled','declined')", name="ck_model_signals_status"
        ),
        CheckConstraint(
            "(status = 'declined') = (decline_reason IS NOT NULL)",
            name="ck_model_signals_decline_reason",
        ),
        CheckConstraint(
            "(status = 'filled') = (order_id IS NOT NULL)", name="ck_model_signals_order_id"
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    portfolio_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("portfolios.id", ondelete="CASCADE")
    )
    signal_date: Mapped[date] = mapped_column(Date)
    fill_date: Mapped[date] = mapped_column(Date)
    instrument_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("instruments.id", ondelete="RESTRICT")
    )
    side: Mapped[str] = mapped_column(String(4))
    qty: Mapped[Decimal | None] = mapped_column(Numeric(18, 8), nullable=True)
    whole_position: Mapped[bool] = mapped_column(Boolean)
    reason: Mapped[str] = mapped_column(String(16))
    weight: Mapped[Decimal | None] = mapped_column(Numeric(12, 6), nullable=True)
    reference_close: Mapped[Decimal | None] = mapped_column(Numeric(14, 4), nullable=True)
    dont_chase_limit: Mapped[Decimal | None] = mapped_column(Numeric(14, 4), nullable=True)
    reference_open: Mapped[Decimal | None] = mapped_column(Numeric(14, 4), nullable=True)
    status: Mapped[str] = mapped_column(String(10))
    decline_reason: Mapped[str | None] = mapped_column(String(24), nullable=True)
    held_at_decline: Mapped[Decimal | None] = mapped_column(Numeric(18, 8), nullable=True)
    # RESTRICT, not the plan's literal SET NULL (T4-R7, fix round): SET NULL
    # can only ever produce a row ck_model_signals_order_id immediately
    # rejects, since only a `filled` row carries an `order_id` at all.
    order_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("orders.id", ondelete="RESTRICT"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ArenaModelRun(Base):
    """One row per (portfolio, session) the nightly runner has finished

    (R-I): the runner's own progress marker, read by `last_run_session` so
    a catch-up resumes exactly where the last commit left off.
    """

    __tablename__ = "arena_model_runs"
    __table_args__ = (
        PrimaryKeyConstraint("portfolio_id", "session_date", name="pk_arena_model_runs"),
    )

    portfolio_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("portfolios.id", ondelete="CASCADE")
    )
    session_date: Mapped[date] = mapped_column(Date)
    filled: Mapped[int] = mapped_column(Integer)
    declined: Mapped[int] = mapped_column(Integer)
    signalled: Mapped[int] = mapped_column(Integer)
    snapshot: Mapped[bool] = mapped_column(Boolean)
    completed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
