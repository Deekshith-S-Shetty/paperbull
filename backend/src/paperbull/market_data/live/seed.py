import logging
from collections.abc import Sequence

from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from paperbull.config import Settings
from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.live.replay import ReplaySource
from paperbull.market_data.live.store import FeedStatus, TickStore
from paperbull.platform.clock import Clock

log = logging.getLogger(__name__)


async def _instruments_with_candles(
    sessionmaker: async_sessionmaker[AsyncSession],
) -> Sequence[int]:
    async with sessionmaker() as session:
        rows = await session.scalars(select(CandleDaily.instrument_id).distinct())
        return list(rows)


async def seed_live_demo(
    settings: Settings,
    sessionmaker: async_sessionmaker[AsyncSession],
    redis: Redis,
    clock: Clock,
    *,
    ticks: int = 5,
) -> int:
    """Publish a handful of synthetic ticks so a freshly seeded dev database
    shows prices without a running streamer.

    Runs `ReplaySource` for a few iterations over every instrument that has a
    daily candle, publishes through `TickStore`, and marks the feed status
    `delayed/replay` -- never `live`, since these prices never touched a
    broker. Safe to call against a database with no candles yet (returns 0)
    and safe to call twice (each call just republishes fresh replay ticks and
    re-registers interest/status).
    """
    ids = await _instruments_with_candles(sessionmaker)
    if not ids:
        return 0
    store = TickStore(
        redis,
        clock,
        quote_ttl_seconds=settings.live_quote_ttl_seconds,
        interest_ttl_seconds=settings.live_interest_ttl_seconds,
    )
    source = ReplaySource(sessionmaker, clock)
    published = 0
    for _ in range(ticks):
        quotes = await source.quotes(ids)
        await store.publish(quotes)
        published += len(quotes)
    await store.register_interest(ids)
    await store.set_status(
        FeedStatus(
            state="delayed",
            source="replay",
            mode="delayed",
            since=clock.now(),
            detail=f"seeded {len(ids)} instruments from the last daily close",
            market_open=None,
        )
    )
    log.info("seeded %d replay quotes for %d instruments", published, len(ids))
    return len(ids)
