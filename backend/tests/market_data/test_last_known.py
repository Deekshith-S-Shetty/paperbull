from datetime import UTC, date, datetime
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.last_known import last_known_quotes
from paperbull.market_data.live.store import Quote, TickStore
from paperbull.platform.clock import FakeClock

NOW = datetime(2026, 10, 2, 5, 0, tzinfo=UTC)
AS_OF = date(2026, 10, 2)


# `candles_daily.instrument_id` has a real foreign key to `instruments`, which
# the brief's own snippet does not satisfy -- these tests pin a specific
# instrument_id (readable assertions like `found[1]`) rather than letting the
# identity column assign one, so the id is set explicitly here too.
async def make_instrument(session: AsyncSession, instrument_id: int) -> None:
    session.add(
        Instrument(
            id=instrument_id,
            isin=f"INE{instrument_id:09d}",
            symbol=f"SYM{instrument_id}",
            name=f"Symbol {instrument_id}",
            series="EQ",
            symbol_as_of=AS_OF,
            created_at=NOW,
            updated_at=NOW,
        )
    )
    # No ORM `relationship()` ties `CandleDaily` to `Instrument` (it is a plain
    # FK column), so the unit of work has no dependency to order inserts by --
    # flushing here, before any candle for this id is added, is what actually
    # satisfies the FK rather than leaving it to flush-order luck.
    await session.flush()


def candle(instrument_id: int, day: date, close: str, prev_close: str) -> CandleDaily:
    return CandleDaily(
        instrument_id=instrument_id,
        trade_date=day,
        open=Decimal(close),
        high=Decimal(close),
        low=Decimal(close),
        close=Decimal(close),
        prev_close=Decimal(prev_close),
        volume=1_000,
        turnover=Decimal("1000000"),
        source="nse_bhavcopy",
    )


async def test_a_live_tick_wins_over_a_stored_close(db_session, redis_client) -> None:
    store = TickStore(redis_client, FakeClock(NOW))
    await store.publish(
        [
            Quote(
                instrument_id=1,
                last_price=Decimal("1300.00"),
                close_price=Decimal("1250.00"),
                volume=5,
                ts=NOW,
                source="upstox_ws",
                mode="live",
            )
        ]
    )
    await make_instrument(db_session, 1)
    db_session.add(candle(1, date(2026, 10, 1), "1250.00", "1200.00"))
    await db_session.flush()

    found = await last_known_quotes(db_session, store, [1], as_of=AS_OF)
    assert found[1].last_price == Decimal("1300.00")
    assert found[1].mode == "live"


async def test_with_no_tick_the_last_close_is_used_and_labelled_delayed(
    db_session, redis_client
) -> None:
    store = TickStore(redis_client, FakeClock(NOW))
    await make_instrument(db_session, 1)
    db_session.add(candle(1, date(2026, 10, 1), "1250.00", "1200.00"))
    await db_session.flush()

    found = await last_known_quotes(db_session, store, [1], as_of=AS_OF)
    assert found[1].last_price == Decimal("1250.00")
    # Never live: a stored close is not a stream.
    assert found[1].mode == "delayed"
    assert found[1].source == "eod_close"


async def test_the_day_change_comes_from_the_candles_own_previous_close(
    db_session, redis_client
) -> None:
    store = TickStore(redis_client, FakeClock(NOW))
    await make_instrument(db_session, 1)
    db_session.add(candle(1, date(2026, 10, 1), "1250.00", "1200.00"))
    await db_session.flush()

    found = await last_known_quotes(db_session, store, [1], as_of=AS_OF)
    # (1250 - 1200) / 1200 = 4.1666... -> 4.17
    assert found[1].change_pct == Decimal("4.17")


async def test_the_most_recent_close_wins_and_the_future_is_ignored(
    db_session, redis_client
) -> None:
    store = TickStore(redis_client, FakeClock(NOW))
    await make_instrument(db_session, 1)
    db_session.add(candle(1, date(2026, 9, 30), "1100.00", "1050.00"))
    db_session.add(candle(1, date(2026, 10, 1), "1250.00", "1100.00"))
    # Dated after `as_of`: must not be used, so a backfill cannot leak a price
    # from the future into a historical view.
    db_session.add(candle(1, date(2026, 10, 5), "9999.00", "1250.00"))
    await db_session.flush()

    found = await last_known_quotes(db_session, store, [1], as_of=AS_OF)
    assert found[1].last_price == Decimal("1250.00")


async def test_an_instrument_with_no_price_at_all_is_absent(db_session, redis_client) -> None:
    store = TickStore(redis_client, FakeClock(NOW))
    found = await last_known_quotes(db_session, store, [42], as_of=AS_OF)
    assert found == {}


async def test_a_mix_of_ticked_and_unticked_instruments_all_resolve(
    db_session, redis_client
) -> None:
    store = TickStore(redis_client, FakeClock(NOW))
    await store.publish(
        [
            Quote(
                instrument_id=1,
                last_price=Decimal("1300.00"),
                close_price=Decimal("1250.00"),
                volume=5,
                ts=NOW,
                source="upstox_ws",
                mode="live",
            )
        ]
    )
    await make_instrument(db_session, 2)
    await make_instrument(db_session, 3)
    db_session.add(candle(2, date(2026, 10, 1), "500.00", "490.00"))
    db_session.add(candle(3, date(2026, 10, 1), "75.50", "75.00"))
    await db_session.flush()

    found = await last_known_quotes(db_session, store, [1, 2, 3, 4], as_of=AS_OF)
    assert set(found) == {1, 2, 3}
    assert found[1].mode == "live"
    assert found[2].last_price == Decimal("500.00")
    assert found[3].last_price == Decimal("75.50")


async def test_many_unticked_instruments_cost_one_query(db_session, redis_client) -> None:
    """A holdings or watchlist screen must not issue a query per row."""
    from sqlalchemy import event

    store = TickStore(redis_client, FakeClock(NOW))
    for i in range(1, 11):
        await make_instrument(db_session, i)
        db_session.add(candle(i, date(2026, 10, 1), "100.00", "99.00"))
    await db_session.flush()

    statements: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    engine = db_session.get_bind().engine
    event.listen(engine, "before_cursor_execute", record)
    try:
        found = await last_known_quotes(db_session, store, list(range(1, 11)), as_of=AS_OF)
    finally:
        event.remove(engine, "before_cursor_execute", record)

    assert len(found) == 10
    selects = [s for s in statements if "candles_daily" in s.lower()]
    assert len(selects) == 1, f"expected one candle query, got {len(selects)}"


async def test_duplicate_ids_are_asked_for_once(db_session, redis_client) -> None:
    store = TickStore(redis_client, FakeClock(NOW))
    await make_instrument(db_session, 1)
    db_session.add(candle(1, date(2026, 10, 1), "1250.00", "1200.00"))
    await db_session.flush()

    found = await last_known_quotes(db_session, store, [1, 1, 1], as_of=AS_OF)
    assert set(found) == {1}
