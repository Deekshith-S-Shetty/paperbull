import json
from collections.abc import AsyncIterator, Callable, Iterable, Sequence
from dataclasses import dataclass
from itertools import batched
from typing import Any, Literal
from uuid import uuid4

from paperbull.market_data.sources.protocols import SourceUnavailable
from paperbull.market_data.upstox.feed_decode import FeedMessage, decode_feed
from paperbull.platform.clock import Clock

FEED_URL = "wss://api.upstox.com/v3/feed/market-data-feed"


@dataclass(frozen=True)
class FeedConfig:
    token: str
    url: str = FEED_URL
    mode: str = "ltpc"
    max_keys: int = 2000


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
            async for payload in live:
                yield decode_feed(payload, source=self.name)
                wanted = keys()
                added, removed = wanted - subscribed, subscribed - wanted
                if added:
                    await self._send(live, "sub", added)
                if removed:
                    await self._send(live, "unsub", removed)
                subscribed = wanted
