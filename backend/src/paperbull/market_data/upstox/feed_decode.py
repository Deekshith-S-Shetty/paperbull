from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal

from paperbull.market_data.live.ticks import Tick
from paperbull.market_data.upstox import feed_pb2

_KINDS: dict[int, Literal["initial", "live", "market_info"]] = {
    feed_pb2.initial_feed: "initial",
    feed_pb2.live_feed: "live",
    feed_pb2.market_info: "market_info",
}


@dataclass(frozen=True)
class FeedMessage:
    kind: Literal["initial", "live", "market_info"]
    ticks: list[Tick]
    market_open: bool | None


def _decimal(value: float) -> Decimal:
    return Decimal(str(value))


def _tick(key: str, ltpc: Any, volume: int | None, source: str) -> Tick | None:
    if not ltpc.ltp or not ltpc.ltt:
        # A tick with no last price or no exchange timestamp is not a usable
        # priced observation. The decoder is pure and takes no clock, so a
        # missing `ltt` cannot be backfilled with a wall-clock fallback --
        # the tick is skipped instead.
        return None
    return Tick(
        upstox_key=key,
        last_price=_decimal(ltpc.ltp),
        close_price=_decimal(ltpc.cp) if ltpc.cp else None,
        volume=volume,
        ts=datetime.fromtimestamp(ltpc.ltt / 1000, UTC),
        source=source,
    )


def decode_feed(payload: bytes, *, source: str) -> FeedMessage:
    response = feed_pb2.FeedResponse()
    response.ParseFromString(payload)
    ticks: list[Tick] = []
    for key, feed in response.feeds.items():
        which = feed.WhichOneof("FeedUnion")
        if which == "ltpc":
            tick = _tick(key, feed.ltpc, None, source)
        elif which == "fullFeed":
            inner = feed.fullFeed.WhichOneof("FullFeedUnion")
            if inner == "marketFF":
                market_ff = feed.fullFeed.marketFF
                tick = _tick(key, market_ff.ltpc, market_ff.vtt or None, source)
            elif inner == "indexFF":
                tick = _tick(key, feed.fullFeed.indexFF.ltpc, None, source)
            else:
                tick = None
        elif which == "firstLevelWithGreeks":
            greeks = feed.firstLevelWithGreeks
            tick = _tick(key, greeks.ltpc, greeks.vtt or None, source)
        else:
            tick = None
        if tick is not None:
            ticks.append(tick)

    market_open: bool | None = None
    status = response.marketInfo.segmentStatus.get("NSE_EQ")
    if status is not None:
        market_open = status == feed_pb2.NORMAL_OPEN
    return FeedMessage(_KINDS.get(response.type, "live"), ticks, market_open)
