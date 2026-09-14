from datetime import UTC, datetime, timedelta

import pytest

from paperbull.platform.clock import IST, FakeClock, SystemClock


def test_system_clock_returns_aware_utc() -> None:
    now = SystemClock().now()
    assert now.tzinfo is not None
    assert now.utcoffset() == timedelta(0)


def test_fake_clock_normalises_to_utc() -> None:
    clock = FakeClock(datetime(2026, 9, 15, 9, 15, tzinfo=IST))
    assert clock.now() == datetime(2026, 9, 15, 3, 45, tzinfo=UTC)
    assert clock.now().tzinfo == UTC


def test_fake_clock_set_and_advance() -> None:
    clock = FakeClock(datetime(2026, 9, 15, 3, 45, tzinfo=UTC))
    clock.advance(timedelta(minutes=30))
    assert clock.now() == datetime(2026, 9, 15, 4, 15, tzinfo=UTC)
    clock.set(datetime(2026, 9, 16, 10, 0, tzinfo=IST))
    assert clock.now() == datetime(2026, 9, 16, 4, 30, tzinfo=UTC)


def test_fake_clock_rejects_naive() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        FakeClock(datetime(2026, 9, 15, 9, 15))
