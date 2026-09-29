from decimal import Decimal

import pytest
from sqlalchemy.exc import IntegrityError

from paperbull.trading.enums import DataQuality, OrderSide, OrderStatus, OrderType, Validity
from paperbull.trading.models import Fill, Holding, Order

from .test_ledger import NOW, make_portfolio


async def make_instrument(db_session, symbol: str = "RELIANCE", isin: str = "INE002A01018"):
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
        asset_class="nse_equity",
    )
    db_session.add(inst)
    await db_session.flush()
    return inst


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
