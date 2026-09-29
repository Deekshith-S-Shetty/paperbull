from datetime import date

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.trading.charges import ChargeRates
from paperbull.trading.models import ChargeRate


async def rates_for(session: AsyncSession, on: date) -> ChargeRates:
    row = await session.scalar(
        select(ChargeRate)
        .where(ChargeRate.effective_from <= on)
        .order_by(ChargeRate.effective_from.desc())
        .limit(1)
    )
    if row is None:
        raise LookupError(f"no charge rates effective on {on}")
    return ChargeRates.from_json(row.rates)
