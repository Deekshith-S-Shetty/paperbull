"""The Nifty 50 instrument row, and the guards that stop an index being traded.

M2d's Yahoo-sourced level ingest (`ingest_index_levels`) and everything that
tested it are gone: the benchmark reads the official NSE index close series
from `market_series` instead (`trading/benchmark.py`, M2d deferred note item
28), which retires the second copy and the 18:35 beat entry with it. What
remains here is the part the owner's ruling deliberately kept -- the
`AssetClass.NSE_INDEX` dimension and the exclusions built on it, which are
what stop an index reaching the order path, instrument search, the watchlist
or the rate-limited live poller.

`ensure_index_instrument` has no production caller any more, so no synthetic
'NIFTY 50' row is created in a running system. These tests are its only
callers, and they need it: the guards below are only worth anything against
a row that has actually been through Postgres (see
`test_an_order_on_the_loaded_index_instrument_is_refused`).
"""

from decimal import Decimal

import pytest
from sqlalchemy import func, select

from paperbull.market_data.indices import (
    _INDEX_SERIES,
    NIFTY50_SYMBOL,
    ensure_index_instrument,
)
from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.live.keymap import InstrumentKey, KeyMap
from paperbull.market_data.sessions import AssetClass
from paperbull.market_data.yf.adapter import yahoo_symbol
from paperbull.trading.enums import OrderSide, OrderType, Validity
from paperbull.trading.errors import OrderRejected
from paperbull.trading.validation import OrderContext, OrderRequest, validate


async def test_the_index_instrument_is_not_equity(db_session) -> None:
    index = await ensure_index_instrument(db_session)
    assert index.asset_class == AssetClass.NSE_INDEX


async def test_ensure_index_instrument_is_idempotent(db_session) -> None:
    # Calling it twice must neither duplicate the row nor fail -- there is
    # no unique constraint on `symbol` to lean on, so this is the test that
    # stands in for one.
    first = await ensure_index_instrument(db_session)
    second = await ensure_index_instrument(db_session)

    assert first.id == second.id
    count = await db_session.scalar(
        select(func.count()).select_from(Instrument).where(Instrument.symbol == NIFTY50_SYMBOL)
    )
    assert count == 1


async def test_the_index_is_excluded_from_the_yahoo_keymap(db_session) -> None:
    # The per-instrument live-polling path is rate-limited and keyed by
    # `KeyMap.yahoo_symbols()`, which builds `f"{symbol}.NS"` from an
    # instrument's symbol and series (market_data/live/keymap.py). No such
    # ticker exists for an index, and the index must never compete for that
    # path's rate budget -- a standing project constraint is not to trigger
    # upstream rate limiting. Built from the persisted row's own
    # `asset_class`, the way `load_keymap` builds it.
    index = await ensure_index_instrument(db_session)
    keymap = KeyMap(
        {index.id: InstrumentKey(index.id, index.symbol, index.series, None, index.asset_class)}
    )

    assert keymap.yahoo_symbols() == {}


async def test_the_exclusion_survives_a_regex_clean_index_symbol() -> None:
    # The finding this pins (M2d whole-branch review, F8): until the fix
    # wave the exclusion above held only because "NIFTY 50" contains a
    # space, which `yahoo_symbol()`'s safe-symbol pattern refuses. Measured
    # on that code, `yahoo_symbol("NIFTY50", "IDX")` returns "NIFTY50.NS" --
    # so a rename of the display name, or a second index whose name happens
    # to be regex-clean, would have put the index straight into the
    # rate-limited polling loop with a ticker that does not exist.
    #
    # The symbol here is deliberately one the regex *accepts*, so the only
    # thing that can keep it out of the map is the asset class. Reverting
    # `yahoo_symbols()` to its pre-fix form makes this fail with
    # {"NIFTY50.NS": 1}.
    assert yahoo_symbol("NIFTY50", _INDEX_SERIES) == "NIFTY50.NS"
    keymap = KeyMap({1: InstrumentKey(1, "NIFTY50", _INDEX_SERIES, None, AssetClass.NSE_INDEX)})

    assert keymap.yahoo_symbols() == {}


async def test_an_equity_still_reaches_the_yahoo_keymap() -> None:
    # The other half of the same guard: excluding by asset class must not
    # have emptied the map for the instruments the poller exists to serve.
    keymap = KeyMap({7: InstrumentKey(7, "RELIANCE", "EQ", None, AssetClass.NSE_EQUITY)})

    assert keymap.yahoo_symbols() == {"RELIANCE.NS": 7}


async def test_an_equity_with_an_unusable_symbol_is_still_skipped() -> None:
    # The regex guard, which the asset-class exclusion above *replaces as
    # the index's exclusion* but does not make redundant: an equity whose
    # symbol `yahoo_symbol()` cannot build a ticker from is skipped rather
    # than turned into a nonsense key the poller would then request.
    #
    # Covered here because the index no longer reaches that branch: before
    # the fix wave, "NIFTY 50" was what exercised it, and the asset-class
    # check now short-circuits ahead of it. Without this test, deleting
    # `yahoo_symbols()`'s try/except would pass the whole suite.
    keymap = KeyMap(
        {
            7: InstrumentKey(7, "RELIANCE", "EQ", None, AssetClass.NSE_EQUITY),
            8: InstrumentKey(8, "BAD SYMBOL", "EQ", None, AssetClass.NSE_EQUITY),
        }
    )

    assert keymap.yahoo_symbols() == {"RELIANCE.NS": 7}


async def test_an_order_on_the_loaded_index_instrument_is_refused(db_session) -> None:
    # Carried item C2 (Task 1's review), and the reason
    # `ensure_index_instrument` is still worth keeping: changing validate()'s
    # refusal from `asset_class == AssetClass.NSE_INDEX` to `asset_class is
    # ...` passed the entire suite at the time, because the only existing
    # coverage built its instrument in memory with `instrument()`
    # (test_validation.py), where the asset_class string and the AssetClass
    # constant are the same interned object -- `==` and `is` could not be
    # told apart there. This is the only place in the suite that can persist
    # an NSE_INDEX instrument to Postgres, so it asserts the refusal against
    # a genuinely reloaded row: a value that round-tripped through the
    # database is a distinct string object from the module-level constant, so
    # `is` fails where `==` holds. Applying the `is` mutation to validate()
    # makes this test fail.
    await ensure_index_instrument(db_session)
    await db_session.commit()
    reloaded = await db_session.scalar(
        select(Instrument).where(Instrument.symbol == NIFTY50_SYMBOL)
    )
    assert reloaded is not None

    request = OrderRequest(
        instrument_id=reloaded.id,
        side=OrderSide.BUY,
        type=OrderType.MARKET,
        qty=Decimal("1"),
        limit_price=None,
        validity=Validity.DAY,
    )
    context = OrderContext(
        instrument=reloaded,
        market_open=True,
        holding_qty=Decimal("0"),
        available_cash=Decimal("1000000.00"),
        estimated_price=Decimal("24850.00"),
        estimated_charges=Decimal("0.00"),
        adv_20d=None,
    )
    with pytest.raises(OrderRejected, match="cannot be traded"):
        validate(request, context)
