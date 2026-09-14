from datetime import date, time
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.calendar.domain import CalendarDay
from paperbull.market_data.calendar.models import CalendarRow
from paperbull.market_data.calendar.repository import (
    load_calendar,
    parse_calendar_yaml,
    upsert_days,
)
from paperbull.market_data.calendar.seed import seed
from tests.conftest import PgUrls

DATA_FILE = Path(__file__).resolve().parents[2] / "data" / "nse_calendar_2026.yaml"


def test_parse_yaml_holidays_and_special_sessions() -> None:
    text = """
year: 2026
holidays:
  - {date: 2026-01-26, note: "Republic Day"}
special_sessions:
  - {date: 2026-11-08, note: "Muhurat", open: "18:00", close: "19:00"}
  - {date: 2027-10-29, note: "Muhurat", open: null, close: null}
  - {date: 2028-10-17, note: "Muhurat", open: 18:15, close: 19:15}
"""
    days = parse_calendar_yaml(text)
    assert days == [
        CalendarDay(date(2026, 1, 26), False, note="Republic Day"),
        CalendarDay(date(2026, 11, 8), True, time(18, 0), time(19, 0), "Muhurat"),
        CalendarDay(date(2027, 10, 29), True, None, None, "Muhurat"),
        CalendarDay(date(2028, 10, 17), True, time(18, 15), time(19, 15), "Muhurat"),
    ]


def test_official_2026_file_has_16_weekday_holidays() -> None:
    days = parse_calendar_yaml(DATA_FILE.read_text())
    holidays = [d for d in days if not d.is_trading]
    assert len(holidays) == 16
    assert all(d.day.weekday() < 5 for d in holidays)
    assert all(d.day.year == 2026 for d in days)


async def test_upsert_is_idempotent_and_updates(db_session: AsyncSession) -> None:
    muhurat = CalendarDay(date(2026, 11, 8), True, note="Muhurat")
    assert await upsert_days(db_session, [muhurat]) == 1
    await upsert_days(db_session, [muhurat])
    timed = CalendarDay(date(2026, 11, 8), True, time(18, 0), time(19, 0), "Muhurat")
    await upsert_days(db_session, [timed])
    await db_session.commit()

    count = await db_session.scalar(select(func.count()).select_from(CalendarRow))
    assert count == 1
    row = await db_session.get(CalendarRow, date(2026, 11, 8))
    assert row is not None and row.open_time == time(18, 0)


async def test_load_calendar_uses_rows(db_session: AsyncSession) -> None:
    await upsert_days(db_session, parse_calendar_yaml(DATA_FILE.read_text()))
    await db_session.commit()
    cal = await load_calendar(db_session)
    assert not cal.is_trading_day(date(2026, 9, 14))  # Ganesh Chaturthi
    assert cal.next_trading_day(date(2026, 9, 11)) == date(2026, 9, 15)
    assert cal.is_trading_day(date(2026, 11, 8))  # Muhurat Sunday


async def test_seed_loads_file(pg_urls: PgUrls, db_session: AsyncSession) -> None:
    count = await seed(DATA_FILE, pg_urls.async_url)
    assert count == 17
    result = await db_session.scalar(select(func.count()).select_from(CalendarRow))
    assert result == 17
