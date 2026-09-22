from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal

from paperbull.market_data.live.store import Quote
from paperbull.market_data.sources.protocols import IntradayCandle

MINUTE = timedelta(minutes=1)


def minute_bucket(ts: datetime) -> datetime:
    return ts.replace(second=0, microsecond=0)


@dataclass
class _Bucket:
    """Accumulates ticks for one (instrument, minute).

    Open/close and the volume endpoints are tracked by the timestamp of the
    tick that set them, not by arrival order -- ticks can arrive out of order
    within a minute (network reordering), and a late-arriving tick for an
    earlier instant must not overwrite the bar's open with its own price.
    """

    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    open_ts: datetime
    close_ts: datetime
    # Which producer set the closing price of this bucket: `upstox_ws` for real
    # stream ticks, `upstox_rest`/`yfinance` for the REST fallbacks, `replay`
    # for the synthetic random walk. Persisted as the candle's `source` so a
    # later milestone can exclude everything that is not a real market print
    # from training data -- the stored column is the only record of it.
    source: str = ""
    first_volume: int | None = None
    first_volume_ts: datetime | None = None
    last_volume: int | None = None
    last_volume_ts: datetime | None = None

    def update(self, quote: Quote) -> None:
        self.high = max(self.high, quote.last_price)
        self.low = min(self.low, quote.last_price)
        if quote.ts < self.open_ts:
            self.open = quote.last_price
            self.open_ts = quote.ts
        if quote.ts >= self.close_ts:
            self.close = quote.last_price
            self.close_ts = quote.ts
            self.source = quote.source
        if quote.volume is None:
            return
        if self.first_volume_ts is None or quote.ts < self.first_volume_ts:
            self.first_volume = quote.volume
            self.first_volume_ts = quote.ts
        if self.last_volume_ts is None or quote.ts >= self.last_volume_ts:
            self.last_volume = quote.volume
            self.last_volume_ts = quote.ts

    @property
    def volume(self) -> int:
        if self.first_volume is None or self.last_volume is None:
            return 0
        return max(self.last_volume - self.first_volume, 0)


def _bucket_from(quote: Quote) -> _Bucket:
    has_volume = quote.volume is not None
    return _Bucket(
        open=quote.last_price,
        high=quote.last_price,
        low=quote.last_price,
        close=quote.last_price,
        open_ts=quote.ts,
        close_ts=quote.ts,
        source=quote.source,
        first_volume=quote.volume,
        first_volume_ts=quote.ts if has_volume else None,
        last_volume=quote.volume,
        last_volume_ts=quote.ts if has_volume else None,
    )


@dataclass
class MinuteAggregator:
    """Folds ticks into 1-minute OHLCV buckets keyed by (instrument_id, minute)."""

    _buckets: dict[tuple[int, datetime], _Bucket] = field(default_factory=dict)

    def add(self, quote: Quote) -> None:
        key = (quote.instrument_id, minute_bucket(quote.ts))
        bucket = self._buckets.get(key)
        if bucket is None:
            self._buckets[key] = _bucket_from(quote)
            return
        bucket.update(quote)

    def drain(self, *, before: datetime) -> list[tuple[int, IntradayCandle, str]]:
        """Return `(instrument_id, candle, source)` for every bucket strictly before
        `before`, oldest first.

        Only fully-past minutes are released -- an in-progress minute (its
        bucket key is not < before) stays in the aggregator until a later
        call drains it. Removing the key on drain (rather than merely
        reading it) means a drained minute cannot be double-written and does
        not linger in memory.
        """
        ready = sorted(key for key in self._buckets if key[1] < before)
        rows: list[tuple[int, IntradayCandle, str]] = []
        for key in ready:
            bucket = self._buckets.pop(key)
            rows.append(
                (
                    key[0],
                    IntradayCandle(
                        ts=key[1],
                        open=bucket.open,
                        high=bucket.high,
                        low=bucket.low,
                        close=bucket.close,
                        volume=bucket.volume,
                    ),
                    bucket.source,
                )
            )
        return rows
