from datetime import UTC, datetime, timedelta

import pytest

from paperbull.config import Settings
from paperbull.market_data.throttle import RateLimit, Throttle, upstox_limits
from paperbull.platform.clock import FakeClock

START = datetime(2026, 9, 28, 4, 0, tzinfo=UTC)


class AdvancingSleep:
    """Stands in for asyncio.sleep: advances the fake clock instead of waiting."""

    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self.slept: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.clock.advance(timedelta(seconds=seconds))


async def test_requests_inside_the_limit_do_not_sleep() -> None:
    clock = FakeClock(START)
    sleep = AdvancingSleep(clock)
    throttle = Throttle([RateLimit(requests=3, per_seconds=1.0)], clock, sleep=sleep)
    for _ in range(3):
        await throttle.acquire()
    assert sleep.slept == []


async def test_the_fourth_request_waits_for_the_window_to_roll() -> None:
    clock = FakeClock(START)
    sleep = AdvancingSleep(clock)
    throttle = Throttle([RateLimit(requests=3, per_seconds=1.0)], clock, sleep=sleep)
    for _ in range(3):
        await throttle.acquire()
    await throttle.acquire()
    assert sleep.slept == [pytest.approx(1.0)]
    # The window has rolled, so the three old hits are gone and only the new one counts.
    assert throttle.in_flight_window() == {1.0: 1}


async def test_the_tightest_window_governs() -> None:
    clock = FakeClock(START)
    sleep = AdvancingSleep(clock)
    throttle = Throttle(
        [RateLimit(requests=10, per_seconds=1.0), RateLimit(requests=4, per_seconds=60.0)],
        clock,
        sleep=sleep,
    )
    for _ in range(4):
        await throttle.acquire()
    await throttle.acquire()
    # The per-second window had room; the per-minute window is what made us wait.
    assert sleep.slept == [pytest.approx(60.0)]


def test_sustainable_interval_is_set_by_the_most_restrictive_window() -> None:
    throttle = Throttle(
        [
            RateLimit(requests=10, per_seconds=1.0),
            RateLimit(requests=120, per_seconds=60.0),
            RateLimit(requests=800, per_seconds=1800.0),
        ],
        FakeClock(START),
    )
    # Six requests per cycle: 0.6s by the second-window, 3s by the minute-window,
    # 13.5s by the half-hour window -- the half-hour window wins.
    assert throttle.sustainable_interval(6) == pytest.approx(13.5)
    assert throttle.sustainable_interval(1) == pytest.approx(2.25)


def test_sustainable_interval_of_zero_requests_is_zero() -> None:
    throttle = Throttle([RateLimit(requests=10, per_seconds=1.0)], FakeClock(START))
    assert throttle.sustainable_interval(0) == 0.0


def test_a_zero_requests_limit_is_rejected_at_construction() -> None:
    """`requests=0` must fail loud, not fail open.

    Treating it as "this window imposes no limit" would hand an operator's
    typo (`PAPERBULL_UPSTOX_RATE_PER_SECOND=0`, most likely meaning "block
    this" or "clamp it") an *unlimited* request rate to Upstox -- the exact
    failure this guard exists to prevent. The error must name the offending
    window and say what to do instead.
    """
    with pytest.raises(ValueError, match=r"requests > 0.*1\.0s window.*large number"):
        RateLimit(requests=0, per_seconds=1.0)


def test_a_negative_requests_limit_is_rejected_at_construction() -> None:
    with pytest.raises(ValueError, match=r"requests > 0.*60\.0s window"):
        RateLimit(requests=-1, per_seconds=60.0)


def test_upstox_limits_names_the_offending_setting() -> None:
    """A zero in `.env` must surface as which setting is wrong, not an opaque

    'RateLimit requires requests > 0' with no clue which of the three windows
    caused it, deep inside streamer startup.
    """
    with pytest.raises(ValueError, match="PAPERBULL_UPSTOX_RATE_PER_SECOND=0"):
        upstox_limits(Settings(upstox_rate_per_second=0))
