import json
from datetime import date, time
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.calendar.domain import CalendarDay
from paperbull.market_data.calendar.models import CalendarRow
from paperbull.market_data.calendar.repository import upsert_days
from paperbull.market_data.calendar.sync import parse_holiday_master, upsert_holidays

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "nse" / "holiday_master.json"


def test_parse_holiday_master_keeps_weekday_holidays() -> None:
    days = parse_holiday_master(json.loads(FIXTURE.read_text()))
    assert [d.day for d in days] == [date(2026, 1, 15), date(2026, 1, 26), date(2026, 3, 3)]
    assert all(not d.is_trading for d in days)
    assert days[1].note == "Republic Day"


async def test_upsert_holidays_preserves_special_sessions(db_session: AsyncSession) -> None:
    special = CalendarDay(date(2026, 3, 3), True, time(18, 0), time(19, 0), "Special session")
    await upsert_days(db_session, [special])
    days = parse_holiday_master(json.loads(FIXTURE.read_text()))
    assert await upsert_holidays(db_session, days) == 3
    await db_session.commit()
    row = await db_session.get(CalendarRow, date(2026, 3, 3))
    assert row is not None and row.is_trading and row.session_note == "Special session"
    assert (await db_session.get(CalendarRow, date(2026, 1, 26))) is not None


async def test_cancelled_holiday_is_removed(db_session: AsyncSession) -> None:
    stale = CalendarDay(date(2026, 4, 14), False, note="Cancelled holiday")
    await upsert_days(db_session, [stale])
    days = parse_holiday_master(json.loads(FIXTURE.read_text()))
    await upsert_holidays(db_session, days, as_of_year=2026)
    await db_session.commit()
    assert await db_session.get(CalendarRow, date(2026, 4, 14)) is None
    assert await db_session.get(CalendarRow, date(2026, 1, 26)) is not None


async def test_empty_payload_leaves_the_calendar_untouched(db_session: AsyncSession) -> None:
    """A payload that parses to nothing must never delete the year.

    `parse_holiday_master` returns [] for any payload missing the "CM" key, so
    an upstream rename used to run an unfiltered DELETE across the whole year
    and then record the job as succeeded.
    """
    await upsert_holidays(
        db_session, parse_holiday_master(json.loads(FIXTURE.read_text())), as_of_year=2026
    )
    await db_session.commit()

    assert await upsert_holidays(db_session, parse_holiday_master({"XX": []}), as_of_year=2026) == 0
    await db_session.commit()

    for day in (date(2026, 1, 15), date(2026, 1, 26), date(2026, 3, 3)):
        assert await db_session.get(CalendarRow, day) is not None, day


async def test_another_years_payload_leaves_this_year_untouched(db_session: AsyncSession) -> None:
    """A December response listing only next year's holidays must not wipe this year."""
    await upsert_holidays(
        db_session, parse_holiday_master(json.loads(FIXTURE.read_text())), as_of_year=2026
    )
    await db_session.commit()

    next_year = [CalendarDay(date(2027, 1, 26), False, note="Republic Day")]
    assert await upsert_holidays(db_session, next_year, as_of_year=2026) == 1
    await db_session.commit()

    assert await db_session.get(CalendarRow, date(2026, 1, 26)) is not None
    assert await db_session.get(CalendarRow, date(2026, 3, 3)) is not None
    assert await db_session.get(CalendarRow, date(2027, 1, 26)) is not None


async def test_special_sessions_survive_year_cleanup(db_session: AsyncSession) -> None:
    muhurat = CalendarDay(date(2026, 11, 8), True, time(18, 0), time(19, 0), "Muhurat")
    await upsert_days(db_session, [muhurat])
    await upsert_holidays(
        db_session, parse_holiday_master(json.loads(FIXTURE.read_text())), as_of_year=2026
    )
    await db_session.commit()
    row = await db_session.get(CalendarRow, date(2026, 11, 8))
    assert row is not None and row.is_trading
