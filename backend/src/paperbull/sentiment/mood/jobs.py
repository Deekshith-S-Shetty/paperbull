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
`index:nifty_50` row yet is a late index-close file, and a plain exception
is what `run_job` retries, the same idiom `eod_ingest`/`delivery_backfill`
already use for the identical shape. The 23:45 retry can only help if
`market_series_sync` itself has not given up on the day: before RULING 14
a morning run of that job recorded a terminal `skipped` and no close could
ever arrive (measured, 2026-12-02). It now fails retryably too.

**Missing candles fail too (L4, fix wave).** On a trading day with no
`candles_daily` row for `day` yet, the job raises before computing
anything. When the machine wakes after 23:15 the beat fires every missed
entry at once, and this job could otherwise run alongside `eod_ingest` and
succeed without breadth -- terminal, so `day`'s breadth would never be
stored. Failing leaves the day to the 23:45 tick or the next night's
catch-up.

**The nightly catches up (RULING 15, fix wave).** A night the machine
slept through used to leave no row at all: `run_scheduled` keys on
"today", and `compute_mood(start=None)` composed only `through`. Measured:
2026-12-01 was never run and never scored, though every input existed.
Now the job composes every `index:nifty_50` session after the last stored
`market_mood_daily` row, up to `day`, in one `compute_mood(start=...,
refit=False)` call -- the stored folds (RULING 13), and breadth stored
for every one of those days. It is bounded at `CATCH_UP_LIMIT` sessions:
a longer gap scores the most recent ones and says so in the detail
(`catch_up_truncated=`), and `make mood-history START=...` is the tool for
the rest. Only gaps after the last stored row are found; a hole *inside*
stored history is the history command's job too.

**A day with no Nifty close is not a session (RULING 14's second half).**
The spine is `index:nifty_50`'s trade dates, so a trading day whose close
never arrives silently stretches every later window that spans it
(`vix_5d`, `fii_5d`, the 50/200-session DMAs) by one real session; they
read a value, not NULL. That cost is accepted and documented, not fixed,
because the score today is the VIX level percentile alone, which a
missing day does not move. What is not accepted is silence: a calendar
trading day after the last stored row with no Nifty close is listed in
the detail as `spine_gaps=[...]`.

**`market_mood_sync` always calls `compute_mood(write=True)`**, even on the
day that turns out to have no close: that write only ever adds a fold not
yet stored, breadth rows, and `market_mood_daily` rows for earlier
sessions it caught up -- each a correct figure for a real day. No row is
written for `day` unless `day` actually scored. The failure check below
reads that absence directly off `MoodRun.results`, never off a second
query.

**A NULL score from `insufficient_coverage` fails rather than succeeds**
(Task 7 review, finding 7). `all_unweighted`, `warming_up` and `no_weights`
are structural -- every day in a fold that weights nothing, or before any
fold or any percentile exists, reads the same way forever, and retrying
changes nothing. `insufficient_coverage` is different: a fold is active
and weights something, but *today's own inputs* fell short of the coverage
floor (typically VIX itself missing, since it alone carries the weight in
every fold measured so far) -- exactly the ordinary "late file" shape the
23:45 retry exists for, and VIX *is* the score, so a NULL day here is not
a defensible `succeeded`.

**Three failure modes this job does not raise on, each a ruling with its
own cost (Task 7 review, finding 7):**

- **A write before a later failure is never rolled back.** `upsert_points`/
  `upsert_weights`/`upsert_days` each commit internally (T6-R2's own
  reasoning: `fitted_at`/`updated_at` must come from the injected `Clock`,
  which means each call's row is final the moment it returns, not staged
  behind one commit this function controls). So a run that stores
  tonight's breadth and then fails on a missing Nifty close has already
  committed that breadth row. **Cost if wrong:** none -- every such write
  is idempotent and correct on its own terms (a real breadth figure for a
  real day), so a retry simply repeats it harmlessly. The runner's rollback
  on `RuntimeError` undoes nothing that was not already committed; it is
  not a safety net for this function's own partial progress.
- **Late FII/DII never gets this day rescored.** If `sync_market_flows`
  misses the night and only `flow-gap-fill-weekly` (Saturday) fills it,
  `market_mood_sync` already recorded `SUCCEEDED` for every night in
  between -- terminal, so no retry revisits them. **Cost if wrong:** `t`'s
  `fii_1d`/`fii_5d` stay `None` forever unless `make mood-history` reruns,
  which then finds the affected fold's fresh refit disagrees with what is
  stored (RULING 13) and reports it `stale_folds` rather than silently
  rescoring -- `make mood-history WRITE=1` is the explicit fix.
- **A failed morning global sync makes a cue stale, not missing.**
  `features._latest_usable_bar_index` (Task 4) returns the *last* bar that
  closed before 09:15 IST on `t`, which is still a real, usable bar from
  an earlier day if `global-cues-0600` failed outright -- so `sp500_1d`
  for `t` is a day older than it should be, not `None`, and nothing here
  can tell the two apart. **Cost if wrong:** a stale global cue scores as
  if it were current; owned by Task 4, not this job.
"""

from datetime import date, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.calendar.repository import load_calendar
from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.jobs import JobDeps
from paperbull.market_data.series import keys
from paperbull.market_data.series.models import MarketSeriesPoint
from paperbull.platform.jobs.runner import SkipJob
from paperbull.sentiment.mood.fit import INSUFFICIENT_COVERAGE
from paperbull.sentiment.mood.models import MarketMoodDay
from paperbull.sentiment.mood.service import compute_mood

#: The most sessions one nightly run composes (RULING 15). A month of
#: sessions covers any ordinary run of missed nights; a longer gap is the
#: history command's job, and saying so beats a nightly that runs for minutes.
CATCH_UP_LIMIT = 30


async def market_mood_sync(session: AsyncSession, deps: JobDeps, day: date) -> str:
    calendar = await load_calendar(session)
    if not calendar.is_trading_day(day):
        raise SkipJob(f"{day} is not a trading day")

    candles = await session.scalar(
        select(func.count()).select_from(CandleDaily).where(CandleDaily.trade_date == day)
    )
    if not candles:
        raise RuntimeError(f"no candles ingested for {day} yet; retrying so breadth is stored")

    last_stored = await session.scalar(
        select(func.max(MarketMoodDay.trade_date)).where(MarketMoodDay.trade_date < day)
    )
    after = last_stored if last_stored is not None else date.min
    pending = list(
        await session.scalars(
            select(MarketSeriesPoint.trade_date)
            .where(
                MarketSeriesPoint.series_key == keys.NIFTY_50,
                MarketSeriesPoint.trade_date > after,
                MarketSeriesPoint.trade_date <= day,
            )
            .order_by(MarketSeriesPoint.trade_date)
        )
    )
    composed = pending[-CATCH_UP_LIMIT:]
    start = composed[0] if composed else day

    run = await compute_mood(session, deps.clock, through=day, start=start, write=True)
    if not run.results or run.results[-1].trade_date != day:
        raise RuntimeError(f"no index:nifty_50 close for {day} yet")

    result = run.results[-1]
    if result.null_reason == INSUFFICIENT_COVERAGE:
        raise RuntimeError(
            f"{day} scored NULL from insufficient coverage (e.g. a missing VIX "
            "reading) despite an active fold; retrying"
        )

    regime = result.regime.value if result.regime is not None else None
    # Every component with no *value* at all for `day`, whatever its weight
    # -- the plan's own property ("no candles scores without the four
    # breadth components, which are marked missing") needs this, not
    # `ComponentScore.status`, which reads `unweighted` whenever a
    # component's weight is 0 regardless of whether its value exists
    # (finding 4: with VIX the only ever-weighted component, `status ==
    # "missing"` can never fire for breadth at all).
    missing_inputs = [c.key for c in result.components if c.value is None]
    detail = (
        f"score={result.score} regime={regime} weights={result.weights_version} "
        f"missing_inputs={missing_inputs}"
    )
    caught_up = [r.trade_date.isoformat() for r in run.results[:-1]]
    if caught_up:
        detail += f" caught_up={caught_up}"
    if len(pending) > CATCH_UP_LIMIT:
        detail += (
            f" catch_up_truncated={len(pending)} sessions missing, scored the most recent "
            f"{CATCH_UP_LIMIT}; run `make mood-history START={pending[0].isoformat()} "
            f"END={composed[0] - timedelta(days=1)} WRITE=1` for the rest"
        )
    closes = set(pending)
    gap_from = (last_stored + timedelta(days=1)) if last_stored is not None else start
    candidates = (gap_from + timedelta(days=i) for i in range((day - gap_from).days))
    gaps = [d.isoformat() for d in candidates if calendar.is_trading_day(d) and d not in closes]
    if gaps:
        detail += f" spine_gaps={gaps}"
    if run.stale_folds:
        detail += f" stale_folds={list(run.stale_folds)}"
    return detail
