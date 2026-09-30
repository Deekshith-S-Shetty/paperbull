from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta

from paperbull.platform.clock import IST

REGULAR_OPEN = time(9, 15)
REGULAR_CLOSE = time(15, 30)
_MAX_SEARCH_DAYS = 366


@dataclass(frozen=True)
class CalendarDay:
    day: date
    is_trading: bool
    open_time: time | None = None
    close_time: time | None = None
    note: str = ""


@dataclass(frozen=True)
class Session:
    day: date
    opens_at: datetime
    closes_at: datetime


def _ist_to_utc(day: date, at: time) -> datetime:
    return datetime.combine(day, at, tzinfo=IST).astimezone(UTC)


class TradingCalendar:
    def __init__(self, overrides: Iterable[CalendarDay]) -> None:
        self._overrides = {o.day: o for o in overrides}

    def is_trading_day(self, day: date) -> bool:
        override = self._overrides.get(day)
        if override is not None:
            return override.is_trading
        return day.weekday() < 5

    def session(self, day: date) -> Session | None:
        if not self.is_trading_day(day):
            return None
        override = self._overrides.get(day)
        if override is None:
            open_t, close_t = REGULAR_OPEN, REGULAR_CLOSE
        elif override.open_time is None or override.close_time is None:
            return None  # special session announced without timings yet
        else:
            open_t, close_t = override.open_time, override.close_time
        return Session(day, _ist_to_utc(day, open_t), _ist_to_utc(day, close_t))

    def is_market_open(self, at: datetime) -> bool:
        if at.tzinfo is None:
            raise ValueError("TradingCalendar requires timezone-aware datetimes")
        s = self.session(at.astimezone(IST).date())
        return s is not None and s.opens_at <= at < s.closes_at

    def next_trading_day(self, after: date) -> date:
        return self._search(after, step=1)

    def previous_trading_day(self, before: date) -> date:
        return self._search(before, step=-1)

    def next_session_open(self, at: datetime) -> datetime:
        if at.tzinfo is None:
            raise ValueError("TradingCalendar requires timezone-aware datetimes")
        day = at.astimezone(IST).date()
        for offset in range(_MAX_SEARCH_DAYS + 1):
            s = self.session(day + timedelta(days=offset))
            if s is not None and s.opens_at >= at:
                return s.opens_at
        raise LookupError(f"no session opening within {_MAX_SEARCH_DAYS} days of {at}")

    def next_session_close(self, at: datetime) -> datetime:
        """The first session close strictly after `at`, skipping any trading

        day whose timings are announced-but-not-yet-known (`session()` is
        `None` even though `is_trading_day()` is true, e.g. a Muhurat session
        before NSE publishes its hours) -- `is_trading_day` alone is not
        enough to find a real close to expire an order at.
        """
        if at.tzinfo is None:
            raise ValueError("TradingCalendar requires timezone-aware datetimes")
        day = at.astimezone(IST).date()
        for offset in range(_MAX_SEARCH_DAYS + 1):
            s = self.session(day + timedelta(days=offset))
            if s is not None and s.closes_at > at:
                return s.closes_at
        raise LookupError(f"no session closing within {_MAX_SEARCH_DAYS} days of {at}")

    def _search(self, start: date, step: int) -> date:
        for offset in range(1, _MAX_SEARCH_DAYS + 1):
            candidate = start + timedelta(days=offset * step)
            if self.is_trading_day(candidate):
                return candidate
        raise LookupError(f"no trading day within {_MAX_SEARCH_DAYS} days of {start}")
