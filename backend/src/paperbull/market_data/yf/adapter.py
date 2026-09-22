import asyncio
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, Literal

from paperbull.market_data.sources.protocols import IntradayCandle, SourceUnavailable
from paperbull.platform.clock import IST, Clock

_SAFE_SYMBOL = re.compile(r"^[A-Z0-9&-]{1,20}$")
Row = tuple[str, float, float, float, float, int]


@dataclass(frozen=True)
class DelayedQuote:
    symbol: str
    last_price: Decimal
    close_price: Decimal | None
    as_of: datetime


def yahoo_symbol(symbol: str, series: str) -> str:
    if not _SAFE_SYMBOL.match(symbol):
        raise SourceUnavailable(f"symbol not usable on yfinance: {symbol!r}")
    return f"{symbol}.NS"


def _trading_date_ts(raw: str) -> datetime:
    """Convert naive daily trading date to UTC midnight.

    Yahoo's daily index for .NS tickers is a tz-naive date string representing
    a trading date, not a wall-clock instant. This must be anchored at midnight UTC
    to preserve the calendar date when later extracted via candle.ts.date().
    """
    parsed = datetime.fromisoformat(raw)
    if parsed.tzinfo is not None:
        # Already tz-aware, convert to UTC
        return parsed.astimezone(UTC)
    # Naive daily date: anchor at midnight UTC
    return parsed.replace(tzinfo=UTC)


def _intraday_ts(raw: str) -> datetime:
    """Convert intraday bar timestamp to UTC.

    Yahoo typically returns intraday timestamps with IST timezone info.
    If a naive timestamp arrives, it is IST wall-clock time and must be
    localized to IST before converting to UTC (never assume UTC directly).
    """
    parsed = datetime.fromisoformat(raw)
    if parsed.tzinfo is None:
        # Naive intraday value: interpret as IST wall-clock
        parsed = parsed.replace(tzinfo=IST)
    return parsed.astimezone(UTC)


def _decimal(value: float) -> Decimal:
    return Decimal(str(value))


class YFinanceAdapter:
    name = "yfinance"
    mode: Literal["delayed"] = "delayed"

    def __init__(self, *, download: Callable[..., Any] | None = None, clock: Clock) -> None:
        self._clock = clock
        self._download = download

    def _rows(self, tickers: Sequence[str], **kwargs: Any) -> dict[str, list[Row]]:
        download = self._download
        if download is None:  # pragma: no cover - exercised only with the real library
            from paperbull.market_data.yf.live import download_rows

            download = download_rows
        result = download(list(tickers), **kwargs)
        return result if isinstance(result, dict) else {}

    async def quotes_for_symbols(self, symbols: Sequence[str]) -> dict[str, DelayedQuote]:
        # Fetch 2 days of 5m bars to get the previous day's close
        rows = await asyncio.to_thread(self._rows, symbols, period="2d", interval="5m")
        quotes: dict[str, DelayedQuote] = {}
        for symbol, raw_candles in rows.items():
            if not raw_candles:
                continue

            # Never trust the source's ordering: both "the last bar is the most
            # recent" and the previous-close grouping below (which keeps the
            # last bar *seen* per date) silently pick an arbitrary bar if the
            # rows arrive out of order. Sort once, up front.
            candles = sorted(raw_candles, key=lambda bar: _intraday_ts(bar[0]))

            # Last bar is most recent
            ts, _open, _high, _low, close, _volume = candles[-1]
            last_price = _decimal(close)
            as_of = _intraday_ts(ts)

            # Group bars by IST date to find previous day's last bar
            close_price: Decimal | None = None
            if len(candles) > 1:
                bars_by_date: dict[date, tuple[str, float, float, float, float, int]] = {}
                for bar in candles:
                    bar_ts = _intraday_ts(bar[0])
                    bar_date = bar_ts.astimezone(IST).date()
                    bars_by_date[bar_date] = bar

                sorted_dates = sorted(bars_by_date.keys())
                # If we have at least 2 dates, use the last bar of the previous date
                if len(sorted_dates) >= 2:
                    prev_date = sorted_dates[-2]
                    prev_close = bars_by_date[prev_date][4]
                    close_price = _decimal(prev_close)

            quotes[symbol] = DelayedQuote(
                symbol=symbol,
                last_price=last_price,
                close_price=close_price,
                as_of=as_of,
            )
        return quotes

    async def daily_candles(self, symbol: str, start: date, end: date) -> list[IntradayCandle]:
        rows = await asyncio.to_thread(
            self._rows, [symbol], start=start.isoformat(), end=end.isoformat(), interval="1d"
        )
        candles = [
            IntradayCandle(
                ts=_trading_date_ts(ts),
                open=_decimal(open_),
                high=_decimal(high),
                low=_decimal(low),
                close=_decimal(close),
                volume=int(volume),
            )
            for ts, open_, high, low, close, volume in rows.get(symbol, [])
        ]
        return sorted(candles, key=lambda candle: candle.ts)
