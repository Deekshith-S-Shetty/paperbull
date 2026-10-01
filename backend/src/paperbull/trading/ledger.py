from collections.abc import Sequence
from decimal import ROUND_HALF_UP, Decimal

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
        amount=amount.quantize(_PAISE, rounding=ROUND_HALF_UP),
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
    return Decimal(total or 0).quantize(_PAISE, rounding=ROUND_HALF_UP)


async def balances(session: AsyncSession, portfolio_ids: Sequence[int]) -> dict[int, Decimal]:
    """The same aggregate as `balance`, for many portfolios in one query.

    Every id in `portfolio_ids` comes back in the result -- `Decimal("0.00")`
    for one with no ledger entries at all, matching `balance`'s own "empty
    portfolio is zero, not missing" contract. `list_portfolios` (which grows
    by one archived row every reset, forever) is exactly the caller this
    exists for: N portfolios must never cost N queries.
    """
    if not portfolio_ids:
        return {}
    result: dict[int, Decimal] = dict.fromkeys(portfolio_ids, Decimal("0.00"))
    rows = await session.execute(
        select(CashLedgerEntry.portfolio_id, func.sum(CashLedgerEntry.amount))
        .where(CashLedgerEntry.portfolio_id.in_(list(portfolio_ids)))
        .group_by(CashLedgerEntry.portfolio_id)
    )
    for portfolio_id, total in rows:
        result[portfolio_id] = Decimal(total or 0).quantize(_PAISE, rounding=ROUND_HALF_UP)
    return result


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
