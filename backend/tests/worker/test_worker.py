from collections.abc import AsyncIterator, Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.config import Settings
from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.indices import NIFTY50_YAHOO, ensure_index_instrument
from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.jobs import JobDeps
from paperbull.market_data.nse.http import NseHttp
from paperbull.market_data.yf.adapter import YFinanceAdapter
from paperbull.platform.clock import FakeClock
from paperbull.platform.jobs.models import JobRun
from paperbull.platform.jobs.runner import JobStatus, SkipJob
from paperbull.trading.enums import PortfolioStatus
from paperbull.trading.models import PortfolioSnapshot
from paperbull.worker.celery_app import BEAT_SCHEDULE, celery_app
from paperbull.worker.runtime import run_scheduled
from paperbull.worker.tasks import JOBS
from tests.trading.test_ledger import make_portfolio
from tests.trading.test_schema import make_holding, make_instrument

DAY = date(2026, 9, 28)  # a Monday -- a trading day, and `test_ledger.NOW`'s own date
PREVIOUS_SESSION = date(2026, 9, 25)  # the Friday before it: one session back
LONG_GONE = date(2026, 8, 3)  # far outside either unpriceable window
AFTER_CLOSE = datetime(2026, 9, 28, 12, 0, tzinfo=UTC)  # 17:30 IST, after the 15:30 close
# 18:30 IST on a Saturday: the scheduler can still fire on a non-trading day,
# and that is exactly the case this file's "does nothing" test exercises.
SATURDAY_EVENING = datetime(2026, 10, 3, 13, 0, tzinfo=UTC)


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


def test_every_job_has_a_registered_task_and_schedule() -> None:
    scheduled = {entry["task"] for entry in BEAT_SCHEDULE.values()}
    assert scheduled == {f"paperbull.{name}" for name in JOBS}
    for task_name in scheduled:
        assert task_name in celery_app.tasks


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


def test_the_index_levels_job_is_scheduled_before_the_snapshot_job() -> None:
    # 18:35 IST -- ten minutes ahead of "snapshot-portfolios" (18:45), so
    # the benchmark's level for today is on file before the snapshot job
    # that will compare against it runs.
    assert "index_levels_ingest" in JOBS
    assert celery_app.conf.timezone == "Asia/Kolkata"
    entry = BEAT_SCHEDULE["index-levels"]["schedule"]
    assert (entry.hour, entry.minute) == ({18}, {35})
    # Binds this entry to its own job, so the ordering these two tests
    # assert between them cannot be satisfied by two schedules pointing at
    # each other's work. See the companion assertion above.
    assert BEAT_SCHEDULE["index-levels"]["task"] == "paperbull.index_levels_ingest"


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

    next_index = next_fire("index-levels", 18, 35)
    next_snapshot = next_fire("snapshot-portfolios", 18, 45)

    # The index job's next real occurrence is strictly before the
    # snapshot job's next real occurrence, on the same evening -- not just
    # a smaller `hour`/`minute` pair read off the crontab objects.
    assert next_index.date() == next_snapshot.date()
    assert next_index < next_snapshot


@pytest.fixture
async def job_deps(tmp_path: Path) -> AsyncIterator[JobDeps]:
    """`http`/`assets` are real `NseHttp` instances, never called by either

    job under test here -- `_snapshot_portfolios` and `_index_levels_ingest`
    touch neither, so this only needs to satisfy `JobDeps`'s required
    fields, the same way `tests/market_data/test_jobs.py`'s own `deps`
    fixture does. `clock` starts after DAY's close; tests that need a
    different instant call `job_deps.clock.set(...)`.
    """
    async with (
        NseHttp(tmp_path / "nse", min_interval=0.0) as http,
        NseHttp(tmp_path / "assets", min_interval=0.0) as assets,
    ):
        yield JobDeps(http=http, clock=FakeClock(AFTER_CLOSE), assets=assets)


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


_Row = tuple[str, float, float, float, float, int]


def _fake_yahoo_download(day: date, close: float) -> Callable[..., dict[str, list[_Row]]]:
    def download(tickers: list[str], **kwargs: object) -> dict[str, list[_Row]]:
        return {tickers[0]: [(day.isoformat(), close, close, close, close, 0)]}

    return download


async def test_index_levels_ingest_writes_todays_level(
    db_session: AsyncSession, job_deps: JobDeps
) -> None:
    index = await ensure_index_instrument(db_session)
    yahoo = YFinanceAdapter(download=_fake_yahoo_download(DAY, 24850.15), clock=job_deps.clock)
    deps = JobDeps(http=job_deps.http, clock=job_deps.clock, assets=job_deps.assets, yahoo=yahoo)

    detail = await JOBS["index_levels_ingest"](db_session, deps, DAY)

    assert detail == "index_levels=1"
    stored = await db_session.scalar(
        select(CandleDaily.close).where(
            CandleDaily.instrument_id == index.id, CandleDaily.trade_date == DAY
        )
    )
    assert stored is not None


async def test_index_levels_ingest_fetches_the_yahoo_symbol_not_the_nse_one(
    db_session: AsyncSession, job_deps: JobDeps
) -> None:
    # Pins the wiring between the job and `ingest_index_levels`: the symbol
    # requested from the adapter must be `NIFTY50_YAHOO` ("^NSEI"), the one
    # Yahoo actually serves, not the NSE display name ("NIFTY 50").
    seen: list[str] = []

    def download(tickers: list[str], **kwargs: object) -> dict[str, list[_Row]]:
        seen.append(tickers[0])
        return {}

    yahoo = YFinanceAdapter(download=download, clock=job_deps.clock)
    deps = JobDeps(http=job_deps.http, clock=job_deps.clock, assets=job_deps.assets, yahoo=yahoo)

    detail = await JOBS["index_levels_ingest"](db_session, deps, DAY)

    assert seen == [NIFTY50_YAHOO]
    assert detail == "index_levels=0"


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
