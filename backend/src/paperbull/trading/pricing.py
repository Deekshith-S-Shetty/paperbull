"""How a fill gets its price: reference price, slippage, and tick alignment.

`reference_quote` reads `CandleDaily` directly, which is the one place
`trading` touches a `market_data` table. That is deliberate and narrow: it is
a single-column read of a public, stable table (the latest daily close), and
routing it through a `market_data` query helper would add indirection for no
gain. Every other price computation here (slippage, tick alignment, the
average-daily-traded window) either takes its inputs as plain values or lives
in `market_data.candles.queries` instead, so this exception should stay this
narrow rather than grow into a general habit of `trading` querying another
module's tables.
"""

from dataclasses import dataclass
from datetime import date
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.live.store import TickStore
from paperbull.trading.enums import DataQuality, OrderSide

SLIPPAGE_BASE = Decimal("0.0005")  # 0.05%
SLIPPAGE_IMPACT = Decimal("0.10")  # 10% of the order's share of daily turnover
SLIPPAGE_CAP = Decimal("0.03")  # 3%
LARGE_ORDER_ADV_SHARE = Decimal("0.10")  # warn above 10% of average daily volume
_PAISE = Decimal("0.01")
_PRICE = Decimal("0.0001")


def slippage_fraction(order_value: Decimal, adtv: Decimal | None) -> Decimal:
    """Spec Section 4.2: 0.05% + 10% x (order value / 20-day average traded value), capped at 3%."""
    if adtv is None or adtv <= 0:
        return SLIPPAGE_BASE
    impact = SLIPPAGE_IMPACT * (order_value / adtv)
    return min(SLIPPAGE_BASE + impact, SLIPPAGE_CAP)


def align_to_tick(price: Decimal, tick: Decimal | None, *, direction: str) -> Decimal:
    """Round `price` to the nearest tick, always away from the trader.

    `direction="up"` rounds up (what a buyer pays), `direction="down"` rounds
    down (what a seller receives). With no known tick size, quantize to
    paise instead.
    """
    if direction not in ("up", "down"):
        raise ValueError(f"align_to_tick: unknown direction {direction!r}")
    rounding = ROUND_CEILING if direction == "up" else ROUND_FLOOR
    if tick is None or tick <= 0:
        return price.quantize(_PAISE, rounding=rounding)
    steps = (price / tick).quantize(Decimal("1"), rounding=rounding)
    # Same direction as `steps` above, not the context default: `steps * tick`
    # is normally already exact at paisa precision, but if a future tick size
    # were not itself a whole number of paise, only reusing this rounding
    # keeps the "always away from the trader" promise in that edge case too.
    return (steps * tick).quantize(_PAISE, rounding=rounding)


def apply_slippage(
    *, side: str, reference: Decimal, fraction: Decimal, tick: Decimal | None
) -> Decimal:
    """Slippage always works against the trader, and tick alignment does too.

    A buy pays `reference * (1 + fraction)` rounded up to the tick; a sell
    receives `reference * (1 - fraction)` rounded down. A limit order passes
    `fraction=Decimal(0)` to get no slippage -- there is no special case for
    it here.
    """
    if side not in (OrderSide.BUY, OrderSide.SELL):
        raise ValueError(f"apply_slippage: unknown side {side!r}")
    if side == OrderSide.BUY:
        return align_to_tick(reference * (Decimal(1) + fraction), tick, direction="up")
    return align_to_tick(reference * (Decimal(1) - fraction), tick, direction="down")


def is_large_order(qty: Decimal, adv: int | None) -> bool:
    """Whether `qty` exceeds `LARGE_ORDER_ADV_SHARE` of average daily volume.

    Unknown average volume never triggers the warning.
    """
    if not adv:
        return False
    return qty > LARGE_ORDER_ADV_SHARE * Decimal(adv)


@dataclass(frozen=True)
class ReferenceQuote:
    price: Decimal
    data_quality: str
    source: str


async def reference_quote(
    session: AsyncSession, store: TickStore, instrument_id: int, *, as_of: date
) -> ReferenceQuote | None:
    """The price a fill should be based on: a live tick if we have one, else

    the last stored daily close. A tick in live mode is reported live; a
    tick in delayed mode, or a fallback to yesterday's close, is always
    reported delayed -- never live. `None` when the instrument has no price
    at all, which the caller turns into a rejection.
    """
    quote = await store.get(instrument_id)
    if quote is not None:
        quality = DataQuality.LIVE if quote.mode == "live" else DataQuality.DELAYED
        return ReferenceQuote(
            price=quote.last_price.quantize(_PRICE, rounding=ROUND_HALF_UP),
            data_quality=quality,
            source=quote.source,
        )
    close = await session.scalar(
        select(CandleDaily.close)
        .where(CandleDaily.instrument_id == instrument_id, CandleDaily.trade_date <= as_of)
        .order_by(CandleDaily.trade_date.desc())
        .limit(1)
    )
    if close is None:
        return None
    return ReferenceQuote(
        price=Decimal(close).quantize(_PRICE, rounding=ROUND_HALF_UP),
        data_quality=DataQuality.DELAYED,
        source="eod_close",
    )
