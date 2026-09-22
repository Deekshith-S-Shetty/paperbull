from collections.abc import AsyncIterator
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from paperbull.config import Settings
from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.live.seed import seed_live_demo
from paperbull.market_data.live.store import TickStore
from paperbull.platform.clock import FakeClock
from paperbull.platform.db import make_engine, make_sessionmaker
from tests.conftest import PgUrls

NOW = datetime(2026, 9, 11, 9, 45, tzinfo=UTC)


@pytest.fixture
async def sm(
    pg_urls: PgUrls, db_session: AsyncSession
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = make_engine(pg_urls.async_url)
    yield make_sessionmaker(engine)
    await engine.dispose()


async def _make_instrument(session: AsyncSession, *, symbol: str, isin: str) -> Instrument:
    instrument = Instrument(
        isin=isin,
        symbol=symbol,
        name=symbol,
        series="EQ",
        symbol_as_of=date(2026, 9, 10),
        created_at=NOW,
        updated_at=NOW,
    )
    session.add(instrument)
    await session.flush()
    return instrument


async def _make_candle(session: AsyncSession, instrument_id: int) -> None:
    session.add(
        CandleDaily(
            instrument_id=instrument_id,
            trade_date=date(2026, 9, 10),
            open=Decimal("1260"),
            high=Decimal("1275"),
            low=Decimal("1250"),
            close=Decimal("1266"),
            prev_close=Decimal("1260"),
            volume=0,
            turnover=Decimal("0"),
            source="test",
        )
    )
    await session.commit()


async def test_seed_live_demo_publishes_delayed_replay_quotes(
    sm: async_sessionmaker[AsyncSession],
    db_session: AsyncSession,
    settings: Settings,
    redis_client: Redis,
) -> None:
    inst = await _make_instrument(db_session, symbol="RELIANCE", isin="INE002A01018")
    await _make_candle(db_session, inst.id)

    count = await seed_live_demo(settings, sm, redis_client, FakeClock(NOW))
    assert count == 1

    store = TickStore(redis_client, FakeClock(NOW))
    quote = await store.get(inst.id)
    assert quote is not None
    assert quote.source == "replay" and quote.mode == "delayed"

    status = await store.status()
    assert status.state == "delayed" and status.source == "replay"
    assert inst.id in await store.interested()


async def test_seed_live_demo_is_safe_with_no_candles(
    sm: async_sessionmaker[AsyncSession], settings: Settings, redis_client: Redis
) -> None:
    assert await seed_live_demo(settings, sm, redis_client, FakeClock(NOW)) == 0
    store = TickStore(redis_client, FakeClock(NOW))
    # No instruments -- feed status is left untouched, still reporting "off".
    assert (await store.status()).state == "off"


async def test_seed_live_demo_is_idempotent(
    sm: async_sessionmaker[AsyncSession],
    db_session: AsyncSession,
    settings: Settings,
    redis_client: Redis,
) -> None:
    inst = await _make_instrument(db_session, symbol="TCS", isin="INE467B01029")
    await _make_candle(db_session, inst.id)

    first = await seed_live_demo(settings, sm, redis_client, FakeClock(NOW))
    second = await seed_live_demo(settings, sm, redis_client, FakeClock(NOW))
    assert first == second == 1
    store = TickStore(redis_client, FakeClock(NOW))
    assert (await store.get(inst.id)) is not None
    assert (await store.status()).state == "delayed"
