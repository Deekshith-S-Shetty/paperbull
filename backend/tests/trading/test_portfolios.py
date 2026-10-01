from decimal import Decimal

import pytest

from paperbull.platform.clock import FakeClock
from paperbull.trading import ledger
from paperbull.trading.enums import PortfolioStatus
from paperbull.trading.errors import NotYourPortfolio, PortfolioAlreadyArchived, PortfolioNotFound
from paperbull.trading.portfolios import (
    STARTING_CAPITAL,
    get_portfolio,
    list_portfolios,
    reset_portfolio,
)

from .test_ledger import NOW, make_portfolio


async def test_get_portfolio_enforces_ownership(db_session) -> None:
    mine = await make_portfolio(db_session, "mine@example.com")
    theirs = await make_portfolio(db_session, "theirs@example.com")

    assert (await get_portfolio(db_session, mine.id, user_id=mine.user_id)).id == mine.id
    with pytest.raises(NotYourPortfolio):
        await get_portfolio(db_session, theirs.id, user_id=mine.user_id)
    with pytest.raises(PortfolioNotFound):
        await get_portfolio(db_session, 999_999, user_id=mine.user_id)


async def test_reset_archives_the_old_portfolio_and_funds_a_new_one(db_session) -> None:
    clock = FakeClock(NOW)
    original = await make_portfolio(db_session)
    await ledger.append(
        db_session,
        portfolio_id=original.id,
        amount=Decimal("-500000.00"),
        kind="buy",
        clock=clock,
    )

    fresh = await reset_portfolio(db_session, clock, original)

    assert fresh.id != original.id
    assert fresh.name == original.name
    assert original.status == PortfolioStatus.ARCHIVED
    assert await ledger.balance(db_session, fresh.id) == STARTING_CAPITAL
    # The archived portfolio keeps its history rather than being deleted.
    assert await ledger.balance(db_session, original.id) == Decimal("500000.00")


async def test_reset_refuses_an_already_archived_portfolio(db_session) -> None:
    clock = FakeClock(NOW)
    original = await make_portfolio(db_session)
    await reset_portfolio(db_session, clock, original)
    assert original.status == PortfolioStatus.ARCHIVED

    with pytest.raises(PortfolioAlreadyArchived):
        await reset_portfolio(db_session, clock, original)


async def test_list_returns_active_before_archived(db_session) -> None:
    clock = FakeClock(NOW)
    original = await make_portfolio(db_session)
    fresh = await reset_portfolio(db_session, clock, original)
    listed = await list_portfolios(db_session, original.user_id)
    assert [p.id for p in listed] == [fresh.id, original.id]
