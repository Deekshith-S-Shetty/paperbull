"""The nightly mood job (R-K: `market-mood-2315`, retried at 23:45 IST).

**Why 23:15, after `eod-ingest-2300`.** The last candle attempt of the
evening; `market_mood_sync` needs `index:nifty_50`'s close for `day`, which
`sync_market_series` (not `eod_ingest`) actually writes, but that job's own
retries (`market-series-retry-2130`) finish well before 23:00 too. Both
retries sit before the IST date rolls, past which `run_scheduled` would
start recording tomorrow (the same reasoning `snapshot-portfolios`'s own
retries use).

**Why a missing close fails rather than skips.** `SkipJob` is terminal; a
calendar holiday really will never get a close. A trading day with no
`index:nifty_50` row yet is the ordinary case the 23:45 retry exists for --
a late index-close file -- and a plain exception is what `run_job` retries,
the same idiom `eod_ingest`/`delivery_backfill` already use for the
identical shape.

**`market_mood_sync` always calls `compute_mood(write=True)`**, even on the
day that turns out to have no close: that write only ever adds a fold not
yet stored or a breadth row for `day`, and `compute_mood`'s own composition
range (`start=None` -> `through` alone) means no `market_mood_daily` row
gets written unless `day` actually scored. The failure check below reads
that absence directly off `MoodRun.results`, never off a second query.
"""

from datetime import date

from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.calendar.repository import load_calendar
from paperbull.market_data.jobs import JobDeps
from paperbull.platform.jobs.runner import SkipJob
from paperbull.sentiment.mood.score import MISSING
from paperbull.sentiment.mood.service import compute_mood


async def market_mood_sync(session: AsyncSession, deps: JobDeps, day: date) -> str:
    calendar = await load_calendar(session)
    if not calendar.is_trading_day(day):
        raise SkipJob(f"{day} is not a trading day")

    run = await compute_mood(session, deps.clock, through=day, write=True)
    if not run.results or run.results[-1].trade_date != day:
        raise RuntimeError(f"no index:nifty_50 close for {day} yet")

    result = run.results[-1]
    regime = result.regime.value if result.regime is not None else None
    missing = [c.key for c in result.components if c.status == MISSING]
    return (
        f"score={result.score} regime={regime} weights={result.weights_version} missing={missing}"
    )
