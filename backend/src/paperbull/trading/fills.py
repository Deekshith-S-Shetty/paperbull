"""Creating a fill: the one place cash, holdings and P&L move together.

Accounting choices, stated rather than implied:

* `avg_cost` is the weighted mean of fill *prices*. Charges are not folded into
  the cost basis; they live in the ledger and in each fill's stored breakdown,
  matching the spec's separate realised P&L / unrealised P&L / cumulative
  charges.
* `realised_pnl` accumulates `(price - avg_cost) * qty` for each sell, minus
  that sell's own charges. Buy-side charges are not retro-attributed to a later
  sell; they were already deducted from cash on the day they were paid.
* A holding row survives quantity reaching zero (qty 0, avg_cost 0) so closed
  trades remain visible.
* A holding reaching zero spends its exit plan (§4.3). The rule lives in the
  sell branch below rather than in any of this function's callers, because it
  is a property of the *position closing*, not of what closed it -- see the
  comment there.
"""

from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.sessions import AssetClass
from paperbull.platform.clock import IST, Clock
from paperbull.trading import exit_plans, ledger
from paperbull.trading import holdings as holdings_module
from paperbull.trading.charges import ChargeRates, charge_breakdown
from paperbull.trading.enums import LedgerType, OrderSide, OrderStatus, PortfolioStatus
from paperbull.trading.errors import OrderNotFillable
from paperbull.trading.models import Fill, Holding, Order, Portfolio

_PAISE = Decimal("0.01")
_PRICE = Decimal("0.0001")
_ONE_DAY = timedelta(days=1)


def _start_of_day_utc(day: date) -> datetime:
    """Midnight IST on `day`, as a UTC instant — the boundary a trading day uses."""
    return datetime.combine(day, time.min, tzinfo=IST).astimezone(UTC)


async def dp_charge_applies(
    session: AsyncSession, *, portfolio_id: int, instrument_id: int, on: date
) -> bool:
    """The depository charge is once per scrip per day on which a sell fills."""
    already = await session.scalar(
        select(
            exists().where(
                Fill.order_id == Order.id,
                Order.portfolio_id == portfolio_id,
                Order.instrument_id == instrument_id,
                Order.side == OrderSide.SELL,
                Fill.filled_at >= _start_of_day_utc(on),
                Fill.filled_at < _start_of_day_utc(on) + _ONE_DAY,
            )
        )
    )
    return not bool(already)


async def _refuse_if_it_overdraws(session: AsyncSession, order: Order, *, delta: Decimal) -> None:
    """Refuse a fill that would drive derived cash negative (spec §4.7).

    Cash is the running sum of `cash_ledger`, not a column, so no database
    constraint can catch an overdraw -- this check is the only thing standing
    between a fill and a negative balance. A sell needs it as much as a buy:
    its net effect is proceeds minus charges, and the flat depository charge
    alone exceeds what a small sale of a cheap scrip raises.

    The caller holds the portfolio row lock, so the balance read here cannot
    race another fill.
    """
    balance = await ledger.balance(session, order.portfolio_id)
    if balance + delta < 0:
        raise OrderNotFillable(
            f"Filling order {order.id} would leave cash at "
            f"{(balance + delta).quantize(_PAISE, rounding=ROUND_HALF_UP)}, below zero."
        )


async def execute_fill(
    session: AsyncSession,
    clock: Clock,
    *,
    order: Order,
    price: Decimal,
    data_quality: str,
    rates: ChargeRates,
) -> Fill:
    if order.status != OrderStatus.PENDING:
        raise OrderNotFillable(f"Order {order.id} is {order.status} and cannot fill.")

    # "An archived portfolio cannot be filled into" (spec 4.5: reset leaves
    # the old portfolio read-only) is an invariant about fills, not a rule
    # each of this function's callers should be trusted to remember --
    # `reset_portfolio` never touches holdings or exit plans, so a reset
    # leaves both live on a portfolio a later fill must refuse. This is the
    # backstop; `fire_trigger` also checks this itself, under the portfolio
    # lock it already holds, so that a tick-path caller gets a quiet `None`
    # rather than this raise.
    portfolio = await session.get(Portfolio, order.portfolio_id)
    if portfolio is None or portfolio.status != PortfolioStatus.ACTIVE:
        status = portfolio.status if portfolio is not None else "missing"
        raise OrderNotFillable(
            f"Portfolio {order.portfolio_id} is {status} and cannot be filled into."
        )

    # Section 4.5: a suspended or delisted instrument is frozen at its last
    # traded price and explicitly "not sellable" -- this is the same
    # backstop-for-whichever-caller-forgets pattern as the archived-portfolio
    # check just above. `place_order`'s own `validate()` (validation.py)
    # already refuses a suspended instrument before ever reaching here, but
    # `fire_trigger` builds its order directly and calls this function
    # without going through that validation at all, and the session-open
    # sweep's queued-order loop does the same -- both are the callers this
    # guards, each of which also checks proactively where it fits (see
    # `fire_trigger` and `fill_at_session_open`), with this as the backstop
    # for whichever one does not.
    instrument = await session.get(Instrument, order.instrument_id)
    if instrument is not None and instrument.is_suspended:
        raise OrderNotFillable(
            f"{instrument.symbol} is suspended from trading and cannot be filled."
        )

    # `validate()` (validation.py) refuses an order on an NSE_INDEX
    # instrument before it is ever constructed, but that is the only
    # gate: `fire_trigger` (triggers.py) builds its `Order` directly and
    # never calls `validate()`, so this is the backstop for that path --
    # the same shape, right beside, as the suspended-instrument check just
    # above. Not reachable today (no code path can produce a holding on an
    # index without a prior validated buy, and that buy is now refused by
    # `validate()`), but kept here anyway: `fire_trigger` is why it exists,
    # so it should not be deleted later as redundant with `validate()`.
    if instrument is not None and instrument.asset_class == AssetClass.NSE_INDEX:
        raise OrderNotFillable(f"{instrument.symbol} cannot be filled: it is an index.")

    now = clock.now()
    today = now.astimezone(IST).date()
    price = price.quantize(_PRICE, rounding=ROUND_HALF_UP)
    turnover = (order.qty * price).quantize(_PAISE, rounding=ROUND_HALF_UP)

    dp_applies = order.side == OrderSide.SELL and await dp_charge_applies(
        session, portfolio_id=order.portfolio_id, instrument_id=order.instrument_id, on=today
    )
    charges = charge_breakdown(
        side=order.side, turnover=turnover, rates=rates, dp_applies=dp_applies
    )

    holding = await holdings_module.holding_for(
        session,
        portfolio_id=order.portfolio_id,
        instrument_id=order.instrument_id,
        for_update=True,
    )

    if order.side == OrderSide.BUY:
        # Any reservation is released below and funds part of the purchase, so
        # it counts toward what this fill can afford.
        await _refuse_if_it_overdraws(
            session,
            order,
            delta=(order.reserved_amount or Decimal(0)) - turnover - charges.total,
        )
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
        await ledger.append(
            session,
            portfolio_id=order.portfolio_id,
            amount=-turnover,
            kind=LedgerType.BUY,
            clock=clock,
            ref_type="order",
            ref_id=order.id,
        )
        if holding is None:
            holding = Holding(
                portfolio_id=order.portfolio_id,
                instrument_id=order.instrument_id,
                qty=order.qty,
                avg_cost=price,
                realised_pnl=Decimal("0.00"),
                opened_at=now,
                updated_at=now,
            )
            session.add(holding)
        else:
            new_qty = holding.qty + order.qty
            cost = holding.qty * holding.avg_cost + turnover
            holding.avg_cost = (cost / new_qty).quantize(_PRICE, rounding=ROUND_HALF_UP)
            holding.qty = new_qty
            holding.updated_at = now
    else:
        if holding is None:
            raise OrderNotFillable(f"Nothing held of instrument {order.instrument_id} to sell.")
        if order.qty > holding.qty:
            raise OrderNotFillable(
                f"Order {order.id} sells {order.qty} of instrument "
                f"{order.instrument_id} but only {holding.qty} is held."
            )
        # Checked after the oversell guard so selling what you do not hold is
        # still reported as that, rather than as a cash problem.
        await _refuse_if_it_overdraws(session, order, delta=turnover - charges.total)
        await ledger.append(
            session,
            portfolio_id=order.portfolio_id,
            amount=turnover,
            kind=LedgerType.SELL,
            clock=clock,
            ref_type="order",
            ref_id=order.id,
        )
        gross = ((price - holding.avg_cost) * order.qty).quantize(_PAISE, rounding=ROUND_HALF_UP)
        holding.realised_pnl = (holding.realised_pnl + gross - charges.total).quantize(
            _PAISE, rounding=ROUND_HALF_UP
        )
        holding.qty = holding.qty - order.qty
        if holding.qty == 0:
            holding.avg_cost = Decimal("0.0000")
            # §4.3: a position reaching zero spends its exit plan. An exit
            # plan says how to get *out* of a position, so once there is no
            # position there is nothing left for it to say -- and this is a
            # property of the holding reaching zero, not of what took it
            # there. A manual sell of the whole position closes it exactly as
            # completely as a stop firing does, which is why the rule lives
            # here, in the one place every sell route reduces a holding,
            # rather than in `fire_trigger` (where an earlier attempt put it
            # and so covered only the trigger route, leaving the everyday
            # sequence -- sell out by hand, re-buy some -- still broken).
            #
            # Why leaving it behind is harmful rather than merely untidy: a
            # stop that the market has just reached is at or above the last
            # price by definition, so a stop left on a zero holding fires the
            # instant a later re-buy makes that same holding row positive
            # again (fills.py reuses the row), liquidating a position the
            # trader never set it for. The same goes for an exit date already
            # in the past, which `fire_due_exit_dates` compares as "due".
            #
            # A *partial* sell keeps the plan for the remaining quantity
            # (§4.3), which is exactly what the `== 0` guard above says: the
            # plan survives every sell but the last one.
            #
            # Only the Postgres half happens here, so the deletion and the
            # fill that caused it commit together or neither does. The watch
            # set is narrowed by `settle_watch_entry`, which each committing
            # caller runs *after* its commit -- exit_plans.py's ordering
            # discipline: Redis is never written before the Postgres write it
            # reflects is durable, because the other order can evict an
            # instrument whose plan is still live and silently kill its
            # triggers.
            await exit_plans.delete_plan(session, holding_id=holding.id)
        holding.updated_at = now

    await ledger.append(
        session,
        portfolio_id=order.portfolio_id,
        amount=-charges.total,
        kind=LedgerType.CHARGES,
        clock=clock,
        ref_type="order",
        ref_id=order.id,
    )

    fill = Fill(
        order_id=order.id,
        qty=order.qty,
        price=price,
        charges=charges.to_json(),
        charges_total=charges.total,
        data_quality=data_quality,
        filled_at=now,
    )
    session.add(fill)
    order.status = OrderStatus.FILLED
    await session.flush()
    return fill
