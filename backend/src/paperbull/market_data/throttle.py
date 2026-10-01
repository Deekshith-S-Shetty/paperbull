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

    def __post_init__(self) -> None:
        if self.requests <= 0:
            # This guard exists specifically so the throttle cannot trip
            # Upstox's own rate limiting -- silently treating a non-positive
            # value as "no limit" would hand an operator's typo (or a
            # deliberate but wrong attempt to "disable" a window) an
            # *unlimited* request rate to the broker, which is the exact
            # failure this class exists to prevent. Fail loud instead: a
            # caller who genuinely wants "effectively unlimited" should pass
            # a very large `requests` value, not zero or a negative number.
            raise ValueError(
                f"RateLimit requires requests > 0 (got {self.requests} for the "
                f"{self.per_seconds}s window); use a very large number instead "
                "of 0 to mean 'effectively unlimited' -- 0 would disable rate "
                "limiting entirely, not just this window."
            )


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
                # Unreachable via the public API -- `RateLimit.__post_init__`
                # rejects this -- but kept as defence in depth: without it,
                # `len(hits) >= limit.requests` would be True even for an
                # empty deque, making `hits[0]` raise IndexError.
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
        # The `limit.requests > 0` filter is unreachable via the public API
        # -- `RateLimit.__post_init__` rejects a non-positive value -- but is
        # kept as defence in depth: without it this would divide by zero, and
        # `max()` on an empty sequence (every limit filtered out) would raise
        # instead of returning "no floor imposed".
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
    # Named so a misconfigured `.env` value fails with the env var it came
    # from, not an opaque "RateLimit requires requests > 0" deep inside
    # streamer startup with no clue which of the three settings is at fault.
    windows = (
        ("PAPERBULL_UPSTOX_RATE_PER_SECOND", settings.upstox_rate_per_second, 1.0),
        ("PAPERBULL_UPSTOX_RATE_PER_MINUTE", settings.upstox_rate_per_minute, 60.0),
        ("PAPERBULL_UPSTOX_RATE_PER_HALF_HOUR", settings.upstox_rate_per_half_hour, 1800.0),
    )
    limits = []
    for env_name, requests, per_seconds in windows:
        try:
            limits.append(RateLimit(requests=requests, per_seconds=per_seconds))
        except ValueError as exc:
            raise ValueError(f"{env_name}={requests} is invalid: {exc}") from exc
    return limits
