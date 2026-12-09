import io
import json
import zipfile
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
import respx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from paperbull.config import Settings
from paperbull.market_data.calendar.models import CalendarRow
from paperbull.market_data.calendar.sync import parse_holiday_master, upsert_holidays
from paperbull.market_data.candles.ingest import IngestResult
from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.corporate_actions.models import CorporateAction
from paperbull.market_data.corporate_actions.service import CorporateActionsService, LinkReport
from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.jobs import (
    JobDeps,
    backfill_day,
    eod_ingest,
    market_series_backfill_day,
    sync_calendar,
    sync_corporate_actions,
    sync_global_cues,
    sync_instruments,
    sync_market_flows,
    sync_market_series,
)
from paperbull.market_data.nse.http import NotPublished, NseHttp
from paperbull.market_data.nse.urls import (
    EQUITY_LIST_URL,
    FII_DII_URL,
    HOLIDAY_MASTER_URL,
    bhavcopy_url,
    corporate_actions_url,
    delivery_url,
    fo_bhavcopy_legacy_url,
    fo_bhavcopy_url,
    fo_bhavcopy_url_for,
    index_close_url,
)
from paperbull.market_data.series import keys
from paperbull.market_data.series.repository import (
    SeriesPoint,
    latest_points,
    load_series,
    upsert_points,
)
from paperbull.market_data.yf.adapter import YFinanceAdapter
from paperbull.platform.clock import FakeClock
from paperbull.platform.jobs.runner import JobStatus, SkipJob, run_job

from .test_corporate_actions import OLD_ISIN, D, _chain, _nse_record, _stored_link

BACKEND = Path(__file__).resolve().parents[2]
DEMO = BACKEND / "data" / "demo"
FIX = BACKEND / "tests" / "fixtures" / "nse"
FIXTURES = Path(__file__).parent / "fixtures"
DAY = date(2026, 9, 11)


def fo_zip_bytes() -> bytes:
    # IDO is UDiFF's own instrument-type code for index options -- the format
    # `fo_bhavcopy_url` actually serves. `OPTIDX` is the legacy format's code,
    # under different column names parse_fo_pcr never reads.
    header = "TradDt,TckrSymb,FinInstrmTp,OptnTp,OpnIntrst\n"
    body = "2026-09-11,NIFTY,IDO,CE,328505295\n2026-09-11,NIFTY,IDO,PE,330545225\n"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("BhavCopy_NSE_FO_0_0_0_20260911_F_0000.csv", header + body)
    return buffer.getvalue()


class FailOneTickerDownload:
    """Stands in for yfinance.download: raises for one ticker, succeeds for the rest.

    The bar is dated 2026-09-10, not the job's own trading date (2026-09-11),
    because `sync_global_cues` now refuses to write a bar until
    `bar_closed_before` says its close instant has passed -- the `deps`
    fixture's clock sits at 2026-09-11 13:00 UTC, before *any* ticker's
    2026-09-11 close, but after every ticker's 2026-09-10 close.
    """

    def __init__(self, bad_ticker: str) -> None:
        self.bad_ticker = bad_ticker

    def __call__(self, tickers: list[str], **kwargs: object) -> dict[str, list[tuple[str, ...]]]:
        symbol = tickers[0]
        if symbol == self.bad_ticker:
            raise RuntimeError("yfinance boom")
        return {symbol: [("2026-09-10", 100.0, 101.0, 99.0, 100.5, 1000)]}


class MultiBarDownload:
    """Stands in for yfinance.download: the same fixed bar list for every ticker."""

    def __init__(self, bars: list[tuple[str, float, float, float, float, int]]) -> None:
        self.bars = bars

    def __call__(self, tickers: list[str], **kwargs: object) -> dict[str, list[tuple[str, ...]]]:
        return {tickers[0]: self.bars}


def zipped(path: Path) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(path.name, path.read_text())
    return buf.getvalue()


@pytest.fixture
async def deps(tmp_path: Path) -> AsyncIterator[JobDeps]:
    async with (
        NseHttp(tmp_path, min_interval=0.0) as http,
        NseHttp(
            tmp_path / "assets",
            min_interval=0.0,
            headers={"User-Agent": "PaperBull/1.0", "Accept": "*/*"},
        ) as assets,
    ):
        yield JobDeps(
            http=http, clock=FakeClock(datetime(2026, 9, 11, 13, 0, tzinfo=UTC)), assets=assets
        )


@respx.mock
async def test_sync_calendar(db_session: AsyncSession, deps: JobDeps) -> None:
    respx.get(HOLIDAY_MASTER_URL).mock(
        return_value=httpx.Response(200, json=json.loads((FIX / "holiday_master.json").read_text()))
    )
    assert await sync_calendar(db_session, deps, DAY) == "holidays=3"
    assert await db_session.scalar(select(func.count()).select_from(CalendarRow)) == 3


@respx.mock
async def test_sync_calendar_fails_on_an_unparseable_payload(
    db_session: AsyncSession, deps: JobDeps
) -> None:
    """Zero parsed days is a broken payload, not an empty year -- fail, don't succeed.

    `parse_holiday_master` returns [] for anything missing the "CM" key, and the
    NSE holiday master is never empty. `upsert_holidays` no longer deletes the
    year on this input, but reporting `holidays=0` as a success would leave the
    rename invisible on /system/status until someone noticed a trade being
    attempted on a holiday. A payload that parses fine and simply adds nothing
    new still succeeds -- the count is days in the payload, not days inserted.
    """
    await upsert_holidays(
        db_session, parse_holiday_master(json.loads((FIX / "holiday_master.json").read_text()))
    )
    await db_session.flush()

    respx.get(HOLIDAY_MASTER_URL).mock(return_value=httpx.Response(200, json={"RENAMED": []}))

    with pytest.raises(RuntimeError, match="parsed to zero days"):
        await sync_calendar(db_session, deps, DAY)

    # The job failed; it did not quietly empty the calendar.
    assert await db_session.scalar(select(func.count()).select_from(CalendarRow)) == 3


@respx.mock
async def test_sync_calendar_succeeds_when_nothing_is_new(
    db_session: AsyncSession, deps: JobDeps
) -> None:
    """Re-running against the same payload is a success, not a failure."""
    payload = json.loads((FIX / "holiday_master.json").read_text())
    respx.get(HOLIDAY_MASTER_URL).mock(return_value=httpx.Response(200, json=payload))
    assert await sync_calendar(db_session, deps, DAY) == "holidays=3"
    assert await sync_calendar(db_session, deps, DAY) == "holidays=3"
    assert await db_session.scalar(select(func.count()).select_from(CalendarRow)) == 3


@respx.mock
async def test_sync_instruments(db_session: AsyncSession, deps: JobDeps) -> None:
    respx.get(EQUITY_LIST_URL).mock(
        return_value=httpx.Response(200, content=(DEMO / "EQUITY_L.csv").read_bytes())
    )
    detail = await sync_instruments(db_session, deps, DAY)
    assert detail == (
        "created=3 updated=0 symbol_changes=0 removed_from_master=0 unsuspended=0 "
        "skipped_malformed=0 successions=off linked_actions=0 relinked=0 still_unlinked=0"
    )


@respx.mock
async def test_sync_instruments_skips_malformed_rows(
    db_session: AsyncSession, deps: JobDeps
) -> None:
    lines = (DEMO / "EQUITY_L.csv").read_text().splitlines()
    infy_index = next(i for i, line in enumerate(lines) if line.startswith("INFY,"))
    fields = lines[infy_index].split(",")
    lines[infy_index] = ",".join(fields[:3])  # truncated row: drops ISIN NUMBER
    truncated_text = "\n".join(lines) + "\n"
    respx.get(EQUITY_LIST_URL).mock(
        return_value=httpx.Response(200, content=truncated_text.encode())
    )
    detail = await sync_instruments(db_session, deps, DAY)
    assert detail == (
        "created=2 updated=0 symbol_changes=0 removed_from_master=0 unsuspended=0 "
        "skipped_malformed=1 successions=off linked_actions=0 relinked=0 still_unlinked=0"
    )


@respx.mock
async def test_sync_instruments_detects_successions_before_relinking(
    db_session: AsyncSession, deps: JobDeps, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Task 2, S-C: a succession *this* run accepts must be relinkable on *this* run.

    Detection runs before `link_instruments`, never after -- the order the
    plan's Properties pin with "a recorded-call fake".
    """
    respx.get(EQUITY_LIST_URL).mock(
        return_value=httpx.Response(200, content=(DEMO / "EQUITY_L.csv").read_bytes())
    )
    calls: list[str] = []

    async def fake_detect(session: AsyncSession, *, clock: object) -> int:
        calls.append("detect")
        return 0

    async def fake_link(self: CorporateActionsService) -> LinkReport:
        calls.append("link")
        return LinkReport(exact=0, relinked=0, still_unlinked=0)

    monkeypatch.setattr(
        "paperbull.market_data.jobs.get_settings", lambda: Settings(successions_live=True)
    )
    monkeypatch.setattr("paperbull.market_data.jobs.detect_successions", fake_detect)
    monkeypatch.setattr(CorporateActionsService, "link_instruments", fake_link)

    await sync_instruments(db_session, deps, DAY)
    assert calls == ["detect", "link"]


@respx.mock
async def test_sync_instruments_refuses_a_payload_that_parsed_to_nothing(
    db_session: AsyncSession, deps: JobDeps
) -> None:
    """Zero listings is a broken fetch, not an empty exchange -- fail, don't clear.

    `sync_equity_master`'s clear is unconditional, and §4.5's suspended flag
    now rides it, so succeeding on an unrecognised payload would freeze every
    holding in the product: not sellable, no trigger, no queued fill. The
    instrument seeded below is in the master *and* carries a trade, so the
    assertions cannot pass vacuously against an empty table.
    """
    respx.get(EQUITY_LIST_URL).mock(
        return_value=httpx.Response(200, content=(DEMO / "EQUITY_L.csv").read_bytes())
    )
    await sync_instruments(db_session, deps, DAY)
    await db_session.commit()

    respx.get(EQUITY_LIST_URL).mock(
        return_value=httpx.Response(200, content=b"<html>Access Denied</html>\n")
    )
    with pytest.raises(RuntimeError, match="parsed to zero listings"):
        await sync_instruments(db_session, deps, DAY)
    await db_session.rollback()

    rows = list(await db_session.scalars(select(Instrument)))
    assert len(rows) == 3
    assert all(inst.in_equity_master for inst in rows)
    assert not any(inst.is_suspended for inst in rows)


@respx.mock
async def test_sync_corporate_actions_uses_window(db_session: AsyncSession, deps: JobDeps) -> None:
    url = corporate_actions_url(date(2026, 8, 12), date(2026, 12, 10))
    route = respx.get(url).mock(
        return_value=httpx.Response(200, content=(FIX / "corporate_actions.json").read_bytes())
    )
    # `mf=off sme=off`: the ETF and SME feeds wait for `extended_actions_live`
    # (Task 3b); `test_corporate_actions_extended.py` covers them.
    assert await sync_corporate_actions(db_session, deps, DAY) == (
        "actions=5 mf=off sme=off relinked=0"
    )
    assert route.called
    assert await db_session.scalar(select(func.count()).select_from(CorporateAction)) == 5


@respx.mock
async def test_sync_corporate_actions_links_what_it_stored_before_the_08_00_job(
    db_session: AsyncSession, deps: JobDeps, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fix wave W-R2 (the whole-branch review's I-1). A ₹5 dividend arrives
    filed under a superseded predecessor's ISIN, ex 16 Jan, a week after the
    9 Jan switch. The upsert links it exactly to the predecessor, which no
    holder holds. The 07:30 job itself now runs the linker, so pass 2 moves
    it to the successor (which traded on the 15th) in the same transaction:
    the 08:45 sweep no longer depends on the 08:00 `instruments_sync`.
    """
    live = Settings(successions_live=True)
    monkeypatch.setattr("paperbull.market_data.jobs.get_settings", lambda: live)
    monkeypatch.setattr(
        "paperbull.market_data.corporate_actions.service.get_settings", lambda: live
    )
    old, new = await _chain(db_session)
    record = _nse_record(OLD_ISIN, D[16], "Dividend - Rs 5 Per Share")
    respx.get(corporate_actions_url(date(2026, 8, 12), date(2026, 12, 10))).mock(
        return_value=httpx.Response(200, json=[record])
    )

    detail = await sync_corporate_actions(db_session, deps, DAY)

    assert detail == "actions=1 mf=off sme=off relinked=1"
    assert await _stored_link(db_session, OLD_ISIN) == new
    assert old != new


async def test_eod_ingest_skips_non_trading_day(db_session: AsyncSession, deps: JobDeps) -> None:
    with pytest.raises(SkipJob, match="not a trading day"):
        await eod_ingest(db_session, deps, date(2026, 9, 12))


@respx.mock
async def test_eod_ingest_writes_candles_with_delivery(
    db_session: AsyncSession, deps: JobDeps
) -> None:
    respx.get(bhavcopy_url(DAY)).mock(
        return_value=httpx.Response(
            200, content=zipped(DEMO / "BhavCopy_NSE_CM_0_0_0_20260911_F_0000.csv")
        )
    )
    respx.get(delivery_url(DAY)).mock(
        return_value=httpx.Response(
            200, content=(FIX / "sec_bhavdata_full_11092026.csv").read_bytes()
        )
    )
    detail = await eod_ingest(db_session, deps, DAY)
    assert detail == (
        "written=4 rejected=0 flagged=0 new_instruments=4 delivery_rows=4 source=nse_bhavcopy "
        "relinked=0 successions=off"
    )
    assert await db_session.scalar(select(func.count()).select_from(CandleDaily)) == 4


@respx.mock
async def test_eod_ingest_detects_successions_after_ingest_then_links(
    db_session: AsyncSession, deps: JobDeps, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Task 2, S-C/S-E, I-2 fix round: candles first, then detection, then re-linking.

    A switch whose successor's first bar is *today's* can only be seen once
    today's candle exists -- detecting before `ingest_day` would see exactly
    what this morning's `sync_instruments` already saw, undercutting Task 4's
    "the migration runs again after `eod_ingest`" by a full tick. The
    previous version of this test recorded only `detect`/`link` and could
    not see where `ingest_day` fell -- it passed on either side of it
    (catalogue C/D). This one pins all three.
    """
    respx.get(bhavcopy_url(DAY)).mock(
        return_value=httpx.Response(
            200, content=zipped(DEMO / "BhavCopy_NSE_CM_0_0_0_20260911_F_0000.csv")
        )
    )
    respx.get(delivery_url(DAY)).mock(return_value=httpx.Response(404))
    calls: list[str] = []

    async def fake_ingest_day(
        session: AsyncSession,
        clock: object,
        day: date,
        parsed: object,
        delivery: object,
        source: str,
    ) -> IngestResult:
        calls.append("ingest_day")
        return IngestResult(trade_date=day, written=0, rejected=0, flagged=0, new_instruments=0)

    async def fake_detect(session: AsyncSession, *, clock: object) -> int:
        calls.append("detect")
        return 0

    async def fake_link(self: CorporateActionsService) -> LinkReport:
        calls.append("link")
        return LinkReport(exact=0, relinked=0, still_unlinked=0)

    monkeypatch.setattr(
        "paperbull.market_data.jobs.get_settings", lambda: Settings(successions_live=True)
    )
    monkeypatch.setattr("paperbull.market_data.jobs.ingest_day", fake_ingest_day)
    monkeypatch.setattr("paperbull.market_data.jobs.detect_successions", fake_detect)
    monkeypatch.setattr(CorporateActionsService, "link_instruments", fake_link)

    await eod_ingest(db_session, deps, DAY)
    assert calls == ["ingest_day", "detect", "link"]


@respx.mock
async def test_eod_ingest_without_delivery_file(db_session: AsyncSession, deps: JobDeps) -> None:
    respx.get(bhavcopy_url(DAY)).mock(
        return_value=httpx.Response(
            200, content=zipped(DEMO / "BhavCopy_NSE_CM_0_0_0_20260911_F_0000.csv")
        )
    )
    respx.get(delivery_url(DAY)).mock(return_value=httpx.Response(404))
    assert (await eod_ingest(db_session, deps, DAY)).endswith(
        "delivery_rows=0 source=nse_bhavcopy relinked=0 successions=off"
    )


@respx.mock
async def test_eod_ingest_not_published_propagates(db_session: AsyncSession, deps: JobDeps) -> None:
    respx.get(bhavcopy_url(DAY)).mock(return_value=httpx.Response(404))
    with pytest.raises(NotPublished):
        await eod_ingest(db_session, deps, DAY)


@respx.mock
async def test_backfill_day_skips_weekend_and_unpublished(
    db_session: AsyncSession, deps: JobDeps
) -> None:
    with pytest.raises(SkipJob, match="weekend"):
        await backfill_day(db_session, deps, date(2019, 1, 5))
    respx.get(bhavcopy_url(date(2019, 1, 4))).mock(return_value=httpx.Response(404))
    with pytest.raises(SkipJob, match="no bhavcopy published"):
        await backfill_day(db_session, deps, date(2019, 1, 4))


@respx.mock
async def test_backfill_day_ingests_legacy_format(db_session: AsyncSession, deps: JobDeps) -> None:
    day = date(2019, 1, 1)
    respx.get(bhavcopy_url(day)).mock(
        return_value=httpx.Response(200, content=zipped(FIX / "legacy_20190101.csv"))
    )
    respx.get(delivery_url(day)).mock(return_value=httpx.Response(404))
    assert (await backfill_day(db_session, deps, day)).startswith("written=3")


@respx.mock
async def test_delivery_backfill_fills_missing_delivery(
    db_session: AsyncSession, deps: JobDeps
) -> None:
    from paperbull.market_data.jobs import delivery_backfill

    respx.get(bhavcopy_url(DAY)).mock(
        return_value=httpx.Response(
            200, content=zipped(DEMO / "BhavCopy_NSE_CM_0_0_0_20260911_F_0000.csv")
        )
    )
    respx.get(delivery_url(DAY)).mock(return_value=httpx.Response(404))
    await eod_ingest(db_session, deps, DAY)
    respx.get(delivery_url(DAY)).mock(
        return_value=httpx.Response(
            200, content=(FIX / "sec_bhavdata_full_11092026.csv").read_bytes()
        )
    )
    assert await delivery_backfill(db_session, deps, DAY) == "delivery_updated=3"
    row = await db_session.scalar(
        select(CandleDaily)
        .join(Instrument, Instrument.id == CandleDaily.instrument_id)
        .where(Instrument.symbol == "RELIANCE")
    )
    assert row is not None and row.delivery_pct == Decimal("54.50")


async def test_delivery_backfill_fails_retryably_when_nothing_stored_yet(
    db_session: AsyncSession, deps: JobDeps
) -> None:
    # DAY is a trading day with no candles stored yet -- this must be a
    # retryable failure (run_job records it as "failed", which the next
    # Beat tick retries), not a terminal SkipJob, or delivery data for a
    # late-publishing day would be silently lost forever.
    from paperbull.market_data.jobs import delivery_backfill

    with pytest.raises(RuntimeError, match="no candles stored"):
        await delivery_backfill(db_session, deps, DAY)


async def test_delivery_backfill_skips_non_trading_day(
    db_session: AsyncSession, deps: JobDeps
) -> None:
    from paperbull.market_data.jobs import delivery_backfill

    with pytest.raises(SkipJob, match="not a trading day"):
        await delivery_backfill(db_session, deps, date(2026, 9, 12))  # Saturday


def _index_file_for(day: date) -> bytes:
    """The committed 2026-09-11 index close file, with its rows dated `day`."""
    text = (FIXTURES / "ind_close_all_11092026.csv").read_text()
    assert text.count("11-09-2026") == 4
    return text.replace("11-09-2026", day.strftime("%d-%m-%Y")).encode()


@respx.mock
async def test_market_series_job_writes_indices_vix_and_pcr(
    db_session: AsyncSession, deps: JobDeps
) -> None:
    respx.get(index_close_url(date(2026, 9, 11))).mock(
        return_value=httpx.Response(
            200, content=(FIXTURES / "ind_close_all_11092026.csv").read_bytes()
        )
    )
    respx.get(fo_bhavcopy_url(date(2026, 9, 11))).mock(
        return_value=httpx.Response(200, content=fo_zip_bytes())
    )

    detail = await sync_market_series(db_session, deps, date(2026, 9, 11))
    assert "indices=" in detail and "pcr=" in detail

    latest = await latest_points(db_session, [keys.NIFTY_50, keys.INDIA_VIX, keys.PCR_NIFTY])
    assert latest[keys.NIFTY_50].value == Decimal("23358.900000")
    assert latest[keys.INDIA_VIX].value == Decimal("12.290000")
    assert latest[keys.PCR_NIFTY].value == Decimal("1.006200")


@respx.mock
async def test_market_series_job_fetches_legacy_fo_url_for_a_pre_seam_day(
    db_session: AsyncSession, deps: JobDeps
) -> None:
    """A pre-seam day dispatches to the legacy F&O URL, not the UDiFF one.

    Only the legacy route is registered below. `respx`'s default
    `assert_all_mocked=True` means a regression that reverted
    `sync_market_series` to calling `fo_bhavcopy_url` unconditionally would
    raise `AllMockedAssertionError` here -- loudly, not silently matching
    some other registered route -- because the UDiFF URL is never mocked in
    this test.
    """
    day = date(2023, 12, 29)
    # The 2026-09-11 file, re-dated to `day`: a file for another day is
    # refused row by row, and now fails the run (T2-R11).
    respx.get(index_close_url(day)).mock(
        return_value=httpx.Response(200, content=_index_file_for(day))
    )
    legacy_route = respx.get(fo_bhavcopy_legacy_url(day)).mock(
        return_value=httpx.Response(200, content=zipped(FIX / "fo_legacy_20240102.csv"))
    )

    detail = await sync_market_series(db_session, deps, day)
    assert "pcr=" in detail
    assert legacy_route.call_count == 1

    latest = await latest_points(db_session, [keys.PCR_NIFTY])
    assert latest[keys.PCR_NIFTY].value == Decimal("0.923100")


@respx.mock
async def test_market_series_job_fetches_udiff_fo_url_on_the_seam_day(
    db_session: AsyncSession, deps: JobDeps
) -> None:
    """The seam day itself (2024-01-01) dispatches to the UDiFF F&O URL.

    Only the UDiFF route is registered below -- the straddle counterpart of
    `test_market_series_job_fetches_legacy_fo_url_for_a_pre_seam_day`. A
    dispatcher boundary that slipped `day < FO_UDIFF_FROM` to
    `day <= FO_UDIFF_FROM` would request the legacy URL instead, which is
    not mocked here, and `respx` would raise rather than this test passing
    by coincidence.
    """
    day = date(2024, 1, 1)
    # The 2026-09-11 file, re-dated to `day`: a file for another day is
    # refused row by row, and now fails the run (T2-R11).
    respx.get(index_close_url(day)).mock(
        return_value=httpx.Response(200, content=_index_file_for(day))
    )
    udiff_route = respx.get(fo_bhavcopy_url(day)).mock(
        return_value=httpx.Response(200, content=fo_zip_bytes())
    )

    detail = await sync_market_series(db_session, deps, day)
    assert "pcr=" in detail
    assert udiff_route.call_count == 1

    latest = await latest_points(db_session, [keys.PCR_NIFTY])
    assert latest[keys.PCR_NIFTY].value == Decimal("1.006200")


@respx.mock
async def test_market_series_job_fails_retryably_when_a_trading_day_is_not_published(
    db_session: AsyncSession, deps: JobDeps
) -> None:
    """RULING 14: 2026-09-11 is a Friday with no calendar row, so a trading

    day -- an unpublished file there is "not yet", never "never". `SkipJob`
    would be terminal and the evening ticks would be no-ops (measured on
    2026-12-02). A plain exception is what `run_job` records as `failed`.
    """
    respx.get(index_close_url(date(2026, 9, 11))).mock(return_value=httpx.Response(404))
    with pytest.raises(RuntimeError, match="no index close file published for 2026-09-11 yet"):
        await sync_market_series(db_session, deps, date(2026, 9, 11))


@respx.mock
async def test_market_series_job_still_skips_an_unpublished_weekend(
    db_session: AsyncSession, deps: JobDeps
) -> None:
    respx.get(index_close_url(date(2026, 9, 12))).mock(return_value=httpx.Response(404))
    with pytest.raises(SkipJob, match="no index close file for 2026-09-12"):
        await sync_market_series(db_session, deps, date(2026, 9, 12))  # Saturday


@respx.mock
async def test_market_series_job_still_skips_an_unpublished_weekday_holiday(
    db_session: AsyncSession, deps: JobDeps
) -> None:
    """A weekday the calendar marks closed: only the `market_calendar` row can

    tell it from a trading Friday, so a gate reduced to `weekday() < 5`
    fails this test, where the Saturday case above would still pass.
    """
    holiday = date(2026, 9, 11)  # a Friday, made a holiday by the row below
    db_session.add(CalendarRow(day=holiday, is_trading=False, session_note="test holiday"))
    await db_session.commit()
    respx.get(index_close_url(holiday)).mock(return_value=httpx.Response(404))
    with pytest.raises(SkipJob, match="no index close file for 2026-09-11"):
        await sync_market_series(db_session, deps, holiday)


@respx.mock
async def test_a_morning_market_series_run_does_not_claim_the_day_from_the_evening_one(
    db_session: AsyncSession, db_sessionmaker: async_sessionmaker[AsyncSession], deps: JobDeps
) -> None:
    """H1, end to end through `run_job`: the 09:10 wake-up run finds no file

    and records `failed`; the 19:00 run then claims the same trading date
    again, fetches the published file and stores the day's levels. Under
    the old `SkipJob` the second run returned `ran=False` and nothing was
    ever stored for the day.
    """
    day = date(2026, 9, 11)
    clock = FakeClock(datetime(2026, 9, 11, 3, 40, tzinfo=UTC))  # 09:10 IST
    route = respx.get(index_close_url(day))
    route.mock(return_value=httpx.Response(404))
    respx.get(fo_bhavcopy_url(day)).mock(return_value=httpx.Response(200, content=fo_zip_bytes()))

    morning = await run_job(
        db_sessionmaker,
        clock,
        "market_series_sync",
        day,
        lambda session: sync_market_series(session, deps, day),
    )
    assert morning.status is JobStatus.FAILED
    assert (await load_series(db_session, [keys.NIFTY_50], day, day)).get(keys.NIFTY_50, []) == []

    route.mock(
        return_value=httpx.Response(
            200, content=(FIXTURES / "ind_close_all_11092026.csv").read_bytes()
        )
    )
    clock.set(datetime(2026, 9, 11, 13, 30, tzinfo=UTC))  # 19:00 IST
    evening = await run_job(
        db_sessionmaker,
        clock,
        "market_series_sync",
        day,
        lambda session: sync_market_series(session, deps, day),
    )

    assert evening.ran is True, "a morning miss must not claim the day"
    assert evening.status is JobStatus.SUCCEEDED
    assert evening.attempts == 2
    stored = await load_series(db_session, [keys.NIFTY_50, keys.INDIA_VIX], day, day)
    assert [p.value for p in stored[keys.NIFTY_50]] == [Decimal("23358.900000")]
    assert [p.value for p in stored[keys.INDIA_VIX]] == [Decimal("12.290000")]


@respx.mock
async def test_market_series_backfill_day_skips_weekend_without_an_http_call(
    db_session: AsyncSession, deps: JobDeps
) -> None:
    # No route registered at all -- `assert_all_mocked` (on by default) means
    # any attempted request raises immediately, which `pytest.raises(SkipJob)`
    # would not catch. The guard must fire before any HTTP call is made, not
    # merely end up SKIPPED after a 404 -- those are different properties.
    with pytest.raises(SkipJob, match="weekend"):
        await market_series_backfill_day(db_session, deps, date(2026, 9, 12))  # Saturday


@respx.mock
async def test_market_series_backfill_day_still_pays_one_404_for_a_weekday_holiday(
    db_session: AsyncSession, deps: JobDeps
) -> None:
    # A weekday the calendar would call a holiday is indistinguishable from a
    # not-yet-published trading day without the calendar, which a ten-year
    # backfill cannot assume is seeded that far back. So, like `backfill_day`,
    # the wrapper does not special-case it: one HTTP request, turned into
    # SKIPPED by `sync_market_series`'s own `NotPublished` handling.
    route = respx.get(index_close_url(date(2026, 9, 11))).mock(return_value=httpx.Response(404))
    with pytest.raises(SkipJob):
        await market_series_backfill_day(db_session, deps, date(2026, 9, 11))  # Friday
    assert route.call_count == 1


@respx.mock
async def test_market_series_backfill_day_delegates_to_sync_market_series_on_a_weekday(
    db_session: AsyncSession, deps: JobDeps
) -> None:
    respx.get(index_close_url(date(2026, 9, 11))).mock(
        return_value=httpx.Response(
            200, content=(FIXTURES / "ind_close_all_11092026.csv").read_bytes()
        )
    )
    respx.get(fo_bhavcopy_url(date(2026, 9, 11))).mock(return_value=httpx.Response(404))

    detail = await market_series_backfill_day(db_session, deps, date(2026, 9, 11))
    assert "indices=" in detail
    latest = await latest_points(db_session, [keys.NIFTY_50])
    assert latest[keys.NIFTY_50].value == Decimal("23358.900000")


@respx.mock
async def test_a_flows_payload_older_than_a_trading_day_writes_it_and_fails_retryably(
    db_session: AsyncSession, deps: JobDeps
) -> None:
    """RULING 14 for flows: the fixture is posted for Friday 2026-09-18. Run

    for Monday 2026-09-21 (a trading day), it is yesterday's post -- the
    09:10 wake-up shape measured on 2026-12-02. The rows are real and are
    kept, but the run must not succeed, or the 19:45 tick is a no-op and
    Monday's own flows are never fetched.
    """
    respx.get(FII_DII_URL).mock(
        return_value=httpx.Response(
            200, json=json.loads((FIXTURES / "fiidii_20260918.json").read_text())
        )
    )
    with pytest.raises(RuntimeError, match="fii/dii for 2026-09-21 not posted yet"):
        await sync_market_flows(db_session, deps, date(2026, 9, 21))
    latest = await latest_points(db_session, [keys.FII_NET])
    assert latest[keys.FII_NET].trade_date == date(2026, 9, 18)
    assert latest[keys.FII_NET].value == Decimal("-1468.580000")


@respx.mock
async def test_a_flows_payload_for_the_day_itself_succeeds(
    db_session: AsyncSession, deps: JobDeps
) -> None:
    """The straddle partner of the test above: the same payload run for its

    own trading date (Friday 2026-09-18) succeeds, so the staleness check
    is `as_of < day`, not `<=`.
    """
    respx.get(FII_DII_URL).mock(
        return_value=httpx.Response(
            200, json=json.loads((FIXTURES / "fiidii_20260918.json").read_text())
        )
    )
    detail = await sync_market_flows(db_session, deps, date(2026, 9, 18))
    assert detail == "dii=1019.69 fii=-1468.58 as_of=2026-09-18"


@respx.mock
async def test_a_flows_payload_older_than_a_weekday_holiday_still_succeeds(
    db_session: AsyncSession, deps: JobDeps
) -> None:
    """On a holiday no post is coming, so the latest one is the answer. A

    weekday holiday (calendar row) rather than a Saturday, so a gate reduced
    to `weekday() < 5` fails here.
    """
    holiday = date(2026, 9, 21)  # a Monday, made a holiday by the row below
    db_session.add(CalendarRow(day=holiday, is_trading=False, session_note="test holiday"))
    await db_session.commit()
    respx.get(FII_DII_URL).mock(
        return_value=httpx.Response(
            200, json=json.loads((FIXTURES / "fiidii_20260918.json").read_text())
        )
    )
    detail = await sync_market_flows(db_session, deps, holiday)
    assert detail.endswith("as_of=2026-09-18")


@respx.mock
async def test_flows_job_uses_the_payloads_own_date(
    db_session: AsyncSession, deps: JobDeps
) -> None:
    respx.get(FII_DII_URL).mock(
        return_value=httpx.Response(
            200, json=json.loads((FIXTURES / "fiidii_20260918.json").read_text())
        )
    )
    detail = await sync_market_flows(db_session, deps, date(2026, 9, 19))
    assert "fii=-1468.58" in detail
    latest = await latest_points(db_session, [keys.FII_NET])
    assert latest[keys.FII_NET].trade_date == date(2026, 9, 18)  # not the job's trading date


async def test_global_cues_job_is_a_no_op_without_yfinance(
    db_session: AsyncSession, deps: JobDeps
) -> None:
    detail = await sync_global_cues(db_session, deps, date(2026, 9, 11))
    assert detail == "skipped=yfinance unavailable"


async def test_global_cues_job_reports_partial_success_when_one_ticker_fails(
    db_session: AsyncSession, deps: JobDeps
) -> None:
    # The binding decision for this job is that no single ticker can sink the
    # whole run -- a network hiccup on one of five must still write the other
    # four and report an honest partial count, not raise.
    bad_ticker = "BZ=F"  # maps to keys.BRENT
    yahoo = YFinanceAdapter(download=FailOneTickerDownload(bad_ticker), clock=deps.clock)
    deps_with_yahoo = JobDeps(http=deps.http, clock=deps.clock, assets=deps.assets, yahoo=yahoo)

    detail = await sync_global_cues(db_session, deps_with_yahoo, date(2026, 9, 11))
    assert detail == "cues=4/5 rows=4"

    latest = await latest_points(db_session, list(keys.GLOBAL_TICKERS.values()))
    assert len(latest) == 4
    assert keys.BRENT not in latest  # BZ=F is the failing ticker


async def test_global_cues_job_never_writes_a_bar_still_in_progress(
    db_session: AsyncSession, deps: JobDeps
) -> None:
    """Pre-flight 3's defect: the old job took `candles[-1]` unconditionally,
    so a bar dated the job's own trading date -- not yet closed under the
    `deps` clock (2026-09-11 13:00 UTC) -- used to be stored as if settled.
    Only the earlier, closed bar may be written."""
    download = MultiBarDownload(
        [
            ("2026-09-10", 100.0, 101.0, 99.0, 100.5, 1000),  # closed by 2026-09-11 13:00 UTC
            ("2026-09-11", 999.0, 999.0, 999.0, 999.0, 1000),  # still in progress
        ]
    )
    yahoo = YFinanceAdapter(download=download, clock=deps.clock)
    deps_with_yahoo = JobDeps(http=deps.http, clock=deps.clock, assets=deps.assets, yahoo=yahoo)

    detail = await sync_global_cues(db_session, deps_with_yahoo, date(2026, 9, 11))
    assert detail == "cues=5/5 rows=5"

    latest = await latest_points(db_session, list(keys.GLOBAL_TICKERS.values()))
    for key in keys.GLOBAL_TICKERS.values():
        assert latest[key].trade_date == date(2026, 9, 10)
        assert latest[key].value == Decimal("100.500000")  # never the 999.00 in-progress bar


async def test_global_cues_job_corrects_a_partial_snapshot_a_past_run_stored(
    db_session: AsyncSession, deps: JobDeps
) -> None:
    """A night that stored a bar before it closed (the pre-fix behaviour)
    must be corrected the next time this job's 7-day window reaches that
    date again -- `upsert_points` is what lets the settled value win.

    The window carries **two** closed bars, an older one (the stale day
    being corrected) and a more recent one -- the discriminating shape
    against the pre-fix job, which took only `candles[-1]` (the most
    recent) and so could write tonight's bar but never reach back and
    correct an older, already-stored partial snapshot.
    """
    stale_day = date(2026, 9, 4)
    await upsert_points(
        db_session,
        [SeriesPoint(keys.SP500, stale_day, Decimal("1.00"))],
        source="yfinance",
        clock=deps.clock,
    )
    download = MultiBarDownload(
        [
            ("2026-09-04", 100.0, 101.0, 99.0, 100.5, 1000),  # the corrected, settled value
            ("2026-09-10", 200.0, 201.0, 199.0, 200.5, 1000),  # today's closed bar
        ]
    )
    yahoo = YFinanceAdapter(download=download, clock=deps.clock)
    deps_with_yahoo = JobDeps(http=deps.http, clock=deps.clock, assets=deps.assets, yahoo=yahoo)

    await sync_global_cues(db_session, deps_with_yahoo, date(2026, 9, 11))

    stored = await load_series(db_session, [keys.SP500], stale_day, stale_day)
    assert stored[keys.SP500][0].value == Decimal("100.500000")


def published_with(index: str, close: str) -> bytes:
    """The real index-close fixture with one index's published close replaced.

    Derived from the committed `ind_close_all_11092026.csv` rather than
    hand-written, so the header, the column order and the other six indices
    stay exactly what NSE publishes -- the two assertions are what stop the
    substitution from silently becoming a no-op (and the test from passing
    vacuously) if that fixture is ever re-cut.
    """
    lines = (FIXTURES / "ind_close_all_11092026.csv").read_text().splitlines()
    header = lines[0].split(",")
    assert header[5] == "Closing Index Value", header
    replaced = 0
    for position, line in enumerate(lines):
        fields = line.split(",")
        if fields[0] == index:
            fields[5] = close
            lines[position] = ",".join(fields)
            replaced += 1
    assert replaced == 1, f"{index} appears {replaced} times in the fixture"
    return ("\n".join(lines) + "\n").encode()


@respx.mock
async def test_a_non_positive_published_index_level_is_refused_at_the_door(
    db_session: AsyncSession, deps: JobDeps
) -> None:
    """The follow-up review's F1, at ingest.

    `parse_index_close` accepts any syntactically valid `Decimal`, and this
    job applied no validation at all, so a published `0.000000` was stored
    and served (`close=0.0000, indexed=0.0000` over HTTP). No index NSE
    publishes can be zero or below, so the row is refused here and counted
    on the job line rather than written -- §3.5's discipline of rejecting
    bad data at the door, which protects the Market Mood tile as well as
    the benchmark chart.

    The *other* six tracked indices in the same file must still be written:
    one unusable row is not a reason to lose the day.
    """
    respx.get(index_close_url(DAY)).mock(
        return_value=httpx.Response(200, content=published_with("Nifty 50", "0.000000"))
    )
    respx.get(fo_bhavcopy_url(DAY)).mock(return_value=httpx.Response(200, content=fo_zip_bytes()))

    detail = await sync_market_series(db_session, deps, DAY)

    assert "rejected=1" in detail
    latest = await latest_points(db_session, [keys.NIFTY_50, keys.NIFTY_BANK, keys.INDIA_VIX])
    assert keys.NIFTY_50 not in latest
    assert latest[keys.NIFTY_BANK].value == Decimal("50402.750000")
    assert latest[keys.INDIA_VIX].value == Decimal("12.290000")


@respx.mock
async def test_a_negative_published_index_level_never_overwrites_a_stored_one(
    db_session: AsyncSession, deps: JobDeps
) -> None:
    """And the ingest guard's own reason for existing, which no read-side

    guard can supply. `upsert_points` overwrites on `(series_key,
    trade_date)` and has no notion of a good row it should not replace, so
    without this check a re-run over a corrupt body -- the
    `market-series-retry-2130` tick on a day the 19:00 fetch was not served
    from the on-disk cache, a backfill, a fresh container -- would *replace*
    the correct level already stored with a negative one. Spec §3.5: good
    data is never overwritten by failed data.
    """
    await upsert_points(
        db_session,
        [SeriesPoint(keys.NIFTY_50, DAY, Decimal("23358.900000"))],
        source="nse",
        clock=deps.clock,
    )
    respx.get(index_close_url(DAY)).mock(
        return_value=httpx.Response(200, content=published_with("Nifty 50", "-23358.900000"))
    )
    respx.get(fo_bhavcopy_url(DAY)).mock(return_value=httpx.Response(404))

    detail = await sync_market_series(db_session, deps, DAY)

    assert "rejected=1" in detail
    assert (await latest_points(db_session, [keys.NIFTY_50]))[keys.NIFTY_50].value == Decimal(
        "23358.900000"
    )


@respx.mock
async def test_a_market_flow_is_stored_with_the_sign_nse_published(
    db_session: AsyncSession, deps: JobDeps
) -> None:
    """The counterweight to the guard above, and the reason it is scoped to

    index levels rather than applied to `points`. `market_series` holds FII
    and DII net flows in the same column as index levels, and a net *outflow*
    is negative -- it is negative on the committed fixture. A positivity
    check written for the table rather than for index levels would silently
    drop every selling day in the market-flows series.
    """
    respx.get(FII_DII_URL).mock(
        return_value=httpx.Response(
            200, json=json.loads((FIXTURES / "fiidii_20260918.json").read_text())
        )
    )
    await sync_market_flows(db_session, deps, date(2026, 9, 19))

    latest = await latest_points(db_session, [keys.FII_NET, keys.DII_NET])
    assert latest[keys.FII_NET].value == Decimal("-1468.580000")
    assert latest[keys.FII_NET].value < 0
    assert latest[keys.DII_NET].value > 0  # the same payload's buying side


@respx.mock
async def test_market_series_job_writes_indices_when_pcr_is_not_yet_published(
    db_session: AsyncSession, deps: JobDeps
) -> None:
    # Decision: a missing F&O bhavcopy is a gap, not a job failure -- the
    # index/VIX rows (already published) must still be written. The detail
    # says "not_published" rather than the old "unavailable", distinguishing
    # a quiet holiday from the defect the next test covers.
    respx.get(index_close_url(date(2026, 9, 11))).mock(
        return_value=httpx.Response(
            200, content=(FIXTURES / "ind_close_all_11092026.csv").read_bytes()
        )
    )
    respx.get(fo_bhavcopy_url(date(2026, 9, 11))).mock(return_value=httpx.Response(404))

    detail = await sync_market_series(db_session, deps, date(2026, 9, 11))
    assert "pcr=not_published" in detail

    latest = await latest_points(db_session, [keys.NIFTY_50, keys.INDIA_VIX, keys.PCR_NIFTY])
    assert latest[keys.NIFTY_50].value == Decimal("23358.900000")
    assert latest[keys.INDIA_VIX].value == Decimal("12.290000")
    assert keys.PCR_NIFTY not in latest


@respx.mock
async def test_market_series_job_distinguishes_a_published_file_with_no_pcr_from_a_holiday(
    db_session: AsyncSession, deps: JobDeps
) -> None:
    # This is the regression `parse_fo_pcr` has already had once: NSE
    # published an F&O bhavcopy (200, a real body) but the parser's filter
    # matched none of it, so `pcr` came out `None` for a reason that has
    # nothing to do with a holiday. That must read differently on the job
    # line from the 404 case above -- "no_pcr_in_file", not "not_published"
    # -- so the next time this happens it is visible in job_runs instead of
    # silently indistinguishable from an unpublished file for two months.
    respx.get(index_close_url(date(2026, 9, 11))).mock(
        return_value=httpx.Response(
            200, content=(FIXTURES / "ind_close_all_11092026.csv").read_bytes()
        )
    )
    no_nifty_rows = (
        "TradDt,TckrSymb,FinInstrmTp,OptnTp,OpnIntrst\n2026-09-11,BANKNIFTY,IDO,CE,1000\n"
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("BhavCopy_NSE_FO_0_0_0_20260911_F_0000.csv", no_nifty_rows)
    respx.get(fo_bhavcopy_url(date(2026, 9, 11))).mock(
        return_value=httpx.Response(200, content=buffer.getvalue())
    )

    detail = await sync_market_series(db_session, deps, date(2026, 9, 11))
    assert "pcr=no_pcr_in_file" in detail
    assert "pcr=not_published" not in detail

    latest = await latest_points(db_session, [keys.NIFTY_50, keys.PCR_NIFTY])
    assert latest[keys.NIFTY_50].value == Decimal("23358.900000")
    assert keys.PCR_NIFTY not in latest


@respx.mock
async def test_succession_detection_stays_off_until_the_setting_turns_it_on(
    db_session: AsyncSession, deps: JobDeps, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The nightly jobs must not write `instrument_successions` (or, through
    it, re-point corporate actions) before the milestone's reviewed write
    turns `successions_live` on."""
    respx.get(EQUITY_LIST_URL).mock(
        return_value=httpx.Response(200, content=(DEMO / "EQUITY_L.csv").read_bytes())
    )
    calls: list[str] = []

    async def fake_detect(session: AsyncSession, *, clock: object) -> int:
        calls.append("detect")
        return 0

    monkeypatch.setattr(
        "paperbull.market_data.jobs.get_settings", lambda: Settings(successions_live=False)
    )
    monkeypatch.setattr("paperbull.market_data.jobs.detect_successions", fake_detect)

    detail = await sync_instruments(db_session, deps, DAY)

    assert calls == []
    assert "successions=off" in detail


def test_succession_detection_defaults_to_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """The default itself is the guard: a fresh deployment, or a worker that
    reloads Task 2's wiring, must not start writing successions by accident."""
    monkeypatch.delenv("PAPERBULL_SUCCESSIONS_LIVE", raising=False)
    assert Settings(_env_file=None).successions_live is False


@respx.mock
async def test_backfill_day_never_detects_successions(
    db_session: AsyncSession, deps: JobDeps, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review R-4 (T2-R2). A ten-year backfill replays history day by day;
    detecting successions on each replayed day would store chains against a
    half-built price history. Detection belongs to the live jobs only, even
    with `successions_live` on."""
    day = date(2019, 1, 1)
    respx.get(bhavcopy_url(day)).mock(
        return_value=httpx.Response(200, content=zipped(FIX / "legacy_20190101.csv"))
    )
    respx.get(delivery_url(day)).mock(return_value=httpx.Response(404))
    calls: list[str] = []

    async def fake_detect(session: AsyncSession, *, clock: object) -> int:
        calls.append("detect")
        return 0

    monkeypatch.setattr(
        "paperbull.market_data.jobs.get_settings", lambda: Settings(successions_live=True)
    )
    monkeypatch.setattr("paperbull.market_data.jobs.detect_successions", fake_detect)

    await backfill_day(db_session, deps, day)
    assert calls == []


@respx.mock
async def test_a_month_first_index_file_is_stored_under_its_own_day(
    db_session: AsyncSession, deps: JobDeps
) -> None:
    """NSE's real 2023-04-10 file writes `Index Date` as `04-10-2023`, month
    first. Read day-first it is 4 October 2023, a different trading day, so
    the row was stored there (and 04-06/04-11 landed on a Sunday and a
    Saturday, which the mood history then scored as sessions). The file is
    one day's file: its rows are that day's, whatever the date layout."""
    day = date(2023, 4, 10)
    respx.get(index_close_url(day)).mock(
        return_value=httpx.Response(
            200, content=(FIXTURES / "ind_close_all_10042023_month_first.csv").read_bytes()
        )
    )
    respx.get(fo_bhavcopy_url_for(day)).mock(return_value=httpx.Response(404))

    await sync_market_series(db_session, deps, day)

    on_day = await load_series(db_session, [keys.NIFTY_50, keys.INDIA_VIX], day, day)
    assert on_day[keys.NIFTY_50][0].value == Decimal("17624.050000")
    # VIX is the mood's only weighted input (review M5).
    assert on_day[keys.INDIA_VIX][0].value == Decimal("12.270000")
    october = date(2023, 10, 4)
    assert await load_series(db_session, [keys.NIFTY_50, keys.INDIA_VIX], october, october) == {}


@respx.mock
async def test_an_index_row_dated_for_another_day_is_refused(
    db_session: AsyncSession, deps: JobDeps
) -> None:
    """A row that is neither the file's day nor its day/month swap is not
    stored under any date. Here every tracked row is such a row, so the run
    fails retryably rather than recording the day as done (review M3,
    T2-R11), and nothing is written under either date."""
    day = date(2026, 9, 11)
    text = (FIXTURES / "ind_close_all_11092026.csv").read_text().replace("11-09-2026", "12-09-2026")
    respx.get(index_close_url(day)).mock(return_value=httpx.Response(200, content=text.encode()))
    respx.get(fo_bhavcopy_url_for(day)).mock(
        return_value=httpx.Response(200, content=fo_zip_bytes())
    )

    with pytest.raises(
        RuntimeError, match=r"every tracked index row in the 2026-09-11 .* refused \(rejected=4\)"
    ):
        await sync_market_series(db_session, deps, day)

    for stored_day in (day, date(2026, 9, 12)):
        assert (
            await load_series(
                db_session, [keys.NIFTY_50, keys.INDIA_VIX, keys.PCR_NIFTY], stored_day, stored_day
            )
            == {}
        )


@respx.mock
async def test_an_index_file_whose_every_level_is_non_positive_fails_retryably(
    db_session: AsyncSession, deps: JobDeps
) -> None:
    """The same rule for the other refusal: a file whose every tracked level
    is refused never records success (T2-R11), and a level stored by an
    earlier run is left exactly as it was."""
    await upsert_points(
        db_session,
        [SeriesPoint(keys.NIFTY_50, DAY, Decimal("23358.900000"))],
        source="nse",
        clock=deps.clock,
    )
    text = (FIXTURES / "ind_close_all_11092026.csv").read_text()
    lines = text.splitlines()
    zeroed = [lines[0]]
    for line in lines[1:]:
        fields = line.split(",")
        if len(fields) > 5:
            fields[5] = "0.000000"
        zeroed.append(",".join(fields))
    respx.get(index_close_url(DAY)).mock(
        return_value=httpx.Response(200, content=("\n".join(zeroed) + "\n").encode())
    )
    respx.get(fo_bhavcopy_url(DAY)).mock(return_value=httpx.Response(200, content=fo_zip_bytes()))

    with pytest.raises(RuntimeError, match=r"every tracked index row .* refused"):
        await sync_market_series(db_session, deps, DAY)

    latest = await latest_points(db_session, [keys.NIFTY_50, keys.PCR_NIFTY])
    assert latest[keys.NIFTY_50].value == Decimal("23358.900000")
    assert keys.PCR_NIFTY not in latest
