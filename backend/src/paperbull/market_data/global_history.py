"""Historical global cues, and the per-ticker table that says when a bar closed.

**Why this exists.** `global:*` holds only about two months (M3b pre-flight
1): the nightly `sync_global_cues` has run since early October 2026, and
nothing has ever backfilled it. Pre-flight note
`2026-11-25-m3b-preflight-decisions.md` measured that `yf.download` serves
all five tickers (`keys.GLOBAL_TICKERS`) from 2016-11-01, so this module
walks that history and upserts it (Ruling R-O), fixing the same defect in
the nightly job at the same time.

**The defect this fixes (pre-flight 3).** `sync_global_cues` used to take
`candles[-1]` from a 7-day window and store it unconditionally. For a
ticker whose *trading week*, not trading day, the newest bar can be dated on
a day that has not finished trading yet when the job runs -- measured: the
Monday 2026-11-16 `global:usdinr` row carried `updated_at` 07:27 IST Monday,
with only about two hours of that week's trading in it, and nothing ever
revised it. The fix (and this backfill) never write a bar until
`bar_closed_before` says its close instant has passed.

**`GLOBAL_BAR_CLOSE`, measured (Step 0, this task).** One `yf.Ticker(...).
history(period="1mo", interval="1d")` call per ticker (five requests), read
with its own timezone intact (`yf.download` strips it; `Ticker.history` does
not):

| ticker | tz | what the bar date denotes |
|---|---|---|
| `^GSPC`, `^IXIC` | `America/New_York` | session closed 16:00 that date |
| `^TNX` | `America/Chicago` | treated like the other US tickers: 16:00 `America/New_York` |
| `INR=X`, `BZ=F` | `Europe/London` / `NY` | **not** "closed that date" -- see below |

A follow-up intraday probe (`INR=X`, `period="5d", interval="1h"`, a sixth
request) showed the daily bar dated **Sunday 2026-11-29** carrying the exact
value of the last hourly bar on **Friday 2026-11-27 22:00 UTC**, frozen
through the weekend. FX (and, by the same mechanism, Brent futures) trades a
week that *opens* Sunday evening New York and runs to Friday evening New
York, and yfinance labels that whole week's first, still-updating bar with
the **Sunday** it opened -- which is exactly pre-flight 3's "7 Saturdays and
6 Sundays in `usdinr`'s 45 rows" and "6 Sundays in `brent`'s 39". A
weekend-dated bar for these two tickers is therefore never closed on its own
date; it is still the in-progress bar for the week ahead.

**Ruling T2-R1 (conservative close, no confident minute-level pin).** Exactly
when `INR=X` and `BZ=F` close each trading day was not pinned with
confidence from the six-request probe above -- FX and Brent trade nearly
continuously, and the daily bar boundary yfinance uses was not independently
verified against an exchange calendar. Per the plan's own instruction ("if
the mapping cannot be pinned with confidence, take the conservative one,
which uses the bar later"), both tickers are mapped to **17:00
`America/New_York`** -- one hour after the US cash close used for the other
three tickers, rather than the equities' own 16:00 -- and a bar dated
Saturday or Sunday rolls forward to the **next weekday** before that hour is
applied (`GLOBAL_BAR_CLOSE`'s `weekend_rolls_forward`). **Cost if wrong:** a
bar is written later than it strictly needed to be (never earlier), so the
Dashboard's global cues can lag by part of a day longer than the true close
would allow. It can never admit an in-progress bar, which is the failure
pre-flight 3 found.

**Upserts** (`upsert_points`, `source="yfinance"`, Ruling R-O): the nightly
rows this backfill would replace are *partial snapshots from the same
source*, not a higher authority's data, so there is no insert-only row to
protect here the way there is for PCR. `backfill_global`'s summary reports,
per ticker, how many stored rows actually changed value and the largest
difference -- visible, not silently overwritten.

**The yfinance exclusive-`end` trap.** `YFinanceAdapter.daily_candles`
passes `end` straight to `yf.download`, which treats it as exclusive. This
module always requests one day past the caller's `end` so the last settled
day is not silently dropped.

**Pacing.** One `daily_candles` call per ticker per run (five requests for
the whole ten-year history), matching the one-request-per-ticker rule
`sync_global_cues` already follows. No concurrency.

**Per-ticker isolation and incremental commit (fix round, review Finding 1).**
Each ticker is fetched, diffed and (if `write`) upserted **inside its own
loop iteration**, matching the nightly `sync_global_cues`'s own
`try/except Exception: continue` -- the identical property this task's
nightly fix already relies on. So a ticker whose `daily_candles` call raises
(a network failure, a bad symbol) is recorded in its own `TickerSummary`
(`error` set, `offered=0`) and skipped, and critically, the four tickers
already written before it failed **stay written**: nothing is undone, and
the failing ticker's five-request budget is the only one worth re-running.

**Ruling T2-R4 (fix round).** `bar_closed_before`'s `GLOBAL_BAR_CLOSE[ticker]`
lookup sits *inside* the same per-ticker `try/except` as the fetch, in both
this function and `jobs.sync_global_cues`, rather than being left to
document-but-not-guard. `GLOBAL_TICKERS` (`series/keys.py`) and
`GLOBAL_BAR_CLOSE` (here) are separately maintained and today hold exactly
the same five keys (tested), so the `KeyError` an unlisted ticker would
raise cannot fire yet. Guarding it anyway costs one line already inside an
existing `try` block, and buys the same property every other per-ticker
failure already has: one bad entry is isolated, not a crash. **Cost if
wrong:** none found -- the alternative (leaving it unguarded and
documenting the gap) risks exactly the failure mode this task's own nightly
fix exists to prevent, for a registry-drift bug that is cheap to guard
against now and easy to forget to guard against later.
"""

import argparse
import asyncio
import logging
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Protocol
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.config import get_settings
from paperbull.market_data.series import keys
from paperbull.market_data.series.repository import SeriesPoint, load_series, upsert_points
from paperbull.market_data.sources.protocols import IntradayCandle
from paperbull.market_data.yf.adapter import YFinanceAdapter
from paperbull.platform.clock import Clock, SystemClock
from paperbull.platform.db import make_engine, make_sessionmaker
from paperbull.platform.logging import configure_logging

log = logging.getLogger("paperbull.market_data.global_history")

SOURCE = "yfinance"

#: Measured reachable depth for all five tickers (pre-flight note,
#: 2026-11-25): `yf.download([...], start="2016-11-01")` returns daily
#: closes for every one of `keys.GLOBAL_TICKERS` from this date.
DEFAULT_START = date(2016, 11, 1)


@dataclass(frozen=True)
class BarClose:
    #: IANA zone the close hour below is expressed in.
    tz: str
    hour: int
    minute: int = 0
    #: `INR=X` and `BZ=F` bars dated a Saturday or Sunday are still the
    #: in-progress bar for the week ahead (module docstring) -- their close
    #: instant is the *next* weekday's close, never the weekend date's own.
    weekend_rolls_forward: bool = False


#: Per-ticker close-instant mapping (Step 0's measurement; see the module
#: docstring and Ruling T2-R1 for `INR=X` / `BZ=F`'s conservative choice).
GLOBAL_BAR_CLOSE: dict[str, BarClose] = {
    "^GSPC": BarClose("America/New_York", 16),
    "^IXIC": BarClose("America/New_York", 16),
    "^TNX": BarClose("America/New_York", 16),
    "INR=X": BarClose("America/New_York", 17, weekend_rolls_forward=True),
    "BZ=F": BarClose("America/New_York", 17, weekend_rolls_forward=True),
}


def bar_closed_before(ticker: str, bar_date: date, instant: datetime) -> bool:
    """Has the bar dated `bar_date` for `ticker` closed by `instant`?

    `instant` must be timezone-aware; `GLOBAL_BAR_CLOSE[ticker]` is looked up
    directly, so an unlisted ticker is a `KeyError` rather than a silent
    "always closed".
    """
    spec = GLOBAL_BAR_CLOSE[ticker]
    close_date = bar_date
    if spec.weekend_rolls_forward:
        while close_date.weekday() >= 5:
            close_date += timedelta(days=1)
    close_time = time(spec.hour, spec.minute, tzinfo=ZoneInfo(spec.tz))
    close_instant = datetime.combine(close_date, close_time)
    return close_instant <= instant


class DailyCandleSource(Protocol):
    async def daily_candles(self, symbol: str, start: date, end: date) -> list[IntradayCandle]: ...


@dataclass(frozen=True)
class TickerSummary:
    #: Closed bars this run considered writing for this ticker.
    offered: int
    #: Of those, how many differed from what was already stored.
    changed: int
    #: The largest |new - stored| among the changed rows. `None` if none
    #: changed (including "nothing was stored yet for any of them").
    max_diff: Decimal | None
    #: `str(exc)` if fetching this ticker raised -- `offered`/`changed` are
    #: then `0` and `max_diff` is `None`, same as "nothing closed yet". The
    #: other tickers' summaries and writes are unaffected (module docstring).
    error: str | None = None


@dataclass(frozen=True)
class GlobalSummary:
    per_ticker: dict[str, TickerSummary]


async def backfill_global(
    session: AsyncSession,
    yahoo: DailyCandleSource,
    *,
    start: date,
    end: date,
    clock: Clock,
    write: bool,
) -> GlobalSummary:
    """Fetch `[start, end]` for every ticker in `keys.GLOBAL_TICKERS`, keep
    only bars that have closed by now, and (if `write`) upsert them.

    **Each ticker is fetched and (if `write`) upserted independently** --
    the per-ticker `try/except Exception` below is the same shape
    `sync_global_cues` already uses, and for the same reason: a ticker whose
    fetch raises is recorded as a failure in its own `TickerSummary` and
    skipped, but the tickers already written before it are not undone, and
    a ticker already written is not re-upserted just because a later one
    failed.

    `end` is widened by one day before being passed to `daily_candles`,
    because `yfinance` treats its own `end` as exclusive (module docstring).
    """
    if start > end:
        raise ValueError(f"start {start} is after end {end}")
    now = clock.now()
    per_ticker: dict[str, TickerSummary] = {}

    for ticker, key in keys.GLOBAL_TICKERS.items():
        try:
            candles = await yahoo.daily_candles(ticker, start, end + timedelta(days=1))
            closed = [c for c in candles if bar_closed_before(ticker, c.ts.date(), now)]
        except Exception as exc:
            log.warning("global history fetch failed for %s", ticker, exc_info=True)
            per_ticker[ticker] = TickerSummary(0, 0, None, error=str(exc))
            continue

        if not closed:
            per_ticker[ticker] = TickerSummary(0, 0, None)
            continue

        stored = await load_series(session, [key], start, end)
        stored_by_day = {row.trade_date: row.value for row in stored.get(key, [])}
        diffs = [
            abs(c.close - stored_by_day[c.ts.date()])
            for c in closed
            if c.ts.date() in stored_by_day and stored_by_day[c.ts.date()] != c.close
        ]
        per_ticker[ticker] = TickerSummary(len(closed), len(diffs), max(diffs) if diffs else None)

        if write:
            ticker_points = [
                SeriesPoint(key, c.ts.date(), c.close, c.open, c.high, c.low) for c in closed
            ]
            await upsert_points(session, ticker_points, source=SOURCE, clock=clock)

    return GlobalSummary(per_ticker)


async def _main(start: date, end: date, *, write: bool) -> None:
    settings = get_settings()
    clock = SystemClock()
    yahoo = YFinanceAdapter(clock=clock)
    engine = make_engine(settings.database_url)
    try:
        async with make_sessionmaker(engine)() as session:
            summary = await backfill_global(
                session, yahoo, start=start, end=end, clock=clock, write=write
            )
    finally:
        await engine.dispose()
    for ticker, result in summary.per_ticker.items():
        print(
            f"{ticker}: offered={result.offered} changed={result.changed} "
            f"max_diff={result.max_diff} error={result.error}",
            flush=True,
        )
    if not write:
        print("dry run: nothing written (pass --write to upsert)")


def main() -> None:
    today = SystemClock().now().date()
    parser = argparse.ArgumentParser(
        description=(
            "Backfill S&P 500, Nasdaq, USD/INR, Brent and the US 10Y from "
            "yfinance. Upserts (Ruling R-O): a settled bar replaces a "
            "partial nightly snapshot from the same source. One request per "
            "ticker, no concurrency."
        )
    )
    parser.add_argument("--start", type=date.fromisoformat, default=DEFAULT_START)
    parser.add_argument("--end", type=date.fromisoformat, default=today)
    parser.add_argument(
        "--write", action="store_true", help="upsert settled bars (default: fetch only)"
    )
    args = parser.parse_args()
    configure_logging(get_settings().log_level)
    asyncio.run(_main(args.start, args.end, write=args.write))


if __name__ == "__main__":
    main()
