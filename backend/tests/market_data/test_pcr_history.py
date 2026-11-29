"""The legacy PCR backfill: insert-only survival, resumability, and counting.

Expected values are hand-computed and restated as literals here, never read
back from the module under test.
"""

import io
import zipfile
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.nse.http import NotPublished
from paperbull.market_data.nse.urls import FO_UDIFF_FROM, fo_bhavcopy_legacy_url
from paperbull.market_data.pcr_history import (
    OverlapReport,
    PcrSummary,
    backfill_pcr,
    verify_pcr_overlap,
)
from paperbull.market_data.series import keys
from paperbull.market_data.series.repository import SeriesPoint, load_series, upsert_points
from paperbull.platform.clock import FakeClock

CLOCK = FakeClock(datetime(2026, 11, 30, 10, 0, tzinfo=UTC))

_HEADER = (
    "INSTRUMENT,SYMBOL,EXPIRY_DT,STRIKE_PR,OPTION_TYP,OPEN,HIGH,LOW,CLOSE,SETTLE_PR,"
    "CONTRACTS,VAL_INLAKH,OPEN_INT,CHG_IN_OI,TIMESTAMP,"
)


def _legacy_zip(day: date, *, call_oi: int, put_oi: int) -> bytes:
    """A minimal legacy F&O bhavcopy with one Nifty OPTIDX CE and PE row."""
    rows = [_HEADER]
    if call_oi or put_oi:
        expiry = day.strftime("%d-%b-%Y").upper()
        rows.append(f"OPTIDX,NIFTY,{expiry},25000.0,CE,0.0,0.0,0.0,0.0,0.0,0,0,{call_oi},0,")
        rows.append(f"OPTIDX,NIFTY,{expiry},25000.0,PE,0.0,0.0,0.0,0.0,0.0,0,0,{put_oi},0,")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(f"fo{day:%d%b%Y}bhav.csv".upper(), "\n".join(rows) + "\n")
    return buf.getvalue()


class FakeArchive:
    """Stands in for `NseHttp`: serves legacy zips by URL, 404s for holidays."""

    def __init__(self, files: dict[str, bytes], *, holidays: frozenset[str] = frozenset()) -> None:
        self._files = files
        self._holidays = holidays
        self.calls: list[str] = []

    async def get_bytes(self, url: str, *, cache: bool) -> bytes:
        assert cache is False, "a one-off backfill must never cache the legacy archive"
        self.calls.append(url)
        if url in self._holidays:
            raise NotPublished(url)
        return self._files[url]


class CrashingArchive:
    """Like `FakeArchive`, but raises a plain `RuntimeError` for one URL --
    standing in for an uncaught `NseBlocked` or exhausted transport retry
    partway through a run, neither of which `backfill_pcr` catches."""

    def __init__(self, files: dict[str, bytes], *, crash_on: str) -> None:
        self._files = files
        self._crash_on = crash_on
        self.calls: list[str] = []

    async def get_bytes(self, url: str, *, cache: bool) -> bytes:
        assert cache is False
        self.calls.append(url)
        if url == self._crash_on:
            raise RuntimeError("NSE blocked the crawl")
        return self._files[url]


# ---------------------------------------------------------------- backfill --


async def test_a_weekday_is_fetched_and_its_pcr_inserted(db_session: AsyncSession) -> None:
    day = date(2023, 12, 28)  # Thursday, before FO_UDIFF_FROM
    archive = FakeArchive(
        {fo_bhavcopy_legacy_url(day): _legacy_zip(day, call_oi=20000, put_oi=24689)}
    )

    summary = await backfill_pcr(db_session, archive, start=day, end=day, clock=CLOCK, write=True)

    # 24689 / 20000 = 1.23445, which ROUND_HALF_UP rounds to 1.2345 -- the
    # same tie-at-the-fifth-decimal fixture shape Task 1 used, restated here
    # by hand rather than imported.
    assert summary == PcrSummary(
        fetched=1, inserted=1, skipped_stored=0, not_published=0, no_pcr_in_file=0
    )
    stored = await load_series(db_session, [keys.PCR_NIFTY], day, day)
    row = stored[keys.PCR_NIFTY][0]
    assert (row.value, row.source) == (Decimal("1.234500"), "nse_legacy")


async def test_weekends_cost_no_request(db_session: AsyncSession) -> None:
    saturday, sunday = date(2023, 12, 30), date(2023, 12, 31)
    archive = FakeArchive({})  # no URL registered at all

    summary = await backfill_pcr(
        db_session, archive, start=saturday, end=sunday, clock=CLOCK, write=True
    )

    assert archive.calls == []
    assert summary == PcrSummary(
        fetched=0, inserted=0, skipped_stored=0, not_published=0, no_pcr_in_file=0
    )


async def test_a_weekday_holiday_is_counted_not_raised(db_session: AsyncSession) -> None:
    day = date(2023, 12, 25)  # Monday; treated as a holiday by the fixture
    archive = FakeArchive({}, holidays=frozenset({fo_bhavcopy_legacy_url(day)}))

    summary = await backfill_pcr(db_session, archive, start=day, end=day, clock=CLOCK, write=True)

    assert summary == PcrSummary(
        fetched=0, inserted=0, skipped_stored=0, not_published=1, no_pcr_in_file=0
    )


async def test_a_published_file_with_no_nifty_pcr_is_counted_separately(
    db_session: AsyncSession,
) -> None:
    """Zero call OI (`parse_fo_pcr_legacy` returns `None`) must not be
    conflated with `not_published` -- the original PCR defect hid behind
    exactly that conflation for two months (module docstring)."""
    day = date(2023, 12, 28)
    archive = FakeArchive({fo_bhavcopy_legacy_url(day): _legacy_zip(day, call_oi=0, put_oi=0)})

    summary = await backfill_pcr(db_session, archive, start=day, end=day, clock=CLOCK, write=True)

    assert summary == PcrSummary(
        fetched=1, inserted=0, skipped_stored=0, not_published=0, no_pcr_in_file=1
    )
    stored = await load_series(db_session, [keys.PCR_NIFTY], day, day)
    assert stored == {}


async def test_a_day_this_backfill_already_wrote_is_skipped_before_any_request(
    db_session: AsyncSession,
) -> None:
    day = date(2023, 12, 28)
    await upsert_points(
        db_session,
        [SeriesPoint(keys.PCR_NIFTY, day, Decimal("1.000000"))],
        source="nse_legacy",
        clock=CLOCK,
    )
    archive = FakeArchive({})  # would raise KeyError if fetched

    summary = await backfill_pcr(db_session, archive, start=day, end=day, clock=CLOCK, write=True)

    assert archive.calls == []
    assert summary == PcrSummary(
        fetched=0, inserted=0, skipped_stored=1, not_published=0, no_pcr_in_file=0
    )


async def test_a_udiff_row_on_an_overlap_day_survives_a_different_legacy_value(
    db_session: AsyncSession,
) -> None:
    """The property Ruling R-N exists for: on an overlap day, a row the
    nightly UDiFF job already wrote (`source="nse"`) is *not* skipped before
    fetching -- the legacy file is still fetched and parsed -- but
    `insert_missing_points` leaves the stored UDiFF value untouched even
    though the legacy figure computed here disagrees with it."""
    day = date(2024, 1, 2)  # inside the overlap window, on or after FO_UDIFF_FROM
    assert day >= FO_UDIFF_FROM
    await upsert_points(
        db_session,
        [SeriesPoint(keys.PCR_NIFTY, day, Decimal("0.923100"))],
        source="nse",
        clock=CLOCK,
    )
    # A legacy value that deliberately disagrees with the stored UDiFF row.
    archive = FakeArchive({fo_bhavcopy_legacy_url(day): _legacy_zip(day, call_oi=1, put_oi=1)})

    summary = await backfill_pcr(db_session, archive, start=day, end=day, clock=CLOCK, write=True)

    assert archive.calls == [fo_bhavcopy_legacy_url(day)]  # it was fetched, not skipped
    assert summary.fetched == 1
    assert summary.inserted == 0  # insert_missing_points found a row already there
    stored = await load_series(db_session, [keys.PCR_NIFTY], day, day)
    row = stored[keys.PCR_NIFTY][0]
    assert (row.value, row.source) == (Decimal("0.923100"), "nse")  # unchanged


async def test_a_dry_run_still_fetches_but_writes_nothing(db_session: AsyncSession) -> None:
    day = date(2023, 12, 28)
    archive = FakeArchive({fo_bhavcopy_legacy_url(day): _legacy_zip(day, call_oi=1, put_oi=1)})

    summary = await backfill_pcr(db_session, archive, start=day, end=day, clock=CLOCK, write=False)

    assert summary.fetched == 1
    assert summary.inserted == 0
    stored = await load_series(db_session, [keys.PCR_NIFTY], day, day)
    assert stored == {}


async def test_a_crash_partway_through_leaves_earlier_days_persisted(
    db_session: AsyncSession,
) -> None:
    """Fix round (review Finding 1): a day is inserted as soon as it is
    parsed, not accumulated across the whole run. An exception other than
    `NotPublished` -- an uncaught `NseBlocked`, say -- must therefore lose
    at most the single day in flight, with every earlier day already
    committed."""
    days = [
        date(2023, 12, 4),  # Mon
        date(2023, 12, 5),  # Tue
        date(2023, 12, 6),  # Wed
        date(2023, 12, 7),  # Thu
        date(2023, 12, 8),  # Fri
        date(2023, 12, 11),  # Mon
        date(2023, 12, 12),  # Tue
        date(2023, 12, 13),  # Wed
        date(2023, 12, 14),  # Thu -- the 9th weekday; the crash lands here
        date(2023, 12, 15),  # Fri -- never reached
    ]
    assert len(days) == 10 and all(d.weekday() < 5 for d in days)
    crash_day = days[8]
    files = {
        fo_bhavcopy_legacy_url(d): _legacy_zip(d, call_oi=1, put_oi=1)
        for d in days
        if d != crash_day
    }
    archive = CrashingArchive(files, crash_on=fo_bhavcopy_legacy_url(crash_day))

    with pytest.raises(RuntimeError, match="NSE blocked"):
        await backfill_pcr(
            db_session, archive, start=days[0], end=days[-1], clock=CLOCK, write=True
        )

    stored = await load_series(db_session, [keys.PCR_NIFTY], days[0], days[-1])
    persisted = {row.trade_date for row in stored.get(keys.PCR_NIFTY, [])}
    assert persisted == set(days[:8])
    assert len(persisted) == 8  # the exact count: the 8 days before the crash


async def test_an_inverted_range_is_refused(db_session: AsyncSession) -> None:
    archive = FakeArchive({})
    with pytest.raises(ValueError, match="after end"):
        await backfill_pcr(
            db_session,
            archive,
            start=date(2023, 12, 2),
            end=date(2023, 12, 1),
            clock=CLOCK,
            write=True,
        )


# ------------------------------------------------------------ verify_overlap --


async def test_verify_pcr_overlap_measures_the_largest_difference(
    db_session: AsyncSession,
) -> None:
    day_a, day_b = date(2024, 1, 2), date(2024, 1, 3)
    await upsert_points(
        db_session,
        [
            SeriesPoint(keys.PCR_NIFTY, day_a, Decimal("0.923100")),
            SeriesPoint(keys.PCR_NIFTY, day_b, Decimal("1.000000")),
        ],
        source="nse",
        clock=CLOCK,
    )
    archive = FakeArchive(
        {
            # day_a's legacy figure matches exactly (call=174991175, put=161531425
            # -> 0.9231, Pre-flight 2's literal).
            fo_bhavcopy_legacy_url(day_a): _legacy_zip(day_a, call_oi=174991175, put_oi=161531425),
            # day_b's legacy figure disagrees by exactly 0.1000.
            fo_bhavcopy_legacy_url(day_b): _legacy_zip(day_b, call_oi=10, put_oi=11),
        }
    )

    report = await verify_pcr_overlap(db_session, archive, days=[day_a, day_b])

    assert report.checked == 2
    assert report.max_diff == Decimal("0.100000")


async def test_verify_pcr_overlap_writes_nothing(db_session: AsyncSession) -> None:
    day = date(2024, 1, 2)
    archive = FakeArchive({fo_bhavcopy_legacy_url(day): _legacy_zip(day, call_oi=1, put_oi=1)})

    await verify_pcr_overlap(db_session, archive, days=[day])

    stored = await load_series(db_session, [keys.PCR_NIFTY], day, day)
    assert stored == {}


async def test_verify_pcr_overlap_an_unpublished_day_is_not_counted(
    db_session: AsyncSession,
) -> None:
    day = date(2024, 1, 2)
    archive = FakeArchive({}, holidays=frozenset({fo_bhavcopy_legacy_url(day)}))

    report = await verify_pcr_overlap(db_session, archive, days=[day])

    assert report == OverlapReport(0, None)
