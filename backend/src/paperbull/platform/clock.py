from datetime import UTC, datetime, timedelta
from typing import Protocol
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")


class Clock(Protocol):
    def now(self) -> datetime: ...


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(UTC)


def _to_utc(at: datetime) -> datetime:
    if at.tzinfo is None:
        raise ValueError("FakeClock requires timezone-aware datetimes")
    return at.astimezone(UTC)


class FakeClock:
    def __init__(self, start: datetime) -> None:
        self._now = _to_utc(start)

    def now(self) -> datetime:
        return self._now

    def set(self, at: datetime) -> None:
        self._now = _to_utc(at)

    def advance(self, delta: timedelta) -> None:
        self._now += delta
