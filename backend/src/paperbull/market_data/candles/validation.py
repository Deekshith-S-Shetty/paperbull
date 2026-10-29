"""The §3.5 checks every daily bar must pass before it is stored.

One pair of functions, applied by every path that writes `candles_daily` --
which today is the NSE bhavcopy alone (`ingest_day`, `candles/ingest.py`).
They take a `PricedBar` rather than a `BhavRow` because there was a second
caller and the shape is what kept the two honest: M2d's Nifty 50 level
ingest (`ingest_index_levels`) had no bhavcopy row to offer, bypassed
validation entirely at first, and stored a bar with
`high=1, low=999, close=0` that the benchmark then divided by. The fix was
to route it through *these* functions rather than write a second copy of
them. That path is gone -- the benchmark reads the official NSE index
series from `market_series` instead (M2d deferred note, item 28) -- so
`PricedBar` has one production implementor again. The protocol is kept
because the lesson is not: the next writer of `candles_daily` validates
through here, in whatever shape it has, rather than beside here.
"""

from decimal import Decimal
from typing import Protocol

FLAG_MOVE = Decimal("0.20")


class PricedBar(Protocol):
    """The fields these checks read, and nothing else.

    `BhavRow` (`market_data/nse/parsers.py`) satisfies this structurally and
    does not inherit from it, so that path cannot quietly stop being
    validated by changing what it passes.
    """

    @property
    def open(self) -> Decimal: ...
    @property
    def high(self) -> Decimal: ...
    @property
    def low(self) -> Decimal: ...
    @property
    def close(self) -> Decimal: ...
    @property
    def prev_close(self) -> Decimal: ...
    @property
    def volume(self) -> int: ...


def rejection_reason(row: PricedBar) -> str | None:
    for name in ("open", "high", "low", "close", "prev_close"):
        if not getattr(row, name).is_finite():
            return f"{name} is not a finite number"
    for name in ("open", "high", "low", "close"):
        if getattr(row, name) <= 0:
            return f"{name} must be positive"
    if row.high < row.low:
        return "high below low"
    if not row.low <= row.open <= row.high:
        return "open outside day range"
    if not row.low <= row.close <= row.high:
        return "close outside day range"
    if row.volume < 0:
        return "negative volume"
    return None


def flag_reason(row: PricedBar) -> str | None:
    if row.prev_close <= 0:
        return None
    move = abs(row.close / row.prev_close - 1)
    return f"close moved {move:.1%} from previous close" if move > FLAG_MOVE else None
