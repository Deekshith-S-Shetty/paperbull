"""Trendlyne FII/DII history: parsing, page coverage, and the insert-only write.

The fixture is a real Trendlyne page (`cash-pastmonth/15-Jan-2016/`, fetched
2026-11-25), trimmed to four of its tables kept verbatim. Expected values are
read off the page by eye and restated here as literals, never computed by
the parser under test.
"""

import html
import json
import re
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.flow_history import (
    FlowDay,
    FlowDivergence,
    cash_pastmonth_url,
    fetch_flow_history,
    gap_fill,
    page_end_dates,
    parse_cash_pastmonth,
    write_flow_history,
)
from paperbull.market_data.nse.parsers import ParseError
from paperbull.market_data.series.models import MarketSeriesPoint
from paperbull.market_data.series.repository import SeriesPoint, load_series, upsert_points
from paperbull.platform.clock import FakeClock
from paperbull.platform.jobs.runner import SkipJob

FIXTURE = Path(__file__).parent / "fixtures" / "trendlyne_cash_15-Jan-2016.html"
CLOCK = FakeClock(datetime(2026, 11, 25, 13, 30, tzinfo=UTC))
FII, DII = "flow:fii_net", "flow:dii_net"


def _page() -> str:
    return FIXTURE.read_text()


def _table(table_id: str, headers: list[str], rows: list[list[object]]) -> str:
    payload = html.escape(json.dumps({"headers": headers, "data": rows}), quote=True)
    return f'<table id="{table_id}" class="x" data-jsondata="{payload}"></table>'


CASH_HEADERS = [
    "date",
    "FII Gross Purchase",
    "FII Gross Sales",
    "FII Net Purchase / Sales",
    "DII Net Purchase / Sales",
    "DII Gross Sales",
    "DII Gross Purchase",
    "details",
]


# ------------------------------------------------------------------ parsing --


def test_parses_every_day_of_the_real_page_and_skips_the_aggregates() -> None:
    flows = parse_cash_pastmonth(_page())

    # The table has 25 rows: three aggregates ("Last 30 Days", "Last 2
    # Weeks", "Last 1 Week") and 22 trading days, 16 Dec 2015 to 15 Jan 2016.
    assert len(flows) == 22
    assert (flows[0].day, flows[-1].day) == (date(2015, 12, 16), date(2016, 1, 15))
    assert flows[-1] == FlowDay(date(2016, 1, 15), Decimal("-1123.8"), Decimal("688.8"))
    assert flows[0] == FlowDay(date(2015, 12, 16), Decimal("-503.2"), Decimal("1024.0"))


def test_reads_the_daily_table_not_the_monthly_one_with_identical_headers() -> None:
    """The monthly cash table has the same column names and dates its
    December total 2015-12-31, a real trading day. The daily figure that day
    is FII +1123.4, DII -257.7; the monthly total is -2360.0 / 6327.6."""
    by_day = {f.day: f for f in parse_cash_pastmonth(_page())}

    assert by_day[date(2015, 12, 31)] == FlowDay(
        date(2015, 12, 31), Decimal("1123.4"), Decimal("-257.7")
    )


def test_the_table_is_found_by_its_exact_id_whatever_precedes_it() -> None:
    """The real page happens to put the daily table before the monthly one,
    so taking the first `cash-table-main-*` would pass on it by accident
    (catalogue C). Here the monthly decoy comes first."""
    decoy = _table(
        "cash-table-main-monthly", CASH_HEADERS, [["2016-01-31", 1, 2, -9.9, 9.9, 3, 4, ""]]
    )
    daily = _table(
        "cash-table-main-pastmonth", CASH_HEADERS, [["2016-01-15", 1, 2, -1.5, 2.5, 3, 4, ""]]
    )

    assert parse_cash_pastmonth(decoy + daily) == [
        FlowDay(date(2016, 1, 15), Decimal("-1.5"), Decimal("2.5"))
    ]


def test_columns_are_found_by_header_name_not_position() -> None:
    reordered = ["DII Net Purchase / Sales", "date", "FII Net Purchase / Sales"]
    page = _table("cash-table-main-pastmonth", reordered, [[7.7, "2016-01-15", -3.3]])

    assert parse_cash_pastmonth(page) == [
        FlowDay(date(2016, 1, 15), Decimal("-3.3"), Decimal("7.7"))
    ]


def test_values_are_exact_decimals_not_binary_floats() -> None:
    (flow,) = parse_cash_pastmonth(
        _table(
            "cash-table-main-pastmonth",
            CASH_HEADERS,
            [["2016-01-15", 0, 0, -1123.8, 0.1, 0, 0, ""]],
        )
    )
    # Decimal(-1123.8) would be -1123.799999999999954525..., and equality
    # is value-based, so compare the string form (catalogue B).
    assert (str(flow.fii_net), str(flow.dii_net)) == ("-1123.8", "0.1")


def test_a_missing_table_is_a_layout_change_not_zero_rows() -> None:
    with pytest.raises(ParseError, match="layout has changed"):
        parse_cash_pastmonth(_table("cash-table-main-monthly", CASH_HEADERS, []))


def test_a_missing_column_is_refused() -> None:
    headers = [h for h in CASH_HEADERS if h != "DII Net Purchase / Sales"]
    with pytest.raises(ParseError, match="lacks columns"):
        parse_cash_pastmonth(_table("cash-table-main-pastmonth", headers, []))


def test_a_day_listed_twice_with_different_values_is_refused() -> None:
    rows = [["2016-01-15", 0, 0, -1.0, 1.0, 0, 0, ""], ["2016-01-15", 0, 0, -2.0, 1.0, 0, 0, ""]]
    with pytest.raises(ParseError, match="twice"):
        parse_cash_pastmonth(_table("cash-table-main-pastmonth", CASH_HEADERS, rows))


def test_a_non_numeric_value_is_refused() -> None:
    rows = [["2016-01-15", 0, 0, "n/a", 1.0, 0, 0, ""]]
    with pytest.raises(ParseError, match="not a number"):
        parse_cash_pastmonth(_table("cash-table-main-pastmonth", CASH_HEADERS, rows))


# ----------------------------------------------------------- page coverage --


def test_the_url_spells_the_month_whatever_the_locale() -> None:
    assert cash_pastmonth_url(date(2016, 1, 5)) == (
        "https://trendlyne.com/macro-data/fii-dii/latest/cash-pastmonth/05-Jan-2016/"
    )


def test_pages_step_back_twenty_eight_days_until_the_start_is_covered() -> None:
    pages = list(page_end_dates(date(2026, 1, 1), date(2026, 3, 31)))

    # Each page is assumed to cover only the 28 days ending on it (measured
    # pages cover 31): 31 Mar covers 4 Mar on, 3 Mar covers 4 Feb on, 3 Feb
    # covers 7 Jan on, and 6 Jan covers 10 Dec on, which reaches the start.
    assert pages == [date(2026, 3, 31), date(2026, 3, 3), date(2026, 2, 3), date(2026, 1, 6)]


def test_a_start_inside_the_first_page_needs_one_page() -> None:
    """The boundary: a page dated 31 Mar is assumed to reach back to 4 Mar
    inclusive, and no further."""
    assert list(page_end_dates(date(2026, 3, 4), date(2026, 3, 31))) == [date(2026, 3, 31)]
    assert list(page_end_dates(date(2026, 3, 3), date(2026, 3, 31))) == [
        date(2026, 3, 31),
        date(2026, 3, 3),
    ]


def test_an_inverted_range_is_refused() -> None:
    with pytest.raises(ValueError, match="after end"):
        list(page_end_dates(date(2026, 3, 2), date(2026, 3, 1)))


class FakeFetcher:
    def __init__(self, pages: dict[str, str]) -> None:
        self._pages = pages
        self.calls: list[tuple[str, bool]] = []

    async def get_bytes(self, url: str, *, cache: bool) -> bytes:
        self.calls.append((url, cache))
        return self._pages[url].encode()


def _one_day_page(day: str, fii: float, dii: float) -> str:
    return _table("cash-table-main-pastmonth", CASH_HEADERS, [[day, 0, 0, fii, dii, 0, 0, ""]])


async def test_fetch_keeps_only_days_inside_the_range() -> None:
    url = cash_pastmonth_url(date(2016, 1, 15))
    fetcher = FakeFetcher({url: _page()})

    flows = await fetch_flow_history(
        fetcher, date(2016, 1, 1), date(2016, 1, 15), today=date(2026, 11, 25)
    )

    assert (flows[0].day, flows[-1].day) == (date(2016, 1, 1), date(2016, 1, 15))
    assert all(date(2016, 1, 1) <= f.day <= date(2016, 1, 15) for f in flows)


async def test_where_two_pages_overlap_the_newer_page_wins() -> None:
    newer, older = date(2026, 3, 31), date(2026, 3, 3)
    fetcher = FakeFetcher(
        {
            cash_pastmonth_url(newer): _one_day_page("2026-03-03", -2.0, 2.0),
            cash_pastmonth_url(older): _one_day_page("2026-03-03", -1.0, 1.0),
        }
    )

    flows = await fetch_flow_history(fetcher, older, newer, today=date(2026, 11, 25))

    assert [call for call, _ in fetcher.calls] == [
        cash_pastmonth_url(newer),
        cash_pastmonth_url(older),
    ]
    assert flows == [FlowDay(date(2026, 3, 3), Decimal("-2.0"), Decimal("2.0"))]


async def test_only_settled_pages_are_cached() -> None:
    """A page whose window ended within the last 7 days may still lack its
    final day, so caching it would freeze an incomplete window. 18 Nov is
    exactly 7 days before 25 Nov and is settled; 19 Nov is not."""
    pages = {
        cash_pastmonth_url(day): _one_day_page(day.isoformat(), 0.0, 0.0)
        for day in (date(2026, 11, 18), date(2026, 11, 19))
    }
    fetcher = FakeFetcher(pages)

    await fetch_flow_history(
        fetcher, date(2026, 11, 18), date(2026, 11, 18), today=date(2026, 11, 25)
    )
    await fetch_flow_history(
        fetcher, date(2026, 11, 19), date(2026, 11, 19), today=date(2026, 11, 25)
    )

    assert [cache for _, cache in fetcher.calls] == [True, False]


# ------------------------------------------------------------------- write --


async def _rows(session: AsyncSession, key: str) -> dict[date, MarketSeriesPoint]:
    stored = await load_series(session, [key], date(2000, 1, 1), date(2100, 1, 1))
    return {row.trade_date: row for row in stored.get(key, [])}


async def test_missing_days_are_inserted_and_marked_trendlyne(db_session: AsyncSession) -> None:
    flows = [FlowDay(date(2016, 1, 15), Decimal("-1123.8"), Decimal("688.8"))]

    summary = await write_flow_history(db_session, flows, clock=CLOCK)

    assert (summary.offered, summary.inserted, summary.overlap_days) == (2, 2, 0)
    fii, dii = await _rows(db_session, FII), await _rows(db_session, DII)
    assert (fii[date(2016, 1, 15)].value, fii[date(2016, 1, 15)].source) == (
        Decimal("-1123.800000"),
        "trendlyne",
    )
    assert (dii[date(2016, 1, 15)].value, dii[date(2016, 1, 15)].source) == (
        Decimal("688.800000"),
        "trendlyne",
    )


async def test_a_day_nse_already_stored_is_never_overwritten(db_session: AsyncSession) -> None:
    """NSE is the authority. Its two-decimal row must survive a re-run over
    the same day, unchanged in value and in source, and the cross-check must
    report the rounding difference rather than hide it."""
    day = date(2026, 10, 15)
    await upsert_points(
        db_session,
        [SeriesPoint(FII, day, Decimal("-5285.37")), SeriesPoint(DII, day, Decimal("3319.39"))],
        source="nse",
        clock=CLOCK,
    )
    flows = [
        FlowDay(day, Decimal("-5285.4"), Decimal("3319.4")),
        FlowDay(date(2026, 10, 16), Decimal("1165.9"), Decimal("-3661.3")),
    ]

    summary = await write_flow_history(db_session, flows, clock=CLOCK)

    assert (summary.offered, summary.inserted, summary.overlap_days) == (4, 2, 1)
    assert summary.max_overlap_diff == Decimal("0.03")
    fii = await _rows(db_session, FII)
    assert (fii[day].value, fii[day].source) == (Decimal("-5285.370000"), "nse")
    assert fii[date(2026, 10, 16)].source == "trendlyne"


async def test_a_rerun_inserts_nothing(db_session: AsyncSession) -> None:
    flows = [FlowDay(date(2016, 1, 15), Decimal("-1123.8"), Decimal("688.8"))]
    await write_flow_history(db_session, flows, clock=CLOCK)

    again = await write_flow_history(db_session, flows, clock=CLOCK)

    assert (again.inserted, again.overlap_days) == (0, 1)
    assert again.max_overlap_diff == Decimal("0")


async def test_more_rows_than_one_statement_holds_are_all_inserted(
    db_session: AsyncSession,
) -> None:
    """1,201 days is 2,402 points, three insert chunks of up to 1,000."""
    start = date(2016, 1, 1)
    flows = [
        FlowDay(date.fromordinal(start.toordinal() + i), Decimal(i), Decimal(-i))
        for i in range(1201)
    ]

    summary = await write_flow_history(db_session, flows, clock=CLOCK)

    assert summary.inserted == 2402
    assert len(await _rows(db_session, FII)) == 1201


async def test_nothing_to_write_is_not_an_error(db_session: AsyncSession) -> None:
    summary = await write_flow_history(db_session, [], clock=CLOCK)
    assert (summary.offered, summary.inserted, summary.max_overlap_diff) == (0, 0, None)


# --------------------------------------------------------- divergence guard --


async def _store_nse(session: AsyncSession, day: date, fii: str, dii: str) -> None:
    await upsert_points(
        session,
        [SeriesPoint(FII, day, Decimal(fii)), SeriesPoint(DII, day, Decimal(dii))],
        source="nse",
        clock=CLOCK,
    )


async def test_a_divergence_over_ten_paise_crore_refuses_the_whole_write(
    db_session: AsyncSession,
) -> None:
    """If the overlap stops agreeing, Trendlyne is no longer republishing
    NSE's series, so the gap rows it offers are suspect too. Nothing is
    written, including the day that was genuinely missing."""
    await _store_nse(db_session, date(2026, 10, 15), "-5285.30", "3319.39")
    flows = [
        FlowDay(date(2026, 10, 15), Decimal("-5285.41"), Decimal("3319.4")),
        FlowDay(date(2026, 10, 16), Decimal("1165.9"), Decimal("-3661.3")),
    ]

    with pytest.raises(FlowDivergence, match=r"up to 0\.110000 Cr"):
        await write_flow_history(db_session, flows, clock=CLOCK)

    assert date(2026, 10, 16) not in await _rows(db_session, FII)


async def test_a_divergence_of_exactly_ten_paise_crore_is_accepted(
    db_session: AsyncSession,
) -> None:
    """The boundary: 0.10 is inside the limit (catalogue A, straddle it)."""
    await _store_nse(db_session, date(2026, 10, 15), "-5285.30", "3319.39")
    flows = [
        FlowDay(date(2026, 10, 15), Decimal("-5285.40"), Decimal("3319.4")),
        FlowDay(date(2026, 10, 16), Decimal("1165.9"), Decimal("-3661.3")),
    ]

    summary = await write_flow_history(db_session, flows, clock=CLOCK)

    assert (summary.max_overlap_diff, summary.inserted) == (Decimal("0.10"), 2)


async def test_the_divergence_reads_dii_as_well_as_fii(db_session: AsyncSession) -> None:
    await _store_nse(db_session, date(2026, 10, 15), "-5285.37", "3300.00")
    flows = [FlowDay(date(2026, 10, 15), Decimal("-5285.4"), Decimal("3319.4"))]

    with pytest.raises(FlowDivergence):
        await write_flow_history(db_session, flows, clock=CLOCK)


# --------------------------------------------------------- weekly gap-fill --


async def test_the_gap_fill_reads_the_last_month_and_fills_only_the_hole(
    db_session: AsyncSession,
) -> None:
    """A Saturday run on 28 Nov: the NSE job stored 26 Nov but missed 27 Nov.
    Two pages cover 30 days back (28 Nov, and 31 Oct, 28 days earlier).
    Only the missed day is inserted; NSE's row is untouched."""
    day = date(2026, 11, 28)
    await _store_nse(db_session, date(2026, 11, 26), "3114.68", "-392.20")
    rows = [
        ["2026-11-26", 0, 0, 3114.7, -392.2, 0, 0, ""],
        ["2026-11-27", 0, 0, 6836.8, -3678.8, 0, 0, ""],
    ]
    fetcher = FakeFetcher(
        {
            cash_pastmonth_url(day): _table("cash-table-main-pastmonth", CASH_HEADERS, rows),
            cash_pastmonth_url(date(2026, 10, 31)): _table(
                "cash-table-main-pastmonth", CASH_HEADERS, []
            ),
        }
    )

    detail = await gap_fill(db_session, fetcher, clock=CLOCK, day=day)

    assert [url for url, _ in fetcher.calls] == [
        cash_pastmonth_url(day),
        cash_pastmonth_url(date(2026, 10, 31)),
    ]
    assert detail == "days=2 inserted_rows=2 overlap_days=1 max_overlap_diff=0.020000"
    fii = await _rows(db_session, FII)
    assert (fii[date(2026, 11, 26)].source, fii[date(2026, 11, 27)].source) == (
        "nse",
        "trendlyne",
    )


async def test_the_gap_fill_skips_when_nothing_is_published(db_session: AsyncSession) -> None:
    day = date(2026, 11, 28)
    empty = _table("cash-table-main-pastmonth", CASH_HEADERS, [])
    fetcher = FakeFetcher(
        {cash_pastmonth_url(day): empty, cash_pastmonth_url(date(2026, 10, 31)): empty}
    )

    with pytest.raises(SkipJob, match="no FII/DII days"):
        await gap_fill(db_session, fetcher, clock=CLOCK, day=day)


def test_the_fixture_is_the_real_page_shape() -> None:
    """Guards the fixture itself: if someone regenerates it from a page that
    lost the table, every parsing test above would fail confusingly."""
    assert re.search(r'<table id="cash-table-main-pastmonth"', _page())
    assert re.search(r'<table id="cash-table-main-monthly"', _page())
