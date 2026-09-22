from collections.abc import Mapping, Sequence
from datetime import date
from typing import Any

from sqlalchemy import delete
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.calendar.domain import CalendarDay
from paperbull.market_data.calendar.models import CalendarRow
from paperbull.market_data.nse.parsers import parse_nse_date


def parse_holiday_master(data: Mapping[str, Any]) -> list[CalendarDay]:
    days: list[CalendarDay] = []
    for entry in data.get("CM", []):
        day = parse_nse_date(str(entry["tradingDate"]))
        if day.weekday() >= 5:
            continue
        days.append(CalendarDay(day, False, note=str(entry.get("description") or "").strip()))
    return days


async def upsert_holidays(
    session: AsyncSession, days: Sequence[CalendarDay], *, as_of_year: int | None = None
) -> int:
    if as_of_year is not None:
        # Only the holidays this payload actually claims for `as_of_year` may
        # authorise deleting that year's other holidays. Two ways this used to
        # destroy the calendar:
        #   * an empty payload (NSE renames the "CM" key and every parse yields
        #     []) deleted the whole year and still reported success;
        #   * a December response listing only *next* year's holidays deleted
        #     this year, because the delete was scoped to `as_of_year` while the
        #     keep-list came from whatever the endpoint returned.
        # An empty in-year list is never evidence that the exchange cancelled
        # every holiday, so the cleanup is skipped entirely rather than run
        # unfiltered. Everything downstream -- EOD ingest, delivery backfill,
        # the market-series job, the streamer's market-hours gate -- reads this
        # table, so a wrong wipe is far more expensive than a stale holiday.
        in_year = [d.day for d in days if d.day.year == as_of_year]
        if in_year:
            await session.execute(
                delete(CalendarRow).where(
                    CalendarRow.is_trading.is_(False),
                    CalendarRow.day >= date(as_of_year, 1, 1),
                    CalendarRow.day <= date(as_of_year, 12, 31),
                    CalendarRow.day.not_in(in_year),
                )
            )
    if not days:
        return 0
    stmt = insert(CalendarRow).values(
        [{"day": d.day, "is_trading": False, "session_note": d.note} for d in days]
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=[CalendarRow.day],
        set_={"session_note": stmt.excluded.session_note},
        where=CalendarRow.is_trading.is_(False),
    )
    await session.execute(stmt)
    return len(days)
