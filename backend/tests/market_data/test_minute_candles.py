from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.candles.queries import load_minute_candles, write_minute_candles
from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.live.aggregator import MinuteAggregator, minute_bucket
from paperbull.market_data.live.store import Quote

T = datetime(2026, 9, 11, 9, 45, 12, tzinfo=UTC)


# No shared instrument factory exists yet in this test package (there is no
# tests/market_data/factories.py) -- this is the minimal local stand-in for
# the brief's `make_instrument` helper, scoped to this test module.
async def _make_instrument(session: AsyncSession, *, symbol: str, isin: str) -> Instrument:
    instrument = Instrument(
        isin=isin,
        symbol=symbol,
        name=symbol,
        series="EQ",
        symbol_as_of=T.date(),
        created_at=T,
        updated_at=T,
    )
    session.add(instrument)
    await session.flush()
    return instrument


def quote(price: str, *, second: int, volume: int | None, instrument_id: int = 1) -> Quote:
    return Quote(
        instrument_id=instrument_id,
        last_price=Decimal(price),
        close_price=Decimal("1274.0"),
        volume=volume,
        ts=T.replace(second=second),
        source="upstox_ws",
        mode="live",
    )


def test_minute_bucket_floors_to_the_minute() -> None:
    assert minute_bucket(T) == datetime(2026, 9, 11, 9, 45, tzinfo=UTC)


def test_aggregator_builds_ohlc_and_interval_volume() -> None:
    agg = MinuteAggregator()
    for price, second, volume in [
        ("1257.5", 1, 1000),
        ("1260.0", 20, 1400),
        ("1255.0", 40, 1500),
        ("1258.0", 55, 1800),
    ]:
        agg.add(quote(price, second=second, volume=volume))
    rows = agg.drain(before=datetime(2026, 9, 11, 9, 46, tzinfo=UTC))
    assert len(rows) == 1
    instrument_id, candle, source = rows[0]
    assert instrument_id == 1 and source == "upstox_ws"
    assert candle.ts == datetime(2026, 9, 11, 9, 45, tzinfo=UTC)
    assert (candle.open, candle.high, candle.low, candle.close) == (
        Decimal("1257.5"),
        Decimal("1260.0"),
        Decimal("1255.0"),
        Decimal("1258.0"),
    )
    assert candle.volume == 800  # 1800 - 1000, cumulative day volume


def test_drain_keeps_the_in_progress_minute() -> None:
    agg = MinuteAggregator()
    agg.add(quote("1257.5", second=10, volume=None))
    assert agg.drain(before=datetime(2026, 9, 11, 9, 45, tzinfo=UTC)) == []
    rows = agg.drain(before=datetime(2026, 9, 11, 9, 46, tzinfo=UTC))
    assert rows[0][1].volume == 0
    assert agg.drain(before=datetime(2026, 9, 11, 9, 46, tzinfo=UTC)) == []  # drained buckets gone


def test_out_of_order_tick_does_not_corrupt_open() -> None:
    # Network reordering can deliver a later tick before an earlier one.
    # The bar's open must still be the price of the earliest instant seen,
    # and the close must still be the price of the latest instant seen.
    agg = MinuteAggregator()
    agg.add(quote("1260.0", second=20, volume=1400))  # arrives first, is NOT the open
    agg.add(quote("1257.5", second=1, volume=1000))  # arrives second, IS the open
    agg.add(quote("1258.0", second=55, volume=1800))
    agg.add(quote("1255.0", second=40, volume=1500))  # arrives last, is NOT the close
    rows = agg.drain(before=datetime(2026, 9, 11, 9, 46, tzinfo=UTC))
    _, candle, _source = rows[0]
    assert (candle.open, candle.close) == (Decimal("1257.5"), Decimal("1258.0"))
    assert (candle.high, candle.low) == (Decimal("1260.0"), Decimal("1255.0"))
    assert candle.volume == 800


async def test_minute_candles_round_trip(db_session: AsyncSession) -> None:
    inst = await _make_instrument(db_session, symbol="RELIANCE", isin="INE002A01018")
    agg = MinuteAggregator()
    agg.add(quote("1257.5", second=1, volume=1000, instrument_id=inst.id))
    agg.add(quote("1258.0", second=55, volume=1800, instrument_id=inst.id))
    drained = agg.drain(before=datetime(2026, 9, 11, 9, 46, tzinfo=UTC))
    rows = [(instrument_id, candle) for instrument_id, candle, _source in drained]

    written = await write_minute_candles(db_session, rows, source="upstox_ws")
    assert written == 1
    # A second write of the same minute updates rather than duplicating.
    assert await write_minute_candles(db_session, rows, source="upstox_ws") == 1

    stored = await load_minute_candles(
        db_session, inst.id, datetime(2026, 9, 11, tzinfo=UTC), datetime(2026, 9, 12, tzinfo=UTC)
    )
    assert len(stored) == 1
    assert stored[0].close == Decimal("1258.0000") and stored[0].volume == 800
