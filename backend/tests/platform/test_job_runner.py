from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from paperbull.platform.clock import FakeClock
from paperbull.platform.db import make_engine, make_sessionmaker
from paperbull.platform.jobs.models import JobRun
from paperbull.platform.jobs.runner import (
    MAX_DETAIL,
    JobStatus,
    SkipJob,
    latest_runs,
    run_job,
)
from paperbull.platform.logging import job_var
from tests.conftest import PgUrls

DAY = date(2026, 9, 15)


@pytest.fixture
async def sm(
    pg_urls: PgUrls, db_session: AsyncSession
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = make_engine(pg_urls.async_url)
    yield make_sessionmaker(engine)
    await engine.dispose()


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(datetime(2026, 9, 15, 13, 0, tzinfo=UTC))


async def _row(sm: async_sessionmaker[AsyncSession], name: str = "demo") -> JobRun:
    async with sm() as s:
        row = await s.scalar(select(JobRun).where(JobRun.job_name == name))
        assert row is not None
        return row


async def test_success_records_detail(
    sm: async_sessionmaker[AsyncSession], clock: FakeClock
) -> None:
    seen_job: list[str | None] = []

    async def job(session: AsyncSession) -> str:
        seen_job.append(job_var.get())
        return "wrote 5"

    outcome = await run_job(sm, clock, "demo", DAY, job)
    assert outcome.status is JobStatus.SUCCEEDED and outcome.ran and outcome.attempts == 1
    assert seen_job == ["demo"]
    row = await _row(sm)
    assert row.status == "succeeded" and row.detail == "wrote 5"
    assert row.finished_at == clock.now()


async def test_succeeded_job_is_not_rerun(
    sm: async_sessionmaker[AsyncSession], clock: FakeClock
) -> None:
    calls = 0

    async def job(session: AsyncSession) -> str:
        nonlocal calls
        calls += 1
        return "ok"

    await run_job(sm, clock, "demo", DAY, job)
    second = await run_job(sm, clock, "demo", DAY, job)
    assert calls == 1
    assert second.ran is False and second.status is JobStatus.SUCCEEDED


async def test_skip_is_terminal(sm: async_sessionmaker[AsyncSession], clock: FakeClock) -> None:
    async def job(session: AsyncSession) -> str:
        raise SkipJob("not a trading day")

    first = await run_job(sm, clock, "demo", DAY, job)
    second = await run_job(sm, clock, "demo", DAY, job)
    assert first.status is JobStatus.SKIPPED and first.detail == "not a trading day"
    assert second.ran is False


async def test_failure_is_recorded_then_retried(
    sm: async_sessionmaker[AsyncSession], clock: FakeClock
) -> None:
    attempts = 0

    async def flaky(session: AsyncSession) -> str:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("upstream down")
        return "recovered"

    failed = await run_job(sm, clock, "demo", DAY, flaky)
    assert failed.status is JobStatus.FAILED and failed.detail == "RuntimeError: upstream down"
    clock.advance(timedelta(minutes=30))
    ok = await run_job(sm, clock, "demo", DAY, flaky)
    assert ok.status is JobStatus.SUCCEEDED and ok.attempts == 2


async def test_failed_job_rolls_back_its_writes(
    sm: async_sessionmaker[AsyncSession], clock: FakeClock
) -> None:
    async def job(session: AsyncSession) -> str:
        session.add(
            JobRun(
                job_name="side-effect",
                trading_date=DAY,
                status="succeeded",
                attempts=1,
                started_at=clock.now(),
                detail="",
            )
        )
        await session.flush()
        raise RuntimeError("fail after write")

    await run_job(sm, clock, "demo", DAY, job)
    async with sm() as s:
        assert await s.scalar(select(JobRun).where(JobRun.job_name == "side-effect")) is None


async def test_running_job_not_stale_is_left_alone(
    sm: async_sessionmaker[AsyncSession], clock: FakeClock
) -> None:
    async with sm() as s:
        s.add(
            JobRun(
                job_name="demo",
                trading_date=DAY,
                status="running",
                attempts=1,
                started_at=clock.now() - timedelta(minutes=10),
                detail="",
            )
        )
        await s.commit()

    async def job(session: AsyncSession) -> str:
        raise AssertionError("must not run")

    outcome = await run_job(sm, clock, "demo", DAY, job)
    assert outcome.ran is False and outcome.status is JobStatus.RUNNING


async def test_stale_running_job_is_reclaimed(
    sm: async_sessionmaker[AsyncSession], clock: FakeClock
) -> None:
    async with sm() as s:
        s.add(
            JobRun(
                job_name="demo",
                trading_date=DAY,
                status="running",
                attempts=1,
                started_at=clock.now() - timedelta(hours=3),
                detail="",
            )
        )
        await s.commit()

    async def job(session: AsyncSession) -> str:
        return "reclaimed"

    outcome = await run_job(sm, clock, "demo", DAY, job)
    assert outcome.status is JobStatus.SUCCEEDED and outcome.attempts == 2


async def test_detail_is_truncated(sm: async_sessionmaker[AsyncSession], clock: FakeClock) -> None:
    async def job(session: AsyncSession) -> str:
        return "x" * (MAX_DETAIL + 50)

    await run_job(sm, clock, "demo", DAY, job)
    assert len((await _row(sm)).detail) == MAX_DETAIL


async def test_latest_runs_returns_newest_per_job(
    sm: async_sessionmaker[AsyncSession], clock: FakeClock
) -> None:
    async def job(session: AsyncSession) -> str:
        return "ok"

    await run_job(sm, clock, "a", date(2026, 9, 14), job)
    await run_job(sm, clock, "a", date(2026, 9, 15), job)
    await run_job(sm, clock, "b", date(2026, 9, 10), job)
    async with sm() as s:
        runs = await latest_runs(s)
    assert [(r.job_name, r.trading_date) for r in runs] == [
        ("a", date(2026, 9, 15)),
        ("b", date(2026, 9, 10)),
    ]
