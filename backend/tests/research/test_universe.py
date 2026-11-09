from datetime import UTC, date, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.instruments.models import Instrument, InstrumentSymbolChange
from paperbull.market_data.sessions import AssetClass
from paperbull.research.universe import universe_at

NOW = datetime(2026, 11, 1, 9, 0, tzinfo=UTC)


# No shared instrument factory exists in this test package (there is no
# tests/research/factories.py) -- this is a minimal local stand-in for the
# brief's `make_instrument`, scoped to this module, matching the pattern used
# in tests/market_data/test_candle_queries.py and tests/trading/test_schema.py.
async def make_instrument(
    db_session: AsyncSession,
    *,
    symbol: str,
    isin: str,
    asset_class: str = AssetClass.NSE_EQUITY,
    symbol_as_of: date = date(2026, 1, 1),
) -> Instrument:
    instrument = Instrument(
        isin=isin,
        symbol=symbol,
        name=symbol,
        series="EQ",
        symbol_as_of=symbol_as_of,
        asset_class=asset_class,
        created_at=NOW,
        updated_at=NOW,
    )
    db_session.add(instrument)
    await db_session.flush()
    return instrument


async def test_a_since_delisted_instrument_is_in_a_historical_universe(
    db_session: AsyncSession,
) -> None:
    """Survivorship bias, made impossible rather than unlikely.

    An instrument suspended *today* still existed at `as_of`, and excluding
    it is how a backtest quietly drops its losers.
    """
    live = await make_instrument(db_session, symbol="ALIVE", isin="INEALIVE001")
    gone = await make_instrument(db_session, symbol="GONE", isin="INEGONE0001")
    gone.is_suspended = True
    await db_session.commit()

    members = await universe_at(db_session, date(2026, 10, 1))
    ids = {m.instrument_id for m in members}
    assert live.id in ids
    assert gone.id in ids, "a since-suspended instrument was dropped from history"


async def test_the_symbol_is_the_one_in_use_at_that_date(db_session: AsyncSession) -> None:
    """The rename log, not the current `symbol`, decides the historical name.

    RENAMEDCO was ORIGCO until the rename on 2026-09-01 (logged in
    `InstrumentSymbolChange`, exactly as `InstrumentsService._rename` writes
    it). A query for a date before the rename must see ORIGCO -- printing
    today's name here would be a company that was renamed showing up under a
    name it had not yet adopted on that historical date.
    """
    inst = await make_instrument(
        db_session,
        symbol="RENAMEDCO",
        isin="INERENAME01",
        symbol_as_of=date(2026, 9, 1),
    )
    db_session.add(
        InstrumentSymbolChange(
            instrument_id=inst.id,
            old_symbol="ORIGCO",
            new_symbol="RENAMEDCO",
            changed_on=date(2026, 9, 1),
        )
    )
    await db_session.commit()

    before = await universe_at(db_session, date(2026, 8, 15))
    by_id_before = {m.instrument_id: m for m in before}
    assert by_id_before[inst.id].symbol == "ORIGCO", "today's name leaked backwards past the rename"

    after = await universe_at(db_session, date(2026, 9, 15))
    by_id_after = {m.instrument_id: m for m in after}
    assert by_id_after[inst.id].symbol == "RENAMEDCO"


async def test_symbol_as_of_alone_does_not_blank_an_unrenamed_symbol(
    db_session: AsyncSession,
) -> None:
    """`symbol_as_of` is bumped by every sync, not only by a rename

    (`InstrumentsService.sync_equity_master` advances it unconditionally once
    `as_of > symbol_as_of`, rename or not). So `as_of < symbol_as_of` alone is
    not proof a rename happened before `as_of`. Absent any logged
    `InstrumentSymbolChange`, the current `symbol` is the only truth there
    is, and must still be returned -- not blanked or dropped just because
    `symbol_as_of` sits in the future relative to `as_of`.
    """
    inst = await make_instrument(
        db_session,
        symbol="STABLECO",
        isin="INESTABLE01",
        symbol_as_of=date(2026, 12, 31),
    )
    await db_session.commit()

    members = await universe_at(db_session, date(2026, 10, 1))
    by_id = {m.instrument_id: m for m in members}
    assert by_id[inst.id].symbol == "STABLECO"


async def test_an_index_is_not_in_the_tradeable_universe(db_session: AsyncSession) -> None:
    """An index is not tradeable -- a global constraint, not specific to this
    query: four other call sites guard the same fact (order validation,
    `execute_fill`, instrument search, the watchlist).
    """
    equity = await make_instrument(db_session, symbol="EQUITYCO", isin="INEEQUITY1")
    index = await make_instrument(
        db_session, symbol="NIFTY 50", isin="ININDEX001", asset_class=AssetClass.NSE_INDEX
    )
    await db_session.commit()

    members = await universe_at(db_session, date(2026, 10, 1))
    ids = {m.instrument_id for m in members}
    assert equity.id in ids
    assert index.id not in ids
