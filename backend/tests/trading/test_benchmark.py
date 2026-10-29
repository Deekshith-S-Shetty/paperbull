from datetime import UTC, date, datetime
from decimal import Decimal

from sqlalchemy import func, select

from paperbull.market_data.series import keys
from paperbull.market_data.series.models import MarketSeriesPoint
from paperbull.market_data.series.repository import SeriesPoint, upsert_points
from paperbull.platform.clock import FakeClock
from paperbull.trading.benchmark import BenchmarkLevel, benchmark_series, index_on_shared_base

DAY1 = date(2026, 9, 28)  # a Monday
DAY2 = date(2026, 9, 29)  # left with no level in the gap test below
DAY3 = date(2026, 9, 30)
DAY4 = date(2026, 10, 1)
CLOCK = FakeClock(datetime(2026, 9, 28, 13, 30, tzinfo=UTC))  # 19:00 IST, the job's own hour


async def put_index_level(db_session, day: date, close: str, *, key: str = keys.NIFTY_50) -> None:
    """One day's index level, written the way `sync_market_series` writes it.

    Through `upsert_points` with `source="nse"` rather than an ORM row built
    here, so these tests exercise the real writer the official NSE index
    close file goes through (`market_data/jobs.py`). A reader and a writer
    pinned to the same `series_key` constant cannot drift apart on the
    spelling -- which is the whole failure mode `benchmark_series`'s
    previous instrument-symbol lookup was exposed to.
    """
    await upsert_points(
        db_session, [SeriesPoint(key, day, Decimal(close))], source="nse", clock=CLOCK
    )


def level(day: date, close: str) -> BenchmarkLevel:
    return BenchmarkLevel(date=day, close=Decimal(close))


def flat(*days: date, value: str = "1000000.0000") -> list[tuple[date, Decimal]]:
    return [(day, Decimal(value)) for day in days]


# ---------------------------------------------------------------------------
# `benchmark_series`: the stored levels, and nothing indexed yet.


async def test_the_series_is_the_stored_closes_in_date_order(db_session) -> None:
    await put_index_level(db_session, DAY3, "24949.4000")
    await put_index_level(db_session, DAY1, "24850.0000")

    assert await benchmark_series(db_session, start=DAY1, end=DAY3) == [
        level(DAY1, "24850.0000"),
        level(DAY3, "24949.4000"),
    ]


async def test_a_benchmark_gap_is_a_gap_not_a_zero(db_session) -> None:
    # A missing index level must not render as a crash to zero, and must not
    # be the previous day's level carried forward and presented as DAY2's
    # either. Levels exist on *both* sides of the gap -- the point of that
    # is to prove the omission is deliberate, not merely the fixture never
    # reaching that far (the vacuity this milestone has already hit twice).
    await put_index_level(db_session, DAY1, "24850.0000")
    # DAY2 deliberately gets no level.
    await put_index_level(db_session, DAY3, "25000.0000")

    levels = await benchmark_series(db_session, start=DAY1, end=DAY3)

    assert [point.date for point in levels] == [DAY1, DAY3]
    assert all(point.close != Decimal("0.0000") for point in levels)


async def test_a_stored_non_positive_level_is_read_as_no_level_at_all(db_session) -> None:
    # The follow-up review's F1, at the read. A level of zero or below is
    # not a level: no index NSE publishes can reach either, and dividing by
    # or plotting one produces a crash to zero or a sign flip this module's
    # docstring forbids outright. So it is read exactly as an absent row is
    # -- a gap -- rather than served and indexed.
    #
    # The ingest guard in `sync_market_series` keeps new rows like these out
    # of the table; this is the second half, and it is not the same rule
    # twice: it covers the rows already written by every run that predates
    # that guard, and it is the only guard `benchmark.py` owns for a table
    # five writers share.
    #
    # Real levels on both sides again, so the omission cannot be the
    # fixture failing to reach the bad days. Both bad days are deliberately
    # *not* the first date in the window: a zero on the base date is
    # `_on_base`'s existing case, and the defect was every other day.
    await put_index_level(db_session, DAY1, "24850.0000")
    await put_index_level(db_session, DAY2, "0.000000")
    await put_index_level(db_session, DAY3, "-24000.000000")
    await put_index_level(db_session, DAY4, "25000.0000")

    levels = await benchmark_series(db_session, start=DAY1, end=DAY4)

    assert levels == [level(DAY1, "24850.0000"), level(DAY4, "25000.0000")]
    # The rows are still in the table -- this guard omits, it does not
    # delete, and a GET must not write (see the next test but one).
    assert await db_session.scalar(select(func.count()).select_from(MarketSeriesPoint)) == 4


async def test_a_level_that_rounds_down_to_zero_is_not_served_as_zero(db_session) -> None:
    # A positive level below half a basis point of a rupee quantizes to
    # exactly "0.0000" at the served scale, so the figure on the wire is the
    # crash to zero even though the stored value is not. The guard therefore
    # tests the *served* figure, after the quantize, not the stored one.
    await put_index_level(db_session, DAY1, "0.000040")

    assert await benchmark_series(db_session, start=DAY1, end=DAY1) == []


async def test_a_window_with_no_index_levels_is_an_empty_series(db_session) -> None:
    await put_index_level(db_session, DAY1, "24850.0000")

    # The window sits entirely after the only level that exists.
    assert await benchmark_series(db_session, start=DAY2, end=DAY3) == []


async def test_nothing_ingested_at_all_is_an_empty_series_not_an_error(db_session) -> None:
    # No evening has ingested the official index close file yet. An index
    # with no series is an empty benchmark, not an error -- and a GET must
    # not write anything on its way to discovering that.
    assert await benchmark_series(db_session, start=DAY1, end=DAY3) == []
    # The absence of a row, not just the empty return: `== []` is true
    # whether or not the call wrote on its way to finding nothing. Asserted
    # in *this* session, because the route's own session is never committed
    # (`api/deps.py`) -- so a real write inside a GET would roll back and
    # leave an HTTP-level assertion passing too. Kept from the previous
    # implementation, where review mutation found the equivalent assertion
    # vacuous without this line: swapping the lookup for a fetch-or-create
    # passed both the test and an HTTP round trip.
    assert await db_session.scalar(select(func.count()).select_from(MarketSeriesPoint)) == 0


async def test_the_benchmark_never_reads_another_series(db_session) -> None:
    # `market_series` holds six indices plus India VIX and the Nifty
    # put-call ratio in one table, keyed on (series_key, trade_date) with no
    # instrument_id -- so the key is the *only* thing scoping this read, and
    # a neighbouring series inside the same window must not leak into it.
    # Nifty Bank's levels here are deliberately far from the Nifty 50's, and
    # on a date the Nifty 50 has no level for, so pointing the benchmark at
    # the wrong key cannot coincidentally produce the right answer.
    await put_index_level(db_session, DAY1, "24850.0000")
    await put_index_level(db_session, DAY3, "9999.0000", key=keys.NIFTY_BANK)
    await put_index_level(db_session, DAY2, "13.5000", key=keys.INDIA_VIX)

    levels = await benchmark_series(db_session, start=DAY1, end=DAY3)
    assert levels == [level(DAY1, "24850.0000")]


async def test_a_level_is_served_at_the_four_decimal_price_scale(db_session) -> None:
    # `market_series.value` is NUMERIC(20, 6) -- one column shared with
    # India VIX and the put-call ratio -- while every figure this route
    # serves carries four decimals. Narrowing happens in `benchmark_series`
    # rather than at the route so that `indexed` is derived from the very
    # figure the client is sent as `close`; a client dividing one served
    # close by another must land on the served `indexed`.
    #
    # 24000.123450 is an exact tie at the 4th decimal with an *even* digit
    # (4) before it, so the value also pins the rounding mode: ROUND_HALF_UP
    # breaks the tie away from zero (-> ...1235), ROUND_HALF_EVEN leaves the
    # even digit alone (-> ...1234), and omitting the quantize altogether
    # leaves all six decimals.
    await put_index_level(db_session, DAY1, "24000.123450")

    levels = await benchmark_series(db_session, start=DAY1, end=DAY1)
    assert [point.close for point in levels] == [Decimal("24000.1235")]
    assert str(levels[0].close) == "24000.1235"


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
    # And once more from the database, so the tie survives the
    # `market_series.value` NUMERIC(20,6) round trip and the narrowing to
    # four decimals above it, rather than only existing as a Python literal.
    await put_index_level(db_session, DAY1, "24000.0000")
    await put_index_level(db_session, DAY3, "24000.0600")

    chart = index_on_shared_base(
        portfolio=flat(DAY1, DAY3),
        benchmark=await benchmark_series(db_session, start=DAY1, end=DAY3),
    )

    assert chart.benchmark[1].indexed == Decimal("100.0003")
