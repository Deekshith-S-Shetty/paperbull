from datetime import UTC, date, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.config import Settings
from paperbull.market_data.jobs import JobDeps
from paperbull.platform.clock import FakeClock
from paperbull.platform.jobs.models import JobRun
from paperbull.platform.jobs.runner import JobStatus
from paperbull.worker.celery_app import BEAT_SCHEDULE, celery_app
from paperbull.worker.runtime import run_scheduled
from paperbull.worker.tasks import JOBS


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
