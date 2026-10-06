import asyncio
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi import WebSocketDisconnect
from redis.asyncio import Redis
from starlette.testclient import TestClient

from paperbull.config import Settings
from paperbull.market_data.live.store import TICK_CHANNEL, FeedStatus, TickStore
from paperbull.market_data.live_routes import MAX_QUOTE_IDS
from paperbull.market_data.ws import TickRelay
from paperbull.platform.clock import FakeClock
from tests.api.conftest import ApiHarness, sync_signup
from tests.api.test_live_api import NOW, quote


async def _await_interest(store: TickStore, instrument_id: int) -> None:
    """Wait until the relay (running on the TestClient's own loop) registered interest."""
    for _ in range(200):
        if instrument_id in await store.interested():
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"relay never registered interest in {instrument_id}")


def test_websocket_rejects_anonymous_clients(ws_client: TestClient) -> None:
    with pytest.raises(WebSocketDisconnect) as excinfo, ws_client.websocket_connect("/api/v1/ws"):
        pass
    assert excinfo.value.code == 4401


async def test_websocket_streams_subscribed_ticks(
    api: ApiHarness, ws_client: TestClient, redis_client: Redis
) -> None:
    sync_signup(ws_client, "a@example.com")
    store = TickStore(redis_client, api.clock)
    with ws_client.websocket_connect("/api/v1/ws") as socket:
        assert json.loads(socket.receive_text())["type"] == "feed"
        socket.send_text(json.dumps({"action": "subscribe", "instrument_ids": [1]}))
        await _await_interest(store, 1)

        now = api.clock.now()
        await store.publish([quote(1, now), quote(2, now)])

        message = json.loads(socket.receive_text())
        assert message["type"] == "tick" and message["instrument_id"] == 1
        assert message["price"] == "1257.5000"  # the same spelling the HTTP quote uses
        assert message["change_pct"] == "-1.30"
        assert message["mode"] == "live" and message["source"] == "upstox_ws"
        assert await store.interested() >= {1}


async def _tick_subscribers(redis_client: Redis) -> int:
    counts = await redis_client.pubsub_numsub(TICK_CHANNEL)
    return int(counts[0][1])


async def test_websocket_releases_its_subscription_when_the_client_goes_away(
    ws_client: TestClient, redis_client: Redis
) -> None:
    sync_signup(ws_client, "a@example.com")
    with ws_client.websocket_connect("/api/v1/ws") as socket:
        assert json.loads(socket.receive_text())["type"] == "feed"
        assert await _tick_subscribers(redis_client) == 1

    for _ in range(200):
        if await _tick_subscribers(redis_client) == 0:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("the relay leaked its pub/sub subscription")


def _relay(redis_client: Redis, settings: Settings, clock: FakeClock | None = None) -> TickRelay:
    clock = clock or FakeClock(NOW)
    return TickRelay(TickStore(redis_client, clock), redis_client.pubsub(), clock, settings)


def test_relay_forwards_only_subscribed_instruments(
    redis_client: Redis, settings: Settings
) -> None:
    relay = _relay(redis_client, settings)
    # This test filters by subscription and never looks at a tick's age, but
    # a real instant cannot go stale if the relay ever does.
    now = datetime.now(UTC)
    relay.apply({"action": "subscribe", "instrument_ids": [1, 2]})
    assert relay.tick_frame(TickStore.encode(quote(2, now))) is not None
    assert relay.tick_frame(TickStore.encode(quote(3, now))) is None

    relay.apply({"action": "unsubscribe", "instrument_ids": [2]})
    assert relay.tick_frame(TickStore.encode(quote(2, now))) is None


def test_relay_bounds_the_instruments_one_client_can_subscribe_to(
    redis_client: Redis, settings: Settings
) -> None:
    relay = _relay(redis_client, settings)
    relay.apply({"action": "subscribe", "instrument_ids": list(range(1, MAX_QUOTE_IDS + 1))})
    assert len(relay.subscribed) == MAX_QUOTE_IDS

    relay.apply({"action": "subscribe", "instrument_ids": [MAX_QUOTE_IDS + 1]})
    assert relay.subscribed == set(range(1, MAX_QUOTE_IDS + 1))


class FakeSocket:
    """Captures what the relay sends, for the paths a 30-second heartbeat drives."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def receive_text(self) -> str:  # pragma: no cover - never read in these tests
        raise AssertionError("the relay should not read from this socket")

    async def send_text(self, data: str) -> None:
        self.sent.append(json.loads(data))


async def test_relay_resends_the_feed_badge_only_when_it_changed(
    redis_client: Redis, settings: Settings
) -> None:
    relay = _relay(redis_client, settings)
    socket = FakeSocket()

    await relay.send_feed(socket)
    await relay.send_feed(socket)
    assert [frame["type"] for frame in socket.sent] == ["feed"]
    assert socket.sent[0]["state"] == "off" and socket.sent[0]["delayed"] is True

    await relay.store.set_status(FeedStatus("live", "upstox_ws", "live", NOW, "subscribed=1", True))
    await relay.send_feed(socket)
    assert [frame["state"] for frame in socket.sent] == ["off", "live"]


def test_relay_ignores_frames_it_cannot_understand(redis_client: Redis, settings: Settings) -> None:
    relay = _relay(redis_client, settings)
    relay.apply({"action": "subscribe", "instrument_ids": "1,2"})
    relay.apply({"action": "subscribe", "instrument_ids": ["nope"]})
    relay.apply({"action": "shout"})
    # `1e400` decodes to inf, and int(inf) raises OverflowError rather than
    # ValueError -- it must be ignored, not tear the connection down.
    relay.apply({"action": "subscribe", "instrument_ids": [1e400]})
    relay.apply({"action": "subscribe", "instrument_ids": [-5]})
    relay.apply({"action": "subscribe", "instrument_ids": [0]})
    relay.apply({"action": "subscribe", "instrument_ids": [1.9]})
    relay.apply({"action": "subscribe", "instrument_ids": list(range(MAX_QUOTE_IDS + 2))})
    assert relay.subscribed == set()


async def test_relay_turns_the_badge_red_when_the_streamer_stops_writing(
    redis_client: Redis, settings: Settings
) -> None:
    clock = FakeClock(NOW)
    relay = _relay(redis_client, settings, clock)
    socket = FakeSocket()
    await relay.store.set_status(FeedStatus("live", "upstox_ws", "live", NOW, "subscribed=1", True))

    await relay.send_feed(socket)
    assert socket.sent[-1]["state"] == "live" and socket.sent[-1]["delayed"] is False

    # `pb:feed` has no TTL, so a crashed streamer leaves the hash frozen at
    # "live" and every later read is byte-identical. Only the clock knows.
    clock.advance(timedelta(seconds=settings.stream_stale_after_seconds + 10))
    await relay.send_feed(socket)
    assert [frame["state"] for frame in socket.sent] == ["live", "stale"]
    assert socket.sent[-1]["delayed"] is True
    assert socket.sent[-1]["detail"] == "no update for 100s"

    # A third heartbeat during the *same* continuing outage must send
    # nothing: only `detail`'s age text changed, and the badge itself (state,
    # source, mode, delayed, market_open) is unchanged, so the client already
    # has everything it needs to render.
    clock.advance(timedelta(seconds=30))
    await relay.send_feed(socket)
    assert [frame["state"] for frame in socket.sent] == ["live", "stale"]
