from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Literal, Protocol

from paperbull.market_data.nse.parsers import ParsedBhavcopy

# `LiveQuoteSource` (polling quote sources: Upstox REST, yfinance, replay) is
# added in a later task once `paperbull.market_data.live.store.Quote` exists.
# Adding it here now would require a `TYPE_CHECKING` import of a module that
# does not exist yet, which mypy --strict cannot resolve.


class SourceUnavailable(Exception):
    pass


@dataclass(frozen=True)
class SourceStatus:
    capability: str
    source: str
    state: Literal["ready", "open"]
    failures: int
    last_error: str | None
    opened_at: datetime | None


@dataclass(frozen=True)
class IntradayCandle:
    ts: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int


class BhavcopySource(Protocol):
    name: str

    async def daily_candles(self, day: date) -> ParsedBhavcopy: ...


class HistoricalSource(Protocol):
    name: str

    async def candles(
        self, upstox_key: str, interval: str, start: date, end: date
    ) -> list[IntradayCandle]: ...
