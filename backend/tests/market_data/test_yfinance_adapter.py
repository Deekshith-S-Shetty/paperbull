import sys
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from paperbull.market_data.sources.protocols import SourceUnavailable
from paperbull.market_data.yf.adapter import YFinanceAdapter, yahoo_symbol
from paperbull.market_data.yf.live import download_rows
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


async def test_quotes_with_two_days_uses_previous_close() -> None:
    """Test that close_price is from previous day's last bar, last_price from most recent."""
    download = FakeDownload(
        {
            "RELIANCE.NS": [
                # Sep 10: two 5m bars
                ("2026-09-10T15:25:00+05:30", 1250.0, 1252.0, 1248.0, 1250.5, 20000),
                ("2026-09-10T15:30:00+05:30", 1250.5, 1253.0, 1249.0, 1251.0, 15000),
                # Sep 11: two 5m bars
                ("2026-09-11T09:15:00+05:30", 1267.0, 1267.4, 1265.0, 1266.0, 30000),
                ("2026-09-11T09:20:00+05:30", 1266.0, 1266.5, 1260.0, 1261.25, 12000),
            ]
        }
    )
    adapter = YFinanceAdapter(download=download, clock=CLOCK)
    quotes = await adapter.quotes_for_symbols(["RELIANCE.NS"])

    # last_price is from the most recent bar
    assert quotes["RELIANCE.NS"].last_price == Decimal("1261.25")
    # close_price is from previous day's last bar
    assert quotes["RELIANCE.NS"].close_price == Decimal("1251.0")
    assert quotes["RELIANCE.NS"].as_of == datetime(2026, 9, 11, 3, 50, tzinfo=UTC)
    assert adapter.mode == "delayed" and adapter.name == "yfinance"


async def test_quotes_tolerate_out_of_order_bars() -> None:
    """Shuffled input must give the same answer as chronological input.

    `bars_by_date[date] = bar` keeps the last bar *seen* per date and
    `candles[-1]` assumes the newest is last, so out-of-order rows used to
    yield an arbitrary previous close (and, worse, an arbitrary last price).
    """
    download = FakeDownload(
        {
            "RELIANCE.NS": [
                ("2026-09-11T09:20:00+05:30", 1266.0, 1266.5, 1260.0, 1261.25, 12000),
                ("2026-09-10T15:25:00+05:30", 1250.0, 1252.0, 1248.0, 1250.5, 20000),
                ("2026-09-11T09:15:00+05:30", 1267.0, 1267.4, 1265.0, 1266.0, 30000),
                ("2026-09-10T15:30:00+05:30", 1250.5, 1253.0, 1249.0, 1251.0, 15000),
            ]
        }
    )
    adapter = YFinanceAdapter(download=download, clock=CLOCK)
    quotes = await adapter.quotes_for_symbols(["RELIANCE.NS"])

    assert quotes["RELIANCE.NS"].last_price == Decimal("1261.25")
    assert quotes["RELIANCE.NS"].close_price == Decimal("1251.0")
    assert quotes["RELIANCE.NS"].as_of == datetime(2026, 9, 11, 3, 50, tzinfo=UTC)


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


async def test_daily_candles_naive_dates_keep_calendar_date() -> None:
    """Test that naive daily trading dates are anchored at midnight UTC, preserving date."""
    # Naive dates (no timezone) from Yahoo daily index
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

    # Naive dates should be anchored at midnight UTC, preserving the trading date
    assert candles[0].ts == datetime(2026, 9, 10, 0, 0, tzinfo=UTC)
    assert candles[0].ts.date() == date(2026, 9, 10)
    assert candles[1].ts == datetime(2026, 9, 11, 0, 0, tzinfo=UTC)
    assert candles[1].ts.date() == date(2026, 9, 11)


async def test_quotes_with_single_day_has_no_close_price() -> None:
    """Test that close_price is None when only one date of data is available."""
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
    # Only one date present, so no previous close available
    assert quotes["RELIANCE.NS"].close_price is None
    assert quotes["RELIANCE.NS"].as_of == datetime(2026, 9, 11, 3, 50, tzinfo=UTC)


async def test_quotes_naive_intraday_timestamp_interpreted_as_ist() -> None:
    """Test that naive intraday timestamps are interpreted as IST, not UTC."""
    # A naive timestamp that would be wrong if interpreted as UTC
    download = FakeDownload(
        {
            "RELIANCE.NS": [
                # Naive timestamp: should be interpreted as IST
                ("2026-09-11T09:15:00", 1267.0, 1267.4, 1265.0, 1266.0, 30000),
            ]
        }
    )
    adapter = YFinanceAdapter(download=download, clock=CLOCK)
    quotes = await adapter.quotes_for_symbols(["RELIANCE.NS"])

    # IST is UTC+5:30, so 09:15:00 IST = 03:45:00 UTC
    assert quotes["RELIANCE.NS"].as_of == datetime(2026, 9, 11, 3, 45, tzinfo=UTC)


async def test_empty_response_is_not_an_error() -> None:
    adapter = YFinanceAdapter(download=FakeDownload({}), clock=CLOCK)
    assert await adapter.quotes_for_symbols(["RELIANCE.NS"]) == {}


def test_download_rows_parses_multiindex_columns_single_ticker() -> None:
    """Test that download_rows handles yfinance MultiIndex columns for a single ticker."""
    # Build a DataFrame with MultiIndex columns like yfinance returns
    dates = pd.DatetimeIndex(
        ["2026-09-10", "2026-09-11"],
        name="Date",
        tz=None,
    )
    data = {
        ("RELIANCE.NS", "Open"): [1040.0, 1032.0],
        ("RELIANCE.NS", "High"): [1046.6, 1047.3],
        ("RELIANCE.NS", "Low"): [1027.3, 1029.7],
        ("RELIANCE.NS", "Close"): [1036.5, 1037.7],
        ("RELIANCE.NS", "Adj Close"): [1036.5, 1037.7],
        ("RELIANCE.NS", "Volume"): [8998529, 6168088],
    }
    frame = pd.DataFrame(data, index=dates)
    frame.columns = pd.MultiIndex.from_tuples(frame.columns)

    # Patch yfinance in sys.modules before calling download_rows
    mock_yf = MagicMock()
    mock_yf.download.return_value = frame

    with patch.dict(sys.modules, {"yfinance": mock_yf}):
        result = download_rows(["RELIANCE.NS"], period="5d", interval="1d")

    assert "RELIANCE.NS" in result
    assert len(result["RELIANCE.NS"]) == 2
    assert result["RELIANCE.NS"][0] == (
        "2026-09-10T00:00:00",
        1040.0,
        1046.6,
        1027.3,
        1036.5,
        8998529,
    )
    assert result["RELIANCE.NS"][1] == (
        "2026-09-11T00:00:00",
        1032.0,
        1047.3,
        1029.7,
        1037.7,
        6168088,
    )


def test_download_rows_parses_multiindex_columns_two_tickers() -> None:
    """Test that download_rows handles yfinance MultiIndex columns for two tickers."""
    dates = pd.DatetimeIndex(
        ["2026-09-10", "2026-09-11"],
        name="Date",
        tz=None,
    )
    data = {
        ("RELIANCE.NS", "Open"): [1040.0, 1032.0],
        ("RELIANCE.NS", "High"): [1046.6, 1047.3],
        ("RELIANCE.NS", "Low"): [1027.3, 1029.7],
        ("RELIANCE.NS", "Close"): [1036.5, 1037.7],
        ("RELIANCE.NS", "Adj Close"): [1036.5, 1037.7],
        ("RELIANCE.NS", "Volume"): [8998529, 6168088],
        ("INFY.NS", "Open"): [1200.0, 1210.0],
        ("INFY.NS", "High"): [1220.0, 1230.0],
        ("INFY.NS", "Low"): [1190.0, 1200.0],
        ("INFY.NS", "Close"): [1215.0, 1225.0],
        ("INFY.NS", "Adj Close"): [1215.0, 1225.0],
        ("INFY.NS", "Volume"): [5000000, 6000000],
    }
    frame = pd.DataFrame(data, index=dates)
    frame.columns = pd.MultiIndex.from_tuples(frame.columns)

    mock_yf = MagicMock()
    mock_yf.download.return_value = frame

    with patch.dict(sys.modules, {"yfinance": mock_yf}):
        result = download_rows(["RELIANCE.NS", "INFY.NS"], period="5d", interval="1d")

    assert "RELIANCE.NS" in result
    assert "INFY.NS" in result
    assert len(result["RELIANCE.NS"]) == 2
    assert len(result["INFY.NS"]) == 2
    assert result["RELIANCE.NS"][0][4] == 1036.5  # close price
    assert result["INFY.NS"][0][4] == 1215.0  # close price


def test_download_rows_skips_missing_ticker() -> None:
    """Test that download_rows gracefully skips a ticker not in the response."""
    dates = pd.DatetimeIndex(
        ["2026-09-10", "2026-09-11"],
        name="Date",
        tz=None,
    )
    data = {
        ("RELIANCE.NS", "Open"): [1040.0, 1032.0],
        ("RELIANCE.NS", "High"): [1046.6, 1047.3],
        ("RELIANCE.NS", "Low"): [1027.3, 1029.7],
        ("RELIANCE.NS", "Close"): [1036.5, 1037.7],
        ("RELIANCE.NS", "Adj Close"): [1036.5, 1037.7],
        ("RELIANCE.NS", "Volume"): [8998529, 6168088],
    }
    frame = pd.DataFrame(data, index=dates)
    frame.columns = pd.MultiIndex.from_tuples(frame.columns)

    mock_yf = MagicMock()
    mock_yf.download.return_value = frame

    with patch.dict(sys.modules, {"yfinance": mock_yf}):
        # Request both RELIANCE and INFY, but frame only has RELIANCE
        result = download_rows(["RELIANCE.NS", "INFY.NS"], period="5d", interval="1d")

    assert "RELIANCE.NS" in result
    assert "INFY.NS" not in result  # Missing ticker is skipped, not in result
    assert len(result["RELIANCE.NS"]) == 2
