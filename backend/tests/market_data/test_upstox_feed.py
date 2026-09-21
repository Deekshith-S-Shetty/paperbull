import asyncio
import contextlib
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest

from paperbull.market_data.sources.protocols import SourceUnavailable
from paperbull.market_data.upstox import feed_pb2
from paperbull.market_data.upstox.feed import FeedConfig, UpstoxFeed, subscription_frame
from paperbull.platform.clock import FakeClock
from tests.market_data.test_feed_decode import full_payload, ltpc_payload, market_info_payload

CLOCK = FakeClock(datetime(2026, 9, 11, 9, 45, tzinfo=UTC))
RELIANCE = "NSE_EQ|INE002A01018"
INFY = "NSE_EQ|INE009A01021"


class FakeSocket:
    def __init__(self, messages: list[bytes]) -> None:
        self.messages = messages
        self.sent: list[dict[str, Any]] = []
        self.closed = False

    async def send(self, payload: bytes) -> None:
        self.sent.append(json.loads(payload.decode()))

    def __aiter__(self) -> AsyncIterator[bytes]:
        async def gen() -> AsyncIterator[bytes]:
            for message in self.messages:
                yield message

        return gen()

    async def close(self) -> None:
        self.closed = True

    async def __aenter__(self) -> "FakeSocket":
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()


def fake_connect(socket: FakeSocket):  # type: ignore[no-untyped-def]
    def connect(url: str, **kwargs: Any) -> FakeSocket:
        socket.url = url  # type: ignore[attr-defined]
        socket.headers = kwargs.get("additional_headers")  # type: ignore[attr-defined]
        return socket

    return connect


class IdleSocket:
    """A live connection that never has a message to deliver.

    Unlike `FakeSocket`, `__anext__` is a plain coroutine method rather than an
    async-generator-backed iterator, so cancelling it (as `asyncio.wait_for`
    does on every idle timeout) never corrupts iterator state -- each call just
    starts a fresh, independent wait, matching how a real socket's `recv()` is
    safe to cancel.
    """

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.closed = False

    async def send(self, payload: bytes) -> None:
        self.sent.append(json.loads(payload.decode()))

    def __aiter__(self) -> "IdleSocket":
        return self

    async def __anext__(self) -> bytes:
        await asyncio.sleep(3600)
        raise AssertionError("unreachable")  # pragma: no cover

    async def close(self) -> None:
        self.closed = True

    async def __aenter__(self) -> "IdleSocket":
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()


def test_feed_config_repr_hides_token() -> None:
    assert "secret" not in repr(FeedConfig(token="secret"))


def test_subscription_frame_is_binary_json() -> None:
    frame = subscription_frame("sub", "ltpc", [RELIANCE], "guid-1")
    assert isinstance(frame, bytes)
    assert json.loads(frame.decode()) == {
        "guid": "guid-1",
        "method": "sub",
        "data": {"mode": "ltpc", "instrumentKeys": [RELIANCE]},
    }


async def test_disabled_without_a_token() -> None:
    feed = UpstoxFeed(FeedConfig(token=""), clock=CLOCK)
    with pytest.raises(SourceUnavailable, match="token"):
        async for _ in feed.stream(lambda: {RELIANCE}):
            pass


async def test_subscribes_then_yields_decoded_messages() -> None:
    socket = FakeSocket([market_info_payload(feed_pb2.NORMAL_OPEN), ltpc_payload(), full_payload()])
    feed = UpstoxFeed(
        FeedConfig(token="tok"), connect=fake_connect(socket), clock=CLOCK, guid=lambda: "guid-1"
    )
    messages = [message async for message in feed.stream(lambda: {RELIANCE})]

    assert socket.headers["Authorization"] == "Bearer tok"
    assert socket.sent[0] == {
        "guid": "guid-1",
        "method": "sub",
        "data": {"mode": "ltpc", "instrumentKeys": [RELIANCE]},
    }
    assert [m.kind for m in messages] == ["market_info", "live", "initial"]
    assert messages[0].market_open is True
    assert messages[1].ticks[0].upstox_key == RELIANCE


async def test_subscription_follows_the_interest_set() -> None:
    socket = FakeSocket([ltpc_payload(), ltpc_payload()])
    wanted = {RELIANCE}

    def keys() -> set[str]:
        return set(wanted)

    feed = UpstoxFeed(
        FeedConfig(token="tok"), connect=fake_connect(socket), clock=CLOCK, guid=lambda: "guid-1"
    )
    stream = feed.stream(keys)
    await anext(stream)
    wanted.add(INFY)
    wanted.discard(RELIANCE)
    await anext(stream)
    await stream.aclose()

    methods = [(frame["method"], frame["data"]["instrumentKeys"]) for frame in socket.sent]
    assert methods[0] == ("sub", [RELIANCE])
    assert ("sub", [INFY]) in methods
    assert ("unsub", [RELIANCE]) in methods
    assert socket.closed is True


async def test_resubscribes_while_idle_with_no_messages_ever_arriving() -> None:
    socket = IdleSocket()
    wanted: set[str] = set()

    def keys() -> set[str]:
        return set(wanted)

    feed = UpstoxFeed(
        FeedConfig(token="tok", idle_timeout=0.01),
        connect=fake_connect(socket),  # type: ignore[arg-type]
        clock=CLOCK,
        guid=lambda: "guid-1",
    )
    stream = feed.stream(keys)
    driver = asyncio.ensure_future(anext(stream))
    try:
        await asyncio.sleep(0.05)  # let several idle timeouts elapse with an empty interest set
        wanted.add(RELIANCE)
        await asyncio.sleep(0.05)  # let an idle timeout pick up the newly-added key
    finally:
        driver.cancel()
        with contextlib.suppress(BaseException):
            await driver
        with contextlib.suppress(BaseException):
            await stream.aclose()

    methods = [(frame["method"], frame["data"]["instrumentKeys"]) for frame in socket.sent]
    assert ("sub", [RELIANCE]) in methods
    assert socket.sent  # a sub frame was sent even though no message ever arrived
