from datetime import date, datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    Date,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from paperbull.platform.db import Base


class Portfolio(Base):
    __tablename__ = "portfolios"
    __table_args__ = (
        # M3e R-G / recommendations/arena's `0023`: one **active** model
        # portfolio per `strategy_code`. Declared here (fix round F3) so
        # a future autogenerate does not propose dropping it -- `0023`
        # itself is this index's only home before this fix, since no
        # table it belongs to is `recommendations/arena`'s own.
        Index(
            "uq_portfolios_active_model",
            "strategy_code",
            unique=True,
            postgresql_where=text("kind = 'model' AND status = 'active'"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, Identity(), primary_key=True)
    user_id: Mapped[UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=True
    )
    kind: Mapped[str] = mapped_column(String(8))
    strategy_code: Mapped[str | None] = mapped_column(String(32), nullable=True)
    name: Mapped[str] = mapped_column(Text)
    starting_capital: Mapped[Decimal] = mapped_column(Numeric(18, 2))
    status: Mapped[str] = mapped_column(String(8))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class CashLedgerEntry(Base):
    __tablename__ = "cash_ledger"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    portfolio_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("portfolios.id", ondelete="CASCADE")
    )
    amount: Mapped[Decimal] = mapped_column(Numeric(18, 2))
    type: Mapped[str] = mapped_column(String(16))
    ref_type: Mapped[str | None] = mapped_column(String(16), nullable=True)
    ref_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ChargeRate(Base):
    __tablename__ = "charge_rates"

    id: Mapped[int] = mapped_column(Integer, Identity(), primary_key=True)
    effective_from: Mapped[date] = mapped_column(Date, unique=True)
    rates: Mapped[dict[str, str]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Order(Base):
    __tablename__ = "orders"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    portfolio_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("portfolios.id", ondelete="CASCADE")
    )
    instrument_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("instruments.id", ondelete="RESTRICT")
    )
    side: Mapped[str] = mapped_column(String(4))
    type: Mapped[str] = mapped_column(String(6))
    qty: Mapped[Decimal] = mapped_column(Numeric(18, 8))
    limit_price: Mapped[Decimal | None] = mapped_column(Numeric(14, 4), nullable=True)
    validity: Mapped[str] = mapped_column(String(3))
    status: Mapped[str] = mapped_column(String(10))
    reserved_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 2), nullable=True)
    trigger_reason: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # ON DELETE SET NULL: clearing a plan must not orphan the history of the
    # orders it fired, and must not delete them either.
    exit_plan_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("exit_plans.id", ondelete="SET NULL"), nullable=True
    )
    recommendation_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    rejection_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Why the *engine* cancelled this order, as opposed to the trader who
    # placed it -- `None` covers both a trader's own cancel and
    # `reset_portfolio`'s bulk cancel, which have never needed telling
    # apart. String(16) matches `trigger_reason`'s own column;
    # `CancelReason.CORPORATE_ACTION` ("corporate_action", enums.py) is
    # exactly 16 characters, checked.
    cancel_reason: Mapped[str | None] = mapped_column(String(16), nullable=True)
    placed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Fill(Base):
    __tablename__ = "fills"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    order_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("orders.id", ondelete="CASCADE"), unique=True
    )
    qty: Mapped[Decimal] = mapped_column(Numeric(18, 8))
    price: Mapped[Decimal] = mapped_column(Numeric(14, 4))
    charges: Mapped[dict[str, str]] = mapped_column(JSONB)
    charges_total: Mapped[Decimal] = mapped_column(Numeric(18, 2))
    data_quality: Mapped[str] = mapped_column(String(10))
    filled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Holding(Base):
    __tablename__ = "holdings"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    portfolio_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("portfolios.id", ondelete="CASCADE")
    )
    instrument_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("instruments.id", ondelete="RESTRICT")
    )
    qty: Mapped[Decimal] = mapped_column(Numeric(18, 8))
    avg_cost: Mapped[Decimal] = mapped_column(Numeric(14, 4))
    realised_pnl: Mapped[Decimal] = mapped_column(Numeric(18, 2), default=Decimal("0.00"))
    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ExitPlan(Base):
    __tablename__ = "exit_plans"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    # UNIQUE: §4.3's "one exit plan per holding" -- two concurrent creates
    # cannot both succeed. ON DELETE CASCADE: a plan has no meaning once its
    # holding is gone.
    holding_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("holdings.id", ondelete="CASCADE"), unique=True
    )
    stop_loss: Mapped[Decimal | None] = mapped_column(Numeric(14, 4), nullable=True)
    target: Mapped[Decimal | None] = mapped_column(Numeric(14, 4), nullable=True)
    exit_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class CorporateActionApplication(Base):
    """One corporate action, applied once to one portfolio.

    **The once-only gate for §3.4, and the reason it is not
    `corporate_actions.applied_at`.** That column (alembic 0018) sits on a
    table with no `portfolio_id`, so it is a single global stamp; an
    application is per portfolio, and §4.7's replay reads a set stamp as
    "applied to every holding of this instrument, in every portfolio". A
    per-portfolio applier that wrote it would claim that coverage the moment
    the *first* portfolio finished.

    **And the gate has to survive a commit, which rules out every
    single-transaction guard** -- a `SELECT ... FOR UPDATE` on the action row
    included. `cancel_order` commits (`trading/orders.py`), and that commit
    releases the portfolio lock the applier is holding, so one application
    genuinely spans more than one transaction. A row's *existence* is evidence
    that outlives the transaction that wrote it; a lock is not.

    Lives in `trading` rather than beside `CorporateAction` in `market_data`
    because it is keyed on a portfolio: the trading side owns the tables that
    are, like `holdings` and `orders`, per-portfolio records referencing
    market data.

    Written by `trading/corporate_actions.py::_record_application` as
    `INSERT ... ON CONFLICT DO NOTHING`, branched on the affected-row count.
    Nothing reads these rows back today; Task 6's sweep and any later
    reconciliation are the intended readers, which is why the row carries the
    pair and the time and no derived summary of what the application did.
    """

    __tablename__ = "corporate_action_applications"
    # Declared here as well as in the migration (`PortfolioSnapshot`'s own
    # comment explains why that matters): this is the index
    # `on_conflict_do_nothing(index_elements=...)` conflicts against, so a
    # metadata copy that disagreed with the migration would be a gate that
    # disagreed with its own enforcement.
    __table_args__ = (
        UniqueConstraint(
            "corporate_action_id",
            "portfolio_id",
            name="uq_corporate_action_applications_action_portfolio",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    corporate_action_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("corporate_actions.id", ondelete="CASCADE")
    )
    portfolio_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("portfolios.id", ondelete="CASCADE")
    )
    applied_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class InstrumentSuccessionApplication(Base):
    """One succession, applied once to one portfolio (alembic `0022`).

    The once-only gate for ISIN-successions Task 4's migration, on
    `CorporateActionApplication`'s pattern: a row's existence survives the
    commit that `cancel_order` forces, where a lock would not. Keyed by the
    predecessor, because `instrument_successions` holds one row per
    predecessor. `detail` records what the migration did (the factor applied,
    the quantities before and after, a deleted exit plan's figures), which
    the latecomer fence and the RULING 1 guard read back.
    """

    __tablename__ = "instrument_succession_applications"

    predecessor_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("instrument_successions.predecessor_id", ondelete="CASCADE"),
        primary_key=True,
    )
    portfolio_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("portfolios.id", ondelete="CASCADE"), primary_key=True
    )
    applied_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    detail: Mapped[dict[str, object]] = mapped_column(JSONB)


class PortfolioSnapshot(Base):
    __tablename__ = "portfolio_snapshots"

    # UNIQUE (not just an index): a re-run of the snapshot job must replace
    # the day's row rather than duplicate it (§9.1 idempotent re-runs).
    # Named and declared here to match the migration -- M2b's exit_plans
    # declared neither its unique constraint nor its partial index in
    # metadata, harmless only because the suite runs real migrations rather
    # than building the schema from `Base.metadata` directly.
    __table_args__ = (
        UniqueConstraint(
            "portfolio_id", "snapshot_date", name="uq_portfolio_snapshots_portfolio_date"
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    portfolio_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("portfolios.id", ondelete="CASCADE")
    )
    snapshot_date: Mapped[date] = mapped_column(Date)
    total_value: Mapped[Decimal] = mapped_column(Numeric(18, 4))
    # The engine never stores cash: the real balance is always the sum of
    # `cash_ledger`. This column is only a record of what that derivation
    # returned the evening this snapshot was taken -- never a source the
    # engine reads back. Do not let a future caller treat it as one.
    cash: Mapped[Decimal] = mapped_column(Numeric(18, 4))
    invested: Mapped[Decimal] = mapped_column(Numeric(18, 4))
    realised_pnl: Mapped[Decimal] = mapped_column(Numeric(18, 4))
    unrealised_pnl: Mapped[Decimal] = mapped_column(Numeric(18, 4))


class WatchlistEntry(Base):
    __tablename__ = "watchlist"

    # Keyed on the user, not a portfolio: switching practice portfolios must
    # not change which stocks you are following. `Uuid` (not `PgUUID`) matches
    # Portfolio.user_id and User.id -- there is no PgUUID anywhere in this
    # codebase.
    user_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    instrument_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("instruments.id", ondelete="RESTRICT"), primary_key=True
    )
    added_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
