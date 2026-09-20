from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest

from paperbull.market_data.sources.protocols import SourceUnavailable
from paperbull.market_data.yf.adapter import YFinanceAdapter, yahoo_symbol
from paperbull.platform.clock import FakeClock

CLOCK = FakeClock(datetime(2026, 9, 11, 9, 0, tzinfo=UTC))


def test_yahoo_symbol_mapping() -> None:
    assert yahoo_symbol("RELIANCE", "EQ") == "RELIANCE.NS"
    assert yahoo_symbol("M&M", "EQ") == "M&M.NS"
    with pytest.raises(SourceUnavailable):
        yahoo_symbol("BAD SYMBOL!", "EQ")


class FakeDownload:
    """Stands in for yfinance.download: returns rows keyed by symbol."""

    def __init__(self, rows: dict[str, list[tuple[str, float, float, float, float, int]]]) -> None:
        self.rows = rows
        self.calls: list[dict[str, Any]] = []

    def __call__(self, tickers: Any, **kwargs: Any) -> Any:
        self.calls.append({"tickers": tickers, **kwargs})
        return self.rows


async def test_quotes_use_the_last_row_per_symbol() -> None:
    download = FakeDownload(
        {
            "RELIANCE.NS": [
                ("2026-09-11T09:15:00+05:30", 1267.0, 1267.4, 1265.0, 1266.0, 30000),
                ("2026-09-11T09:20:00+05:30", 1266.0, 1266.5, 1260.0, 1261.25, 12000),
            ]
        }
    )
    adapter = YFinanceAdapter(download=download, clock=CLOCK)
    quotes = await adapter.quotes_for_symbols(["RELIANCE.NS"])
    assert quotes["RELIANCE.NS"].last_price == Decimal("1261.25")
    assert quotes["RELIANCE.NS"].as_of == datetime(2026, 9, 11, 3, 50, tzinfo=UTC)
    assert adapter.mode == "delayed" and adapter.name == "yfinance"


async def test_daily_candles_are_oldest_first() -> None:
    download = FakeDownload(
        {
            "INFY.NS": [
                ("2026-09-10", 1039.6, 1046.6, 1027.3, 1036.5, 8998529),
                ("2026-09-11", 1032.0, 1047.3, 1029.7, 1037.7, 6168088),
            ]
        }
    )
    adapter = YFinanceAdapter(download=download, clock=CLOCK)
    candles = await adapter.daily_candles("INFY.NS", date(2026, 9, 10), date(2026, 9, 11))
    assert [c.close for c in candles] == [Decimal("1036.5"), Decimal("1037.7")]
    assert candles[0].ts == datetime(2026, 9, 10, 0, 0, tzinfo=UTC)


async def test_empty_response_is_not_an_error() -> None:
    adapter = YFinanceAdapter(download=FakeDownload({}), clock=CLOCK)
    assert await adapter.quotes_for_symbols(["RELIANCE.NS"]) == {}
