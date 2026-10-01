from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, Query
from pydantic import BaseModel, ConfigDict

from paperbull.api.deps import Authed, ClockDep, DbSession
from paperbull.market_data.candles.queries import load_candles, load_minute_candles
from paperbull.market_data.errors import InstrumentNotFound, InvalidDateRange
from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.instruments.service import InstrumentsService
from paperbull.platform.clock import IST

router = APIRouter(tags=["market-data"])
MAX_RANGE_DAYS = 366 * 12
MAX_MINUTE_RANGE_DAYS = 7


class InstrumentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    isin: str
    symbol: str
    name: str
    series: str
    is_sme: bool
    is_t2t: bool
    in_equity_master: bool
    last_traded_on: date | None
    tick_size: Decimal | None
    surveillance: str | None
    is_suspended: bool
    asset_class: str


def _instrument_out(inst: Instrument) -> InstrumentOut:
    return InstrumentOut(
        id=inst.id,
        isin=inst.isin,
        symbol=inst.symbol,
        name=inst.name,
        series=inst.series,
        is_sme=inst.is_sme,
        is_t2t=inst.is_t2t,
        in_equity_master=inst.in_equity_master,
        last_traded_on=inst.last_traded_on,
        tick_size=inst.tick_size_rupees,
        surveillance=inst.surveillance,
        is_suspended=inst.is_suspended,
        asset_class=inst.asset_class,
    )


class CandleOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    trade_date: date
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int
    delivery_pct: Decimal | None


class MinuteCandleOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    ts: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int


class CandlesOut(BaseModel):
    instrument_id: int
    adjusted: bool
    interval: Literal["1d", "1m"]
    start: date
    end: date
    candles: list[CandleOut] | list[MinuteCandleOut]


@router.get("/instruments")
async def search_instruments(
    db: DbSession,
    clock: ClockDep,
    _: Authed,
    search: Annotated[str, Query(min_length=1, max_length=40)],
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
) -> list[InstrumentOut]:
    found = await InstrumentsService(db, clock).search(search, limit)
    return [_instrument_out(item) for item in found]


@router.get("/instruments/{instrument_id}")
async def get_instrument(
    instrument_id: int, db: DbSession, clock: ClockDep, _: Authed
) -> InstrumentOut:
    inst = await InstrumentsService(db, clock).get(instrument_id)
    if inst is None:
        raise InstrumentNotFound(f"No instrument with id {instrument_id}")
    return _instrument_out(inst)


@router.get("/instruments/{instrument_id}/candles")
async def get_candles(
    instrument_id: int,
    db: DbSession,
    clock: ClockDep,
    _: Authed,
    start: Annotated[date | None, Query(alias="from")] = None,
    end: Annotated[date | None, Query(alias="to")] = None,
    adjusted: bool = True,
    interval: Annotated[Literal["1d", "1m"], Query()] = "1d",
) -> CandlesOut:
    if await InstrumentsService(db, clock).get(instrument_id) is None:
        raise InstrumentNotFound(f"No instrument with id {instrument_id}")
    end = end or clock.now().astimezone(IST).date()
    start = start or end - timedelta(days=365)
    if start > end:
        raise InvalidDateRange("'from' must be on or before 'to'")
    if (end - start).days > MAX_RANGE_DAYS:
        raise InvalidDateRange("Date range cannot exceed 12 years")
    if interval == "1m":
        if (end - start).days > MAX_MINUTE_RANGE_DAYS:
            raise InvalidDateRange("1-minute candles are limited to 7 days")
        begin = datetime.combine(start, time.min, tzinfo=IST).astimezone(UTC)
        finish = datetime.combine(end + timedelta(days=1), time.min, tzinfo=IST).astimezone(UTC)
        minutes = await load_minute_candles(db, instrument_id, begin, finish)
        return CandlesOut(
            instrument_id=instrument_id,
            # Intraday rows are raw prices; corporate actions apply to daily bars.
            adjusted=False,
            interval=interval,
            start=start,
            end=end,
            candles=[MinuteCandleOut.model_validate(c) for c in minutes],
        )
    candles = await load_candles(db, clock, instrument_id, start, end, adjusted=adjusted)
    return CandlesOut(
        instrument_id=instrument_id,
        adjusted=adjusted,
        interval=interval,
        start=start,
        end=end,
        candles=[CandleOut.model_validate(c) for c in candles],
    )
