from datetime import UTC, date, datetime
from decimal import Decimal

import httpx
import pytest
import respx

from paperbull.market_data.sources.protocols import SourceUnavailable
from paperbull.market_data.throttle import RateLimit, Throttle
from paperbull.market_data.upstox.client import UpstoxClient, UpstoxError
from paperbull.platform.clock import FakeClock
from tests.market_data.test_throttle import AdvancingSleep

BASE = "https://api.upstox.com"
RELIANCE = "NSE_EQ|INE002A01018"
INFY = "NSE_EQ|INE009A01021"


async def test_disabled_client_reports_unavailable() -> None:
    async with UpstoxClient("") as client:
        assert client.enabled is False
        with pytest.raises(SourceUnavailable, match="token"):
            await client.ltp([RELIANCE])


@respx.mock
async def test_ltp_batches_and_keys_by_instrument_token() -> None:
    route = respx.get(f"{BASE}/v3/market-quote/ltp").mock(
        return_value=httpx.Response(
            200,
            json={
                "status": "success",
                "data": {
                    "NSE_EQ:RELIANCE": {
                        "last_price": 1257.5,
                        "instrument_token": RELIANCE,
                        "ltq": 12,
                        "volume": 8777736,
                        "cp": 1274.0,
                    },
                    "NSE_EQ:INFY": {
                        "last_price": 1037.7,
                        "instrument_token": INFY,
                        "ltq": 3,
                        "volume": 6168088,
                        "cp": 1036.5,
                    },
                },
            },
        )
    )
    async with UpstoxClient("token") as client:
        quotes = await client.ltp([RELIANCE, INFY])
    assert set(quotes) == {RELIANCE, INFY}
    assert quotes[RELIANCE].last_price == Decimal("1257.5")
    assert quotes[RELIANCE].close_price == Decimal("1274.0")
    assert quotes[RELIANCE].volume == 8777736
    sent = route.calls[0].request
    assert sent.url.params["instrument_key"] == f"{RELIANCE},{INFY}"
    assert sent.headers["Authorization"] == "Bearer token"
    assert sent.headers["Accept"] == "application/json"


@respx.mock
async def test_ltp_splits_large_requests() -> None:
    route = respx.get(f"{BASE}/v3/market-quote/ltp").mock(
        return_value=httpx.Response(200, json={"status": "success", "data": {}})
    )
    async with UpstoxClient("token", max_keys_per_request=2) as client:
        await client.ltp([RELIANCE, INFY, "NSE_EQ|INE748C01038"])
    assert route.call_count == 2


@respx.mock
async def test_candles_are_returned_oldest_first() -> None:
    respx.get(f"{BASE}/v3/historical-candle/{RELIANCE}/minutes/1/2026-09-11/2026-09-11").mock(
        return_value=httpx.Response(
            200,
            json={
                "status": "success",
                "data": {
                    "candles": [
                        ["2026-09-11T15:29:00+05:30", 1258.0, 1258.5, 1257.0, 1257.5, 12000, 0],
                        ["2026-09-11T09:15:00+05:30", 1267.0, 1267.4, 1265.0, 1266.0, 30000, 0],
                    ]
                },
            },
        )
    )
    async with UpstoxClient("token") as client:
        candles = await client.candles(RELIANCE, "1m", date(2026, 9, 11), date(2026, 9, 11))
    assert [c.ts for c in candles] == [
        datetime(2026, 9, 11, 3, 45, tzinfo=UTC),
        datetime(2026, 9, 11, 9, 59, tzinfo=UTC),
    ]
    assert candles[0].open == Decimal("1267.0") and candles[0].volume == 30000
    assert candles[-1].close == Decimal("1257.5")


@respx.mock
async def test_auth_failure_raises_upstox_error() -> None:
    respx.get(f"{BASE}/v3/market-quote/ltp").mock(
        return_value=httpx.Response(
            401,
            json={
                "status": "error",
                "errors": [{"message": "Invalid token", "errorCode": "UDAPI100050"}],
            },
        )
    )
    async with UpstoxClient("token") as client:
        with pytest.raises(UpstoxError, match="Invalid token"):
            await client.ltp([RELIANCE])


@respx.mock
async def test_naive_candle_timestamps_are_treated_as_ist() -> None:
    """Naive timestamps (without offset) should be interpreted as IST, not server timezone."""
    respx.get(f"{BASE}/v3/historical-candle/{RELIANCE}/minutes/1/2026-09-11/2026-09-11").mock(
        return_value=httpx.Response(
            200,
            json={
                "status": "success",
                "data": {
                    "candles": [
                        # Naive timestamp: no +05:30 offset
                        ["2026-09-11T09:15:00", 1267.0, 1267.4, 1265.0, 1266.0, 30000, 0],
                    ]
                },
            },
        )
    )
    async with UpstoxClient("token") as client:
        candles = await client.candles(RELIANCE, "1m", date(2026, 9, 11), date(2026, 9, 11))
    # 09:15:00 IST = 03:45:00 UTC
    assert candles[0].ts == datetime(2026, 9, 11, 3, 45, tzinfo=UTC)


async def test_every_request_passes_through_the_throttle() -> None:
    clock = FakeClock(datetime(2026, 9, 28, 4, 0, tzinfo=UTC))
    throttle = Throttle(
        [RateLimit(requests=1, per_seconds=1.0)], clock, sleep=AdvancingSleep(clock)
    )
    with respx.mock:
        respx.get(f"{BASE}/v3/market-quote/ltp").mock(
            return_value=httpx.Response(200, json={"status": "success", "data": {}})
        )
        async with UpstoxClient("token", throttle=throttle) as client:
            await client.ltp([RELIANCE])
            await client.ltp([INFY])
    # Two requests, one per second allowed: the second had to wait.
    assert throttle.in_flight_window() == {1.0: 1}


@respx.mock
async def test_a_429_is_retried_after_retry_after_then_succeeds() -> None:
    clock = FakeClock(datetime(2026, 9, 28, 4, 0, tzinfo=UTC))
    sleep = AdvancingSleep(clock)
    route = respx.get(f"{BASE}/v3/market-quote/ltp")
    route.side_effect = [
        httpx.Response(429, headers={"Retry-After": "3"}, json={"status": "error"}),
        httpx.Response(200, json={"status": "success", "data": {}}),
    ]
    async with UpstoxClient("token", clock=clock, sleep=sleep) as client:
        assert await client.ltp([RELIANCE]) == {}
    assert sleep.slept == [pytest.approx(3.0)]
    assert route.call_count == 2


@respx.mock
async def test_a_persistent_429_raises_after_the_retry_budget() -> None:
    clock = FakeClock(datetime(2026, 9, 28, 4, 0, tzinfo=UTC))
    respx.get(f"{BASE}/v3/market-quote/ltp").mock(
        return_value=httpx.Response(429, headers={"Retry-After": "1"}, json={"status": "error"})
    )
    async with UpstoxClient(
        "token", clock=clock, sleep=AdvancingSleep(clock), max_retries=2
    ) as client:
        with pytest.raises(UpstoxError, match="rate limit"):
            await client.ltp([RELIANCE])


@respx.mock
async def test_a_missing_or_absurd_retry_after_is_capped() -> None:
    clock = FakeClock(datetime(2026, 9, 28, 4, 0, tzinfo=UTC))
    sleep = AdvancingSleep(clock)
    route = respx.get(f"{BASE}/v3/market-quote/ltp")
    route.side_effect = [
        httpx.Response(429, headers={"Retry-After": "99999"}, json={"status": "error"}),
        httpx.Response(200, json={"status": "success", "data": {}}),
    ]
    async with UpstoxClient("token", clock=clock, sleep=sleep) as client:
        await client.ltp([RELIANCE])
    assert sleep.slept == [pytest.approx(60.0)]


@respx.mock
async def test_a_nan_retry_after_falls_back_to_the_default() -> None:
    """`float("nan")` parses without raising, and every nan comparison is False,

    so `min(max(nan, 0.0), 60.0)` used to return nan unchanged -- the 60s cap
    silently did not apply, and sleeping for nan could wedge the client
    indefinitely instead of merely being capped like an absurd numeric value.
    """
    clock = FakeClock(datetime(2026, 9, 28, 4, 0, tzinfo=UTC))
    sleep = AdvancingSleep(clock)
    route = respx.get(f"{BASE}/v3/market-quote/ltp")
    route.side_effect = [
        httpx.Response(429, headers={"Retry-After": "nan"}, json={"status": "error"}),
        httpx.Response(200, json={"status": "success", "data": {}}),
    ]
    async with UpstoxClient("token", clock=clock, sleep=sleep) as client:
        await client.ltp([RELIANCE])
    assert sleep.slept == [pytest.approx(1.0)]
