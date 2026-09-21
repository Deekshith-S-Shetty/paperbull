from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Literal, Protocol

from paperbull.market_data.nse.parsers import ParsedBhavcopy

if TYPE_CHECKING:
    from paperbull.market_data.live.store import Quote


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


class LiveQuoteSource(Protocol):
    name: str

    @property
    def mode(self) -> Literal["live", "delayed"]: ...

    async def quotes(self, instrument_ids: Sequence[int]) -> list["Quote"]: ...
