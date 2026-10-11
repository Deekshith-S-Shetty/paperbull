"""Placing, cancelling and expiring orders: the seam where every other

trading module (pricing, validation, charges, fills, ledger) meets. Nothing
calls this yet -- the HTTP API arrives in a later task -- but `expire_due_orders`
ships tested now so DAY and GTC validity are not a promise the code cannot
keep once a scheduler starts calling it in M2b.

Cash is derived by summing the ledger rather than stored, so no database
constraint can ever catch an overdrawn portfolio -- a row lock is the only
mechanism available, and it has to be taken every time before cash (or a
reservation) is read or written. All three entry points below lock
portfolio-then-order, so none of them can deadlock against each other.
"""

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.instruments.service import InstrumentsService
from paperbull.market_data.live.store import TickStore
from paperbull.market_data.sessions import MarketSessions
from paperbull.platform.clock import Clock
from paperbull.trading import exit_plans, ledger
from paperbull.trading import fills as fills_module
from paperbull.trading.enums import OrderSide, OrderStatus, PortfolioStatus, Validity
from paperbull.trading.errors import OrderNotCancellable, OrderRejected
from paperbull.trading.models import Fill, Order, Portfolio
from paperbull.trading.quoting import quote_order
from paperbull.trading.validation import OrderRequest

log = logging.getLogger("paperbull.trading.orders")

GTC_DAYS = 30


@dataclass(frozen=True)
class PlacedOrder:
    order: Order
    warnings: list[str]
    fill: Fill | None


def _expires_at(now: datetime, sessions: MarketSessions, validity: str) -> datetime:
    """Pure in `now` (not a `Clock`) so `placed_at` and this can never read two

    different instants under a real clock, and so the DAY rollover is directly
    testable without a fake session for every calendar case.
    """
    if validity == Validity.GTC:
        return now + timedelta(days=GTC_DAYS)
    # `next_session_close` already covers every DAY case in one call: in
    # session (today's close is the first one after `now`), after hours or on
    # a non-trading day (rolls forward), and a trading day whose timings
    # aren't announced yet -- e.g. a Muhurat session before NSE publishes its
    # hours, which is a real trading day but has no `session_bounds` to read.
    # A hand-rolled search here would have to rediscover that skip itself;
    # `next_session_close` owns it (and its own bounded search, raising
    # `LookupError` -- a config fault, not a 422 -- if the calendar is
    # missing that far out), so there is nothing left for this function to do
    # but ask.
    return sessions.next_session_close(now)


async def place_order(
    session: AsyncSession,
    clock: Clock,
    store: TickStore,
    *,
    portfolio: Portfolio,
    request: OrderRequest,
    sessions: MarketSessions,
) -> PlacedOrder:
    now = clock.now()

    instrument = await InstrumentsService(session, clock).get(request.instrument_id)
    if instrument is None:
        raise OrderRejected(f"No instrument with id {request.instrument_id}")

    # Lock portfolio-then-order (matching cancel_order and expire_due_orders)
    # before anything the validation context depends on is read, so two
    # concurrent orders can never both see the portfolio solvent (or a
    # holding available) and both spend it. A fresh, locked re-read also
    # catches a portfolio archived by `reset_portfolio` after `portfolio` was
    # loaded -- placing an order is the one write path into a portfolio, so
    # it is where that promise has to be kept.
    locked_portfolio = await session.scalar(
        select(Portfolio)
        .where(Portfolio.id == portfolio.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if locked_portfolio is None or locked_portfolio.status != PortfolioStatus.ACTIVE:
        status = locked_portfolio.status if locked_portfolio is not None else "missing"
        raise OrderRejected(f"This portfolio is {status} and cannot trade.")

    # One calculation, shared with POST /orders/preview, so the figure the
    # ticket showed is the figure this order books. `now` is passed through
    # rather than left for `quote_order` to read again, so `placed_at` below
    # and everything this quote computes from the clock (the trading date,
    # whether the market is open) come from the same instant.
    quote = await quote_order(
        session,
        clock,
        store,
        portfolio=portfolio,
        instrument=instrument,
        request=request,
        sessions=sessions,
        now=now,
    )

    order = Order(
        portfolio_id=portfolio.id,
        instrument_id=instrument.id,
        side=request.side,
        type=request.type,
        qty=request.qty,
        limit_price=request.limit_price,
        validity=request.validity,
        status=OrderStatus.PENDING,
        placed_at=now,
        expires_at=_expires_at(now, sessions, request.validity),
    )
    session.add(order)
    await session.flush()

    if quote.fills_now:
        # `quote.worst_case_price` is the tick-aligned reference clamped into
        # the limit, so this can never book a fill off-tick or outside the limit.
        fill = await fills_module.execute_fill(
            session,
            clock,
            order=order,
            price=quote.worst_case_price,
            data_quality=quote.data_quality,
            rates=quote.rates,
        )
        await session.commit()
        # A sell that took the holding to zero has had its exit plan deleted
        # by `execute_fill` (fills.py), and the watch set may only be
        # narrowed once that deletion is durable -- hence after the commit,
        # never before. Called unconditionally and for buys too: the
        # function asks Postgres whether any live plan still names this
        # instrument and does nothing if one does, so it carries no copy of
        # the rule for this call site to get wrong, and a buy pays one
        # indexed read.
        try:
            await exit_plans.settle_watch_entry(
                session, store.redis, instrument_id=order.instrument_id
            )
        except SQLAlchemyError:
            # Absorbed, not propagated. By this point the order is committed,
            # filled, and its holding's exit plan spent -- all durable. The
            # only work left was bookkeeping the trader cannot see, so
            # raising here would report a *successful* order as failed, and a
            # trader who re-submits on that error doubles a buy or
            # double-sells. That is strictly worse than a watch-set entry
            # left behind for a plan that is gone, which costs one wasted
            # tick query until the streamer's next `refresh_watch_set`
            # recounts it.
            #
            # `SQLAlchemyError`, not `RedisError`: the `srem` is swallowed
            # inside `settle_watch_entry` itself (its post-commit
            # precondition makes that correct at every call site), so the
            # only fault that still reaches here is a database failure in its
            # one SELECT.
            #
            # Deliberately NOT rolled back. `rollback()` expires every object
            # in the identity map, `order` included, and `order` is about to
            # be returned to the route that renders the response -- an
            # earlier version of this guard did roll back and turned a
            # successful request into `MissingGreenlet` from this very log
            # line. Nor is a rollback needed for the route's sake: with
            # `expire_on_commit=False` (platform/db.py) the reads that render
            # the response (`routes.py`'s `_order_out`, and `db.get` for the
            # instrument) are all identity-map hits that issue no SQL, so
            # they succeed on a poisoned transaction. The session is closed,
            # and the transaction with it, by `get_db`'s `async with` when
            # the request ends.
            log.warning(
                "place_order: order %s filled but its instrument's watch-set entry could "
                "not be settled; the next watch-set refresh will correct it",
                order.id,
                exc_info=True,
            )
        return PlacedOrder(order=order, warnings=quote.warnings, fill=fill)

    if request.side == OrderSide.BUY:
        order.reserved_amount = quote.cash_required
        await ledger.reserve(
            session,
            portfolio_id=portfolio.id,
            amount=quote.cash_required,
            clock=clock,
            ref_type="order",
            ref_id=order.id,
        )
    await session.commit()
    return PlacedOrder(order=order, warnings=quote.warnings, fill=None)


async def cancel_order(session: AsyncSession, clock: Clock, *, order: Order) -> Order:
    # Portfolio-then-order, matching place_order and expire_due_orders. The
    # order is re-read FOR UPDATE here rather than trusting the caller's
    # (possibly stale, possibly already-committed-elsewhere) object --
    # `populate_existing` forces this session's identity map to pick up
    # whatever another transaction just committed, which is what makes
    # "pending only" airtight and the release idempotent against a concurrent
    # cancel or expiry.
    await session.execute(
        select(Portfolio.id).where(Portfolio.id == order.portfolio_id).with_for_update()
    )
    fresh = await session.scalar(
        select(Order)
        .where(Order.id == order.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if fresh is None:
        raise OrderNotCancellable(f"Order {order.id} no longer exists.")
    if fresh.status != OrderStatus.PENDING:
        raise OrderNotCancellable(f"This order is {fresh.status} and can no longer be cancelled.")
    if fresh.reserved_amount:
        await ledger.release(
            session,
            portfolio_id=fresh.portfolio_id,
            amount=fresh.reserved_amount,
            clock=clock,
            ref_type="order",
            ref_id=fresh.id,
        )
        fresh.reserved_amount = None
    fresh.status = OrderStatus.CANCELLED
    await session.commit()
    return fresh


async def expire_due_orders(session: AsyncSession, clock: Clock) -> int:
    """Expire pending orders past their validity, releasing any reserved cash.

    M2b schedules this; it lives here so DAY and GTC mean something today.

    The due orders are found with a plain, unlocked read and then grouped by
    portfolio, so the lock order stays portfolio-then-order (matching
    place_order and cancel_order -- inverting it here would trade a sweep's
    three concurrency bugs for a deadlock against a concurrent cancel).
    Committing after each portfolio also means a sweep never holds a lock on
    every affected row across every portfolio at once, only on the one it is
    currently expiring.
    """
    now = clock.now()
    due = list(
        await session.execute(
            select(Order.id, Order.portfolio_id).where(
                Order.status == OrderStatus.PENDING, Order.expires_at <= now
            )
        )
    )
    if not due:
        return 0

    expired = 0
    for portfolio_id in sorted({portfolio_id for _, portfolio_id in due}):
        await session.execute(
            select(Portfolio.id).where(Portfolio.id == portfolio_id).with_for_update()
        )
        orders = list(
            await session.scalars(
                select(Order)
                .where(
                    Order.portfolio_id == portfolio_id,
                    Order.status == OrderStatus.PENDING,
                    Order.expires_at <= now,
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        )
        for order in orders:
            if order.reserved_amount:
                await ledger.release(
                    session,
                    portfolio_id=order.portfolio_id,
                    amount=order.reserved_amount,
                    clock=clock,
                    ref_type="order",
                    ref_id=order.id,
                )
                order.reserved_amount = None
            order.status = OrderStatus.EXPIRED
            expired += 1
        await session.commit()
    return expired
