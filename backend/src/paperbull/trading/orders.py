"""Placing, cancelling and expiring orders: the seam where every other

trading module (pricing, validation, charges, fills, ledger) meets. Nothing
calls this yet -- the HTTP API arrives in a later task -- but `expire_due_orders`
ships tested now so DAY and GTC validity are not a promise the code cannot
keep once a scheduler starts calling it in M2b.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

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
from paperbull.trading.enums import OrderSide, OrderStatus, OrderType, Validity
from paperbull.trading.errors import OrderNotCancellable, OrderRejected
from paperbull.trading.models import Fill, Order, Portfolio
from paperbull.trading.pricing import apply_slippage, reference_quote, slippage_fraction
from paperbull.trading.validation import OrderContext, OrderRequest, cash_required, validate

GTC_DAYS = 30


@dataclass(frozen=True)
class PlacedOrder:
    order: Order
    warnings: list[str]
    fill: Fill | None


def _crossed(side: str, reference: Decimal, limit: Decimal) -> bool:
    return reference <= limit if side == OrderSide.BUY else reference >= limit


def _expires_at(clock: Clock, sessions: MarketSessions, validity: str) -> datetime:
    now = clock.now()
    if validity == Validity.GTC:
        return now + timedelta(days=GTC_DAYS)
    today = now.astimezone(IST).date()
    bounds = sessions.session_bounds(today)
    if bounds is not None and now < bounds[1]:
        return bounds[1]
    # Placed after the close (or on a holiday): expires at the next session's close.
    probe = today
    for _ in range(367):
        probe = probe + timedelta(days=1)
        bounds = sessions.session_bounds(probe)
        if bounds is not None:
            return bounds[1]
    raise OrderRejected("No trading session found in the next year for a DAY order.")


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
    # `estimated_price <= limit` for a buy (`>=` for a sell), so the worst
    # case collapses to the price actually paid; a market order has no limit
    # at all, so its worst case stays the slipped price unchanged.
    worst_case_price = estimated_price
    if request.limit_price is not None:
        if request.side == OrderSide.BUY:
            worst_case_price = min(estimated_price, request.limit_price)
        else:
            worst_case_price = max(estimated_price, request.limit_price)

    rates = await rates_for(session, as_of)
    estimated_charges = charge_breakdown(
        side=request.side,
        turnover=request.qty * worst_case_price,
        rates=rates,
        dp_applies=request.side == OrderSide.SELL,
    ).total

    held = await holdings_module.holding_qty(
        session, portfolio_id=portfolio.id, instrument_id=instrument.id
    )
    available = await ledger.balance(session, portfolio.id)
    market_open = sessions.is_open(now)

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
    # on `quote.price` even though the fill itself books at `estimated_price`.
    fills_now = market_open and (
        is_market or _crossed(request.side, quote.price, request.limit_price or Decimal(0))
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
        expires_at=_expires_at(clock, sessions, request.validity),
    )
    session.add(order)
    await session.flush()

    if fills_now:
        # `estimated_price` is the tick-aligned reference (slippage is zero
        # for a limit order, so this is just the reference rounded to a
        # tradeable price). The raw reference itself need not sit on a tick
        # -- it can come from a delayed feed or an end-of-day close -- so
        # booking a fill at it could book an illegal price. This can't push a
        # limit order outside its limit either: validation already rejects a
        # limit price that isn't a whole multiple of the tick, so for a buy
        # whose raw reference is at or below the limit, the nearest tick at
        # or above that reference is still at or below the limit (and
        # symmetrically for a sell).
        fill = await fills_module.execute_fill(
            session,
            clock,
            order=order,
            price=estimated_price,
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
    if order.status != OrderStatus.PENDING:
        raise OrderNotCancellable(f"This order is {order.status} and can no longer be cancelled.")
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
    order.status = OrderStatus.CANCELLED
    await session.commit()
    return order


async def expire_due_orders(session: AsyncSession, clock: Clock) -> int:
    """Expire pending orders past their validity, releasing any reserved cash.

    M2b schedules this; it lives here so DAY and GTC mean something today.
    """
    now = clock.now()
    due = list(
        await session.scalars(
            select(Order)
            .where(Order.status == OrderStatus.PENDING, Order.expires_at <= now)
            .with_for_update()
        )
    )
    for order in due:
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
    await session.commit()
    return len(due)
