from datetime import UTC, datetime
from decimal import Decimal

from paperbull.platform.clock import FakeClock
from paperbull.trading import ledger
from paperbull.trading.enums import LedgerType
from paperbull.trading.portfolios import STARTING_CAPITAL, create_portfolio

NOW = datetime(2026, 9, 28, 4, 0, tzinfo=UTC)


async def make_portfolio(db_session, email: str = "a@example.com"):
    """A signed-up user with one funded portfolio. Shared by the trading tests."""
    from datetime import timedelta

    from paperbull.accounts.service import AccountsService

    clock = FakeClock(NOW)
    accounts = AccountsService(db_session, clock, timedelta(days=14))
    user = await accounts.signup(email, "long enough pw")
    return await create_portfolio(db_session, clock, user_id=user.id, name="Practice")


async def test_a_new_portfolio_starts_with_ten_lakh(db_session) -> None:
    portfolio = await make_portfolio(db_session)
    assert await ledger.balance(db_session, portfolio.id) == STARTING_CAPITAL


async def test_balance_is_the_sum_of_entries(db_session) -> None:
    portfolio = await make_portfolio(db_session)
    clock = FakeClock(NOW)
    await ledger.append(
        db_session,
        portfolio_id=portfolio.id,
        amount=Decimal("-125000.00"),
        kind=LedgerType.BUY,
        clock=clock,
    )
    await ledger.append(
        db_session,
        portfolio_id=portfolio.id,
        amount=Decimal("-148.43"),
        kind=LedgerType.CHARGES,
        clock=clock,
    )
    assert await ledger.balance(db_session, portfolio.id) == Decimal("874851.57")


async def test_reserve_and_release_are_sign_safe(db_session) -> None:
    portfolio = await make_portfolio(db_session)
    clock = FakeClock(NOW)
    # Both called with a positive amount; the helpers own the sign.
    await ledger.reserve(
        db_session,
        portfolio_id=portfolio.id,
        amount=Decimal("125148.43"),
        clock=clock,
        ref_type="order",
        ref_id=1,
    )
    assert await ledger.balance(db_session, portfolio.id) == Decimal("874851.57")
    await ledger.release(
        db_session,
        portfolio_id=portfolio.id,
        amount=Decimal("125148.43"),
        clock=clock,
        ref_type="order",
        ref_id=1,
    )
    assert await ledger.balance(db_session, portfolio.id) == STARTING_CAPITAL


async def test_balance_of_an_empty_portfolio_is_zero_not_none(db_session) -> None:
    assert await ledger.balance(db_session, 999_999) == Decimal("0.00")


async def test_balances_batches_many_portfolios_and_zeroes_out_the_empty_ones(db_session) -> None:
    a = await make_portfolio(db_session, "a@example.com")
    b = await make_portfolio(db_session, "b@example.com")
    clock = FakeClock(NOW)
    await ledger.append(
        db_session,
        portfolio_id=a.id,
        amount=Decimal("-125000.00"),
        kind=LedgerType.BUY,
        clock=clock,
    )

    result = await ledger.balances(db_session, [a.id, b.id, 999_999])

    assert result[a.id] == Decimal("875000.00")
    assert result[b.id] == STARTING_CAPITAL
    # A portfolio id with no ledger entries at all comes back as zero, not missing.
    assert result[999_999] == Decimal("0.00")
    assert await ledger.balances(db_session, []) == {}
