from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Identity,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    false,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from paperbull.market_data.nse.parsers import SME_SERIES, T2T_SERIES
from paperbull.market_data.sessions import AssetClass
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
    upstox_key: Mapped[str | None] = mapped_column(String(64), nullable=True, unique=True)
    tick_size_paise: Mapped[int | None] = mapped_column(Integer, nullable=True)
    exchange_token: Mapped[str | None] = mapped_column(String(16), nullable=True)
    short_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_suspended: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    surveillance: Mapped[str | None] = mapped_column(String(32), nullable=True)
    surveillance_as_of: Mapped[date | None] = mapped_column(Date, nullable=True)
    asset_class: Mapped[str] = mapped_column(
        String(16), default=AssetClass.NSE_EQUITY, server_default=text("'nse_equity'"), index=True
    )

    @property
    def is_t2t(self) -> bool:
        return self.series in T2T_SERIES

    @property
    def is_sme(self) -> bool:
        return self.series in SME_SERIES

    @property
    def tick_size_rupees(self) -> Decimal | None:
        if self.tick_size_paise is None:
            return None
        return (Decimal(self.tick_size_paise) / Decimal(100)).quantize(Decimal("0.01"))


EQUITY_SHARES = (
    Instrument.asset_class == AssetClass.NSE_EQUITY,
    Instrument.isin.like("INE%"),
    Instrument.series.not_in(SME_SERIES),
)
"""`WHERE` clauses that keep main-board equity shares and nothing else.

Market breadth (M3b R-H) and the turnover-ranked index universes (M3e
Ruling 6b) both use it. An `INE` ISIN is an Indian company's share. 448
funds and ETFs (`INF`) and four DVRs (`IN9`) are stored as `nse_equity`, and
nothing else on an instrument row tells them apart. SME (`SM`/`ST`) is the
SME board, which no Nifty index admits.

**It reads the current row.** `series` and `isin` have no history table, so
an SME company that later moved to the main board counts as main-board for
its SME years too. R-H accepts that cost.
"""


class InstrumentSymbolChange(Base):
    __tablename__ = "instrument_symbol_changes"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    instrument_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("instruments.id", ondelete="CASCADE"), index=True
    )
    old_symbol: Mapped[str] = mapped_column(String(32))
    new_symbol: Mapped[str] = mapped_column(String(32))
    changed_on: Mapped[date] = mapped_column(Date)


class InstrumentSuccession(Base):
    """One listing continued by another (alembic `0022`, whose docstring says why).

    `instrument_successions` is read through `successions.successor_of`,
    `successions.chain_members` and `successions.active_successions`, never
    directly from `research` or `trading` (spec §2.2). `price_factor` is the
    reciprocal `corporate_actions` uses.
    """

    __tablename__ = "instrument_successions"
    __table_args__ = (
        UniqueConstraint("successor_id", name="uq_instrument_successions_successor"),
        CheckConstraint("rule IN ('auto', 'manual')", name="ck_instrument_successions_rule"),
        CheckConstraint(
            "status IN ('active', 'needs_factor')", name="ck_instrument_successions_status"
        ),
        CheckConstraint(
            "predecessor_id <> successor_id", name="ck_instrument_successions_distinct"
        ),
        CheckConstraint(
            "price_factor IS NULL OR price_factor > 0",
            name="ck_instrument_successions_price_factor_positive",
        ),
    )

    predecessor_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("instruments.id", ondelete="CASCADE"), primary_key=True
    )
    successor_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("instruments.id", ondelete="CASCADE")
    )
    effective_date: Mapped[date] = mapped_column(Date)
    rule: Mapped[str] = mapped_column(String(8))
    status: Mapped[str] = mapped_column(String(16))
    price_factor: Mapped[Decimal | None] = mapped_column(Numeric(20, 10), nullable=True)
    evidence: Mapped[str] = mapped_column(Text)
    detected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
