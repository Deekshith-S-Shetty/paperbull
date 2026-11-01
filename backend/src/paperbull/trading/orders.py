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

from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.instruments.service import InstrumentsService
from paperbull.market_data.live.store import TickStore
from paperbull.market_data.sessions import MarketSessions
from paperbull.platform.clock import Clock
from paperbull.trading import events, exit_plans, ledger
from paperbull.trading import fills as fills_module
from paperbull.trading.enums import OrderSide, OrderStatus, OrderType, PortfolioStatus, Validity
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
        # Strictly after the commit above, never before (exit_plans.py's
        # Redis-after-Postgres discipline): both calls below only announce
        # what is already durable, and `publish_order_update` /
        # `publish_fill` swallow their own `RedisError` (events.py), for the
        # identical reason the watch-set guards around this block do not
        # propagate theirs -- the order and its fill are already committed,
        # so raising here could only turn a successful request into a
        # reported failure.
        await events.publish_order_update(store.redis, user_id=portfolio.user_id, order=order)
        await events.publish_fill(store.redis, user_id=portfolio.user_id, order=order, fill=fill)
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
    if order.type == OrderType.LIMIT:
        # A pending limit order is the second reason to watch an
        # instrument's ticks (exit_plans.py's module docstring): without
        # this, `fill_crossing_limits` never has a reason to look at this
        # order again, and it could only fill later by `fill_at_session_open`
        # resolving a future day's open or by sheer luck. Added only after
        # the commit above -- exit_plans.py's Redis-after-Postgres ordering
        # discipline -- never before.
        #
        # Missing this entry really is the dangerous direction, unlike the
        # stale *remove* that `settle_watch_entry` swallows: until the next
        # `refresh_watch_set` rebuild, nothing on the tick path looks at this
        # instrument for this order's sake. But that is not a reason to let
        # the fault out, because **raising does not add the entry.** The
        # order above is committed either way and the entry is missing either
        # way; raising buys nothing at all and costs a duplicate order, since
        # `api/errors.py` turns it into a 500 and a trader who reasonably
        # re-submits places a *second* pending order with a second cash
        # reservation. That is the same harm the post-fill
        # `settle_watch_entry` guard above refuses, and placing an order is
        # not idempotent in any sense -- there is no `holding_id` upsert to
        # absorb the retry the way `set_plan`'s `PUT /exit-plan` has.
        #
        # What actually recovers the entry is `refresh_watch_set`
        # (exit_plans.py), which rebuilds from *both* sources -- live plans
        # and pending limit orders -- on the streamer's periodic rebuild. So
        # the exposure is bounded by that interval, not open-ended.
        #
        # `RedisError` alone, and that is complete rather than narrow: the
        # `sadd` is the only statement in this block, and the two attribute
        # reads around it (`order.type` above, `order.instrument_id` here)
        # issue no SQL -- with `expire_on_commit=False` (platform/db.py) and
        # no rollback anywhere on this path, `order` is unexpired and both
        # are identity-map hits. There is no `SQLAlchemyError` to catch here
        # the way there is at the `settle_watch_entry` call above, whose
        # Postgres recount can fail.
        try:
            await store.redis.sadd(exit_plans.WATCH_KEY, order.instrument_id)
        except RedisError:
            log.warning(
                "place_order: order %s is pending but its instrument could not be added to "
                "the watch set, so the tick path will not fill it until the next "
                "refresh_watch_set rebuild recounts it. The order itself is committed.",
                order.id,
                exc_info=True,
            )
    # Strictly after the commit above, never before -- same discipline as
    # the fills_now branch's identical call. `publish_order_update` swallows
    # its own `RedisError` (events.py), so a Redis fault here cannot turn
    # this already-committed, already-reserved pending order into a reported
    # failure.
    await events.publish_order_update(store.redis, user_id=portfolio.user_id, order=order)
    return PlacedOrder(order=order, warnings=quote.warnings, fill=None)


async def cancel_order(
    session: AsyncSession,
    clock: Clock,
    *,
    order: Order,
    redis: Redis,
    reason: str | None = None,
) -> Order:
    """Cancel a pending order, releasing any reservation, and attribute why.

    `reason` is `None` by default, which is what this function's other two
    callers want: a trader's own `POST /orders/{id}/cancel`
    (`trading/routes.py`) and `reset_portfolio`'s bulk cancel
    (`trading/portfolios.py`) are both the trader's own action and have
    never needed telling apart from each other. `corporate_actions.py` is
    the one caller that passes `CancelReason.CORPORATE_ACTION`
    (`trading/enums.py`) -- §3.4 row 1's "with a notification" needs more
    than a status change to `cancelled`, which a trader's own cancel
    produces too, and `reason` is what lets the two be told apart on the
    stored row, in the `order_update` event this function already publishes,
    and in `GET .../orders`'s `OrderOut` (`trading/routes.py`).

    Stored on `fresh` immediately before the one commit below, so it lands
    in the same transaction as the status change and is never visible to
    anyone -- another session, or the `order_update` event this function
    publishes after the commit -- as a status change with no reason yet, or
    a reason with no status change yet.
    """
    # Portfolio-then-order, matching place_order and expire_due_orders. The
    # order is re-read FOR UPDATE here rather than trusting the caller's
    # (possibly stale, possibly already-committed-elsewhere) object --
    # `populate_existing` forces this session's identity map to pick up
    # whatever another transaction just committed, which is what makes
    # "pending only" airtight and the release idempotent against a concurrent
    # cancel or expiry.
    # Loaded as a full entity, not the id-only column select this line used
    # before: the same lock, but now `locked_portfolio.user_id` is available
    # below for `publish_order_update` without a second round trip.
    # No `populate_existing` here, unlike the order re-read immediately
    # below -- deliberately, not an oversight. This call reads exactly one
    # field off the locked row, `user_id`, which is immutable (set at
    # portfolio creation and never reassigned anywhere in this codebase), so
    # a stale object already in this session's identity map would report the
    # same owner regardless. `populate_existing` matters for `fresh` below
    # because `status` and `reserved_amount` genuinely can have changed since
    # this session last saw the order -- there is no equivalent staleness to
    # guard against here, and adding the flag anyway would only force a
    # column refresh this call never uses.
    locked_portfolio = await session.scalar(
        select(Portfolio).where(Portfolio.id == order.portfolio_id).with_for_update()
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
    fresh.cancel_reason = reason
    await session.commit()
    # After the commit, never before (exit_plans.py's Redis-after-Postgres
    # discipline): a cancelled limit order may have been the only reason
    # this instrument was watched. `settle_watch_entry` recounts Postgres
    # for *either* reason (a live plan or a pending limit order) itself, so
    # this carries no copy of that rule and pays one indexed read even for a
    # market order that was never watched to begin with.
    try:
        await exit_plans.settle_watch_entry(session, redis, instrument_id=fresh.instrument_id)
    except SQLAlchemyError:
        # Absorbed, not propagated, and deliberately NOT rolled back --
        # `fresh` is returned below to a caller that may still read it (the
        # route rendering a response, or `reset_portfolio`'s loop moving on
        # to its next order); `rollback()` expires every object in the
        # identity map and would turn a genuinely successful cancel into
        # `MissingGreenlet` the moment either caller touches `fresh` again.
        # Mirrors `place_order`'s identical post-fill guard, for the
        # identical reason.
        log.warning(
            "cancel_order: order %s cancelled but its instrument's watch-set entry could "
            "not be settled; the next watch-set refresh will correct it",
            fresh.id,
            exc_info=True,
        )
    # Strictly after the commit above, never before -- same discipline as
    # `place_order`'s identical calls. One call site covers all three of this
    # function's callers (the cancel route, `reset_portfolio`'s bulk cancel
    # loop, and -- added by M2e -- `corporate_actions.py`'s
    # `_cancel_pending_limit_orders`, which is where §3.4 row 1's "with a
    # notification" is actually delivered from), which is exactly the
    # chokepoint `fire_trigger` already relies on for its own four callers.
    # It said "both" and named two until the fix wave: the third arrived in
    # the same commit as the `reason` parameter above, whose own docstring has
    # correctly said "this function's other two callers" all along.
    # `order.portfolio_id`'s FK is
    # ON DELETE CASCADE, so a `None` here would mean this order no longer
    # exists either -- `locked_portfolio` is never actually `None` on a
    # `fresh` that was just loaded above, but the `None` fallback is kept
    # rather than asserted, since a missing owner is exactly
    # `publish_order_update`'s own no-op case for a MODEL portfolio.
    await events.publish_order_update(
        redis, user_id=locked_portfolio.user_id if locked_portfolio else None, order=fresh
    )
    return fresh


async def expire_due_orders(session: AsyncSession, clock: Clock, *, redis: Redis) -> int:
    """Expire pending orders past their validity, releasing any reserved cash.

    M2b schedules this; it lives here so DAY and GTC mean something today.

    The due orders are found with a plain, unlocked read and then grouped by
    portfolio, so the lock order stays portfolio-then-order (matching
    place_order and cancel_order -- inverting it here would trade a sweep's
    three concurrency bugs for a deadlock against a concurrent cancel).
    Committing after each portfolio also means a sweep never holds a lock on
    every affected row across every portfolio at once, only on the one it is
    currently expiring.

    `redis` exists on this signature only to narrow the watch set: an
    expired limit order may have been the last reason its instrument was
    watched, exactly as a cancelled one may be (`cancel_order`, above).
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
        # Collected across this portfolio's orders and settled only after
        # its commit below -- same shape as fill_at_session_open's `touched`
        # set, and for the same reason: the watch set may only be narrowed
        # once the expiry that might be the last reason for it is durable.
        touched: set[int] = set()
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
            touched.add(order.instrument_id)
        await session.commit()
        for instrument_id in sorted(touched):
            try:
                await exit_plans.settle_watch_entry(session, redis, instrument_id=instrument_id)
            except SQLAlchemyError:
                # Safe to roll back here (unlike cancel_order's single-order
                # guard above): this loop reads only plain ints afterwards,
                # never an ORM object a rollback would expire.
                await session.rollback()
                log.warning(
                    "expire_due_orders: instrument %s's watch-set entry could not be settled "
                    "after portfolio %s's expiries; the next watch-set refresh will correct it",
                    instrument_id,
                    portfolio_id,
                    exc_info=True,
                )
    return expired
