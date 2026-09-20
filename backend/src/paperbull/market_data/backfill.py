import argparse
import asyncio
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, timedelta
from functools import partial

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from paperbull.config import get_settings
from paperbull.market_data.corporate_actions.service import CorporateActionsService
from paperbull.market_data.jobs import JobDeps, backfill_day, sync_instruments
from paperbull.market_data.nse.http import NseHttp
from paperbull.market_data.nse.urls import corporate_actions_url
from paperbull.platform.clock import IST, Clock, SystemClock
from paperbull.platform.db import make_engine, make_sessionmaker
from paperbull.platform.jobs.runner import JobStatus, run_job
from paperbull.platform.logging import configure_logging


@dataclass(frozen=True)
class BackfillSummary:
    succeeded: int
    skipped: int
    failed: int
    already_done: int


def _days(start: date, end: date) -> Iterator[date]:
    day = start
    while day <= end:
        yield day
        day += timedelta(days=1)


async def _actions_range(session: AsyncSession, deps: JobDeps, start: date, end: date) -> str:
    records = await deps.http.get_json(corporate_actions_url(start, end))
    if not isinstance(records, list):
        raise ValueError("unexpected corporate actions payload")
    return f"actions={await CorporateActionsService(session, deps.clock).upsert_from_nse(records)}"


async def run_backfill(
    sm: async_sessionmaker[AsyncSession],
    clock: Clock,
    http: NseHttp,
    start: date,
    end: date,
    *,
    include_reference_data: bool,
    assets: NseHttp | None = None,
) -> BackfillSummary:
    # The backfill jobs never touch the Upstox asset feed, so a caller who
    # doesn't pass a dedicated client (e.g. existing tests) can share `http`.
    deps = JobDeps(http=http, clock=clock, assets=assets or http)
    if include_reference_data:
        today = clock.now().astimezone(IST).date()
        await run_job(
            sm, clock, "instruments_sync", today, partial(sync_instruments, deps=deps, day=today)
        )
        for year in range(start.year, end.year + 1):
            window = (max(start, date(year, 1, 1)), min(end, date(year, 12, 31)))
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
    counts = {JobStatus.SUCCEEDED: 0, JobStatus.SKIPPED: 0, JobStatus.FAILED: 0}
    already_done = 0
    for day in _days(start, end):
        outcome = await run_job(
            sm, clock, "bhavcopy_backfill", day, partial(backfill_day, deps=deps, day=day)
        )
        if not outcome.ran:
            already_done += 1
        elif outcome.status in counts:
            counts[outcome.status] += 1
        print(f"{day} {outcome.status} {outcome.detail}", flush=True)
    return BackfillSummary(
        counts[JobStatus.SUCCEEDED],
        counts[JobStatus.SKIPPED],
        counts[JobStatus.FAILED],
        already_done,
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
