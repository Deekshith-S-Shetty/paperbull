from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.platform.clock import Clock
from paperbull.trading.enums import LedgerType
from paperbull.trading.models import CashLedgerEntry

_PAISE = Decimal("0.01")


async def append(
    session: AsyncSession,
    *,
    portfolio_id: int,
    amount: Decimal,
    kind: str,
    clock: Clock,
    ref_type: str | None = None,
    ref_id: int | None = None,
) -> CashLedgerEntry:
    entry = CashLedgerEntry(
        portfolio_id=portfolio_id,
        amount=amount.quantize(_PAISE),
        type=kind,
        ref_type=ref_type,
        ref_id=ref_id,
        created_at=clock.now(),
    )
    session.add(entry)
    await session.flush()
    return entry


async def balance(session: AsyncSession, portfolio_id: int) -> Decimal:
    """Available cash: every entry summed, reserves included as negatives."""
    total = await session.scalar(
        select(func.coalesce(func.sum(CashLedgerEntry.amount), 0)).where(
            CashLedgerEntry.portfolio_id == portfolio_id
        )
    )
    return Decimal(total or 0).quantize(_PAISE)


async def reserve(
    session: AsyncSession,
    *,
    portfolio_id: int,
    amount: Decimal,
    clock: Clock,
    ref_type: str,
    ref_id: int,
) -> CashLedgerEntry:
    return await append(
        session,
        portfolio_id=portfolio_id,
        amount=-abs(amount),
        kind=LedgerType.RESERVE,
        clock=clock,
        ref_type=ref_type,
        ref_id=ref_id,
    )


async def release(
    session: AsyncSession,
    *,
    portfolio_id: int,
    amount: Decimal,
    clock: Clock,
    ref_type: str,
    ref_id: int,
) -> CashLedgerEntry:
    return await append(
        session,
        portfolio_id=portfolio_id,
        amount=abs(amount),
        kind=LedgerType.RELEASE,
        clock=clock,
        ref_type=ref_type,
        ref_id=ref_id,
    )
