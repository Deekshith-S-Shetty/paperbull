from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from paperbull.market_data.jobs import JobDeps
from paperbull.market_data.nse.http import NseHttp
from paperbull.platform.clock import FakeClock


@pytest.fixture
async def deps_with_assets(tmp_path: Path) -> AsyncIterator[JobDeps]:
    clock = FakeClock(datetime(2026, 9, 19, 3, 0, tzinfo=UTC))
    async with (
        NseHttp(tmp_path / "nse", min_interval=0.0) as http,
        NseHttp(
            tmp_path / "assets",
            min_interval=0.0,
            headers={"User-Agent": "PaperBull/1.0", "Accept": "*/*"},
        ) as assets,
    ):
        yield JobDeps(http=http, clock=clock, assets=assets)
