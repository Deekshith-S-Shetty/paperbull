from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from itertools import batched

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.candles.ingest import _BATCH
from paperbull.market_data.candles.models import CandleDaily, CandleMinute
from paperbull.market_data.corporate_actions.service import CorporateActionsService
from paperbull.market_data.sources.protocols import IntradayCandle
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
        # NSE publishes prices already rounded to paise, so this quantisation
        # only ever bites on values *derived* here from a corporate-action
        # factor. A single rounding rule (half-up, matching the volume
        # quantisation below) is easier to reason about than mixing it with
        # Python's ROUND_HALF_EVEN default.
        adjusted.append(
            replace(
                candle,
                open=(candle.open * factor).quantize(_PRICE, rounding=ROUND_HALF_UP),
                high=(candle.high * factor).quantize(_PRICE, rounding=ROUND_HALF_UP),
                low=(candle.low * factor).quantize(_PRICE, rounding=ROUND_HALF_UP),
                close=(candle.close * factor).quantize(_PRICE, rounding=ROUND_HALF_UP),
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


async def write_minute_candles(
    session: AsyncSession,
    rows: Sequence[tuple[int, IntradayCandle]],
    *,
    source: str,
) -> int:
    if not rows:
        return 0
    written = 0
    payload = [
        {
            "instrument_id": instrument_id,
            "ts": candle.ts,
            "open": candle.open,
            "high": candle.high,
            "low": candle.low,
            "close": candle.close,
            "volume": candle.volume,
            "source": source,
        }
        for instrument_id, candle in rows
    ]
    for chunk in batched(payload, _BATCH):
        statement = pg_insert(CandleMinute).values(list(chunk))
        statement = statement.on_conflict_do_update(
            index_elements=[CandleMinute.instrument_id, CandleMinute.ts],
            set_={
                "open": statement.excluded.open,
                "high": statement.excluded.high,
                "low": statement.excluded.low,
                "close": statement.excluded.close,
                "volume": statement.excluded.volume,
                "source": statement.excluded.source,
            },
        )
        await session.execute(statement)
        written += len(chunk)
    await session.commit()
    return written


async def load_minute_candles(
    session: AsyncSession, instrument_id: int, start: datetime, end: datetime
) -> list[CandleMinute]:
    result = await session.scalars(
        select(CandleMinute)
        .where(
            CandleMinute.instrument_id == instrument_id,
            CandleMinute.ts >= start,
            CandleMinute.ts < end,
        )
        .order_by(CandleMinute.ts)
    )
    return list(result)
