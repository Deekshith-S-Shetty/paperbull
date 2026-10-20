import json
import logging
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from redis.exceptions import RedisError
from sqlalchemy import select

from paperbull.market_data.calendar.domain import TradingCalendar
from paperbull.market_data.candles.models import CandleDaily, CandleMinute
from paperbull.market_data.live.store import Quote, TickStore
from paperbull.market_data.sessions import NseSessions
from paperbull.platform.clock import FakeClock
from paperbull.trading import sweeps as sweeps_module
from paperbull.trading.enums import (
    DataQuality,
    OrderSide,
    OrderStatus,
    OrderType,
    PortfolioStatus,
    TriggerReason,
    Validity,
)
from paperbull.trading.events import ORDER_CHANNEL
from paperbull.trading.exit_plans import get_plan, set_plan, watched_instruments
from paperbull.trading.models import Fill, Order
from paperbull.trading.opening import crosses as real_crosses
from paperbull.trading.opening import fills_at_open as real_fills_at_open
from paperbull.trading.orders import place_order
from paperbull.trading.pricing import apply_slippage as real_apply_slippage
from paperbull.trading.sweeps import fill_at_session_open, fill_crossing_limits, fire_due_exit_dates
from paperbull.trading.validation import OrderRequest

from .test_ledger import make_portfolio
from .test_schema import make_holding, make_instrument

DAY = date(2026, 9, 11)  # a Friday -- a trading day with no calendar override needed
OPEN_TS = datetime(2026, 9, 11, 3, 45, tzinfo=UTC)  # 09:15 IST, the session's open
# Thursday 18:30 IST: after the previous session's close, so `place_order`
# leaves a market order PENDING with cash reserved rather than filling it.
CLOSED_PREVIOUS_EVENING = datetime(2026, 9, 10, 13, 0, tzinfo=UTC)

# The exit-date fixtures: the Friday after `DAY` and the Saturday after it,
# under the *empty* `TradingCalendar` these tests use (no holiday overrides),
# independent of whichever days NSE actually observes. Like `DAY`/`OPEN_TS`
# above they only ever face a `FakeClock` -- `set_plan` judges a past exit
# date against the injected clock (§2.4), not `SystemClock` -- so nothing
# here depends on the real calendar and no fixture below expires.
EXIT_FRIDAY = date(2026, 9, 18)
EXIT_SATURDAY = date(2026, 9, 19)
EXIT_FRIDAY_OPEN_TS = datetime(2026, 9, 18, 3, 45, tzinfo=UTC)  # 09:15 IST
EXIT_FRIDAY_1520_IST = datetime(2026, 9, 18, 9, 50, tzinfo=UTC)  # 15:20 IST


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
    filled = await fill_at_session_open(db_session, clock, sessions=sessions(), redis=redis_client)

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
    filled = await fill_at_session_open(db_session, clock, sessions=sessions(), redis=redis_client)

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
    filled = await fill_at_session_open(db_session, clock, sessions=sessions(), redis=redis_client)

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
    filled = await fill_at_session_open(db_session, clock, sessions=sessions(), redis=redis_client)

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
        filled = await fill_at_session_open(
            db_session, clock, sessions=sessions(), redis=redis_client
        )

    assert filled == 1
    await db_session.refresh(good)
    await db_session.refresh(bad)
    assert good.status == OrderStatus.FILLED
    assert bad.status == OrderStatus.PENDING
    assert any("corrupt" in r.message for r in caplog.records)


async def test_a_corrupt_side_inside_pricing_is_also_caught_so_the_sweep_survives(
    db_session, redis_client, monkeypatch
) -> None:
    # `fills_at_open` returns True for a MARKET order unconditionally,
    # *before* the side check that only a LIMIT order ever reaches -- so a
    # market order with a corrupted side cannot raise there. It can only
    # raise inside the pricing step (`_priced`, via `apply_slippage`), which
    # is a different line entirely. The per-order `try` in
    # `fill_at_session_open` has to wrap that pricing step too, not just the
    # `fills_at_open` call, or this exact failure escapes uncaught and takes
    # the whole sweep down with it -- the hazard the Task 5 report flagged
    # by reading the code, pinned here so narrowing the `try` back to just
    # `fills_at_open` cannot happen silently.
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

    real_priced = sweeps_module._priced

    async def _flaky_priced(session, order, open_price, *, today):
        if order.id == bad.id:
            # The genuine raise a corrupted side produces -- `apply_slippage`
            # itself rejects an unrecognised side -- surfacing from inside
            # the pricing step, not from `fills_at_open`.
            return real_apply_slippage(
                side="short", reference=open_price, fraction=Decimal("0"), tick=None
            )
        return await real_priced(session, order, open_price, today=today)

    monkeypatch.setattr(sweeps_module, "_priced", _flaky_priced)

    await _seed_open(db_session, inst)

    clock.set(OPEN_TS + timedelta(minutes=2))
    filled = await fill_at_session_open(db_session, clock, sessions=sessions(), redis=redis_client)

    assert filled == 1
    await db_session.refresh(good)
    await db_session.refresh(bad)
    assert good.status == OrderStatus.FILLED
    assert bad.status == OrderStatus.PENDING


async def test_the_sweep_slippage_uses_the_sweep_days_adtv_not_the_orders_placed_at_day(
    db_session, redis_client
) -> None:
    # The ADTV window for slippage must be keyed on the sweep's trading day,
    # not the order's `placed_at` day -- a GTC order can sit pending for
    # weeks, so the two dates can genuinely differ, and the daily candle in
    # between is real data the fill has to account for. Two CandleDaily rows
    # with far-apart turnovers pin the correct key: Sept 10 (`placed_at`'s
    # date) alone gives one ADTV; Sept 10 + Sept 11 (today, the sweep's
    # date) averaged together gives a materially different one.
    clock = FakeClock(CLOSED_PREVIOUS_EVENING)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)

    db_session.add(
        CandleDaily(
            instrument_id=inst.id,
            trade_date=date(2026, 9, 10),  # the order's placed_at date
            open=Decimal("1240.00"),
            high=Decimal("1245.00"),
            low=Decimal("1235.00"),
            close=Decimal("1240.00"),
            prev_close=Decimal("1240.00"),
            volume=100_000,
            turnover=Decimal("10000000.00"),
            source="nse_bhavcopy",
        )
    )
    await db_session.flush()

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

    # A second daily candle dated the sweep's trading day (today), with a far
    # smaller turnover. If the ADTV lookup keys on `order.placed_at` (Sept 10)
    # instead of `today` (Sept 11), this row postdates that key and is
    # invisible to it, and the fraction below never moves.
    db_session.add(
        CandleDaily(
            instrument_id=inst.id,
            trade_date=DAY,  # Sept 11, the sweep's trading day
            open=Decimal("1250.00"),
            high=Decimal("1250.00"),
            low=Decimal("1250.00"),
            close=Decimal("1250.00"),
            prev_close=Decimal("1240.00"),
            volume=1,
            turnover=Decimal("1.00"),
            source="nse_bhavcopy",
        )
    )
    await _seed_open(db_session, inst)

    clock.set(OPEN_TS + timedelta(minutes=2))
    filled = await fill_at_session_open(db_session, clock, sessions=sessions(), redis=redis_client)

    assert filled == 1
    fill = await db_session.scalar(select(Fill).where(Fill.order_id == placed.order.id))
    assert fill is not None
    # ADTV keyed on `today` = mean(10,000,000, 1) = 5,000,000.5; fraction =
    # 0.0005 + 0.10 x (12,500 / 5,000,000.5) = 0.00075; 1250 x 1.00075 =
    # 1250.9375, aligned up to the 5-paise tick = 1250.95. Keyed on
    # `order.placed_at` (Sept 10) instead, the Sept 11 row would be invisible,
    # ADTV would be 10,000,000 alone, fraction 0.000625, and the fill would
    # book 1250.80 -- 15 paise away from this assertion.
    assert fill.price == Decimal("1250.9500")


async def test_a_market_sell_queued_overnight_fills_below_the_open(
    db_session, redis_client
) -> None:
    # Only BUY is exercised elsewhere in this file. Sell slippage works
    # against the trader exactly like buy slippage does -- down, never up --
    # and the sweep is where that direction is applied to a real fill price,
    # not just the per-function unit tests covering `apply_slippage` itself.
    clock = FakeClock(CLOSED_PREVIOUS_EVENING)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await _seed_prior_close(db_session, inst)
    await make_holding(db_session, portfolio.id, inst.id)  # qty=100, enough to sell 10

    placed = await place_order(
        db_session,
        clock,
        store,
        portfolio=portfolio,
        request=OrderRequest(
            instrument_id=inst.id,
            side=OrderSide.SELL,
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
    filled = await fill_at_session_open(db_session, clock, sessions=sessions(), redis=redis_client)

    assert filled == 1
    await db_session.refresh(placed.order)
    assert placed.order.status == OrderStatus.FILLED
    fill = await db_session.scalar(select(Fill).where(Fill.order_id == placed.order.id))
    assert fill is not None
    # Sell slippage moves the price *down* from the open, strictly, since a
    # market order's base 0.05% slippage always applies.
    assert fill.price < Decimal("1250.0000")


# --- the trigger pass: exit plans evaluated against the opening price -----
# (Task 5's deferred half, closed now that `fire_trigger` exists.)


async def test_a_stock_that_gapped_below_its_stop_sells_at_the_open(
    db_session, redis_client
) -> None:
    # The overnight gap: stop at 1200, previous close 1250 (seeded but
    # irrelevant to the fill itself), session opens at 1100. The stop price
    # never traded, so the fill is at 1100 -- filling at 1200 would invent
    # 100 rupees a share the market never offered.
    clock = FakeClock(CLOSED_PREVIOUS_EVENING)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    await _seed_prior_close(db_session, inst)
    holding = await make_holding(db_session, portfolio.id, inst.id)  # qty=100
    await set_plan(
        db_session,
        clock,
        redis_client,
        holding=holding,
        stop_loss=Decimal("1200.00"),
        target=None,
        exit_date=None,
    )

    await _seed_open(db_session, inst, price="1100.00")

    clock.set(OPEN_TS + timedelta(minutes=2))
    filled = await fill_at_session_open(db_session, clock, sessions=sessions(), redis=redis_client)

    # No *queued* order existed to fill -- the trigger's own sell is not one
    # of those, which is what pins that `filled` still counts only the
    # queued-order loop's own work.
    assert filled == 0
    order = await db_session.scalar(select(Order).where(Order.trigger_reason.is_not(None)))
    assert order is not None
    assert order.trigger_reason == TriggerReason.STOP_LOSS
    fill = await db_session.scalar(select(Fill).where(Fill.order_id == order.id))
    assert fill is not None
    assert fill.price <= Decimal("1100.0000")  # at the open, after sell slippage


async def test_a_gapped_stop_sells_before_a_queued_buy_adds_to_the_position(
    db_session, redis_client
) -> None:
    # A protective instruction the trader set beats an order they placed
    # before the gap existed. Pinned by insertion order of the two fills
    # (`Fill.id`, an Identity column) rather than `filled_at`: both fills
    # share one `FakeClock` instant here, so a `filled_at` comparison would
    # be a tie, not a real ordering signal -- `id` reflects the actual
    # INSERT order within this call, which is exactly what "triggers before
    # orders" means.
    clock = FakeClock(CLOSED_PREVIOUS_EVENING)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await _seed_prior_close(db_session, inst)
    holding = await make_holding(db_session, portfolio.id, inst.id)  # qty=100
    await set_plan(
        db_session,
        clock,
        redis_client,
        holding=holding,
        stop_loss=Decimal("1200.00"),
        target=None,
        exit_date=None,
    )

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

    await _seed_open(db_session, inst, price="1100.00")

    clock.set(OPEN_TS + timedelta(minutes=2))
    filled = await fill_at_session_open(db_session, clock, sessions=sessions(), redis=redis_client)

    assert filled == 1  # the queued buy
    trigger_order = await db_session.scalar(select(Order).where(Order.trigger_reason.is_not(None)))
    assert trigger_order is not None
    trigger_fill = await db_session.scalar(select(Fill).where(Fill.order_id == trigger_order.id))
    queued_fill = await db_session.scalar(select(Fill).where(Fill.order_id == placed.order.id))
    assert trigger_fill is not None and queued_fill is not None
    assert trigger_fill.id < queued_fill.id


# --- fire_due_exit_dates: §4.3's clock-driven exit-date trigger ------------


async def test_an_exit_date_fires_on_the_last_trading_day_before_it(
    db_session, redis_client
) -> None:
    # Exit date is a Saturday; the last trading day at or before it is the
    # Friday, so the sweep must fire on Friday rather than never. Mutation:
    # comparing "exit_date == today" instead of "last trading day <=
    # exit_date" makes this fail, since the Saturday exit date never equals
    # the Friday clock.
    clock = FakeClock(EXIT_FRIDAY_1520_IST)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    holding = await make_holding(db_session, portfolio.id, inst.id)
    await set_plan(
        db_session,
        clock,
        redis_client,
        holding=holding,
        stop_loss=None,
        target=None,
        exit_date=EXIT_SATURDAY,
    )
    db_session.add(
        CandleMinute(
            instrument_id=inst.id,
            ts=EXIT_FRIDAY_OPEN_TS,
            open=Decimal("1300.00"),
            high=Decimal("1310.00"),
            low=Decimal("1290.00"),
            close=Decimal("1300.00"),
            volume=500,
            source="upstox_ws",
        )
    )
    await db_session.commit()

    fired = await fire_due_exit_dates(db_session, clock, sessions=sessions(), redis=redis_client)

    assert fired == 1
    order = await db_session.scalar(
        select(Order).where(Order.trigger_reason == TriggerReason.EXIT_DATE)
    )
    assert order is not None and order.status == OrderStatus.FILLED
    await db_session.refresh(holding)
    assert holding.qty == Decimal("0")  # the whole position, sold


async def test_an_exit_date_in_the_future_does_not_fire(db_session, redis_client) -> None:
    # D2: a price must exist here, or this passes for the wrong reason --
    # with no CandleMinute/CandleDaily at all, `_current_price` returns
    # `None` regardless of the due-date guard, so deleting that guard
    # entirely (`if effective > today: continue`) would still pass this
    # test. Seeding a bar makes it actually exercise the guard.
    clock = FakeClock(EXIT_FRIDAY_1520_IST)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    holding = await make_holding(db_session, portfolio.id, inst.id)
    await set_plan(
        db_session,
        clock,
        redis_client,
        holding=holding,
        stop_loss=None,
        target=None,
        exit_date=EXIT_FRIDAY + timedelta(days=7),
    )
    db_session.add(
        CandleMinute(
            instrument_id=inst.id,
            ts=EXIT_FRIDAY_OPEN_TS,
            open=Decimal("1300.00"),
            high=Decimal("1310.00"),
            low=Decimal("1290.00"),
            close=Decimal("1300.00"),
            volume=500,
            source="upstox_ws",
        )
    )
    await db_session.commit()

    assert (
        await fire_due_exit_dates(db_session, clock, sessions=sessions(), redis=redis_client) == 0
    )


async def test_the_exit_date_trigger_prices_off_the_latest_minute_bar_not_a_stale_daily_close(
    db_session, redis_client
) -> None:
    # A stale daily close from the day before, and a fresh minute bar from
    # today -- the trigger must price off the minute bar, never the stale
    # close. If it priced off the 1240.00 daily close instead, the fill
    # (sell slippage moves it down) would land at or below 1240, not
    # between 1240 and 1300.
    clock = FakeClock(EXIT_FRIDAY_1520_IST)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    holding = await make_holding(db_session, portfolio.id, inst.id)
    await set_plan(
        db_session,
        clock,
        redis_client,
        holding=holding,
        stop_loss=None,
        target=None,
        exit_date=EXIT_FRIDAY,
    )
    db_session.add(
        CandleDaily(
            instrument_id=inst.id,
            trade_date=EXIT_FRIDAY - timedelta(days=1),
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
    db_session.add(
        CandleMinute(
            instrument_id=inst.id,
            ts=EXIT_FRIDAY_OPEN_TS + timedelta(minutes=5),
            open=Decimal("1300.00"),
            high=Decimal("1305.00"),
            low=Decimal("1295.00"),
            close=Decimal("1300.00"),
            volume=500,
            source="upstox_ws",
        )
    )
    await db_session.commit()

    fired = await fire_due_exit_dates(db_session, clock, sessions=sessions(), redis=redis_client)

    assert fired == 1
    order = await db_session.scalar(
        select(Order).where(Order.trigger_reason == TriggerReason.EXIT_DATE)
    )
    assert order is not None
    fill = await db_session.scalar(select(Fill).where(Fill.order_id == order.id))
    assert fill is not None
    assert Decimal("1240.00") < fill.price < Decimal("1300.0000")


async def test_an_exit_date_due_with_no_price_data_at_all_is_skipped_and_logged(
    db_session, redis_client, caplog
) -> None:
    clock = FakeClock(EXIT_FRIDAY_1520_IST)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    holding = await make_holding(db_session, portfolio.id, inst.id)
    await set_plan(
        db_session,
        clock,
        redis_client,
        holding=holding,
        stop_loss=None,
        target=None,
        exit_date=EXIT_FRIDAY,
    )
    # Deliberately no CandleMinute and no CandleDaily for this instrument.

    with caplog.at_level(logging.WARNING):
        fired = await fire_due_exit_dates(
            db_session, clock, sessions=sessions(), redis=redis_client
        )

    assert fired == 0
    assert any("no price data" in r.message for r in caplog.records)
    assert await db_session.scalar(select(Order).where(Order.trigger_reason.is_not(None))) is None


async def test_an_exit_date_trigger_skips_an_archived_portfolio(db_session, redis_client) -> None:
    clock = FakeClock(EXIT_FRIDAY_1520_IST)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    holding = await make_holding(db_session, portfolio.id, inst.id)
    await set_plan(
        db_session,
        clock,
        redis_client,
        holding=holding,
        stop_loss=None,
        target=None,
        exit_date=EXIT_FRIDAY,
    )
    portfolio.status = PortfolioStatus.ARCHIVED
    await db_session.commit()

    assert (
        await fire_due_exit_dates(db_session, clock, sessions=sessions(), redis=redis_client) == 0
    )


# --- fix round 1: a bounded daily-close fallback (Critical 1) -------------


async def test_an_exit_date_trigger_refuses_to_fire_against_a_stale_daily_close(
    db_session, redis_client, caplog
) -> None:
    # The only unbounded price source anywhere in the codebase, before fix
    # round 1: a close from 400 days ago must be refused, not filled
    # against. The right response is to leave the plan unfired, exactly like
    # "no price data at all", not to widen the bound and invent a sell
    # nobody could have placed. Round 1 bounded this at `MAX_CANDLE_AGE`
    # (365 days, a *display* bound), which left 364 days of the same problem
    # permitted; the bound is now the previous trading session, pinned by
    # the two tests below.
    clock = FakeClock(EXIT_FRIDAY_1520_IST)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    holding = await make_holding(db_session, portfolio.id, inst.id)
    await set_plan(
        db_session,
        clock,
        redis_client,
        holding=holding,
        stop_loss=None,
        target=None,
        exit_date=EXIT_FRIDAY,
    )
    stale_date = EXIT_FRIDAY - timedelta(days=400)
    db_session.add(
        CandleDaily(
            instrument_id=inst.id,
            trade_date=stale_date,
            open=Decimal("4850.00"),
            high=Decimal("4850.00"),
            low=Decimal("4850.00"),
            close=Decimal("4850.00"),
            prev_close=Decimal("4850.00"),
            volume=1,
            turnover=Decimal("4850.00"),
            source="nse_bhavcopy",
        )
    )
    await db_session.commit()

    with caplog.at_level(logging.WARNING):
        fired = await fire_due_exit_dates(
            db_session, clock, sessions=sessions(), redis=redis_client
        )

    assert fired == 0
    assert await db_session.scalar(select(Order).where(Order.trigger_reason.is_not(None))) is None
    assert any("older than the" in r.message and str(inst.id) in r.message for r in caplog.records)


async def _plan_priced_only_by_a_daily_close(db_session, redis_client, clock, *, trade_date):
    """A due exit-date plan whose only price on file is one daily close.

    No minute bar at all, so `_current_price` has to fall through to the
    daily close -- which is the branch the staleness bound guards. The two
    tests below differ in exactly one value, `trade_date`, which is the
    point: the bound is the only thing deciding between them.
    """
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    holding = await make_holding(db_session, portfolio.id, inst.id)
    await set_plan(
        db_session,
        clock,
        redis_client,
        holding=holding,
        stop_loss=None,
        target=None,
        exit_date=EXIT_FRIDAY,
    )
    db_session.add(
        CandleDaily(
            instrument_id=inst.id,
            trade_date=trade_date,
            open=Decimal("1300.00"),
            high=Decimal("1300.00"),
            low=Decimal("1300.00"),
            close=Decimal("1300.00"),
            prev_close=Decimal("1300.00"),
            volume=1,
            turnover=Decimal("1300.00"),
            source="nse_bhavcopy",
        )
    )
    await db_session.commit()
    return inst


async def test_an_exit_date_trigger_fires_against_the_previous_sessions_close(
    db_session, redis_client
) -> None:
    # The companion to the refusal test above, and the reason the bound is
    # the previous session rather than today: the bhavcopy lands around
    # 18:30 IST (§3.2), hours after this 15:20 sweep, so the freshest daily
    # close on file at fire time is *always* the previous session's. A bound
    # of "today" would delete the daily fallback entirely -- it exists for
    # the deployment with no minute bars at all.
    clock = FakeClock(EXIT_FRIDAY_1520_IST)
    await _plan_priced_only_by_a_daily_close(
        db_session,
        redis_client,
        clock,
        trade_date=sessions().previous_trading_day(EXIT_FRIDAY),
    )

    fired = await fire_due_exit_dates(db_session, clock, sessions=sessions(), redis=redis_client)

    assert fired == 1
    order = await db_session.scalar(select(Order).where(Order.trigger_reason.is_not(None)))
    assert order is not None and order.status == OrderStatus.FILLED


async def test_an_exit_date_trigger_refuses_a_close_older_than_the_previous_session(
    db_session, redis_client, caplog
) -> None:
    # One session further back than the test above -- the Wednesday, not the
    # Thursday -- and the answer has to flip. Under the old 365-day bound
    # this fired, and so did a close 364 days older than this one: that is
    # the whole gap this bound closes, and 400-days-vs-30-days could not
    # measure it. §4.2 prices a market order at the LTP or at the session's
    # open, never off a close from a session that has already been and gone.
    clock = FakeClock(EXIT_FRIDAY_1520_IST)
    two_sessions_back = sessions().previous_trading_day(
        sessions().previous_trading_day(EXIT_FRIDAY)
    )
    inst = await _plan_priced_only_by_a_daily_close(
        db_session, redis_client, clock, trade_date=two_sessions_back
    )

    with caplog.at_level(logging.WARNING):
        fired = await fire_due_exit_dates(
            db_session, clock, sessions=sessions(), redis=redis_client
        )

    assert fired == 0
    assert await db_session.scalar(select(Order).where(Order.trigger_reason.is_not(None))) is None
    assert any(
        "older than the previous trading session" in r.message and str(inst.id) in r.message
        for r in caplog.records
    )


# --- fix round 1: is_suspended on the queued-order path (Critical 2) ------


async def test_a_suspended_instruments_queued_order_stays_pending(db_session, redis_client) -> None:
    # `fire_trigger` checks `is_suspended` itself (triggers.py), which
    # covers the tick path and the trigger pass above -- but the
    # queued-order loop never goes through `fire_trigger` at all, so it
    # needs its own check. Section 4.5: suspended is "not sellable"; the
    # order stays pending, same as a limit order the open hasn't reached.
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

    inst.is_suspended = True
    await db_session.commit()
    await _seed_open(db_session, inst)

    clock.set(OPEN_TS + timedelta(minutes=2))
    filled = await fill_at_session_open(db_session, clock, sessions=sessions(), redis=redis_client)

    assert filled == 0
    await db_session.refresh(placed.order)
    assert placed.order.status == OrderStatus.PENDING
    assert placed.order.reserved_amount is not None


# --- fix round 1: a per-plan guard on the trigger pass (Important 4) ------


async def test_a_failing_trigger_evaluation_does_not_abort_the_rest_of_the_sweep(
    db_session, redis_client, monkeypatch, caplog
) -> None:
    # One plan's evaluation raising must not abort every *other* plan's
    # trigger, and must not abort the queued-order loop directly below it
    # either -- the same harm the per-order `try` in that loop already
    # guards against (and the mutation is the same shape: delete this
    # loop's own `try`, and this test fails because the good plan's order
    # never fires and the queued buy below never runs either).
    #
    # Fix round 2: the fault injected below is a real `IntegrityError` from
    # a real flush (a bogus FK), not a bare `RuntimeError` raised before
    # any I/O -- a plain pre-I/O raise cannot tell "caught and logged" apart
    # from "caught, logged, but the transaction is still poisoned", and the
    # round 1 version of this test passed against a guard with no rollback
    # at all for exactly that reason. Catching this fault and recovering
    # (not just swallowing the Python exception) is what lets the *good*
    # plan's own `fire_trigger` call -- and the queued buy below it --
    # still succeed in the same transaction.
    clock = FakeClock(CLOSED_PREVIOUS_EVENING)
    portfolio = await make_portfolio(db_session)
    good_inst = await make_instrument(db_session, symbol="GOOD", isin="INE0000GOOD1")
    bad_inst = await make_instrument(db_session, symbol="BAD0", isin="INE0000BAD01")
    await _seed_prior_close(db_session, good_inst)
    await _seed_prior_close(db_session, bad_inst)
    good_holding = await make_holding(db_session, portfolio.id, good_inst.id)
    bad_holding = await make_holding(db_session, portfolio.id, bad_inst.id)
    await set_plan(
        db_session,
        clock,
        redis_client,
        holding=good_holding,
        stop_loss=Decimal("1200.00"),
        target=None,
        exit_date=None,
    )
    await set_plan(
        db_session,
        clock,
        redis_client,
        holding=bad_holding,
        stop_loss=Decimal("1200.00"),
        target=None,
        exit_date=None,
    )

    store = TickStore(redis_client, clock)
    placed = await place_order(
        db_session,
        clock,
        store,
        portfolio=portfolio,
        request=OrderRequest(
            instrument_id=good_inst.id,
            side=OrderSide.BUY,
            type=OrderType.MARKET,
            qty=Decimal("1"),
            limit_price=None,
            validity=Validity.GTC,
        ),
        sessions=sessions(),
    )
    assert placed.order.status == OrderStatus.PENDING
    bad_inst_id = bad_inst.id
    order_id = placed.order.id
    instrument_ids = (good_inst.id, bad_inst.id)

    real_fire_trigger = sweeps_module.fire_trigger
    calls = 0

    async def _flaky_fire_trigger(session, clock, *, plan, decision, data_quality, redis):
        # Keyed on the call *count*, not on a named plan (round 5). The
        # survey has no ORDER BY, so targeting one plan by id meant this
        # only exercised "the bad plan was reached first" when the row order
        # happened to cooperate -- and reverting round 2's scalar-id survey
        # to ORM entities then went undetected. Failing whichever plan is
        # reached first makes the *second* plan the one that has to survive a
        # rollback, every run.
        nonlocal calls
        calls += 1
        if calls == 1:
            # A real SQL-level failure (a foreign-key violation), reached
            # by a real flush -- not a plain Python raise before any I/O.
            # No savepoint of its own protects this insert (unlike
            # `fire_trigger`'s own order insert), so this is exactly the
            # "a real SQL fault with nothing else catching it" scenario
            # the per-plan guard above must recover from.
            bogus = Order(
                portfolio_id=999_999_999,
                instrument_id=bad_inst_id,
                side=OrderSide.SELL,
                type=OrderType.MARKET,
                qty=Decimal("1"),
                limit_price=None,
                validity=Validity.DAY,
                status=OrderStatus.PENDING,
                placed_at=clock.now(),
            )
            session.add(bogus)
            await session.flush()  # raises IntegrityError: fk_orders_portfolio
            return None  # unreachable
        return await real_fire_trigger(
            session, clock, plan=plan, decision=decision, data_quality=data_quality, redis=redis
        )

    monkeypatch.setattr(sweeps_module, "fire_trigger", _flaky_fire_trigger)

    await _seed_open(db_session, good_inst, price="1100.00")
    await _seed_open(db_session, bad_inst, price="1100.00")
    clock.set(OPEN_TS + timedelta(minutes=2))

    with caplog.at_level(logging.WARNING):
        filled = await fill_at_session_open(
            db_session, clock, sessions=sessions(), redis=redis_client
        )

    # The queued buy still fills -- the failing plan did not abort the loop
    # below it.
    assert filled == 1
    queued = await db_session.get(Order, order_id)
    assert queued is not None and queued.status == OrderStatus.FILLED
    # Both plans were evaluated: one failed, and the *other* still fired. The
    # second one can only be reached on a transaction the guard rolled back,
    # and can only be read at all because the survey re-fetches it by id
    # rather than holding an entity the rollback expired.
    assert calls == 2
    survivors = (
        await db_session.scalars(
            select(Order).where(
                Order.instrument_id.in_(instrument_ids), Order.trigger_reason.is_not(None)
            )
        )
    ).all()
    assert len(survivors) == 1
    assert survivors[0].status == OrderStatus.FILLED
    assert any("trigger evaluation failed" in r.message for r in caplog.records)


# --- fix round 1: a missed Beat run still catches up (Important 5) --------


async def test_a_missed_beat_run_still_fires_on_a_later_day(db_session, redis_client) -> None:
    # fire_due_exit_dates is the only consumer of exit_date anywhere in the
    # codebase, so if the 15:20 IST run that should have fired on
    # EXIT_FRIDAY was itself missed (an outage), the instruction must still
    # execute on a later day -- §4.3 says "on or before the exit date", not
    # "exactly on it, or never". Three days later (the following Monday).
    #
    # Two clocks on purpose, which is what production does: the plan is set
    # while its exit date is still ahead (`set_plan` refuses a past one), and
    # the sweep that should have fired on EXIT_FRIDAY runs three days late.
    clock = FakeClock(EXIT_FRIDAY_1520_IST + timedelta(days=3))
    plan_clock = FakeClock(EXIT_FRIDAY_OPEN_TS)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    holding = await make_holding(db_session, portfolio.id, inst.id)
    await set_plan(
        db_session,
        plan_clock,
        redis_client,
        holding=holding,
        stop_loss=None,
        target=None,
        exit_date=EXIT_FRIDAY,
    )
    db_session.add(
        CandleMinute(
            instrument_id=inst.id,
            ts=EXIT_FRIDAY_OPEN_TS + timedelta(days=3),
            open=Decimal("1300.00"),
            high=Decimal("1310.00"),
            low=Decimal("1290.00"),
            close=Decimal("1300.00"),
            volume=500,
            source="upstox_ws",
        )
    )
    await db_session.commit()

    fired = await fire_due_exit_dates(db_session, clock, sessions=sessions(), redis=redis_client)

    assert fired == 1
    order = await db_session.scalar(
        select(Order).where(Order.trigger_reason == TriggerReason.EXIT_DATE)
    )
    assert order is not None and order.status == OrderStatus.FILLED


# --- fix round 2: a fired exit date must not re-fire (Critical D1) --------


async def test_a_fired_exit_date_does_not_refire_after_a_rebuy(db_session, redis_client) -> None:
    # C3 (fix round 3), correcting round 2's D1 fix: fire_trigger always
    # sells the whole position (qty=holding.qty), so *every* fire closes
    # it -- nulling only exit_date (round 2's attempt) left a stop/target
    # still live against the now qty-0 holding, and because a stop that
    # just fired is by definition at or above the current price, it would
    # fire again the instant a re-buy made the holding positive --
    # repeatedly, with no UI path to remove the plan and stop it. The real
    # fix (fix round 4) is in the fill path: a sell that takes a holding to
    # zero deletes its plan (fills.py), which covers this fire because a fire
    # always sells the whole position, and covers a manual sell too (see
    # test_fills.py and test_orders.py for the rule and the watch-set half at
    # their own source). Asserted in the strong form:
    # not just "no second order", but the plan row itself gone and the
    # instrument out of the watch set -- a function that left the plan
    # behind but happened not to re-fire in this fixture would satisfy a
    # weaker assertion without actually being fixed.
    clock = FakeClock(EXIT_FRIDAY_1520_IST)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    holding = await make_holding(db_session, portfolio.id, inst.id)
    await set_plan(
        db_session,
        clock,
        redis_client,
        holding=holding,
        stop_loss=Decimal("1200.00"),
        target=Decimal("1400.00"),
        exit_date=EXIT_FRIDAY,
    )
    db_session.add(
        CandleMinute(
            instrument_id=inst.id,
            ts=EXIT_FRIDAY_OPEN_TS,
            open=Decimal("1300.00"),
            high=Decimal("1310.00"),
            low=Decimal("1290.00"),
            close=Decimal("1300.00"),
            volume=500,
            source="upstox_ws",
        )
    )
    await db_session.commit()

    fired = await fire_due_exit_dates(db_session, clock, sessions=sessions(), redis=redis_client)
    assert fired == 1
    await db_session.refresh(holding)
    assert holding.qty == Decimal("0")
    assert await get_plan(db_session, holding_id=holding.id) is None  # gone, not blanked
    assert inst.id not in await watched_instruments(redis_client)

    # A later re-buy reuses the same (now qty-0) holding row -- modelled
    # directly, the same idiom test_triggers.py already uses for "the
    # holding is open again", rather than driving a full place_order round
    # trip through live pricing just to get back to this state.
    holding.qty = Decimal("50")
    await db_session.commit()

    again = await fire_due_exit_dates(db_session, clock, sessions=sessions(), redis=redis_client)

    assert again == 0  # must not fire a second time against the new position
    assert await get_plan(db_session, holding_id=holding.id) is None


# --- fix round 2: the audit trail must be real (Critical 1, partial) ------


async def test_a_successful_exit_date_fire_logs_its_source_date(
    db_session, redis_client, caplog
) -> None:
    # C1's own docstring claims a fire is "auditable by date" -- round 1
    # computed and returned the source date but then discarded it, so the
    # claim was plumbing with nothing behind it. This pins the log line
    # that makes it real.
    clock = FakeClock(EXIT_FRIDAY_1520_IST)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    holding = await make_holding(db_session, portfolio.id, inst.id)
    await set_plan(
        db_session,
        clock,
        redis_client,
        holding=holding,
        stop_loss=None,
        target=None,
        exit_date=EXIT_FRIDAY,
    )
    source_date = sessions().previous_trading_day(EXIT_FRIDAY)
    db_session.add(
        CandleDaily(
            instrument_id=inst.id,
            trade_date=source_date,
            open=Decimal("1300.00"),
            high=Decimal("1300.00"),
            low=Decimal("1300.00"),
            close=Decimal("1300.00"),
            prev_close=Decimal("1300.00"),
            volume=1,
            turnover=Decimal("1300.00"),
            source="nse_bhavcopy",
        )
    )
    await db_session.commit()

    with caplog.at_level(logging.INFO):
        fired = await fire_due_exit_dates(
            db_session, clock, sessions=sessions(), redis=redis_client
        )

    assert fired == 1
    assert any(str(inst.id) in r.message and str(source_date) in r.message for r in caplog.records)


# --- fix round 2: a per-plan guard on fire_due_exit_dates itself (I4) -----


async def test_a_failing_exit_date_trigger_does_not_abort_the_rest_of_the_sweep(
    db_session, redis_client, monkeypatch, caplog
) -> None:
    # I4 named fire_due_exit_dates specifically; round 1 only guarded the
    # trigger pass in fill_at_session_open. One raising plan must not
    # abort the other plan due the same day. The fault is a real
    # IntegrityError from a real flush (a bogus FK), reached after I/O --
    # not a bare pre-I/O raise -- so this also proves the rollback actually
    # recovers the transaction for the good plan, not just that the Python
    # exception was swallowed.
    clock = FakeClock(EXIT_FRIDAY_1520_IST)
    portfolio = await make_portfolio(db_session)
    bad_inst = await make_instrument(db_session, symbol="BAD2", isin="INE0000BAD03")
    good_inst = await make_instrument(db_session, symbol="GOOD", isin="INE0000GOOD3")
    bad_holding = await make_holding(db_session, portfolio.id, bad_inst.id)
    good_holding = await make_holding(db_session, portfolio.id, good_inst.id)
    await set_plan(
        db_session,
        clock,
        redis_client,
        holding=bad_holding,
        stop_loss=None,
        target=None,
        exit_date=EXIT_FRIDAY,
    )
    await set_plan(
        db_session,
        clock,
        redis_client,
        holding=good_holding,
        stop_loss=None,
        target=None,
        exit_date=EXIT_FRIDAY,
    )
    for inst in (bad_inst, good_inst):
        db_session.add(
            CandleMinute(
                instrument_id=inst.id,
                ts=EXIT_FRIDAY_OPEN_TS,
                open=Decimal("1300.00"),
                high=Decimal("1310.00"),
                low=Decimal("1290.00"),
                close=Decimal("1300.00"),
                volume=500,
                source="upstox_ws",
            )
        )
    await db_session.commit()
    # Captured before any rollback below can expire it -- the production
    # code's own `rollback()` after the bad plan's fault expires *every*
    # object in the identity map, this test's own fixtures included.
    bad_inst_id = bad_inst.id
    instrument_ids = (good_inst.id, bad_inst.id)

    real_fire_trigger = sweeps_module.fire_trigger
    calls = 0

    async def _flaky_fire_trigger(session, clock, *, plan, decision, data_quality, redis):
        # Keyed on the call *count* rather than a named plan (round 5), for
        # the same reason as the trigger-pass test above: the survey has no
        # ORDER BY, so failing whichever plan is reached first is what makes
        # the *second* plan -- the one that has to survive the rollback and
        # be re-fetched by id -- the subject on every run rather than only
        # when the row order cooperates.
        nonlocal calls
        calls += 1
        if calls == 1:
            bogus = Order(
                portfolio_id=999_999_999,
                instrument_id=bad_inst_id,
                side=OrderSide.SELL,
                type=OrderType.MARKET,
                qty=Decimal("1"),
                limit_price=None,
                validity=Validity.DAY,
                status=OrderStatus.PENDING,
                placed_at=clock.now(),
            )
            session.add(bogus)
            await session.flush()  # raises IntegrityError: fk_orders_portfolio
            return None  # unreachable
        return await real_fire_trigger(
            session, clock, plan=plan, decision=decision, data_quality=data_quality, redis=redis
        )

    monkeypatch.setattr(sweeps_module, "fire_trigger", _flaky_fire_trigger)

    with caplog.at_level(logging.WARNING):
        fired = await fire_due_exit_dates(
            db_session, clock, sessions=sessions(), redis=redis_client
        )

    assert fired == 1
    assert calls == 2  # both plans due the same day were evaluated
    survivors = (
        await db_session.scalars(
            select(Order).where(
                Order.instrument_id.in_(instrument_ids),
                Order.trigger_reason == TriggerReason.EXIT_DATE,
            )
        )
    ).all()
    assert len(survivors) == 1
    assert survivors[0].status == OrderStatus.FILLED
    assert any("exit-date trigger failed" in r.message for r in caplog.records)


# --- fix round 2: staleness refusal survives a long catch-up (C1 x I5) ----


async def test_a_long_missed_exit_date_on_an_unpriceable_instrument_is_refused(
    db_session, redis_client, caplog
) -> None:
    # Combines I5's catch-up (the exit date is long past, not exactly
    # today) with C1's staleness bound (the only close on file is older
    # than MAX_CANDLE_AGE) -- the outcome depends on the order the two
    # separately-editable guards run in, so it is pinned directly rather
    # than inferred from each guard's own test. Section 4.5 leaves only
    # two honest outcomes for a holding this stale: sell at a fabricated
    # price, or refuse -- refusal is the reversible one, and must win.
    clock = FakeClock(EXIT_FRIDAY_1520_IST + timedelta(days=400))
    # Set while the exit date was still ahead; the catch-up sweep runs on
    # `clock`, 400 days later. (See the missed-beat test above.)
    plan_clock = FakeClock(EXIT_FRIDAY_OPEN_TS)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    holding = await make_holding(db_session, portfolio.id, inst.id)
    await set_plan(
        db_session,
        plan_clock,
        redis_client,
        holding=holding,
        stop_loss=None,
        target=None,
        exit_date=EXIT_FRIDAY,
    )
    db_session.add(
        CandleDaily(
            instrument_id=inst.id,
            trade_date=EXIT_FRIDAY - timedelta(days=5),
            open=Decimal("1300.00"),
            high=Decimal("1300.00"),
            low=Decimal("1300.00"),
            close=Decimal("1300.00"),
            prev_close=Decimal("1300.00"),
            volume=1,
            turnover=Decimal("1300.00"),
            source="nse_bhavcopy",
        )
    )
    await db_session.commit()

    with caplog.at_level(logging.WARNING):
        fired = await fire_due_exit_dates(
            db_session, clock, sessions=sessions(), redis=redis_client
        )

    assert fired == 0
    assert await db_session.scalar(select(Order).where(Order.trigger_reason.is_not(None))) is None
    assert any("older than the" in r.message for r in caplog.records)


# --- fix round 5: a Redis failure in the watch-set settle costs nothing --
#
# Round 4 had these two tests assert that a broken `srem` made the sweeps
# *skip* the plan: `fired == 0` for fires that had really happened, a
# "trigger failed; skipping it" warning for a trigger that had neither
# failed nor been skipped, and -- worst -- `fire_due_exit_dates`'s §4.3
# audit line silently absent, because it sits inside `if order is not None`.
# That behaviour came from `RedisError` being in the per-plan guards' caught
# sets, which round 4 pinned.
#
# Round 5 reverses it deliberately. `settle_watch_entry` now swallows and
# logs its own `RedisError`: it runs strictly after the commit at every call
# site, so the fill and the plan's deletion are already durable and "this
# plan failed" is never a true thing to say. `RedisError` is therefore gone
# from the three per-plan guards, where it is now unreachable -- the
# replacement guarantee is unreachability, not a caught-exception test, so
# these two tests now assert the *opposite* outcome: the fire counts, the
# audit line survives, and the only trace is a stale watch-set entry.
#
# What they no longer pin is round 2's identity-map fix, which needed the
# rollback this fault used to cause. That moved to the two per-plan guard
# tests above, whose injection is now call-count-based (first plan reached,
# whichever it is) rather than keyed to a named plan -- which makes them
# deterministic, the order-dependence the reviewer flagged in round 4.


async def _unusable_srem(*args, **kwargs):
    raise RedisError("the watch set is unavailable")


async def test_a_watch_set_failure_costs_a_gapped_fire_nothing_but_a_stale_entry(
    db_session, redis_client, monkeypatch, caplog
) -> None:
    clock = FakeClock(CLOSED_PREVIOUS_EVENING)
    portfolio = await make_portfolio(db_session)
    first_inst = await make_instrument(db_session, symbol="FRST", isin="INE0000FRST1")
    second_inst = await make_instrument(db_session, symbol="SCND", isin="INE0000SCND1")
    await _seed_prior_close(db_session, first_inst)
    await _seed_prior_close(db_session, second_inst)
    first_holding = await make_holding(db_session, portfolio.id, first_inst.id)
    second_holding = await make_holding(db_session, portfolio.id, second_inst.id)
    for held in (first_holding, second_holding):
        await set_plan(
            db_session,
            clock,
            redis_client,
            holding=held,
            stop_loss=Decimal("1200.00"),
            target=None,
            exit_date=None,
        )

    store = TickStore(redis_client, clock)
    placed = await place_order(
        db_session,
        clock,
        store,
        portfolio=portfolio,
        request=OrderRequest(
            instrument_id=first_inst.id,
            side=OrderSide.BUY,
            type=OrderType.MARKET,
            qty=Decimal("1"),
            limit_price=None,
            validity=Validity.GTC,
        ),
        sessions=sessions(),
    )
    assert placed.order.status == OrderStatus.PENDING

    # Both gap through their stops, so both fire and both reach the `srem`.
    await _seed_open(db_session, first_inst, price="1100.00")
    await _seed_open(db_session, second_inst, price="1100.00")
    clock.set(OPEN_TS + timedelta(minutes=2))
    instrument_ids = (first_inst.id, second_inst.id)
    holding_ids = (first_holding.id, second_holding.id)
    order_id = placed.order.id
    # Patched only now: `set_plan` and `place_order` above need a working
    # client, and only `srem` is broken -- a watch-set write that fails while
    # everything else works is the realistic shape of this fault.
    monkeypatch.setattr(redis_client, "srem", _unusable_srem)

    with caplog.at_level(logging.WARNING):
        filled = await fill_at_session_open(
            db_session, clock, sessions=sessions(), redis=redis_client
        )

    # The queued buy below the trigger pass still filled, and so did both
    # fires: nothing about a broken watch-set write reaches the sweep.
    assert filled == 1
    queued = await db_session.get(Order, order_id)
    assert queued is not None and queued.status == OrderStatus.FILLED
    for instrument_id in instrument_ids:
        order = await db_session.scalar(
            select(Order).where(
                Order.instrument_id == instrument_id, Order.trigger_reason.is_not(None)
            )
        )
        assert order is not None and order.status == OrderStatus.FILLED
    for holding_id in holding_ids:
        assert await get_plan(db_session, holding_id=holding_id) is None
    # The whole cost of the fault, and the only cost: both instruments stay
    # watched with no live plan left. One wasted tick query each until the
    # streamer's next `refresh_watch_set` recounts them.
    watched = await watched_instruments(redis_client)
    assert set(instrument_ids) <= watched
    assert any("watch-set entry could not be removed" in r.message for r in caplog.records)
    # The regression this is really here for: a fire that happened must never
    # be reported as one that failed or was skipped.
    assert not any("trigger evaluation failed" in r.message for r in caplog.records)


async def test_a_watch_set_failure_costs_an_exit_date_fire_neither_count_nor_audit_line(
    db_session, redis_client, monkeypatch, caplog
) -> None:
    clock = FakeClock(EXIT_FRIDAY_1520_IST)
    portfolio = await make_portfolio(db_session)
    first_inst = await make_instrument(db_session, symbol="FRS2", isin="INE0000FRST2")
    second_inst = await make_instrument(db_session, symbol="SCN2", isin="INE0000SCND2")
    first_holding = await make_holding(db_session, portfolio.id, first_inst.id)
    second_holding = await make_holding(db_session, portfolio.id, second_inst.id)
    for held in (first_holding, second_holding):
        await set_plan(
            db_session,
            clock,
            redis_client,
            holding=held,
            stop_loss=None,
            target=None,
            exit_date=EXIT_FRIDAY,
        )
    for inst in (first_inst, second_inst):
        db_session.add(
            CandleMinute(
                instrument_id=inst.id,
                ts=EXIT_FRIDAY_OPEN_TS,
                open=Decimal("1300.00"),
                high=Decimal("1310.00"),
                low=Decimal("1290.00"),
                close=Decimal("1300.00"),
                volume=500,
                source="upstox_ws",
            )
        )
    await db_session.commit()
    pairs = ((first_inst.id, first_holding.id), (second_inst.id, second_holding.id))
    monkeypatch.setattr(redis_client, "srem", _unusable_srem)

    with caplog.at_level(logging.INFO):
        fired = await fire_due_exit_dates(
            db_session, clock, sessions=sessions(), redis=redis_client
        )

    # Both fires are counted. Round 4 returned 0 here -- `fire_trigger` raised
    # on the `srem` after committing, so it never returned the orders it had
    # already filled -- which under-reported real work to the Celery job.
    assert fired == 2
    for instrument_id, holding_id in pairs:
        order = await db_session.scalar(
            select(Order).where(
                Order.instrument_id == instrument_id,
                Order.trigger_reason == TriggerReason.EXIT_DATE,
            )
        )
        assert order is not None and order.status == OrderStatus.FILLED
        assert await get_plan(db_session, holding_id=holding_id) is None
    # The §4.3 audit line survives, for both fires. This is the real harm the
    # old behaviour did: the `log.info` sits inside `if order is not None`, so
    # a Redis blip destroyed the price provenance of a fire that happened --
    # the exact thing C1 was added to establish.
    assert sum("fired against instrument" in r.message for r in caplog.records) == 2
    # Nothing reported as failed or skipped, because nothing was.
    assert not any("exit-date trigger failed" in r.message for r in caplog.records)
    assert any("watch-set entry could not be removed" in r.message for r in caplog.records)


async def test_a_failing_watch_set_settle_does_not_abandon_a_later_portfolios_orders(
    db_session, redis_client, monkeypatch, caplog
) -> None:
    """The queued-order loop's post-commit settle has its own guard, and

    round 5 narrowed it to `SQLAlchemyError` -- the only fault that still
    reaches it now that `settle_watch_entry` swallows its own `RedisError`.
    Nothing pinned it afterwards, so this does.

    It necessarily sits *outside* the per-order `try`, because it can only
    run once the portfolio's fills are committed. So a fault there has
    nothing above it: unguarded, one portfolio's bookkeeping failure
    abandons every later portfolio's queued orders -- orders that would
    simply never fill, with nothing on any screen to say why.
    """
    clock = FakeClock(CLOSED_PREVIOUS_EVENING)
    first = await make_portfolio(db_session)
    second = await make_portfolio(db_session, email="second@example.com")
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await _seed_prior_close(db_session, inst)

    order_ids = []
    for portfolio in (first, second):
        placed = await place_order(
            db_session,
            clock,
            store,
            portfolio=portfolio,
            request=OrderRequest(
                instrument_id=inst.id,
                side=OrderSide.BUY,
                type=OrderType.MARKET,
                qty=Decimal("1"),
                limit_price=None,
                validity=Validity.GTC,
            ),
            sessions=sessions(),
        )
        assert placed.order.status == OrderStatus.PENDING
        order_ids.append(placed.order.id)

    await _seed_open(db_session, inst)
    clock.set(OPEN_TS + timedelta(minutes=2))

    calls = 0

    async def _poisoning_settle(session, redis, *, instrument_id):
        # A real SQL fault, so the transaction is genuinely poisoned rather
        # than merely interrupted -- which is what makes the guard's
        # `rollback()` load-bearing and not decorative: without it the next
        # portfolio's `SELECT ... FOR UPDATE` fails too.
        nonlocal calls
        calls += 1
        if calls == 1:
            session.add(
                Order(
                    portfolio_id=999_999_999,
                    instrument_id=instrument_id,
                    side=OrderSide.BUY,
                    type=OrderType.MARKET,
                    qty=Decimal("1"),
                    limit_price=None,
                    validity=Validity.DAY,
                    status=OrderStatus.PENDING,
                    placed_at=clock.now(),
                )
            )
            await session.flush()  # raises IntegrityError: fk_orders_portfolio

    monkeypatch.setattr(sweeps_module, "settle_watch_entry", _poisoning_settle)

    with caplog.at_level(logging.WARNING):
        filled = await fill_at_session_open(
            db_session, clock, sessions=sessions(), redis=redis_client
        )

    # Both portfolios' orders filled: the first one's settle failing did not
    # take the second one's order down with it.
    assert filled == 2
    assert calls == 2
    for order_id in order_ids:
        order = await db_session.get(Order, order_id)
        assert order is not None and order.status == OrderStatus.FILLED
    assert any("watch-set entry could not be settled" in r.message for r in caplog.records)


async def test_an_oversell_in_one_batch_costs_neither_a_sibling_nor_a_stranger_their_fill(
    db_session, db_sessionmaker, redis_client, caplog
) -> None:
    """The queued-order loop's `execute_fill` can refuse an order outright,

    and until fix round 1 that refusal escaped the whole sweep.

    Two pending limit sells on one holding, each for the whole quantity, are
    both accepted at placement -- `validation.py` compares each order against
    the holding alone and nothing reserves shares against a sibling pending
    sell. When the open resolves both, the first fills the position to zero
    and the second hits `execute_fill`'s oversell guard
    (`OrderNotFillable`, a `DomainError`).

    Measured at `ff99961`, before the guard: the raise escaped before this
    portfolio's `commit()`, so the *first* order's legitimate fill was rolled
    back with it (order 1 pending, zero `Fill` rows) and the later
    portfolio's perfectly ordinary order was never reached at all. All three
    orders pending, nothing filled.

    Read through a fresh session, not the one under test: the point is what
    actually committed.
    """
    clock = FakeClock(CLOSED_PREVIOUS_EVENING)
    first = await make_portfolio(db_session)
    second = await make_portfolio(db_session, email="second@example.com")
    assert first.id < second.id  # the stranger is the *later* portfolio in the loop
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await _seed_prior_close(db_session, inst)
    await make_holding(db_session, first.id, inst.id)  # qty=100
    await make_holding(db_session, second.id, inst.id)  # qty=100

    async def _sell(portfolio, qty: str) -> Order:
        placed = await place_order(
            db_session,
            clock,
            store,
            portfolio=portfolio,
            request=OrderRequest(
                instrument_id=inst.id,
                side=OrderSide.SELL,
                type=OrderType.LIMIT,
                qty=Decimal(qty),
                limit_price=Decimal("1200.0000"),
                validity=Validity.GTC,
            ),
            sessions=sessions(),
        )
        assert placed.order.status == OrderStatus.PENDING
        return placed.order

    one = await _sell(first, "100")
    two = await _sell(first, "100")  # accepted: 100 held, nothing reserved against `one`
    stranger = await _sell(second, "10")

    await _seed_open(db_session, inst)  # 1250, which crosses a 1200 limit sell
    clock.set(OPEN_TS + timedelta(minutes=2))

    with caplog.at_level(logging.WARNING):
        filled = await fill_at_session_open(
            db_session, clock, sessions=sessions(), redis=redis_client
        )

    assert filled == 2  # `one` and `stranger`; `two` was refused, not counted
    await _assert_oversell_settled(db_sessionmaker, one, two, stranger)
    assert any("the fill was refused" in r.message for r in caplog.records)
    # The refusal is reported as a refusal, not as the corrupt-row case the
    # other per-order guard covers.
    assert not any("corrupt type or side" in r.message for r in caplog.records)

    # The next day's sweep changes nothing: `two` can never fill, and must
    # not, while `one` and `stranger` are already FILLED and out of the query.
    with caplog.at_level(logging.WARNING):
        again = await fill_at_session_open(
            db_session, clock, sessions=sessions(), redis=redis_client
        )
    assert again == 0
    await _assert_oversell_settled(db_sessionmaker, one, two, stranger)


async def _assert_oversell_settled(
    db_sessionmaker, one: Order, two: Order, stranger: Order
) -> None:
    """Committed state after an oversold sibling was skipped, read through a

    fresh session on its own connection -- the session under test may hold
    uncommitted work, and at `ff99961` the whole question was which half of
    it survived.
    """
    async with db_sessionmaker() as fresh:
        statuses = dict((await fresh.execute(select(Order.id, Order.status))).all())
        fills = set(await fresh.scalars(select(Fill.order_id)))
    # The sibling's fill survived the refusal beside it.
    assert statuses[one.id] == OrderStatus.FILLED
    assert one.id in fills
    # The oversell stays pending with no fill: it can never fill, and must
    # not -- it expires at end of day like any other unresolved limit order.
    assert statuses[two.id] == OrderStatus.PENDING
    assert two.id not in fills
    # A higher-numbered portfolio is still reached: one user stacking two
    # sells must not deny another user the fill they earned.
    assert statuses[stranger.id] == OrderStatus.FILLED
    assert stranger.id in fills


# --- Task 13: a limit order the price comes to later in the session -------
#
# `fill_at_session_open` above fills a limit order against the session's
# *opening* price. §4.2 also fills one against a *later* tick -- an order
# placed at 1,200 while the stock trades at 1,250 never reaches the open
# (the open is already past it) and has nowhere to go until the price comes
# down to 1,200, which can happen at noon as easily as never. These tests
# are at `OPEN_TS` plus a few hours rather than `CLOSED_PREVIOUS_EVENING`:
# the whole point is a market that is open *and already past the limit*,
# not a market that is shut.

NOON_TS = OPEN_TS + timedelta(hours=3)  # 12:15 IST -- open, well past the 09:15 bell


def quote(
    instrument_id: int, price: str, *, ts: datetime, source: str, mode: str = "live"
) -> Quote:
    return Quote(
        instrument_id=instrument_id,
        last_price=Decimal(price),
        close_price=Decimal("1250.00"),
        volume=None,
        ts=ts,
        source=source,
        mode=mode,  # type: ignore[arg-type]
    )


async def _seed_price(store: TickStore, inst, price: str = "1250.00", mode: str = "live") -> None:
    """A live tick in Redis, so `place_order`'s quote has a reference price

    to value a mid-session order against. Unlike `_seed_open`/
    `_seed_prior_close` above (Postgres candles for the session-*open*
    sweep), this is for an order placed while the market is already open.
    """
    await store.publish(
        [
            Quote(
                instrument_id=inst.id,
                last_price=Decimal(price),
                close_price=Decimal(price),
                volume=None,
                ts=NOON_TS,
                source="upstox_ws",
                mode=mode,
            )
        ]
    )


async def test_a_limit_buy_fills_when_the_price_comes_to_it_intraday(
    db_session, db_sessionmaker, redis_client
) -> None:
    # Placed mid-session at 1200 while the stock traded at 1250. Nothing in
    # M2a or M2c fills this; the session-open sweep does not apply because
    # the session already opened above it.
    clock = FakeClock(NOON_TS)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await _seed_price(store, inst, "1250.00")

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
            limit_price=Decimal("1200.0000"),
            validity=Validity.DAY,
        ),
        sessions=sessions(),
    )
    assert placed.order.status == OrderStatus.PENDING

    filled = await fill_crossing_limits(
        db_sessionmaker,
        clock,
        quotes=[quote(inst.id, "1199.50", ts=NOON_TS, source="upstox_ws")],
        redis=redis_client,
    )
    assert filled == 1
    await db_session.refresh(placed.order)
    assert placed.order.status == OrderStatus.FILLED
    fill = await db_session.scalar(select(Fill).where(Fill.order_id == placed.order.id))
    assert fill is not None
    # At the LTP, per §4.2 -- not at the limit, and with no slippage,
    # because §4.2 gives limit orders none.
    assert fill.price == Decimal("1199.5000")
    assert fill.data_quality == DataQuality.LIVE


async def test_a_tick_that_does_not_reach_the_limit_fills_nothing(
    db_session, db_sessionmaker, redis_client
) -> None:
    clock = FakeClock(NOON_TS)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await _seed_price(store, inst, "1250.00")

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
            limit_price=Decimal("1200.0000"),
            validity=Validity.DAY,
        ),
        sessions=sessions(),
    )
    assert placed.order.status == OrderStatus.PENDING

    filled = await fill_crossing_limits(
        db_sessionmaker,
        clock,
        quotes=[quote(inst.id, "1201.00", ts=NOON_TS, source="upstox_ws")],
        redis=redis_client,
    )
    assert filled == 0
    await db_session.refresh(placed.order)
    assert placed.order.status == OrderStatus.PENDING


async def test_a_limit_sell_mirrors_it(db_session, db_sessionmaker, redis_client) -> None:
    clock = FakeClock(NOON_TS)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await _seed_price(store, inst, "1250.00")
    holding = await make_holding(db_session, portfolio.id, inst.id)  # qty=100 @ 1250.0000

    placed = await place_order(
        db_session,
        clock,
        store,
        portfolio=portfolio,
        request=OrderRequest(
            instrument_id=inst.id,
            side=OrderSide.SELL,
            type=OrderType.LIMIT,
            qty=Decimal("10"),
            limit_price=Decimal("1300.0000"),
            validity=Validity.DAY,
        ),
        sessions=sessions(),
    )
    assert placed.order.status == OrderStatus.PENDING
    assert holding.qty == Decimal("100")  # unchanged -- nothing filled yet

    # A tick at 1300.50 crosses a 1300 limit sell (ltp >= limit).
    filled = await fill_crossing_limits(
        db_sessionmaker,
        clock,
        quotes=[quote(inst.id, "1300.50", ts=NOON_TS, source="upstox_ws")],
        redis=redis_client,
    )
    assert filled == 1
    await db_session.refresh(placed.order)
    assert placed.order.status == OrderStatus.FILLED
    fill = await db_session.scalar(select(Fill).where(Fill.order_id == placed.order.id))
    assert fill is not None
    assert fill.price == Decimal("1300.5000")


async def test_a_placed_limit_order_joins_the_watch_set(db_session, redis_client) -> None:
    # Otherwise the tick path never looks at this instrument and the order
    # above could only fill by luck.
    clock = FakeClock(NOON_TS)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await _seed_price(store, inst, "1250.00")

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
            limit_price=Decimal("1200.0000"),
            validity=Validity.DAY,
        ),
        sessions=sessions(),
    )
    assert placed.order.status == OrderStatus.PENDING
    assert inst.id in await watched_instruments(redis_client)


async def test_one_user_s_fill_does_not_unwatch_another_user_s_pending_limit(
    db_session, db_sessionmaker, redis_client
) -> None:
    # Two users, limit orders on the same stock at different prices. The
    # first filling must not remove the instrument from the watch set, or
    # the second never fills. A blind SREM is the bug this pins.
    clock = FakeClock(NOON_TS)
    portfolio_a = await make_portfolio(db_session, email="a@example.com")
    portfolio_b = await make_portfolio(db_session, email="b@example.com")
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await _seed_price(store, inst, "1250.00")

    async def _place(portfolio, limit: str) -> Order:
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
                limit_price=Decimal(limit),
                validity=Validity.DAY,
            ),
            sessions=sessions(),
        )
        assert placed.order.status == OrderStatus.PENDING
        return placed.order

    order_a = await _place(portfolio_a, "1200.0000")  # will cross
    order_b = await _place(portfolio_b, "1150.0000")  # will not cross
    assert inst.id in await watched_instruments(redis_client)

    filled = await fill_crossing_limits(
        db_sessionmaker,
        clock,
        quotes=[quote(inst.id, "1199.00", ts=NOON_TS, source="upstox_ws")],
        redis=redis_client,
    )
    assert filled == 1
    await db_session.refresh(order_a)
    await db_session.refresh(order_b)
    assert order_a.status == OrderStatus.FILLED
    assert order_b.status == OrderStatus.PENDING
    # The second user's still-pending limit order is the other live reason
    # to watch this instrument -- the recount must find it.
    assert inst.id in await watched_instruments(redis_client)


async def test_filling_a_crossing_limit_twice_fills_once(
    db_session, db_sessionmaker, redis_client
) -> None:
    # Invariant 4 again, from a third caller.
    clock = FakeClock(NOON_TS)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await _seed_price(store, inst, "1250.00")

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
            limit_price=Decimal("1200.0000"),
            validity=Validity.DAY,
        ),
        sessions=sessions(),
    )
    assert placed.order.status == OrderStatus.PENDING

    quotes = [quote(inst.id, "1199.50", ts=NOON_TS, source="upstox_ws")]
    first = await fill_crossing_limits(db_sessionmaker, clock, quotes=quotes, redis=redis_client)
    second = await fill_crossing_limits(db_sessionmaker, clock, quotes=quotes, redis=redis_client)
    assert first == 1
    assert second == 0
    await db_session.refresh(placed.order)
    assert placed.order.status == OrderStatus.FILLED


async def test_running_fill_crossing_limits_twice_does_not_republish_the_first_runs_fill(
    db_session, db_sessionmaker, redis_client
) -> None:
    """The crossing-limit twin of
    `test_running_fill_at_session_open_twice_does_not_republish_the_first_runs_fill`.

    `test_filling_a_crossing_limit_twice_fills_once` above already pins
    "fills once" for this sweep -- but at the **return-count** level only,
    which is exactly the gap that test's own session-open counterpart was
    written to close. `second == 0` says the fill loop did no work; it does
    not say the sweep stayed quiet on Redis, and a publish that fired
    independent of what filled would satisfy it while re-announcing a fill
    the client has already seen.

    Task 8c closed that for `fill_at_session_open` because that is the sweep
    the review reproduced it on, and flagged this one. Written here so the
    two sweeps are symmetric: the asymmetry it would otherwise leave is the
    same shape as the ownership asymmetry Task 8c was created to fix.
    """
    clock = FakeClock(NOON_TS)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await _seed_price(store, inst, "1250.00")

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
            limit_price=Decimal("1200.0000"),
            validity=Validity.DAY,
        ),
        sessions=sessions(),
    )
    assert placed.order.status == OrderStatus.PENDING

    quotes = [quote(inst.id, "1199.50", ts=NOON_TS, source="upstox_ws")]
    pubsub = await _subscribed(redis_client)
    first = await fill_crossing_limits(db_sessionmaker, clock, quotes=quotes, redis=redis_client)
    assert first == 1
    first_event = await _next_fill_event(pubsub)
    assert first_event is not None
    assert first_event["order"]["id"] == placed.order.id

    # The order is FILLED now, so the second run's survey finds nothing
    # PENDING and its publish loop never iterates.
    second = await fill_crossing_limits(db_sessionmaker, clock, quotes=quotes, redis=redis_client)
    assert second == 0
    nothing = await _next_fill_event(pubsub, wait_seconds=0.2)
    await pubsub.aclose()
    assert nothing is None


async def test_a_suspended_instruments_crossing_limit_stays_pending(
    db_session, db_sessionmaker, redis_client
) -> None:
    # Section 4.5: suspended is "not sellable" -- the same treatment
    # fill_at_session_open gives it (test_a_suspended_instruments_queued_
    # order_stays_pending, above), and for the identical reason: proactive
    # here, so a suspended row never reaches execute_fill's own backstop
    # raise, which this sweep's narrower per-order `try` does not catch.
    clock = FakeClock(NOON_TS)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await _seed_price(store, inst, "1250.00")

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
            limit_price=Decimal("1200.0000"),
            validity=Validity.DAY,
        ),
        sessions=sessions(),
    )
    assert placed.order.status == OrderStatus.PENDING

    inst.is_suspended = True
    await db_session.commit()

    filled = await fill_crossing_limits(
        db_sessionmaker,
        clock,
        quotes=[quote(inst.id, "1199.50", ts=NOON_TS, source="upstox_ws")],
        redis=redis_client,
    )

    assert filled == 0
    await db_session.refresh(placed.order)
    assert placed.order.status == OrderStatus.PENDING


async def test_a_corrupt_side_crossing_a_limit_is_caught_so_the_sweep_survives(
    db_session, db_sessionmaker, redis_client, monkeypatch, caplog
) -> None:
    # `fill_at_session_open`'s per-order `try` wraps both the fill decision
    # and the pricing step, because a corrupt side can raise from either
    # depending on order type (see that sweep's own pinning tests above).
    # `fill_crossing_limits` has no separate pricing step -- a limit fill's
    # price is just the quantized tick -- so `crosses` itself is the only
    # thing its `try` has to survive. Pinned the same way: a bad order
    # beside a good one in the *same portfolio*, proving the bad one is
    # skipped-and-logged rather than aborting the good one's fill (the
    # thing a broadened catch-and-rollback here would get wrong, since this
    # sweep commits once per portfolio, not once per order).
    clock = FakeClock(NOON_TS)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await _seed_price(store, inst, "1250.00")

    async def _place(qty: str) -> Order:
        placed = await place_order(
            db_session,
            clock,
            store,
            portfolio=portfolio,
            request=OrderRequest(
                instrument_id=inst.id,
                side=OrderSide.BUY,
                type=OrderType.LIMIT,
                qty=Decimal(qty),
                limit_price=Decimal("1200.0000"),
                validity=Validity.DAY,
            ),
            sessions=sessions(),
        )
        assert placed.order.status == OrderStatus.PENDING
        return placed.order

    good = await _place("10")
    bad = await _place("5")

    def _flaky_crosses(order: Order, ltp: Decimal) -> bool:
        if order.id == bad.id:
            raise ValueError(f"crosses: unknown order side {order.side!r}")
        return real_crosses(order, ltp)

    monkeypatch.setattr(sweeps_module, "crosses", _flaky_crosses)

    with caplog.at_level(logging.WARNING):
        filled = await fill_crossing_limits(
            db_sessionmaker,
            clock,
            quotes=[quote(inst.id, "1199.50", ts=NOON_TS, source="upstox_ws")],
            redis=redis_client,
        )

    assert filled == 1
    await db_session.refresh(good)
    await db_session.refresh(bad)
    assert good.status == OrderStatus.FILLED
    assert bad.status == OrderStatus.PENDING
    assert any("corrupt" in r.message for r in caplog.records)


async def test_an_oversold_sibling_does_not_cost_a_crossing_limit_its_fill(
    db_session, db_sessionmaker, redis_client, caplog
) -> None:
    """The same oversell as the session-open sweep's version of this test

    above, on the tick path -- where it matters more. The open sweep runs
    once a day through a job runner that records a failure an operator can
    see; this runs from `Streamer._record`, which deliberately swallows and
    logs whatever reaches it because prices are the primary product. So an
    escaping `OrderNotFillable` here recurred on every tick for the rest of
    the session, silently, taking every higher-numbered portfolio's crossing
    limit orders with it.

    Measured at `ff99961`: `OrderNotFillable` raised out of
    `fill_crossing_limits`, all three orders pending, zero `Fill` rows,
    identical on the next tick.
    """
    clock = FakeClock(NOON_TS)
    first = await make_portfolio(db_session)
    second = await make_portfolio(db_session, email="second@example.com")
    assert first.id < second.id  # the stranger is the *later* portfolio in the loop
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await _seed_price(store, inst, "1250.00")
    await make_holding(db_session, first.id, inst.id)  # qty=100
    await make_holding(db_session, second.id, inst.id)  # qty=100

    async def _sell(portfolio, qty: str) -> Order:
        placed = await place_order(
            db_session,
            clock,
            store,
            portfolio=portfolio,
            request=OrderRequest(
                instrument_id=inst.id,
                side=OrderSide.SELL,
                type=OrderType.LIMIT,
                qty=Decimal(qty),
                limit_price=Decimal("1300.0000"),
                validity=Validity.DAY,
            ),
            sessions=sessions(),
        )
        assert placed.order.status == OrderStatus.PENDING
        return placed.order

    one = await _sell(first, "100")
    two = await _sell(first, "100")  # accepted: 100 held, nothing reserved against `one`
    stranger = await _sell(second, "10")

    quotes = [quote(inst.id, "1300.50", ts=NOON_TS, source="upstox_ws")]
    with caplog.at_level(logging.WARNING):
        filled = await fill_crossing_limits(
            db_sessionmaker, clock, quotes=quotes, redis=redis_client
        )

    assert filled == 2  # `one` and `stranger`; `two` was refused, not counted
    await _assert_oversell_settled(db_sessionmaker, one, two, stranger)
    assert any("the fill was refused" in r.message for r in caplog.records)
    assert not any("corrupt type or side" in r.message for r in caplog.records)

    # The next tick three seconds later: `two` is refused again and still
    # changes nothing, and the two fills are not repeated.
    with caplog.at_level(logging.WARNING):
        again = await fill_crossing_limits(
            db_sessionmaker, clock, quotes=quotes, redis=redis_client
        )
    assert again == 0
    await _assert_oversell_settled(db_sessionmaker, one, two, stranger)


async def test_a_delayed_ticks_crossing_fill_is_recorded_as_delayed_not_live(
    db_session, db_sessionmaker, redis_client
) -> None:
    """A price's data quality has to be honest: §4.2's fills record the

    quality of the price they were struck at, and a delayed price must never
    be stored as live.

    This is not a theoretical branch. `Streamer._record` labels a tick
    `"delayed"` whenever it is older than `stream_stale_after_seconds`, which
    is exactly what Upstox's `initial_feed` snapshot replay looks like on
    every websocket reconnect -- so delayed quotes reach this sweep routinely.
    Until fix round 1 nothing held the mapping in place: replacing it with
    `quality = DataQuality.LIVE` unconditionally passed the whole suite.
    """
    clock = FakeClock(NOON_TS)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await _seed_price(store, inst, "1250.00")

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
            limit_price=Decimal("1200.0000"),
            validity=Validity.DAY,
        ),
        sessions=sessions(),
    )
    assert placed.order.status == OrderStatus.PENDING

    filled = await fill_crossing_limits(
        db_sessionmaker,
        clock,
        # The reconnect-replay shape: a crossing price, but not one observed
        # live.
        quotes=[quote(inst.id, "1199.50", ts=NOON_TS, source="upstox_ws", mode="delayed")],
        redis=redis_client,
    )

    assert filled == 1
    fill = await db_session.scalar(select(Fill).where(Fill.order_id == placed.order.id))
    assert fill is not None
    assert fill.price == Decimal("1199.5000")  # still the tick, not the limit
    assert fill.data_quality == DataQuality.DELAYED


async def test_a_tick_at_exactly_the_limit_crosses_it(
    db_session, db_sessionmaker, redis_client
) -> None:
    """§4.2 is `LTP <= limit` for a buy and `LTP >= limit` for a sell, and

    equality is the *likeliest* crossing value rather than an edge case:
    limit prices are validated tick-aligned (`validation.py`) and NSE ticks
    arrive tick-aligned, so a limit order is usually reached exactly, not
    overshot. Until fix round 1 nothing held the boundary in place --
    strict `<`/`>` in `crosses` passed the whole suite, under which a limit
    order at exactly the traded price never fills.

    Both sides in one test, because the two comparisons are separate lines
    in `crosses` and either could be tightened alone. One tick each, because
    an order that stays pending at placement needs its limit on the far side
    of the market -- a buy *below* it, a sell *above* it -- so no single
    price can sit exactly on both.
    """
    clock = FakeClock(NOON_TS)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await _seed_price(store, inst, "1250.00")
    await make_holding(db_session, portfolio.id, inst.id)  # qty=100, so the sell is coverable

    async def _place(side: str, limit: str) -> Order:
        placed = await place_order(
            db_session,
            clock,
            store,
            portfolio=portfolio,
            request=OrderRequest(
                instrument_id=inst.id,
                side=side,
                type=OrderType.LIMIT,
                qty=Decimal("10"),
                limit_price=Decimal(limit),
                validity=Validity.DAY,
            ),
            sessions=sessions(),
        )
        assert placed.order.status == OrderStatus.PENDING
        return placed.order

    bid = await _place(OrderSide.BUY, "1200.0000")  # below the 1250 market
    ask = await _place(OrderSide.SELL, "1300.0000")  # above it

    async def _tick(price: str) -> int:
        return await fill_crossing_limits(
            db_sessionmaker,
            clock,
            quotes=[quote(inst.id, price, ts=NOON_TS, source="upstox_ws")],
            redis=redis_client,
        )

    # `ltp == limit` on the buy: 1200 <= 1200. The sell's 1300 is untouched
    # by this tick, which is what makes the count below a real measurement.
    assert await _tick("1200.00") == 1
    # `ltp == limit` on the sell: 1300 >= 1300.
    assert await _tick("1300.00") == 1

    async with db_sessionmaker() as fresh:
        statuses = dict((await fresh.execute(select(Order.id, Order.status))).all())
        prices = dict((await fresh.execute(select(Fill.order_id, Fill.price))).all())
    assert statuses[bid.id] == OrderStatus.FILLED
    assert statuses[ask.id] == OrderStatus.FILLED
    # At the tick, which here happens to equal each order's own limit.
    assert prices[bid.id] == Decimal("1200.0000")
    assert prices[ask.id] == Decimal("1300.0000")


# --- Task 8b: publishing fills from the two sweep paths --------------------
#
# Task 8 published `order_update` / `fill` / `trigger_fired` events from
# every fill path that owns a single commit (`place_order`, `cancel_order`,
# `fire_trigger` -- see test_events.py). The two sweeps above do not: each
# commits once per *portfolio*, batching N fills under one commit, so a
# publish inside `execute_fill` itself would fire before that commit lands.
# These pin the sweeps' own post-commit publish -- one `publish_fill` per
# fill, never per `touched` instrument (collapsing same-instrument fills
# into one event is exactly the bug this design avoids), addressed to each
# fill's own portfolio owner, and never ahead of the commit that made it
# true.


async def _subscribed(redis_client):
    pubsub = redis_client.pubsub()
    await pubsub.subscribe(ORDER_CHANNEL)
    return pubsub


async def _next_fill_event(pubsub, *, wait_seconds: float = 2.0) -> dict | None:
    """The next real message, skipping pub/sub's own subscribe-confirmation

    frame -- the same shape test_events.py's `_next` already uses for this
    channel.
    """
    message = None
    while message is None or message["type"] != "message":
        message = await pubsub.get_message(timeout=wait_seconds)
        if message is None:
            return None
    data = message["data"]
    return json.loads(data.decode() if isinstance(data, bytes) else data)


async def test_the_session_open_sweep_publishes_one_fill_event_per_fill(
    db_session, redis_client
) -> None:
    """Two queued market buys on the *same* instrument in one portfolio,

    both resolved by the same opening price. `touched` (the sweep's own
    watch-set bookkeeping) collapses the two into a single instrument id --
    publishing from that set instead of from the fills themselves would
    silently drop one of these two events. A fixture with one fill per
    instrument could not catch this: the bug and the correct behaviour look
    identical when there is only one fill to collapse.
    """
    clock = FakeClock(CLOSED_PREVIOUS_EVENING)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await _seed_prior_close(db_session, inst)

    async def _queue(qty: str) -> Order:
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

    first = await _queue("5")
    second = await _queue("3")

    await _seed_open(db_session, inst)
    clock.set(OPEN_TS + timedelta(minutes=2))

    pubsub = await _subscribed(redis_client)
    filled = await fill_at_session_open(db_session, clock, sessions=sessions(), redis=redis_client)
    assert filled == 2

    one = await _next_fill_event(pubsub)
    two = await _next_fill_event(pubsub)
    # Nothing queued behind the pair above -- these two are the whole of
    # this sweep call's channel traffic, not a subset of more that a
    # looser assertion below would miss.
    nothing_else = await _next_fill_event(pubsub, wait_seconds=0.2)
    await pubsub.aclose()

    assert one is not None and two is not None
    assert nothing_else is None
    assert one["type"] == "fill" and two["type"] == "fill"
    assert {one["order"]["id"], two["order"]["id"]} == {first.id, second.id}
    assert one["user_id"] == str(portfolio.user_id)
    assert two["user_id"] == str(portfolio.user_id)
    assert {one["fill"]["qty"], two["fill"]["qty"]} == {"5.00000000", "3.00000000"}


async def test_the_crossing_limit_sweep_publishes_one_fill_event_per_fill(
    db_session, db_sessionmaker, redis_client
) -> None:
    """The tick-path twin of the identical session-open test above: two

    crossing limit buys on the *same* instrument in one portfolio, both
    resolved by the same tick. Same reasoning, same shape of fixture -- see
    that test's docstring for why one fill per instrument would not do.
    """
    clock = FakeClock(NOON_TS)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await _seed_price(store, inst, "1250.00")

    async def _place(qty: str, limit: str) -> Order:
        placed = await place_order(
            db_session,
            clock,
            store,
            portfolio=portfolio,
            request=OrderRequest(
                instrument_id=inst.id,
                side=OrderSide.BUY,
                type=OrderType.LIMIT,
                qty=Decimal(qty),
                limit_price=Decimal(limit),
                validity=Validity.DAY,
            ),
            sessions=sessions(),
        )
        assert placed.order.status == OrderStatus.PENDING
        return placed.order

    first = await _place("5", "1200.0000")
    second = await _place("3", "1199.0000")

    pubsub = await _subscribed(redis_client)
    filled = await fill_crossing_limits(
        db_sessionmaker,
        clock,
        quotes=[quote(inst.id, "1198.50", ts=NOON_TS, source="upstox_ws")],
        redis=redis_client,
    )
    assert filled == 2

    one = await _next_fill_event(pubsub)
    two = await _next_fill_event(pubsub)
    nothing_else = await _next_fill_event(pubsub, wait_seconds=0.2)
    await pubsub.aclose()

    assert one is not None and two is not None
    assert nothing_else is None
    assert {one["order"]["id"], two["order"]["id"]} == {first.id, second.id}
    assert one["user_id"] == str(portfolio.user_id)
    assert two["user_id"] == str(portfolio.user_id)


async def test_the_crossing_limit_sweep_addresses_each_portfolios_fill_to_its_own_owner(
    db_session, db_sessionmaker, redis_client
) -> None:
    """Two portfolios, two different owners, one tick that crosses both

    limits. Each event must carry its *own* fill's owner -- not merely one
    of the two users active in this sweep call, which a swapped `user_id`
    would also satisfy. Checked by pairing each event back to its own
    order id rather than comparing the two received `user_id`s as an
    unordered set, which a swap would pass trivially.
    """
    clock = FakeClock(NOON_TS)
    first_portfolio = await make_portfolio(db_session, email="first@example.com")
    second_portfolio = await make_portfolio(db_session, email="second@example.com")
    assert first_portfolio.user_id != second_portfolio.user_id
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await _seed_price(store, inst, "1250.00")

    async def _place(portfolio, limit: str) -> Order:
        placed = await place_order(
            db_session,
            clock,
            store,
            portfolio=portfolio,
            request=OrderRequest(
                instrument_id=inst.id,
                side=OrderSide.BUY,
                type=OrderType.LIMIT,
                qty=Decimal("5"),
                limit_price=Decimal(limit),
                validity=Validity.DAY,
            ),
            sessions=sessions(),
        )
        assert placed.order.status == OrderStatus.PENDING
        return placed.order

    first_order = await _place(first_portfolio, "1200.0000")
    second_order = await _place(second_portfolio, "1210.0000")

    pubsub = await _subscribed(redis_client)
    filled = await fill_crossing_limits(
        db_sessionmaker,
        clock,
        quotes=[quote(inst.id, "1190.00", ts=NOON_TS, source="upstox_ws")],
        redis=redis_client,
    )
    assert filled == 2

    one = await _next_fill_event(pubsub)
    two = await _next_fill_event(pubsub)
    await pubsub.aclose()
    assert one is not None and two is not None
    by_order = {one["order"]["id"]: one, two["order"]["id"]: two}

    assert by_order[first_order.id]["user_id"] == str(first_portfolio.user_id)
    assert by_order[second_order.id]["user_id"] == str(second_portfolio.user_id)
    # Spelled out rather than implied by the two lines above: each owner is
    # specifically not the *other* portfolio's.
    assert by_order[first_order.id]["user_id"] != str(second_portfolio.user_id)
    assert by_order[second_order.id]["user_id"] != str(first_portfolio.user_id)


async def test_a_failed_commit_leaves_no_fill_event_on_the_channel(
    db_session, redis_client, monkeypatch
) -> None:
    """Pins the post-commit ordering directly, not just by inspection:

    `publish_fill` must run only once `session.commit()` has actually
    landed (events.py's own Redis-after-Postgres rule) -- an event
    announcing a fill that then fails to commit is a lie the client cannot
    retract. Simulated by making the per-portfolio commit itself raise
    after a real fill was flushed: under the correct ordering the publish
    is never reached and nothing lands on the channel; publishing before
    the commit (the mutation §5 of the brief calls for) would have put the
    event on the channel before this raise ever happened.
    """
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

    real_commit = db_session.commit

    async def _failing_commit() -> None:
        raise RuntimeError("the commit never lands")

    monkeypatch.setattr(db_session, "commit", _failing_commit)
    pubsub = await _subscribed(redis_client)

    with pytest.raises(RuntimeError, match="the commit never lands"):
        await fill_at_session_open(db_session, clock, sessions=sessions(), redis=redis_client)

    # Restored before this test's own cleanup touches the session again.
    monkeypatch.setattr(db_session, "commit", real_commit)
    nothing = await _next_fill_event(pubsub, wait_seconds=0.2)
    await pubsub.aclose()
    assert nothing is None
    await db_session.rollback()


# --- Task 8c: closing two gaps the Task 8b review found --------------------
#
# Both gaps are test-coverage gaps, not behavioural ones -- the review
# verified the underlying property holds in both cases before flagging that
# nothing in the suite pinned it down as a regression guard (Findings 1 and
# 2, task-8b-review.md).


async def test_running_fill_at_session_open_twice_does_not_republish_the_first_runs_fill(
    db_session, redis_client
) -> None:
    """§9.1 requires a job to be idempotent on re-run. `fill_at_session_open`
    already is -- a second pass finds nothing `PENDING` and returns 0 -- but
    nothing before this checked that at the *channel* level.
    `test_filling_a_crossing_limit_twice_fills_once` (and the "again" calls
    inside the two oversell tests above) pin "fills once" at the
    return-count level only; a `filled == 0` second run says the fill loop
    did no work, not that the sweep stayed quiet on Redis -- a bug that
    published unconditionally, independent of what was filled, would pass
    every one of those return-count checks while still re-announcing a fill
    the client has already seen. Checked here directly on the channel.
    """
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

    pubsub = await _subscribed(redis_client)
    first_run = await fill_at_session_open(
        db_session, clock, sessions=sessions(), redis=redis_client
    )
    assert first_run == 1
    first_event = await _next_fill_event(pubsub)
    assert first_event is not None
    assert first_event["order"]["id"] == placed.order.id

    # The order is now FILLED, not PENDING -- the second run's own survey
    # finds nothing due, so the publish loop below it never iterates.
    second_run = await fill_at_session_open(
        db_session, clock, sessions=sessions(), redis=redis_client
    )
    assert second_run == 0
    nothing = await _next_fill_event(pubsub, wait_seconds=0.2)
    await pubsub.aclose()
    assert nothing is None


async def test_the_session_open_sweep_addresses_each_portfolios_fill_to_its_own_owner(
    db_session, redis_client
) -> None:
    """The session-open twin of
    `test_the_crossing_limit_sweep_addresses_each_portfolios_fill_to_its_own_owner`
    above -- mirrored rather than reinvented, so the two can be compared at
    a glance. `fill_at_session_open`'s `owner_id`/`publishable` plumbing is
    a structural copy of `fill_crossing_limits`'s, which is exactly why the
    Task 8b review flagged this asymmetry: only the crossing-limit sweep had
    this pinned, and the session-open sweep's own correctness here was an
    inference from code symmetry, not something any test confirmed. Two
    portfolios, two different owners, both queued overnight and both
    resolved by the same opening price. Checked the same way: by pairing
    each event back to its own order id, with the explicit not-equal-to-
    the-other assertion a swapped `user_id` would otherwise pass.
    """
    clock = FakeClock(CLOSED_PREVIOUS_EVENING)
    first_portfolio = await make_portfolio(db_session, email="first@example.com")
    second_portfolio = await make_portfolio(db_session, email="second@example.com")
    assert first_portfolio.user_id != second_portfolio.user_id
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await _seed_prior_close(db_session, inst)

    async def _queue(portfolio) -> Order:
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
        return placed.order

    first_order = await _queue(first_portfolio)
    second_order = await _queue(second_portfolio)

    await _seed_open(db_session, inst)
    clock.set(OPEN_TS + timedelta(minutes=2))

    pubsub = await _subscribed(redis_client)
    filled = await fill_at_session_open(db_session, clock, sessions=sessions(), redis=redis_client)
    assert filled == 2

    one = await _next_fill_event(pubsub)
    two = await _next_fill_event(pubsub)
    await pubsub.aclose()
    assert one is not None and two is not None
    by_order = {one["order"]["id"]: one, two["order"]["id"]: two}

    assert by_order[first_order.id]["user_id"] == str(first_portfolio.user_id)
    assert by_order[second_order.id]["user_id"] == str(second_portfolio.user_id)
    # Spelled out rather than implied by the two lines above: each owner is
    # specifically not the *other* portfolio's.
    assert by_order[first_order.id]["user_id"] != str(second_portfolio.user_id)
    assert by_order[second_order.id]["user_id"] != str(first_portfolio.user_id)
