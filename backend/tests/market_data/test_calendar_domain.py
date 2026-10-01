from datetime import UTC, date, datetime, time, timedelta

import pytest
from hypothesis import given
from hypothesis import strategies as st

from paperbull.market_data.calendar.domain import CalendarDay, TradingCalendar
from paperbull.platform.clock import IST

HOLIDAYS_2026 = [
    CalendarDay(date(2026, 1, 26), False, note="Republic Day"),
    CalendarDay(date(2026, 3, 3), False, note="Holi"),
    CalendarDay(date(2026, 4, 3), False, note="Good Friday"),
]
MUHURAT_KNOWN = CalendarDay(date(2026, 11, 8), True, time(18, 0), time(19, 0), "Muhurat")
MUHURAT_UNKNOWN = CalendarDay(date(2026, 11, 8), True, note="Muhurat")


def ist(y: int, m: int, d: int, hh: int, mm: int, ss: int = 0) -> datetime:
    return datetime(y, m, d, hh, mm, ss, tzinfo=IST)


@pytest.fixture
def cal() -> TradingCalendar:
    return TradingCalendar([*HOLIDAYS_2026, MUHURAT_KNOWN])


def test_weekdays_trade_and_weekends_do_not(cal: TradingCalendar) -> None:
    assert cal.is_trading_day(date(2026, 9, 15))  # Tuesday
    assert not cal.is_trading_day(date(2026, 9, 19))  # Saturday
    assert not cal.is_trading_day(date(2026, 9, 20))  # Sunday


def test_holiday_is_closed(cal: TradingCalendar) -> None:
    assert not cal.is_trading_day(date(2026, 1, 26))
    assert cal.session(date(2026, 1, 26)) is None


def test_regular_session_times_in_utc(cal: TradingCalendar) -> None:
    s = cal.session(date(2026, 9, 15))
    assert s is not None
    assert s.opens_at == datetime(2026, 9, 15, 3, 45, tzinfo=UTC)
    assert s.closes_at == datetime(2026, 9, 15, 10, 0, tzinfo=UTC)


def test_special_session_on_sunday(cal: TradingCalendar) -> None:
    s = cal.session(date(2026, 11, 8))
    assert s is not None
    assert s.opens_at == ist(2026, 11, 8, 18, 0).astimezone(UTC)
    assert cal.is_market_open(ist(2026, 11, 8, 18, 30))


def test_special_session_without_timings_is_trading_but_never_open() -> None:
    cal = TradingCalendar([MUHURAT_UNKNOWN])
    assert cal.is_trading_day(date(2026, 11, 8))
    assert cal.session(date(2026, 11, 8)) is None
    assert not cal.is_market_open(ist(2026, 11, 8, 18, 30))


@pytest.mark.parametrize(
    ("at", "expected"),
    [
        (ist(2026, 9, 15, 9, 14, 59), False),
        (ist(2026, 9, 15, 9, 15, 0), True),
        (ist(2026, 9, 15, 15, 29, 59), True),
        (ist(2026, 9, 15, 15, 30, 0), False),
        (ist(2026, 9, 19, 11, 0, 0), False),
    ],
)
def test_is_market_open_boundaries(cal: TradingCalendar, at: datetime, expected: bool) -> None:
    assert cal.is_market_open(at) is expected


def test_is_market_open_accepts_utc_input(cal: TradingCalendar) -> None:
    assert cal.is_market_open(datetime(2026, 9, 15, 4, 0, tzinfo=UTC))


def test_next_trading_day_skips_holiday_and_weekend(cal: TradingCalendar) -> None:
    assert cal.next_trading_day(date(2026, 4, 2)) == date(2026, 4, 6)


def test_previous_trading_day_skips_holiday(cal: TradingCalendar) -> None:
    assert cal.previous_trading_day(date(2026, 3, 4)) == date(2026, 3, 2)


def test_next_session_open_after_close_goes_to_next_session(cal: TradingCalendar) -> None:
    assert cal.next_session_open(ist(2026, 4, 2, 16, 0)) == ist(2026, 4, 6, 9, 15).astimezone(UTC)


def test_next_session_open_before_open_is_same_day(cal: TradingCalendar) -> None:
    assert cal.next_session_open(ist(2026, 9, 15, 8, 0)) == ist(2026, 9, 15, 9, 15).astimezone(UTC)


def test_next_session_open_skips_unannounced_special_session() -> None:
    cal = TradingCalendar([MUHURAT_UNKNOWN])
    # Friday 6 Nov after close -> Sunday special (no timings) skipped -> Monday 9 Nov
    assert cal.next_session_open(ist(2026, 11, 6, 16, 0)) == ist(2026, 11, 9, 9, 15).astimezone(UTC)


def test_next_session_close_before_close_is_the_same_day(cal: TradingCalendar) -> None:
    assert cal.next_session_close(ist(2026, 9, 15, 8, 0)) == ist(2026, 9, 15, 15, 30).astimezone(
        UTC
    )


def test_next_session_close_at_or_after_close_goes_to_next_session(cal: TradingCalendar) -> None:
    # Strict `>`, matching is_market_open's own `< closes_at`: exactly at the
    # close is not still inside the session, so this rolls forward too.
    assert cal.next_session_close(ist(2026, 9, 15, 15, 30, 0)) == ist(
        2026, 9, 16, 15, 30
    ).astimezone(UTC)
    assert cal.next_session_close(ist(2026, 4, 2, 16, 0)) == ist(2026, 4, 6, 15, 30).astimezone(UTC)


def test_next_session_close_skips_unannounced_special_session() -> None:
    cal = TradingCalendar([MUHURAT_UNKNOWN])
    # Friday 6 Nov after close -> Sunday special (no timings) skipped -> Monday 9 Nov
    assert cal.next_session_close(ist(2026, 11, 6, 16, 0)) == ist(2026, 11, 9, 15, 30).astimezone(
        UTC
    )


def test_next_session_close_requires_timezone_aware() -> None:
    cal = TradingCalendar([])
    with pytest.raises(ValueError, match="timezone-aware"):
        cal.next_session_close(datetime(2026, 9, 15, 8, 0))


def test_next_session_close_search_is_bounded() -> None:
    start = date(2026, 1, 1)
    closed = [CalendarDay(start + timedelta(days=i), False) for i in range(0, 400)]
    cal = TradingCalendar(closed)
    with pytest.raises(LookupError):
        cal.next_session_close(ist(2026, 1, 1, 8, 0))


def test_search_is_bounded() -> None:
    start = date(2026, 1, 1)
    closed = [CalendarDay(start + timedelta(days=i), False) for i in range(1, 400)]
    cal = TradingCalendar(closed)
    with pytest.raises(LookupError):
        cal.next_trading_day(start)


def test_is_market_open_requires_timezone_aware() -> None:
    cal = TradingCalendar([])
    with pytest.raises(ValueError, match="timezone-aware"):
        cal.is_market_open(datetime(2026, 9, 15, 10, 0))


def test_next_session_open_requires_timezone_aware() -> None:
    cal = TradingCalendar([])
    with pytest.raises(ValueError, match="timezone-aware"):
        cal.next_session_open(datetime(2026, 9, 15, 8, 0))


def test_next_session_open_search_is_bounded() -> None:
    start = date(2026, 1, 1)
    closed = [CalendarDay(start + timedelta(days=i), False) for i in range(0, 400)]
    cal = TradingCalendar(closed)
    with pytest.raises(LookupError):
        cal.next_session_open(ist(2026, 1, 1, 8, 0))


@given(st.dates(min_value=date(2020, 1, 1), max_value=date(2035, 12, 31)))
def test_next_and_previous_are_trading_days(day: date) -> None:
    cal = TradingCalendar(HOLIDAYS_2026)
    nxt = cal.next_trading_day(day)
    prev = cal.previous_trading_day(day)
    assert prev < day < nxt
    assert cal.is_trading_day(nxt) and cal.is_trading_day(prev)
