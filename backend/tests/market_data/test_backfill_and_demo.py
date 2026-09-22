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

from paperbull.market_data.backfill import BackfillSummary, run_backfill
from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.demo_seed import seed_demo
from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.nse.http import NseHttp
from paperbull.market_data.nse.urls import (
    EQUITY_LIST_URL,
    bhavcopy_url,
    corporate_actions_url,
    delivery_url,
)
from paperbull.platform.clock import FakeClock
from paperbull.platform.db import make_engine, make_sessionmaker
from paperbull.platform.jobs.runner import JobStatus
from tests.conftest import PgUrls

BACKEND = Path(__file__).resolve().parents[2]
DEMO = BACKEND / "data" / "demo"
FIX = Path(__file__).resolve().parents[1] / "fixtures" / "nse"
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

    assert first == BackfillSummary(succeeded=1, skipped=5, failed=0, already_done=0)
    assert again == BackfillSummary(succeeded=0, skipped=0, failed=0, already_done=6)
    async with sm() as s:
        assert await s.scalar(select(func.count()).select_from(CandleDaily)) == 3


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
    respx.get(EQUITY_LIST_URL).mock(
        return_value=httpx.Response(200, content=(DEMO / "EQUITY_L.csv").read_bytes())
    )
    for day in (16, 19, 20):
        respx.get(bhavcopy_url(date(2016, 9, day))).mock(return_value=httpx.Response(404))
    for day in (1, 4, 5):
        respx.get(bhavcopy_url(date(2016, 1, day))).mock(return_value=httpx.Response(404))

    narrow_route = respx.get(corporate_actions_url(date(2016, 9, 16), date(2016, 9, 20))).mock(
        return_value=httpx.Response(200, json=[])
    )
    wide_route = respx.get(corporate_actions_url(date(2016, 1, 1), date(2016, 1, 5))).mock(
        return_value=httpx.Response(200, json=[])
    )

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

    assert narrow_route.call_count == 1
    assert wide_route.call_count == 1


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
    respx.get(bhavcopy_url(date(2019, 3, 1))).mock(return_value=httpx.Response(404))
    respx.get(bhavcopy_url(date(2019, 6, 28))).mock(return_value=httpx.Response(404))
    respx.get(url__regex=r".*sec_bhavdata_full.*").mock(return_value=httpx.Response(404))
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
