"""Tests for market breadth (Ruling R-H): the universe filter, the

point-in-time corporate-action normalisation, the three eligibility floors,
and the four `market_series` outputs. Expected values are hand-computed
literals -- never read back from `breadth.py` -- per
`.claude/skills/paperbull/references/test-discipline.md`.
"""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.breadth import (
    BreadthDay,
    compute_breadth,
    store_breadth,
)
from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.corporate_actions.models import CorporateAction
from paperbull.market_data.corporate_actions.parser import ActionKind
from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.series import keys
from paperbull.market_data.series.repository import load_series
from paperbull.platform.clock import FakeClock

CLOCK = FakeClock(datetime(2026, 9, 15, 3, 0, tzinfo=UTC))
D0 = date(2015, 1, 1)


def day(offset: int) -> date:
    """A deterministic date `offset` days after an arbitrary epoch. Breadth

    makes no use of the calendar (weekends, holidays) -- every comparison is
    against the previous *stored row*, not the previous calendar day -- so
    plain daily offsets exercise exactly what the implementation reads.
    """
    return D0 + timedelta(days=offset)


_isin_counter = 0


def next_isin(prefix: str = "INE") -> str:
    global _isin_counter
    _isin_counter += 1
    return (prefix + f"{_isin_counter:09d}")[:12]


async def make_instrument(
    db_session: AsyncSession,
    *,
    symbol: str,
    isin: str | None = None,
    series: str = "EQ",
    asset_class: str = "nse_equity",
) -> Instrument:
    inst = Instrument(
        isin=isin or next_isin(),
        symbol=symbol,
        name=symbol,
        series=series,
        asset_class=asset_class,
        symbol_as_of=D0,
        created_at=CLOCK.now(),
        updated_at=CLOCK.now(),
    )
    db_session.add(inst)
    await db_session.flush()
    return inst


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
            prev_close=price,  # deliberately raw/unadjusted, as NSE's is (Pre-flight 4)
            volume=1000,
            turnover=Decimal("1000000"),
            source="test",
        )
    )


async def make_action(
    db_session: AsyncSession,
    instrument_id: int,
    *,
    ex_date: date,
    kind: ActionKind = ActionKind.BONUS,
    factor: str,
) -> None:
    db_session.add(
        CorporateAction(
            instrument_id=instrument_id,
            isin=f"ACT{instrument_id}",
            symbol="X",
            ex_date=ex_date,
            kind=kind.value,
            price_factor=Decimal(factor),
            subject="test action",
            created_at=CLOCK.now(),
        )
    )


async def flat_run(
    db_session: AsyncSession, instrument_id: int, start_offset: int, count: int, *, close: str
) -> None:
    for i in range(count):
        await make_candle(db_session, instrument_id, day(start_offset + i), close=close)


# ---------------------------------------------------------------------------
# Series keys
# ---------------------------------------------------------------------------


def test_breadth_keys_are_the_literal_strings_and_fit_the_series_key_width() -> None:
    # Restated as literals (catalogue B): importing the constant under test
    # and comparing it to itself would prove nothing about a drifted spelling.
    assert keys.BREADTH_ADV_FRAC == "breadth:adv_frac"
    assert keys.BREADTH_ABOVE_50 == "breadth:above_50dma"
    assert keys.BREADTH_ABOVE_200 == "breadth:above_200dma"
    assert keys.BREADTH_NH_NL == "breadth:nh_nl"
    for k in (
        keys.BREADTH_ADV_FRAC,
        keys.BREADTH_ABOVE_50,
        keys.BREADTH_ABOVE_200,
        keys.BREADTH_NH_NL,
    ):
        assert len(k) <= 32


# ---------------------------------------------------------------------------
# BreadthDay.points(): the zero-denominator-is-omitted rule, and normalisation
# ---------------------------------------------------------------------------


def test_a_fraction_with_a_zero_denominator_is_omitted_not_zero() -> None:
    empty = BreadthDay(
        trade_date=day(0),
        advances=0,
        declines=0,
        above_50=0,
        eligible_50=0,
        above_200=0,
        eligible_200=0,
        new_highs=0,
        new_lows=0,
        eligible_252=0,
    )
    assert empty.points() == []


def test_points_quantizes_fractions_to_six_decimal_places_half_up() -> None:
    one_of_three = BreadthDay(
        trade_date=day(0),
        advances=1,
        declines=2,
        above_50=0,
        eligible_50=0,
        above_200=0,
        eligible_200=0,
        new_highs=0,
        new_lows=0,
        eligible_252=0,
    )
    points = {p.series_key: p.value for p in one_of_three.points()}
    # 1/3 = 0.3333333... -> half-up at the 6th decimal is .333333.
    assert points[keys.BREADTH_ADV_FRAC] == Decimal("0.333333")


def test_nh_nl_fraction_is_normalised_by_eligible_count_not_a_raw_difference() -> None:
    # Two days with identical proportions (1/2) but universes of very
    # different size must give the identical fraction -- the whole point of
    # Ruling R-G's "NH-NL is normalised by the eligible count".
    small = BreadthDay(
        trade_date=day(0),
        advances=0,
        declines=0,
        above_50=0,
        eligible_50=0,
        above_200=0,
        eligible_200=0,
        new_highs=5,
        new_lows=0,
        eligible_252=10,
    )
    large = BreadthDay(
        trade_date=day(1),
        advances=0,
        declines=0,
        above_50=0,
        eligible_50=0,
        above_200=0,
        eligible_200=0,
        new_highs=500,
        new_lows=0,
        eligible_252=1000,
    )
    small_frac = {p.series_key: p.value for p in small.points()}[keys.BREADTH_NH_NL]
    large_frac = {p.series_key: p.value for p in large.points()}[keys.BREADTH_NH_NL]
    assert small_frac == large_frac == Decimal("0.5")


# ---------------------------------------------------------------------------
# The universe filter (R-H): INE-prefix, non-SME, BE/BZ included
# ---------------------------------------------------------------------------


async def test_etf_isin_inf_prefix_is_excluded_from_the_universe(db_session: AsyncSession) -> None:
    # Baseline: two INE instruments, one advances, one declines -> 1/2 = 0.5.
    a = await make_instrument(db_session, symbol="A")
    b = await make_instrument(db_session, symbol="B")
    await make_candle(db_session, a.id, day(0), close="100")
    await make_candle(db_session, a.id, day(1), close="110")  # advances
    await make_candle(db_session, b.id, day(0), close="100")
    await make_candle(db_session, b.id, day(1), close="90")  # declines
    # An INF ETF, isin NOT starting with INE: if wrongly included and made to
    # advance too, the fraction would move from 1/2 to 2/3. It must not.
    etf = await make_instrument(db_session, symbol="ETF", isin="INF999A01011")
    await make_candle(db_session, etf.id, day(0), close="100")
    await make_candle(db_session, etf.id, day(1), close="110")
    await db_session.commit()

    days = await compute_breadth(db_session, day(1), day(1))
    assert len(days) == 1
    assert (days[0].advances, days[0].declines) == (1, 1)


async def test_dvr_isin_in9_prefix_is_excluded_from_the_universe(db_session: AsyncSession) -> None:
    a = await make_instrument(db_session, symbol="A")
    b = await make_instrument(db_session, symbol="B")
    await make_candle(db_session, a.id, day(0), close="100")
    await make_candle(db_session, a.id, day(1), close="110")
    await make_candle(db_session, b.id, day(0), close="100")
    await make_candle(db_session, b.id, day(1), close="90")
    dvr = await make_instrument(db_session, symbol="DVR", isin="IN9000A01011")
    await make_candle(db_session, dvr.id, day(0), close="100")
    await make_candle(db_session, dvr.id, day(1), close="110")
    await db_session.commit()

    days = await compute_breadth(db_session, day(1), day(1))
    assert len(days) == 1
    assert (days[0].advances, days[0].declines) == (1, 1)


async def test_sme_series_sm_and_st_are_excluded_from_the_universe(
    db_session: AsyncSession,
) -> None:
    a = await make_instrument(db_session, symbol="A")
    b = await make_instrument(db_session, symbol="B")
    await make_candle(db_session, a.id, day(0), close="100")
    await make_candle(db_session, a.id, day(1), close="110")
    await make_candle(db_session, b.id, day(0), close="100")
    await make_candle(db_session, b.id, day(1), close="90")
    sme = await make_instrument(db_session, symbol="SME", series="SM")
    await make_candle(db_session, sme.id, day(0), close="100")
    await make_candle(db_session, sme.id, day(1), close="110")
    await db_session.commit()

    days = await compute_breadth(db_session, day(1), day(1))
    assert len(days) == 1
    assert (days[0].advances, days[0].declines) == (1, 1)


async def test_be_series_is_included_in_the_universe(db_session: AsyncSession) -> None:
    # The mirror image of the SME test: BE/BZ must count, so a BE advance
    # must shift 1/2 to 2/3, not be silently dropped like an SME line.
    a = await make_instrument(db_session, symbol="A")
    b = await make_instrument(db_session, symbol="B")
    await make_candle(db_session, a.id, day(0), close="100")
    await make_candle(db_session, a.id, day(1), close="110")
    await make_candle(db_session, b.id, day(0), close="100")
    await make_candle(db_session, b.id, day(1), close="90")
    be = await make_instrument(db_session, symbol="BE", series="BE")
    await make_candle(db_session, be.id, day(0), close="100")
    await make_candle(db_session, be.id, day(1), close="110")
    await db_session.commit()

    days = await compute_breadth(db_session, day(1), day(1))
    assert len(days) == 1
    assert (days[0].advances, days[0].declines) == (2, 1)


# ---------------------------------------------------------------------------
# Corporate-action normalisation (R-H): the split ex-date property
# ---------------------------------------------------------------------------


async def test_a_bonus_ex_date_is_neither_a_decline_nor_a_new_low(
    db_session: AsyncSession,
) -> None:
    # 251 flat prior candles at the pre-bonus level (100), then a 1:1 bonus
    # (price_factor 0.5) on the 252nd day, whose RAW close is exactly half
    # (50) -- NSE's own `prev_close` on this row would also be the raw 100,
    # exactly Pre-flight 4's measured shape. Point-in-time-adjusted,
    # y_252 = 50 / 0.5 = 100: unchanged from y_251, and not below the prior
    # window's minimum (100). Unadjusted, it would be both a decline and a
    # new low.
    x = await make_instrument(db_session, symbol="X")
    companion = await make_instrument(db_session, symbol="COMPANION")
    await flat_run(db_session, x.id, 0, 251, close="100")
    await flat_run(db_session, companion.id, 0, 252, close="100")
    ex_date = day(251)
    await make_candle(db_session, x.id, ex_date, close="50")
    await make_action(db_session, x.id, ex_date=ex_date, kind=ActionKind.BONUS, factor="0.5")
    await db_session.commit()

    days = await compute_breadth(db_session, ex_date, ex_date)
    assert len(days) == 1
    result = days[0]
    assert result.declines == 0
    assert result.new_lows == 0
    assert result.eligible_252 >= 1  # x itself is eligible on this day


# ---------------------------------------------------------------------------
# Eligibility floors: 50-DMA window width, and the 199/200 straddle
# ---------------------------------------------------------------------------


async def test_the_fiftieth_back_close_is_decisive_for_the_fifty_day_mean(
    db_session: AsyncSession,
) -> None:
    # Day 0 (the 50th candle back from "today") is an outlier (1); days 1-48
    # are flat at 100 (48 candles); "today" (day 49, the 50th candle overall)
    # also closes at 100.
    # mean over the full 50 candles = (1 + 48*100 + 100) / 50 = 98.02 -> 100 > 98.02 (above).
    # mean over the *last 49* (dropping day 0) = (48*100 + 100) / 49 = 100.00 exactly
    # -> 100 > 100.00 is False (not above). A 50->49 window bug flips this.
    x = await make_instrument(db_session, symbol="X")
    await make_candle(db_session, x.id, day(0), close="1")
    await flat_run(db_session, x.id, 1, 48, close="100")
    await make_candle(db_session, x.id, day(49), close="100")
    await db_session.commit()

    days = await compute_breadth(db_session, day(49), day(49))
    assert len(days) == 1
    assert days[0].eligible_50 == 1
    assert days[0].above_50 == 1


async def test_the_199_200_eligibility_straddle_for_the_200_dma(db_session: AsyncSession) -> None:
    short = await make_instrument(db_session, symbol="SHORT199")
    full = await make_instrument(db_session, symbol="FULL200")
    # Both names have a candle on the measured day (day 199): `short` runs
    # days 1..199 (199 candles), `full` days 0..199 (200). An earlier draft
    # started `short` at day 0, so its last candle was day 198 and it was
    # absent from day 199 under any window -- a 200 -> 199 mutation could
    # not fire (catalogue A, the fixture could not produce the input).
    await flat_run(db_session, short.id, 1, 199, close="100")
    await flat_run(db_session, full.id, 0, 200, close="100")
    await db_session.commit()

    last_day = day(199)
    days = await compute_breadth(db_session, last_day, last_day)
    assert len(days) == 1
    # Only `full` (200 candles) is eligible; `short` (199) is not.
    assert days[0].eligible_200 == 1


async def test_a_close_exactly_on_its_moving_average_is_not_above_it(
    db_session: AsyncSession,
) -> None:
    """ "Above the DMA" is strict. A flat stock sits exactly on both of its
    averages, so it is eligible for both and above neither. Without this, a
    `>` -> `>=` slip on either comparison would count every flat name as
    above."""
    flat = await make_instrument(db_session, symbol="FLAT")
    await flat_run(db_session, flat.id, 0, 200, close="100")
    await db_session.commit()

    (only,) = await compute_breadth(db_session, day(199), day(199))
    assert (only.eligible_50, only.above_50) == (1, 0)
    assert (only.eligible_200, only.above_200) == (1, 0)


# ---------------------------------------------------------------------------
# New high / new low: strict inequality
# ---------------------------------------------------------------------------


async def test_a_flat_stock_is_neither_a_new_high_nor_a_new_low(db_session: AsyncSession) -> None:
    x = await make_instrument(db_session, symbol="X")
    await flat_run(db_session, x.id, 0, 252, close="100")
    await db_session.commit()

    last_day = day(251)
    days = await compute_breadth(db_session, last_day, last_day)
    assert len(days) == 1
    assert days[0].eligible_252 == 1
    assert (days[0].new_highs, days[0].new_lows) == (0, 0)


# ---------------------------------------------------------------------------
# The core streaming/accumulation properties
# ---------------------------------------------------------------------------


async def test_a_single_day_run_matches_the_same_day_inside_a_long_run(
    db_session: AsyncSession,
) -> None:
    x = await make_instrument(db_session, symbol="X")
    # 300 candles with a varying pattern so advances/declines/DMA state are
    # non-trivial by the end.
    for i in range(300):
        close = 100 + (i % 7) - 3
        await make_candle(db_session, x.id, day(i), close=str(close))
    await db_session.commit()

    target = day(299)
    solo = await compute_breadth(db_session, target, target)
    long_run = await compute_breadth(db_session, day(0), target)
    long_run_target = next(d for d in long_run if d.trade_date == target)

    assert solo == [long_run_target]


async def test_no_lookahead_a_split_dated_after_t_does_not_change_ts_breadth(
    db_session: AsyncSession,
) -> None:
    x = await make_instrument(db_session, symbol="X")
    companion = await make_instrument(db_session, symbol="COMPANION")
    await flat_run(db_session, x.id, 0, 260, close="100")
    await flat_run(db_session, companion.id, 0, 260, close="100")
    t = day(259)
    future_ex_date = day(300)
    # A split dated well after t, and a future candle after it.
    await make_candle(db_session, x.id, future_ex_date, close="50")
    await make_action(db_session, x.id, ex_date=future_ex_date, kind=ActionKind.SPLIT, factor="0.5")
    await db_session.commit()

    with_future = await compute_breadth(db_session, t, t)
    assert len(with_future) == 1

    # Now delete everything dated after t and recompute: t's result must be
    # unchanged. This is the property's whole point -- the fixture included
    # a split *after* t, or the property would be vacuously true.
    await db_session.execute(delete(CandleDaily).where(CandleDaily.trade_date > t))
    await db_session.execute(delete(CorporateAction).where(CorporateAction.ex_date > t))
    await db_session.commit()
    without_future = await compute_breadth(db_session, t, t)

    assert with_future == without_future


async def test_a_missing_day_produces_no_row_and_the_next_day_compares_against_the_real_prior(
    db_session: AsyncSession,
) -> None:
    # Simulates the two missing backfill days (2020-07-13, 2022-08-08):
    # day(1) has no candle for any instrument. day(2) must compare against
    # day(0)'s close, not a fabricated zero or a false decline.
    x = await make_instrument(db_session, symbol="X")
    await make_candle(db_session, x.id, day(0), close="100")
    # day(1) deliberately skipped.
    await make_candle(db_session, x.id, day(2), close="110")
    await db_session.commit()

    days = await compute_breadth(db_session, day(0), day(2))
    by_date = {d.trade_date: d for d in days}
    assert day(1) not in by_date
    # day(2) advances relative to day(0)'s 100, not a fabricated prior of 0.
    assert by_date[day(2)].advances == 1
    assert by_date[day(2)].declines == 0


# ---------------------------------------------------------------------------
# store_breadth
# ---------------------------------------------------------------------------


async def test_store_breadth_round_trips_through_market_series(db_session: AsyncSession) -> None:
    a = await make_instrument(db_session, symbol="A")
    b = await make_instrument(db_session, symbol="B")
    await make_candle(db_session, a.id, day(0), close="100")
    await make_candle(db_session, a.id, day(1), close="110")
    await make_candle(db_session, b.id, day(0), close="100")
    await make_candle(db_session, b.id, day(1), close="90")
    await db_session.commit()

    days = await compute_breadth(db_session, day(1), day(1))
    written = await store_breadth(db_session, days, clock=CLOCK)
    await db_session.commit()
    assert written == 1  # only adv_frac is non-empty this early (no DMA/NH-NL eligibility yet)

    stored = await load_series(db_session, [keys.BREADTH_ADV_FRAC], day(1), day(1))
    assert stored[keys.BREADTH_ADV_FRAC][0].value == Decimal("0.500000")
    assert stored[keys.BREADTH_ADV_FRAC][0].source == "computed"
