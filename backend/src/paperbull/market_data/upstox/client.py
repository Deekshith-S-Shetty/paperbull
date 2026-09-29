import asyncio
import math
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from itertools import batched
from types import TracebackType
from typing import Any, Self

import httpx

from paperbull.market_data.sources.protocols import IntradayCandle, SourceUnavailable
from paperbull.market_data.throttle import Throttle
from paperbull.platform.clock import IST, Clock

_UNITS: dict[str, tuple[str, int]] = {"1m": ("minutes", 1), "1d": ("days", 1)}
_MAX_RETRY_AFTER = 60.0


class UpstoxError(Exception):
    pass


def _retry_after(response: httpx.Response) -> float:
    raw = response.headers.get("Retry-After", "")
    try:
        seconds = float(raw)
    except ValueError:
        seconds = 1.0
    # `float("nan")` parses without raising, and every comparison against nan
    # is False -- so `min(max(nan, 0.0), 60.0)` returns nan unchanged, the cap
    # silently does not apply, and sleeping for nan can schedule a callback
    # that never fires, wedging the client indefinitely. `inf` has the same
    # failure mode in `max` (though not `min`), so reject every non-finite
    # value the same way as an unparseable header.
    if not math.isfinite(seconds):
        seconds = 1.0
    return min(max(seconds, 0.0), _MAX_RETRY_AFTER)


@dataclass(frozen=True)
class UpstoxQuote:
    instrument_key: str
    last_price: Decimal
    close_price: Decimal | None
    volume: int | None


def _decimal(value: Any) -> Decimal:
    return Decimal(str(value))


def _message(payload: Any) -> str:
    errors = payload.get("errors") if isinstance(payload, dict) else None
    if isinstance(errors, list) and errors and isinstance(errors[0], dict):
        return str(errors[0].get("message") or errors[0])
    return "upstox request failed"


def _naive_to_utc(dt: datetime) -> datetime:
    """Convert a datetime to UTC, treating naive datetimes as IST."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=IST).astimezone(UTC)
    return dt.astimezone(UTC)


class UpstoxClient:
    def __init__(
        self,
        token: str,
        *,
        base_url: str = "https://api.upstox.com",
        max_keys_per_request: int = 500,
        throttle: Throttle | None = None,
        clock: Clock | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        max_retries: int = 2,
    ) -> None:
        self._token = token
        self._base_url = base_url.rstrip("/")
        self._max_keys = max_keys_per_request
        self._throttle = throttle
        self._clock = clock
        self._sleep = sleep
        self._max_retries = max_retries
        self._client: httpx.AsyncClient | None = None

    @property
    def enabled(self) -> bool:
        return bool(self._token)

    def _new_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            timeout=15.0,
            headers={
                "Authorization": f"Bearer {self._token}",
                "Accept": "application/json",
            },
        )

    async def __aenter__(self) -> Self:
        self._client = self._new_client()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if self._client is not None:
            await self._client.aclose()

    async def _get(self, path: str, params: dict[str, str] | None = None) -> Any:
        if not self.enabled:
            raise SourceUnavailable("upstox token not configured")
        if self._client is None:
            # Long-lived callers (the streamer) hold a UpstoxClient without
            # `async with` since it must outlive any single request; create
            # the httpx client lazily on first use instead of requiring the
            # context-manager protocol. `__aenter__` shares this same
            # construction so Task 5's `async with` callers are unaffected.
            self._client = self._new_client()
        for attempt in range(self._max_retries + 1):
            if self._throttle is not None:
                await self._throttle.acquire()
            response = await self._client.get(f"{self._base_url}{path}", params=params)
            if response.status_code == 429:
                if attempt == self._max_retries:
                    raise UpstoxError("upstox rate limit reached")
                await self._sleep(_retry_after(response))
                continue
            if response.status_code in (401, 403):
                raise UpstoxError(_message(response.json()))
            response.raise_for_status()
            payload = response.json()
            if isinstance(payload, dict) and payload.get("status") == "error":
                raise UpstoxError(_message(payload))
            return payload
        raise UpstoxError("upstox rate limit reached")  # unreachable; satisfies the type checker

    async def ltp(self, keys: Sequence[str]) -> dict[str, UpstoxQuote]:
        if not self.enabled:
            raise SourceUnavailable("upstox token not configured")
        quotes: dict[str, UpstoxQuote] = {}
        for chunk in batched(keys, self._max_keys):
            payload = await self._get("/v3/market-quote/ltp", {"instrument_key": ",".join(chunk)})
            data = payload.get("data", {}) if isinstance(payload, dict) else {}
            for entry in data.values():
                key = str(entry.get("instrument_token") or "")
                if not key:
                    continue
                quotes[key] = UpstoxQuote(
                    instrument_key=key,
                    last_price=_decimal(entry["last_price"]),
                    close_price=_decimal(entry["cp"]) if entry.get("cp") is not None else None,
                    volume=int(entry["volume"]) if entry.get("volume") is not None else None,
                )
        return quotes

    async def candles(
        self, upstox_key: str, interval: str, start: date, end: date
    ) -> list[IntradayCandle]:
        unit, size = _UNITS[interval]
        payload = await self._get(
            f"/v3/historical-candle/{upstox_key}/{unit}/{size}/{end:%Y-%m-%d}/{start:%Y-%m-%d}"
        )
        rows = payload.get("data", {}).get("candles", []) if isinstance(payload, dict) else []
        candles = [
            IntradayCandle(
                ts=_naive_to_utc(datetime.fromisoformat(str(row[0]))),
                open=_decimal(row[1]),
                high=_decimal(row[2]),
                low=_decimal(row[3]),
                close=_decimal(row[4]),
                volume=int(row[5]),
            )
            for row in rows
        ]
        return sorted(candles, key=lambda candle: candle.ts)
