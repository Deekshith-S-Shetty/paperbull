import logging
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from sqlalchemy import select

from paperbull.market_data.calendar.domain import TradingCalendar
from paperbull.market_data.candles.models import CandleDaily, CandleMinute
from paperbull.market_data.live.store import TickStore
from paperbull.market_data.sessions import NseSessions
from paperbull.platform.clock import FakeClock
from paperbull.trading.enums import (
    DataQuality,
    OrderSide,
    OrderStatus,
    OrderType,
    PortfolioStatus,
    Validity,
)
from paperbull.trading.models import Fill, Order
from paperbull.trading.opening import fills_at_open as real_fills_at_open
from paperbull.trading.orders import place_order
from paperbull.trading.sweeps import fill_at_session_open
from paperbull.trading.validation import OrderRequest

from .test_ledger import make_portfolio
from .test_schema import make_instrument

DAY = date(2026, 9, 11)  # a Friday -- a trading day with no calendar override needed
OPEN_TS = datetime(2026, 9, 11, 3, 45, tzinfo=UTC)  # 09:15 IST, the session's open
# Thursday 18:30 IST: after the previous session's close, so `place_order`
# leaves a market order PENDING with cash reserved rather than filling it.
CLOSED_PREVIOUS_EVENING = datetime(2026, 9, 10, 13, 0, tzinfo=UTC)


def sessions() -> NseSessions:
    return NseSessions(TradingCalendar([]))


async def _seed_prior_close(db_session, inst) -> None:
    """A daily candle the evening before, so `place_order` has a reference

    price to quote and reserve against. The sweep's actual fill price never
    comes from this row -- it comes from the next morning's opening minute
    bar, seeded separately by each test.
    """
    db_session.add(
        CandleDaily(
            instrument_id=inst.id,
            trade_date=date(2026, 9, 10),
            open=Decimal("1240.00"),
            high=Decimal("1245.00"),
            low=Decimal("1235.00"),
            close=Decimal("1240.00"),
            prev_close=Decimal("1240.00"),
            volume=1_000_000,
            turnover=Decimal("1240000000"),
            source="nse_bhavcopy",
        )
    )
    await db_session.flush()


async def _seed_open(db_session, inst, price: str = "1250.00") -> None:
    db_session.add(
        CandleMinute(
            instrument_id=inst.id,
            ts=OPEN_TS,
            open=Decimal(price),
            high=Decimal("1255.00"),
            low=Decimal("1249.00"),
            close=Decimal("1252.00"),
            volume=500,
            source="upstox_ws",
        )
    )
    await db_session.commit()


async def test_a_market_order_queued_overnight_fills_at_the_session_open(
    db_session, redis_client
) -> None:
    # Placed while the market was shut, so place_order left it pending with
    # cash reserved. This is the sweep that was missing: without it the
    # order sits pending forever, which is what every screen in M2c had to
    # say out loud.
    clock = FakeClock(CLOSED_PREVIOUS_EVENING)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await _seed_prior_close(db_session, inst)

    placed = await place_order(
        db_session,
        clock,
        store,
        portfolio=portfolio,
        request=OrderRequest(
            instrument_id=inst.id,
            side=OrderSide.BUY,
            type=OrderType.MARKET,
            qty=Decimal("10"),
            limit_price=None,
            validity=Validity.GTC,
        ),
        sessions=sessions(),
    )
    assert placed.order.status == OrderStatus.PENDING

    await _seed_open(db_session, inst)

    clock.set(OPEN_TS + timedelta(minutes=2))
    filled = await fill_at_session_open(db_session, clock, sessions=sessions())

    assert filled == 1
    await db_session.refresh(placed.order)
    assert placed.order.status == OrderStatus.FILLED
    fill = await db_session.scalar(select(Fill).where(Fill.order_id == placed.order.id))
    assert fill is not None
    # Buy slippage moves the price *up* from the open, never down.
    assert fill.price >= Decimal("1250.0000")
    # Never recorded as live: this price describes a moment that has passed.
    assert fill.data_quality == DataQuality.DELAYED
    # The reservation is gone; the fill moved cash by turnover plus charges.
    assert placed.order.reserved_amount is None


async def test_a_limit_order_the_open_does_not_reach_stays_pending(
    db_session, redis_client
) -> None:
    # A limit buy at 1200 against a session that opened at 1250. The sweep
    # must leave it alone, not fill it at the open -- and must not consume
    # its reservation either.
    clock = FakeClock(CLOSED_PREVIOUS_EVENING)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await _seed_prior_close(db_session, inst)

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
            limit_price=Decimal("1200.00"),
            validity=Validity.GTC,
        ),
        sessions=sessions(),
    )
    assert placed.order.status == OrderStatus.PENDING

    await _seed_open(db_session, inst)

    clock.set(OPEN_TS + timedelta(minutes=2))
    filled = await fill_at_session_open(db_session, clock, sessions=sessions())

    assert filled == 0
    await db_session.refresh(placed.order)
    assert placed.order.status == OrderStatus.PENDING
    assert placed.order.reserved_amount is not None


async def test_a_limit_order_already_crossed_by_the_open_fills_with_no_slippage(
    db_session, redis_client
) -> None:
    # A limit buy at 1300 against a session that opened at 1250 -- already
    # crossed, so the sweep must fill it. Global Constraints: a limit order
    # gets no slippage, so the fill must book the open exactly, never the
    # open nudged up the way a market order's would be.
    clock = FakeClock(CLOSED_PREVIOUS_EVENING)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await _seed_prior_close(db_session, inst)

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
            limit_price=Decimal("1300.00"),
            validity=Validity.GTC,
        ),
        sessions=sessions(),
    )
    assert placed.order.status == OrderStatus.PENDING

    await _seed_open(db_session, inst)

    clock.set(OPEN_TS + timedelta(minutes=2))
    filled = await fill_at_session_open(db_session, clock, sessions=sessions())

    assert filled == 1
    await db_session.refresh(placed.order)
    assert placed.order.status == OrderStatus.FILLED
    fill = await db_session.scalar(select(Fill).where(Fill.order_id == placed.order.id))
    assert fill is not None
    assert fill.price == Decimal("1250.0000")


async def test_the_sweep_skips_an_archived_portfolio(db_session, redis_client) -> None:
    # `reset_portfolio` cancels pending orders before archiving, so a pending
    # order on an archived portfolio should be unreachable through the real
    # flow -- which is exactly why it is worth pinning directly: bypass that
    # flow and archive the portfolio out from under its own pending order.
    # If a pending order ever does exist on an archived portfolio, filling
    # it would move money in a portfolio the user can no longer see.
    clock = FakeClock(CLOSED_PREVIOUS_EVENING)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await _seed_prior_close(db_session, inst)

    placed = await place_order(
        db_session,
        clock,
        store,
        portfolio=portfolio,
        request=OrderRequest(
            instrument_id=inst.id,
            side=OrderSide.BUY,
            type=OrderType.MARKET,
            qty=Decimal("10"),
            limit_price=None,
            validity=Validity.GTC,
        ),
        sessions=sessions(),
    )
    assert placed.order.status == OrderStatus.PENDING

    portfolio.status = PortfolioStatus.ARCHIVED
    await db_session.commit()

    await _seed_open(db_session, inst)

    clock.set(OPEN_TS + timedelta(minutes=2))
    filled = await fill_at_session_open(db_session, clock, sessions=sessions())

    assert filled == 0
    await db_session.refresh(placed.order)
    assert placed.order.status == OrderStatus.PENDING


async def test_a_corrupt_order_is_skipped_so_the_rest_of_the_sweep_still_fills(
    db_session, redis_client, caplog, monkeypatch
) -> None:
    # `fills_at_open` raises ValueError on an order type/side validation
    # should never have let through -- a corrupted row, not a price
    # question. The database's own CHECK constraints (`ck_orders_type`,
    # `ck_orders_side`) mean such a row can never actually be persisted
    # through any path this codebase offers, so the only honest way to
    # exercise the *sweep's* handling of that raise (as opposed to
    # `fills_at_open`'s own raise, already pinned in test_opening.py) is to
    # make a real, legitimately-placed order raise it, the same way a future
    # corruption bug in `fills_at_open` itself would.
    #
    # If that raise escaped this sweep's per-order loop, one bad row would
    # silently stop every *other* pending order in the whole market from
    # filling that session -- strictly worse than the silent type/side
    # default `pricing.py` was just hardened against. This pins the catch:
    # the bad order is skipped and logged, and the good order placed beside
    # it still fills.
    clock = FakeClock(CLOSED_PREVIOUS_EVENING)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await _seed_prior_close(db_session, inst)

    async def _place(qty: str) -> Order:
        placed = await place_order(
            db_session,
            clock,
            store,
            portfolio=portfolio,
            request=OrderRequest(
                instrument_id=inst.id,
                side=OrderSide.BUY,
                type=OrderType.MARKET,
                qty=Decimal(qty),
                limit_price=None,
                validity=Validity.GTC,
            ),
            sessions=sessions(),
        )
        assert placed.order.status == OrderStatus.PENDING
        return placed.order

    good = await _place("10")
    bad = await _place("5")

    def _flaky_fills_at_open(order: Order, open_price: Decimal) -> bool:
        if order.id == bad.id:
            raise ValueError(f"fills_at_open: unknown order type {order.type!r}")
        return real_fills_at_open(order, open_price)

    monkeypatch.setattr("paperbull.trading.sweeps.fills_at_open", _flaky_fills_at_open)

    await _seed_open(db_session, inst)

    clock.set(OPEN_TS + timedelta(minutes=2))
    with caplog.at_level(logging.WARNING):
        filled = await fill_at_session_open(db_session, clock, sessions=sessions())

    assert filled == 1
    await db_session.refresh(good)
    await db_session.refresh(bad)
    assert good.status == OrderStatus.FILLED
    assert bad.status == OrderStatus.PENDING
    assert any("corrupt" in r.message for r in caplog.records)
