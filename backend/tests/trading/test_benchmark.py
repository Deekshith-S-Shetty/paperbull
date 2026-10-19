from datetime import UTC, date, datetime
from decimal import Decimal

from sqlalchemy import func, select

from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.indices import NIFTY50_SYMBOL, ensure_index_instrument
from paperbull.market_data.instruments.models import Instrument
from paperbull.trading.benchmark import benchmark_series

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


async def test_the_benchmark_is_indexed_to_the_first_point(db_session) -> None:
    # Both series start at 100 so the chart compares shapes rather than
    # a four-figure index level against a six-figure portfolio value.
    # Computed here, not in TypeScript (Global Constraints).
    index = await ensure_index_instrument(db_session)
    await put_index_candle(db_session, index.id, DAY1, "24850.0000")
    # +0.4% on day one's close -- chosen so the quantised figure is exact
    # rather than a rounded-looking number that could hide an off-by-one in
    # the rounding mode.
    await put_index_candle(db_session, index.id, DAY3, "24949.4000")

    points = await benchmark_series(db_session, start=DAY1, end=DAY3)

    assert [p.date for p in points] == [DAY1, DAY3]
    assert points[0].indexed == Decimal("100.0000")
    assert points[1].indexed == Decimal("100.4000")
    # `close` is served alongside `indexed`, unmodified.
    assert points[1].close == Decimal("24949.4000")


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

    points = await benchmark_series(db_session, start=DAY1, end=DAY3)

    assert [p.date for p in points] == [DAY1, DAY3]
    assert all(p.date != DAY2 for p in points)
    # Not a zero, and not DAY1's close/level repeated under DAY3's date.
    assert points[1].close == Decimal("25000.0000")
    assert points[1].indexed != points[0].indexed
    assert all(p.indexed != Decimal("0.0000") for p in points)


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

    points = await benchmark_series(db_session, start=DAY1, end=DAY3)
    assert [p.date for p in points] == [DAY1]
