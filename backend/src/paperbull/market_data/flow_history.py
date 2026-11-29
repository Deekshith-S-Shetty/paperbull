"""Historical FII/DII cash flows, backfilled from Trendlyne's dated pages.

**Why this exists.** §6.2's Market Mood Score ranks every component over a
rolling three-year percentile, but NSE's FII/DII endpoint (`sync_market_flows`)
serves **today only**. It has no date parameter and no archive, so the nightly
job can build history forward and never backward. No official source
publishes the same series historically. NSDL and CDSL publish FPI flows, and
SEBI publishes mutual-fund flows, but neither is NSE's FII/DII figure (DII also
covers insurers, banks and pension funds). See
`docs/superpowers/notes/2026-11-25-m3b-preflight-decisions.md` for every
source that was probed.

**What Trendlyne serves.** Each `cash-pastmonth/<DD-Mon-YYYY>/` page embeds
the 31 days ending on that date (e.g. "16 Dec 2015 to 15 Jan 2016") as JSON in
the `data-jsondata` attribute of `<table id="cash-table-main-pastmonth">`.
These are daily FII and DII gross purchases, gross sales and net, in ₹ crore,
to one decimal, labelled "Cash Provisional". **It republishes NSE's own
provisional series:** on all 17 days it shared with our nightly NSE ingest
(2026-10-15 to 2026-11-13), FII and DII net matched to within ₹0.05 crore,
which is Trendlyne's one-decimal rounding of NSE's two decimals.

**Three rules, each a guard against a specific failure:**

- **Insert-only, never overwrite** (`insert_missing_points`). NSE stays the
  authority. A day the nightly job stored is never replaced by a republished,
  coarser copy, so re-running this importer over a range that overlaps the
  live ingest is harmless. That is what makes it usable as a **gap repair**
  as well as a one-off backfill: NSE's endpoint serves only the latest day, so
  a night the job missed is otherwise lost for good.
- **Every row is marked `source="trendlyne"`**, so a later reconciliation or
  replacement can find exactly what this wrote.
- **A layout change fails loudly** (`ParseError`), never as a quiet zero rows.
  The page holds several tables with ISO-dated rows. The *monthly* cash table
  (`cash-table-main-monthly`) dates its month totals on month-end days. A
  parser that grabbed the wrong table would write a month's total as one
  day's flow, on a date that really is a trading day. So the table is found
  by its exact id, and the columns by their exact header names, never by
  position.

**Pacing.** Trendlyne's robots.txt sets `Crawl-delay: 10` and does not
disallow `macro-data`, so requests go at most one per `MIN_INTERVAL_SECONDS`.
Ten years is about 130 pages, about 22 minutes. A page whose window ended
more than `SETTLED_AFTER_DAYS` ago is cached on disk, so a dry run followed by
a writing run fetches each settled page once. A recent page is never cached,
because its last days may not be published yet.

**Two entry points.** `make flow-history` runs the one-off ten-year backfill,
or a manual repair over any window. `flow_gap_fill` is the weekly scheduled
job: it re-checks the last 30 days, fills any night the NSE job missed, and
refuses to write if the overlap stops agreeing (`FlowDivergence`).

**Precision.** Historical rows carry 0.1 Cr where NSE's carry 0.01. That is
immaterial for a percentile rank, and the value is stored as published, not
padded.
"""

import argparse
import asyncio
import html
import json
import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.config import get_settings
from paperbull.market_data.nse.http import NseHttp
from paperbull.market_data.nse.parsers import ParseError
from paperbull.market_data.series import keys
from paperbull.market_data.series.repository import (
    SeriesPoint,
    insert_missing_points,
    load_series,
)
from paperbull.platform.clock import IST, Clock, SystemClock
from paperbull.platform.db import make_engine, make_sessionmaker
from paperbull.platform.jobs.runner import SkipJob
from paperbull.platform.logging import configure_logging

if TYPE_CHECKING:
    from paperbull.market_data.jobs import JobDeps

SOURCE = "trendlyne"

#: Trendlyne's robots.txt `Crawl-delay`.
MIN_INTERVAL_SECONDS = 10.0

#: The days a page is *assumed* to cover, ending on its date, which is also
#: the step between pages. Three measured pages each covered 31 days
#: (16 Dec 2015 .. 15 Jan 2016, 15 Nov .. 15 Dec 2020, 15 Oct .. 14 Nov 2026).
#: Stepping by the shortest calendar month instead of 31 leaves three days of
#: margin in case a window is ever "one month back" rather than 31 days, at
#: the cost of about 10 % more pages.
PAGE_STEP_DAYS = 28

#: A window that ended this long ago is treated as settled and cached.
SETTLED_AFTER_DAYS = 7

#: How far back the weekly gap-fill looks. A month, so one failed weekly run
#: is covered by the next.
GAP_FILL_DAYS = 30

#: The largest |stored - Trendlyne| tolerated on a day both hold, in ₹ crore,
#: before a write is refused. Measured agreement is within 0.05 (one-decimal
#: rounding of NSE's two decimals). 0.10 also allows for Trendlyne deriving net
#: from separately rounded gross figures. A different series (FPI rather than
#: FII, say) differs by hundreds of crore, so the margin cannot mask that.
MAX_DIVERGENCE = Decimal("0.10")

_TABLE_ID = "cash-table-main-pastmonth"
_DATE = "date"
_FII_NET = "FII Net Purchase / Sales"
_DII_NET = "DII Net Purchase / Sales"
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_ISO_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml",
}


@dataclass(frozen=True)
class FlowDay:
    day: date
    fii_net: Decimal
    dii_net: Decimal


class PageFetcher(Protocol):
    async def get_bytes(self, url: str, *, cache: bool) -> bytes: ...


def cash_pastmonth_url(end: date) -> str:
    # Month names spelled out rather than `%b`, which follows the process
    # locale and would build a URL Trendlyne does not serve under any other.
    return (
        "https://trendlyne.com/macro-data/fii-dii/latest/cash-pastmonth/"
        f"{end.day:02d}-{_MONTHS[end.month - 1]}-{end.year}/"
    )


def page_end_dates(start: date, end: date) -> Iterator[date]:
    """Page dates, newest first, whose windows together cover `[start, end]`."""
    if start > end:
        raise ValueError(f"start {start} is after end {end}")
    page = end
    yield page
    # The earliest day this page is assumed to cover is `PAGE_STEP_DAYS - 1`
    # before it; stop once that reaches the start.
    while page - timedelta(days=PAGE_STEP_DAYS - 1) > start:
        page -= timedelta(days=PAGE_STEP_DAYS)
        yield page


def _decimal(value: object, column: str, day: str) -> Decimal:
    # `str()` first: the JSON numbers are binary floats, and `Decimal(float)`
    # would store -1123.8 as -1123.799999999999954525264911353588104248046875.
    try:
        result = Decimal(str(value))
    except InvalidOperation as exc:
        raise ParseError(f"{column} on {day} is not a number: {value!r}") from exc
    if not result.is_finite():
        raise ParseError(f"{column} on {day} is not finite: {value!r}")
    return result


def parse_cash_pastmonth(page: str) -> list[FlowDay]:
    """The daily FII/DII net flows in one `cash-pastmonth` page, oldest first."""
    tag = re.search(rf'<table\b[^>]*\bid="{_TABLE_ID}"[^>]*>', page)
    if tag is None:
        raise ParseError(f"no <table id={_TABLE_ID!r}>: Trendlyne's layout has changed")
    attribute = re.search(r'\bdata-jsondata="([^"]*)"', tag.group(0))
    if attribute is None:
        raise ParseError(f"<table id={_TABLE_ID!r}> carries no data-jsondata")
    try:
        table = json.loads(html.unescape(attribute.group(1)))
        headers = list(table["headers"])
        rows = list(table["data"])
    except (ValueError, KeyError, TypeError) as exc:
        raise ParseError(f"unreadable data-jsondata in {_TABLE_ID}: {exc}") from exc
    missing = [name for name in (_DATE, _FII_NET, _DII_NET) if name not in headers]
    if missing:
        raise ParseError(f"{_TABLE_ID} lacks columns {missing}; headers were {headers}")
    at_date, at_fii, at_dii = (headers.index(n) for n in (_DATE, _FII_NET, _DII_NET))

    by_day: dict[date, FlowDay] = {}
    for row in rows:
        label = str(row[at_date])
        # "Last 30 Days", "Last 2 Weeks" and "Last 1 Week" are aggregates
        # that sit in the same table as the days.
        if not _ISO_DAY.match(label):
            continue
        day = date.fromisoformat(label)
        flow = FlowDay(
            day, _decimal(row[at_fii], _FII_NET, label), _decimal(row[at_dii], _DII_NET, label)
        )
        if by_day.get(day, flow) != flow:
            raise ParseError(f"{_TABLE_ID} lists {day} twice with different values")
        by_day[day] = flow
    return [by_day[day] for day in sorted(by_day)]


async def fetch_flow_history(
    http: PageFetcher, start: date, end: date, *, today: date
) -> list[FlowDay]:
    """Every published day in `[start, end]`, oldest first.

    Where two pages both carry a day (their one-day overlap), the newer page
    wins, since a provisional figure is only ever revised forward. Pages are
    fetched newest first, so the first sighting is kept.
    """
    found: dict[date, FlowDay] = {}
    for page_end in page_end_dates(start, end):
        settled = page_end <= today - timedelta(days=SETTLED_AFTER_DAYS)
        body = await http.get_bytes(cash_pastmonth_url(page_end), cache=settled)
        for flow in parse_cash_pastmonth(body.decode("utf-8", errors="replace")):
            if start <= flow.day <= end:
                found.setdefault(flow.day, flow)
    return [found[day] for day in sorted(found)]


class FlowDivergence(Exception):
    """Trendlyne disagrees with a stored row by more than `MAX_DIVERGENCE`.

    Raised **before** anything is written. If the overlap stops agreeing, the
    source has stopped republishing NSE's series, and every gap it would fill
    is suspect too.
    """


@dataclass(frozen=True)
class WriteSummary:
    offered: int
    inserted: int
    #: Days where a row already existed for both series, which were left alone.
    overlap_days: int
    #: The largest |stored - Trendlyne| across those days, the cross-check
    #: that the two sources still publish the same series.
    max_overlap_diff: Decimal | None


async def write_flow_history(
    session: AsyncSession,
    flows: Sequence[FlowDay],
    *,
    clock: Clock,
    max_divergence: Decimal = MAX_DIVERGENCE,
) -> WriteSummary:
    if not flows:
        return WriteSummary(0, 0, 0, None)
    stored = await load_series(session, [keys.FII_NET, keys.DII_NET], flows[0].day, flows[-1].day)
    existing = {key: {row.trade_date: row.value for row in rows} for key, rows in stored.items()}
    fii, dii = existing.get(keys.FII_NET, {}), existing.get(keys.DII_NET, {})
    diffs = [
        max(abs(fii[f.day] - f.fii_net), abs(dii[f.day] - f.dii_net))
        for f in flows
        if f.day in fii and f.day in dii
    ]
    worst = max(diffs) if diffs else None
    if worst is not None and worst > max_divergence:
        raise FlowDivergence(
            f"Trendlyne differs from stored FII/DII by up to {worst} Cr (limit "
            f"{max_divergence}); refusing to write {len(flows)} days"
        )
    points = [
        point
        for f in flows
        for point in (
            SeriesPoint(keys.FII_NET, f.day, f.fii_net),
            SeriesPoint(keys.DII_NET, f.day, f.dii_net),
        )
    ]
    inserted = 0
    # Postgres caps a statement at 65,535 bind parameters; eight per row.
    for chunk in range(0, len(points), 1000):
        inserted += await insert_missing_points(
            session, points[chunk : chunk + 1000], source=SOURCE, clock=clock
        )
    return WriteSummary(len(points), inserted, len(diffs), worst)


def trendlyne_http(cache_dir: Path) -> NseHttp:
    """The fetcher every Trendlyne read goes through: robots.txt pacing,
    browser headers, and its own cache directory."""
    return NseHttp(cache_dir / "trendlyne", min_interval=MIN_INTERVAL_SECONDS, headers=_HEADERS)


async def gap_fill(session: AsyncSession, http: PageFetcher, *, clock: Clock, day: date) -> str:
    """Insert any FII/DII day missing from the last `GAP_FILL_DAYS`.

    NSE's endpoint serves only the latest day, so a night `sync_market_flows`
    missed cannot be recovered from NSE. In the first ~40 nights after it
    began, it missed five. This fills them from Trendlyne without touching a
    row NSE wrote, and its overlap check doubles as a weekly test that the
    two sources still agree.
    """
    flows = await fetch_flow_history(http, day - timedelta(days=GAP_FILL_DAYS), day, today=day)
    if not flows:
        raise SkipJob(f"Trendlyne published no FII/DII days in the {GAP_FILL_DAYS} days to {day}")
    summary = await write_flow_history(session, flows, clock=clock)
    return (
        f"days={len(flows)} inserted_rows={summary.inserted} "
        f"overlap_days={summary.overlap_days} max_overlap_diff={summary.max_overlap_diff}"
    )


async def flow_gap_fill(session: AsyncSession, deps: "JobDeps", day: date) -> str:
    """The weekly scheduled job (`worker/celery_app.py`'s `flow-gap-fill-weekly`)."""
    async with trendlyne_http(get_settings().cache_dir) as http:
        return await gap_fill(session, http, clock=deps.clock, day=day)


async def _main(start: date, end: date, *, write: bool) -> None:
    settings = get_settings()
    clock = SystemClock()
    today = clock.now().astimezone(IST).date()
    async with trendlyne_http(settings.cache_dir) as http:
        flows = await fetch_flow_history(http, start, end, today=today)
    if flows:
        print(f"fetched {len(flows)} days, {flows[0].day} .. {flows[-1].day}", flush=True)
    else:
        print("fetched 0 days", flush=True)
    if not write:
        print("dry run: nothing written (pass --write to insert missing days)")
        return
    engine = make_engine(settings.database_url)
    try:
        async with make_sessionmaker(engine)() as session:
            print(await write_flow_history(session, flows, clock=clock))
    finally:
        await engine.dispose()


def main() -> None:
    today = SystemClock().now().astimezone(IST).date()
    parser = argparse.ArgumentParser(
        description=(
            "Backfill or gap-repair FII/DII net cash flows from Trendlyne. "
            "Insert-only: never replaces a stored row."
        )
    )
    parser.add_argument("--start", type=date.fromisoformat, default=today - timedelta(days=3652))
    parser.add_argument("--end", type=date.fromisoformat, default=today)
    parser.add_argument(
        "--write", action="store_true", help="insert missing days (default: fetch only)"
    )
    args = parser.parse_args()
    configure_logging(get_settings().log_level)
    asyncio.run(_main(args.start, args.end, write=args.write))


if __name__ == "__main__":
    main()
