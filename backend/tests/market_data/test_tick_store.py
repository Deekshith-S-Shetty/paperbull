import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from redis.asyncio import Redis

from paperbull.market_data.live.store import FeedStatus, Quote, TickStore
from paperbull.platform.clock import FakeClock

NOW = datetime(2026, 9, 11, 9, 45, tzinfo=UTC)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(NOW)


def quote(instrument_id: int = 1, price: str = "1257.5") -> Quote:
    return Quote(
        instrument_id=instrument_id,
        last_price=Decimal(price),
        close_price=Decimal("1274.0"),
        volume=8777736,
        ts=NOW,
        source="upstox_ws",
        mode="live",
    )


async def test_redis_property_exposes_the_same_client_the_store_was_built_with(
    redis_client: Redis, clock: FakeClock
) -> None:
    # Callers outside this module (the tick hook, the watch-set refresh
    # loop) need the raw client rather than one of this store's own
    # methods -- `store._redis` would be private-attribute access from
    # another module, which is exactly what this narrow property replaces.
    store = TickStore(redis_client, clock)
    assert store.redis is redis_client


async def test_publish_then_get_round_trips(redis_client: Redis, clock: FakeClock) -> None:
    store = TickStore(redis_client, clock)
    await store.publish([quote()])
    stored = await store.get(1)
    assert stored == quote()
    assert stored is not None and stored.change_pct == Decimal("-1.30")


async def test_quotes_expire(redis_client: Redis, clock: FakeClock) -> None:
    store = TickStore(redis_client, clock, quote_ttl_seconds=60)
    await store.publish([quote()])
    assert await redis_client.ttl("pb:ltp:1") == 60


async def test_get_many_skips_missing(redis_client: Redis, clock: FakeClock) -> None:
    store = TickStore(redis_client, clock)
    await store.publish([quote(1), quote(2, "1037.7")])
    found = await store.get_many([1, 2, 3])
    assert set(found) == {1, 2}
    assert found[2].last_price == Decimal("1037.7")


async def test_interest_expires_by_score(redis_client: Redis, clock: FakeClock) -> None:
    store = TickStore(redis_client, clock, interest_ttl_seconds=300)
    await store.register_interest([1, 2])
    assert await store.interested() == {1, 2}
    clock.advance(timedelta(seconds=301))
    await store.register_interest([2])
    assert await store.interested() == {2}


async def test_status_defaults_to_off(redis_client: Redis, clock: FakeClock) -> None:
    store = TickStore(redis_client, clock)
    status = await store.status()
    assert status.state == "off" and status.mode is None and status.detail


async def test_status_round_trips(redis_client: Redis, clock: FakeClock) -> None:
    store = TickStore(redis_client, clock)
    await store.set_status(
        FeedStatus(
            state="live",
            source="upstox_ws",
            mode="live",
            since=NOW,
            detail="subscribed=42",
            market_open=True,
        )
    )
    assert await store.status() == FeedStatus(
        state="live",
        source="upstox_ws",
        mode="live",
        since=NOW,
        detail="subscribed=42",
        market_open=True,
    )


async def test_ticks_are_published_to_subscribers(redis_client: Redis, clock: FakeClock) -> None:
    store = TickStore(redis_client, clock)
    pubsub = redis_client.pubsub()
    await pubsub.subscribe(store.subscribe_channel())
    await store.publish([quote()])
    message = None
    while message is None or message["type"] != "message":
        message = await pubsub.get_message(timeout=2.0)
        assert message is not None, "no tick received"
    await pubsub.aclose()
    assert TickStore.decode(message["data"].decode()) == quote()


async def test_decode_never_labels_an_unknown_mode_as_live() -> None:
    payload = json.loads(TickStore.encode(quote()))
    for mode in ("LIVE", "realtime", "", None):
        decoded = TickStore.decode(json.dumps({**payload, "mode": mode}))
        assert decoded.mode == "delayed"
    assert TickStore.decode(json.dumps({**payload, "mode": "live"})).mode == "live"
