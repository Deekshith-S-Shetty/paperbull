from datetime import UTC, date, datetime
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.live.replay import ReplaySource
from paperbull.platform.clock import FakeClock

# The static protocol-conformance guard (ReplaySource satisfies
# LiveQuoteSource) lives in paperbull/market_data/live/replay.py itself,
# not here: pyproject.toml's mypy `packages = ["paperbull"]` means the
# project's `uv run mypy` gate does not type-check tests/ at all, so a
# TYPE_CHECKING-only guard placed in a test file is never actually verified
# by that gate (confirmed by injecting a deliberate type error into this
# file and re-running `uv run mypy`: it reported no issues).

NOW = datetime(2026, 9, 11, 9, 45, tzinfo=UTC)


# No shared instrument/candle factory exists yet in this test package (there is
# no tests/market_data/factories.py) -- these are minimal local stand-ins for
# the brief's `make_instrument`/`make_candle` helpers, scoped to this module.
# They commit (rather than just flush) because ReplaySource reads through the
# separate `db_sessionmaker` connection, which only sees committed rows.
async def _make_instrument(session: AsyncSession, *, symbol: str, isin: str) -> Instrument:
    instrument = Instrument(
        isin=isin,
        symbol=symbol,
        name=symbol,
        series="EQ",
        symbol_as_of=date(2026, 9, 10),
        created_at=NOW,
        updated_at=NOW,
    )
    session.add(instrument)
    await session.flush()
    return instrument


async def _make_candle(
    session: AsyncSession,
    instrument_id: int,
    trade_date: str,
    *,
    open: str,
    high: str,
    low: str,
    close: str,
) -> CandleDaily:
    candle = CandleDaily(
        instrument_id=instrument_id,
        trade_date=date.fromisoformat(trade_date),
        open=Decimal(open),
        high=Decimal(high),
        low=Decimal(low),
        close=Decimal(close),
        prev_close=Decimal(open),
        volume=0,
        turnover=Decimal("0"),
        source="test",
    )
    session.add(candle)
    await session.commit()
    return candle


async def test_quotes_stay_inside_the_days_range(
    db_sessionmaker: async_sessionmaker[AsyncSession], db_session: AsyncSession
) -> None:
    inst = await _make_instrument(db_session, symbol="RELIANCE", isin="INE002A01018")
    await _make_candle(
        db_session, inst.id, "2026-09-10", open="1260", high="1275", low="1250", close="1266"
    )
    source = ReplaySource(db_sessionmaker, FakeClock(NOW), seed=7)
    seen: list[Decimal] = []
    for _ in range(50):
        quotes = await source.quotes([inst.id])
        assert len(quotes) == 1
        seen.append(quotes[0].last_price)
    assert all(Decimal("1250") <= price <= Decimal("1275") for price in seen)
    assert len(set(seen)) > 1, "replay must actually move the price"


async def test_replay_is_deterministic_for_a_seed(
    db_sessionmaker: async_sessionmaker[AsyncSession], db_session: AsyncSession
) -> None:
    inst = await _make_instrument(db_session, symbol="INFY", isin="INE009A01021")
    await _make_candle(
        db_session, inst.id, "2026-09-10", open="1030", high="1046", low="1027", close="1036"
    )
    first = [
        (await ReplaySource(db_sessionmaker, FakeClock(NOW), seed=42).quotes([inst.id]))[
            0
        ].last_price
        for _ in range(3)
    ]
    second = [
        (await ReplaySource(db_sessionmaker, FakeClock(NOW), seed=42).quotes([inst.id]))[
            0
        ].last_price
        for _ in range(3)
    ]
    assert first == second


async def test_quotes_are_labelled_delayed(
    db_sessionmaker: async_sessionmaker[AsyncSession], db_session: AsyncSession
) -> None:
    inst = await _make_instrument(db_session, symbol="TCS", isin="INE467B01029")
    await _make_candle(
        db_session, inst.id, "2026-09-10", open="3000", high="3050", low="2990", close="3020"
    )
    [quote] = await ReplaySource(db_sessionmaker, FakeClock(NOW)).quotes([inst.id])
    assert quote.source == "replay" and quote.mode == "delayed"
    assert quote.close_price == Decimal("3020.0000") and quote.ts == NOW


async def test_unknown_instrument_yields_nothing(
    db_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    assert await ReplaySource(db_sessionmaker, FakeClock(NOW)).quotes([999_999]) == []
