"""A user's watched stocks.

Keyed on the user rather than a portfolio: switching practice portfolios should
not change which stocks you are following.
"""

from typing import Any, cast
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.instruments.models import Instrument
from paperbull.platform.clock import Clock
from paperbull.trading.models import WatchlistEntry


async def add(session: AsyncSession, clock: Clock, *, user_id: UUID, instrument_id: int) -> None:
    """Idempotent: watching something already watched is not an error."""
    await session.execute(
        insert(WatchlistEntry)
        .values(user_id=user_id, instrument_id=instrument_id, added_at=clock.now())
        .on_conflict_do_nothing(index_elements=["user_id", "instrument_id"])
    )


async def remove(session: AsyncSession, *, user_id: UUID, instrument_id: int) -> bool:
    """True when a row was removed, so the route can 404 on a stock not watched."""
    result = cast(
        "CursorResult[Any]",
        await session.execute(
            delete(WatchlistEntry).where(
                WatchlistEntry.user_id == user_id,
                WatchlistEntry.instrument_id == instrument_id,
            )
        ),
    )
    return bool(result.rowcount)


async def list_for(session: AsyncSession, user_id: UUID) -> list[tuple[int, str, str]]:
    rows = await session.execute(
        select(Instrument.id, Instrument.symbol, Instrument.name)
        .join(WatchlistEntry, WatchlistEntry.instrument_id == Instrument.id)
        .where(WatchlistEntry.user_id == user_id)
        .order_by(Instrument.symbol)
    )
    return [(row[0], row[1], row[2]) for row in rows]
