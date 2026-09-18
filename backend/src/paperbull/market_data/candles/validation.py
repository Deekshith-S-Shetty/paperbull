from decimal import Decimal

from paperbull.market_data.nse.parsers import BhavRow

FLAG_MOVE = Decimal("0.20")


def rejection_reason(row: BhavRow) -> str | None:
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


def flag_reason(row: BhavRow) -> str | None:
    if row.prev_close <= 0:
        return None
    move = abs(row.close / row.prev_close - 1)
    return f"close moved {move:.1%} from previous close" if move > FLAG_MOVE else None
