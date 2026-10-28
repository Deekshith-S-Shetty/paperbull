"""The §3.5 checks every daily bar must pass before it is stored.

One pair of functions, applied by every path that writes `candles_daily`:
the NSE bhavcopy (`ingest_day`, `candles/ingest.py`) and the Nifty 50's
daily levels (`ingest_index_levels`, `market_data/indices.py`). They take a
`PricedBar` rather than a `BhavRow` for exactly that reason -- the second
caller has no bhavcopy row to offer, and a second copy of these checks
written for it is how the two paths would come to disagree about what a
storable bar is. (They did: the index path bypassed validation entirely
until the M2d fix wave, and stored a bar with `high=1, low=999, close=0`.)
"""

from decimal import Decimal
from typing import Protocol

FLAG_MOVE = Decimal("0.20")


class PricedBar(Protocol):
    """The fields these checks read, and nothing else.

    `BhavRow` (`market_data/nse/parsers.py`) satisfies this structurally, as
    does `indices._IndexBar`; neither inherits from it, so neither path can
    quietly stop being validated by changing what it passes.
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
