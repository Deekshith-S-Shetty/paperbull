"""§5.7's `nifty50_bh`: the benchmark entrant that proves the whole chain.

This is the simplest `Strategy` that exists -- `select` always returns
`[]` -- chosen as M3a's last build task precisely because its answer is one
a human can verify from two index levels, and because it exercises the
`Strategy` contract, a point-in-time read, and the backtester's own scoring
function (`score_curve`) end to end.

**The fixtures here never read back from `nifty50_bh.py` or `backtest.py`
for their expected numbers.** Every CAGR and drawdown below is derived by
hand from the two index levels the fixture states, exactly as
`test_backtest.py`'s own header demands of itself -- a benchmark test that
asked the code under test what the answer should be would pass even if the
scoring path silently fell back to the useless zero `run_backtest` reports
for a portfolio that never traded.
"""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.series.keys import NIFTY_50
from paperbull.market_data.series.models import MarketSeriesPoint
from paperbull.market_data.sessions import AssetClass
from paperbull.research.backtest import BacktestResult, run_backtest, score_curve
from paperbull.research.entrants.nifty50_bh import NIFTY50_BH, SERIES_KEY, Nifty50BuyAndHold
from paperbull.research.pit import PointInTimeData
from paperbull.research.strategy import Horizon, RebalanceSchedule
from paperbull.trading.charges import ChargeRates

NOW = datetime(2026, 11, 1, 9, 0, tzinfo=UTC)

# The seeded rates (alembic/versions/0013_charge_rates.py), restated as a
# literal exactly as test_backtest.py does -- this entrant never pays a
# charge (it never trades), so the actual figures don't matter here, but
# `run_backtest` requires a `ChargeRates` to run at all.
RATES = ChargeRates(
    brokerage_pct=Decimal("0"),
    brokerage_flat=Decimal("0"),
    stt_pct=Decimal("0.001"),
    exchange_txn_pct=Decimal("0.0000297"),
    ipft_pct=Decimal("0.000001"),
    sebi_pct=Decimal("0.000001"),
    stamp_duty_pct=Decimal("0.00015"),
    gst_pct=Decimal("0.18"),
    dp_charge=Decimal("15.34"),
)


# ---------------------------------------------------------------- fixtures --
# No shared instrument/candle/series factory exists in this test package;
# these are minimal local stand-ins, matching the pattern already used by
# tests/research/test_backtest.py and tests/research/test_pit.py.


async def make_instrument(
    db_session: AsyncSession, *, symbol: str, isin: str, asset_class: str = AssetClass.NSE_EQUITY
) -> Instrument:
    instrument = Instrument(
        isin=isin,
        symbol=symbol,
        name=symbol,
        series="EQ",
        symbol_as_of=date(2026, 1, 1),
        asset_class=asset_class,
        created_at=NOW,
        updated_at=NOW,
    )
    db_session.add(instrument)
    await db_session.flush()
    return instrument


async def make_candle(
    db_session: AsyncSession, instrument_id: int, trade_date: date, *, close: str
) -> None:
    price = Decimal(close)
    db_session.add(
        CandleDaily(
            instrument_id=instrument_id,
            trade_date=trade_date,
            open=price,
            high=price,
            low=price,
            close=price,
            prev_close=price,
            volume=1000,
            turnover=price * 1000,
            source="test",
        )
    )


async def make_series_point(
    db_session: AsyncSession, series_key: str, trade_date: date, *, value: str
) -> None:
    db_session.add(
        MarketSeriesPoint(
            series_key=series_key,
            trade_date=trade_date,
            value=Decimal(value),
            source="test",
            updated_at=NOW,
        )
    )


def weekdays(anchor: date, count: int) -> list[date]:
    """`count` consecutive weekdays from `anchor` inclusive. See
    test_backtest.py's identical helper: weekends are skipped only so the
    fixture dates read like real sessions, not because the simulation's
    calendar cares -- it takes its calendar from the trade dates it finds."""
    days: list[date] = []
    day = anchor
    while len(days) < count:
        if day.weekday() < 5:
            days.append(day)
        day += timedelta(days=1)
    return days


FLAT_DAYS = weekdays(date(2026, 1, 5), 11)  # 2026-01-05 .. 2026-01-19
# 253 trading days span exactly 252 return periods, so `score_curve`'s
# annualisation exponent (252 / periods) is exactly 1 and CAGR equals total
# return -- the same identity test_backtest.py's header leans on, here used
# to make the benchmark's CAGR a plain ratio of its first and last levels.
YEAR_DAYS = weekdays(date(2026, 1, 5), 253)


# -------------------------------------------------------------- the tests --


def test_identity_matches_the_spec_s_benchmark_row() -> None:
    """§5.7: "Nifty 50 buy & hold -- benchmark -- Index series."

    `horizon` and `rebalance` are the two values this task had to choose
    (see nifty50_bh.py's module docstring for both rationales); `code` is
    the identifier the Arena leaderboard keys on.
    """
    assert NIFTY50_BH.code == "nifty50_bh"
    assert NIFTY50_BH.horizon is Horizon.LONG_TERM
    assert NIFTY50_BH.rebalance is RebalanceSchedule.SEMIANNUAL
    assert SERIES_KEY == NIFTY_50


@pytest.mark.parametrize(
    "as_of_index,history",
    [
        (0, 1),  # the earliest possible call: exactly one price exists
        (2, 3),  # a little history
        (10, 11),  # the whole window behind it
    ],
)
async def test_select_always_returns_no_positions_regardless_of_as_of(
    db_session: AsyncSession, as_of_index: int, history: int
) -> None:
    """An index is not tradeable (the Global Constraint, enforced at five
    call sites this entrant adds no sixth guard beside -- the fifth being
    `research/backtest.py`'s `_refuse_if_index`): `select` must never emit a
    `TargetPosition`, on any `as_of`, however much or little Nifty 50 history
    precedes it.

    This is the test a sabotage that makes `select` emit *any* position --
    index-named or not, since this entrant should never emit one at all --
    must fail. See the task report for the measured sabotage.
    """
    for day in FLAT_DAYS[:history]:
        await make_series_point(db_session, NIFTY_50, day, value="25000")
    await db_session.flush()

    as_of = FLAT_DAYS[as_of_index]
    data = PointInTimeData(db_session, as_of)
    assert await NIFTY50_BH.select(data.as_of, data) == []


async def test_select_needs_no_nifty_50_history_at_all(db_session: AsyncSession) -> None:
    """The brief's own phrasing allows `select` to need "one price"; this
    entrant needs none, because it never reads `data` -- a strictly stronger
    guarantee than was asked for, pinned directly rather than left implicit.
    """
    as_of = FLAT_DAYS[0]
    data = PointInTimeData(db_session, as_of)
    assert await NIFTY50_BH.select(data.as_of, data) == []


async def test_the_harness_scores_a_position_free_entrant_without_raising(
    db_session: AsyncSession,
) -> None:
    """Ruling 4's other half: `select` returning `[]` must not make the
    harness divide by zero or otherwise raise. `trades == 0` is the direct
    proof the simulated book never opened a position."""
    instrument = await make_instrument(db_session, symbol="CAL", isin="INECAL00001")
    for day in FLAT_DAYS:
        await make_candle(db_session, instrument.id, day, close="100")
    await db_session.flush()

    result = await run_backtest(
        db_session, NIFTY50_BH, start=FLAT_DAYS[0], end=FLAT_DAYS[-1], rates=RATES
    )

    assert result == BacktestResult(
        cagr_after_costs=0.0,
        max_drawdown=0.0,
        sharpe=0.0,
        hit_rate=0.0,
        avg_win=0.0,
        avg_loss=0.0,
        turnover=0.0,
        cost_drag=0.0,
        trades=0,
    )


async def test_the_benchmark_is_scored_from_its_series_not_the_simulated_portfolio(
    db_session: AsyncSession,
) -> None:
    """**The central claim corrected into the brief after Task 6 (Ruling
    13/15): the benchmark's CAGR comes from the index series, never from
    `run_backtest`'s simulated portfolio.**

    Because `select` returns `[]`, that simulated portfolio never trades, so
    `run_backtest` reports the useless-but-correct `cagr_after_costs=0.0`
    pinned by the previous test. The informative figure is built from
    `PointInTimeData.index_series(NIFTY_50, ...)` exactly as `nifty50_bh.py`
    says a caller must -- `[(point.trade_date, point.value) for point in
    series]` handed straight to `score_curve`, the same function `_metrics`
    routes every entrant's own curve through.

    The fixture is two index levels, 20000 falling to 18000 on day one and
    flat after, chosen for two reasons at once:

    1. **Hand-verifiable from those two numbers alone.** 253 closes span 252
       return periods, so `score_curve`'s annualisation exponent is exactly
       1 and CAGR is the plain ratio `18000/20000 - 1`.
    2. **It is the exact shape `test_backtest.py`'s
       `test_max_drawdown_counts_the_first_point_as_a_peak` uses to pin the
       drawdown-from-the-level-curve fix**, scaled to Nifty levels instead of
       stock-price ones. A drawdown read from the *return* series instead of
       the level curve rebases at the second point and reports exactly
       `0.0` for this fixture -- the bug Task 6 fixed in the same commit
       that added `score_curve`. If this test ever reports `0.0` instead of
       `0.1` here, the benchmark's scoring path has regressed to that bug or
       stopped reading the level curve at all.
    """
    for day, value in zip(YEAR_DAYS, [Decimal("20000")] + [Decimal("18000")] * 252, strict=True):
        await make_series_point(db_session, NIFTY_50, day, value=str(value))
    await db_session.flush()

    data = PointInTimeData(db_session, YEAR_DAYS[-1])
    series = await data.index_series(NIFTY_50, lookback=len(YEAR_DAYS))
    assert len(series) == len(YEAR_DAYS)
    curve = [(point.trade_date, point.value) for point in series]
    assert curve[0] == (YEAR_DAYS[0], Decimal("20000"))
    assert curve[-1] == (YEAR_DAYS[-1], Decimal("18000"))

    scored = score_curve(curve)

    expected_cagr = float(Decimal("18000") / Decimal("20000") - 1)
    assert scored.cagr_after_costs == pytest.approx(expected_cagr, rel=1e-12)
    assert scored.cagr_after_costs == pytest.approx(-0.1, rel=1e-12)
    assert scored.max_drawdown == pytest.approx(0.1, rel=1e-12)
    assert scored.max_drawdown != 0.0  # the returns-rebased bug's wrong answer
    # The six fields a position-free curve can never make non-zero, for the
    # same reason `run_backtest` reported them as zero above -- this is the
    # benchmark column, not a second kind of result.
    assert (scored.hit_rate, scored.avg_win, scored.avg_loss) == (0.0, 0.0, 0.0)
    assert (scored.turnover, scored.cost_drag, scored.trades) == (0.0, 0.0, 0)


async def test_a_second_instance_is_equally_conforming(db_session: AsyncSession) -> None:
    """`NIFTY50_BH` is the exported singleton; a fresh `Nifty50BuyAndHold()`
    behaves identically, since the class carries no per-instance state."""
    fresh = Nifty50BuyAndHold()
    assert fresh.code == NIFTY50_BH.code
    assert fresh.horizon == NIFTY50_BH.horizon
    assert fresh.rebalance == NIFTY50_BH.rebalance
    data = PointInTimeData(db_session, FLAT_DAYS[0])
    assert await fresh.select(data.as_of, data) == []
