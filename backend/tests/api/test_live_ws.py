import asyncio
import contextlib
import json
import threading
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi import WebSocketDisconnect
from redis.asyncio import Redis
from starlette.testclient import TestClient

from paperbull.config import Settings
from paperbull.market_data.live.store import TICK_CHANNEL, FeedStatus, TickStore
from paperbull.market_data.live_routes import MAX_QUOTE_IDS
from paperbull.market_data.ws import OrderRelay, TickRelay
from paperbull.platform.clock import FakeClock
from paperbull.trading.enums import DataQuality, OrderSide, OrderStatus, OrderType, Validity
from paperbull.trading.events import (
    ORDER_CHANNEL,
    publish_fill,
    publish_order_update,
    publish_trigger_fired,
)
from paperbull.trading.models import Fill, Order
from tests.api.conftest import PASSWORD, ApiHarness, sync_signup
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


# --- order/fill/trigger events: filtered by ownership, not subscription ----


def _order(**overrides: object) -> Order:
    fields: dict[str, object] = {
        "id": 1,
        "portfolio_id": 1,
        "instrument_id": 1,
        "side": OrderSide.BUY,
        "type": OrderType.MARKET,
        "qty": Decimal("10"),
        "limit_price": None,
        "validity": Validity.DAY,
        "status": OrderStatus.PENDING,
        "reserved_amount": None,
        "trigger_reason": None,
        "rejection_reason": None,
        "placed_at": NOW,
        "expires_at": None,
    }
    fields.update(overrides)
    return Order(**fields)  # type: ignore[arg-type]


def _fill(**overrides: object) -> Fill:
    fields: dict[str, object] = {
        "order_id": 1,
        "qty": Decimal("10"),
        "price": Decimal("1250.0000"),
        "charges": {"brokerage": "0.00", "stt": "1.25", "total": "1.25"},
        "charges_total": Decimal("1.25"),
        "data_quality": DataQuality.LIVE,
        "filled_at": NOW,
    }
    fields.update(overrides)
    return Fill(**fields)  # type: ignore[arg-type]


def _signup_user_id(client: TestClient, email: str) -> UUID:
    resp = client.post("/api/v1/auth/signup", json={"email": email, "password": PASSWORD})
    assert resp.status_code == 201, resp.text
    return UUID(resp.json()["user"]["id"])


def test_order_relay_filters_by_ownership_not_subscription(redis_client: Redis) -> None:
    """The milestone's one security-shaped requirement, pinned directly on the

    filter itself, with no socket or event loop in the way: ticks are
    filtered by instrument subscription (`TickRelay.subscribed`); these are
    filtered by ownership, a completely different axis that `OrderRelay`
    never consults `subscribed` for. Deleting the `user_id` comparison, or
    weakening it to something that can never match (an `is` check against a
    freshly parsed JSON string, or comparing against the wrong type), both
    have to fail this test.
    """
    user_id = uuid4()
    other_id = uuid4()
    relay = OrderRelay(user_id, redis_client.pubsub())

    owned = json.dumps({"type": "order_update", "user_id": str(user_id), "order": {"id": 7}})
    someone_elses = json.dumps(
        {"type": "order_update", "user_id": str(other_id), "order": {"id": 8}}
    )

    # Someone else's event never comes back, however it is published.
    assert relay.frame_for(someone_elses) is None

    # The owner's own event comes back unchanged, carrying the right order.
    frame = relay.frame_for(owned)
    assert frame is not None
    assert frame["type"] == "order_update"
    assert frame["order"]["id"] == 7


async def test_a_socket_never_receives_another_users_order(
    ws_client: TestClient, redis_client: Redis
) -> None:
    """Ticks are filtered by instrument subscription; these are filtered by

    ownership. Conflating the two leaks one user's trading to another -- the
    whole reason this module keeps the two filters apart. Exercises the real
    `/ws` endpoint and the real `ORDER_CHANNEL`, not just `OrderRelay` in
    isolation, so a wiring mistake (wrong channel, wrong user_id passed in)
    fails here even if `OrderRelay` itself is correct.
    """
    user_id = _signup_user_id(ws_client, "owner@example.com")
    other_id = uuid4()  # nobody real; no socket is listening for this id

    with ws_client.websocket_connect("/api/v1/ws") as socket:
        assert json.loads(socket.receive_text())["type"] == "feed"

        await publish_order_update(redis_client, user_id=other_id, order=_order(id=8))
        await publish_order_update(redis_client, user_id=user_id, order=_order(id=7))

        # If ownership filtering ever breaks, the other user's event -- the
        # one published first -- is the one that would arrive here.
        message = json.loads(socket.receive_text())
        assert message["type"] == "order_update"
        assert message["order"]["id"] == 7
        assert message["order"]["id"] != 8


async def test_an_order_event_needs_no_instrument_subscription(
    ws_client: TestClient, redis_client: Redis
) -> None:
    """A user watching no instrument must still receive their own fills --

    order events have no instrument subscription to match, unlike ticks.
    """
    user_id = _signup_user_id(ws_client, "trader@example.com")

    with ws_client.websocket_connect("/api/v1/ws") as socket:
        assert json.loads(socket.receive_text())["type"] == "feed"
        # Deliberately never sends a `subscribe` frame: `self.subscribed`
        # stays empty for the whole test.

        order = _order(id=42)
        await publish_fill(redis_client, user_id=user_id, order=order, fill=_fill(order_id=42))

        message = json.loads(socket.receive_text())
        assert message["type"] == "fill"
        assert message["order"]["id"] == 42
        assert message["fill"]["order_id"] == 42


async def test_the_relay_forwards_trigger_fired_events_too(
    ws_client: TestClient, redis_client: Redis
) -> None:
    """All three event names fixed by spec §8 reach the socket, not just

    `order_update` -- a relay that only dispatched one type would pass the
    two tests above while silently dropping the other two.
    """
    user_id = _signup_user_id(ws_client, "trader2@example.com")

    with ws_client.websocket_connect("/api/v1/ws") as socket:
        assert json.loads(socket.receive_text())["type"] == "feed"

        order = _order(id=99, side=OrderSide.SELL)
        await publish_trigger_fired(
            redis_client, user_id=user_id, order=order, fill=_fill(order_id=99)
        )

        message = json.loads(socket.receive_text())
        assert message["type"] == "trigger_fired"
        assert message["order"]["id"] == 99
        assert message["fill"]["order_id"] == 99


def _receive_text_or_none(socket: Any, timeout: float = 5.0) -> str | None:
    """Read one frame off a real TestClient websocket without risking a hang.

    `socket.receive_text()` has no timeout parameter in this Starlette
    version, so a caller who wants "wait, but not forever" cannot ask it
    directly. A `concurrent.futures.ThreadPoolExecutor` looks like the
    answer but is not safe here: its `atexit` handler joins every worker at
    interpreter shutdown, so if the underlying `receive_text()` call never
    returns -- exactly what happens when the order pump is missing from
    `TickRelay.run`'s task list, since nothing ever closes the socket or
    sends the frame being waited for -- the *whole test process* hangs even
    after pytest has given up on this one test and moved on. A plain
    `daemon=True` thread carries no such handler: if it never finishes, it
    is simply abandoned when the process exits, and `thread.join(timeout=)`
    lets this function return `None` on schedule either way.
    """
    box: list[str] = []

    def _read() -> None:
        # A disconnect here just means "no frame" -- not a test error.
        with contextlib.suppress(Exception):
            box.append(socket.receive_text())

    thread = threading.Thread(target=_read, daemon=True)
    thread.start()
    thread.join(timeout=timeout)
    return box[0] if box else None


async def test_deleting_the_order_pump_from_run_fails_this_test_not_the_suite(
    ws_client: TestClient, redis_client: Redis
) -> None:
    """Proves the order relay is actually wired into `TickRelay.run`, not just

    correct in isolation -- M2b shipped a tick hook once whose entire
    production wiring could be deleted with a green suite, and plain
    `receive_text()` here would repeat that mistake in a worse form: with no
    `pytest-timeout` installed, a test that blocks forever on a frame that
    will now never arrive hangs the whole run rather than reporting a
    failure. Reading through `_receive_text_or_none`'s bounded daemon
    thread means that if `order_relay.pump(...)` is ever dropped from
    `run`'s task list, this test fails outright within its timeout instead.
    """
    user_id = _signup_user_id(ws_client, "wiring@example.com")

    with ws_client.websocket_connect("/api/v1/ws") as socket:
        assert json.loads(socket.receive_text())["type"] == "feed"

        await publish_order_update(redis_client, user_id=user_id, order=_order(id=55))

        text = _receive_text_or_none(socket)
        assert text is not None, "no order_update arrived -- is the order pump wired into run()?"
        message = json.loads(text)
        assert message["type"] == "order_update"
        assert message["order"]["id"] == 55


async def test_a_malformed_order_channel_payload_does_not_kill_the_connection(
    ws_client: TestClient, redis_client: Redis
) -> None:
    """A non-JSON frame on `ORDER_CHANNEL` must be dropped, not crash the pump.

    `OrderRelay.pump` sits in `TickRelay.run`'s task list alongside the tick
    pump and heartbeat, so an uncaught `JSONDecodeError` there ends that
    task, which ends `run` (`asyncio.wait(..., FIRST_COMPLETED)`), which
    tears down -- and closes -- the *whole* connection, not just order
    events. Publishing directly (bypassing `publish_order_update`, which
    can only ever emit valid JSON) is the only way to get a malformed frame
    onto the real channel. The bounded read below is what proves the pump
    is still looping afterwards, rather than merely having failed to crash
    on this one message before silently wedging.
    """
    user_id = _signup_user_id(ws_client, "resilient@example.com")

    with ws_client.websocket_connect("/api/v1/ws") as socket:
        assert json.loads(socket.receive_text())["type"] == "feed"

        await redis_client.publish(ORDER_CHANNEL, "not valid json {{{")
        await publish_order_update(redis_client, user_id=user_id, order=_order(id=66))

        text = _receive_text_or_none(socket)
        assert text is not None, "connection died (or wedged) after a malformed payload"
        message = json.loads(text)
        assert message["type"] == "order_update"
        assert message["order"]["id"] == 66
