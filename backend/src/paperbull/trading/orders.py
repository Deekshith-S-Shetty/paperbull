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

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.candles.queries import average_daily_traded
from paperbull.market_data.instruments.service import InstrumentsService
from paperbull.market_data.live.store import TickStore
from paperbull.market_data.sessions import MarketSessions
from paperbull.platform.clock import IST, Clock
from paperbull.trading import fills as fills_module
from paperbull.trading import holdings as holdings_module
from paperbull.trading import ledger
from paperbull.trading.charge_repository import rates_for
from paperbull.trading.charges import charge_breakdown
from paperbull.trading.enums import OrderSide, OrderStatus, OrderType, PortfolioStatus, Validity
from paperbull.trading.errors import OrderNotCancellable, OrderRejected
from paperbull.trading.models import Fill, Order, Portfolio
from paperbull.trading.pricing import apply_slippage, reference_quote, slippage_fraction
from paperbull.trading.validation import OrderContext, OrderRequest, cash_required, validate

GTC_DAYS = 30
_PAISE = Decimal("0.01")


@dataclass(frozen=True)
class PlacedOrder:
    order: Order
    warnings: list[str]
    fill: Fill | None


def _crossed(side: str, reference: Decimal, limit: Decimal) -> bool:
    return reference <= limit if side == OrderSide.BUY else reference >= limit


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
    as_of = now.astimezone(IST).date()

    instrument = await InstrumentsService(session, clock).get(request.instrument_id)
    if instrument is None:
        raise OrderRejected(f"No instrument with id {request.instrument_id}")

    quote = await reference_quote(session, store, instrument.id, as_of=as_of)
    if quote is None:
        raise OrderRejected(f"No price available for {instrument.symbol} yet.")

    traded = await average_daily_traded(session, instrument.id, as_of)
    adtv = traded.turnover if traded else None
    adv = traded.volume if traded else None

    is_market = request.type == OrderType.MARKET
    order_value = request.qty * quote.price
    fraction = slippage_fraction(order_value, adtv) if is_market else Decimal(0)
    estimated_price = apply_slippage(
        side=request.side,
        reference=quote.price,
        fraction=fraction,
        tick=instrument.tick_size_rupees,
    )

    # A pending limit order can only ever execute at its own limit or better
    # for the trader -- never at today's market, which is precisely why it is
    # still pending. Reserving (and checking affordability) against the
    # market instead would lock up cash a limit buy can never spend, or
    # understate what a limit sell can raise, for no reason connected to what
    # the order can actually do. `min`/`max` need no branch on whether the
    # order happens to cross today: when it does, crossing already required
    # `quote.price <= limit` for a buy (`>=` for a sell), and `estimated_price`
    # moves the same direction as `quote.price` relative to the limit, so the
    # worst case collapses to the price actually paid; a market order has no
    # limit at all, so its worst case stays the slipped price unchanged.
    worst_case_price = estimated_price
    if request.limit_price is not None:
        if request.side == OrderSide.BUY:
            worst_case_price = min(estimated_price, request.limit_price)
        else:
            worst_case_price = max(estimated_price, request.limit_price)

    rates = await rates_for(session, as_of)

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

    held = await holdings_module.holding_qty(
        session, portfolio_id=portfolio.id, instrument_id=instrument.id
    )
    available = await ledger.balance(session, portfolio.id)
    market_open = sessions.is_open(now)

    # Ask the same authority the fill will: the depository charge is once per
    # scrip per day, so assuming it always applies would overstate a second
    # same-day sale's charges by ₹15.34 -- and since those charges now gate a
    # rejection, that overstatement would refuse a sale the fill would have
    # been happy to make, with a message naming a charge it would never levy.
    estimated_turnover = (request.qty * worst_case_price).quantize(_PAISE, rounding=ROUND_HALF_UP)
    estimated_charges = charge_breakdown(
        side=request.side,
        turnover=estimated_turnover,
        rates=rates,
        dp_applies=request.side == OrderSide.SELL
        and await fills_module.dp_charge_applies(
            session, portfolio_id=portfolio.id, instrument_id=instrument.id, on=as_of
        ),
    ).total

    warnings = validate(
        request,
        OrderContext(
            instrument=instrument,
            market_open=market_open,
            holding_qty=held,
            available_cash=available,
            estimated_price=worst_case_price,
            estimated_charges=estimated_charges,
            adv_20d=adv,
        ),
    )

    # Crossing is a question about the market -- did the raw reference clear
    # the limit -- not about the price the order ends up paying, so it stays
    # on `quote.price` even though the fill itself books at `worst_case_price`.
    fills_now = False
    if market_open:
        if is_market:
            fills_now = True
        else:
            assert request.limit_price is not None  # validate() already required this
            fills_now = _crossed(request.side, quote.price, request.limit_price)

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

    if fills_now:
        # `worst_case_price` is the tick-aligned reference clamped into the
        # limit, so this can never book a fill off-tick or outside the limit.
        fill = await fills_module.execute_fill(
            session,
            clock,
            order=order,
            price=worst_case_price,
            data_quality=quote.data_quality,
            rates=rates,
        )
        await session.commit()
        return PlacedOrder(order=order, warnings=warnings, fill=fill)

    if request.side == OrderSide.BUY:
        reserved = cash_required(request.qty, worst_case_price, estimated_charges)
        order.reserved_amount = reserved
        await ledger.reserve(
            session,
            portfolio_id=portfolio.id,
            amount=reserved,
            clock=clock,
            ref_type="order",
            ref_id=order.id,
        )
    await session.commit()
    return PlacedOrder(order=order, warnings=warnings, fill=None)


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
