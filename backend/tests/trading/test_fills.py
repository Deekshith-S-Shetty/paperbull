from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from paperbull.platform.clock import FakeClock
from paperbull.trading import holdings as holdings_module
from paperbull.trading import ledger
from paperbull.trading.enums import DataQuality, OrderSide, OrderStatus, OrderType, Validity
from paperbull.trading.errors import OrderNotFillable
from paperbull.trading.fills import dp_charge_applies, execute_fill
from paperbull.trading.models import Order
from paperbull.trading.portfolios import STARTING_CAPITAL

from .test_charges import RATES
from .test_ledger import make_portfolio
from .test_schema import make_instrument

NOW = datetime(2026, 9, 28, 5, 0, tzinfo=UTC)
TODAY = date(2026, 9, 28)


async def pending_order(
    db_session, portfolio_id: int, instrument_id: int, *, side: str, qty: str, price: str
) -> Order:
    order = Order(
        portfolio_id=portfolio_id,
        instrument_id=instrument_id,
        side=side,
        type=OrderType.MARKET,
        qty=Decimal(qty),
        limit_price=None,
        validity=Validity.DAY,
        status=OrderStatus.PENDING,
        placed_at=NOW,
    )
    db_session.add(order)
    await db_session.flush()
    return order


async def test_a_buy_fill_writes_the_ledger_and_opens_a_holding(db_session) -> None:
    clock = FakeClock(NOW)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    order = await pending_order(
        db_session, portfolio.id, inst.id, side=OrderSide.BUY, qty="100", price="1250"
    )

    fill = await execute_fill(
        db_session,
        clock,
        order=order,
        price=Decimal("1250.0000"),
        data_quality=DataQuality.LIVE,
        rates=RATES,
    )

    assert order.status == OrderStatus.FILLED
    assert fill.qty == Decimal("100")
    assert fill.charges_total == Decimal("148.43")  # the golden buy breakdown
    assert fill.data_quality == DataQuality.LIVE

    holding = await holdings_module.holding_for(
        db_session, portfolio_id=portfolio.id, instrument_id=inst.id
    )
    assert holding is not None
    assert holding.qty == Decimal("100")
    assert holding.avg_cost == Decimal("1250.0000")  # charges are not in the cost basis
    assert await ledger.balance(db_session, portfolio.id) == (
        STARTING_CAPITAL - Decimal("125000.00") - Decimal("148.43")
    )


async def test_a_second_buy_averages_the_cost(db_session) -> None:
    clock = FakeClock(NOW)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    for price in ("1200.0000", "1300.0000"):
        order = await pending_order(
            db_session, portfolio.id, inst.id, side=OrderSide.BUY, qty="100", price=price
        )
        await execute_fill(
            db_session,
            clock,
            order=order,
            price=Decimal(price),
            data_quality=DataQuality.LIVE,
            rates=RATES,
        )

    holding = await holdings_module.holding_for(
        db_session, portfolio_id=portfolio.id, instrument_id=inst.id
    )
    assert holding is not None
    assert holding.qty == Decimal("200")
    assert holding.avg_cost == Decimal("1250.0000")


async def test_a_sell_realises_pnl_net_of_its_charges(db_session) -> None:
    clock = FakeClock(NOW)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    buy = await pending_order(
        db_session, portfolio.id, inst.id, side=OrderSide.BUY, qty="100", price="1250"
    )
    await execute_fill(
        db_session,
        clock,
        order=buy,
        price=Decimal("1250.0000"),
        data_quality=DataQuality.LIVE,
        rates=RATES,
    )
    sell = await pending_order(
        db_session, portfolio.id, inst.id, side=OrderSide.SELL, qty="100", price="1300"
    )
    fill = await execute_fill(
        db_session,
        clock,
        order=sell,
        price=Decimal("1300.0000"),
        data_quality=DataQuality.LIVE,
        rates=RATES,
    )

    assert fill.charges_total == Decimal("150.20")  # the golden sell breakdown
    holding = await holdings_module.holding_for(
        db_session, portfolio_id=portfolio.id, instrument_id=inst.id
    )
    assert holding is not None
    # Gross gain ₹5,000 on 100 shares, less the sell's ₹150.20 of charges.
    assert holding.realised_pnl == Decimal("4849.80")
    # The row survives at zero so the closed trade is still visible.
    assert holding.qty == Decimal("0")
    assert holding.avg_cost == Decimal("0.0000")


async def test_a_pending_buys_reservation_is_released_not_double_counted(db_session) -> None:
    clock = FakeClock(NOW)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    order = await pending_order(
        db_session, portfolio.id, inst.id, side=OrderSide.BUY, qty="100", price="1250"
    )
    order.reserved_amount = Decimal("125773.43")
    await ledger.reserve(
        db_session,
        portfolio_id=portfolio.id,
        amount=order.reserved_amount,
        clock=clock,
        ref_type="order",
        ref_id=order.id,
    )

    await execute_fill(
        db_session,
        clock,
        order=order,
        price=Decimal("1250.0000"),
        data_quality=DataQuality.LIVE,
        rates=RATES,
    )

    # Only the real spend remains; the reservation was released.
    assert await ledger.balance(db_session, portfolio.id) == (
        STARTING_CAPITAL - Decimal("125000.00") - Decimal("148.43")
    )
    assert order.reserved_amount is None


async def test_the_dp_charge_is_once_per_scrip_per_day(db_session) -> None:
    clock = FakeClock(NOW)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    buy = await pending_order(
        db_session, portfolio.id, inst.id, side=OrderSide.BUY, qty="200", price="1250"
    )
    await execute_fill(
        db_session,
        clock,
        order=buy,
        price=Decimal("1250.0000"),
        data_quality=DataQuality.LIVE,
        rates=RATES,
    )
    assert (
        await dp_charge_applies(
            db_session, portfolio_id=portfolio.id, instrument_id=inst.id, on=TODAY
        )
        is True
    )

    first = await pending_order(
        db_session, portfolio.id, inst.id, side=OrderSide.SELL, qty="100", price="1300"
    )
    first_fill = await execute_fill(
        db_session,
        clock,
        order=first,
        price=Decimal("1300.0000"),
        data_quality=DataQuality.LIVE,
        rates=RATES,
    )
    second = await pending_order(
        db_session, portfolio.id, inst.id, side=OrderSide.SELL, qty="100", price="1310"
    )
    second_fill = await execute_fill(
        db_session,
        clock,
        order=second,
        price=Decimal("1310.0000"),
        data_quality=DataQuality.LIVE,
        rates=RATES,
    )

    assert Decimal(first_fill.charges["dp"]) == Decimal("15.34")
    assert Decimal(second_fill.charges["dp"]) == Decimal("0.00")


async def test_an_order_that_is_not_pending_cannot_fill(db_session) -> None:
    clock = FakeClock(NOW)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    order = await pending_order(
        db_session, portfolio.id, inst.id, side=OrderSide.BUY, qty="1", price="1250"
    )
    await execute_fill(
        db_session,
        clock,
        order=order,
        price=Decimal("1250.0000"),
        data_quality=DataQuality.LIVE,
        rates=RATES,
    )
    with pytest.raises(OrderNotFillable):
        await execute_fill(
            db_session,
            clock,
            order=order,
            price=Decimal("1250.0000"),
            data_quality=DataQuality.LIVE,
            rates=RATES,
        )


async def test_charges_are_stored_as_a_readable_breakdown(db_session) -> None:
    clock = FakeClock(NOW)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    order = await pending_order(
        db_session, portfolio.id, inst.id, side=OrderSide.BUY, qty="100", price="1250"
    )
    fill = await execute_fill(
        db_session,
        clock,
        order=order,
        price=Decimal("1250.0000"),
        data_quality=DataQuality.LIVE,
        rates=RATES,
    )
    assert set(fill.charges) == {
        "brokerage",
        "stt",
        "exchange_txn",
        "ipft",
        "sebi",
        "stamp_duty",
        "gst",
        "dp",
        "total",
    }
    assert Decimal(fill.charges["total"]) == fill.charges_total
