from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from paperbull.market_data.calendar.domain import TradingCalendar
from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.live.store import Quote, TickStore
from paperbull.market_data.sessions import NseSessions
from paperbull.platform.clock import FakeClock
from paperbull.trading import ledger
from paperbull.trading.enums import OrderSide, OrderStatus, OrderType, Validity
from paperbull.trading.errors import OrderNotCancellable, OrderRejected
from paperbull.trading.orders import cancel_order, expire_due_orders, place_order
from paperbull.trading.portfolios import STARTING_CAPITAL
from paperbull.trading.validation import OrderRequest

from .test_ledger import make_portfolio
from .test_schema import make_instrument

OPEN = datetime(2026, 9, 28, 5, 0, tzinfo=UTC)  # Monday 10:30 IST
CLOSED = datetime(2026, 9, 28, 13, 0, tzinfo=UTC)  # Monday 18:30 IST


def sessions() -> NseSessions:
    return NseSessions(TradingCalendar([]))


async def seed_price(db_session, store: TickStore, inst, price: str = "1250.00") -> None:
    await store.publish(
        [
            Quote(
                instrument_id=inst.id,
                last_price=Decimal(price),
                close_price=Decimal(price),
                volume=None,
                ts=OPEN,
                source="upstox_ws",
                mode="live",
            )
        ]
    )
    db_session.add(
        CandleDaily(
            instrument_id=inst.id,
            trade_date=date(2026, 9, 25),
            open=Decimal(price),
            high=Decimal(price),
            low=Decimal(price),
            close=Decimal(price),
            prev_close=Decimal(price),
            volume=1_000_000,
            turnover=Decimal("1250000000"),
            source="nse_bhavcopy",
        )
    )
    await db_session.flush()


def market_buy(inst, qty: str = "100") -> OrderRequest:
    return OrderRequest(
        instrument_id=inst.id,
        side=OrderSide.BUY,
        type=OrderType.MARKET,
        qty=Decimal(qty),
        limit_price=None,
        validity=Validity.DAY,
    )


async def test_a_market_buy_fills_immediately_while_open(db_session, redis_client) -> None:
    clock = FakeClock(OPEN)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await seed_price(db_session, store, inst)

    placed = await place_order(
        db_session,
        clock,
        store,
        portfolio=portfolio,
        request=market_buy(inst),
        sessions=sessions(),
    )

    assert placed.order.status == OrderStatus.FILLED
    assert placed.fill is not None
    # 0.05% slippage on 1250 is 1250.625, rounded up to the 5-paise tick.
    assert placed.fill.price == Decimal("1250.6500")
    assert placed.warnings == []


async def test_a_market_buy_while_closed_stays_pending_and_reserves_cash(
    db_session, redis_client
) -> None:
    clock = FakeClock(CLOSED)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await seed_price(db_session, store, inst)

    placed = await place_order(
        db_session,
        clock,
        store,
        portfolio=portfolio,
        request=market_buy(inst),
        sessions=sessions(),
    )

    assert placed.order.status == OrderStatus.PENDING
    assert placed.fill is None
    assert any("pending" in w.lower() for w in placed.warnings)
    assert placed.order.reserved_amount is not None
    # The reservation left the ledger, so the cash is no longer available.
    assert await ledger.balance(db_session, portfolio.id) == (
        STARTING_CAPITAL - placed.order.reserved_amount
    )


async def test_a_limit_buy_below_the_market_stays_pending(db_session, redis_client) -> None:
    clock = FakeClock(OPEN)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await seed_price(db_session, store, inst, "1250.00")

    request = OrderRequest(
        instrument_id=inst.id,
        side=OrderSide.BUY,
        type=OrderType.LIMIT,
        qty=Decimal("10"),
        limit_price=Decimal("1200.00"),
        validity=Validity.DAY,
    )
    placed = await place_order(
        db_session, clock, store, portfolio=portfolio, request=request, sessions=sessions()
    )
    assert placed.order.status == OrderStatus.PENDING
    assert placed.fill is None


async def test_a_limit_buy_above_the_market_fills_at_the_market_price(
    db_session, redis_client
) -> None:
    clock = FakeClock(OPEN)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await seed_price(db_session, store, inst, "1250.00")

    request = OrderRequest(
        instrument_id=inst.id,
        side=OrderSide.BUY,
        type=OrderType.LIMIT,
        qty=Decimal("10"),
        limit_price=Decimal("1300.00"),
        validity=Validity.DAY,
    )
    placed = await place_order(
        db_session, clock, store, portfolio=portfolio, request=request, sessions=sessions()
    )
    assert placed.order.status == OrderStatus.FILLED
    assert placed.fill is not None
    # Limit orders have no slippage and fill at the reference price, not the limit.
    assert placed.fill.price == Decimal("1250.0000")


async def test_an_instrument_with_no_price_is_rejected(db_session, redis_client) -> None:
    clock = FakeClock(OPEN)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session, symbol="GHOST", isin="INE777Z01011")
    store = TickStore(redis_client, clock)

    with pytest.raises(OrderRejected, match="price"):
        await place_order(
            db_session,
            clock,
            store,
            portfolio=portfolio,
            request=market_buy(inst),
            sessions=sessions(),
        )


async def test_day_and_gtc_expiry_are_set(db_session, redis_client) -> None:
    clock = FakeClock(OPEN)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await seed_price(db_session, store, inst, "1250.00")

    day = await place_order(
        db_session,
        clock,
        store,
        portfolio=portfolio,
        request=OrderRequest(
            instrument_id=inst.id,
            side=OrderSide.BUY,
            type=OrderType.LIMIT,
            qty=Decimal("1"),
            limit_price=Decimal("1000.00"),
            validity=Validity.DAY,
        ),
        sessions=sessions(),
    )
    gtc = await place_order(
        db_session,
        clock,
        store,
        portfolio=portfolio,
        request=OrderRequest(
            instrument_id=inst.id,
            side=OrderSide.BUY,
            type=OrderType.LIMIT,
            qty=Decimal("1"),
            limit_price=Decimal("1000.00"),
            validity=Validity.GTC,
        ),
        sessions=sessions(),
    )
    assert day.order.expires_at == datetime(2026, 9, 28, 10, 0, tzinfo=UTC)  # 15:30 IST
    assert gtc.order.expires_at == OPEN + timedelta(days=30)


async def test_cancelling_a_pending_order_releases_its_reservation(
    db_session, redis_client
) -> None:
    clock = FakeClock(OPEN)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await seed_price(db_session, store, inst, "1250.00")

    placed = await place_order(
        db_session,
        clock,
        store,
        portfolio=portfolio,
        request=OrderRequest(
            instrument_id=inst.id,
            side=OrderSide.BUY,
            type=OrderType.LIMIT,
            qty=Decimal("10"),
            limit_price=Decimal("1000.00"),
            validity=Validity.DAY,
        ),
        sessions=sessions(),
    )
    assert await ledger.balance(db_session, portfolio.id) < STARTING_CAPITAL

    cancelled = await cancel_order(db_session, clock, order=placed.order)
    assert cancelled.status == OrderStatus.CANCELLED
    assert await ledger.balance(db_session, portfolio.id) == STARTING_CAPITAL


async def test_cancelling_a_filled_order_is_refused(db_session, redis_client) -> None:
    clock = FakeClock(OPEN)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await seed_price(db_session, store, inst, "1250.00")
    placed = await place_order(
        db_session,
        clock,
        store,
        portfolio=portfolio,
        request=market_buy(inst, "1"),
        sessions=sessions(),
    )
    with pytest.raises(OrderNotCancellable):
        await cancel_order(db_session, clock, order=placed.order)


async def test_expiry_releases_reserves_and_marks_orders_expired(db_session, redis_client) -> None:
    clock = FakeClock(OPEN)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await seed_price(db_session, store, inst, "1250.00")
    placed = await place_order(
        db_session,
        clock,
        store,
        portfolio=portfolio,
        request=OrderRequest(
            instrument_id=inst.id,
            side=OrderSide.BUY,
            type=OrderType.LIMIT,
            qty=Decimal("10"),
            limit_price=Decimal("1000.00"),
            validity=Validity.DAY,
        ),
        sessions=sessions(),
    )

    clock.set(datetime(2026, 9, 28, 11, 0, tzinfo=UTC))  # after 15:30 IST
    assert await expire_due_orders(db_session, clock) == 1
    await db_session.refresh(placed.order)
    assert placed.order.status == OrderStatus.EXPIRED
    assert await ledger.balance(db_session, portfolio.id) == STARTING_CAPITAL
