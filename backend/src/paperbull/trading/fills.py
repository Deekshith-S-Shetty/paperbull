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
"""

from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.platform.clock import IST, Clock
from paperbull.trading import holdings as holdings_module
from paperbull.trading import ledger
from paperbull.trading.charges import ChargeRates, charge_breakdown
from paperbull.trading.enums import LedgerType, OrderSide, OrderStatus
from paperbull.trading.errors import OrderNotFillable
from paperbull.trading.models import Fill, Holding, Order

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
