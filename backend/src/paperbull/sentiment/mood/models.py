"""ORM models for `mood_weights` and `market_mood_daily` (migration `0021`).

Schema per the plan's Task 6 "Produces" list, unchanged by T5-R2 (that
ruling is about where the composition math lives, not the storage shape).
`trade_date`, not spec §7's `date`: the project's column-naming convention,
recorded as a ruling in the plan itself (Task 6 text, "§7 names the column
`date`... recorded as a ruling").

**Numbers inside `components`/`metrics` JSONB are strings, never floats**
(Global Constraints): `repository.py`'s serialisers are the one place that
turns a `Decimal` into JSON, and they always go through `str()`, never
`float()`.
"""

from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import CheckConstraint, Date, DateTime, ForeignKey, Integer, Numeric, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from paperbull.platform.db import Base


class MoodWeights(Base):
    __tablename__ = "mood_weights"

    effective_from: Mapped[date] = mapped_column(Date, primary_key=True)
    method: Mapped[str] = mapped_column(String(32))
    horizon: Mapped[int] = mapped_column(Integer)
    trained_through: Mapped[date | None] = mapped_column(Date, nullable=True)
    #: One dict per `fit.ComponentWeight`, in registry order -- see
    #: `repository._weight_json`.
    components: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    #: Currently just `{"prior_oos_ic": <str or null>}` -- a home for the
    #: fit's own reported figures that aren't a column of their own.
    metrics: Mapped[dict[str, Any]] = mapped_column(JSONB)
    fitted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class MarketMoodDay(Base):
    __tablename__ = "market_mood_daily"
    __table_args__ = (
        # A labelled day always has a score and vice versa.
        CheckConstraint(
            "(score IS NULL) = (regime IS NULL)", name="ck_market_mood_daily_score_regime"
        ),
        # NUMERIC(5,2) already bounds magnitude; this bounds the *sign* and
        # the upper edge explicitly, in the score's own unit (0-100), not
        # the column's storage limit (BETWEEN is vacuously true on NULL, so
        # this never fights the two checks above).
        CheckConstraint("score BETWEEN 0 AND 100", name="ck_market_mood_daily_score_range"),
        # A NULL score always carries why.
        CheckConstraint(
            "(score IS NULL) = (null_reason IS NOT NULL)",
            name="ck_market_mood_daily_null_reason",
        ),
    )

    trade_date: Mapped[date] = mapped_column(Date, primary_key=True)
    score: Mapped[Decimal | None] = mapped_column(Numeric(5, 2), nullable=True)
    regime: Mapped[str | None] = mapped_column(String(8), nullable=True)
    #: One dict per `score.ComponentScore`, in registry order -- see
    #: `repository._score_json`. NOT NULL: a day always has a breakdown,
    #: even a NULL day (every component's status explains itself).
    components: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    weights_version: Mapped[date | None] = mapped_column(
        Date, ForeignKey("mood_weights.effective_from"), nullable=True
    )
    null_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    computed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
