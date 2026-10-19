"""The Nifty 50 as an instrument, and its daily levels (spec 4.5).

An index is not a security: the NSE bhavcopy is equity-only and never
carries it, so its levels come from a different source (Yahoo's `^NSEI`,
fetched once a day for this one symbol) and its instrument row carries
placeholders rather than borrowed equity values, because two of its
columns describe things an index does not have:

* `isin` -- `NO-ISIN-IDX` cannot collide with a real ISIN (a real one is
  only ever letters and digits; the hyphens make that structurally
  impossible), and is the same placeholder Task 1 used when it taught
  `validate()` to refuse an index order (see `tests/trading/test_validation.py`).
* `series` -- `IDX` is not an NSE series code, for the same reason.

The index must never reach the per-instrument live-polling path: that path
is rate-limited and keyed by `KeyMapLoader.yahoo_symbols()`
(`market_data/live/keymap.py`), which builds `f"{symbol}.NS"` from an
instrument's symbol and series. `NIFTY50_SYMBOL` contains a space, which
`yahoo_symbol()`'s `_SAFE_SYMBOL` pattern (`market_data/yf/adapter.py`)
rejects outright -- so the index is excluded from that map structurally,
not by convention. `tests/market_data/test_indices.py` pins this.
"""

from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Protocol

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.candles.ingest import upsert_daily_candles
from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.sessions import AssetClass
from paperbull.market_data.sources.protocols import IntradayCandle

NIFTY50_SYMBOL = "NIFTY 50"
NIFTY50_YAHOO = "^NSEI"

# See the module docstring: an index has no real ISIN or series, so these
# are honest placeholders rather than borrowed equity values, and the exact
# values Task 1 already established for the same reason.
_INDEX_ISIN = "NO-ISIN-IDX"
_INDEX_SERIES = "IDX"
_LEVEL = Decimal("0.0001")  # candles_daily.{open,high,low,close,prev_close} is NUMERIC(14,4)


class DailyLevelsSource(Protocol):
    """What `ingest_index_levels` needs from an adapter -- nothing more.

    `YFinanceAdapter` (`market_data/yf/adapter.py`) satisfies this
    structurally, as does `FakeYFinance` in the test suite: this project's
    constraint against real network calls in tests needs a fake that is not
    the real class, and a `Protocol` lets both stand in without either
    inheriting from the other.
    """

    name: str

    async def daily_candles(self, symbol: str, start: date, end: date) -> list[IntradayCandle]: ...


def _quantize(value: Decimal) -> Decimal:
    # Money and index levels are Decimal end to end with explicit
    # ROUND_HALF_UP (never float, and never Python's ROUND_HALF_EVEN
    # default) -- this is the one place that rule is applied for every
    # level this module stores, so it cannot be gotten right in one field
    # and missed in another.
    return value.quantize(_LEVEL, rounding=ROUND_HALF_UP)


async def ensure_index_instrument(session: AsyncSession) -> Instrument:
    """Fetch-or-create the Nifty 50 instrument row, keyed on its symbol.

    Not a database-enforced upsert (`symbol` carries no unique constraint,
    unlike `isin`) -- safe anyway, the same way `ensure_from_bhavcopy`
    (`market_data/instruments/service.py`) is: one ingestion job runs this,
    never several at once, so there is no concurrent writer for a unique
    index to arbitrate between.
    """
    existing = await session.scalar(select(Instrument).where(Instrument.symbol == NIFTY50_SYMBOL))
    if existing is not None:
        return existing

    # `ensure_index_instrument`'s signature is fixed by this task's
    # interface contract to take only `session` -- there is no `Clock` to
    # take a timestamp from, so this reaches for wall-clock time directly,
    # exactly as `platform.clock.SystemClock` would.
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


async def ingest_index_levels(
    session: AsyncSession,
    adapter: DailyLevelsSource,
    *,
    start: date,
    end: date,
) -> int:
    """Fetch the index's daily levels for `[start, end]` and store them.

    One symbol, once a day, through the same `candles_daily` upsert the
    equity bhavcopy path uses (`upsert_daily_candles`,
    `market_data/candles/ingest.py`) -- so a retried run updates each day's
    row rather than duplicating it (spec 9.1), exactly as a bhavcopy
    re-ingest does.
    """
    index = await ensure_index_instrument(session)
    candles = await adapter.daily_candles(NIFTY50_YAHOO, start, end)
    if not candles:
        return 0

    earliest = candles[0].ts.date()
    # `prev_close` is a bhavcopy concept -- NSE publishes it directly, but
    # yfinance's daily bar does not. The close of the trading day
    # immediately before this one is this row's honest substitute for it:
    # taken from the candle immediately before it in this same batch, or,
    # for the batch's first candle, from the latest close already stored
    # for a day before `start`.
    previous_close = await session.scalar(
        select(CandleDaily.close)
        .where(CandleDaily.instrument_id == index.id, CandleDaily.trade_date < earliest)
        .order_by(CandleDaily.trade_date.desc())
        .limit(1)
    )

    rows: list[dict[str, Any]] = []
    for candle in candles:
        close = _quantize(candle.close)
        rows.append(
            {
                "instrument_id": index.id,
                "trade_date": candle.ts.date(),
                "open": _quantize(candle.open),
                "high": _quantize(candle.high),
                "low": _quantize(candle.low),
                "close": close,
                # Only the batch's very first row -- this instrument's
                # first stored day ever -- can land here with no genuine
                # prior close at all; the day's own close is used rather
                # than inventing one.
                "prev_close": _quantize(previous_close) if previous_close is not None else close,
                "volume": candle.volume,
                # An index is not a traded security -- nobody buys "one
                # unit" of the Nifty 50 on the cash market -- so it has no
                # turnover in rupees. Zero states that plainly, rather than
                # deriving a number (close * volume, say) that would look
                # like a real traded value but is not.
                "turnover": Decimal("0.00"),
                "trades": None,
                "delivery_qty": None,
                "delivery_pct": None,
                "source": adapter.name,
            }
        )
        previous_close = candle.close

    await upsert_daily_candles(session, rows)
    return len(rows)
