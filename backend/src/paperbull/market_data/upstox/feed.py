import asyncio
import json
from collections.abc import AsyncIterator, Callable, Iterable, Sequence
from dataclasses import dataclass, field
from itertools import batched
from typing import Any, Literal
from uuid import uuid4

from paperbull.market_data.sources.protocols import SourceUnavailable
from paperbull.market_data.upstox.feed_decode import FeedMessage, decode_feed
from paperbull.platform.clock import Clock

FEED_URL = "wss://api.upstox.com/v3/feed/market-data-feed"


@dataclass(frozen=True)
class FeedConfig:
    # repr=False: this value is a live broker credential. It belongs only in
    # the Authorization header -- never in a log line via `%r`/`repr()`.
    token: str = field(repr=False)
    url: str = FEED_URL
    mode: str = "ltpc"
    max_keys: int = 2000
    idle_timeout: float = 5.0


def subscription_frame(method: str, mode: str, keys: Sequence[str], guid: str) -> bytes:
    body = {"guid": guid, "method": method, "data": {"mode": mode, "instrumentKeys": list(keys)}}
    return json.dumps(body).encode()


class UpstoxFeed:
    name = "upstox_ws"
    mode: Literal["live"] = "live"

    def __init__(
        self,
        config: FeedConfig,
        *,
        clock: Clock,
        connect: Callable[..., Any] | None = None,
        guid: Callable[[], str] = lambda: uuid4().hex,
    ) -> None:
        self._config = config
        self._clock = clock
        self._connect = connect
        self._guid = guid

    def _connector(self) -> Callable[..., Any]:
        if self._connect is not None:
            return self._connect
        from websockets.asyncio.client import connect  # imported lazily

        return connect

    async def _send(self, socket: Any, method: str, keys: Iterable[str]) -> None:
        for chunk in batched(sorted(keys), self._config.max_keys):
            await socket.send(
                subscription_frame(method, self._config.mode, list(chunk), self._guid())
            )

    async def _resubscribe(
        self, live: Any, keys: Callable[[], set[str]], subscribed: set[str]
    ) -> set[str]:
        """Diff `keys()` against `subscribed` and send `sub`/`unsub` for the difference.

        Shared by the message path and the idle path so the two can never diverge.
        """
        wanted = keys()
        added, removed = wanted - subscribed, subscribed - wanted
        if added:
            await self._send(live, "sub", added)
        if removed:
            await self._send(live, "unsub", removed)
        return wanted

    async def stream(self, keys: Callable[[], set[str]]) -> AsyncIterator[FeedMessage]:
        if not self._config.token:
            raise SourceUnavailable("upstox token not configured")
        connector = self._connector()
        socket = connector(
            self._config.url,
            additional_headers={"Authorization": f"Bearer {self._config.token}", "Accept": "*/*"},
        )
        async with socket as live:
            subscribed = set(keys())
            if subscribed:
                await self._send(live, "sub", subscribed)
            iterator = aiter(live)
            while True:
                try:
                    payload = await asyncio.wait_for(
                        anext(iterator), timeout=self._config.idle_timeout
                    )
                except TimeoutError:
                    # No message arrived within idle_timeout. Nothing to yield,
                    # but the interest set may have changed while we waited --
                    # re-check it now instead of only after the next message,
                    # otherwise a feed with an empty (or now-empty) interest set
                    # would never subscribe to newly-added keys.
                    subscribed = await self._resubscribe(live, keys, subscribed)
                    continue
                except StopAsyncIteration:
                    break
                yield decode_feed(payload, source=self.name)
                subscribed = await self._resubscribe(live, keys, subscribed)
