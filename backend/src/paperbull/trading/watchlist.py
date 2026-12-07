"""A user's watched stocks.

Keyed on the user rather than a portfolio: switching practice portfolios should
not change which stocks you are following.
"""

from typing import Any, cast
from uuid import UUID

from sqlalchemy import DateTime, Integer, delete, literal, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.sessions import AssetClass
from paperbull.platform.clock import Clock
from paperbull.trading.errors import InstrumentNotWatchable
from paperbull.trading.models import WatchlistEntry


async def add(session: AsyncSession, clock: Clock, *, user_id: UUID, instrument_id: int) -> None:
    """Idempotent: watching something already watched is not an error.

    An index is refused outright (`InstrumentNotWatchable`) -- the same
    backstop shape as `fills.py`'s own index guard: checked here, in the one
    function every caller of this feature goes through, not only in whatever
    route happens to call it today. A nonexistent `instrument_id` is left to
    the foreign key below to refuse, as it already did before this guard
    existed -- `instrument` is simply `None` and the check does not apply.
    """
    instrument = await session.get(Instrument, instrument_id)
    if instrument is not None and instrument.asset_class == AssetClass.NSE_INDEX:
        raise InstrumentNotWatchable(f"{instrument.symbol} cannot be watched: it is an index.")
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


async def move(
    session: AsyncSession, clock: Clock, *, from_instrument_id: int, to_instrument_id: int
) -> int:
    """Move every user's watch of one listing to another. Returns the rows removed.

    For an ISIN succession (ISIN-successions Task 4, S-E): the predecessor
    will never print again, so a watch left on it watches nothing. Insert
    (user, successor) for every user watching the predecessor, `ON CONFLICT
    DO NOTHING` so a user already watching the successor keeps one row and
    its original `added_at`, then delete the predecessor's rows. Idempotent:
    a second call finds nothing to move. Does not commit.
    """
    watchers = select(
        WatchlistEntry.user_id,
        literal(to_instrument_id, type_=Integer()).label("instrument_id"),
        literal(clock.now(), type_=DateTime(timezone=True)).label("added_at"),
    ).where(WatchlistEntry.instrument_id == from_instrument_id)
    await session.execute(
        insert(WatchlistEntry)
        .from_select(["user_id", "instrument_id", "added_at"], watchers)
        .on_conflict_do_nothing(index_elements=["user_id", "instrument_id"])
    )
    result = cast(
        "CursorResult[Any]",
        await session.execute(
            delete(WatchlistEntry).where(WatchlistEntry.instrument_id == from_instrument_id)
        ),
    )
    return int(result.rowcount)
