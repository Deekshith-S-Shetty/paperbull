from decimal import Decimal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.platform.clock import Clock
from paperbull.trading import ledger
from paperbull.trading.enums import LedgerType, PortfolioKind, PortfolioStatus
from paperbull.trading.errors import NotYourPortfolio, PortfolioAlreadyArchived, PortfolioNotFound
from paperbull.trading.models import Portfolio

STARTING_CAPITAL = Decimal("1000000.00")  # ₹10 lakh, per spec §4.5


async def create_portfolio(
    session: AsyncSession,
    clock: Clock,
    *,
    user_id: UUID,
    name: str,
    starting_capital: Decimal = STARTING_CAPITAL,
) -> Portfolio:
    portfolio = Portfolio(
        user_id=user_id,
        kind=PortfolioKind.USER,
        strategy_code=None,
        name=name,
        starting_capital=starting_capital,
        status=PortfolioStatus.ACTIVE,
        created_at=clock.now(),
    )
    session.add(portfolio)
    await session.flush()
    await ledger.append(
        session,
        portfolio_id=portfolio.id,
        amount=starting_capital,
        kind=LedgerType.INITIAL,
        clock=clock,
    )
    await session.commit()
    return portfolio


async def get_portfolio(session: AsyncSession, portfolio_id: int, *, user_id: UUID) -> Portfolio:
    portfolio = await session.get(Portfolio, portfolio_id)
    if portfolio is None:
        raise PortfolioNotFound(f"No portfolio with id {portfolio_id}")
    if portfolio.user_id != user_id:
        raise NotYourPortfolio("This portfolio belongs to another account")
    return portfolio


async def list_portfolios(session: AsyncSession, user_id: UUID) -> list[Portfolio]:
    rows = await session.scalars(
        select(Portfolio)
        .where(Portfolio.user_id == user_id)
        .order_by(
            (Portfolio.status != PortfolioStatus.ACTIVE),  # active first
            Portfolio.created_at.desc(),
        )
    )
    return list(rows)


async def reset_portfolio(session: AsyncSession, clock: Clock, portfolio: Portfolio) -> Portfolio:
    """Archive this portfolio read-only and hand back a freshly funded one (§4.5)."""
    if portfolio.status != PortfolioStatus.ACTIVE:
        raise PortfolioAlreadyArchived(f"Portfolio {portfolio.id} is already {portfolio.status}.")
    portfolio.status = PortfolioStatus.ARCHIVED
    await session.flush()
    fresh = await create_portfolio(
        session,
        clock,
        user_id=portfolio.user_id,  # type: ignore[arg-type]  # user portfolios always have one
        name=portfolio.name,
        starting_capital=portfolio.starting_capital,
    )
    return fresh
