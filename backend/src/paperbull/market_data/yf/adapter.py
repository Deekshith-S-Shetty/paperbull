import asyncio
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, Literal

from paperbull.market_data.sources.protocols import IntradayCandle, SourceUnavailable
from paperbull.platform.clock import Clock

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


def _ts(raw: str) -> datetime:
    parsed = datetime.fromisoformat(raw)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _decimal(value: float) -> Decimal:
    return Decimal(str(value))


class YFinanceAdapter:
    name = "yfinance"
    mode: Literal["delayed"] = "delayed"

    def __init__(self, *, clock: Clock, download: Callable[..., Any] | None = None) -> None:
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
        rows = await asyncio.to_thread(self._rows, symbols, period="1d", interval="5m")
        quotes: dict[str, DelayedQuote] = {}
        for symbol, candles in rows.items():
            if not candles:
                continue
            ts, _open, _high, _low, close, _volume = candles[-1]
            first_close = candles[0][4]
            quotes[symbol] = DelayedQuote(
                symbol=symbol,
                last_price=_decimal(close),
                close_price=_decimal(first_close),
                as_of=_ts(ts),
            )
        return quotes

    async def daily_candles(self, symbol: str, start: date, end: date) -> list[IntradayCandle]:
        rows = await asyncio.to_thread(
            self._rows, [symbol], start=start.isoformat(), end=end.isoformat(), interval="1d"
        )
        candles = [
            IntradayCandle(
                ts=_ts(ts),
                open=_decimal(open_),
                high=_decimal(high),
                low=_decimal(low),
                close=_decimal(close),
                volume=int(volume),
            )
            for ts, open_, high, low, close, volume in rows.get(symbol, [])
        ]
        return sorted(candles, key=lambda candle: candle.ts)
