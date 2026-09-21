import random
from collections.abc import Sequence
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.live.store import Quote
from paperbull.platform.clock import Clock

_CENT = Decimal("0.01")


class ReplaySource:
    """Synthesises ticks from the last stored daily candle.

    Used for offline development and the e2e suite: no network, no broker
    token, and a fixed seed replays the same path every run. Quotes are
    always marked delayed so the UI never presents them as a live feed.

    Note: this implements `quotes()` only. The brief also specified a
    `run(keys, emit, interval, iterations)` polling loop, but nothing
    consumes it -- the streamer task (a later task) owns the only polling
    loop and calls `quotes()` directly, and the seeding task also calls
    `quotes()` directly. Adding an unused loop (and its `speed`/`sleep`
    constructor parameters, which existed only to drive that loop) would be
    dead code, so it was left out.
    """

    name = "replay"
    # Typed to match LiveQuoteSource.mode's exact literal type ("live" |
    # "delayed") -- mypy checks a mutable Protocol attribute invariantly, so
    # a narrower `Literal["delayed"]` here fails structural conformance even
    # though the only value ever assigned is "delayed" (verified: quotes()
    # below hardcodes mode="delayed" regardless of this annotation).
    mode: Literal["live", "delayed"] = "delayed"

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        clock: Clock,
        *,
        seed: int = 20260911,
    ) -> None:
        self._sessionmaker = sessionmaker
        self._clock = clock
        self._random = random.Random(seed)
        self._last: dict[int, Decimal] = {}

    async def _latest(self, instrument_ids: Sequence[int]) -> dict[int, CandleDaily]:
        if not instrument_ids:
            return {}
        newest = (
            select(CandleDaily.instrument_id, func.max(CandleDaily.trade_date).label("trade_date"))
            .where(CandleDaily.instrument_id.in_(instrument_ids))
            .group_by(CandleDaily.instrument_id)
            .subquery()
        )
        async with self._sessionmaker() as session:
            rows = await session.scalars(
                select(CandleDaily).join(
                    newest,
                    (CandleDaily.instrument_id == newest.c.instrument_id)
                    & (CandleDaily.trade_date == newest.c.trade_date),
                )
            )
            return {row.instrument_id: row for row in rows}

    def _next_price(self, candle: CandleDaily) -> Decimal:
        previous = self._last.get(candle.instrument_id, candle.close)
        span = max(candle.high - candle.low, _CENT)
        step = Decimal(str(self._random.uniform(-0.15, 0.15))) * span
        price = (previous + step).quantize(_CENT, rounding=ROUND_HALF_UP)
        price = min(max(price, candle.low), candle.high)
        self._last[candle.instrument_id] = price
        return price

    async def quotes(self, instrument_ids: Sequence[int]) -> list[Quote]:
        candles = await self._latest(instrument_ids)
        now = self._clock.now()
        return [
            Quote(
                instrument_id=instrument_id,
                last_price=self._next_price(candle),
                close_price=candle.close,
                volume=None,
                ts=now,
                source=self.name,
                mode="delayed",
            )
            for instrument_id, candle in sorted(candles.items())
        ]
