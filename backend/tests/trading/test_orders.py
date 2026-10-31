import asyncio
import logging
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from redis.exceptions import RedisError
from sqlalchemy import text

from paperbull.market_data.calendar.domain import CalendarDay, TradingCalendar
from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.live.store import Quote, TickStore
from paperbull.market_data.sessions import NseSessions
from paperbull.platform.clock import FakeClock
from paperbull.trading import exit_plans as exit_plans_module
from paperbull.trading import ledger
from paperbull.trading.enums import (
    CancelReason,
    DataQuality,
    LedgerType,
    OrderSide,
    OrderStatus,
    OrderType,
    Validity,
)
from paperbull.trading.errors import OrderNotCancellable, OrderRejected
from paperbull.trading.exit_plans import get_plan, set_plan, watched_instruments
from paperbull.trading.models import Order
from paperbull.trading.orders import PlacedOrder, cancel_order, expire_due_orders, place_order
from paperbull.trading.portfolios import STARTING_CAPITAL, reset_portfolio
from paperbull.trading.validation import OrderRequest

from .test_ledger import make_portfolio
from .test_schema import make_holding, make_instrument

OPEN = datetime(2026, 9, 28, 5, 0, tzinfo=UTC)  # Monday 10:30 IST
CLOSED = datetime(2026, 9, 28, 13, 0, tzinfo=UTC)  # Monday 18:30 IST


def sessions() -> NseSessions:
    return NseSessions(TradingCalendar([]))


async def seed_price(
    db_session, store: TickStore, inst, price: str = "1250.00", mode: str = "live"
) -> None:
    await store.publish(
        [
            Quote(
                instrument_id=inst.id,
                last_price=Decimal(price),
                close_price=Decimal(price),
                volume=None,
                ts=OPEN,
                source="upstox_ws",
                mode=mode,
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
    # fraction = 0.0005 + 0.10 * (125,000 / 1,250,000,000) = 0.000510;
    # 1250 * 1.000510 = 1250.6375, rounded up to the 5-paise tick = 1250.65.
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
    # Turnover 100 x 1250.65 = 125,065.00; STT 125.07, exchange 3.71, IPFT
    # 0.13, SEBI 0.13, stamp 18.76, GST 0.71 -> charges 148.51;
    # 125,065.00 x 1.005 + 148.51 = 125,838.835 -> 125,838.84.
    assert placed.order.reserved_amount == Decimal("125838.84")
    # The reservation left the ledger, so the cash is no longer available.
    assert await ledger.balance(db_session, portfolio.id) == (
        STARTING_CAPITAL - placed.order.reserved_amount
    )
    # 18:30 IST is after the close, so this walks to the next session's close.
    assert placed.order.expires_at == datetime(2026, 9, 29, 10, 0, tzinfo=UTC)  # 15:30 IST


async def test_day_expiry_skips_a_non_trading_day(db_session, redis_client) -> None:
    clock = FakeClock(datetime(2026, 10, 3, 5, 0, tzinfo=UTC))  # Saturday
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
    assert placed.order.expires_at == datetime(2026, 10, 5, 10, 0, tzinfo=UTC)  # Monday 15:30 IST


async def test_day_expiry_skips_a_trading_day_with_unannounced_timings(
    db_session, redis_client
) -> None:
    """NSE announces a Muhurat session as a trading day before it publishes

    that day's hours, so `is_trading_day` is true while `session_bounds` is
    still `None` -- a DAY order placed after the preceding close must roll
    past it to the next day that actually has a close, not blow up on it.
    """
    muhurat_unknown = CalendarDay(date(2026, 11, 8), True, note="Muhurat")  # a Sunday
    clock = FakeClock(datetime(2026, 11, 6, 13, 0, tzinfo=UTC))  # Friday 18:30 IST, after close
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
        sessions=NseSessions(TradingCalendar([muhurat_unknown])),
    )

    assert placed.order.status == OrderStatus.PENDING
    assert placed.order.expires_at == datetime(2026, 11, 9, 10, 0, tzinfo=UTC)  # Monday 15:30 IST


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
    # A pending limit buy reserves against its own limit, not the market it is
    # waiting to reach: worst case min(1250, 1200) = 1200.00, turnover 12,000.00;
    # STT 12.00, exchange 0.36, IPFT 0.01, SEBI 0.01, stamp 1.80, GST 0.07, DP
    # nil -> charges 14.25; 12,000 x 1.005 + 14.25 = 12,074.25. Reserving at the
    # market instead (~1250.65) would have booked 12,577.34 here -- this assertion
    # is what makes that regression unmissable.
    assert placed.order.reserved_amount == Decimal("12074.25")


async def test_a_limit_buy_fills_at_the_tick_aligned_reference_not_the_raw_one(
    db_session, redis_client
) -> None:
    clock = FakeClock(OPEN)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await seed_price(db_session, store, inst, "1250.03")  # not a multiple of the 5-paise tick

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
    # 1250.03 is not on a 5-paise tick; the fill must book the aligned price
    # (1250.05), never the raw reference.
    assert placed.fill.price == Decimal("1250.0500")


async def test_a_limit_buy_never_fills_above_its_own_limit_even_with_an_unknown_tick(
    db_session, redis_client
) -> None:
    """With no tick size on record, validation can't police a limit's precision

    and tick alignment falls back to a plain paise ceiling -- so the fill price
    must be clamped into the limit directly, or a limit this tight can be
    breached by rounding alone.
    """
    clock = FakeClock(OPEN)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session, symbol="NOTICK", isin="INE888Z01019")
    inst.tick_size_paise = None  # e.g. a bhavcopy-only instrument, no Upstox sync
    await db_session.flush()
    store = TickStore(redis_client, clock)
    await seed_price(db_session, store, inst, "1249.9998")

    request = OrderRequest(
        instrument_id=inst.id,
        side=OrderSide.BUY,
        type=OrderType.LIMIT,
        qty=Decimal("10"),
        limit_price=Decimal("1249.9999"),
        validity=Validity.DAY,
    )
    placed = await place_order(
        db_session, clock, store, portfolio=portfolio, request=request, sessions=sessions()
    )
    assert placed.order.status == OrderStatus.FILLED
    assert placed.fill is not None
    assert placed.fill.price <= request.limit_price
    assert placed.fill.price == Decimal("1249.9999")


async def test_a_limit_sell_above_the_market_stays_pending_and_reserves_nothing(
    db_session, redis_client
) -> None:
    clock = FakeClock(OPEN)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await seed_price(db_session, store, inst, "1250.00")

    bought = await place_order(
        db_session,
        clock,
        store,
        portfolio=portfolio,
        request=market_buy(inst, "50"),
        sessions=sessions(),
    )
    assert bought.order.status == OrderStatus.FILLED

    request = OrderRequest(
        instrument_id=inst.id,
        side=OrderSide.SELL,
        type=OrderType.LIMIT,
        qty=Decimal("50"),
        limit_price=Decimal("1300.00"),
        validity=Validity.DAY,
    )
    placed = await place_order(
        db_session, clock, store, portfolio=portfolio, request=request, sessions=sessions()
    )
    assert placed.order.status == OrderStatus.PENDING
    assert placed.fill is None
    assert placed.order.reserved_amount is None


async def test_a_delayed_tick_is_recorded_as_delayed_not_live(db_session, redis_client) -> None:
    clock = FakeClock(OPEN)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await seed_price(db_session, store, inst, mode="delayed")

    placed = await place_order(
        db_session,
        clock,
        store,
        portfolio=portfolio,
        request=market_buy(inst),
        sessions=sessions(),
    )
    assert placed.fill is not None
    assert placed.fill.data_quality == DataQuality.DELAYED


async def test_an_end_of_day_fallback_price_is_recorded_as_delayed(
    db_session, redis_client
) -> None:
    clock = FakeClock(OPEN)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)  # no live tick published at all
    db_session.add(
        CandleDaily(
            instrument_id=inst.id,
            trade_date=date(2026, 9, 25),
            open=Decimal("1250.00"),
            high=Decimal("1250.00"),
            low=Decimal("1250.00"),
            close=Decimal("1250.00"),
            prev_close=Decimal("1250.00"),
            volume=1_000_000,
            turnover=Decimal("1250000000"),
            source="nse_bhavcopy",
        )
    )
    await db_session.flush()

    placed = await place_order(
        db_session,
        clock,
        store,
        portfolio=portfolio,
        request=market_buy(inst),
        sessions=sessions(),
    )
    assert placed.fill is not None
    assert placed.fill.data_quality == DataQuality.DELAYED


async def test_placing_against_an_archived_portfolio_is_rejected(db_session, redis_client) -> None:
    clock = FakeClock(OPEN)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await seed_price(db_session, store, inst)
    await reset_portfolio(db_session, clock, portfolio, redis=redis_client)  # archives in place

    with pytest.raises(OrderRejected, match="archived"):
        await place_order(
            db_session,
            clock,
            store,
            portfolio=portfolio,
            request=market_buy(inst),
            sessions=sessions(),
        )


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

    cancelled = await cancel_order(db_session, clock, order=placed.order, redis=redis_client)
    assert cancelled.status == OrderStatus.CANCELLED
    # No `reason` was passed -- a trader's own cancel route never passes one
    # -- so this must stay unattributed. `trading/routes.py`'s cancel route
    # relies on exactly this default.
    assert cancelled.cancel_reason is None
    assert await ledger.balance(db_session, portfolio.id) == STARTING_CAPITAL


async def test_cancelling_an_order_with_a_reason_records_it(db_session, redis_client) -> None:
    """The one caller that is not a trader's own action -- M2e's corporate

    actions applier -- names *why* it cancelled, through this parameter
    rather than a second copy of `cancel_order`'s own write. Nothing in this
    repo's production code passes a value other than
    `CancelReason.CORPORATE_ACTION` today, but the parameter itself is
    generic, so this is pinned against the engine's own constant rather than
    a hand-typed string that could drift from it.
    """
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

    cancelled = await cancel_order(
        db_session,
        clock,
        order=placed.order,
        redis=redis_client,
        reason=CancelReason.CORPORATE_ACTION,
    )
    assert cancelled.cancel_reason == CancelReason.CORPORATE_ACTION


async def test_cancelling_the_only_pending_limit_order_unwatches_its_instrument(
    db_session, redis_client
) -> None:
    # Task 13: a pending limit order is the second reason to watch an
    # instrument (exit_plans.py). place_order added it to the watch set when
    # it left this order pending; cancelling it is the only live reason left,
    # so the recount in settle_watch_entry must now evict it.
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
    assert inst.id in await watched_instruments(redis_client)

    await cancel_order(db_session, clock, order=placed.order, redis=redis_client)

    assert inst.id not in await watched_instruments(redis_client)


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
        await cancel_order(db_session, clock, order=placed.order, redis=redis_client)


async def test_expiry_releases_reserves_and_marks_orders_expired(db_session, redis_client) -> None:
    clock = FakeClock(OPEN)
    portfolio = await make_portfolio(db_session)
    other_portfolio = await make_portfolio(db_session, email="b@example.com")
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await seed_price(db_session, store, inst, "1250.00")

    def limit_buy(qty: str, limit: str, validity: str) -> OrderRequest:
        return OrderRequest(
            instrument_id=inst.id,
            side=OrderSide.BUY,
            type=OrderType.LIMIT,
            qty=Decimal(qty),
            limit_price=Decimal(limit),
            validity=validity,
        )

    day = await place_order(
        db_session,
        clock,
        store,
        portfolio=portfolio,
        request=limit_buy("10", "1000.00", Validity.DAY),
        sessions=sessions(),
    )
    gtc = await place_order(
        db_session,
        clock,
        store,
        portfolio=portfolio,
        request=limit_buy("10", "1000.00", Validity.GTC),
        sessions=sessions(),
    )
    # A second portfolio with its own *due* DAY order makes the per-portfolio
    # loop load-bearing: a sweep that only ever looked at the first due
    # portfolio would still pass every assertion below except this one.
    other_day = await place_order(
        db_session,
        clock,
        store,
        portfolio=other_portfolio,
        request=limit_buy("10", "1000.00", Validity.DAY),
        sessions=sessions(),
    )

    clock.set(datetime(2026, 9, 28, 11, 0, tzinfo=UTC))  # after 15:30 IST
    # both DAY orders, in both portfolios
    assert await expire_due_orders(db_session, clock, redis=redis_client) == 2

    await db_session.refresh(day.order)
    await db_session.refresh(gtc.order)
    await db_session.refresh(other_day.order)
    assert day.order.status == OrderStatus.EXPIRED
    assert gtc.order.status == OrderStatus.PENDING
    assert gtc.order.reserved_amount is not None
    assert other_day.order.status == OrderStatus.EXPIRED
    assert await ledger.balance(db_session, portfolio.id) == (
        STARTING_CAPITAL - gtc.order.reserved_amount
    )
    assert await ledger.balance(db_session, other_portfolio.id) == STARTING_CAPITAL


async def test_expiring_the_only_pending_limit_order_unwatches_its_instrument(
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
    assert placed.order.status == OrderStatus.PENDING
    assert inst.id in await watched_instruments(redis_client)

    clock.set(datetime(2026, 9, 28, 11, 0, tzinfo=UTC))  # after 15:30 IST: due to expire
    assert await expire_due_orders(db_session, clock, redis=redis_client) == 1

    assert inst.id not in await watched_instruments(redis_client)


async def test_two_concurrent_market_buys_cannot_overspend_the_portfolio(
    db_session, db_sessionmaker, redis_client
) -> None:
    """Cash is derived by summing the ledger, so nothing but a lock on the

    portfolio row can stop two concurrent orders from both reading it solvent
    and both spending it. Each buy here is affordable alone (~₹566k against a
    ₹10 lakh portfolio) but not together, so this fails without serialization.
    """
    clock = FakeClock(OPEN)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await seed_price(db_session, store, inst)
    await db_session.commit()  # make the fixture visible to the other connections

    request = market_buy(inst, "450")

    async def attempt() -> PlacedOrder | OrderRejected:
        async with db_sessionmaker() as session:
            try:
                return await place_order(
                    session,
                    clock,
                    store,
                    portfolio=portfolio,
                    request=request,
                    sessions=sessions(),
                )
            except OrderRejected as exc:
                return exc

    first, second = await asyncio.gather(attempt(), attempt())
    results = [first, second]
    successes = [r for r in results if isinstance(r, PlacedOrder)]
    rejections = [r for r in results if isinstance(r, OrderRejected)]

    assert len(successes) == 1, "exactly one of the two buys should be affordable"
    assert len(rejections) == 1
    assert "cash" in str(rejections[0]).lower()

    fill = successes[0].fill
    assert fill is not None
    turnover = (fill.qty * fill.price).quantize(Decimal("0.01"))
    balance = await ledger.balance(db_session, portfolio.id)
    assert balance == STARTING_CAPITAL - turnover - fill.charges_total
    assert balance >= 0


async def test_two_concurrent_cancels_of_the_same_order_do_not_double_release(
    db_session, db_sessionmaker, redis_client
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
    order_id = placed.order.id

    async def attempt() -> Order | OrderNotCancellable:
        async with db_sessionmaker() as session:
            order = await session.get(Order, order_id)
            assert order is not None
            try:
                return await cancel_order(session, clock, order=order, redis=redis_client)
            except OrderNotCancellable as exc:
                return exc

    first, second = await asyncio.gather(attempt(), attempt())
    results = [first, second]
    successes = [r for r in results if isinstance(r, Order)]
    refusals = [r for r in results if isinstance(r, OrderNotCancellable)]

    assert len(successes) == 1, "only the first cancel should succeed"
    assert len(refusals) == 1
    # A doubly-released reserve would fabricate cash here.
    assert await ledger.balance(db_session, portfolio.id) == STARTING_CAPITAL


async def test_expiry_racing_a_cancel_does_not_double_release(
    db_session, db_sessionmaker, redis_client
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
    order_id = placed.order.id
    clock.set(datetime(2026, 9, 28, 11, 0, tzinfo=UTC))  # after 15:30 IST: now due to expire

    async def attempt_cancel() -> Order | OrderNotCancellable:
        async with db_sessionmaker() as session:
            order = await session.get(Order, order_id)
            assert order is not None
            try:
                return await cancel_order(session, clock, order=order, redis=redis_client)
            except OrderNotCancellable as exc:
                return exc

    async def attempt_expire() -> int:
        async with db_sessionmaker() as session:
            return await expire_due_orders(session, clock, redis=redis_client)

    cancel_result, expired_count = await asyncio.gather(attempt_cancel(), attempt_expire())

    # Whichever operation lost the race found nothing left to release; either
    # way the reservation is released exactly once.
    if isinstance(cancel_result, OrderNotCancellable):
        assert expired_count == 1
    else:
        assert expired_count == 0
    assert await ledger.balance(db_session, portfolio.id) == STARTING_CAPITAL


async def test_a_penny_sell_cannot_overdraw_the_portfolio(db_session, redis_client) -> None:
    """The whole-branch review's Critical, as an end-to-end regression test.

    A sale's net effect on cash is proceeds *minus* charges, and the depository
    charge is a flat ₹15.34 per scrip per day. Selling one share of a ₹2.00
    scrip therefore costs ₹13.34 rather than raising anything -- and before the
    guards went in, doing that with the cash spent down drove the derived
    balance to -11.36, breaking spec §4.7's first invariant. Nothing in the
    database could have caught it: cash is the running sum of the ledger.
    """
    clock = FakeClock(OPEN)
    portfolio = await make_portfolio(db_session)
    penny = await make_instrument(db_session, symbol="PENNY", isin="INE000002A01")
    store = TickStore(redis_client, clock)
    await seed_price(db_session, store, penny, "2.00")

    await place_order(
        db_session,
        clock,
        store,
        portfolio=portfolio,
        request=market_buy(penny, "30"),
        sessions=sessions(),
    )
    # Spend the portfolio down to less than the DP charge, the way a user who
    # goes all-in does, without replaying the review's full sequence.
    balance = await ledger.balance(db_session, portfolio.id)
    await ledger.append(
        db_session,
        portfolio_id=portfolio.id,
        amount=-(balance - Decimal("5.00")),
        kind=LedgerType.CHARGES,
        clock=clock,
    )
    assert await ledger.balance(db_session, portfolio.id) == Decimal("5.00")

    with pytest.raises(OrderRejected, match="charges"):
        await place_order(
            db_session,
            clock,
            store,
            portfolio=portfolio,
            request=OrderRequest(
                instrument_id=penny.id,
                side=OrderSide.SELL,
                type=OrderType.MARKET,
                qty=Decimal("1"),
                limit_price=None,
                validity=Validity.DAY,
            ),
            sessions=sessions(),
        )
    assert await ledger.balance(db_session, portfolio.id) >= 0


async def test_a_second_sale_the_same_day_is_not_rejected_for_a_charge_it_will_not_pay(
    db_session, redis_client
) -> None:
    """The DP charge is once per scrip per day, and the estimate must say so.

    Assuming it always applies overstates a second same-day sale's charges by
    ₹15.34. That was harmless until those charges began gating a rejection --
    at which point it would refuse a sale the fill would happily make, naming
    a charge it would never levy.
    """
    clock = FakeClock(OPEN)
    portfolio = await make_portfolio(db_session)
    penny = await make_instrument(db_session, symbol="PENNY", isin="INE000002A01")
    store = TickStore(redis_client, clock)
    await seed_price(db_session, store, penny, "2.00")

    await place_order(
        db_session,
        clock,
        store,
        portfolio=portfolio,
        request=market_buy(penny, "30"),
        sessions=sessions(),
    )

    def sell_one() -> OrderRequest:
        return OrderRequest(
            instrument_id=penny.id,
            side=OrderSide.SELL,
            type=OrderType.MARKET,
            qty=Decimal("1"),
            limit_price=None,
            validity=Validity.DAY,
        )

    # The first sale of the day pays the DP charge, so it needs cash behind it.
    first = await place_order(
        db_session, clock, store, portfolio=portfolio, request=sell_one(), sessions=sessions()
    )
    assert first.fill is not None
    assert Decimal(first.fill.charges["dp"]) == Decimal("15.34")

    # Now drain to well under ₹15.34. A second sale owes no DP charge, so it
    # is affordable -- and must be accepted.
    balance = await ledger.balance(db_session, portfolio.id)
    await ledger.append(
        db_session,
        portfolio_id=portfolio.id,
        amount=-(balance - Decimal("0.50")),
        kind=LedgerType.CHARGES,
        clock=clock,
    )
    second = await place_order(
        db_session, clock, store, portfolio=portfolio, request=sell_one(), sessions=sessions()
    )
    assert second.fill is not None
    assert Decimal(second.fill.charges["dp"]) == Decimal("0.00")
    assert await ledger.balance(db_session, portfolio.id) > Decimal("0.50")


# --- §4.3: a position reaching zero spends its exit plan, end to end ------
#
# `test_fills.py` pins the rule itself (the plan row disappears inside
# `execute_fill`). These two pin the half that only this module can: the
# watch-set entry, which `place_order` narrows *after* its commit, because
# Redis must never be written ahead of the Postgres write it reflects.
#
# Two days after `OPEN`, on the injected `FakeClock` `set_plan` now reads --
# so this fixture is in the future for every run of this suite rather than
# only until a real calendar date passes.
EXIT_DATE = date(2026, 9, 30)


async def _held_with_a_plan(db_session, clock, redis_client, portfolio, inst):
    holding = await make_holding(db_session, portfolio.id, inst.id)  # qty=100
    await set_plan(
        db_session,
        clock,
        redis_client,
        holding=holding,
        stop_loss=Decimal("1100.00"),
        target=Decimal("1400.00"),
        exit_date=EXIT_DATE,
    )
    assert inst.id in await watched_instruments(redis_client)  # the premise
    return holding


def market_sell(inst, qty: str) -> OrderRequest:
    return OrderRequest(
        instrument_id=inst.id,
        side=OrderSide.SELL,
        type=OrderType.MARKET,
        qty=Decimal(qty),
        limit_price=None,
        validity=Validity.DAY,
    )


async def test_selling_the_whole_position_by_hand_spends_the_plan_and_unwatches_it(
    db_session, redis_client
) -> None:
    # The sequence a trader takes every day, driven through the real order
    # path: hold 100 with a stop, sell all 100 at the market. Both halves are
    # asserted, because each can fail on its own -- the row (Postgres, inside
    # the fill) and the watch-set entry (Redis, after the commit).
    clock = FakeClock(OPEN)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await seed_price(db_session, store, inst)
    holding = await _held_with_a_plan(db_session, clock, redis_client, portfolio, inst)

    placed = await place_order(
        db_session,
        clock,
        store,
        portfolio=portfolio,
        request=market_sell(inst, "100"),
        sessions=sessions(),
    )

    assert placed.order.status == OrderStatus.FILLED
    assert await get_plan(db_session, holding_id=holding.id) is None
    assert inst.id not in await watched_instruments(redis_client)


async def test_selling_part_of_the_position_by_hand_keeps_the_plan_and_the_watch(
    db_session, redis_client
) -> None:
    # 100 -> 60. §4.3 keeps the plan for the remaining quantity, so the stop,
    # the target and the exit date all survive -- and the instrument has to
    # stay watched, or the surviving stop would never fire again.
    clock = FakeClock(OPEN)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await seed_price(db_session, store, inst)
    holding = await _held_with_a_plan(db_session, clock, redis_client, portfolio, inst)

    placed = await place_order(
        db_session,
        clock,
        store,
        portfolio=portfolio,
        request=market_sell(inst, "40"),
        sessions=sessions(),
    )

    assert placed.order.status == OrderStatus.FILLED
    assert holding.qty == Decimal("60")
    survived = await get_plan(db_session, holding_id=holding.id)
    assert survived is not None
    assert survived.stop_loss == Decimal("1100.0000")
    assert survived.target == Decimal("1400.0000")
    assert survived.exit_date == EXIT_DATE
    assert inst.id in await watched_instruments(redis_client)


async def test_closing_one_portfolios_position_keeps_a_siblings_instrument_watched(
    db_session, redis_client
) -> None:
    # Two portfolios holding the same instrument, each with its own plan. One
    # sells out completely: its plan goes, the other's stays, and the
    # instrument must stay in the watch set -- an unconditional `srem` after
    # the fill would pass the test above and silently stop the sibling's stop
    # from ever firing.
    clock = FakeClock(OPEN)
    portfolio = await make_portfolio(db_session)
    other = await make_portfolio(db_session, email="other@example.com")
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await seed_price(db_session, store, inst)
    holding = await _held_with_a_plan(db_session, clock, redis_client, portfolio, inst)
    sibling = await _held_with_a_plan(db_session, clock, redis_client, other, inst)

    await place_order(
        db_session,
        clock,
        store,
        portfolio=portfolio,
        request=market_sell(inst, "100"),
        sessions=sessions(),
    )

    assert await get_plan(db_session, holding_id=holding.id) is None
    assert await get_plan(db_session, holding_id=sibling.id) is not None
    assert inst.id in await watched_instruments(redis_client)


async def test_a_watch_set_failure_does_not_fail_an_order_that_already_filled(
    db_session, redis_client, monkeypatch, caplog
) -> None:
    # `place_order` is a request path with no per-row guard above it, so the
    # post-commit watch-set settle must not be able to turn a filled,
    # committed order into an error the trader sees. The failure direction is
    # safe by construction (a watch-set entry left behind for a plan that is
    # gone, corrected by the streamer's next refresh), so absorbing it is
    # right -- but absorbing it silently would not be, hence the log.
    #
    # Round 5: the absorbing now happens inside `settle_watch_entry` itself
    # rather than in this function's guard, because its post-commit
    # precondition holds at every call site -- so the log line asserted below
    # is that function's, not `place_order`'s.
    clock = FakeClock(OPEN)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await seed_price(db_session, store, inst)
    holding = await _held_with_a_plan(db_session, clock, redis_client, portfolio, inst)

    async def _unusable_srem(*args, **kwargs):
        raise RedisError("the watch set is unavailable")

    monkeypatch.setattr(redis_client, "srem", _unusable_srem)

    with caplog.at_level(logging.WARNING):
        placed = await place_order(
            db_session,
            clock,
            store,
            portfolio=portfolio,
            request=market_sell(inst, "100"),
            sessions=sessions(),
        )

    assert placed.order.status == OrderStatus.FILLED
    assert placed.fill is not None
    # Postgres is still the record: the plan is gone, only its watch-set
    # entry was left behind.
    assert await get_plan(db_session, holding_id=holding.id) is None
    assert inst.id in await watched_instruments(redis_client)  # stale, not evicted
    assert any("watch-set entry could not be removed" in r.message for r in caplog.records)


async def test_a_database_fault_in_the_watch_set_settle_does_not_fail_a_filled_order(
    db_session, redis_client, monkeypatch, caplog
) -> None:
    """X1 (round 5). `settle_watch_entry` swallows its own `RedisError`, but

    its one Postgres read it does not -- a transient database fault there
    still reaches `place_order`, on an order that is already committed,
    filled and plan-spent. Reporting that as a failure is the worst possible
    answer: a trader who re-submits on it doubles a buy or double-sells.

    Round 4's guard caught `RedisError` alone and justified excluding
    `SQLAlchemyError` by claiming the response could not be rendered from a
    poisoned session anyway. That claim was false, and this test is also what
    disproves it: the session below is *genuinely* poisoned by a failed
    flush, and every read the route performs still succeeds, because
    `expire_on_commit=False` (platform/db.py) leaves them as identity-map
    hits that issue no SQL. Hence the deliberate absence of a rollback --
    which would expire `order` and break exactly those reads.
    """
    clock = FakeClock(OPEN)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await seed_price(db_session, store, inst)
    holding = await _held_with_a_plan(db_session, clock, redis_client, portfolio, inst)
    holding_id = holding.id  # captured for the post-rollback reads at the end

    async def _poisoning_settle(session, redis, *, instrument_id):
        # A failing *statement*, which is the shape of the real fault: the
        # only thing `settle_watch_entry` does before the `srem` is one
        # SELECT. Deliberately not a failing flush -- that additionally
        # leaves a pending ORM object and sets the session's own
        # `_rollback_exception`, which makes even identity-map reads raise
        # `PendingRollbackError` and so would be testing a harsher fault
        # than this code path can produce.
        await session.execute(text("SELECT 1 / 0"))

    monkeypatch.setattr(exit_plans_module, "settle_watch_entry", _poisoning_settle)

    with caplog.at_level(logging.WARNING):
        placed = await place_order(
            db_session,
            clock,
            store,
            portfolio=portfolio,
            request=market_sell(inst, "100"),
            sessions=sessions(),
        )

    # Returned normally rather than raising -- the order really did fill.
    assert placed.order.status == OrderStatus.FILLED
    assert placed.fill is not None
    # Everything `routes.py`'s `_order_out` reads to render the response,
    # read here on the poisoned session exactly as the route would.
    assert placed.order.qty == Decimal("100")
    assert placed.order.side == OrderSide.SELL
    assert await db_session.get(Instrument, inst.id) is not None
    assert any("could not be settled" in r.message for r in caplog.records)
    order_id = placed.order.id
    # The fill is durable despite the poisoned transaction, because
    # `place_order` committed before the settle ran. The rollback here is the
    # test's own cleanup -- it is what `get_db` does at request end -- and it
    # expires every ORM object, which is why the two ids were captured first.
    await db_session.rollback()
    assert await get_plan(db_session, holding_id=holding_id) is None
    settled = await db_session.get(Order, order_id)
    assert settled is not None and settled.status == OrderStatus.FILLED


async def test_a_watch_set_failure_does_not_fail_a_pending_limit_order_either(
    db_session, redis_client, monkeypatch, caplog
) -> None:
    """The mirror of the two tests above, on the *other* watch-set write.

    `place_order` adds a pending limit order's instrument to the watch set
    after its commit, and that `sadd` has the same post-commit shape as the
    `settle_watch_entry` call on the filled path: the order is already
    durable, with its cash reservation already booked, so raising cannot
    un-place it. It can only report a placed order as failed -- which
    `api/errors.py` renders as a 500 -- and a trader who re-submits on that
    places a *second* order with a second reservation.

    Missing the *add* is genuinely the dangerous direction, unlike the stale
    *remove* `settle_watch_entry` swallows. It is still not a reason to
    raise, because raising does not add the entry: the entry is missing
    either way, and only `refresh_watch_set` (tested in `test_exit_plans.py`)
    recovers it. So the asserted outcome is a placed order, a stale-free
    watch set, and a log line saying so.
    """
    clock = FakeClock(OPEN)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await seed_price(db_session, store, inst, "1250.00")

    async def _unusable_sadd(*args, **kwargs):
        raise RedisError("the watch set is unavailable")

    monkeypatch.setattr(redis_client, "sadd", _unusable_sadd)

    request = OrderRequest(
        instrument_id=inst.id,
        side=OrderSide.BUY,
        type=OrderType.LIMIT,
        qty=Decimal("10"),
        limit_price=Decimal("1200.00"),  # below the 1250 market, so it stays pending
        validity=Validity.DAY,
    )
    with caplog.at_level(logging.WARNING):
        placed = await place_order(
            db_session, clock, store, portfolio=portfolio, request=request, sessions=sessions()
        )

    # Returned normally rather than raising -- the order really was placed.
    assert placed.order.status == OrderStatus.PENDING
    assert placed.fill is None
    assert placed.order.reserved_amount is not None  # cash really is reserved
    # Everything `routes.py`'s `_order_out` reads to render the response, read
    # here exactly as the route would -- there is no rollback on this path, so
    # these are identity-map hits that issue no SQL.
    assert placed.order.qty == Decimal("10")
    assert placed.order.limit_price == Decimal("1200.0000")
    # Postgres is the record and it is correct; only the Redis half is missing.
    assert inst.id not in await watched_instruments(redis_client)
    assert any("could not be added to the watch set" in r.message for r in caplog.records)

    order_id = placed.order.id
    await db_session.rollback()  # what `get_db` does at request end
    committed = await db_session.get(Order, order_id)
    assert committed is not None and committed.status == OrderStatus.PENDING
