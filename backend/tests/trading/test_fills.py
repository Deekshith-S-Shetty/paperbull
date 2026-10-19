from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import select

from paperbull.market_data.sessions import AssetClass
from paperbull.platform.clock import FakeClock
from paperbull.trading import holdings as holdings_module
from paperbull.trading import ledger
from paperbull.trading.enums import (
    DataQuality,
    LedgerType,
    OrderSide,
    OrderStatus,
    OrderType,
    Validity,
)
from paperbull.trading.errors import OrderNotFillable
from paperbull.trading.exit_plans import get_plan
from paperbull.trading.fills import dp_charge_applies, execute_fill
from paperbull.trading.models import ExitPlan, Fill, Holding, Order
from paperbull.trading.portfolios import STARTING_CAPITAL, reset_portfolio

from .test_charges import RATES
from .test_ledger import make_portfolio
from .test_schema import make_holding, make_instrument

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


async def test_buy_turnover_rounds_half_up_at_a_paisa_boundary(db_session) -> None:
    clock = FakeClock(NOW)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    order = await pending_order(
        db_session, portfolio.id, inst.id, side=OrderSide.BUY, qty="1", price="1250.1250"
    )
    fill = await execute_fill(
        db_session,
        clock,
        order=order,
        price=Decimal("1250.1250"),
        data_quality=DataQuality.LIVE,
        rates=RATES,
    )

    # Turnover (qty 1 x price 1250.1250) sits exactly on a half-paisa
    # boundary. ROUND_HALF_UP takes it to 1250.13; the Decimal context's
    # default ROUND_HALF_EVEN would instead round down to 1250.12 (2 is
    # even) -- silently understating both the ledger debit and the cash
    # spent. Charges total the same (1.49) either way, so this isolates
    # the turnover rounding itself rather than being masked by it.
    assert await ledger.balance(db_session, portfolio.id) == (
        STARTING_CAPITAL - Decimal("1250.13") - fill.charges_total
    )


async def test_sell_gross_rounds_half_up_at_a_paisa_boundary(db_session) -> None:
    clock = FakeClock(NOW)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    # avg_cost 1000.0060 and sell price 1250.1310 each round to an
    # unambiguous paisa on their own; their difference (250.1250) does not.
    buy = await pending_order(
        db_session, portfolio.id, inst.id, side=OrderSide.BUY, qty="1", price="1000.0060"
    )
    await execute_fill(
        db_session,
        clock,
        order=buy,
        price=Decimal("1000.0060"),
        data_quality=DataQuality.LIVE,
        rates=RATES,
    )
    sell = await pending_order(
        db_session, portfolio.id, inst.id, side=OrderSide.SELL, qty="1", price="1250.1310"
    )
    fill = await execute_fill(
        db_session,
        clock,
        order=sell,
        price=Decimal("1250.1310"),
        data_quality=DataQuality.LIVE,
        rates=RATES,
    )

    holding = await holdings_module.holding_for(
        db_session, portfolio_id=portfolio.id, instrument_id=inst.id
    )
    assert holding is not None
    # Gross (250.1250) sits exactly on a half-paisa boundary. ROUND_HALF_UP
    # takes it to 250.13; ROUND_HALF_EVEN would round down to 250.12 (2 is
    # even), silently understating realised P&L.
    assert holding.realised_pnl == Decimal("250.13") - fill.charges_total


async def test_selling_more_than_the_locked_holding_is_not_fillable(db_session) -> None:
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
    balance_before = await ledger.balance(db_session, portfolio.id)

    oversell = await pending_order(
        db_session, portfolio.id, inst.id, side=OrderSide.SELL, qty="150", price="1300"
    )
    with pytest.raises(OrderNotFillable):
        await execute_fill(
            db_session,
            clock,
            order=oversell,
            price=Decimal("1300.0000"),
            data_quality=DataQuality.LIVE,
            rates=RATES,
        )

    # Rejected before anything was staged: order still pending, holding
    # untouched, cash unchanged, and no fill row -- not an IntegrityError
    # from the database's non-negative check after the fact.
    assert oversell.status == OrderStatus.PENDING
    assert await ledger.balance(db_session, portfolio.id) == balance_before
    holding = await holdings_module.holding_for(
        db_session, portfolio_id=portfolio.id, instrument_id=inst.id
    )
    assert holding is not None
    assert holding.qty == Decimal("100")
    fill_row = await db_session.scalar(select(Fill).where(Fill.order_id == oversell.id))
    assert fill_row is None


async def test_a_sell_whose_charges_exceed_its_proceeds_is_not_fillable_without_cash_to_cover_it(
    db_session,
) -> None:
    # Reproduces the Critical from the whole-branch review: a sale's net cash
    # effect is +proceeds - charges, not +proceeds. The flat Rs 15.34 DP
    # charge alone dwarfs the Rs 2.00 a single penny share raises, so filling
    # this sell with almost no other cash on hand would drive derived cash
    # negative -- exactly what spec Section 4.7's first invariant forbids.
    clock = FakeClock(NOW)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    buy = await pending_order(
        db_session, portfolio.id, inst.id, side=OrderSide.BUY, qty="1", price="2.00"
    )
    await execute_fill(
        db_session,
        clock,
        order=buy,
        price=Decimal("2.0000"),
        data_quality=DataQuality.LIVE,
        rates=RATES,
    )
    # Drain the portfolio down to a sliver of cash -- standing in for the
    # reviewer's "go nearly all-in" reproduction without replaying it step by
    # step here.
    almost_all = await ledger.balance(db_session, portfolio.id) - Decimal("10.00")
    await ledger.append(
        db_session,
        portfolio_id=portfolio.id,
        amount=-almost_all,
        kind=LedgerType.CHARGES,
        clock=clock,
    )
    balance_before = await ledger.balance(db_session, portfolio.id)
    assert balance_before == Decimal("10.00")

    sell = await pending_order(
        db_session, portfolio.id, inst.id, side=OrderSide.SELL, qty="1", price="2.00"
    )
    with pytest.raises(OrderNotFillable):
        await execute_fill(
            db_session,
            clock,
            order=sell,
            price=Decimal("2.0000"),
            data_quality=DataQuality.LIVE,
            rates=RATES,
        )

    # Rejected before anything was staged -- same contract as the oversell
    # guard: order still pending, holding untouched, cash unchanged, no fill.
    assert sell.status == OrderStatus.PENDING
    assert await ledger.balance(db_session, portfolio.id) == balance_before
    holding = await holdings_module.holding_for(
        db_session, portfolio_id=portfolio.id, instrument_id=inst.id
    )
    assert holding is not None
    assert holding.qty == Decimal("1")
    fill_row = await db_session.scalar(select(Fill).where(Fill.order_id == sell.id))
    assert fill_row is None


async def test_a_buy_that_would_overdraw_cash_is_not_fillable(db_session) -> None:
    # `validate` already stops this in the normal placement path, but M2b's
    # background fill path calls `execute_fill` directly with no validation
    # in front of it -- so the guard has to live here too, not just upstream.
    clock = FakeClock(NOW)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    order = await pending_order(
        db_session, portfolio.id, inst.id, side=OrderSide.BUY, qty="100000", price="1250"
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

    assert order.status == OrderStatus.PENDING
    assert await ledger.balance(db_session, portfolio.id) == STARTING_CAPITAL
    holding = await holdings_module.holding_for(
        db_session, portfolio_id=portfolio.id, instrument_id=inst.id
    )
    assert holding is None
    fill_row = await db_session.scalar(select(Fill).where(Fill.order_id == order.id))
    assert fill_row is None


async def test_filling_into_an_archived_portfolio_is_refused(db_session, redis_client) -> None:
    # Spec 4.5: a reset leaves the old portfolio read-only. `reset_portfolio`
    # never touches holdings or exit plans (nothing in portfolios.py
    # mentions either), so both can survive on an archived portfolio --
    # this is the backstop against filling into one anyway, for whichever
    # caller forgets to check first (place_order already does; the tick-path
    # trigger engine is the caller this guards against).
    clock = FakeClock(NOW)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    # archives `portfolio` in place
    await reset_portfolio(db_session, clock, portfolio, redis=redis_client)

    order = await pending_order(
        db_session, portfolio.id, inst.id, side=OrderSide.BUY, qty="1", price="1250"
    )
    with pytest.raises(OrderNotFillable, match="archived"):
        await execute_fill(
            db_session,
            clock,
            order=order,
            price=Decimal("1250.0000"),
            data_quality=DataQuality.LIVE,
            rates=RATES,
        )

    # Rejected before anything was staged -- same contract as every other
    # not-fillable guard in this file: order still pending, no fill row.
    assert order.status == OrderStatus.PENDING
    fill_row = await db_session.scalar(select(Fill).where(Fill.order_id == order.id))
    assert fill_row is None


async def test_filling_a_suspended_instrument_is_refused(db_session) -> None:
    # Spec 4.5: a suspended or delisted instrument is frozen at its last
    # traded price and explicitly "not sellable". `place_order`'s own
    # `validate()` (validation.py) already refuses one before ever reaching
    # here; this is the backstop for the callers that build an order
    # directly and never go through that validation at all -- `fire_trigger`
    # and the session-open sweep's queued-order loop, both of which also
    # check proactively where they fit, with this as the backstop for
    # whichever one does not (the same split as the archived-portfolio
    # guard just above).
    clock = FakeClock(NOW)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    inst.is_suspended = True
    await db_session.flush()

    order = await pending_order(
        db_session, portfolio.id, inst.id, side=OrderSide.BUY, qty="1", price="1250"
    )
    with pytest.raises(OrderNotFillable, match="suspended"):
        await execute_fill(
            db_session,
            clock,
            order=order,
            price=Decimal("1250.0000"),
            data_quality=DataQuality.LIVE,
            rates=RATES,
        )


async def test_filling_an_index_is_refused(db_session) -> None:
    # Task 1's review (carried item C1): `validate()` refuses an order on
    # an NSE_INDEX instrument before it is ever constructed, but
    # `fire_trigger` (triggers.py) builds its `Order` directly and never
    # calls `validate()` at all -- so this is the backstop for that path,
    # driven directly here rather than through `fire_trigger` end to end
    # (which would require manufacturing a holding on an index, something
    # no real code path can produce once `validate()` refuses the buy that
    # would have created it).
    clock = FakeClock(NOW)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session, asset_class=AssetClass.NSE_INDEX)

    order = await pending_order(
        db_session, portfolio.id, inst.id, side=OrderSide.BUY, qty="1", price="24850"
    )
    with pytest.raises(OrderNotFillable, match="index"):
        await execute_fill(
            db_session,
            clock,
            order=order,
            price=Decimal("24850.0000"),
            data_quality=DataQuality.LIVE,
            rates=RATES,
        )

    assert order.status == OrderStatus.PENDING
    fill_row = await db_session.scalar(select(Fill).where(Fill.order_id == order.id))
    assert fill_row is None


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


# --- §4.3: a position reaching zero spends its exit plan -----------------
#
# The rule lives in `execute_fill`'s sell branch rather than in any one
# caller, because it is a property of the holding reaching zero and not of
# what took it there. These two tests are that boundary, exercised at the
# source: `execute_fill` directly, with no trigger anywhere in sight.


async def _plan_on(db_session, holding: Holding) -> ExitPlan:
    """A plan with all three instructions set, written directly rather than

    through `set_plan`, which commits -- this file drives `execute_fill`
    inside one transaction and asserts on it before any commit.
    """
    plan = ExitPlan(
        holding_id=holding.id,
        stop_loss=Decimal("1100.0000"),
        target=Decimal("1400.0000"),
        exit_date=date(2026, 12, 25),
        created_at=NOW,
        updated_at=NOW,
    )
    db_session.add(plan)
    await db_session.flush()
    return plan


async def test_a_manual_sell_of_the_whole_position_spends_its_exit_plan(db_session) -> None:
    # The everyday sequence a reviewer drove end to end: sell out by hand and
    # the plan has to go, exactly as it would if a stop had done the selling.
    # Nothing about a manual sell makes the position less closed.
    clock = FakeClock(NOW)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    holding = await make_holding(db_session, portfolio.id, inst.id)  # qty=100
    await _plan_on(db_session, holding)
    sell = await pending_order(
        db_session, portfolio.id, inst.id, side=OrderSide.SELL, qty="100", price="1300"
    )

    await execute_fill(
        db_session,
        clock,
        order=sell,
        price=Decimal("1300.0000"),
        data_quality=DataQuality.LIVE,
        rates=RATES,
    )

    assert holding.qty == Decimal("0")
    # Gone, not blanked: a plan "lives" by row presence (exit_plans.py), so
    # the absence of the row is the whole claim.
    assert await get_plan(db_session, holding_id=holding.id) is None


async def test_a_manual_partial_sell_keeps_the_plan_for_the_remaining_quantity(
    db_session,
) -> None:
    # §4.3 is explicit that a partial sell keeps the plan: 40 of 100 sold
    # leaves 60 shares that the trader's stop, target and exit date all still
    # protect. This is the other side of the `== 0` boundary above, and the
    # one a too-eager version of that rule breaks -- so every field is
    # asserted individually rather than just the row's existence.
    clock = FakeClock(NOW)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    holding = await make_holding(db_session, portfolio.id, inst.id)  # qty=100
    await _plan_on(db_session, holding)
    sell = await pending_order(
        db_session, portfolio.id, inst.id, side=OrderSide.SELL, qty="40", price="1300"
    )

    await execute_fill(
        db_session,
        clock,
        order=sell,
        price=Decimal("1300.0000"),
        data_quality=DataQuality.LIVE,
        rates=RATES,
    )

    assert holding.qty == Decimal("60")
    survived = await get_plan(db_session, holding_id=holding.id)
    assert survived is not None
    assert survived.stop_loss == Decimal("1100.0000")
    assert survived.target == Decimal("1400.0000")
    assert survived.exit_date == date(2026, 12, 25)


async def test_a_buy_leaves_an_exit_plan_alone(db_session) -> None:
    # The `== 0` guard sits in the sell branch, so a buy cannot reach it --
    # but §4.3's "buying more of a held stock keeps one plan" is the claim
    # that makes that placement load-bearing rather than incidental, and a
    # rule hoisted out of the sell branch to the end of the function would
    # pass every test above while silently deleting a plan on a buy.
    clock = FakeClock(NOW)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    holding = await make_holding(db_session, portfolio.id, inst.id)  # qty=100
    await _plan_on(db_session, holding)
    buy = await pending_order(
        db_session, portfolio.id, inst.id, side=OrderSide.BUY, qty="50", price="1250"
    )

    await execute_fill(
        db_session,
        clock,
        order=buy,
        price=Decimal("1250.0000"),
        data_quality=DataQuality.LIVE,
        rates=RATES,
    )

    assert holding.qty == Decimal("150")
    assert await get_plan(db_session, holding_id=holding.id) is not None
