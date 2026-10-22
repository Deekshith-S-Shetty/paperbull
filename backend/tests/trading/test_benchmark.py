from datetime import UTC, date, datetime
from decimal import Decimal

from sqlalchemy import func, select

from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.indices import NIFTY50_SYMBOL, ensure_index_instrument
from paperbull.market_data.instruments.models import Instrument
from paperbull.trading.benchmark import BenchmarkLevel, benchmark_series, index_on_shared_base

DAY1 = date(2026, 9, 28)  # a Monday
DAY2 = date(2026, 9, 29)  # left with no candle in the gap test below
DAY3 = date(2026, 9, 30)
NOW = datetime(2026, 9, 28, 4, 0, tzinfo=UTC)


async def put_index_candle(db_session, instrument_id: int, day: date, close: str) -> None:
    db_session.add(
        CandleDaily(
            instrument_id=instrument_id,
            trade_date=day,
            open=Decimal(close),
            high=Decimal(close),
            low=Decimal(close),
            close=Decimal(close),
            prev_close=Decimal(close),
            volume=0,
            turnover=Decimal("0.00"),
            source="test",
        )
    )
    await db_session.flush()


def level(day: date, close: str) -> BenchmarkLevel:
    return BenchmarkLevel(date=day, close=Decimal(close))


def flat(*days: date, value: str = "1000000.0000") -> list[tuple[date, Decimal]]:
    return [(day, Decimal(value)) for day in days]


# ---------------------------------------------------------------------------
# `benchmark_series`: the stored levels, and nothing indexed yet.


async def test_the_series_is_the_stored_closes_in_date_order(db_session) -> None:
    index = await ensure_index_instrument(db_session)
    await put_index_candle(db_session, index.id, DAY3, "24949.4000")
    await put_index_candle(db_session, index.id, DAY1, "24850.0000")

    assert await benchmark_series(db_session, start=DAY1, end=DAY3) == [
        level(DAY1, "24850.0000"),
        level(DAY3, "24949.4000"),
    ]


async def test_a_benchmark_gap_is_a_gap_not_a_zero(db_session) -> None:
    # A missing index level must not render as a crash to zero, and must not
    # be the previous day's level carried forward and presented as DAY2's
    # either. Candles exist on *both* sides of the gap -- the point of that
    # is to prove the omission is deliberate, not merely the fixture never
    # reaching that far (the vacuity this milestone has already hit twice).
    index = await ensure_index_instrument(db_session)
    await put_index_candle(db_session, index.id, DAY1, "24850.0000")
    # DAY2 deliberately gets no candle.
    await put_index_candle(db_session, index.id, DAY3, "25000.0000")

    levels = await benchmark_series(db_session, start=DAY1, end=DAY3)

    assert [point.date for point in levels] == [DAY1, DAY3]
    assert all(point.close != Decimal("0.0000") for point in levels)


async def test_a_window_with_no_index_candles_is_an_empty_series(db_session) -> None:
    index = await ensure_index_instrument(db_session)
    await put_index_candle(db_session, index.id, DAY1, "24850.0000")

    # The window sits entirely after the only candle that exists.
    assert await benchmark_series(db_session, start=DAY2, end=DAY3) == []


async def test_no_index_instrument_at_all_is_an_empty_series_not_an_error(db_session) -> None:
    # Nobody has run Task 4's ingestion job yet. A GET request must not
    # create the index instrument itself as a side effect of being read --
    # that is `ensure_index_instrument`'s job, reserved for the ingestion
    # write path.
    assert await benchmark_series(db_session, start=DAY1, end=DAY3) == []
    # The row's absence, not just the empty return: the comment above is a
    # claim about side effects, and `== []` is true whether or not the call
    # created an instrument on its way to finding no candles. Asserted in
    # *this* session, because the route's own session is never committed
    # (`api/deps.py`) -- so a real write inside a GET would roll back and
    # leave an HTTP-level assertion passing too. Found vacuous by review
    # mutation: swapping the lookup for `ensure_index_instrument` passed
    # both this test and an HTTP round trip before this line existed.
    assert (
        await db_session.scalar(
            select(func.count()).select_from(Instrument).where(Instrument.symbol == NIFTY50_SYMBOL)
        )
        == 0
    )


async def test_the_benchmark_never_reads_another_instruments_candles(db_session) -> None:
    # A second instrument with a close inside the same window must not leak
    # into the index's own series -- the query is scoped to the index's own
    # `instrument_id`, not to the date window alone.
    index = await ensure_index_instrument(db_session)
    await put_index_candle(db_session, index.id, DAY1, "24850.0000")

    other = Instrument(
        isin="INE999999998",
        symbol="OTHERCO",
        name="Other Co",
        series="EQ",
        symbol_as_of=DAY1,
        created_at=NOW,
        updated_at=NOW,
        asset_class="nse_equity",
    )
    db_session.add(other)
    await db_session.flush()
    await put_index_candle(db_session, other.id, DAY3, "9999.0000")

    levels = await benchmark_series(db_session, start=DAY1, end=DAY3)
    assert [point.date for point in levels] == [DAY1]


# ---------------------------------------------------------------------------
# `index_on_shared_base`: the one decision about what 100 means.
#
# The M2d whole-branch review's F1. Each series used to index to its own
# first point, so on the default path -- a fresh portfolio against a
# backfilled index, which §4.5's reset guarantees -- the two lines shared an
# axis without sharing a meaning for 100.


def test_both_series_read_100_on_one_shared_base_date() -> None:
    # The review's measured scenario, reproduced before the fix: the index
    # runs from the 21st, the portfolio's first snapshot is the 25th, and
    # over the dates they share Nifty gains exactly 1.0% while the portfolio
    # is flat. On the old code this returned portfolio 100.0000 -> 100.0000
    # against benchmark 120.0000 -> 121.2000 on those same dates -- a
    # twenty-point visual gap standing in for a one-point truth.
    sep21, sep25, sep28 = date(2026, 9, 21), date(2026, 9, 25), date(2026, 9, 28)
    chart = index_on_shared_base(
        portfolio=flat(sep25, sep28),
        benchmark=[
            level(sep21, "20000.0000"),
            level(sep25, "24000.0000"),
            level(sep28, "24240.0000"),  # +1.0% on the 25th
        ],
    )

    # The base is the first date *both* have, named in the response so the
    # client can label the axis instead of implying 100 is universal.
    assert chart.base_date == sep25
    # Both series read exactly 100 there -- the invariant the whole fix is
    # about. Asserted by date, not by position: the benchmark deliberately
    # keeps its earlier history, so its *first* point is not the base.
    benchmark_by_date = {point.date: point.indexed for point in chart.benchmark}
    assert benchmark_by_date[sep25] == Decimal("100.0000")
    assert chart.portfolio[0] == Decimal("100.0000")
    # And the gap at the end of the window is the truth: 1 point, not 20.
    assert benchmark_by_date[sep28] == Decimal("101.0000")
    assert chart.portfolio[1] == Decimal("100.0000")


def test_the_index_keeps_its_history_before_the_base_date() -> None:
    # Trimming to the shared window would throw away where the market was
    # before the portfolio existed, which is real and worth drawing. A point
    # before the base reads below 100 because that is what happened:
    # 20000 / 24000 * 100 = 83.3333.
    sep21, sep25 = date(2026, 9, 21), date(2026, 9, 25)
    chart = index_on_shared_base(
        portfolio=flat(sep25),
        benchmark=[level(sep21, "20000.0000"), level(sep25, "24000.0000")],
    )

    assert [point.date for point in chart.benchmark] == [sep21, sep25]
    assert chart.benchmark[0].indexed == Decimal("83.3333")
    # `close` is served alongside `indexed`, unmodified.
    assert chart.benchmark[0].close == Decimal("20000.0000")


def test_a_portfolio_that_starts_before_the_index_keeps_its_own_history() -> None:
    # The mirror case, and the reason the shared window is a base rather
    # than a trim: an index ingested only from the 29th must not cost the
    # portfolio its earlier equity curve. 1,000,000 / 1,100,000 * 100.
    sep28, sep29 = date(2026, 9, 28), date(2026, 9, 29)
    chart = index_on_shared_base(
        portfolio=[(sep28, Decimal("1000000.0000")), (sep29, Decimal("1100000.0000"))],
        benchmark=[level(sep29, "24000.0000")],
    )

    assert chart.base_date == sep29
    assert chart.portfolio == [Decimal("90.9091"), Decimal("100.0000")]
    assert chart.benchmark[0].indexed == Decimal("100.0000")


def test_the_base_skips_portfolio_dates_the_index_has_no_level_for() -> None:
    # A Yahoo gap on the portfolio's first day does not make the chart
    # unbasable -- the base is the first date they *both* have, which is the
    # next one along.
    chart = index_on_shared_base(
        portfolio=flat(DAY1, DAY2, DAY3),
        benchmark=[level(DAY2, "24000.0000"), level(DAY3, "24240.0000")],
    )

    assert chart.base_date == DAY2
    assert chart.portfolio == [Decimal("100.0000")] * 3
    assert [point.indexed for point in chart.benchmark] == [
        Decimal("100.0000"),
        Decimal("101.0000"),
    ]


def test_no_shared_date_draws_the_portfolio_and_no_comparison() -> None:
    # An index whose levels all predate the portfolio's only snapshot. A
    # comparison drawn from nothing is not honest, so there is none; the
    # portfolio is the subject of this chart and keeps its own curve,
    # indexed to its own first point, with `base_date` naming it.
    chart = index_on_shared_base(
        portfolio=[(DAY3, Decimal("1000000.0000"))],
        benchmark=[level(DAY1, "24000.0000")],
    )

    assert chart.benchmark == []
    assert chart.base_date == DAY3
    assert chart.portfolio == [Decimal("100.0000")]


def test_no_snapshots_at_all_has_no_base_and_no_benchmark() -> None:
    # Nothing to index and nothing to label. The benchmark goes too: this
    # route draws a portfolio's curve, and the Nifty alone is not that.
    chart = index_on_shared_base(portfolio=[], benchmark=[level(DAY1, "24000.0000")])

    assert (chart.base_date, chart.portfolio, chart.benchmark) == (None, [], [])


def test_a_single_shared_point_indexes_to_exactly_100() -> None:
    # Not an error state and not mistaken for one: one point in, one point
    # out, at exactly 100 -- distinguishable on the chart from "no snapshots
    # yet" (an empty list) only because it is a real point.
    chart = index_on_shared_base(
        portfolio=[(DAY1, Decimal("1234567.8900"))], benchmark=[level(DAY1, "24850.0000")]
    )

    assert chart.base_date == DAY1
    assert chart.portfolio == [Decimal("100.0000")]
    assert [point.indexed for point in chart.benchmark] == [Decimal("100.0000")]


def test_a_zero_index_close_on_the_base_date_is_not_a_500() -> None:
    # The second half of the review's F3: `benchmark_series` divided by the
    # stored close with no zero guard, so a zero close -- which the index's
    # own ingestion would store before that same fix wave taught it §3.5
    # validation -- raised `InvalidOperation` and returned a 500 on the
    # snapshots route, while the portfolio path beside it guarded the same
    # division. Both now share `_on_base`'s single guard. There is no
    # honest comparison against a zero base, so there is no benchmark; the
    # portfolio still gets its curve.
    chart = index_on_shared_base(
        portfolio=flat(DAY1, DAY3), benchmark=[level(DAY1, "0.0000"), level(DAY3, "24000.0000")]
    )

    assert chart.benchmark == []
    assert chart.base_date == DAY1
    assert chart.portfolio == [Decimal("100.0000"), Decimal("100.0000")]


def test_a_zero_portfolio_value_on_the_base_date_is_never_a_fabricated_zero() -> None:
    # Not reachable today -- a portfolio always starts at the ₹10L reset
    # figure -- but dividing by a zero base is undefined for every point in
    # the series, not just the base's own (0/0 is not 1 either), and an
    # undefined figure must come back as an absence, never a zero that
    # reads as a real collapse nobody can tell from a genuine one.
    chart = index_on_shared_base(
        portfolio=[(DAY1, Decimal("0.0000")), (DAY3, Decimal("500.0000"))],
        benchmark=[level(DAY1, "24000.0000")],
    )

    assert chart.portfolio == [None, None]
    assert chart.benchmark == []


# ---------------------------------------------------------------------------
# The rounding mode, pinned on both series.
#
# The whole-branch review reported a `ROUND_HALF_EVEN` mutation on the
# benchmark path passing 84 tests without firing, contradicting an earlier
# review that saw a tie mutation break exactly one test. Re-measured in the
# fix wave: mutating `_indexed`'s mode *does* fire and *is* caught, by the
# portfolio-side test below. What does not fire is mutating the no-op
# re-quantise in `routes._benchmark_point_out`, where the value already
# carries the target scale -- an unreachable mutation, not an unpinned mode.
# Both entry points now carry a genuine tie anyway, so neither series can
# lose the mode without a test saying so.


def test_the_portfolio_series_rounds_half_up_not_half_even() -> None:
    # 4,000,010 / 4,000,000 * 100 = 100.00025 exactly: a genuine tie at the
    # 5th decimal, with an *even* digit (2) sitting before it. ROUND_HALF_UP
    # always breaks a tie away from zero (-> ...3); ROUND_HALF_EVEN leaves an
    # already-even digit alone (-> ...2). The two modes disagree here, which
    # is what makes this value -- not an arbitrary one -- able to catch the
    # mutation.
    chart = index_on_shared_base(
        portfolio=[(DAY1, Decimal("4000000.0000")), (DAY3, Decimal("4000010.0000"))],
        benchmark=[level(DAY1, "24000.0000")],
    )

    assert chart.portfolio == [Decimal("100.0000"), Decimal("100.0003")]


def test_the_benchmark_series_rounds_half_up_not_half_even() -> None:
    # The same tie, through the benchmark's own values rather than the
    # portfolio's: 24,000.06 / 24,000.00 * 100 = 100.00025 exactly. Both
    # series reach `_indexed` through `_on_base`, so this and the test above
    # pin the one formula from both of its entry points.
    chart = index_on_shared_base(
        portfolio=flat(DAY1, DAY3),
        benchmark=[level(DAY1, "24000.0000"), level(DAY3, "24000.0600")],
    )

    assert [point.indexed for point in chart.benchmark] == [
        Decimal("100.0000"),
        Decimal("100.0003"),
    ]


async def test_the_mode_is_pinned_through_the_stored_closes_too(db_session) -> None:
    # And once more from the database, so the tie survives the NUMERIC(14,4)
    # round trip rather than only existing as a Python literal.
    index = await ensure_index_instrument(db_session)
    await put_index_candle(db_session, index.id, DAY1, "24000.0000")
    await put_index_candle(db_session, index.id, DAY3, "24000.0600")

    chart = index_on_shared_base(
        portfolio=flat(DAY1, DAY3),
        benchmark=await benchmark_series(db_session, start=DAY1, end=DAY3),
    )

    assert chart.benchmark[1].indexed == Decimal("100.0003")
