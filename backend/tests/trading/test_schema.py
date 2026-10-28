from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import insert, select
from sqlalchemy.exc import IntegrityError

from paperbull.market_data.sessions import AssetClass
from paperbull.trading.enums import (
    DataQuality,
    OrderSide,
    OrderStatus,
    OrderType,
    TriggerReason,
    Validity,
)
from paperbull.trading.models import ExitPlan, Fill, Holding, Order, PortfolioSnapshot

from .test_ledger import NOW, make_portfolio

DAY = date(2026, 9, 28)


async def make_instrument(
    db_session,
    symbol: str = "RELIANCE",
    isin: str = "INE002A01018",
    asset_class: str = AssetClass.NSE_EQUITY,
):
    from paperbull.market_data.instruments.models import Instrument

    inst = Instrument(
        isin=isin,
        symbol=symbol,
        name=f"{symbol} Ltd",
        series="EQ",
        symbol_as_of=NOW.date(),
        created_at=NOW,
        updated_at=NOW,
        tick_size_paise=5,
        asset_class=asset_class,
    )
    db_session.add(inst)
    await db_session.flush()
    return inst


async def make_holding(db_session, portfolio_id: int, instrument_id: int) -> Holding:
    holding = Holding(
        portfolio_id=portfolio_id,
        instrument_id=instrument_id,
        qty=Decimal("100"),
        avg_cost=Decimal("1250.0000"),
        realised_pnl=Decimal("0.00"),
        opened_at=NOW,
        updated_at=NOW,
    )
    db_session.add(holding)
    await db_session.flush()
    return holding


async def place_raw(db_session, portfolio_id: int, instrument_id: int) -> Order:
    order = Order(
        portfolio_id=portfolio_id,
        instrument_id=instrument_id,
        side=OrderSide.BUY,
        type=OrderType.MARKET,
        qty=Decimal("100"),
        limit_price=None,
        validity=Validity.DAY,
        status=OrderStatus.PENDING,
        placed_at=NOW,
    )
    db_session.add(order)
    await db_session.flush()
    return order


async def test_an_order_cannot_be_filled_twice(db_session) -> None:
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    order = await place_raw(db_session, portfolio.id, inst.id)

    def fill() -> Fill:
        return Fill(
            order_id=order.id,
            qty=Decimal("100"),
            price=Decimal("1250.0000"),
            charges={},
            charges_total=Decimal("148.43"),
            data_quality=DataQuality.LIVE,
            filled_at=NOW,
        )

    db_session.add(fill())
    await db_session.flush()
    db_session.add(fill())
    with pytest.raises(IntegrityError):
        await db_session.flush()


async def test_one_holding_row_per_instrument_per_portfolio(db_session) -> None:
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)

    def holding() -> Holding:
        return Holding(
            portfolio_id=portfolio.id,
            instrument_id=inst.id,
            qty=Decimal("100"),
            avg_cost=Decimal("1250.0000"),
            realised_pnl=Decimal("0.00"),
            opened_at=NOW,
            updated_at=NOW,
        )

    db_session.add(holding())
    await db_session.flush()
    db_session.add(holding())
    with pytest.raises(IntegrityError):
        await db_session.flush()


async def test_a_market_order_may_not_carry_a_limit_price(db_session) -> None:
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    db_session.add(
        Order(
            portfolio_id=portfolio.id,
            instrument_id=inst.id,
            side=OrderSide.BUY,
            type=OrderType.MARKET,
            qty=Decimal("1"),
            limit_price=Decimal("1250.0000"),
            validity=Validity.DAY,
            status=OrderStatus.PENDING,
            placed_at=NOW,
        )
    )
    with pytest.raises(IntegrityError):
        await db_session.flush()


async def test_a_holding_cannot_go_negative(db_session) -> None:
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    db_session.add(
        Holding(
            portfolio_id=portfolio.id,
            instrument_id=inst.id,
            qty=Decimal("-1"),
            avg_cost=Decimal("0.0000"),
            realised_pnl=Decimal("0.00"),
            opened_at=NOW,
            updated_at=NOW,
        )
    )
    with pytest.raises(IntegrityError):
        await db_session.flush()


async def test_one_exit_plan_per_holding(db_session) -> None:
    # §4.3: one exit plan per holding. Two concurrent creates cannot both
    # succeed -- the UNIQUE constraint on holding_id is what makes that true
    # rather than merely likely.
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    holding = await make_holding(db_session, portfolio.id, inst.id)

    db_session.add(
        ExitPlan(
            holding_id=holding.id,
            stop_loss=Decimal("1200.0000"),
            created_at=NOW,
            updated_at=NOW,
        )
    )
    await db_session.commit()

    db_session.add(
        ExitPlan(
            holding_id=holding.id,
            target=Decimal("1400.0000"),
            created_at=NOW,
            updated_at=NOW,
        )
    )
    with pytest.raises(IntegrityError):
        await db_session.commit()


async def test_only_one_pending_trigger_order_per_exit_plan(db_session) -> None:
    # Two ticks a millisecond apart must not both place a sell: the holding
    # would go short, which §4.1 forbids. This is the constraint that makes
    # that impossible rather than unlikely.
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    holding = await make_holding(db_session, portfolio.id, inst.id)
    plan = ExitPlan(
        holding_id=holding.id, stop_loss=Decimal("1200.0000"), created_at=NOW, updated_at=NOW
    )
    db_session.add(plan)
    await db_session.flush()

    def trigger_order() -> Order:
        return Order(
            portfolio_id=portfolio.id,
            instrument_id=inst.id,
            side=OrderSide.SELL,
            type=OrderType.MARKET,
            qty=Decimal("10"),
            limit_price=None,
            validity=Validity.DAY,
            status=OrderStatus.PENDING,
            trigger_reason=TriggerReason.STOP_LOSS,
            exit_plan_id=plan.id,
            placed_at=NOW,
        )

    db_session.add(trigger_order())
    await db_session.commit()
    db_session.add(trigger_order())
    with pytest.raises(IntegrityError):
        await db_session.commit()


async def test_a_filled_trigger_order_does_not_block_the_next_one(db_session) -> None:
    # The index is partial on status = 'pending' for a reason: after a
    # trigger order fills or is cancelled, the plan must be able to fire
    # again (a partial manual sell keeps the plan for the remaining
    # quantity, per §4.3).
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    holding = await make_holding(db_session, portfolio.id, inst.id)
    plan = ExitPlan(
        holding_id=holding.id, stop_loss=Decimal("1200.0000"), created_at=NOW, updated_at=NOW
    )
    db_session.add(plan)
    await db_session.flush()

    def trigger_order(status: str) -> Order:
        return Order(
            portfolio_id=portfolio.id,
            instrument_id=inst.id,
            side=OrderSide.SELL,
            type=OrderType.MARKET,
            qty=Decimal("10"),
            limit_price=None,
            validity=Validity.DAY,
            status=status,
            trigger_reason=TriggerReason.STOP_LOSS,
            exit_plan_id=plan.id,
            placed_at=NOW,
        )

    first = trigger_order(OrderStatus.PENDING)
    db_session.add(first)
    await db_session.commit()

    first.status = OrderStatus.FILLED
    await db_session.commit()

    db_session.add(trigger_order(OrderStatus.PENDING))
    await db_session.commit()  # must not raise: the filled order no longer holds the slot


async def test_deleting_an_exit_plan_nulls_the_order_but_keeps_it(db_session) -> None:
    # Clearing a plan must not orphan the orders it fired (SET NULL, not a
    # plain nullable FK with no action) and must not delete their history
    # either (SET NULL, not CASCADE).
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    holding = await make_holding(db_session, portfolio.id, inst.id)
    plan = ExitPlan(
        holding_id=holding.id, stop_loss=Decimal("1200.0000"), created_at=NOW, updated_at=NOW
    )
    db_session.add(plan)
    await db_session.flush()

    order = Order(
        portfolio_id=portfolio.id,
        instrument_id=inst.id,
        side=OrderSide.SELL,
        type=OrderType.MARKET,
        qty=Decimal("10"),
        limit_price=None,
        validity=Validity.DAY,
        status=OrderStatus.FILLED,
        trigger_reason=TriggerReason.STOP_LOSS,
        exit_plan_id=plan.id,
        placed_at=NOW,
    )
    db_session.add(order)
    await db_session.commit()
    order_id = order.id

    await db_session.delete(plan)
    await db_session.commit()

    db_session.expire_all()
    kept = await db_session.get(Order, order_id)
    assert kept is not None
    assert kept.exit_plan_id is None


def snapshot_row(portfolio_id: int, day: date) -> dict[str, object]:
    return {
        "portfolio_id": portfolio_id,
        "snapshot_date": day,
        "total_value": Decimal("1000000.0000"),
        "cash": Decimal("500000.0000"),
        "invested": Decimal("500000.0000"),
        "realised_pnl": Decimal("0.0000"),
        "unrealised_pnl": Decimal("0.0000"),
    }


async def test_a_portfolio_has_one_snapshot_per_day(db_session) -> None:
    # §9.1: a re-run of the snapshot job must replace the day's row rather
    # than duplicate it. The UNIQUE constraint on (portfolio_id,
    # snapshot_date) is what makes a second same-day row impossible rather
    # than merely unlikely.
    portfolio = await make_portfolio(db_session)
    await db_session.execute(insert(PortfolioSnapshot).values(**snapshot_row(portfolio.id, DAY)))
    await db_session.commit()
    with pytest.raises(IntegrityError):
        await db_session.execute(
            insert(PortfolioSnapshot).values(**snapshot_row(portfolio.id, DAY))
        )
        await db_session.flush()


async def test_deleting_a_portfolio_takes_its_snapshots_with_it(db_session) -> None:
    # A deleted portfolio's snapshots describe nothing -- ON DELETE CASCADE
    # is what keeps an orphaned snapshot from ever existing to be read.
    portfolio = await make_portfolio(db_session)
    await db_session.execute(insert(PortfolioSnapshot).values(**snapshot_row(portfolio.id, DAY)))
    await db_session.commit()

    await db_session.delete(portfolio)
    await db_session.commit()

    remaining = await db_session.execute(
        select(PortfolioSnapshot).where(PortfolioSnapshot.portfolio_id == portfolio.id)
    )
    assert remaining.first() is None


async def test_deleting_a_holding_takes_its_exit_plan_with_it(db_session) -> None:
    # §4.3 ties a plan to its holding -- a plan has no meaning once the
    # holding is gone. CASCADE (not SET NULL, not a plain FK) is what keeps
    # a dangling plan from ever existing for the trigger engine to walk.
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    holding = await make_holding(db_session, portfolio.id, inst.id)
    plan = ExitPlan(
        holding_id=holding.id, stop_loss=Decimal("1200.0000"), created_at=NOW, updated_at=NOW
    )
    db_session.add(plan)
    await db_session.commit()
    plan_id = plan.id

    await db_session.delete(holding)
    await db_session.commit()

    db_session.expire_all()
    assert await db_session.get(ExitPlan, plan_id) is None
