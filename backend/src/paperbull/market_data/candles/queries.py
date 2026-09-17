from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.corporate_actions.service import CorporateActionsService
from paperbull.platform.clock import IST, Clock

_PRICE = Decimal("0.0001")


@dataclass(frozen=True)
class Candle:
    trade_date: date
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int
    delivery_pct: Decimal | None


def apply_price_factors(
    candles: Sequence[Candle], factors: Sequence[tuple[date, Decimal]]
) -> list[Candle]:
    adjusted: list[Candle] = []
    for candle in candles:
        factor = Decimal(1)
        for ex_date, value in factors:
            if ex_date > candle.trade_date:
                factor *= value
        if factor == 1:
            adjusted.append(candle)
            continue
        adjusted.append(
            replace(
                candle,
                open=(candle.open * factor).quantize(_PRICE),
                high=(candle.high * factor).quantize(_PRICE),
                low=(candle.low * factor).quantize(_PRICE),
                close=(candle.close * factor).quantize(_PRICE),
                volume=int((Decimal(candle.volume) / factor).to_integral_value(ROUND_HALF_UP)),
            )
        )
    return adjusted


async def load_candles(
    session: AsyncSession,
    clock: Clock,
    instrument_id: int,
    start: date,
    end: date,
    *,
    adjusted: bool,
) -> list[Candle]:
    rows = await session.scalars(
        select(CandleDaily)
        .where(
            CandleDaily.instrument_id == instrument_id,
            CandleDaily.trade_date >= start,
            CandleDaily.trade_date <= end,
        )
        .order_by(CandleDaily.trade_date)
    )
    candles = [
        Candle(r.trade_date, r.open, r.high, r.low, r.close, r.volume, r.delivery_pct) for r in rows
    ]
    if not adjusted or not candles:
        return candles
    today = clock.now().astimezone(IST).date()
    factors = [
        (ex_date, factor)
        for ex_date, factor in await CorporateActionsService(session, clock).price_factors(
            instrument_id
        )
        if ex_date <= today
    ]
    return apply_price_factors(candles, factors)
