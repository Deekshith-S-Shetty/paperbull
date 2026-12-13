import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, timedelta
from enum import StrEnum

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from paperbull.platform.clock import Clock
from paperbull.platform.jobs.models import JobRun
from paperbull.platform.logging import job_var

log = logging.getLogger("paperbull.jobs")

STALE_AFTER = timedelta(hours=2)
MAX_DETAIL = 2000


class JobStatus(StrEnum):
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    SKIPPED = "skipped"


_TERMINAL = {JobStatus.SUCCEEDED, JobStatus.SKIPPED}


class SkipJob(Exception):
    pass


@dataclass(frozen=True)
class JobOutcome:
    job_name: str
    trading_date: date
    status: JobStatus
    attempts: int
    detail: str
    ran: bool


JobFn = Callable[[AsyncSession], Awaitable[str]]


def _outcome(row: JobRun, *, ran: bool) -> JobOutcome:
    return JobOutcome(
        row.job_name, row.trading_date, JobStatus(row.status), row.attempts, row.detail, ran
    )


async def _claim(
    sm: async_sessionmaker[AsyncSession],
    clock: Clock,
    job_name: str,
    trading_date: date,
    *,
    stale_after: timedelta = STALE_AFTER,
) -> JobOutcome | None:
    now = clock.now()
    async with sm() as session, session.begin():
        await session.execute(
            insert(JobRun)
            .values(
                job_name=job_name,
                trading_date=trading_date,
                status=JobStatus.RUNNING,
                attempts=0,
                started_at=now,
                detail="",
            )
            .on_conflict_do_nothing(index_elements=["job_name", "trading_date"])
        )
        row = await session.scalar(
            select(JobRun)
            .where(JobRun.job_name == job_name, JobRun.trading_date == trading_date)
            .with_for_update()
        )
        assert row is not None
        status = JobStatus(row.status)
        if status in _TERMINAL:
            return _outcome(row, ran=False)
        if status is JobStatus.RUNNING and row.attempts > 0 and now - row.started_at < stale_after:
            return _outcome(row, ran=False)
        row.status = JobStatus.RUNNING
        row.attempts += 1
        row.started_at = now
        row.finished_at = None
        row.detail = ""
    return None


async def _finish(
    sm: async_sessionmaker[AsyncSession],
    clock: Clock,
    job_name: str,
    trading_date: date,
    status: JobStatus,
    detail: str,
) -> JobOutcome:
    async with sm() as session, session.begin():
        row = await session.scalar(
            select(JobRun)
            .where(JobRun.job_name == job_name, JobRun.trading_date == trading_date)
            .with_for_update()
        )
        assert row is not None
        row.status = status
        row.detail = detail[:MAX_DETAIL]
        row.finished_at = clock.now()
        return _outcome(row, ran=True)


async def run_job(
    sm: async_sessionmaker[AsyncSession],
    clock: Clock,
    job_name: str,
    trading_date: date,
    fn: JobFn,
    *,
    stale_after: timedelta = STALE_AFTER,
) -> JobOutcome:
    """Run `fn` once per `(job_name, trading_date)`; see `_claim` for the rules.

    `stale_after` is how long a `running` row blocks another claim before it
    is presumed crashed and reclaimed. The two-hour default suits every
    daily job; a job that can legitimately run longer passes its own, or a
    redelivery past two hours starts a second copy beside the first (T11-R4,
    `arena_backtest_semiannual`)."""
    token = job_var.set(job_name)
    try:
        claimed = await _claim(sm, clock, job_name, trading_date, stale_after=stale_after)
        if claimed is not None:
            return claimed
        async with sm() as session:
            try:
                detail = await fn(session)
                await session.commit()
                status = JobStatus.SUCCEEDED
            except SkipJob as exc:
                await session.rollback()
                detail, status = str(exc), JobStatus.SKIPPED
            except Exception as exc:
                await session.rollback()
                log.exception("job failed", extra={"trading_date": trading_date.isoformat()})
                detail, status = f"{type(exc).__name__}: {exc}", JobStatus.FAILED
        outcome = await _finish(sm, clock, job_name, trading_date, status, detail)
        log.info("job finished", extra={"status": outcome.status, "attempts": outcome.attempts})
        return outcome
    finally:
        job_var.reset(token)


async def latest_runs(session: AsyncSession) -> list[JobRun]:
    rows = await session.scalars(
        select(JobRun)
        .distinct(JobRun.job_name)
        .order_by(JobRun.job_name, JobRun.trading_date.desc(), JobRun.started_at.desc())
    )
    return list(rows)
