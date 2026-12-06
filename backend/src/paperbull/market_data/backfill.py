import argparse
import asyncio
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, timedelta
from functools import partial
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from paperbull.config import get_settings
from paperbull.market_data.corporate_actions.history import yearly_windows
from paperbull.market_data.corporate_actions.service import CorporateActionsService
from paperbull.market_data.jobs import (
    JobDeps,
    backfill_day,
    market_series_backfill_day,
    sync_instruments,
)
from paperbull.market_data.nse.http import NseHttp
from paperbull.market_data.nse.urls import ACTION_INDICES, corporate_actions_url
from paperbull.platform.clock import IST, Clock, SystemClock
from paperbull.platform.db import make_engine, make_sessionmaker
from paperbull.platform.jobs.runner import JobOutcome, JobStatus, run_job
from paperbull.platform.logging import configure_logging


@dataclass(frozen=True)
class JobCounts:
    succeeded: int
    skipped: int
    failed: int
    already_done: int


@dataclass(frozen=True)
class BackfillSummary:
    """Per-day backfill results, counted **separately per ingest**.

    `bhavcopy_backfill` and `market_series_backfill` are independent jobs
    keyed by `(job_name, trading_date)` -- see the loop in `run_backfill` --
    so a resumed run can fetch only whichever one is still missing for a
    given day. A single merged count would hide that: an operator looking at
    "12 failed" could not tell whether candles or index levels were the
    problem, and those have different fixes (a bhavcopy failure usually means
    a parser or source issue; a market-series failure usually means the index
    close file). Keeping them apart costs one extra field, not a rewrite --
    `main()` only ever `print()`s this value, and the only other consumer is
    this module's own test suite.
    """

    bhavcopy: JobCounts
    market_series: JobCounts


def _days(start: date, end: date) -> Iterator[date]:
    day = start
    while day <= end:
        yield day
        day += timedelta(days=1)


def _tally(outcome: JobOutcome, counts: dict[JobStatus, int]) -> int:
    """Updates `counts` in place; returns 1 if the day was already claimed."""
    if not outcome.ran:
        return 1
    if outcome.status in counts:
        counts[outcome.status] += 1
    return 0


async def _actions_range(session: AsyncSession, deps: JobDeps, start: date, end: date) -> str:
    """Every NSE corporate-action feed for one window: equities, ETFs (`mf`) and SME.

    `mf` and `sme` since ISIN-successions Task 3b, so a database rebuilt by
    `make backfill` holds the ETF unit splits too. One request per index,
    sequentially through the paced `NseHttp`. All three are fetched before
    anything is stored, so a failure leaves the window unclaimed and the next
    run retries it whole.
    """
    fetched: list[tuple[str, list[Any]]] = []
    for index in ACTION_INDICES:
        records = await deps.http.get_json(corporate_actions_url(start, end, index))
        if not isinstance(records, list):
            raise ValueError(f"unexpected {index} corporate actions payload")
        fetched.append((index, records))
    service = CorporateActionsService(session, deps.clock)
    counts = [f"{index}={await service.upsert_from_nse(records)}" for index, records in fetched]
    return "actions " + " ".join(counts)


async def run_backfill(
    sm: async_sessionmaker[AsyncSession],
    clock: Clock,
    http: NseHttp,
    start: date,
    end: date,
    *,
    include_reference_data: bool,
    assets: NseHttp,
) -> BackfillSummary:
    deps = JobDeps(http=http, clock=clock, assets=assets)
    if include_reference_data:
        today = clock.now().astimezone(IST).date()
        await run_job(
            sm, clock, "instruments_sync", today, partial(sync_instruments, deps=deps, day=today)
        )
        for window in yearly_windows(start, end):
            # Key the job by the actual window, not a fixed Jan 1 -- otherwise a
            # narrower run marks the whole year done and a later, wider run for
            # the same year silently skips the extra days.
            await run_job(
                sm,
                clock,
                f"corporate_actions_backfill_{window[1]:%Y%m%d}",
                window[0],
                partial(_actions_range, deps=deps, start=window[0], end=window[1]),
            )
    bhavcopy_counts = {JobStatus.SUCCEEDED: 0, JobStatus.SKIPPED: 0, JobStatus.FAILED: 0}
    bhavcopy_already_done = 0
    series_counts = {JobStatus.SUCCEEDED: 0, JobStatus.SKIPPED: 0, JobStatus.FAILED: 0}
    series_already_done = 0
    for day in _days(start, end):
        bhavcopy_outcome = await run_job(
            sm, clock, "bhavcopy_backfill", day, partial(backfill_day, deps=deps, day=day)
        )
        bhavcopy_already_done += _tally(bhavcopy_outcome, bhavcopy_counts)
        print(f"{day} bhavcopy {bhavcopy_outcome.status} {bhavcopy_outcome.detail}", flush=True)

        # Same loop, not a second pass: the two job names are independent
        # keys, so a day already claimed for one is claimed without an HTTP
        # call while the other still runs -- the property that lets an
        # operator re-run this command and fetch only what is missing.
        # `market_series_backfill_day` (not `sync_market_series` directly)
        # carries the same weekday-only guard as `backfill_day`, so a weekend
        # costs a DB write rather than an HTTP round trip on this path too.
        series_outcome = await run_job(
            sm,
            clock,
            "market_series_backfill",
            day,
            partial(market_series_backfill_day, deps=deps, day=day),
        )
        series_already_done += _tally(series_outcome, series_counts)
        print(f"{day} market_series {series_outcome.status} {series_outcome.detail}", flush=True)
    return BackfillSummary(
        bhavcopy=JobCounts(
            bhavcopy_counts[JobStatus.SUCCEEDED],
            bhavcopy_counts[JobStatus.SKIPPED],
            bhavcopy_counts[JobStatus.FAILED],
            bhavcopy_already_done,
        ),
        market_series=JobCounts(
            series_counts[JobStatus.SUCCEEDED],
            series_counts[JobStatus.SKIPPED],
            series_counts[JobStatus.FAILED],
            series_already_done,
        ),
    )


async def _main(start: date, end: date, include_reference_data: bool) -> BackfillSummary:
    settings = get_settings()
    engine = make_engine(settings.database_url)
    try:
        async with (
            NseHttp(settings.cache_dir, min_interval=settings.nse_min_interval_seconds) as http,
            NseHttp(
                settings.cache_dir / "assets",
                min_interval=settings.nse_min_interval_seconds,
                headers={"User-Agent": "PaperBull/1.0 (+market data sync)", "Accept": "*/*"},
            ) as assets,
        ):
            return await run_backfill(
                make_sessionmaker(engine),
                SystemClock(),
                http,
                start,
                end,
                include_reference_data=include_reference_data,
                assets=assets,
            )
    finally:
        await engine.dispose()


def main() -> None:
    today = SystemClock().now().astimezone(IST).date()
    parser = argparse.ArgumentParser(description="Backfill NSE daily candles")
    parser.add_argument("--start", type=date.fromisoformat, default=today - timedelta(days=3652))
    parser.add_argument("--end", type=date.fromisoformat, default=today)
    parser.add_argument("--skip-reference-data", action="store_true")
    args = parser.parse_args()
    configure_logging(get_settings().log_level)
    summary = asyncio.run(_main(args.start, args.end, not args.skip_reference_data))
    print(summary)


if __name__ == "__main__":
    main()
