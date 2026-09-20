from datetime import UTC, datetime
from decimal import Decimal

from paperbull.market_data.upstox import feed_pb2
from paperbull.market_data.upstox.feed_decode import decode_feed

RELIANCE = "NSE_EQ|INE002A01018"
TS_MS = 1789119900000  # 2026-09-11T09:45:00Z


def ltpc_payload() -> bytes:
    response = feed_pb2.FeedResponse()
    response.type = feed_pb2.live_feed
    feed = response.feeds[RELIANCE]
    feed.ltpc.ltp = 1257.5
    feed.ltpc.ltt = TS_MS
    feed.ltpc.ltq = 12
    feed.ltpc.cp = 1274.0
    response.currentTs = TS_MS
    return response.SerializeToString()


def full_payload() -> bytes:
    response = feed_pb2.FeedResponse()
    response.type = feed_pb2.initial_feed
    feed = response.feeds[RELIANCE]
    feed.fullFeed.marketFF.ltpc.ltp = 1266.0
    feed.fullFeed.marketFF.ltpc.ltt = TS_MS
    feed.fullFeed.marketFF.ltpc.cp = 1274.0
    feed.fullFeed.marketFF.vtt = 8777736
    return response.SerializeToString()


def market_info_payload(status: "feed_pb2.MarketStatus.ValueType") -> bytes:
    response = feed_pb2.FeedResponse()
    response.type = feed_pb2.market_info
    response.marketInfo.segmentStatus["NSE_EQ"] = status
    return response.SerializeToString()


def test_decodes_ltpc_ticks() -> None:
    message = decode_feed(ltpc_payload(), source="upstox_ws")
    assert message.kind == "live"
    assert message.market_open is None
    [tick] = message.ticks
    assert tick.upstox_key == RELIANCE
    assert tick.last_price == Decimal("1257.5")
    assert tick.close_price == Decimal("1274")
    assert tick.ts == datetime(2026, 9, 11, 9, 45, tzinfo=UTC)
    assert tick.source == "upstox_ws"


def test_decodes_full_feed_with_volume() -> None:
    message = decode_feed(full_payload(), source="upstox_ws")
    assert message.kind == "initial"
    [tick] = message.ticks
    assert tick.last_price == Decimal("1266") and tick.volume == 8777736


def test_market_info_reports_session_state() -> None:
    open_message = decode_feed(market_info_payload(feed_pb2.NORMAL_OPEN), source="upstox_ws")
    assert open_message.market_open is True
    closed = decode_feed(market_info_payload(feed_pb2.NORMAL_CLOSE), source="upstox_ws")
    assert closed.market_open is False and closed.ticks == []
