"""NSE's ETF and SME corporate actions, back to 2016-11 (ISIN-successions Task 3b).

`sync_corporate_actions` asked NSE for `index=equities` only, so no ETF (`mf`)
or SME (`sme`) action was ever stored. NIFTYBEES's 10:1 and GOLDBEES's 100:1
unit splits (ex 2019-12-19) were missing, which marked a held ETF down 90-99 %
in research, and an SME split read as a crash.

`python -m paperbull.market_data.corporate_actions.history [--write]`, or
`make corporate-actions-history [START=...] [END=...] [WRITE=1]`.

- **The dry run is the default.** It fetches, then reads `paperbull` inside
  `SET TRANSACTION READ ONLY` and rolls back. It prints what would be stored,
  what each pass of the linker would link (pass 3 also covers the orphans
  already stored, such as TECHM's 2026-11-30 bonus), the reviewed succession
  factors the new actions would refuse (RULING 1), and any current holding or
  pending order a due action would reach at the next 08:45 sweep.
- **`--write`** stores every fetched record through `upsert_from_nse`, then
  runs the linker with pass 3 on (`link_instruments(lone=True)`), in one
  transaction. It is the reviewed first write. The nightly job's own `mf` and
  `sme` fetch, and pass 3, wait for `extended_actions_live`.

**Requests.** One per index per yearly window, the backfill's windows
(`yearly_windows`), sequentially through one paced `NseHttp`: about 22 for
2016-11 to 2026. Every request completes before the database is touched, so
a failed fetch writes nothing.
"""

from __future__ import annotations

import argparse
import asyncio
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.config import get_settings
from paperbull.market_data.corporate_actions.models import CorporateAction
from paperbull.market_data.corporate_actions.parser import ActionKind
from paperbull.market_data.corporate_actions.service import (
    GO_LIVE_DATE,
    CorporateActionsService,
    LinkReport,
    LoneLink,
    PendingAction,
    _optional_date,
    lone_links,
    normalise_records,
)
from paperbull.market_data.instruments import successions as sx
from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.nse.http import NseHttp
from paperbull.market_data.nse.urls import EXTENDED_ACTION_INDICES, corporate_actions_url
from paperbull.platform.clock import IST, Clock, SystemClock
from paperbull.platform.db import make_engine, make_sessionmaker

#: The first month of `corporate_actions`' equity history (min `ex_date`
#: 2016-11-28, measured 2026-12-06), so the new feeds start where it does.
HISTORY_START = date(2016, 11, 1)

_FACTOR_KINDS = (ActionKind.SPLIT.value, ActionKind.BONUS.value)


def yearly_windows(start: date, end: date) -> list[tuple[date, date]]:
    """`[start, end]` cut at each calendar year, as `make backfill` fetches corporate actions."""
    return [
        (max(start, date(year, 1, 1)), min(end, date(year, 12, 31)))
        for year in range(start.year, end.year + 1)
    ]


async def fetch(
    http: NseHttp, start: date, end: date, indices: Sequence[str]
) -> dict[str, list[dict[str, Any]]]:
    """Every record for each index over `[start, end]`, one request per yearly window."""
    out: dict[str, list[dict[str, Any]]] = {}
    for index in indices:
        records: list[dict[str, Any]] = []
        for window_start, window_end in yearly_windows(start, end):
            payload = await http.get_json(corporate_actions_url(window_start, window_end, index))
            if not isinstance(payload, list):
                raise ValueError(f"unexpected {index} corporate actions payload")
            records.extend(payload)
        out[index] = records
    return out


@dataclass(frozen=True)
class _Due:
    symbol: str
    isin: str
    ex_date: date
    kind: str
    instrument_id: int
    price_factor: Decimal | None


@dataclass(frozen=True)
class Exposure:
    """A due action the next 08:45 sweep would apply to a current portfolio."""

    symbol: str
    isin: str
    ex_date: date
    kind: str
    instrument_id: int
    visited: tuple[int, ...]
    latecomers: tuple[int, ...]


@dataclass
class HistoryReport:
    fetched: dict[str, int]
    rows: dict[str, list[dict[str, Any]]]
    #: Records NSE sent with no ex-date (redemptions, meetings): never stored.
    undated: dict[str, int] = field(default_factory=dict)
    new: int = 0
    existing: int = 0
    exact: int = 0
    lone: list[LoneLink] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    rejected_reviewed: list[str] = field(default_factory=list)
    exposure: list[Exposure] = field(default_factory=list)
    stored: int | None = None
    linked: LinkReport | None = None


def _undated(fetched: Mapping[str, Sequence[Mapping[str, Any]]]) -> dict[str, int]:
    return {
        index: sum(1 for record in records if _optional_date(record.get("exDate")) is None)
        for index, records in fetched.items()
    }


def _extra(rows: Sequence[Mapping[str, Any]]) -> list[sx.ExtraAction]:
    return [
        sx.ExtraAction(
            label=f"{row['symbol']} {row['isin']} ex {row['ex_date']}",
            isin=row["isin"],
            symbol=row["symbol"],
            ex_date=row["ex_date"],
            kind=row["kind"],
            factor=row["price_factor"],
        )
        for row in rows
        if row["kind"] in _FACTOR_KINDS and row["price_factor"] is not None
    ]


async def _exposure(session: AsyncSession, due: Sequence[_Due], today: date) -> list[Exposure]:
    """What the next 08:45 sweep would do with each action the write makes due.

    Asked of `trading`'s own selection (`sweep_reach`, the function the sweep
    calls), never by reading `holdings` here: spec §2.2. Cached per
    (instrument, ex-date, factor or not), which is all the selection reads.
    """
    from paperbull.trading.corporate_actions import SweepReach, sweep_reach

    cache: dict[tuple[int, date, bool], SweepReach] = {}
    out: list[Exposure] = []
    for item in due:
        key = (item.instrument_id, item.ex_date, item.price_factor is not None)
        if key not in cache:
            cache[key] = await sweep_reach(
                session,
                instrument_id=item.instrument_id,
                ex_date=item.ex_date,
                price_factor=item.price_factor,
                today=today,
            )
        reach = cache[key]
        if reach.visited or reach.latecomers:
            out.append(
                Exposure(
                    item.symbol,
                    item.isin,
                    item.ex_date,
                    item.kind,
                    item.instrument_id,
                    reach.visited,
                    reach.latecomers,
                )
            )
    return out


async def preview(
    session: AsyncSession,
    fetched: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    clock: Clock,
    reviewed_path: Path = sx.REVIEWED_PATH,
) -> HistoryReport:
    """What `--write` would do, inside `SET TRANSACTION READ ONLY`; rolled back."""
    await session.execute(text("SET TRANSACTION READ ONLY"))
    try:
        return await _preview(session, fetched, clock=clock, reviewed_path=reviewed_path)
    finally:
        await session.rollback()


async def _preview(
    session: AsyncSession,
    fetched: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    clock: Clock,
    reviewed_path: Path,
) -> HistoryReport:
    now = clock.now()
    today = now.astimezone(IST).date()
    rows = {index: normalise_records(records, now) for index, records in fetched.items()}
    report = HistoryReport(
        fetched={index: len(records) for index, records in fetched.items()},
        rows=rows,
        undated=_undated(fetched),
    )
    stored = {
        (isin, ex_date, subject): (aid, factor, applied)
        for aid, isin, ex_date, subject, factor, applied in (
            await session.execute(
                select(
                    CorporateAction.id,
                    CorporateAction.isin,
                    CorporateAction.ex_date,
                    CorporateAction.subject,
                    CorporateAction.price_factor,
                    CorporateAction.applied_at,
                )
            )
        ).tuples()
    }
    id_of = dict((await session.execute(select(Instrument.isin, Instrument.id))).tuples().all())
    new_rows = [
        row
        for index_rows in rows.values()
        for row in index_rows
        if (row["isin"], row["ex_date"], row["subject"]) not in stored
    ]
    report.new = len(new_rows)
    report.existing = sum(len(r) for r in rows.values()) - report.new

    due: list[_Due] = []
    pending: list[PendingAction] = []
    new_factor: dict[tuple[str, date, str, str], Decimal | None] = {}
    for row in new_rows:
        target = id_of.get(row["isin"])
        if target is not None:
            report.exact += 1
            if row["ex_date"] <= today:
                due.append(
                    _Due(
                        row["symbol"],
                        row["isin"],
                        row["ex_date"],
                        row["kind"],
                        target,
                        row["price_factor"],
                    )
                )
        else:
            key = (row["isin"], row["ex_date"], row["symbol"], row["kind"])
            new_factor[key] = row["price_factor"]
            pending.append(
                PendingAction(None, row["isin"], row["symbol"], row["ex_date"], row["kind"])
            )
    # Pass 3's first write reaches every stored orphan too, not only the new rows.
    pending += [
        PendingAction(aid, isin, symbol, ex_date, kind)
        for aid, isin, symbol, ex_date, kind in (
            await session.execute(
                select(
                    CorporateAction.id,
                    CorporateAction.isin,
                    CorporateAction.symbol,
                    CorporateAction.ex_date,
                    CorporateAction.kind,
                )
                .where(CorporateAction.instrument_id.is_(None))
                .order_by(CorporateAction.id)
            )
        ).tuples()
    ]
    report.lone = await lone_links(session, pending)
    by_id = {aid: (factor, applied) for aid, factor, applied in stored.values()}
    for link in report.lone:
        if link.ex_date > today:
            continue
        if link.action_id is None:
            factor = new_factor[(link.isin, link.ex_date, link.symbol, link.kind)]
        else:
            factor, applied_at = by_id[link.action_id]
            if applied_at is not None:
                continue
        due.append(
            _Due(link.symbol, link.isin, link.ex_date, link.kind, link.instrument_id, factor)
        )
    report.exposure = await _exposure(session, due, today)

    found = await sx.scan(
        session, sx.load_reviewed(reviewed_path), strict=False, extra_actions=_extra(new_rows)
    )
    report.conflicts = list(found.conflicts)
    report.rejected_reviewed = list(found.rejected_reviewed)
    return report


async def write(
    session: AsyncSession,
    fetched: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    clock: Clock,
) -> HistoryReport:
    """Store every fetched record, then link with pass 3 on. One transaction, committed."""
    report = HistoryReport(
        fetched={index: len(records) for index, records in fetched.items()},
        rows={index: normalise_records(records, clock.now()) for index, records in fetched.items()},
        undated=_undated(fetched),
    )
    service = CorporateActionsService(session, clock)
    try:
        stored = 0
        for records in fetched.values():
            stored += await service.upsert_from_nse(records)
        report.stored = stored
        report.linked = await service.link_instruments(lone=True)
    except BaseException:
        await session.rollback()
        raise
    await session.commit()
    return report


def _factor(value: Decimal | None) -> str:
    """At `price_factor`'s stored scale, NUMERIC(20,10): what the write will store."""
    if value is None:
        return "-"
    return str(value.quantize(Decimal("1e-10"), ROUND_HALF_UP).normalize())


def render(report: HistoryReport) -> list[str]:
    lines: list[str] = []
    for index, rows in report.rows.items():
        kinds = Counter(row["kind"] for row in rows)
        lines.append(
            f"{index}: {report.fetched[index]} records, {len(rows)} stored after "
            f"de-duplication ({report.undated.get(index, 0)} without an ex-date; "
            f"{', '.join(f'{k} {kinds[k]}' for k in sorted(kinds))})"
        )
        for row in sorted(rows, key=lambda r: (r["ex_date"], r["symbol"])):
            if row["kind"] in _FACTOR_KINDS:
                lines.append(
                    f"   {row['ex_date']} {row['symbol']:<12} {row['isin']:<12} "
                    f"{row['kind']:<5} factor {_factor(row['price_factor'])}  {row['subject']}"
                )
    if report.stored is not None and report.linked is not None:
        link = report.linked
        lines.append(f"stored {report.stored} rows (insert or update)")
        lines.append(
            f"linked: exact {link.exact}, relinked {link.relinked} (pass 2, "
            f"successions_live), lone {len(link.lone)} (pass 3), "
            f"still unlinked {link.still_unlinked}"
        )
        lines.extend(_lone_lines(link.lone))
        return lines
    lines.append(f"would insert {report.new} new rows; {report.existing} already stored")
    lines.append(f"would link exactly (pass 1): {report.exact} of the new rows")
    lines.append(f"would link to a lone listing (pass 3): {len(report.lone)}")
    lines.extend(_lone_lines(report.lone))
    for title, items in (
        ("reviewed factors the new actions would refuse (RULING 1)", report.conflicts),
        ("rejected reviewed", report.rejected_reviewed),
    ):
        lines.append(f"-- {title}: {len(items)}")
        lines.extend(f"   {item}" for item in items)
    lines.append(
        f"-- due actions the next 08:45 sweep would apply to a portfolio: {len(report.exposure)}"
    )
    lines.extend(
        f"   {e.kind} {e.symbol} {e.isin} ex {e.ex_date} -> {e.instrument_id}: applied to "
        f"portfolios {list(e.visited)}; skipped as bought after the ex-date "
        f"{list(e.latecomers)}"
        for e in report.exposure
    )
    return lines


def _lone_lines(links: Sequence[LoneLink]) -> list[str]:
    kinds = Counter(link.kind for link in links)
    out = [f"   by kind: {', '.join(f'{k} {kinds[k]}' for k in sorted(kinds))}"] if links else []
    out += [
        f"   {link.ex_date} {link.kind:<8} {link.symbol:<12} {link.isin:<12} -> "
        f"{link.instrument_id} ({link.instrument_isin})"
        + (f" #{link.action_id}" if link.action_id is not None else " (new)")
        for link in links
        if link.kind in _FACTOR_KINDS or link.ex_date >= GO_LIVE_DATE
    ]
    return out


async def _main(*, start: date, end: date, indices: Sequence[str], write_: bool) -> None:
    settings = get_settings()
    clock = SystemClock()
    async with NseHttp(settings.cache_dir, min_interval=settings.nse_min_interval_seconds) as http:
        fetched = await fetch(http, start, end, indices)
    engine = make_engine(settings.database_url)
    try:
        async with make_sessionmaker(engine)() as session:
            if write_:
                report = await write(session, fetched, clock=clock)
            else:
                report = await preview(session, fetched, clock=clock)
    finally:
        await engine.dispose()
    for line in render(report):
        print(line)
    if not write_:
        print("# dry run (fetched; READ ONLY against the database): nothing written")


def main() -> None:
    today = SystemClock().now().astimezone(IST).date()
    parser = argparse.ArgumentParser(
        description="Fetch NSE's ETF (mf) and SME corporate actions. Dry run by default."
    )
    parser.add_argument("--start", type=date.fromisoformat, default=HISTORY_START)
    parser.add_argument("--end", type=date.fromisoformat, default=today + timedelta(days=90))
    parser.add_argument("--index", action="append", choices=EXTENDED_ACTION_INDICES, dest="indices")
    parser.add_argument("--write", action="store_true", help="store and link (default: dry run)")
    args = parser.parse_args()
    asyncio.run(
        _main(
            start=args.start,
            end=args.end,
            indices=args.indices or EXTENDED_ACTION_INDICES,
            write_=args.write,
        )
    )


if __name__ == "__main__":
    main()
