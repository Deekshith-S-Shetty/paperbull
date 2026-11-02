from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    Date,
    DateTime,
    ForeignKey,
    Identity,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from paperbull.platform.db import Base


class CorporateAction(Base):
    __tablename__ = "corporate_actions"
    __table_args__ = (
        UniqueConstraint("isin", "ex_date", "subject", name="uq_corporate_actions_isin_ex_subject"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    instrument_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("instruments.id", ondelete="SET NULL"), nullable=True, index=True
    )
    isin: Mapped[str] = mapped_column(String(12))
    symbol: Mapped[str] = mapped_column(String(32))
    ex_date: Mapped[date] = mapped_column(Date, index=True)
    record_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    kind: Mapped[str] = mapped_column(String(16))
    price_factor: Mapped[Decimal | None] = mapped_column(Numeric(20, 10), nullable=True)
    dividend_amount: Mapped[Decimal | None] = mapped_column(Numeric(14, 4), nullable=True)
    subject: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # §3.4: "Corporate actions (applied once, tracked by `applied_at`)" --
    # the idempotency marker the rest of M2e relies on. Set exactly once,
    # when this action is applied to portfolios; NULL means "not yet done".
    applied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
