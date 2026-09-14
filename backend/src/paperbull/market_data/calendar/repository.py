from collections.abc import Sequence
from datetime import date, datetime, time
from typing import Any

import yaml
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.calendar.domain import CalendarDay, TradingCalendar
from paperbull.market_data.calendar.models import CalendarRow


def _as_time(value: Any) -> time | None:
    if value is None:
        return None
    if isinstance(value, int):  # PyYAML reads unquoted 18:00 as sexagesimal minutes
        return time(value // 60, value % 60)
    return datetime.strptime(str(value), "%H:%M").time()


def _as_date(value: Any) -> date:
    return value if isinstance(value, date) else date.fromisoformat(str(value))


def parse_calendar_yaml(text: str) -> list[CalendarDay]:
    doc = yaml.safe_load(text) or {}
    days = [
        CalendarDay(_as_date(h["date"]), False, note=str(h.get("note", "")))
        for h in doc.get("holidays", [])
    ]
    days += [
        CalendarDay(
            _as_date(s["date"]),
            True,
            _as_time(s.get("open")),
            _as_time(s.get("close")),
            str(s.get("note", "")),
        )
        for s in doc.get("special_sessions", [])
    ]
    return days


async def upsert_days(session: AsyncSession, days: Sequence[CalendarDay]) -> int:
    if not days:
        return 0
    stmt = insert(CalendarRow).values(
        [
            {
                "day": d.day,
                "is_trading": d.is_trading,
                "open_time": d.open_time,
                "close_time": d.close_time,
                "session_note": d.note,
            }
            for d in days
        ]
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=[CalendarRow.day],
        set_={
            "is_trading": stmt.excluded.is_trading,
            "open_time": stmt.excluded.open_time,
            "close_time": stmt.excluded.close_time,
            "session_note": stmt.excluded.session_note,
        },
    )
    await session.execute(stmt)
    return len(days)


async def load_calendar(session: AsyncSession) -> TradingCalendar:
    rows = (await session.scalars(select(CalendarRow))).all()
    return TradingCalendar(
        CalendarDay(r.day, r.is_trading, r.open_time, r.close_time, r.session_note) for r in rows
    )
