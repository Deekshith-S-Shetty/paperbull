"""The Nifty 50 as an *instrument* row, and why one is not tradeable (spec 4.5).

**This module no longer feeds the benchmark, and nothing in `src/` calls it.**
M2d ingested the Nifty 50's daily levels here from Yahoo's `^NSEI` into
`candles_daily` on an 18:35 tick, and `trading/benchmark.py` read them back.
That was a second copy of a series the project already ingests officially:
`sync_market_series` (`market_data/jobs.py`) parses NSE's own index close
file into `market_series` under `keys.NIFTY_50`, at 19:00 with a 21:30
retry, with full OHLC, across six indices plus India VIX. The benchmark now
reads that, so the Yahoo ingest, its beat entry and its job wrapper are
gone -- and with them a daily third-party request and the permanent hole a
missed 18:35 tick left in the chart. See the M2d deferred note, items 28
and 32.

What survives is the description of the row itself, because the *asset
class* is not going away and neither are the guards that stop an index
being traded (`validate()`, `execute_fill`, `InstrumentsService.search`,
the watchlist, and `KeyMap.yahoo_symbols()`). An index is not a security,
so two of an instrument's columns describe things it does not have, and
these are the honest placeholders rather than borrowed equity values:

* `isin` -- `NO-ISIN-IDX` cannot collide with a real ISIN (a real one is
  only ever letters and digits; the hyphens make that structurally
  impossible), and is the same placeholder Task 1 used when it taught
  `validate()` to refuse an index order (see `tests/trading/test_validation.py`).
* `series` -- `IDX` is not an NSE series code, for the same reason.

Because nothing calls `ensure_index_instrument` any more, no synthetic
`'NIFTY 50'` row is created at all: `/system/status`'s `instruments` count
is the tradeable universe again, and `candles_daily` holds equities only.
The guards are not thereby pointless -- `market_data/upstox/instruments.py`
already parses the `NSE_INDEX` segment of the Upstox dump into
`UpstoxUniverse.indices`, so an index instrument is one writer away from
existing on a path this module never owned, and the guards cost nothing
while that writer does not exist.

The index must never reach the per-instrument live-polling path: that path
is rate-limited and keyed by `KeyMap.yahoo_symbols()`
(`market_data/live/keymap.py`), which skips any instrument whose
`asset_class` is `NSE_INDEX`. That is the exclusion, and it is deliberate:
an index has no `.NS` ticker to poll, so polling one would burn the rate
budget on a symbol that does not exist.

`yahoo_symbol()`'s `_SAFE_SYMBOL` pattern (`market_data/yf/adapter.py`)
*also* refuses `NIFTY50_SYMBOL`, because it contains a space -- but that is
a guard against unusable symbols, not an asset-class decision, and it was
the only thing keeping the index out until the M2d fix wave. Renaming the
index to "NIFTY50", or adding a second index whose display name happens to
be regex-clean, would have put it straight into the polling loop. See
`tests/market_data/test_indices.py`.
"""

from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.sessions import AssetClass

NIFTY50_SYMBOL = "NIFTY 50"

# See the module docstring: an index has no real ISIN or series, so these
# are honest placeholders rather than borrowed equity values, and the exact
# values Task 1 already established for the same reason.
_INDEX_ISIN = "NO-ISIN-IDX"
_INDEX_SERIES = "IDX"


async def ensure_index_instrument(session: AsyncSession) -> Instrument:
    """Fetch-or-create the Nifty 50 instrument row, keyed on its symbol.

    Not a database-enforced upsert (`symbol` carries no unique constraint,
    unlike `isin`) -- safe anyway, the same way `ensure_from_bhavcopy`
    (`market_data/instruments/service.py`) is: one caller runs this, never
    several at once, so there is no concurrent writer for a unique index to
    arbitrate between.

    **No production caller remains** (see the module docstring). Every
    caller today is a test that needs a persisted `NSE_INDEX` instrument in
    order to exercise one of the guards that refuse to trade, search,
    watchlist or poll one -- which is exactly the kind of row no production
    path currently writes, and precisely why the guards are tested against
    a row reloaded from Postgres rather than a hand-built one (M2d deferred
    note, item 7: `==` and `is` are indistinguishable against an interned
    literal built in the same process).
    """
    existing = await session.scalar(select(Instrument).where(Instrument.symbol == NIFTY50_SYMBOL))
    if existing is not None:
        return existing

    # No `Clock` in the signature, so this reaches for wall-clock time
    # directly, exactly as `platform.clock.SystemClock` would.
    now = datetime.now(UTC)
    instrument = Instrument(
        isin=_INDEX_ISIN,
        symbol=NIFTY50_SYMBOL,
        name="Nifty 50 Index",
        series=_INDEX_SERIES,
        symbol_as_of=now.date(),
        created_at=now,
        updated_at=now,
        asset_class=AssetClass.NSE_INDEX,
    )
    session.add(instrument)
    await session.flush()
    return instrument
