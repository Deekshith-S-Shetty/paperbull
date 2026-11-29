"""Historical Nifty put-call ratio, backfilled from NSE's legacy F&O archive.

**Why this exists.** `pcr:nifty` begins 2024-01-01 (M3b pre-flight 1):
`sync_market_series` has only ever read NSE's current UDiFF F&O bhavcopy
(`fo_bhavcopy_url`), whose archive does not reach further back --
`fo_bhavcopy_url(day)` 404s before `FO_UDIFF_FROM`. Task 1's legacy-format
parser and URL (`parse_fo_pcr_legacy`, `fo_bhavcopy_legacy_url`) can read
NSE's older archive, which goes back at least as far as the rest of
`market_series`'s depth (2016-11-25, M3b pre-flight). This module is the
one-off driver that walks that archive day by day and writes what Task 1
parses, on the pattern of `flow_history.py`.

**Three rules, each a guard against a specific failure:**

- **Insert-only** (`insert_missing_points`, Ruling R-N). The nightly job's
  UDiFF rows (2024-01-01 onward, `source="nse"`) are never replaced by a
  legacy re-parse, even over the roughly six-month window (pre-flight 2)
  where both formats cover the same days. `verify_pcr_overlap` is how that
  agreement is *checked*, never a reason to let the legacy figure win.
- **Marked `source="nse_legacy"`**, so a later query can always tell a
  legacy-parsed row from one the nightly UDiFF job wrote.
- **Resumable without re-fetching, but still proves the insert-only rule.**
  A day this backfill itself already wrote (`source == SOURCE`) is skipped
  *before* any HTTP request. A day some *other* source already holds a
  `pcr:nifty` row for (the nightly UDiFF job, on an overlap day) is **not**
  skipped: it is still fetched and parsed, so `insert_missing_points` has a
  real conflict to not-overwrite on every run, not only the first.
- **Committed one day at a time (fix round, review Finding 1), not
  accumulated and written once at the end.** `write=True` inserts each
  day's point as soon as it is parsed, immediately after the fetch that
  produced it. So a crash partway through -- an uncaught `NseBlocked`, an
  exhausted `httpx.TransportError` retry, anything other than the
  `NotPublished` this loop already catches -- loses at most the single day
  in flight: every earlier day in the run is already committed, and the
  "already backfilled" check above is what makes resuming from there cheap,
  for a crash exactly as much as for a deliberate restart.

**Counting, not conflating.** A weekday NSE never published (`NotPublished`)
is a holiday, counted as `not_published`. A file NSE did publish that
`parse_fo_pcr_legacy` could not extract a Nifty PCR from is counted
separately as `no_pcr_in_file` -- conflating the two is exactly what hid the
original PCR defect for two months (`sync_market_series`'s own docstring
explains this).

**Pacing.** Every fetch goes through `NseHttp(min_interval=
settings.nse_min_interval_seconds)` (0.5s by default), sequential, no
concurrency, matching every other NSE ingest path. The default window
(2016-11-25 .. the day before `FO_UDIFF_FROM`) is about 1,850 weekday
requests for about 1,770 trading days -- roughly fifteen minutes.
`cache=False`: a legacy F&O file is read once for this one-off backfill, and
NSE's on-disk cache (about 1.6GB) earns nothing from caching a file nobody
will re-read.
"""

import argparse
import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.config import get_settings
from paperbull.market_data.nse.http import NotPublished, NseHttp
from paperbull.market_data.nse.parsers import parse_fo_pcr_legacy
from paperbull.market_data.nse.urls import FO_UDIFF_FROM, fo_bhavcopy_legacy_url
from paperbull.market_data.series import keys
from paperbull.market_data.series.repository import SeriesPoint, insert_missing_points, load_series
from paperbull.platform.clock import Clock, SystemClock
from paperbull.platform.db import make_engine, make_sessionmaker
from paperbull.platform.logging import configure_logging

SOURCE = "nse_legacy"

#: The backfill's own first day: the start of `market_series`'s other depth
#: (pre-flight 1), so PCR history reaches exactly as far back as the rest of
#: the mood score's inputs. There is no NSE archive endpoint that would let
#: this go back further with any confidence.
DEFAULT_START = date(2016, 11, 25)


class ArchiveFetcher(Protocol):
    async def get_bytes(self, url: str, *, cache: bool) -> bytes: ...


@dataclass(frozen=True)
class PcrSummary:
    #: Legacy files actually requested (weekends and already-backfilled days
    #: cost no request, and are not counted here).
    fetched: int
    inserted: int
    #: Days skipped before any HTTP request because this backfill already
    #: wrote them (`source == SOURCE`) on a previous run.
    skipped_stored: int
    #: Weekdays NSE never published a legacy file for -- an ordinary holiday.
    not_published: int
    #: Files NSE did publish that yielded no parseable Nifty PCR.
    no_pcr_in_file: int


@dataclass(frozen=True)
class OverlapReport:
    #: Overlap days where the legacy archive published a parseable PCR.
    checked: int
    #: The largest |legacy - stored| across days where both a legacy figure
    #: and a stored row exist. `None` if no such day was found.
    max_diff: Decimal | None


async def backfill_pcr(
    session: AsyncSession,
    http: ArchiveFetcher,
    *,
    start: date,
    end: date,
    clock: Clock,
    write: bool,
) -> PcrSummary:
    """Walk `[start, end]` day by day through the legacy F&O archive, and
    (if `write`) insert any Nifty PCR missing from `market_series`.

    Weekends cost no request. A weekday NSE never published is counted as
    `not_published`, never raised -- a derivatives-file holiday is routine.
    A published file that yields no Nifty PCR (`parse_fo_pcr_legacy` returns
    `None`) is counted separately as `no_pcr_in_file`, kept apart from
    `not_published` for the reason the module docstring gives.

    **Each day is inserted immediately after it is parsed**, not
    accumulated across the whole loop -- see the module docstring's "fix
    round" bullet. Any exception other than `NotPublished` (an uncaught
    `NseBlocked`, a transport failure) propagates out of this function, but
    every day inserted before it is already committed.
    """
    if start > end:
        raise ValueError(f"start {start} is after end {end}")
    stored = await load_series(session, [keys.PCR_NIFTY], start, end)
    already_backfilled = {
        row.trade_date for row in stored.get(keys.PCR_NIFTY, []) if row.source == SOURCE
    }

    fetched = inserted = skipped_stored = not_published = no_pcr_in_file = 0
    day = start
    while day <= end:
        if day.weekday() >= 5:
            day += timedelta(days=1)
            continue
        if day in already_backfilled:
            skipped_stored += 1
            day += timedelta(days=1)
            continue
        try:
            data = await http.get_bytes(fo_bhavcopy_legacy_url(day), cache=False)
        except NotPublished:
            not_published += 1
            day += timedelta(days=1)
            continue
        fetched += 1
        pcr = parse_fo_pcr_legacy(data)
        if pcr is None:
            no_pcr_in_file += 1
        elif write:
            point = SeriesPoint(keys.PCR_NIFTY, day, pcr)
            inserted += await insert_missing_points(session, [point], source=SOURCE, clock=clock)
        day += timedelta(days=1)

    return PcrSummary(fetched, inserted, skipped_stored, not_published, no_pcr_in_file)


async def verify_pcr_overlap(
    session: AsyncSession, http: ArchiveFetcher, *, days: Sequence[date]
) -> OverlapReport:
    """Cross-check a handful of overlap days (pre-flight 2) against the
    stored figure, writing nothing.

    This is the measurement that backs Ruling R-N's insert-only choice: it
    reads whatever `market_series` already holds for `pcr:nifty` on `days`
    (the nightly UDiFF row, on an overlap day) and re-derives the legacy
    figure for the same days, reporting how far apart they are. Pre-flight 2
    predicts 0.
    """
    if not days:
        return OverlapReport(0, None)
    stored = await load_series(session, [keys.PCR_NIFTY], min(days), max(days))
    stored_by_day = {row.trade_date: row.value for row in stored.get(keys.PCR_NIFTY, [])}

    checked = 0
    diffs: list[Decimal] = []
    for day in days:
        try:
            data = await http.get_bytes(fo_bhavcopy_legacy_url(day), cache=False)
        except NotPublished:
            continue
        legacy = parse_fo_pcr_legacy(data)
        if legacy is None:
            continue
        checked += 1
        if day in stored_by_day:
            diffs.append(abs(legacy - stored_by_day[day]))
    return OverlapReport(checked, max(diffs) if diffs else None)


async def _main(start: date, end: date, *, write: bool) -> None:
    settings = get_settings()
    clock = SystemClock()
    engine = make_engine(settings.database_url)
    try:
        async with (
            make_sessionmaker(engine)() as session,
            NseHttp(settings.cache_dir, min_interval=settings.nse_min_interval_seconds) as http,
        ):
            summary = await backfill_pcr(
                session, http, start=start, end=end, clock=clock, write=write
            )
    finally:
        await engine.dispose()
    print(summary, flush=True)
    if not write:
        print("dry run: nothing written (pass --write to insert missing days)")


async def _main_verify(days: Sequence[date]) -> None:
    settings = get_settings()
    engine = make_engine(settings.database_url)
    try:
        async with (
            make_sessionmaker(engine)() as session,
            NseHttp(settings.cache_dir, min_interval=settings.nse_min_interval_seconds) as http,
        ):
            report = await verify_pcr_overlap(session, http, days=sorted(days))
    finally:
        await engine.dispose()
    print(report, flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Backfill the Nifty PCR from NSE's legacy F&O archive. Insert-only: "
            "never replaces a row the nightly UDiFF job already wrote. "
            "Sequential through NseHttp at settings.nse_min_interval_seconds "
            "(0.5s by default) -- never add concurrency here. The default "
            f"window ({DEFAULT_START} .. {FO_UDIFF_FROM - timedelta(days=1)}) is "
            "about 1,850 weekday requests for about 1,770 trading days, "
            "roughly fifteen minutes."
        )
    )
    parser.add_argument("--start", type=date.fromisoformat, default=DEFAULT_START)
    parser.add_argument("--end", type=date.fromisoformat, default=FO_UDIFF_FROM - timedelta(days=1))
    parser.add_argument(
        "--write", action="store_true", help="insert missing days (default: fetch only)"
    )
    parser.add_argument(
        "--verify-overlap",
        type=date.fromisoformat,
        nargs="+",
        default=None,
        metavar="YYYY-MM-DD",
        help=(
            "instead of backfilling, cross-check these overlap days' legacy "
            "figure against the stored UDiFF row and print the largest "
            "difference. Writes nothing."
        ),
    )
    args = parser.parse_args()
    configure_logging(get_settings().log_level)
    if args.verify_overlap:
        asyncio.run(_main_verify(args.verify_overlap))
    else:
        asyncio.run(_main(args.start, args.end, write=args.write))


if __name__ == "__main__":
    main()
