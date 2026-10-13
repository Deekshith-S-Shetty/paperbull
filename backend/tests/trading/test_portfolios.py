import asyncio
from decimal import Decimal

import pytest

from paperbull.market_data.live.store import TickStore
from paperbull.platform.clock import FakeClock
from paperbull.trading import ledger
from paperbull.trading.enums import OrderSide, OrderStatus, OrderType, PortfolioStatus, Validity
from paperbull.trading.errors import (
    NotYourPortfolio,
    OrderNotCancellable,
    PortfolioAlreadyArchived,
    PortfolioNotFound,
)
from paperbull.trading.models import Order, Portfolio
from paperbull.trading.orders import cancel_order, place_order
from paperbull.trading.portfolios import (
    STARTING_CAPITAL,
    get_portfolio,
    list_portfolios,
    reset_portfolio,
)
from paperbull.trading.validation import OrderRequest

from .test_ledger import NOW, make_portfolio
from .test_orders import seed_price, sessions
from .test_schema import make_instrument


async def test_get_portfolio_enforces_ownership(db_session) -> None:
    mine = await make_portfolio(db_session, "mine@example.com")
    theirs = await make_portfolio(db_session, "theirs@example.com")

    assert (await get_portfolio(db_session, mine.id, user_id=mine.user_id)).id == mine.id
    with pytest.raises(NotYourPortfolio):
        await get_portfolio(db_session, theirs.id, user_id=mine.user_id)
    with pytest.raises(PortfolioNotFound):
        await get_portfolio(db_session, 999_999, user_id=mine.user_id)


async def test_reset_archives_the_old_portfolio_and_funds_a_new_one(
    db_session, redis_client
) -> None:
    clock = FakeClock(NOW)
    original = await make_portfolio(db_session)
    await ledger.append(
        db_session,
        portfolio_id=original.id,
        amount=Decimal("-500000.00"),
        kind="buy",
        clock=clock,
    )

    fresh = await reset_portfolio(db_session, clock, original, redis=redis_client)

    assert fresh.id != original.id
    assert fresh.name == original.name
    assert original.status == PortfolioStatus.ARCHIVED
    assert await ledger.balance(db_session, fresh.id) == STARTING_CAPITAL
    # The archived portfolio keeps its history rather than being deleted.
    assert await ledger.balance(db_session, original.id) == Decimal("500000.00")


async def test_reset_refuses_an_already_archived_portfolio(db_session, redis_client) -> None:
    clock = FakeClock(NOW)
    original = await make_portfolio(db_session)
    await reset_portfolio(db_session, clock, original, redis=redis_client)
    assert original.status == PortfolioStatus.ARCHIVED

    with pytest.raises(PortfolioAlreadyArchived):
        await reset_portfolio(db_session, clock, original, redis=redis_client)


async def test_list_returns_active_before_archived(db_session, redis_client) -> None:
    clock = FakeClock(NOW)
    original = await make_portfolio(db_session)
    fresh = await reset_portfolio(db_session, clock, original, redis=redis_client)
    listed = await list_portfolios(db_session, original.user_id)
    assert [p.id for p in listed] == [fresh.id, original.id]


async def test_reset_cancels_pending_orders_and_releases_their_cash(
    db_session, redis_client
) -> None:
    # A reset archives the portfolio read-only. An order left pending on it
    # would be filled by M2b's session-open sweep, against a portfolio the
    # user can no longer see or act on -- and its reserved cash would stay
    # deducted from a balance nobody can spend.
    clock = FakeClock(NOW)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await seed_price(db_session, store, inst)

    placed = await place_order(
        db_session,
        clock,
        store,
        portfolio=portfolio,
        request=OrderRequest(
            instrument_id=inst.id,
            side=OrderSide.BUY,
            type=OrderType.LIMIT,
            qty=Decimal("10"),
            limit_price=Decimal("1200.0000"),
            validity=Validity.GTC,
        ),
        sessions=sessions(),
    )
    assert placed.order.status == OrderStatus.PENDING
    assert placed.order.reserved_amount is not None

    await reset_portfolio(db_session, clock, portfolio, redis=redis_client)
    await db_session.refresh(placed.order)

    assert placed.order.status == OrderStatus.CANCELLED
    assert placed.order.reserved_amount is None
    # The archived portfolio's derived cash is back to its full starting
    # capital, because the reservation was released rather than stranded.
    assert await ledger.balance(db_session, portfolio.id) == STARTING_CAPITAL


async def test_reset_racing_a_cancel_does_not_deadlock(
    db_session, db_sessionmaker, redis_client
) -> None:
    """C1 regression: before the fix, `reset_portfolio` locked the pending
    Order rows first and only reached for the Portfolio row once it called
    `cancel_order` -- the opposite of `cancel_order`'s own portfolio-then-
    order. A reset holding the order and waiting on the portfolio, racing a
    plain cancel holding the portfolio and waiting on the order, is a real
    `DeadlockDetectedError` from Postgres once both sides are blocked, not a
    theoretical ordering concern: this reproduced one, over real connections
    against the test Postgres (`DBAPIError` wrapping
    `asyncpg.exceptions.DeadlockDetectedError`), before `reset_portfolio` was
    changed to lock the portfolio first.

    Two real sessions (`db_sessionmaker`, its own engine/connections) are
    required here -- racing two calls against the single `db_session`
    fixture would only ever see one statement in flight at a time and could
    never reach the circular-wait state this is checking for.

    A single race is not a reliable regression test by itself: both sides'
    *first* lock targets a different, uncontended row (the order for reset,
    the portfolio for cancel), so whether the scheduler happens to let both
    land before either reaches for the *other's* row -- the precondition for
    the deadlock -- varies between runs. Measured against the unfixed code,
    one race reproduced the deadlock in roughly 4 of 5 runs. Racing
    repeatedly, each with its own fresh portfolio and order, drives the
    chance of a reintroduced version of this bug slipping through all of
    them to a fraction of a percent, without resorting to hand-synchronizing
    the two sessions -- which would mean no longer racing the real
    `reset_portfolio`/`cancel_order` call sequences.
    """
    clock = FakeClock(NOW)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await seed_price(db_session, store, inst)

    async def race_once(attempt: int) -> None:
        portfolio = await make_portfolio(db_session, f"race-{attempt}@example.com")
        placed = await place_order(
            db_session,
            clock,
            store,
            portfolio=portfolio,
            request=OrderRequest(
                instrument_id=inst.id,
                side=OrderSide.BUY,
                type=OrderType.LIMIT,
                qty=Decimal("10"),
                limit_price=Decimal("1200.0000"),
                validity=Validity.GTC,
            ),
            sessions=sessions(),
        )
        await db_session.commit()  # make the fixture visible to the other connections

        async def do_reset() -> Portfolio | Exception:
            async with db_sessionmaker() as session:
                fresh = await session.get(Portfolio, portfolio.id)
                assert fresh is not None
                try:
                    return await reset_portfolio(session, clock, fresh, redis=redis_client)
                except Exception as exc:  # the thing under test is *which* exception, if any
                    return exc

        async def do_cancel() -> Order | Exception:
            async with db_sessionmaker() as session:
                order = await session.get(Order, placed.order.id)
                assert order is not None
                try:
                    return await cancel_order(session, clock, order=order, redis=redis_client)
                except Exception as exc:
                    return exc

        reset_result, cancel_result = await asyncio.gather(do_reset(), do_cancel())

        # Whichever side loses the race to lock the portfolio first finds
        # the order already settled by the other -- `OrderNotCancellable`
        # is the same legitimate outcome
        # `test_two_concurrent_cancels_of_the_same_order` exercises
        # elsewhere. A deadlock is not a legitimate outcome of a
        # correctly-ordered race, so anything else here is the bug.
        for result in (reset_result, cancel_result):
            if isinstance(result, Exception):
                assert isinstance(result, OrderNotCancellable), (
                    f"attempt {attempt}: a concurrent reset/cancel pair raised an "
                    f"unexpected error instead of resolving through normal lock "
                    f"serialization: {result!r}"
                )

    for attempt in range(8):
        await race_once(attempt)
