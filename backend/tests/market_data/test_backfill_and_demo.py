import io
import zipfile
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime
from pathlib import Path

import httpx
import pytest
import respx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from paperbull.market_data.backfill import BackfillSummary, JobCounts, run_backfill
from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.corporate_actions.models import CorporateAction
from paperbull.market_data.demo_seed import seed_demo
from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.nse.http import NseHttp
from paperbull.market_data.nse.urls import (
    EQUITY_LIST_URL,
    bhavcopy_url,
    corporate_actions_url,
    delivery_url,
    fo_bhavcopy_url,
    index_close_url,
)
from paperbull.market_data.series.models import MarketSeriesPoint
from paperbull.platform.clock import FakeClock
from paperbull.platform.db import make_engine, make_sessionmaker
from paperbull.platform.jobs.runner import JobStatus
from tests.conftest import PgUrls

BACKEND = Path(__file__).resolve().parents[2]
DEMO = BACKEND / "data" / "demo"
FIX = Path(__file__).resolve().parents[1] / "fixtures" / "nse"
SERIES_FIX = Path(__file__).resolve().parent / "fixtures"
CLOCK = FakeClock(datetime(2026, 9, 15, 13, 0, tzinfo=UTC))
NEUTRAL_HEADERS = {"User-Agent": "PaperBull/1.0", "Accept": "*/*"}


@pytest.fixture
async def sm(
    pg_urls: PgUrls, db_session: AsyncSession
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = make_engine(pg_urls.async_url)
    yield make_sessionmaker(engine)
    await engine.dispose()


def legacy_zip() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("cm01JAN2019bhav.csv", (FIX / "legacy_20190101.csv").read_text())
    return buf.getvalue()


@respx.mock
async def test_backfill_counts_and_is_resumable(
    sm: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    respx.get(bhavcopy_url(date(2019, 1, 1))).mock(
        return_value=httpx.Response(200, content=legacy_zip())
    )
    for day in (2, 3, 4):
        respx.get(bhavcopy_url(date(2019, 1, day))).mock(return_value=httpx.Response(404))
    respx.get(delivery_url(date(2019, 1, 1))).mock(return_value=httpx.Response(404))
    # This test is about bhavcopy counts and resumability, not the index
    # series, so every day's index close file is simply unpublished -- one
    # catch-all route, matched regardless of the date in the filename.
    respx.get(url__regex=r".*ind_close_all.*").mock(return_value=httpx.Response(404))

    async with (
        NseHttp(tmp_path, min_interval=0.0) as http,
        NseHttp(tmp_path / "assets", min_interval=0.0, headers=NEUTRAL_HEADERS) as assets,
    ):
        first = await run_backfill(
            sm,
            CLOCK,
            http,
            date(2019, 1, 1),
            date(2019, 1, 6),
            include_reference_data=False,
            assets=assets,
        )
        again = await run_backfill(
            sm,
            CLOCK,
            http,
            date(2019, 1, 1),
            date(2019, 1, 6),
            include_reference_data=False,
            assets=assets,
        )

    assert first == BackfillSummary(
        bhavcopy=JobCounts(succeeded=1, skipped=5, failed=0, already_done=0),
        market_series=JobCounts(succeeded=0, skipped=6, failed=0, already_done=0),
    )
    assert again == BackfillSummary(
        bhavcopy=JobCounts(succeeded=0, skipped=0, failed=0, already_done=6),
        market_series=JobCounts(succeeded=0, skipped=0, failed=0, already_done=6),
    )
    async with sm() as s:
        assert await s.scalar(select(func.count()).select_from(CandleDaily)) == 3


@respx.mock
async def test_backfill_runs_market_series_alongside_bhavcopy_for_a_trading_day(
    sm: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    day = date(2026, 9, 11)  # Friday; matches the committed ind_close_all fixture
    respx.get(bhavcopy_url(day)).mock(return_value=httpx.Response(404))
    respx.get(index_close_url(day)).mock(
        return_value=httpx.Response(
            200, content=(SERIES_FIX / "ind_close_all_11092026.csv").read_bytes()
        )
    )
    respx.get(fo_bhavcopy_url(day)).mock(return_value=httpx.Response(404))

    async with (
        NseHttp(tmp_path, min_interval=0.0) as http,
        NseHttp(tmp_path / "assets", min_interval=0.0, headers=NEUTRAL_HEADERS) as assets,
    ):
        summary = await run_backfill(
            sm, CLOCK, http, day, day, include_reference_data=False, assets=assets
        )

    # bhavcopy and market_series are counted separately: the day's bhavcopy
    # is unpublished (skipped) while its index close file succeeds. A merged
    # count would report "1 skipped, 1 succeeded" with no way to tell which
    # ingest did which.
    assert summary == BackfillSummary(
        bhavcopy=JobCounts(succeeded=0, skipped=1, failed=0, already_done=0),
        market_series=JobCounts(succeeded=1, skipped=0, failed=0, already_done=0),
    )
    async with sm() as s:
        written = await s.scalar(
            select(func.count())
            .select_from(MarketSeriesPoint)
            .where(MarketSeriesPoint.trade_date == day)
        )
    assert written and written > 0


@respx.mock
async def test_backfill_already_done_day_is_claimed_without_http_for_either_job(
    sm: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    day = date(2026, 9, 11)
    bhav_route = respx.get(bhavcopy_url(day)).mock(return_value=httpx.Response(404))
    series_route = respx.get(index_close_url(day)).mock(
        return_value=httpx.Response(
            200, content=(SERIES_FIX / "ind_close_all_11092026.csv").read_bytes()
        )
    )
    fo_route = respx.get(fo_bhavcopy_url(day)).mock(return_value=httpx.Response(404))

    async with (
        NseHttp(tmp_path, min_interval=0.0) as http,
        NseHttp(tmp_path / "assets", min_interval=0.0, headers=NEUTRAL_HEADERS) as assets,
    ):
        await run_backfill(sm, CLOCK, http, day, day, include_reference_data=False, assets=assets)
        again = await run_backfill(
            sm, CLOCK, http, day, day, include_reference_data=False, assets=assets
        )

    assert again == BackfillSummary(
        bhavcopy=JobCounts(succeeded=0, skipped=0, failed=0, already_done=1),
        market_series=JobCounts(succeeded=0, skipped=0, failed=0, already_done=1),
    )
    # The second run's `run_job` claims the already-terminal (job_name,
    # trading_date) row and returns before calling either job function --
    # one DB query, no HTTP, for each job key.
    assert bhav_route.call_count == 1
    assert series_route.call_count == 1
    assert fo_route.call_count == 1


@respx.mock
async def test_backfill_weekend_skips_both_jobs_without_any_http_call(
    sm: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    saturday = date(2026, 9, 12)
    bhav_route = respx.get(bhavcopy_url(saturday)).mock(return_value=httpx.Response(404))
    series_route = respx.get(index_close_url(saturday)).mock(return_value=httpx.Response(404))

    async with (
        NseHttp(tmp_path, min_interval=0.0) as http,
        NseHttp(tmp_path / "assets", min_interval=0.0, headers=NEUTRAL_HEADERS) as assets,
    ):
        summary = await run_backfill(
            sm, CLOCK, http, saturday, saturday, include_reference_data=False, assets=assets
        )

    # Both jobs now recognise a weekend before touching the network:
    # `backfill_day` always has, and `market_series_backfill_day` carries the
    # same `day.weekday() >= 5` guard `backfill_day` uses rather than
    # `calendar.is_trading_day` -- a ten-year backfill cannot assume the
    # calendar is seeded that far back. Neither route is called, and a
    # weekend costs a DB write each, not an HTTP round trip.
    assert bhav_route.call_count == 0
    assert series_route.call_count == 0
    assert summary == BackfillSummary(
        bhavcopy=JobCounts(succeeded=0, skipped=1, failed=0, already_done=0),
        market_series=JobCounts(succeeded=0, skipped=1, failed=0, already_done=0),
    )


@respx.mock
async def test_backfill_weekday_holiday_still_pays_one_404_for_market_series(
    sm: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    # A weekday holiday is not caught by the cheap guard (it is not a
    # calendar, deliberately -- see `market_series_backfill_day`'s
    # docstring), so unlike the weekend case above, this one *does* cost one
    # HTTP request, same as `backfill_day` already pays for a weekday
    # bhavcopy that never gets published. Both still resolve to SKIPPED, not
    # FAILED, via the existing `NotPublished` -> `SkipJob` conversion.
    friday = date(2026, 9, 11)
    bhav_route = respx.get(bhavcopy_url(friday)).mock(return_value=httpx.Response(404))
    series_route = respx.get(index_close_url(friday)).mock(return_value=httpx.Response(404))

    async with (
        NseHttp(tmp_path, min_interval=0.0) as http,
        NseHttp(tmp_path / "assets", min_interval=0.0, headers=NEUTRAL_HEADERS) as assets,
    ):
        summary = await run_backfill(
            sm, CLOCK, http, friday, friday, include_reference_data=False, assets=assets
        )

    assert bhav_route.call_count == 1
    assert series_route.call_count == 1
    assert summary == BackfillSummary(
        bhavcopy=JobCounts(succeeded=0, skipped=1, failed=0, already_done=0),
        market_series=JobCounts(succeeded=0, skipped=1, failed=0, already_done=0),
    )


@respx.mock
async def test_corporate_actions_backfill_keyed_by_window_start(
    sm: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    # The corporate-actions backfill job used to be keyed by the year's Jan 1,
    # regardless of the actual fetch window. Backfilling a narrow window (e.g.
    # starting mid-September) marked the whole year done under that Jan-1 key,
    # so a later, wider run starting Jan 1 of the same year reported
    # already_done and never fetched corporate actions for the extra days --
    # silently wrong adjusted history. The job must be keyed by the real
    # window start so a different window is a different job.
    #
    # This test is about corporate-action job keys, not the index series, so
    # every day's index close file is simply unpublished -- one catch-all
    # route, matched regardless of the date in the filename. Without it the
    # per-day `market_series_backfill` job raises `AllMockedAssertionError`
    # for each of this window's days, `run_job` swallows it as FAILED, and the
    # test still passes because it only asserts corporate-action route counts
    # -- so a real `sync_market_series` regression would be invisible here
    # under several hundred lines of noise.
    respx.get(url__regex=r".*ind_close_all.*").mock(return_value=httpx.Response(404))
    respx.get(EQUITY_LIST_URL).mock(
        return_value=httpx.Response(200, content=(DEMO / "EQUITY_L.csv").read_bytes())
    )
    for day in (16, 19, 20):
        respx.get(bhavcopy_url(date(2016, 9, day))).mock(return_value=httpx.Response(404))
    for day in (1, 4, 5):
        respx.get(bhavcopy_url(date(2016, 1, day))).mock(return_value=httpx.Response(404))

    # One route per feed per window: since Task 3b the backfill fetches the
    # ETF (`mf`) and SME feeds with the equities, and an unmocked one would
    # fail the job inside `run_job` while these counts still read 1.
    etf_split = {
        "isin": "INF174K014P6",
        "symbol": "NIFTY1",
        "exDate": "19-Sep-2016",
        "subject": " Face Value Split (Sub-Division) - From Rs 10/- To Rs 1/-",
    }
    narrow_route, wide_route = (
        [
            respx.get(corporate_actions_url(start, end, index)).mock(
                return_value=httpx.Response(
                    200, json=[etf_split] if (index, start.month) == ("mf", 9) else []
                )
            )
            for index in ("equities", "mf", "sme")
        ]
        for start, end in (
            (date(2016, 9, 16), date(2016, 9, 20)),
            (date(2016, 1, 1), date(2016, 1, 5)),
        )
    )
    # Registered last so it catches only what the specific routes above did
    # not: respx matches in registration order. Same reason as the index-close
    # catch-all, and this half predates the index series entirely -- the
    # bhavcopy job has run per-day here since M1 while only three days of each
    # window are mocked, so the rest were raising `AllMockedAssertionError`
    # into `run_job`'s `except Exception` and landing as FAILED.
    respx.get(url__regex=r".*bhav\.csv\.zip.*").mock(return_value=httpx.Response(404))

    async with (
        NseHttp(tmp_path, min_interval=0.0) as http,
        NseHttp(tmp_path / "assets", min_interval=0.0, headers=NEUTRAL_HEADERS) as assets,
    ):
        await run_backfill(
            sm,
            CLOCK,
            http,
            date(2016, 9, 16),
            date(2016, 9, 20),
            include_reference_data=True,
            assets=assets,
        )
        await run_backfill(
            sm,
            CLOCK,
            http,
            date(2016, 1, 1),
            date(2016, 1, 5),
            include_reference_data=True,
            assets=assets,
        )

    assert [route.call_count for route in narrow_route] == [1, 1, 1]
    assert [route.call_count for route in wide_route] == [1, 1, 1]
    async with sm() as s:
        stored = (await s.execute(select(CorporateAction.symbol, CorporateAction.ex_date))).all()
    assert [tuple(row) for row in stored] == [("NIFTY1", date(2016, 9, 19))]


async def test_demo_seed_is_offline_and_idempotent(sm: async_sessionmaker[AsyncSession]) -> None:
    outcomes = await seed_demo(sm, CLOCK)
    assert [(o.trading_date, o.status) for o in outcomes] == [
        (date(2026, 9, 9), JobStatus.SUCCEEDED),
        (date(2026, 9, 10), JobStatus.SUCCEEDED),
        (date(2026, 9, 11), JobStatus.SUCCEEDED),
    ]
    again = await seed_demo(sm, CLOCK)
    assert all(not o.ran for o in again)
    async with sm() as s:
        assert await s.scalar(select(func.count()).select_from(CandleDaily)) == 12
        reliance = await s.scalar(select(Instrument).where(Instrument.symbol == "RELIANCE"))
        assert reliance is not None and reliance.name == "Reliance Industries Limited"


@respx.mock
async def test_corporate_action_window_is_part_of_the_job_key(
    sm: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    from paperbull.market_data.nse.urls import corporate_actions_url

    narrow = respx.get(corporate_actions_url(date(2019, 3, 1), date(2019, 6, 30))).mock(
        return_value=httpx.Response(200, json=[])
    )
    wide = respx.get(corporate_actions_url(date(2019, 3, 1), date(2019, 12, 31))).mock(
        return_value=httpx.Response(200, json=[])
    )
    # The ETF and SME feeds (Task 3b), so each window's job can succeed.
    respx.get(url__regex=r".*corporates-corporateActions\?index=(mf|sme).*").mock(
        return_value=httpx.Response(200, json=[])
    )
    respx.get(bhavcopy_url(date(2019, 3, 1))).mock(return_value=httpx.Response(404))
    respx.get(bhavcopy_url(date(2019, 6, 28))).mock(return_value=httpx.Response(404))
    respx.get(url__regex=r".*sec_bhavdata_full.*").mock(return_value=httpx.Response(404))
    # As above: this test asserts on corporate-action job keys, so the index
    # series is unpublished for every day of both windows via one catch-all,
    # and so is the bhavcopy -- only two of this window's days are mocked
    # specifically, and the rest were landing as swallowed FAILEDs.
    respx.get(url__regex=r".*ind_close_all.*").mock(return_value=httpx.Response(404))
    respx.get(url__regex=r".*bhav\.csv\.zip.*").mock(return_value=httpx.Response(404))
    equity_list_header = (
        b"SYMBOL,NAME OF COMPANY, SERIES, DATE OF LISTING, PAID UP VALUE, "
        b"MARKET LOT, ISIN NUMBER, FACE VALUE\n"
    )
    respx.get(EQUITY_LIST_URL).mock(return_value=httpx.Response(200, content=equity_list_header))

    async with (
        NseHttp(tmp_path, min_interval=0.0) as http,
        NseHttp(tmp_path / "assets", min_interval=0.0, headers=NEUTRAL_HEADERS) as assets,
    ):
        await run_backfill(
            sm,
            CLOCK,
            http,
            date(2019, 3, 1),
            date(2019, 6, 30),
            include_reference_data=True,
            assets=assets,
        )
        await run_backfill(
            sm,
            CLOCK,
            http,
            date(2019, 3, 1),
            date(2019, 12, 31),
            include_reference_data=True,
            assets=assets,
        )

    assert narrow.called and wide.called
