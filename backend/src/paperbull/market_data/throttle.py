import asyncio
from collections import deque
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass

from paperbull.config import Settings
from paperbull.platform.clock import Clock


@dataclass(frozen=True)
class RateLimit:
    """At most `requests` calls in any `per_seconds` sliding window."""

    requests: int
    per_seconds: float


class Throttle:
    """Sliding-window rate limiter for an outbound API.

    Deliberately client-side and conservative: the upstream limits are not
    published at a stable URL, so we stay well inside plausible ones rather
    than discovering them through 429s.
    """

    def __init__(
        self,
        limits: Sequence[RateLimit],
        clock: Clock,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._limits = list(limits)
        self._clock = clock
        self._sleep = sleep
        self._hits: dict[float, deque[float]] = {
            limit.per_seconds: deque() for limit in self._limits
        }

    def _prune(self, now: float) -> None:
        for limit in self._limits:
            hits = self._hits[limit.per_seconds]
            while hits and now - hits[0] >= limit.per_seconds:
                hits.popleft()

    def _wait_for(self, now: float) -> float:
        """Seconds until one more request fits in every window (0 if it already does)."""
        wait = 0.0
        for limit in self._limits:
            if limit.requests <= 0:
                # A non-positive `requests` means this window imposes no
                # limit at all (see `sustainable_interval` for why this
                # reading was chosen over rejecting the value outright).
                # `len(hits) >= limit.requests` would otherwise be true even
                # for an empty deque, making `hits[0]` raise IndexError.
                continue
            hits = self._hits[limit.per_seconds]
            if len(hits) >= limit.requests:
                wait = max(wait, limit.per_seconds - (now - hits[0]))
        return wait

    async def acquire(self) -> None:
        while True:
            now = self._clock.now().timestamp()
            self._prune(now)
            wait = self._wait_for(now)
            if wait <= 0:
                for limit in self._limits:
                    self._hits[limit.per_seconds].append(now)
                return
            await self._sleep(wait)

    def sustainable_interval(self, requests_per_cycle: int) -> float:
        if requests_per_cycle <= 0:
            return 0.0
        # `RateLimit(requests=0, ...)` is treated as "this window imposes no
        # limit" rather than rejected at construction: `PAPERBULL_UPSTOX_RATE_
        # PER_SECOND=0` is a natural way for an operator to try to disable a
        # window, and this makes that actually happen instead of crashing the
        # streamer (division by zero here, IndexError in `_wait_for`). A
        # limit with no positive-requests windows at all imposes no floor.
        intervals = [
            requests_per_cycle * limit.per_seconds / limit.requests
            for limit in self._limits
            if limit.requests > 0
        ]
        return max(intervals, default=0.0)

    def in_flight_window(self) -> dict[float, int]:
        self._prune(self._clock.now().timestamp())
        return {window: len(hits) for window, hits in self._hits.items()}


def upstox_limits(settings: Settings) -> list[RateLimit]:
    return [
        RateLimit(requests=settings.upstox_rate_per_second, per_seconds=1.0),
        RateLimit(requests=settings.upstox_rate_per_minute, per_seconds=60.0),
        RateLimit(requests=settings.upstox_rate_per_half_hour, per_seconds=1800.0),
    ]
