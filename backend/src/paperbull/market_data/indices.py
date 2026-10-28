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

import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Protocol

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.candles.ingest import upsert_daily_candles
from paperbull.market_data.candles.models import CandleDaily, QuarantinedRow
from paperbull.market_data.candles.validation import flag_reason, rejection_reason
from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.sessions import AssetClass
from paperbull.market_data.sources.protocols import IntradayCandle
from paperbull.platform.clock import Clock

log = logging.getLogger("paperbull.market_data.indices")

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


@dataclass(frozen=True)
class _IndexBar:
    """One day's levels, in the shape `candles/validation.py` validates.

    Satisfies `PricedBar` structurally so the index's levels go through the
    *same* §3.5 checks the bhavcopy's rows do, rather than a second copy of
    them written here. `IntradayCandle` cannot be passed directly because it
    carries no `prev_close` -- that figure is derived below, and the flag
    check needs it.
    """

    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    prev_close: Decimal
    volume: int


def _quantize(value: Decimal) -> Decimal:
    # Money and index levels are Decimal end to end with explicit
    # ROUND_HALF_UP (never float, and never Python's ROUND_HALF_EVEN
    # default) -- this is the one place that rule is applied for every
    # level this module stores, so it cannot be gotten right in one field
    # and missed in another.
    return value.quantize(_LEVEL, rounding=ROUND_HALF_UP)


def _quarantined(
    source: str, day: date, kind: str, reason: str, bar: _IndexBar, now: datetime
) -> dict[str, Any]:
    """One `quarantined_rows` row, in the same shape `ingest_day` writes.

    `isin` is the index's placeholder rather than `None`: the column is
    nullable only for a bhavcopy row too malformed to read an ISIN out of,
    and this row's instrument is never in doubt.
    """
    return {
        "source": source,
        "trade_date": day,
        "isin": _INDEX_ISIN,
        "kind": kind,
        "reason": reason,
        "payload": {
            "symbol": NIFTY50_SYMBOL,
            "yahoo_symbol": NIFTY50_YAHOO,
            "trade_date": day.isoformat(),
            "open": str(bar.open),
            "high": str(bar.high),
            "low": str(bar.low),
            "close": str(bar.close),
            "prev_close": str(bar.prev_close),
            "volume": bar.volume,
        },
        "created_at": now,
    }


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
    clock: Clock,
) -> int:
    """Fetch the index's daily levels for `[start, end]` and store them.

    One symbol, once a day, through the same `candles_daily` upsert the
    equity bhavcopy path uses (`upsert_daily_candles`,
    `market_data/candles/ingest.py`) -- so a retried run updates each day's
    row rather than duplicating it (spec 9.1), exactly as a bhavcopy
    re-ingest does.

    And through the same §3.5 validation: `rejection_reason` and
    `flag_reason` (`market_data/candles/validation.py`) are the bhavcopy
    path's own checks, applied here to the same `PricedBar` shape. A bar
    that fails them is quarantined and **not** stored, exactly as a
    bhavcopy row is; a bar that merely moved a lot is stored *and*
    recorded as flagged. Until the M2d fix wave this path applied neither,
    and would store `high=1, low=999, close=0` without comment -- which the
    benchmark then divided by.

    Returns the number of levels actually stored, so a run that rejected
    everything reports `0` rather than the number of bars fetched.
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

    now = clock.now()
    rows: list[dict[str, Any]] = []
    quarantine: list[dict[str, Any]] = []
    for candle in candles:
        close = _quantize(candle.close)
        bar = _IndexBar(
            open=_quantize(candle.open),
            high=_quantize(candle.high),
            low=_quantize(candle.low),
            close=close,
            # Only the batch's very first row -- this instrument's first
            # stored day ever -- can land here with no genuine prior close
            # at all; the day's own close is used rather than inventing one.
            prev_close=_quantize(previous_close) if previous_close is not None else close,
            volume=candle.volume,
        )
        day = candle.ts.date()
        if (reason := rejection_reason(bar)) is not None:
            quarantine.append(_quarantined(adapter.name, day, "rejected", reason, bar, now))
            # `previous_close` deliberately does *not* advance: tomorrow's
            # `prev_close` must be the last close actually stored, never a
            # level this run refused to store.
            continue
        if (flag := flag_reason(bar)) is not None:
            quarantine.append(_quarantined(adapter.name, day, "flagged", flag, bar, now))
        rows.append(
            {
                "instrument_id": index.id,
                "trade_date": day,
                "open": bar.open,
                "high": bar.high,
                "low": bar.low,
                "close": bar.close,
                "prev_close": bar.prev_close,
                "volume": bar.volume,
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

    # Scoped to this instrument's own rows, not to `(source, trade_date)` the
    # way the bhavcopy path clears its day: "yfinance" is also
    # `sync_global_cues`'s source name, and a broader delete here would
    # reclaim rows this function never wrote. A re-run therefore replaces
    # the index's own verdict for each day rather than stacking a second
    # copy of it (spec 9.1).
    if days := sorted({candle.ts.date() for candle in candles}):
        await session.execute(
            delete(QuarantinedRow).where(
                QuarantinedRow.source == adapter.name,
                QuarantinedRow.isin == _INDEX_ISIN,
                QuarantinedRow.trade_date.in_(days),
            )
        )
    if quarantine:
        await session.execute(insert(QuarantinedRow).values(quarantine))
        log.warning(
            "index levels: %s of %s bars quarantined for %s..%s",
            len(quarantine),
            len(candles),
            start,
            end,
        )
    await upsert_daily_candles(session, rows)
    return len(rows)
