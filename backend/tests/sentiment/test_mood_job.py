"""`market_mood_sync`'s catch-up (RULING 15), its candle gate (L4) and its

spine-gap report (RULING 14's second half) -- the M3b fix wave.

The fixture is `test_mood_service`'s own deterministic VIX/Nifty history
(weekday sessions from 2016-01-04, three admitted folds, the last
effective 2021-01-01), so every date asserted below is a weekday worked out
by hand from that calendar, never read back from the code under test. The
calendar table is empty, so every weekday is a trading day.
"""

from collections.abc import AsyncIterator
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.calendar.models import CalendarRow
from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.jobs import JobDeps
from paperbull.market_data.nse.http import NseHttp
from paperbull.market_data.series import keys
from paperbull.market_data.series.repository import SeriesPoint, upsert_points
from paperbull.sentiment.mood.fit import fold_starts
from paperbull.sentiment.mood.jobs import market_mood_sync
from paperbull.sentiment.mood.models import MarketMoodDay, MoodWeights
from paperbull.sentiment.mood.service import compute_mood
from tests.sentiment.test_mood_service import CLOCK, _history, _seed_history
from tests.trading.test_schema import make_instrument


@pytest.fixture
async def deps(tmp_path: Path) -> AsyncIterator[JobDeps]:
    async with (
        NseHttp(tmp_path / "nse", min_interval=0.0) as http,
        NseHttp(tmp_path / "assets", min_interval=0.0) as assets,
    ):
        yield JobDeps(http=http, clock=CLOCK, assets=assets)


async def _candle_on(db_session: AsyncSession, day: date) -> None:
    """One candle for `day`, so the L4 gate (candles ingested) passes."""
    instrument = await make_instrument(db_session, symbol="MOODC", isin="INEMOODC0101")
    db_session.add(
        CandleDaily(
            instrument_id=instrument.id,
            trade_date=day,
            open=100,
            high=100,
            low=100,
            close=100,
            prev_close=100,
            volume=1,
            turnover=100,
            source="test",
        )
    )
    await db_session.commit()


async def _stored_days(db_session: AsyncSession) -> dict[date, tuple[Any, ...]]:
    db_session.expire_all()
    return {
        row.trade_date: (
            row.score,
            row.regime,
            row.weights_version,
            row.null_reason,
            row.components,
        )
        for row in (await db_session.scalars(select(MarketMoodDay))).all()
    }


async def test_one_nightly_run_fills_every_missed_session_as_the_history_path_would(
    db_session: AsyncSession, deps: JobDeps
) -> None:
    """M1: day d is stored; d+1..t were slept through. One run for t

    stores all five, across the 2021-01-01 fold boundary (a fold not yet
    stored, which the catch-up writes), each row identical to a
    `refit=True` history run over the same window.
    """
    sessions, closes, vix = _history()
    await _seed_history(db_session, sessions, closes, vix)
    boundary = fold_starts(sessions)[-1]
    d, t = sessions[boundary - 3], sessions[boundary + 2]
    assert (d, t) == (date(2020, 12, 29), date(2021, 1, 5))
    await compute_mood(db_session, CLOCK, through=d, write=True)
    await _candle_on(db_session, t)

    detail = await market_mood_sync(db_session, deps, t)

    missed = [date(2020, 12, 30), date(2020, 12, 31), date(2021, 1, 1), date(2021, 1, 4)]
    assert f"caught_up={[m.isoformat() for m in missed]}" in detail
    assert "catch_up_truncated" not in detail and "spine_gaps" not in detail
    nightly = await _stored_days(db_session)
    assert sorted(nightly) == [d, *missed, t]
    nightly_folds = {
        row.effective_from: (row.components, row.metrics)
        for row in (await db_session.scalars(select(MoodWeights))).all()
    }
    assert date(2021, 1, 1) in nightly_folds

    await db_session.execute(text("TRUNCATE mood_weights, market_mood_daily"))
    await db_session.commit()
    await compute_mood(db_session, CLOCK, through=t, start=missed[0], write=True, refit=True)
    history = await _stored_days(db_session)

    assert sorted(history) == [*missed, t]
    for day in [*missed, t]:
        assert nightly[day] == history[day], day
    history_folds = {
        row.effective_from: (row.components, row.metrics)
        for row in (await db_session.scalars(select(MoodWeights))).all()
    }
    assert nightly_folds == history_folds


async def test_a_gap_longer_than_thirty_sessions_scores_the_most_recent_thirty_and_says_so(
    db_session: AsyncSession, deps: JobDeps
) -> None:
    """33 sessions missed: the most recent 30 are stored, the oldest 3 are

    left for the history command, and the detail names all three figures.
    """
    sessions, closes, vix = _history()
    await _seed_history(db_session, sessions, closes, vix)
    d_idx = 1300
    d, t = sessions[d_idx], sessions[d_idx + 33]
    await compute_mood(db_session, CLOCK, through=d, write=True)
    await _candle_on(db_session, t)

    detail = await market_mood_sync(db_session, deps, t)

    stored = sorted(await _stored_days(db_session))
    assert stored == [d, *sessions[d_idx + 4 : d_idx + 34]]
    assert len(stored) == 31
    first_missing, last_unscored = sessions[d_idx + 1], sessions[d_idx + 3]
    assert (
        f"catch_up_truncated=33 sessions missing, scored the most recent 30; run "
        f"`make mood-history START={first_missing.isoformat()} "
        f"END={last_unscored.isoformat()} WRITE=1` for the rest"
    ) in detail


async def test_a_trading_day_with_no_nifty_close_is_reported_as_a_spine_gap(
    db_session: AsyncSession, deps: JobDeps
) -> None:
    """RULING 14's second half: a trading day with no Nifty close is not a

    session, so it is neither scored nor silently passed over -- it is named
    in the detail. d is Friday 2020-12-25; Monday 12-28 is made a calendar
    holiday and Tuesday 12-29 a trading day, both with their closes deleted;
    t is Wednesday 12-30. Only Tuesday is a gap: the weekend and the holiday
    are not, which only the calendar (not `weekday() < 5`) can tell.
    """
    sessions, closes, vix = _history()
    await _seed_history(db_session, sessions, closes, vix)
    d, holiday, gap, t = sessions[1299:1303]
    assert (d, holiday, gap, t) == (
        date(2020, 12, 25),
        date(2020, 12, 28),
        date(2020, 12, 29),
        date(2020, 12, 30),
    )
    await compute_mood(db_session, CLOCK, through=d, write=True)
    db_session.add(CalendarRow(day=holiday, is_trading=False, session_note="test holiday"))
    await db_session.execute(
        text("DELETE FROM market_series WHERE trade_date IN (:h, :g)").bindparams(h=holiday, g=gap)
    )
    await db_session.commit()
    await _candle_on(db_session, t)

    detail = await market_mood_sync(db_session, deps, t)

    assert detail.endswith("spine_gaps=['2020-12-29']")
    assert sorted(await _stored_days(db_session)) == [d, t]


async def test_no_candles_for_the_day_fails_before_scoring_anything(
    db_session: AsyncSession, deps: JobDeps
) -> None:
    """L4: a trading day whose candles are not ingested yet fails

    (retryable) rather than succeeding without breadth, and writes no row.
    The previous session *does* have candles, so the gate must look at t
    itself, not "any candles up to t".
    """
    sessions, closes, vix = _history()
    await _seed_history(db_session, sessions, closes, vix)
    t = sessions[-1]
    await _candle_on(db_session, sessions[-2])

    with pytest.raises(RuntimeError, match=f"no candles ingested for {t.isoformat()} yet"):
        await market_mood_sync(db_session, deps, t)
    assert await _stored_days(db_session) == {}


async def test_the_catch_up_scores_with_the_stored_fold_and_reports_a_stale_one(
    db_session: AsyncSession, deps: JobDeps
) -> None:
    """RULING 15 uses RULING 13's `refit=False`: VIX history is corrected

    after the 2021-01-01 fold is stored (degenerate on purpose, so a fresh
    refit weights nothing), and the catch-up must still score with the
    stored fold, report it stale, and leave it as stored.
    """
    sessions, closes, vix = _history()
    await _seed_history(db_session, sessions, closes, vix)
    boundary = fold_starts(sessions)[-1]
    d, t = sessions[boundary], sessions[boundary + 3]
    await compute_mood(db_session, CLOCK, through=d, write=True)
    stored_before = await db_session.get(MoodWeights, date(2021, 1, 1))
    assert stored_before is not None
    components_before = stored_before.components
    await upsert_points(
        db_session,
        [SeriesPoint(keys.INDIA_VIX, s, Decimal("12.00")) for s in sessions[:boundary]],
        source="test",
        clock=CLOCK,
    )
    await _candle_on(db_session, t)

    detail = await market_mood_sync(db_session, deps, t)

    # The correction reaches back past every fold, so all three are stale.
    assert detail.endswith(
        "stale_folds=[datetime.date(2020, 1, 1), datetime.date(2020, 7, 1), "
        "datetime.date(2021, 1, 1)]"
    )
    db_session.expire_all()
    stored_after = await db_session.get(MoodWeights, date(2021, 1, 1))
    assert stored_after is not None and stored_after.components == components_before
    t_row = await db_session.get(MarketMoodDay, t)
    assert t_row is not None
    vix_on_t = next(c for c in t_row.components if c["key"] == "vix_level")
    assert (vix_on_t["weight"], vix_on_t["status"]) == ("1.000000", "scored")
