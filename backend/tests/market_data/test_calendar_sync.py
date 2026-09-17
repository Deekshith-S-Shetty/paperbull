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
