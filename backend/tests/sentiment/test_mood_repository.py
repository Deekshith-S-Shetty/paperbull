"""Storage: `mood_weights`, `market_mood_daily`, and the schema's own

refusals (migration `0021`). Needs a real Postgres (`db_session`), unlike
`test_score.py`'s pure composition tests.
"""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.platform.clock import FakeClock
from paperbull.sentiment.mood.components import COMPONENTS
from paperbull.sentiment.mood.fit import ComponentWeight, FoldWeights
from paperbull.sentiment.mood.models import MarketMoodDay, MoodWeights
from paperbull.sentiment.mood.repository import (
    mood_on_or_before,
    upsert_days,
    upsert_weights,
    weights_in_force,
)
from paperbull.sentiment.mood.score import ComponentScore, MoodResult, Regime

CLOCK = FakeClock(datetime(2026, 11, 30, 10, 0, tzinfo=UTC))


def _fold(effective_from: date, weights: dict[str, tuple[str, int]]) -> FoldWeights:
    components = tuple(
        ComponentWeight(
            c.key,
            Decimal("0.6") if c.key in weights else None,
            300 if c.key in weights else 0,
            Decimal("0.3") if c.key in weights else None,
            weights[c.key][1] if c.key in weights else 0,
            Decimal(weights[c.key][0]) if c.key in weights else Decimal(0),
            "weighted" if c.key in weights else "insufficient_history",
        )
        for c in COMPONENTS
    )
    return FoldWeights(
        effective_from, date(2021, 6, 1), "ic_negvol21_v1", components, Decimal("0.42")
    )


# --- mood_weights --------------------------------------------------------------


async def test_upsert_weights_is_idempotent_and_updates(db_session: AsyncSession) -> None:
    fold = _fold(date(2022, 1, 3), {"vix_level": ("1", -1)})
    assert await upsert_weights(db_session, [fold], clock=CLOCK) == 1
    assert await upsert_weights(db_session, [fold], clock=CLOCK) == 1

    count = await db_session.scalar(select(func.count()).select_from(MoodWeights))
    assert count == 1

    row = await db_session.get(MoodWeights, date(2022, 1, 3))
    assert row is not None
    assert row.method == "ic_negvol21_v1"
    assert row.horizon == 21
    assert row.trained_through == date(2021, 6, 1)
    assert row.metrics == {"prior_oos_ic": "0.42"}
    vix = next(c for c in row.components if c["key"] == "vix_level")
    assert vix == {
        "key": "vix_level",
        "ic": "0.6",
        "n": 300,
        "floor": "0.3",
        "sign": -1,
        "weight": "1",
        "reason": "weighted",
    }
    # Numbers are JSON strings, never floats (Global Constraints).
    assert isinstance(vix["ic"], str)
    assert isinstance(vix["weight"], str)
    assert not isinstance(vix["ic"], float)

    # A re-fit with different numbers overwrites the row, not adds a second.
    changed = _fold(date(2022, 1, 3), {"vix_level": ("0.9", -1)})
    assert await upsert_weights(db_session, [changed], clock=CLOCK) == 1
    count_after = await db_session.scalar(select(func.count()).select_from(MoodWeights))
    assert count_after == 1
    # `upsert_weights` writes through Core, bypassing the ORM's unit of
    # work, and the session is `expire_on_commit=False` -- without this,
    # `row` above (same PK, already in the identity map) would be handed
    # back unchanged.
    db_session.expire_all()
    updated = await db_session.get(MoodWeights, date(2022, 1, 3))
    assert updated is not None
    assert next(c for c in updated.components if c["key"] == "vix_level")["weight"] == "0.9"


async def test_weights_in_force_is_the_greatest_effective_from_on_or_before(
    db_session: AsyncSession,
) -> None:
    a = _fold(date(2022, 1, 3), {"vix_level": ("1", -1)})
    b = _fold(date(2022, 7, 1), {"pcr": ("1", 1)})
    await upsert_weights(db_session, [a, b], clock=CLOCK)

    assert await weights_in_force(db_session, date(2022, 1, 2)) is None
    at_a = await weights_in_force(db_session, date(2022, 1, 3))
    assert at_a is not None and at_a.effective_from == date(2022, 1, 3)
    still_a = await weights_in_force(db_session, date(2022, 6, 30))
    assert still_a is not None and still_a.effective_from == date(2022, 1, 3)
    at_b = await weights_in_force(db_session, date(2022, 7, 1))
    assert at_b is not None and at_b.effective_from == date(2022, 7, 1)
    future = await weights_in_force(db_session, date(2030, 1, 1))
    assert future is not None and future.effective_from == date(2022, 7, 1)


# --- market_mood_daily -----------------------------------------------------------


def _result(
    trade_date: date,
    score: str | None,
    regime: Regime | None,
    reason: str | None,
    weights_version: date | None = None,
) -> MoodResult:
    component = ComponentScore(
        "vix_level",
        Decimal("20") if score is not None else None,
        Decimal("0.5") if score is not None else None,
        Decimal("0.5") if score is not None else None,
        Decimal("1"),
        Decimal("0") if score is not None else None,
        "scored" if score is not None else "all_unweighted",
    )
    return MoodResult(
        trade_date,
        Decimal(score) if score is not None else None,
        regime,
        (component,),
        weights_version,
        reason,
    )


async def test_upsert_days_is_idempotent_and_updates(db_session: AsyncSession) -> None:
    # A real `mood_weights` row for the FK `weights_version` points at --
    # upsert_days must not be tested against a dangling reference.
    await upsert_weights(
        db_session, [_fold(date(2022, 1, 3), {"vix_level": ("1", -1)})], clock=CLOCK
    )

    scored = _result(date(2026, 1, 5), "55.00", Regime.NEUTRAL, None, date(2022, 1, 3))
    assert await upsert_days(db_session, [scored], clock=CLOCK) == 1
    assert await upsert_days(db_session, [scored], clock=CLOCK) == 1

    count = await db_session.scalar(select(func.count()).select_from(MarketMoodDay))
    assert count == 1
    row = await db_session.get(MarketMoodDay, date(2026, 1, 5))
    assert row is not None
    assert row.score == Decimal("55.00")
    assert row.regime == "neutral"
    assert row.null_reason is None
    assert row.weights_version == date(2022, 1, 3)
    assert row.components[0]["key"] == "vix_level"
    assert row.components[0]["adjusted"] == "0.5"

    # A null day upserts and reads back correctly too.
    null_day = _result(date(2026, 1, 6), None, None, "all_unweighted")
    assert await upsert_days(db_session, [null_day], clock=CLOCK) == 1
    null_row = await db_session.get(MarketMoodDay, date(2026, 1, 6))
    assert null_row is not None
    assert (null_row.score, null_row.regime, null_row.null_reason) == (
        None,
        None,
        "all_unweighted",
    )

    # Re-running with a changed score updates the row in place.
    revised = _result(date(2026, 1, 5), "40.00", Regime.NEUTRAL, None, date(2022, 1, 3))
    await upsert_days(db_session, [revised], clock=CLOCK)
    count_after = await db_session.scalar(select(func.count()).select_from(MarketMoodDay))
    assert count_after == 2  # still 2026-01-05 and 2026-01-06, not a third row
    db_session.expire_all()  # see the comment in the weights test above
    updated = await db_session.get(MarketMoodDay, date(2026, 1, 5))
    assert updated is not None and updated.score == Decimal("40.00")


async def test_mood_on_or_before_skips_gaps(db_session: AsyncSession) -> None:
    await upsert_days(
        db_session,
        [
            _result(date(2026, 1, 5), "55.00", Regime.NEUTRAL, None),
            _result(date(2026, 1, 8), "20.00", Regime.RISK_OFF, None),
        ],
        clock=CLOCK,
    )
    assert await mood_on_or_before(db_session, date(2026, 1, 4)) is None
    on_day = await mood_on_or_before(db_session, date(2026, 1, 5))
    assert on_day is not None and on_day.trade_date == date(2026, 1, 5)
    # 2026-01-06/07 are a weekend gap -- nothing was computed for them, so
    # the reader falls back to the last real row rather than finding none.
    gap = await mood_on_or_before(db_session, date(2026, 1, 7))
    assert gap is not None and gap.trade_date == date(2026, 1, 5)
    later = await mood_on_or_before(db_session, date(2026, 1, 8))
    assert later is not None and later.trade_date == date(2026, 1, 8)


async def test_upsert_days_chunks_past_the_bind_parameter_limit(db_session: AsyncSession) -> None:
    """Task 7 review, finding 1 (CRITICAL): `upsert_days` builds 7 bind

    parameters per row, so one unchunked statement breaks at 4,681 rows --
    `market_mood_daily` would reach that in about eight more years of daily
    writes, and a `make mood-history WRITE=1` over a long enough `START=`
    window hits it directly. This writes past the measured ceiling (4,700).
    """
    base = date(2000, 1, 1)
    n = 4700
    results = [_result(base + timedelta(days=i), None, None, "warming_up") for i in range(n)]
    written = await upsert_days(db_session, results, clock=CLOCK)
    assert written == n
    count = await db_session.scalar(select(func.count()).select_from(MarketMoodDay))
    assert count == n


# --- the database's own refusals ------------------------------------------------


def _bare_row(**overrides: object) -> MarketMoodDay:
    base: dict[str, object] = {
        "trade_date": date(2026, 1, 5),
        "score": None,
        "regime": None,
        "components": [],
        "weights_version": None,
        "null_reason": "all_unweighted",
        "computed_at": datetime(2026, 1, 5, 23, 15, tzinfo=UTC),
    }
    base.update(overrides)
    return MarketMoodDay(**base)


async def test_the_schema_refuses_a_score_with_a_null_regime(db_session: AsyncSession) -> None:
    db_session.add(_bare_row(score=Decimal("50.00"), regime=None, null_reason=None))
    with pytest.raises(IntegrityError):
        await db_session.flush()


async def test_the_schema_refuses_a_score_above_100(db_session: AsyncSession) -> None:
    db_session.add(_bare_row(score=Decimal("100.01"), regime="risk_on", null_reason=None))
    with pytest.raises(IntegrityError):
        await db_session.flush()


async def test_the_schema_refuses_a_null_score_with_no_reason(db_session: AsyncSession) -> None:
    db_session.add(_bare_row(score=None, regime=None, null_reason=None))
    with pytest.raises(IntegrityError):
        await db_session.flush()
