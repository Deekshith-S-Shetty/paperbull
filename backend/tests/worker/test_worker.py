import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from redis.asyncio import Redis
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.config import Settings
from paperbull.market_data.calendar.models import CalendarRow
from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.corporate_actions.models import CorporateAction
from paperbull.market_data.corporate_actions.parser import ActionKind
from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.jobs import JobDeps
from paperbull.market_data.nse.http import NseHttp
from paperbull.market_data.series import keys
from paperbull.market_data.series.repository import SeriesPoint, upsert_points
from paperbull.platform.clock import FakeClock
from paperbull.platform.db import make_engine, make_sessionmaker
from paperbull.platform.jobs.models import JobRun
from paperbull.platform.jobs.runner import JobStatus, SkipJob
from paperbull.recommendations.arena import backtests as backtests_module
from paperbull.trading.enums import PortfolioStatus
from paperbull.trading.models import Holding, PortfolioSnapshot
from paperbull.worker.celery_app import (
    ARENA_BACKTEST_SCHEDULE,
    ARENA_CHAMPIONS_SCHEDULE,
    ARENA_MODELS_CATCHUP_SCHEDULE,
    ARENA_MODELS_SCHEDULE,
    BEAT_SCHEDULE,
    celery_app,
)
from paperbull.worker.runtime import run_scheduled
from paperbull.worker.tasks import (
    JOBS,
    _arena_backtest_semiannual,
    _arena_champions_monthly,
    _arena_models,
)
from tests.conftest import PgUrls
from tests.recommendations.test_backtests import (
    _fake_entrants,
    _make_instrument,
    _seed_candle,
    _seed_nifty_point,
)
from tests.trading.test_ledger import NOW, make_portfolio
from tests.trading.test_schema import make_holding, make_instrument

DAY = date(2026, 9, 28)  # a Monday -- a trading day, and `test_ledger.NOW`'s own date
PREVIOUS_SESSION = date(2026, 9, 25)  # the Friday before it: one session back
LONG_GONE = date(2026, 8, 3)  # far outside either unpriceable window
AFTER_CLOSE = datetime(2026, 9, 28, 12, 0, tzinfo=UTC)  # 17:30 IST, after the 15:30 close
# 18:30 IST on a Saturday: the scheduler can still fire on a non-trading day,
# and that is exactly the case this file's "does nothing" test exercises.
SATURDAY_EVENING = datetime(2026, 10, 3, 13, 0, tzinfo=UTC)
# 08:45 IST on that same Saturday -- `corporate_actions_apply`'s own slot,
# on a day with no session for a split's price gap to race a stop against.
SATURDAY_MORNING = datetime(2026, 10, 3, 3, 15, tzinfo=UTC)


async def put_candle(db_session: AsyncSession, instrument_id: int, day: date, close: str) -> None:
    """A daily close, the way the bhavcopy would have written one."""
    level = Decimal(close)
    db_session.add(
        CandleDaily(
            instrument_id=instrument_id,
            trade_date=day,
            open=level,
            high=level,
            low=level,
            close=level,
            prev_close=level,
            volume=1,
            turnover=level,
            source="test",
        )
    )
    await db_session.flush()


async def still_trading(db_session: AsyncSession, instrument: Instrument) -> None:
    """An ordinary scrip NSE lists and that traded at the last bhavcopy.

    `make_instrument` leaves `in_equity_master` False and `last_traded_on`
    None, which is exactly what a *delisted* scrip looks like to
    `unpriceable_instruments`. Any test about a close that has not arrived
    *yet* has to say so out loud, or it is measuring the other branch.
    """
    instrument.in_equity_master = True
    instrument.last_traded_on = PREVIOUS_SESSION
    await db_session.flush()


async def delisted(db_session: AsyncSession, instrument: Instrument) -> None:
    """A scrip that has left the equity master and stopped trading.

    §4.5's "suspended/delisted holdings: frozen, valued at last traded
    price, not sellable" state, as the data actually records it: dropped
    from EQUITY_L by `sync_equity_master` and no longer carried by any
    bhavcopy.
    """
    instrument.in_equity_master = False
    instrument.last_traded_on = LONG_GONE
    await db_session.flush()


async def seed_due_dividend(
    db_session: AsyncSession, instrument: Instrument, *, ex_date: date, amount: str = "5.0000"
) -> None:
    """One ready-to-apply dividend -- the minimal row `apply_due_corporate_actions`'s

    `due` query selects on (`applied_at IS NULL`, `ex_date <= today`). A
    dividend, not a split or bonus: it only touches the cash ledger, so it
    needs nothing beyond a holding with a positive quantity -- no
    `ExitPlan`, no pending order -- which keeps the tests using this about
    the *schedule's* decisions (holiday, not-yet-ingested), not the
    applier's own arithmetic, already covered in
    tests/trading/test_corporate_actions.py.
    """
    db_session.add(
        CorporateAction(
            instrument_id=instrument.id,
            isin=instrument.isin,
            symbol=instrument.symbol,
            ex_date=ex_date,
            record_date=None,
            kind=ActionKind.DIVIDEND.value,
            price_factor=None,
            dividend_amount=Decimal(amount),
            subject=f"Dividend - Rs {amount} Per Share",
            created_at=NOW,
            applied_at=None,
        )
    )
    await db_session.flush()


#: Scheduled tasks deliberately outside `JOBS`: each opens its own sessions
#: rather than taking `run_scheduled`'s one (M3e Tasks 5 and 6).
OWN_SESSION_TASKS = {
    "paperbull.arena_models",
    "paperbull.arena_backtest_semiannual",
    "paperbull.arena_champions_monthly",
}


def test_every_job_has_a_registered_task_and_schedule() -> None:
    scheduled = {entry["task"] for entry in BEAT_SCHEDULE.values()}
    assert scheduled == {f"paperbull.{name}" for name in JOBS} | OWN_SESSION_TASKS
    for task_name in scheduled:
        assert task_name in celery_app.tasks


def test_the_flow_gap_fill_runs_weekly_on_saturday_morning_ist() -> None:
    """Weekly, on a non-trading day: its paced Trendlyne requests stay clear of
    every trading-day job, and a 30-day window means one failed run is
    covered by the next."""
    assert "flow_gap_fill" in JOBS
    schedule = BEAT_SCHEDULE["flow-gap-fill-weekly"]["schedule"]
    assert BEAT_SCHEDULE["flow-gap-fill-weekly"]["task"] == "paperbull.flow_gap_fill"
    # crontab numbers Sunday 0, so Saturday is 6.
    assert (schedule.day_of_week, schedule.hour, schedule.minute) == ({6}, {10}, {30})


def test_eod_ingest_retries_until_2300_ist() -> None:
    assert celery_app.conf.timezone == "Asia/Kolkata"
    retries = BEAT_SCHEDULE["eod-ingest-retries"]["schedule"]
    assert retries.hour == set(range(19, 23)) and retries.minute == {0, 30}
    assert BEAT_SCHEDULE["eod-ingest-1830"]["schedule"].hour == {18}
    assert BEAT_SCHEDULE["eod-ingest-2300"]["schedule"].hour == {23}


def test_delivery_backfill_is_registered_and_scheduled() -> None:
    assert "delivery_backfill" in JOBS
    assert BEAT_SCHEDULE["delivery-backfill-2015"]["schedule"].hour == {20}
    assert BEAT_SCHEDULE["delivery-backfill-2245"]["schedule"].hour == {22}


def test_expire_orders_task_is_registered_and_scheduled() -> None:
    # The expiry logic itself is covered in tests/trading/test_orders.py; what
    # this pins is the wiring, which is the part that was missing -- without
    # it a DAY order placed today is still pending next week.
    assert "expire_orders" in JOBS
    schedule = BEAT_SCHEDULE["expire-orders"]["schedule"]
    # Every ten minutes from hour 9 through the end of hour 15 -- that already
    # reaches 15:40, ten minutes after a DAY order's 15:30 expiry, so there is
    # no separate "after close" entry here to duplicate it.
    assert schedule.hour == set(range(9, 16))
    assert schedule.minute == set(range(0, 60, 10))
    assert "expire-orders-after-close" not in BEAT_SCHEDULE


def test_session_open_fills_is_registered_and_scheduled_for_09_17_ist() -> None:
    # 09:17, not 09:15: the opening price is the first minute bar's `open`, so
    # that minute has to close and the streamer's aggregator has to flush it
    # (flush_interval is 60s) before the price is real. `celery_app.conf.timezone`
    # is what makes `hour=9` mean 09:00 IST rather than UTC -- a schedule wrong
    # by hours would be invisible in a test and wrong every single day.
    assert "session_open_fills" in JOBS
    assert celery_app.conf.timezone == "Asia/Kolkata"
    schedule = BEAT_SCHEDULE["session-open-fills"]["schedule"]
    assert schedule.hour == {9}
    assert schedule.minute == {17}


def test_exit_date_triggers_is_registered_and_scheduled_for_15_20_ist() -> None:
    # This task's own brief specified crontab(minute=50, hour=9), labelled
    # "09:50 UTC == 15:20 IST" -- wrong under this file's actual
    # interpretation. `celery_app.conf.timezone` (not `enable_utc`) governs
    # how every crontab here is read, confirmed directly by
    # `eod-ingest-1830`'s hour=18 meaning 18:30 IST, not a UTC hour; reading
    # `hour=9, minute=50` the same way means 09:50 IST -- twenty minutes
    # after the market opens, not ten minutes before it closes.
    assert "exit_date_triggers" in JOBS
    assert celery_app.conf.timezone == "Asia/Kolkata"
    schedule = BEAT_SCHEDULE["exit-date-triggers"]["schedule"]
    assert schedule.hour == {15}
    assert schedule.minute == {20}


def test_corporate_actions_apply_is_registered_and_scheduled_for_0845_ist() -> None:
    """08:45 IST -- between the 07:30 ingest and 09:17's `session-open-fills`

    (Task 7 brief). Asserted together with the entry's own `task` string,
    not just its hour/minute: pinning only the time would pass a mutation
    that swaps this entry's `task` with a neighbour's, leaving both
    schedules individually valid and both jobs wired to the wrong time
    while every argument-reading test stays green -- exactly the defect
    Step 3's warning names, found by review in M2d's own schedule work.
    """
    assert "corporate_actions_apply" in JOBS
    assert celery_app.conf.timezone == "Asia/Kolkata"
    entry = BEAT_SCHEDULE["corporate-actions-apply"]["schedule"]
    assert (entry.hour, entry.minute) == ({8}, {45})
    assert BEAT_SCHEDULE["corporate-actions-apply"]["task"] == "paperbull.corporate_actions_apply"


def test_corporate_actions_apply_sits_between_its_ingest_and_session_open_fills() -> None:
    """The ordering is the requirement, not merely the hour (Task 7 brief,

    Step 1): after the 07:30 ingest that creates the rows this sweep reads
    (`corporate-actions-daily`), after both instrument syncs (08:00, 08:20)
    so nothing this sweep touches is mid-rewrite, and clear of 09:17's
    `session-open-fills` by 32 minutes -- the boundary that actually
    matters, because that job evaluates every stop/target against the
    day's opening price *before* filling queued orders (section 4.3's gap
    rule, which exists so a stop that gapped overnight sells before a
    queued buy adds to the position) and a split's price gap is not a real
    gap: an applier running after that pass would fire every stop on the
    instrument on the strength of its own adjustment.

    Compared as minutes-since-midnight read directly off each entry's own
    (hour, minute) -- never as two "next occurrence" instants computed from
    `now()`. That comparison is only well-defined while the wall clock sits
    outside the span the two entries cover, and an earlier version of
    exactly this idea (M2d) shipped that mistake: quietly flaky for the ten
    minutes between its own two entries, every day, until a follow-up
    replaced it.
    """

    def minutes_of(entry_key: str) -> int:
        schedule = BEAT_SCHEDULE[entry_key]["schedule"]
        hour, minute = next(iter(schedule.hour)), next(iter(schedule.minute))
        return hour * 60 + minute

    ingest = minutes_of("corporate-actions-daily")
    instruments = minutes_of("instruments-daily")
    instrument_details = minutes_of("instrument-details-daily")
    apply_at = minutes_of("corporate-actions-apply")
    fills = minutes_of("session-open-fills")

    assert ingest < instruments < instrument_details < apply_at < fills
    assert fills - apply_at == 32


def test_the_snapshot_job_runs_after_the_bhavcopy() -> None:
    """18:45 IST, after the ~18:30 bhavcopy lands (spec section 3.2).

    Asserted as IST because `timezone="Asia/Kolkata"` governs crontab
    interpretation -- an M2b crontab was written as if it were UTC and
    fired 5 1/2 hours early, and no test could see it.
    """
    assert "snapshot_portfolios" in JOBS
    assert celery_app.conf.timezone == "Asia/Kolkata"
    entry = BEAT_SCHEDULE["snapshot-portfolios"]["schedule"]
    assert (entry.hour, entry.minute) == ({18}, {45})
    # The entry's *task*, not just its time: without this, swapping the two
    # new entries' task strings leaves both schedules valid and both jobs
    # running at the wrong hour, with the whole suite green. Found by
    # mutation during this task's review.
    assert BEAT_SCHEDULE["snapshot-portfolios"]["task"] == "paperbull.snapshot_portfolios"


def test_the_snapshot_job_has_ticks_left_to_retry_a_late_bhavcopy_on() -> None:
    """M2d whole-branch review, F2: the other half of the fix.

    `_snapshot_portfolios` now records `failed` rather than `succeeded`
    when a portfolio got no snapshot, so the status is not terminal. That
    only buys anything if a later tick exists on the *same* trading date:
    `run_scheduled` derives `trading_date` from the IST clock, so
    tomorrow's 18:45 tick claims tomorrow's row and would never retry
    today's. With the single 18:45 entry this job had, the evening was
    lost either way -- in red instead of in green.

    Both retries land after bhavcopy ticks that could supply the missing
    closes ("eod-ingest-retries" runs to 22:30, "eod-ingest-2300" after
    it), and before midnight IST, past which `trading_date` would roll.
    """
    retries = {
        key: entry
        for key, entry in BEAT_SCHEDULE.items()
        if entry["task"] == "paperbull.snapshot_portfolios"
    }
    assert len(retries) >= 2, "a non-terminal failure needs a tick left to retry on"
    hours = sorted(next(iter(entry["schedule"].hour)) for entry in retries.values())
    assert hours[0] == 18  # the first run, right after the 18:30 bhavcopy
    assert hours[-1] <= 23  # still the same IST trading date
    # Strictly after the bhavcopy's own last retry, or there is nothing new
    # to find: "eod-ingest-2300" is the last chance at today's closes.
    assert max(hours) >= max(BEAT_SCHEDULE["eod-ingest-2300"]["schedule"].hour)


def test_no_job_ingests_the_index_separately_from_the_market_series() -> None:
    """The benchmark reads one source, and it is the official NSE series.

    M2d ran a second, Yahoo-sourced Nifty 50 ingest at 18:35
    (`index-levels` / `paperbull.index_levels_ingest`) and the benchmark
    read *that* out of `candles_daily`, while the Dashboard's Market Mood
    tile directly above the chart read NSE's own figure. Retired with M2d
    deferred item 28: `trading/benchmark.py` now reads `market_series`
    under `keys.NIFTY_50`, written by the `market_series_sync` job below.

    Asserted as an absence because a reinstated second ingest is how the
    two-source divergence comes back, and it would come back green --
    nothing else in the suite would notice a job that only ever *adds* a
    copy of a series.
    """
    assert "index_levels_ingest" not in JOBS
    assert "index-levels" not in BEAT_SCHEDULE
    assert "paperbull.index_levels_ingest" not in celery_app.tasks
    # The one job that does own the benchmark's series, still scheduled with
    # the retry the Yahoo path never had.
    assert "market_series_sync" in JOBS
    assert BEAT_SCHEDULE["market-series-1900"]["task"] == "paperbull.market_series_sync"
    assert BEAT_SCHEDULE["market-series-retry-2130"]["task"] == "paperbull.market_series_sync"


def test_market_mood_sync_is_registered_and_scheduled_at_2315_and_2345() -> None:
    """R-K: `market-mood-2315`, retried at 23:45 -- after `eod-ingest-2300`

    (the last candle attempt of the evening), `market-series-retry-2130`
    and `market-flows-retry-2200`, and before the IST date rolls, past
    which `run_scheduled` would start recording tomorrow (M3b Task 7
    brief). Compared as minutes-since-midnight read off each entry's own
    `(hour, minute)`, the same idiom
    `test_corporate_actions_apply_sits_between_its_ingest_and_session_open_fills`
    uses above and for the same reason: well-defined only outside the span
    the entries themselves cover, which this ordering assertion never is.
    """
    assert "market_mood_sync" in JOBS
    assert BEAT_SCHEDULE["market-mood-2315"]["task"] == "paperbull.market_mood_sync"
    assert BEAT_SCHEDULE["market-mood-retry-2345"]["task"] == "paperbull.market_mood_sync"

    def minutes_of(entry_key: str) -> int:
        schedule = BEAT_SCHEDULE[entry_key]["schedule"]
        hour, minute = next(iter(schedule.hour)), next(iter(schedule.minute))
        return hour * 60 + minute

    market_series_retry = minutes_of("market-series-retry-2130")
    market_flows_retry = minutes_of("market-flows-retry-2200")
    eod_retry = minutes_of("eod-ingest-2300")
    mood = minutes_of("market-mood-2315")
    mood_retry = minutes_of("market-mood-retry-2345")

    assert market_series_retry < market_flows_retry < eod_retry < mood < mood_retry
    assert mood_retry < 24 * 60  # still the same IST trading date


def test_the_schedules_fire_at_the_instants_they_claim_in_ist() -> None:
    """C6: do not trust `crontab(...)`'s own arguments -- ask the schedule

    what instant it next fires at and check that, the same way M2b's own
    `crontab(minute=50, hour=9)` would have passed an argument-reading test
    while actually firing at 09:50 IST, not the 15:20 IST its comment
    claimed. `celery_app.now()` is tz-aware in `Asia/Kolkata` (the app's
    configured timezone, not UTC), so `remaining_estimate` below measures
    forward from a real IST "now" exactly as Celery Beat's own scheduler
    loop does.
    """
    now = celery_app.now()
    assert now.tzinfo is not None
    assert str(now.tzinfo) == "Asia/Kolkata"

    def next_fire(entry_key: str, hour: int, minute: int) -> datetime:
        schedule = BEAT_SCHEDULE[entry_key]["schedule"]
        computed = now + schedule.remaining_estimate(now)
        # `remaining_estimate` (celery/schedules.py) samples `now()` a
        # second time internally, a few microseconds after the `now`
        # captured above, and that gap lands the returned instant a hair
        # *before* the true target second rather than exactly on it --
        # observed directly: 18:34:59.998xxx, not 18:35:00.000000, for a
        # minute=35 entry. A one-second tolerance absorbs that sampling
        # gap without hiding a real scheduling error: an entry wrong by a
        # whole minute, let alone the 5 1/2 hours a UTC/IST mix-up would
        # cause, still fails this by a wide margin.
        target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if target < now:
            target += timedelta(days=1)
        assert abs((computed - target).total_seconds()) < 1, (entry_key, computed, target)
        return computed

    # Each of the three entries the evening's equity-curve picture depends
    # on, checked against the IST instant its own comment claims. `next_fire`
    # does the asserting; a UTC/IST mix-up would miss by 5 1/2 hours.
    #
    # Deliberately *no* cross-entry ordering assertion. M2d had one, because
    # its Yahoo index ingest at 18:35 had to beat the 18:45 snapshot. The
    # benchmark now reads the official NSE series, which lands at 19:00 --
    # after the snapshot -- and that is fine: the two series are joined at
    # read time by `GET /portfolios/{id}/snapshots`, so between 18:45 and
    # 19:00 the chart shows a portfolio point with no benchmark point beside
    # it, which `benchmark_series` draws as a gap at the right-hand edge
    # rather than a carried-forward level. Comparing "next occurrence"
    # instants across entries is also only well-defined while the wall clock
    # sits outside the span they cover, which is why M2d's version of this
    # assertion was quietly flaky for the ten minutes between 18:35 and
    # 18:45 each day.
    next_fire("snapshot-portfolios", 18, 45)
    next_fire("market-series-1900", 19, 0)
    next_fire("market-series-retry-2130", 21, 30)
    # Task 7: verified the same way, by construction -- not by reading
    # `crontab(minute=45, hour=8)`'s own arguments back, which is exactly
    # what would stay green under a timezone mix-up.
    next_fire("corporate-actions-apply", 8, 45)
    # Task 7 (R-K): 23:15 and 23:45 IST -- after every candle/flow retry of
    # the evening and before the IST date rolls, past which `run_scheduled`
    # would start recording tomorrow.
    next_fire("market-mood-2315", 23, 15)
    next_fire("market-mood-retry-2345", 23, 45)


def test_arena_backtest_semiannual_is_scheduled_and_gated() -> None:
    """Task 6 fix round I2: the entry is committed, and the task is gated by
    `arena_models_live` (default off) rather than by a missing entry."""
    entry = BEAT_SCHEDULE["arena-backtest-semiannual"]
    assert entry["task"] == "paperbull.arena_backtest_semiannual"
    assert entry["schedule"] is ARENA_BACKTEST_SCHEDULE
    assert "paperbull.arena_backtest_semiannual" in celery_app.tasks


def test_the_arena_backtest_schedules_next_fire_instant_is_0600_ist_on_jan_2_or_jul_2() -> None:
    """R-I: "Jan 2 and Jul 2, 06:00 IST". Asked of the schedule itself, the
    same way `test_the_schedules_fire_at_the_instants_they_claim_in_ist`
    asks every other entry -- never read back from `crontab(...)`'s own
    `hour`/`minute` arguments, which is exactly what would stay green under
    an hour-as-UTC mistake (`celery_app.conf.timezone` is what actually
    governs the interpretation, per that test's own docstring)."""
    now = celery_app.now()
    assert str(now.tzinfo) == "Asia/Kolkata"
    computed = now + ARENA_BACKTEST_SCHEDULE.remaining_estimate(now)
    # `remaining_estimate` samples `now()` a second time internally, a few
    # microseconds later, which lands `computed` a hair *before* the true
    # target second rather than exactly on it (the same sampling gap
    # `test_the_schedules_fire_at_the_instants_they_claim_in_ist` tolerates
    # with a one-second window). Rounding up by a second before flooring to
    # the minute absorbs that without hiding a real scheduling error -- an
    # entry wrong by a whole hour still fails this by a wide margin.
    rounded = (computed + timedelta(seconds=1)).replace(second=0, microsecond=0)
    assert rounded.month in (1, 7)
    assert rounded.day == 2
    assert rounded.hour == 6
    assert rounded.minute == 0
    assert rounded.tzinfo is not None and str(rounded.tzinfo) == "Asia/Kolkata"


@pytest.fixture
async def _seeded_arena_job(
    pg_urls: PgUrls, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> date:
    """A tiny universe for `_arena_backtest_semiannual` (fix round F1): two
    fake cash-sitting entrants plus the real `nifty50_bh` benchmark spec
    (`_fake_entrants()`, shared with `test_backtests.py`), three candle
    days, and one `instrument_successions` row so `_ensure_write_is_safe`
    passes. `RANKING_WINDOW_CHOICES` is patched so both `oos` and
    `extended` read from this same tiny range -- the mood-skip and the
    real 2022/2018 windows are `test_backtests.py`'s own concern, not
    this file's. Returns the latest seeded session: what `end` must
    resolve to, on every clock this fixture is paired with.
    """
    monkeypatch.setattr(
        "paperbull.worker.tasks.get_settings",
        lambda: Settings(database_url=pg_urls.async_url, arena_models_live=True),
    )
    monkeypatch.setattr(backtests_module, "ENTRANTS", _fake_entrants())
    inst = await _make_instrument(db_session)
    days = [date(2026, 6, 29), date(2026, 6, 30), date(2026, 7, 1)]
    for day in days:
        await _seed_candle(db_session, inst, day)
        await _seed_nifty_point(db_session, day, "100.00")
    pred = await _make_instrument(db_session)
    succ = await _make_instrument(db_session)
    await db_session.execute(
        text(
            "INSERT INTO instrument_successions "
            "(predecessor_id, successor_id, effective_date, rule, status, evidence, detected_at) "
            "VALUES (:p, :s, :d, 'auto', 'active', 'test', :now)"
        ),
        {"p": pred, "s": succ, "d": date(2024, 1, 1), "now": NOW},
    )
    await db_session.commit()  # the job opens its own engine/connection
    monkeypatch.setitem(backtests_module.RANKING_WINDOW_CHOICES, "2022", days[0])
    monkeypatch.setitem(backtests_module.RANKING_WINDOW_CHOICES, "2018", days[0])
    return days[-1]


async def test_arena_backtest_semiannual_runs_against_the_latest_session_not_today(
    _seeded_arena_job: date,
) -> None:
    """Fix round F1. At 06:00 IST on 2026-07-02 (a Thursday, an ordinary
    trading day) `today`'s own candle does not exist yet -- EOD ingest
    lands in the evening -- so the first version's `CandleDaily.trade_date
    == today` check always failed and the job always skipped. The fix
    stops asking that question: it must run, using 07-01 (`latest_session`),
    not skip for "today" having no bar."""
    latest = _seeded_arena_job
    clock = FakeClock(datetime(2026, 7, 2, 0, 30, tzinfo=UTC))  # 06:00 IST, 2026-07-02 (Thu)
    detail = await _arena_backtest_semiannual(clock=clock)
    assert detail.startswith("succeeded: ran ")
    assert f"end={latest.isoformat()}" in detail
    assert latest == date(2026, 7, 1)


async def test_arena_backtest_semiannual_runs_even_when_the_trigger_date_is_a_weekend(
    _seeded_arena_job: date,
) -> None:
    """Fix round F1, T5-R7. 2027-01-02 is a Saturday. The job never reads
    `today`'s weekday at all any more -- it always runs against
    `latest_session` -- so it must still run, with the exact same `end`
    this fixture's other clock produces, proving the result does not
    depend on what day the crontab happened to fire on."""
    latest = _seeded_arena_job
    clock = FakeClock(datetime(2027, 1, 2, 0, 30, tzinfo=UTC))  # 06:00 IST, 2027-01-02 (Sat)
    detail = await _arena_backtest_semiannual(clock=clock)
    assert detail.startswith("succeeded: ran ")
    assert f"end={latest.isoformat()}" in detail


async def test_arena_backtest_semiannual_runs_both_windows(
    db_session: AsyncSession, _seeded_arena_job: date
) -> None:
    """R-E/R-I: the scheduled job runs both windows, exactly as `make
    arena-backtest WRITE=1` (no `WINDOW=`) does. Sabotaging
    `windows=("oos", "extended")` to `("oos",)` in `tasks.py`
    (the review's sabotage #8) must fail this."""
    clock = FakeClock(datetime(2026, 7, 2, 0, 30, tzinfo=UTC))
    await _arena_backtest_semiannual(clock=clock)
    kinds = (
        await db_session.scalars(text("SELECT DISTINCT window_kind FROM strategy_backtests"))
    ).all()
    assert set(kinds) == {"oos", "extended"}


@pytest.fixture
async def job_deps(tmp_path: Path, redis_client: Redis) -> AsyncIterator[JobDeps]:
    """`http`/`assets` are real `NseHttp` instances, never called by the job

    under test here -- `_snapshot_portfolios` touches neither, so this only
    needs to satisfy `JobDeps`'s required fields, the same way
    `tests/market_data/test_jobs.py`'s own `deps` fixture does. `clock`
    starts after DAY's close; tests that need a different instant call
    `job_deps.clock.set(...)`. `redis` is the Testcontainers client (its own
    container, never the dev stack's live DB 0/1) -- added so
    `corporate_actions_apply`, which `assert`s it is non-`None` the same way
    `_session_open_fills` and `_exit_date_triggers` do, can be called
    directly through this fixture rather than only through `run_scheduled`.
    """
    async with (
        NseHttp(tmp_path / "nse", min_interval=0.0) as http,
        NseHttp(tmp_path / "assets", min_interval=0.0) as assets,
    ):
        yield JobDeps(http=http, clock=FakeClock(AFTER_CLOSE), assets=assets, redis=redis_client)


async def test_snapshot_portfolios_snapshots_every_active_portfolio(
    db_session: AsyncSession, job_deps: JobDeps
) -> None:
    active_one = await make_portfolio(db_session, "snap-one@example.com")
    active_two = await make_portfolio(db_session, "snap-two@example.com")
    archived = await make_portfolio(db_session, "snap-archived@example.com")
    archived.status = PortfolioStatus.ARCHIVED
    await db_session.commit()

    detail = await JOBS["snapshot_portfolios"](db_session, job_deps, DAY)

    assert detail == "snapshots=2/2"
    rows = (await db_session.scalars(select(PortfolioSnapshot))).all()
    assert {row.portfolio_id for row in rows} == {active_one.id, active_two.id}
    for row in rows:
        assert row.snapshot_date == DAY


async def test_snapshot_portfolios_is_idempotent_on_a_second_run(
    db_session: AsyncSession, job_deps: JobDeps
) -> None:
    # write_snapshot upserts on (portfolio_id, snapshot_date) -- a retried
    # run (spec 9.1) must replace the day's row, not duplicate it. Run
    # straight from the same job function twice in a row, not through
    # `run_job`, so this pins that contract regardless of the job_runs
    # table's own re-run guard.
    portfolio = await make_portfolio(db_session, "snap-idempotent@example.com")

    first = await JOBS["snapshot_portfolios"](db_session, job_deps, DAY)
    second = await JOBS["snapshot_portfolios"](db_session, job_deps, DAY)

    assert first == "snapshots=1/1"
    assert second == "snapshots=1/1"
    count = await db_session.scalar(
        select(func.count())
        .select_from(PortfolioSnapshot)
        .where(PortfolioSnapshot.portfolio_id == portfolio.id)
    )
    assert count == 1


async def test_snapshot_portfolios_records_a_holiday_as_skipped_not_succeeded(
    db_session: AsyncSession, job_deps: JobDeps
) -> None:
    # F6. A holiday or weekend the scheduler fired on anyway (carried item
    # C4): there is no session to value anything at, and the right
    # behaviour is to do nothing *and say so as `skipped`*. `SkipJob` is
    # the idiom `eod_ingest` and `delivery_backfill` already use for this
    # exact case (`market_data/jobs.py`), and it is terminal, correctly:
    # today will not become a trading day on a later tick.
    #
    # Returning a "skipped=..." string instead -- which is what this job
    # did -- recorded the run as SUCCEEDED, so the one status that means
    # "nothing to do here, ever" was indistinguishable on /system/status
    # from a run that valued every portfolio.
    await make_portfolio(db_session, "snap-weekend@example.com")
    job_deps.clock.set(SATURDAY_EVENING)

    with pytest.raises(SkipJob, match="not a trading session"):
        await JOBS["snapshot_portfolios"](db_session, job_deps, DAY)

    count = await db_session.scalar(select(func.count()).select_from(PortfolioSnapshot))
    assert count == 0


async def test_corporate_actions_apply_runs_on_a_non_trading_day_too(
    db_session: AsyncSession, job_deps: JobDeps
) -> None:
    """No calendar gate here, unlike `snapshot_portfolios` just above.

    `apply_due_corporate_actions` selects on `ex_date <= today` with no
    notion of a trading day at all (its own docstring), and none of its
    siblings that are not file-based (`sync_corporate_actions` itself,
    `sync_instruments`, `sync_instrument_details`, ...) gate on
    `calendar.is_trading_day` either -- only `eod_ingest` and
    `delivery_backfill` do, because they need a bhavcopy file that
    genuinely does not exist on a non-trading day. Nothing here depends on
    one: running on a weekend the scheduler fires on anyway is harmless --
    there is no live session to race a split against -- and it gets ahead
    of Monday's open rather than waiting for it. Same Saturday instant as
    `test_snapshot_portfolios_records_a_holiday_as_skipped_not_succeeded`
    above, on purpose, to measure the two jobs' deliberately different
    answers to the identical clock.
    """
    portfolio = await make_portfolio(db_session, "capply-weekend@example.com")
    instrument = await make_instrument(db_session, symbol="DIVW", isin="INEDIVW0001")
    await make_holding(db_session, portfolio.id, instrument.id)
    await seed_due_dividend(db_session, instrument, ex_date=PREVIOUS_SESSION)
    await db_session.commit()
    job_deps.clock.set(SATURDAY_MORNING)

    detail = await JOBS["corporate_actions_apply"](db_session, job_deps, DAY)

    assert detail == "claimed=1 pairs"


async def test_corporate_actions_apply_claims_nothing_before_the_ingest_has_run(
    db_session: AsyncSession, job_deps: JobDeps
) -> None:
    """The ingest (`corporate-actions-daily`, 07:30 IST) and this job

    (`corporate-actions-apply`, 08:45 IST) are different Celery entries;
    nothing enforces that the first has finished before the second fires
    on a given morning. If it has not -- the 07:30 run failed outright, or
    `link_instruments` has not reached this instrument yet (both
    pre-existing per the Task 7 brief, not this job's to fix) -- there is
    simply no `corporate_actions` row for it yet. `due`'s query finds no
    candidate, and this returns the same `claimed=0` a day with nothing
    due produces -- not an error, and not distinguishable from "nothing
    was due" (`apply_due_corporate_actions`'s own documented limit). Once
    the row exists the very next call -- standing in for tomorrow's
    08:45 tick, since the ingest itself carries no same-day retry entry
    either -- claims it.
    """
    portfolio = await make_portfolio(db_session, "capply-not-ingested@example.com")
    instrument = await make_instrument(db_session, symbol="DIVN", isin="INEDIVN0001")
    await make_holding(db_session, portfolio.id, instrument.id)
    await db_session.commit()

    before = await JOBS["corporate_actions_apply"](db_session, job_deps, DAY)
    assert before == "claimed=0 pairs"

    # The ingest "arrives" -- the row now exists.
    await seed_due_dividend(db_session, instrument, ex_date=PREVIOUS_SESSION)
    await db_session.commit()

    after = await JOBS["corporate_actions_apply"](db_session, job_deps, DAY)
    assert after == "claimed=1 pairs"


async def _held_through_a_switch(db_session: AsyncSession, tag: str):
    """A holding on a superseded listing, and a dividend due on its successor.

    The switch took effect on PREVIOUS_SESSION (Friday); the dividend's
    ex-date is DAY (Monday), so at 08:45 on DAY it is due, and it is owed
    to the predecessor's holder once that holder is on the successor.
    """
    from paperbull.market_data.instruments.models import InstrumentSuccession

    portfolio = await make_portfolio(db_session, f"switch-{tag}@example.com")
    pred = await make_instrument(db_session, symbol=f"SW{tag}", isin=f"INE0{tag}0A01026")
    succ = await make_instrument(db_session, symbol=f"SW{tag}", isin=f"INE0{tag}0A01034")
    holding = await make_holding(db_session, portfolio.id, pred.id)
    db_session.add(
        InstrumentSuccession(
            predecessor_id=pred.id,
            successor_id=succ.id,
            effective_date=PREVIOUS_SESSION,
            rule="auto",
            status="active",
            price_factor=None,
            evidence="test fixture",
            detected_at=NOW,
        )
    )
    await seed_due_dividend(db_session, succ, ex_date=DAY)
    await db_session.commit()
    return portfolio, pred, succ, holding


async def _holding_instrument(db_session: AsyncSession, holding_id: int) -> int:
    from paperbull.trading.models import Holding

    instrument_id = await db_session.scalar(
        select(Holding.instrument_id).where(Holding.id == holding_id)
    )
    assert instrument_id is not None
    return instrument_id


async def test_corporate_actions_apply_migrates_between_two_sweeps_once_successions_are_live(
    db_session: AsyncSession, job_deps: JobDeps, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISIN-successions S-F: actions, then migrations, then actions again.

    The successor's ₹5 dividend waits in the first sweep (its predecessor's
    holder has not migrated), the holding then moves, and the second sweep
    pays 100 x 5 = ₹500.00 on it: one pair claimed, one migrated.
    """
    monkeypatch.setattr(
        "paperbull.worker.tasks.get_settings", lambda: Settings(successions_live=True)
    )
    portfolio, _, succ, holding = await _held_through_a_switch(db_session, "L")
    job_deps.clock.set(datetime(2026, 9, 28, 3, 15, tzinfo=UTC))  # DAY 08:45 IST

    detail = await JOBS["corporate_actions_apply"](db_session, job_deps, DAY)

    assert detail == "claimed=1 pairs migrated=1 waiting=0"
    assert await _holding_instrument(db_session, holding.id) == succ.id
    from paperbull.trading import ledger

    assert await ledger.balance(db_session, portfolio.id) == Decimal("1000500.00")


async def test_corporate_actions_apply_leaves_holdings_alone_while_successions_are_off(
    db_session: AsyncSession, job_deps: JobDeps, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R8: nothing moves a holding until `successions_live` is on, and the
    sweep is what it was: the dividend reaches nobody on the successor."""
    monkeypatch.setattr(
        "paperbull.worker.tasks.get_settings", lambda: Settings(successions_live=False)
    )
    _, pred, _, holding = await _held_through_a_switch(db_session, "F")
    job_deps.clock.set(datetime(2026, 9, 28, 3, 15, tzinfo=UTC))

    detail = await JOBS["corporate_actions_apply"](db_session, job_deps, DAY)

    assert detail == "claimed=0 pairs"
    assert await _holding_instrument(db_session, holding.id) == pred.id


async def test_eod_ingest_migrates_after_the_ingest_once_successions_are_live(
    db_session: AsyncSession, job_deps: JobDeps, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S-E's post-EOD call: tonight's ingest is what makes a switch
    detectable, so the holder moves the same evening. The ingest itself is
    stubbed: what is under test is what runs after it, and in which state."""
    import paperbull.worker.tasks as tasks

    async def ingested(session: AsyncSession, deps: JobDeps, day: date) -> str:
        return "ingested"

    monkeypatch.setattr(tasks, "eod_ingest", ingested)
    _, pred, succ, holding = await _held_through_a_switch(db_session, "E")

    monkeypatch.setattr(tasks, "get_settings", lambda: Settings(successions_live=False))
    assert await JOBS["eod_ingest"](db_session, job_deps, DAY) == "ingested"
    assert await _holding_instrument(db_session, holding.id) == pred.id

    monkeypatch.setattr(tasks, "get_settings", lambda: Settings(successions_live=True))
    assert await JOBS["eod_ingest"](db_session, job_deps, DAY) == "ingested migrated=1 waiting=0"
    assert await _holding_instrument(db_session, holding.id) == succ.id


async def test_a_failed_post_eod_migration_does_not_fail_or_undo_the_ingest(
    db_session: AsyncSession, job_deps: JobDeps, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T4-R11, witnessed (fix round M-3): the ingest is committed before the
    migration runs, so a migration fault neither fails the job nor rolls the
    day's work back. The stubbed ingest writes a row -- standing in for the
    day's candles -- and the row survives the fault's rollback. Without the
    commit, the rollback would take it with the failed migration while the
    detail still read green.
    """
    import paperbull.worker.tasks as tasks

    async def ingested(session: AsyncSession, deps: JobDeps, day: date) -> str:
        await make_instrument(session, symbol="EODROW", isin="INE0EODROW01")
        return "ingested"

    async def broken(*args: object, **kwargs: object) -> object:
        raise RuntimeError("migration fault")

    monkeypatch.setattr(tasks, "eod_ingest", ingested)
    monkeypatch.setattr(tasks, "run_due_successions", broken)
    monkeypatch.setattr(tasks, "get_settings", lambda: Settings(successions_live=True))

    assert await JOBS["eod_ingest"](db_session, job_deps, DAY) == "ingested migrated=failed"
    assert (
        await db_session.scalar(
            select(func.count()).select_from(Instrument).where(Instrument.symbol == "EODROW")
        )
        == 1
    )


async def test_a_holiday_run_is_recorded_as_skipped_through_the_runner(
    settings: Settings, db_session: AsyncSession
) -> None:
    # The status itself, not just the exception: `run_job` is what turns a
    # `SkipJob` into SKIPPED, so this is the assertion that would catch the
    # job returning a string again.
    await make_portfolio(db_session, "snap-holiday-status@example.com")
    await db_session.commit()
    clock = FakeClock(SATURDAY_EVENING)

    outcome = await run_scheduled(
        "snapshot_portfolios", JOBS["snapshot_portfolios"], settings=settings, clock=clock
    )

    assert outcome.status is JobStatus.SKIPPED
    assert "not a trading session" in outcome.detail


async def test_a_late_bhavcopy_fails_the_run_and_the_next_tick_recovers_the_evening(
    settings: Settings, db_session: AsyncSession
) -> None:
    """M2d whole-branch review, F2 -- the measured scenario, end to end.

    An open holding with no close for today is exactly what a bhavcopy
    landing after 18:45 looks like: routine, and the whole reason the
    schedule waits until 18:45 at all. Measured on the pre-fix code,
    `snapshots=0/1` recorded **succeeded**, so the retry tick found a
    terminal status and returned `ran=False` -- that trading day had no
    snapshot, ever, and a permanent hole in the equity curve reported
    green.

    Run through `run_scheduled` rather than the job function alone,
    because the defect was in the recorded *status* and its terminality,
    neither of which the job function can show on its own.

    `still_trading` is load-bearing since item 31's narrowing: it is what
    makes this the *late file* case rather than the delisted one. Left at
    `make_instrument`'s defaults (off the master, never traded) the holding
    is unpriceable, the run is correctly recorded `succeeded`, and this test
    would be silently measuring the other branch.
    """
    portfolio = await make_portfolio(db_session, "snap-late-bhavcopy@example.com")
    instrument = await make_instrument(db_session)
    await still_trading(db_session, instrument)
    await make_holding(db_session, portfolio.id, instrument.id)
    await db_session.commit()
    clock = FakeClock(AFTER_CLOSE)

    first = await run_scheduled(
        "snapshot_portfolios", JOBS["snapshot_portfolios"], settings=settings, clock=clock
    )

    assert first.status is JobStatus.FAILED
    assert "snapshots=0/1" in first.detail
    assert await db_session.scalar(select(func.count()).select_from(PortfolioSnapshot)) == 0

    # The bhavcopy lands late.
    await put_candle(db_session, instrument.id, DAY, "1300.0000")
    await db_session.commit()

    # The retry tick -- the same trading date, which is the only tick that
    # could ever recover this evening.
    second = await run_scheduled(
        "snapshot_portfolios", JOBS["snapshot_portfolios"], settings=settings, clock=clock
    )

    assert second.ran is True, "FAILED must not be terminal, or the evening is lost"
    assert second.status is JobStatus.SUCCEEDED
    assert second.detail == "snapshots=1/1"
    assert second.attempts == 2
    rows = (await db_session.scalars(select(PortfolioSnapshot))).all()
    assert [(row.portfolio_id, row.snapshot_date) for row in rows] == [(portfolio.id, DAY)]


async def test_no_active_portfolios_is_a_success_not_a_retryable_failure(
    settings: Settings, db_session: AsyncSession
) -> None:
    # The case the fix must *not* collapse into the one above: nothing to
    # do is not the same as something left undone. An archived-only
    # installation would otherwise fail and retry every evening forever.
    portfolio = await make_portfolio(db_session, "snap-archived-only@example.com")
    portfolio.status = PortfolioStatus.ARCHIVED
    await db_session.commit()

    outcome = await run_scheduled(
        "snapshot_portfolios",
        JOBS["snapshot_portfolios"],
        settings=settings,
        clock=FakeClock(AFTER_CLOSE),
    )

    assert outcome.status is JobStatus.SUCCEEDED
    assert outcome.detail == "snapshots=0/0"


async def test_one_portfolios_missing_close_does_not_cost_the_others_their_row(
    settings: Settings, db_session: AsyncSession
) -> None:
    # The raise happens after the loop, never inside it, so every portfolio
    # that *could* be valued still was -- and its commit survives the
    # exception that `run_job` rolls the session back on.
    priced = await make_portfolio(db_session, "snap-priced@example.com")
    unpriced = await make_portfolio(db_session, "snap-unpriced@example.com")
    held = await make_instrument(db_session)
    await still_trading(db_session, held)  # the late-file case, not the delisted one
    await make_holding(db_session, unpriced.id, held.id)
    await db_session.commit()

    outcome = await run_scheduled(
        "snapshot_portfolios",
        JOBS["snapshot_portfolios"],
        settings=settings,
        clock=FakeClock(AFTER_CLOSE),
    )

    assert outcome.status is JobStatus.FAILED
    assert "snapshots=1/2" in outcome.detail
    rows = (await db_session.scalars(select(PortfolioSnapshot))).all()
    assert [row.portfolio_id for row in rows] == [priced.id]


async def test_a_delisted_holding_completes_the_run_instead_of_failing_forever(
    settings: Settings, db_session: AsyncSession
) -> None:
    """Deferred note item 31, the measured scenario.

    F2 made a run that writes nothing record `failed` so a late bhavcopy
    retries. But snapshots refuse to value a holding at a stale price, and
    §4.5 anticipates frozen holdings -- so one portfolio holding a delisted
    scrip made this job fail **every evening forever**: three red ticks a
    night (18:45, 21:30, 23:30), repeating the next day, with
    `/system/status` redacting the detail to `"RuntimeError"` outside dev.
    The retry worked and the alarm did not: with the light permanently red,
    the late bhavcopy F2 exists to catch became invisible.

    Run through `run_scheduled` twice, because the defect was in the
    recorded status *and its terminality* -- a job that merely returns a
    string tells you nothing about whether the next tick will run again.
    """
    portfolio = await make_portfolio(db_session, "snap-delisted@example.com")
    gone = await make_instrument(db_session)
    await delisted(db_session, gone)
    await make_holding(db_session, portfolio.id, gone.id)
    await db_session.commit()
    clock = FakeClock(AFTER_CLOSE)

    first = await run_scheduled(
        "snapshot_portfolios", JOBS["snapshot_portfolios"], settings=settings, clock=clock
    )

    assert first.status is JobStatus.SUCCEEDED
    # The count is in the detail, which is what an operator reads: a
    # succeeded detail is never redacted, so the cause survives to
    # production unlike the `"RuntimeError"` this replaces.
    assert first.detail == "snapshots=0/1 unpriceable=1"
    # The data behaviour is untouched: still no row, because a historical
    # series carries no badge to explain a stale price.
    assert await db_session.scalar(select(func.count()).select_from(PortfolioSnapshot)) == 0

    # And it is terminal, so the evening is not re-attempted three times a
    # night forever for something no retry can fix.
    second = await run_scheduled(
        "snapshot_portfolios", JOBS["snapshot_portfolios"], settings=settings, clock=clock
    )
    assert second.ran is False
    assert second.status is JobStatus.SUCCEEDED


async def test_one_delisted_holding_does_not_hide_another_portfolios_late_close(
    settings: Settings, db_session: AsyncSession
) -> None:
    # The case the narrowing must not over-reach into, and the sharpest
    # statement of item 31's harm: once any user holds a delisted scrip the
    # job was permanently red, so a genuinely late bhavcopy elsewhere was
    # invisible. Both portfolios are unpriced here; only one of them is
    # unpriceable, and that one must not make the run look done.
    frozen = await make_portfolio(db_session, "snap-both-frozen@example.com")
    waiting = await make_portfolio(db_session, "snap-both-waiting@example.com")
    gone = await make_instrument(db_session, symbol="DELISTED", isin="INE000D01010")
    live = await make_instrument(db_session)
    await delisted(db_session, gone)
    await still_trading(db_session, live)
    await make_holding(db_session, frozen.id, gone.id)
    await make_holding(db_session, waiting.id, live.id)
    await db_session.commit()
    clock = FakeClock(AFTER_CLOSE)

    first = await run_scheduled(
        "snapshot_portfolios", JOBS["snapshot_portfolios"], settings=settings, clock=clock
    )

    assert first.status is JobStatus.FAILED
    assert "snapshots=0/2 unpriceable=1" in first.detail

    # The bhavcopy lands late; the live holding's evening is recovered and
    # the delisted one is still counted rather than silently dropped.
    await put_candle(db_session, live.id, DAY, "1300.0000")
    await db_session.commit()

    second = await run_scheduled(
        "snapshot_portfolios", JOBS["snapshot_portfolios"], settings=settings, clock=clock
    )

    assert second.ran is True, "FAILED must not be terminal, or the late evening is lost"
    assert second.status is JobStatus.SUCCEEDED
    assert second.detail == "snapshots=1/2 unpriceable=1"
    rows = (await db_session.scalars(select(PortfolioSnapshot))).all()
    assert [row.portfolio_id for row in rows] == [waiting.id]


# --- market_mood_sync (M3b Task 7) --------------------------------------------


async def test_market_mood_sync_is_skipped_on_a_calendar_holiday(
    db_session: AsyncSession, job_deps: JobDeps
) -> None:
    """A weekday NSE holiday, not a Saturday (Task 7 review, finding 6):

    a Saturday already fails `day.weekday() < 5`, with no calendar row at
    all, so a sabotage that replaced the real calendar gate with that
    same weekday check passed this test unchanged. Republic Day 2026-01-26
    is a real NSE holiday that falls on a Monday -- only an explicit
    `market_calendar` row, read through `load_calendar`, can tell it apart
    from an ordinary trading day.
    """
    holiday = date(2026, 1, 26)
    assert holiday.weekday() < 5, "must be a weekday, or the old sabotage would pass again"
    db_session.add(CalendarRow(day=holiday, is_trading=False, session_note="Republic Day"))
    await db_session.commit()

    with pytest.raises(SkipJob, match="not a trading day"):
        await JOBS["market_mood_sync"](db_session, job_deps, holiday)


async def test_a_missing_nifty_close_fails_the_run_and_a_later_close_recovers_it(
    settings: Settings, db_session: AsyncSession
) -> None:
    """R-K: a trading day with no `index:nifty_50` close yet fails (retryable),

    and the 23:45 retry recovers it once the close lands -- the same shape
    `test_a_late_bhavcopy_fails_the_run_and_the_next_tick_recovers_the_evening`
    pins for `snapshot_portfolios`, with a missing index close standing in
    for a missing bhavcopy.
    """
    clock = FakeClock(AFTER_CLOSE)
    # Candles are in (L4's gate passes), so the close is the only thing missing.
    instrument = await make_instrument(db_session, symbol="MOODW", isin="INEMOODW0101")
    await put_candle(db_session, instrument.id, DAY, "100")
    await db_session.commit()

    first = await run_scheduled(
        "market_mood_sync", JOBS["market_mood_sync"], settings=settings, clock=clock, day=DAY
    )
    assert first.status is JobStatus.FAILED
    assert "no index:nifty_50 close" in first.detail

    await upsert_points(
        db_session, [SeriesPoint(keys.NIFTY_50, DAY, Decimal("20000"))], source="test", clock=clock
    )
    await db_session.commit()

    second = await run_scheduled(
        "market_mood_sync", JOBS["market_mood_sync"], settings=settings, clock=clock, day=DAY
    )
    assert second.ran is True, "FAILED must not be terminal, or the evening's retry is lost"
    assert second.status is JobStatus.SUCCEEDED
    assert second.detail.startswith("score=")
    assert second.attempts == 2
    # Finding 4: one instrument with one candle and no history has no
    # previous close, no 50/200-session window and no 252-session high/low,
    # so the four breadth components belong in `missing_inputs` -- the
    # plan's own property, reported by *value*, not by
    # `ComponentScore.status` (which reads "unweighted" for every one of
    # them regardless, since none is ever weighted in this short fixture).
    for key in ("ad_fraction", "above_50dma", "above_200dma", "nh_nl"):
        assert key in second.detail


async def test_run_scheduled_records_job_for_ist_date(
    settings: Settings, db_session: AsyncSession
) -> None:
    clock = FakeClock(datetime(2026, 9, 15, 20, 0, tzinfo=UTC))  # 01:30 IST on the 16th
    seen: list[date] = []

    async def job(session: AsyncSession, deps: JobDeps, day: date) -> str:
        seen.append(day)
        assert deps.clock is clock
        return "done"

    outcome = await run_scheduled("demo_job", job, settings=settings, clock=clock)
    assert outcome.status is JobStatus.SUCCEEDED and seen == [date(2026, 9, 16)]
    row = await db_session.scalar(select(JobRun).where(JobRun.job_name == "demo_job"))
    assert row is not None and row.trading_date == date(2026, 9, 16)


# ------------------------------------------------ M3e Task 6: arena_models --


def test_arena_models_is_scheduled_at_2350_and_0715_and_gated() -> None:
    """Task 6 fix round I2: both runner entries are committed, pointing at
    the constants (defined above `BEAT_SCHEDULE`, so the module imports)."""
    assert BEAT_SCHEDULE["arena-models-2350"] == {
        "task": "paperbull.arena_models",
        "schedule": ARENA_MODELS_SCHEDULE,
    }
    assert BEAT_SCHEDULE["arena-models-catchup-0715"] == {
        "task": "paperbull.arena_models",
        "schedule": ARENA_MODELS_CATCHUP_SCHEDULE,
    }
    assert "paperbull.arena_models" in celery_app.tasks


def test_arena_models_live_is_off_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PAPERBULL_ARENA_MODELS_LIVE", raising=False)
    assert Settings(_env_file=None).arena_models_live is False


async def test_with_the_flag_off_both_arena_tasks_skip_and_write_nothing(
    pg_urls: PgUrls, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "paperbull.worker.tasks.get_settings",
        lambda: Settings(database_url=pg_urls.async_url, arena_models_live=False),
    )
    clock = FakeClock(datetime(2026, 7, 2, 0, 30, tzinfo=UTC))
    assert await _arena_models(clock=clock) == "skipped: arena_models_live off"
    assert await _arena_backtest_semiannual(clock=clock) == "skipped: arena_models_live off"
    assert await db_session.scalar(select(func.count()).select_from(JobRun)) == 0
    assert await db_session.scalar(text("SELECT count(*) FROM strategy_backtests")) == 0


@pytest.mark.parametrize(
    ("schedule", "hour", "minute"),
    [(ARENA_MODELS_SCHEDULE, 23, 50), (ARENA_MODELS_CATCHUP_SCHEDULE, 7, 15)],
)
def test_the_arena_models_schedules_fire_at_2350_and_0715_ist(
    schedule: object, hour: int, minute: int
) -> None:
    """R-I, asked of each crontab's next fire instant (never its arguments):
    23:50 IST, after the 23:45 mood retry, and the 07:15 IST catch-up,
    before the 07:30 corporate-actions ingest."""
    now = celery_app.now()
    assert str(now.tzinfo) == "Asia/Kolkata"
    computed = now + schedule.remaining_estimate(now)  # type: ignore[attr-defined]
    rounded = (computed + timedelta(seconds=1)).replace(second=0, microsecond=0)
    assert (rounded.hour, rounded.minute) == (hour, minute)
    assert timedelta(0) < rounded - now <= timedelta(days=1)


def test_the_catch_up_precedes_the_morning_actions_and_the_night_run_follows_the_mood() -> None:
    def minutes(schedule: object) -> int:
        return next(iter(schedule.hour)) * 60 + next(iter(schedule.minute))  # type: ignore[attr-defined]

    assert minutes(ARENA_MODELS_CATCHUP_SCHEDULE) < minutes(
        BEAT_SCHEDULE["corporate-actions-daily"]["schedule"]
    )
    assert minutes(BEAT_SCHEDULE["market-mood-retry-2345"]["schedule"]) < minutes(
        ARENA_MODELS_SCHEDULE
    )


async def test_arena_models_books_the_sessions_and_records_the_job(
    pg_urls: PgUrls, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.recommendations.arena_fixtures import (
        Scripted,
        by_day,
        launch,
        make_bar,
        make_instrument,
        night_of,
        spec_for,
        w,
    )

    monkeypatch.setattr(
        "paperbull.worker.tasks.get_settings",
        lambda: Settings(database_url=pg_urls.async_url, arena_models_live=True),
    )
    day = date(2026, 1, 5)
    a = await make_instrument(db_session)
    await make_bar(db_session, a, day, close="100")
    strategy = Scripted(by_day({day: [w(a, "0.5")]}))
    spec = spec_for(strategy)
    await launch(db_session, [spec], day)

    detail = await _arena_models(clock=night_of(day), entrants=[spec])
    assert detail.startswith("succeeded: sessions=1")
    row = await db_session.scalar(
        select(JobRun).where(JobRun.job_name == "arena_models", JobRun.trading_date == day)
    )
    assert row is not None and row.status == JobStatus.SUCCEEDED

    # The next weekday's night with no candles yet: retryable, recorded failed.
    later = await _arena_models(clock=night_of(date(2026, 1, 6)), entrants=[spec])
    assert later.startswith("failed:") and "awaiting_candles=2026-01-06" in later


def _arena_on(monkeypatch: pytest.MonkeyPatch, pg_urls: PgUrls) -> None:
    monkeypatch.setattr(
        "paperbull.worker.tasks.get_settings",
        lambda: Settings(database_url=pg_urls.async_url, arena_models_live=True),
    )


async def test_the_0715_and_2350_ticks_serve_their_own_nights(
    pg_urls: PgUrls, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review I1, T6-R12. Monday 23:50 books Monday (key Monday). Tuesday
    07:15 serves Monday's night too: the succeeded row is terminal, so it
    does not run again. Tuesday's candles land; Tuesday 23:50 is a new night
    and books Tuesday -- it no longer returns the morning's stale result."""
    from tests.recommendations.arena_fixtures import (
        Scripted,
        by_day,
        ist,
        launch,
        make_bar,
        make_instrument,
        night_of,
        spec_for,
        w,
    )

    _arena_on(monkeypatch, pg_urls)
    monday, tuesday = date(2026, 1, 5), date(2026, 1, 6)
    a = await make_instrument(db_session)
    await make_bar(db_session, a, monday, close="100")
    strategy = Scripted(by_day({monday: [w(a, "0.5")], tuesday: [w(a, "0.5")]}))
    spec = spec_for(strategy)
    await launch(db_session, [spec], monday)

    assert (await _arena_models(clock=night_of(monday), entrants=[spec])).startswith(
        "succeeded: sessions=1"
    )
    morning = await _arena_models(clock=FakeClock(ist(tuesday, 7, 15)), entrants=[spec])
    assert morning.startswith(
        "succeeded: sessions=1 through=2026-01-05"
    )  # the same row, not re-run
    await make_bar(db_session, a, tuesday, close="100")
    await db_session.commit()
    evening = await _arena_models(clock=night_of(tuesday), entrants=[spec])
    assert evening.startswith("succeeded: sessions=1 through=2026-01-06")
    keys = list(
        await db_session.scalars(
            select(JobRun.trading_date)
            .where(JobRun.job_name == "arena_models")
            .order_by(JobRun.trading_date)
        )
    )
    assert keys == [monday, tuesday]


async def test_a_0715_tick_with_the_nights_candles_still_missing_fails_retryably(
    pg_urls: PgUrls, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review I1: 07:15 on Tuesday serves Monday's night. With Monday's
    candles still missing it is `failed` (retryable), keyed Monday, not a
    success with the night unbooked."""
    from tests.recommendations.arena_fixtures import (
        Scripted,
        by_day,
        ist,
        launch,
        make_bar,
        make_instrument,
        spec_for,
    )

    _arena_on(monkeypatch, pg_urls)
    friday, monday = date(2026, 1, 2), date(2026, 1, 5)
    a = await make_instrument(db_session)
    await make_bar(db_session, a, friday, close="100")
    strategy = Scripted(by_day({}))
    spec = spec_for(strategy)
    await launch(db_session, [spec], friday)

    detail = await _arena_models(clock=FakeClock(ist(date(2026, 1, 6), 7, 15)), entrants=[spec])
    assert detail.startswith("failed:") and "awaiting_candles=2026-01-05" in detail
    row = await db_session.scalar(select(JobRun).where(JobRun.job_name == "arena_models"))
    assert row is not None and (row.trading_date, row.status) == (monday, JobStatus.FAILED)


async def test_the_0845_job_books_last_night_before_its_sweep_applies_today(
    pg_urls: PgUrls,
    db_session: AsyncSession,
    job_deps: JobDeps,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """C1(b), T6-R11, the morning herd: D1's 23:50 and D2's 07:15 ticks were
    missed. At 08:45 on D2 the corporate-actions job first books D1 (the
    4,877 buy and the 970 top-up signal), then its sweep applies D2's 1:5
    split to the 4,877. D2's own tick then books the rescaled top-up:
    **29,235**. A runner after the sweep would have found the split already
    applied with D1 unbooked and stopped the portfolio for good."""
    from paperbull.recommendations.arena.runner import run_models
    from tests.recommendations.arena_fixtures import (
        NOW as FIXTURE_NOW,
    )
    from tests.recommendations.arena_fixtures import (
        Scripted,
        by_day,
        ist,
        launch,
        make_bar,
        make_instrument,
        night_of,
        spec_for,
        w,
    )

    _arena_on(monkeypatch, pg_urls)
    d0, d1, d2 = date(2026, 1, 5), date(2026, 1, 6), date(2026, 1, 7)
    a = await make_instrument(db_session)
    await make_bar(db_session, a, d0, close="100")
    await make_bar(db_session, a, d1, close="100")
    db_session.add(
        CorporateAction(
            instrument_id=a,
            isin="INEXXXXXXXXX",
            symbol="A",
            ex_date=d2,
            record_date=None,
            kind=ActionKind.SPLIT.value,
            price_factor=Decimal("0.2"),
            dividend_amount=None,
            subject="Face value split from Rs 10 to Rs 2",
            created_at=FIXTURE_NOW,
            applied_at=None,
        )
    )
    strategy = Scripted(by_day({d0: [w(a, "0.5")], d1: [w(a, "0.6")], d2: [w(a, "0.6")]}))
    spec = spec_for(strategy)
    pid = (await launch(db_session, [spec], d0))[strategy.code]
    monkeypatch.setattr("paperbull.recommendations.arena.runner.ENTRANTS", (spec,))
    sm = make_sessionmaker(make_engine(pg_urls.async_url))
    await run_models(sm, night_of(d0), through=d0, entrants=[spec])

    job_deps.clock.set(ist(d2, 8, 45))  # type: ignore[attr-defined]
    detail = await JOBS["corporate_actions_apply"](db_session, job_deps, d2)
    await db_session.commit()
    assert "arena_sessions=1" in detail and "needs_replay" not in detail
    held = await db_session.scalar(
        select(Holding.qty)
        .where(Holding.portfolio_id == pid)
        .execution_options(populate_existing=True)
    )
    assert held == Decimal("24385")  # D1's 4,877, scaled by the sweep

    await make_bar(db_session, a, d2, close="20", open_="20")
    await db_session.commit()
    report = await run_models(sm, night_of(d2), through=d2, entrants=[spec])
    assert report.stopped == ()
    held = await db_session.scalar(
        select(Holding.qty)
        .where(Holding.portfolio_id == pid)
        .execution_options(populate_existing=True)
    )
    assert held == Decimal("29235")


async def test_a_permanent_stop_is_recorded_as_needs_replay(
    pg_urls: PgUrls, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """I3, T6-R17: a stop no retry clears is `failed` with the
    `ArenaNeedsReplay` class and `needs_replay=N` leading the detail, so the
    status page can tell it from a retryable failure in production."""
    from tests.recommendations.arena_fixtures import (
        Scripted,
        by_day,
        launch,
        make_bar,
        make_instrument,
        night_of,
        spec_for,
    )

    _arena_on(monkeypatch, pg_urls)
    day = date(2026, 1, 5)
    a = await make_instrument(db_session)
    await make_bar(db_session, a, day, close="100")
    await launch(db_session, [spec_for(Scripted(by_day({}), code="retired"))], day)
    detail = await _arena_models(clock=night_of(day), entrants=[])
    assert detail.startswith("failed: ArenaNeedsReplay: needs_replay=1 ")
    assert "STOP[retired@None]: no runnable entrant" in detail


async def test_an_afternoon_wake_does_not_use_up_the_nights_key(
    pg_urls: PgUrls, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Re-review N2, T6-R20, the reviewer's case. Monday 23:50 books Monday.
    A 13:00 Tuesday wake (Tuesday's session not closed yet) serves Monday's
    night: Monday's key has succeeded, so nothing is recorded for night
    Tuesday. Tuesday's candles land, and Tuesday 23:50 books Tuesday."""
    from tests.recommendations.arena_fixtures import (
        Scripted,
        by_day,
        ist,
        launch,
        make_bar,
        make_instrument,
        night_of,
        spec_for,
        w,
    )

    _arena_on(monkeypatch, pg_urls)
    monday, tuesday = date(2026, 1, 5), date(2026, 1, 6)
    a = await make_instrument(db_session)
    await make_bar(db_session, a, monday, close="100")
    strategy = Scripted(by_day({monday: [w(a, "0.5")], tuesday: [w(a, "0.5")]}))
    spec = spec_for(strategy)
    await launch(db_session, [spec], monday)

    await _arena_models(clock=night_of(monday), entrants=[spec])
    afternoon = await _arena_models(clock=FakeClock(ist(tuesday, 13, 0)), entrants=[spec])
    assert afternoon.startswith("succeeded: sessions=1 through=2026-01-05")  # Monday's row
    tuesday_rows = await db_session.scalar(
        select(func.count())
        .select_from(JobRun)
        .where(JobRun.job_name == "arena_models", JobRun.trading_date == tuesday)
    )
    assert tuesday_rows == 0

    await make_bar(db_session, a, tuesday, close="100")
    await db_session.commit()
    evening = await _arena_models(clock=night_of(tuesday), entrants=[spec])
    assert evening.startswith("succeeded: sessions=1 through=2026-01-06")


async def test_a_late_bhavcopy_never_leaves_a_model_portfolio_behind_an_applied_split(
    pg_urls: PgUrls,
    db_session: AsyncSession,
    job_deps: JobDeps,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Re-review N3, T6-R21, the late-backfill shape that used to STOP. A is
    held at 4,877 after D1. D2's bhavcopy is late. A 1:5 split goes ex D3.

    - 08:45 D3: the runner has nothing to book (D2 missing), and the sweep
      holds the portfolio back: 4,877 unscaled, the action unstamped.
    - D2 is backfilled and D3 prints. 23:50 D3 books D2 (nothing applied
      past it), then waits at D3 for the split.
    - 08:45 D4: the sweep applies the split through the late path
      (4,877 -> 24,385) and stamps it; the runner books D3.

    No permanent stop, no skipped session. Applying the split at 08:45 D3
    instead (no hold-back) makes the D2 booking a `needs_replay` stop."""
    from paperbull.recommendations.arena.runner import run_models
    from paperbull.research.strategy import RebalanceSchedule
    from tests.recommendations.arena_fixtures import NOW as FIXTURE_NOW
    from tests.recommendations.arena_fixtures import (
        Scripted,
        by_day,
        ist,
        launch,
        make_bar,
        make_instrument,
        night_of,
        spec_for,
        w,
    )

    _arena_on(monkeypatch, pg_urls)
    d0, d1, d2, d3, d4 = (date(2026, 1, d) for d in (5, 6, 7, 8, 9))
    a = await make_instrument(db_session)
    await make_bar(db_session, a, d0, close="100")
    await make_bar(db_session, a, d1, close="100")
    db_session.add(
        CorporateAction(
            instrument_id=a,
            isin="INEXXXXXXXXX",
            symbol="A",
            ex_date=d3,
            record_date=None,
            kind=ActionKind.SPLIT.value,
            price_factor=Decimal("0.2"),
            dividend_amount=None,
            subject="Face value split from Rs 10 to Rs 2",
            created_at=FIXTURE_NOW,
            applied_at=None,
        )
    )
    strategy = Scripted(by_day({d0: [w(a, "0.5")]}), rebalance=RebalanceSchedule.WEEKLY)
    spec = spec_for(strategy)
    pid = (await launch(db_session, [spec], d0))[strategy.code]
    monkeypatch.setattr("paperbull.recommendations.arena.runner.ENTRANTS", (spec,))
    engine = make_engine(pg_urls.async_url)
    sm = make_sessionmaker(engine)

    async def held() -> Decimal | None:
        qty: Decimal | None = await db_session.scalar(
            select(Holding.qty)
            .where(Holding.portfolio_id == pid)
            .execution_options(populate_existing=True)
        )
        return qty

    async def stamped() -> bool:
        return bool(
            await db_session.scalar(
                text(
                    "SELECT applied_at IS NOT NULL FROM corporate_actions WHERE instrument_id = :a"
                ),
                {"a": a},
            )
        )

    try:
        await run_models(sm, night_of(d1), entrants=[spec])
        assert await held() == Decimal("4877")

        job_deps.clock.set(ist(d3, 8, 45))  # type: ignore[attr-defined]
        await JOBS["corporate_actions_apply"](db_session, job_deps, d3)
        await db_session.commit()
        assert await held() == Decimal("4877") and not await stamped()

        await make_bar(db_session, a, d2, close="100")
        await make_bar(db_session, a, d3, close="20", open_="20")
        await db_session.commit()
        night = await run_models(sm, night_of(d3), entrants=[spec])
        assert [r.session_date for r in night.processed] == [d2]
        assert [(s.session_date, s.retryable) for s in night.stopped] == [(d3, True)]

        job_deps.clock.set(ist(d4, 8, 45))  # type: ignore[attr-defined]
        detail = await JOBS["corporate_actions_apply"](db_session, job_deps, d4)
        await db_session.commit()
        assert "needs_replay" not in detail
        assert await stamped()
        assert await held() == Decimal("24385")  # the late path scaled D1's 4,877

        # The next tick (the runner ran before this sweep) books D3.
        later = await run_models(sm, FakeClock(ist(d4, 9, 0)), entrants=[spec])
        assert later.stopped == ()
        rows = list(
            await db_session.scalars(
                select(text("session_date"))
                .select_from(text("arena_model_runs"))
                .where(text(f"portfolio_id = {pid}"))
                .order_by(text("session_date"))
            )
        )
        assert rows == [d0, d1, d2, d3]
        assert await held() == Decimal("24385")
    finally:
        await engine.dispose()


def test_the_worker_and_beat_start_without_vectorbt() -> None:
    """The live worker and beat containers have no `vectorbt`. On 2026-12-10 a
    top-level Arena import in this module pulled in the research backtester,
    which imports it, and both processes failed to start: no nightly job ran
    for two trading days. Importing the modules they load must never need it.
    Run in a fresh interpreter so this suite's own imports can't mask it."""
    import subprocess
    import sys

    code = (
        "import sys; sys.modules['vectorbt'] = None\n"
        "import paperbull.worker.celery_app, paperbull.worker.tasks\n"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr[-2000:]


# ----------------------------------------- M3e Task 7: arena_champions --


def test_arena_champions_monthly_is_scheduled_and_gated() -> None:
    entry = BEAT_SCHEDULE["arena-champions-monthly"]
    assert entry == {
        "task": "paperbull.arena_champions_monthly",
        "schedule": ARENA_CHAMPIONS_SCHEDULE,
    }
    assert "paperbull.arena_champions_monthly" in celery_app.tasks


def test_the_monthly_champion_fires_at_0630_ist_on_the_2nd() -> None:
    """R-I: "the 2nd, 06:30 IST", asked of the next fire instant."""
    now = celery_app.now()
    assert str(now.tzinfo) == "Asia/Kolkata"
    computed = now + ARENA_CHAMPIONS_SCHEDULE.remaining_estimate(now)
    rounded = (computed + timedelta(seconds=1)).replace(second=0, microsecond=0)
    assert (rounded.day, rounded.hour, rounded.minute) == (2, 6, 30)
    assert timedelta(0) < rounded - now <= timedelta(days=31)


async def test_with_the_flag_off_the_monthly_champion_skips_and_writes_nothing(
    pg_urls: PgUrls, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "paperbull.worker.tasks.get_settings",
        lambda: Settings(database_url=pg_urls.async_url, arena_models_live=False),
    )
    clock = FakeClock(datetime(2027, 2, 2, 1, 0, tzinfo=UTC))
    assert await _arena_champions_monthly(clock=clock) == "skipped: arena_models_live off"
    assert await db_session.scalar(select(func.count()).select_from(JobRun)) == 0
    assert await db_session.scalar(text("SELECT count(*) FROM strategy_champions")) == 0


async def test_the_monthly_champion_appends_one_live_monthly_evaluation_per_day(
    pg_urls: PgUrls, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flag on: six rows, `basis = 'live_monthly'`, committed by `run_job`;
    a replayed tick the same day (the wake-up herd) appends nothing more."""
    monkeypatch.setattr(
        "paperbull.worker.tasks.get_settings",
        lambda: Settings(database_url=pg_urls.async_url, arena_models_live=True),
    )
    clock = FakeClock(datetime(2027, 2, 2, 1, 0, tzinfo=UTC))  # 06:30 IST on the 2nd

    detail = await _arena_champions_monthly(clock=clock)
    again = await _arena_champions_monthly(clock=clock)

    assert detail.startswith("succeeded")
    assert "swing/default=-" in detail
    assert again.startswith("succeeded")
    rows = (
        await db_session.execute(text("SELECT basis, count(*) FROM strategy_champions GROUP BY 1"))
    ).all()
    assert [tuple(r) for r in rows] == [("live_monthly", 6)]
    run = await db_session.scalar(
        select(JobRun).where(
            JobRun.job_name == "arena_champions", JobRun.trading_date == date(2027, 2, 2)
        )
    )
    assert run is not None and run.attempts == 1


# ------------------------- M3e Task 11: the 08:45 job and the Arena hooks --


async def test_with_vectorbt_missing_the_morning_job_still_applies_a_users_split(
    pg_urls: PgUrls, redis_url: str, db_session: AsyncSession, tmp_path: Path
) -> None:
    """F2, T11-R3. The flag on, an image without `vectorbt`: the runner's
    import fails inside the first hook, the hold-back is read through
    `live_data` (which never needs it), and the users' sweep runs. Before the
    fix the import sat outside the hook's `try` and the second hook imported
    the runner too, so the job failed before any user action was applied,
    every morning.

    A fresh interpreter, as in `test_the_worker_and_beat_start_without_vectorbt`
    -- this suite has `vectorbt` loaded already, so only a new process can
    really block it -- running the real job through `run_scheduled` against
    this test's own Postgres and Redis containers. ` arena=failed` in the
    detail is the proof the flag was on and the import was refused; the
    scaled holding is the proof the sweep ran anyway."""
    import os
    import subprocess
    import sys

    from tests.trading.test_corporate_actions import _make_model_portfolio, _seed_action, _stored

    user = await make_portfolio(db_session, "t11-novbt@example.com")
    await _make_model_portfolio(db_session, strategy_code="T11_NOVBT")
    instrument = await make_instrument(db_session, symbol="T11V", isin="INET11V00001")
    holding = await make_holding(db_session, user.id, instrument.id)
    await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.SPLIT,
        subject="From Rs 10/- Per Share To Rs 2/- Per Share",
        price_factor=Decimal("0.2"),
    )
    await db_session.commit()

    code = f"""
import sys
sys.modules["vectorbt"] = None
import asyncio
from datetime import UTC, datetime
from pathlib import Path
from paperbull.config import Settings
from paperbull.platform.clock import FakeClock
from paperbull.worker import tasks
from paperbull.worker.runtime import run_scheduled

settings = Settings(
    _env_file=None,
    env="test",
    database_url={pg_urls.async_url!r},
    redis_url={redis_url!r},
    cache_dir=Path({str(tmp_path)!r}),
    arena_models_live=True,
)
tasks.get_settings = lambda: settings
outcome = asyncio.run(
    run_scheduled(
        "corporate_actions_apply",
        tasks.JOBS["corporate_actions_apply"],
        settings=settings,
        clock=FakeClock(datetime(2026, 9, 28, 3, 15, tzinfo=UTC)),
    )
)
assert "paperbull.research.backtest" not in sys.modules
print(f"{{outcome.status}}|{{outcome.detail}}")
"""
    env = {
        **os.environ,
        "PAPERBULL_DATABASE_URL": pg_urls.async_url,
        "PAPERBULL_REDIS_URL": redis_url,
        "PAPERBULL_ARENA_MODELS_LIVE": "true",
    }
    result = await asyncio.to_thread(
        subprocess.run, [sys.executable, "-c", code], capture_output=True, text=True, env=env
    )
    assert result.returncode == 0, result.stderr[-3000:]
    assert result.stdout.strip().splitlines()[-1] == "succeeded|claimed=1 pairs arena=failed"
    assert await _stored(db_session, holding) == (Decimal("500.00000000"), Decimal("250.0000"))


async def test_if_the_hold_back_cannot_be_read_every_model_portfolio_is_held_back(
    pg_urls: PgUrls,
    db_session: AsyncSession,
    job_deps: JobDeps,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F2, T11-R3's fallback. Reading which model portfolios are behind
    fails: every *active* one is held back from every action, not none, and
    the detail says so. The user holding the same split is applied; the
    active model's holding is not, and the action stays unstamped for
    tomorrow's sweep.

    **The injected failure is a real SQL error inside the read** (T12-R1, the
    T11 re-review's N-1): `SELECT 1/0` through the job's own session aborts
    its transaction, exactly as a database fault in `first_unbooked_sessions`
    would. The fallback's `session.rollback()` is then what lets its own
    `portfolios` read run at all; without it that read hits the aborted
    transaction and the users' sweep fails. A Python error raised before any
    SQL (this test's first version) left the transaction clean and the
    rollback unwitnessed.

    **An archived model portfolio holding the name is applied, not held
    back** (T12-R3, N-5): the fallback reads `status = ACTIVE`, and an
    archived book's split must still apply (Ruling 19). 100 @ ₹1,250 ->
    500 @ ₹250, like the user's; the claimed pairs are therefore two."""
    from tests.trading.test_corporate_actions import _make_model_portfolio, _seed_action

    _arena_on(monkeypatch, pg_urls)

    async def no_runner(session: AsyncSession, deps: JobDeps) -> str:
        return ""

    async def broken(session: AsyncSession, sessions: object) -> object:
        await session.execute(text("SELECT 1/0"))  # aborts the transaction
        raise AssertionError("unreachable: the division raises")

    monkeypatch.setattr("paperbull.worker.tasks._arena_models_before_the_sweep", no_runner)
    monkeypatch.setattr("paperbull.recommendations.arena.live_data.hold_backs", broken)
    user = await make_portfolio(db_session, "t11-fallback@example.com")
    model = await _make_model_portfolio(db_session, strategy_code="T11_FALLBACK")
    archived = await _make_model_portfolio(db_session, strategy_code="T12_ARCHIVED")
    archived.status = PortfolioStatus.ARCHIVED
    instrument = await make_instrument(db_session, symbol="T11W", isin="INET11W00001")
    user_holding = await make_holding(db_session, user.id, instrument.id)
    model_holding = await make_holding(db_session, model.id, instrument.id)
    archived_holding = await make_holding(db_session, archived.id, instrument.id)
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.SPLIT,
        subject="From Rs 10/- Per Share To Rs 2/- Per Share",
        price_factor=Decimal("0.2"),
    )
    await db_session.commit()
    # Read now: the fallback rolls this session back, which expires them.
    user_id, model_id, action_id = user_holding.id, model_holding.id, action.id
    archived_id = archived_holding.id

    detail = await JOBS["corporate_actions_apply"](db_session, job_deps, DAY)
    await db_session.commit()

    assert detail == "claimed=2 pairs arena_hold_back=all"
    rows = (
        await db_session.execute(
            select(Holding.id, Holding.qty, Holding.avg_cost).where(
                Holding.id.in_([user_id, model_id, archived_id])
            )
        )
    ).all()
    positions = {holding_id: (qty, cost) for holding_id, qty, cost in rows}
    assert positions == {
        user_id: (Decimal("500.00000000"), Decimal("250.0000")),
        model_id: (Decimal("100.00000000"), Decimal("1250.0000")),
        archived_id: (Decimal("500.00000000"), Decimal("250.0000")),
    }
    stamped = await db_session.scalar(
        select(CorporateAction.applied_at).where(CorporateAction.id == action_id)
    )
    assert stamped is None


@pytest.mark.parametrize(
    ("successions_live", "expected"),
    [
        (False, "claimed=0 pairs refused=1"),
        (True, "claimed=0 pairs migrated=0 waiting=0 refused=1"),
    ],
    ids=["one_pass", "two_passes"],
)
async def test_a_late_action_the_record_cannot_date_is_reported_as_refused(
    db_session: AsyncSession,
    job_deps: JobDeps,
    monkeypatch: pytest.MonkeyPatch,
    successions_live: bool,
    expected: str,
) -> None:
    """T12-R4, the person's half. A split going ex on DAY reaches the 08:45
    job only that evening; the user bought 50 and sold 20 at the adjusted
    prices that morning, a shape the record cannot take apart. The job
    succeeds, applies nothing to that user, and says ` refused=1` -- the
    token the status page flags. With successions live the sweep runs twice
    and refuses the same pair twice; it is still one pair.

    A 1:1 bonus on the same ex-date, ingested after the split, is refused
    behind it (T12-R9): the same holding, waiting on the same person. The
    count is of holdings that need a person, so it stays 1 (T12-R16)."""
    from paperbull.worker import tasks
    from tests.trading.test_corporate_actions import _seed_action
    from tests.trading.test_late_actions import _book

    monkeypatch.setattr(tasks, "get_settings", lambda: Settings(successions_live=successions_live))
    user = await make_portfolio(db_session, "t12-refused-job@example.com")
    instrument = await make_instrument(db_session, symbol="T12J", isin="INET12J00001")
    await _book(
        db_session,
        user,
        instrument.id,
        qty="130",
        avg_cost="920.0000",
        realised="-13000.00",
        window=(
            (datetime(2026, 9, 28, 4, 30, tzinfo=UTC), "buy", "50", "260.0000"),
            (datetime(2026, 9, 28, 5, 30, tzinfo=UTC), "sell", "20", "270.0000"),
        ),
    )
    await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.SPLIT,
        subject="From Rs 10/- Per Share To Rs 2/- Per Share",
        price_factor=Decimal("0.2"),
    )
    await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.BONUS,
        subject="Bonus 1:1",
        price_factor=Decimal("0.5"),
    )
    await db_session.commit()

    detail = await JOBS["corporate_actions_apply"](db_session, job_deps, DAY)

    assert detail == expected


async def test_a_model_portfolio_behind_holds_back_only_the_action_on_what_it_holds(
    pg_urls: PgUrls,
    db_session: AsyncSession,
    job_deps: JobDeps,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F1, T11-R1, end to end through the 08:45 job. The model holds A after
    D1 and D2's bhavcopy is late, so it is behind at 08:45 D3. Two splits go
    ex D3: one on A, one on B, which only a user holds. The split on A is
    held back (4,877 unscaled, unstamped), as before; the split on B is
    applied to the user (100 @ 1,250 to 500 @ 250) and stamped. Before the
    narrowing both were held back, and B was re-offered every morning the
    model stayed behind."""
    from paperbull.recommendations.arena.runner import run_models
    from paperbull.research.strategy import RebalanceSchedule
    from tests.recommendations.arena_fixtures import NOW as FIXTURE_NOW
    from tests.recommendations.arena_fixtures import (
        Scripted,
        by_day,
        ist,
        launch,
        make_bar,
        make_instrument,
        night_of,
        spec_for,
        w,
    )

    _arena_on(monkeypatch, pg_urls)
    d0, d1, d3 = date(2026, 1, 5), date(2026, 1, 6), date(2026, 1, 8)
    a = await make_instrument(db_session)
    b = await make_instrument(db_session)
    await make_bar(db_session, a, d0, close="100")
    await make_bar(db_session, a, d1, close="100")
    for instrument_id, symbol in ((a, "A"), (b, "B")):
        db_session.add(
            CorporateAction(
                instrument_id=instrument_id,
                isin=f"INET11{symbol}XXXXX",
                symbol=symbol,
                ex_date=d3,
                record_date=None,
                kind=ActionKind.SPLIT.value,
                price_factor=Decimal("0.2"),
                dividend_amount=None,
                subject="Face value split from Rs 10 to Rs 2",
                created_at=FIXTURE_NOW,
                applied_at=None,
            )
        )
    user = await make_portfolio(db_session, "t11-narrow@example.com")
    user_holding = await make_holding(db_session, user.id, b)
    strategy = Scripted(by_day({d0: [w(a, "0.5")]}), rebalance=RebalanceSchedule.WEEKLY)
    spec = spec_for(strategy)
    pid = (await launch(db_session, [spec], d0))[strategy.code]
    monkeypatch.setattr("paperbull.recommendations.arena.runner.ENTRANTS", (spec,))
    engine = make_engine(pg_urls.async_url)
    try:
        await run_models(make_sessionmaker(engine), night_of(d1), entrants=[spec])
    finally:
        await engine.dispose()

    job_deps.clock.set(ist(d3, 8, 45))  # type: ignore[attr-defined]
    await JOBS["corporate_actions_apply"](db_session, job_deps, d3)
    await db_session.commit()

    model_qty = await db_session.scalar(
        select(Holding.qty)
        .where(Holding.portfolio_id == pid)
        .execution_options(populate_existing=True)
    )
    assert model_qty == Decimal("4877")
    rows = (
        await db_session.execute(
            select(CorporateAction.instrument_id, CorporateAction.applied_at).order_by(
                CorporateAction.instrument_id
            )
        )
    ).all()
    assert [(instrument_id, applied is not None) for instrument_id, applied in rows] == [
        (a, False),
        (b, True),
    ]
    user_row = (
        await db_session.execute(
            select(Holding.qty, Holding.avg_cost)
            .where(Holding.id == user_holding.id)
            .execution_options(populate_existing=True)
        )
    ).one()
    assert tuple(user_row) == (Decimal("500.00000000"), Decimal("250.0000"))


# --------------------- M3e Task 11: the semiannual cycle runs one copy at a time --


def _fake_cycle(calls: list[date], entered: asyncio.Event, release: asyncio.Event) -> object:
    from types import SimpleNamespace

    async def run_cycle(sm: object, *, end: date, **kwargs: object) -> object:
        calls.append(end)
        entered.set()
        await asyncio.wait_for(release.wait(), timeout=5)
        return SimpleNamespace(outcomes=[object()], skipped=[], wrote=True)

    return run_cycle


@pytest.fixture
def _arena_cycle_faked(
    pg_urls: PgUrls, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> tuple[list[date], asyncio.Event, asyncio.Event]:
    """The flag on, and `run_cycle`/`latest_session` replaced: these tests are
    about how many copies run, not what one computes (the tests above)."""
    _arena_on(monkeypatch, pg_urls)
    calls: list[date] = []
    entered, release = asyncio.Event(), asyncio.Event()

    async def latest_session(sm: object) -> date:
        return date(2026, 7, 1)

    monkeypatch.setattr(backtests_module, "run_cycle", _fake_cycle(calls, entered, release))
    monkeypatch.setattr(backtests_module, "latest_session", latest_session)
    return calls, entered, release


_CYCLE_CLOCK = datetime(2026, 7, 2, 0, 30, tzinfo=UTC)  # 06:00 IST, 2026-07-02


async def test_a_redelivered_semiannual_cycle_does_not_start_a_second_copy(
    _arena_cycle_faked: tuple[list[date], asyncio.Event, asyncio.Event],
) -> None:
    """F4, T11-R4. `task_acks_late` and the broker's one-hour visibility
    timeout redeliver a cycle still running; the second copy arrives while
    the first is mid-run. It finds the first's `running` row and returns,
    and the first finishes: one cycle, not two on both worker slots."""
    calls, entered, release = _arena_cycle_faked
    clock = FakeClock(_CYCLE_CLOCK)

    async def redelivered() -> str:
        await asyncio.wait_for(entered.wait(), timeout=5)
        try:
            return await _arena_backtest_semiannual(clock=clock)
        finally:
            release.set()

    first, second = await asyncio.gather(_arena_backtest_semiannual(clock=clock), redelivered())

    assert calls == [date(2026, 7, 1)]
    assert first == "succeeded: ran 1 backtests, skipped 0, end=2026-07-01, wrote=True"
    assert second == "running: "


@pytest.mark.parametrize(("started_hours_ago", "runs"), [(6, False), (13, True)])
async def test_a_running_cycle_blocks_a_copy_for_twelve_hours(
    db_session: AsyncSession,
    _arena_cycle_faked: tuple[list[date], asyncio.Event, asyncio.Event],
    started_hours_ago: int,
    runs: bool,
) -> None:
    """T11-R4's window. The cycle has run for 5 h 50 min, so a copy that
    started 6 hours ago is still running and blocks a redelivery -- which
    `run_job`'s two-hour default would have reclaimed. Past twelve hours it is
    presumed crashed, and a copy runs."""
    calls, _entered, release = _arena_cycle_faked
    release.set()
    db_session.add(
        JobRun(
            job_name="arena_backtest_semiannual",
            trading_date=date(2026, 7, 2),
            status=JobStatus.RUNNING,
            attempts=1,
            started_at=_CYCLE_CLOCK - timedelta(hours=started_hours_ago),
            detail="",
        )
    )
    await db_session.commit()

    detail = await _arena_backtest_semiannual(clock=FakeClock(_CYCLE_CLOCK))

    assert (calls == [date(2026, 7, 1)]) is runs
    assert detail.startswith("succeeded: ") is runs
