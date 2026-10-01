from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.trading.models import Holding


async def holding_for(
    session: AsyncSession, *, portfolio_id: int, instrument_id: int, for_update: bool = False
) -> Holding | None:
    statement = select(Holding).where(
        Holding.portfolio_id == portfolio_id, Holding.instrument_id == instrument_id
    )
    if for_update:
        statement = statement.with_for_update()
    result: Holding | None = await session.scalar(statement)
    return result


async def holding_qty(session: AsyncSession, *, portfolio_id: int, instrument_id: int) -> Decimal:
    holding = await holding_for(session, portfolio_id=portfolio_id, instrument_id=instrument_id)
    return holding.qty if holding is not None else Decimal("0")


async def list_holdings(session: AsyncSession, portfolio_id: int) -> list[Holding]:
    rows = await session.scalars(
        select(Holding)
        .where(Holding.portfolio_id == portfolio_id, Holding.qty > 0)
        .order_by(Holding.opened_at.desc())
    )
    return list(rows)
