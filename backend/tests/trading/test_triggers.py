import asyncio
import logging
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from paperbull.market_data.calendar.domain import TradingCalendar
from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.live.store import Quote, TickStore
from paperbull.market_data.sessions import NseSessions
from paperbull.platform.clock import FakeClock
from paperbull.trading.enums import (
    DataQuality,
    OrderSide,
    OrderStatus,
    OrderType,
    TriggerReason,
    Validity,
)
from paperbull.trading.exit_plans import WATCH_KEY, get_plan, watched_instruments
from paperbull.trading.models import ExitPlan, Fill, Holding, Order, Portfolio
from paperbull.trading.orders import place_order
from paperbull.trading.portfolios import reset_portfolio
from paperbull.trading.triggers import (
    TRIGGER_CURSOR_KEY,
    evaluate_candle,
    evaluate_open,
    evaluate_tick,
    evaluate_triggers_for,
    fire_trigger,
)
from paperbull.trading.validation import OrderRequest

from .test_ledger import NOW, make_portfolio
from .test_schema import make_holding, make_instrument


def plan(*, stop: str | None = None, target: str | None = None) -> ExitPlan:
    # No session needed: constructing an ExitPlan is a plain Python object
    # until it is added to one, and this module touches no database.
    return ExitPlan(
        holding_id=1,
        stop_loss=None if stop is None else Decimal(stop),
        target=None if target is None else Decimal(target),
        exit_date=None,
    )


def test_a_tick_at_or_below_the_stop_fires_it() -> None:
    p = plan(stop="1200.00")
    assert evaluate_tick(p, ltp=Decimal("1201.00")) is None
    fired = evaluate_tick(p, ltp=Decimal("1200.00"))
    assert fired is not None
    assert fired.reason == TriggerReason.STOP_LOSS
    assert fired.price == Decimal("1200.00")
    assert fired.applies_slippage is True


def test_a_tick_at_or_above_the_target_fires_it_without_slippage() -> None:
    p = plan(target="1400.00")
    assert evaluate_tick(p, ltp=Decimal("1399.00")) is None
    fired = evaluate_tick(p, ltp=Decimal("1400.00"))
    assert fired is not None
    assert fired.reason == TriggerReason.TARGET
    # §4.3's table gives the target no slippage. See the module docstring.
    assert fired.applies_slippage is False


def test_a_tick_that_overshoots_the_stop_fills_at_the_tick_not_the_stop_level() -> None:
    # The test above fires exactly at the stop, where price=ltp and
    # price=plan.stop_loss are the same number and cannot tell the two
    # apart. A tick that has moved past the stop separates them: a tick
    # fills at the tick, never at the stop level itself.
    fired = evaluate_tick(plan(stop="1200.00"), ltp=Decimal("1190.00"))
    assert fired is not None
    assert fired.price == Decimal("1190.00")


def test_a_tick_that_overshoots_the_target_fills_at_the_tick_not_the_target_level() -> None:
    # Same ambiguity as the stop case, mirrored: price=ltp and
    # price=plan.target coincide exactly at the target, so this needs a tick
    # that has moved past it.
    fired = evaluate_tick(plan(target="1400.00"), ltp=Decimal("1412.50"))
    assert fired is not None
    assert fired.price == Decimal("1412.50")


def test_a_gap_down_fills_at_the_open_not_at_the_stop() -> None:
    # The stop price never traded. Filling at 1200 would invent 100 rupees a
    # share that the market never offered.
    fired = evaluate_open(plan(stop="1200.00"), open_price=Decimal("1100.00"))
    assert fired is not None
    assert fired.reason == TriggerReason.STOP_LOSS
    assert fired.price == Decimal("1100.00")


def test_a_gap_up_fills_at_the_open_not_at_the_target() -> None:
    fired = evaluate_open(plan(target="1400.00"), open_price=Decimal("1500.00"))
    assert fired is not None and fired.price == Decimal("1500.00")


def test_an_open_that_reaches_neither_level_fires_nothing() -> None:
    assert (
        evaluate_open(plan(stop="1200.00", target="1400.00"), open_price=Decimal("1300.00")) is None
    )


def test_a_candle_holding_both_levels_assumes_the_stop_came_first() -> None:
    # §4.3, explicitly: with candle-only data we cannot know the order, so we
    # take the pessimistic one. A simulation that guessed the target here would
    # report a profit the trader may never have had.
    fired = evaluate_candle(
        plan(stop="1200.00", target="1400.00"),
        open_price=Decimal("1300.00"),
        high=Decimal("1450.00"),
        low=Decimal("1150.00"),
    )
    assert fired is not None
    assert fired.reason == TriggerReason.STOP_LOSS
    assert fired.price == Decimal("1200.00")


def test_a_candle_that_gapped_through_the_stop_still_fills_at_the_open() -> None:
    # The gap rule outranks the intrabody rule: if the session opened below the
    # stop, the open is the first price that existed.
    fired = evaluate_candle(
        plan(stop="1200.00"),
        open_price=Decimal("1100.00"),
        high=Decimal("1180.00"),
        low=Decimal("1050.00"),
    )
    assert fired is not None and fired.price == Decimal("1100.00")


def test_a_candle_that_gapped_through_the_target_still_fills_at_the_open() -> None:
    # Mirror of the gap-down-through-stop case above: a session that opened
    # above the target never traded at the target either.
    fired = evaluate_candle(
        plan(target="1400.00"),
        open_price=Decimal("1500.00"),
        high=Decimal("1550.00"),
        low=Decimal("1480.00"),
    )
    assert fired is not None and fired.price == Decimal("1500.00")


def test_a_candle_reaching_the_target_without_a_gap_or_the_stop_fires_the_target() -> None:
    # The only path that distinguishes candle-level target reconciliation:
    # the open is between the levels (no gap), the low never reaches the
    # stop, and the high alone crosses the target -- so this exercises
    # evaluate_candle's target branch, which nothing else here calls.
    fired = evaluate_candle(
        plan(stop="1200.00", target="1400.00"),
        open_price=Decimal("1300.00"),
        high=Decimal("1450.00"),
        low=Decimal("1250.00"),
    )
    assert fired is not None
    assert fired.reason == TriggerReason.TARGET
    assert fired.price == Decimal("1400.00")


def test_a_candle_whose_low_exactly_touches_the_stop_fires_it() -> None:
    fired = evaluate_candle(
        plan(stop="1200.00"),
        open_price=Decimal("1300.00"),
        high=Decimal("1350.00"),
        low=Decimal("1200.00"),
    )
    assert fired is not None
    assert fired.reason == TriggerReason.STOP_LOSS
    assert fired.price == Decimal("1200.00")


def test_a_candle_whose_high_exactly_touches_the_target_fires_it() -> None:
    fired = evaluate_candle(
        plan(target="1400.00"),
        open_price=Decimal("1300.00"),
        high=Decimal("1400.00"),
        low=Decimal("1250.00"),
    )
    assert fired is not None
    assert fired.reason == TriggerReason.TARGET
    assert fired.price == Decimal("1400.00")


def test_a_plan_with_only_an_exit_date_fires_on_no_price() -> None:
    # The exit-date trigger is a clock event, not a price event (Task 12).
    assert evaluate_tick(plan(), ltp=Decimal("1200.00")) is None


def test_a_broken_invariant_still_resolves_stop_first_on_a_tick() -> None:
    # Task 8's service layer is supposed to keep stop_loss < target, which
    # makes a single tick satisfy both checks impossible -- so a normal plan
    # can never exercise the order of the two `if`s in evaluate_tick. Build a
    # plan that violates the invariant directly (bypassing that service
    # layer, as this module must be able to) to prove the order is really
    # there and not dead code: if target were checked first, this would
    # report a profit the trader never had.
    p = plan(stop="1200.00", target="1100.00")
    fired = evaluate_tick(p, ltp=Decimal("1150.00"))
    assert fired is not None
    assert fired.reason == TriggerReason.STOP_LOSS
    assert fired.price == Decimal("1150.00")


def test_a_broken_invariant_still_resolves_stop_first_on_the_open() -> None:
    # Same reasoning as above, for evaluate_open's gap check.
    p = plan(stop="1200.00", target="1100.00")
    fired = evaluate_open(p, open_price=Decimal("1150.00"))
    assert fired is not None
    assert fired.reason == TriggerReason.STOP_LOSS
    assert fired.price == Decimal("1150.00")


# --- fire_trigger: the locked execution path -------------------------------
#
# Built inline per this test file rather than added to the shared trading
# conftest, matching test_exit_plans.py's own `holding` fixture -- no other
# test module needs a holding with a live exit plan on it.


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(NOW)


@pytest.fixture
async def holding(db_session) -> Holding:
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    return await make_holding(db_session, portfolio.id, inst.id)  # qty=100, avg_cost=1250.0000


@pytest.fixture
async def plan_with_stop(db_session, holding: Holding) -> ExitPlan:
    exit_plan = ExitPlan(
        holding_id=holding.id,
        stop_loss=Decimal("1200.00"),
        target=None,
        exit_date=None,
        created_at=NOW,
        updated_at=NOW,
    )
    db_session.add(exit_plan)
    await db_session.flush()
    return exit_plan


@pytest.fixture
async def plan_with_target(db_session, holding: Holding) -> ExitPlan:
    exit_plan = ExitPlan(
        holding_id=holding.id,
        stop_loss=None,
        target=Decimal("1400.00"),
        exit_date=None,
        created_at=NOW,
        updated_at=NOW,
    )
    db_session.add(exit_plan)
    await db_session.flush()
    return exit_plan


async def test_firing_a_stop_sells_the_whole_holding_with_its_reason(
    db_session, redis_client, clock, holding, plan_with_stop
) -> None:
    # Captured before firing: execute_fill drives the same (identity-mapped)
    # `holding` object's qty to zero as a side effect of this call, so
    # asserting against `holding.qty` *after* firing would compare the
    # order's qty to zero -- the post-fill state, not the position that was
    # actually sold.
    expected_qty = holding.qty
    decision = evaluate_tick(plan_with_stop, ltp=Decimal("1200.00"))
    assert decision is not None

    order = await fire_trigger(
        db_session,
        clock,
        plan=plan_with_stop,
        decision=decision,
        data_quality=DataQuality.LIVE,
        redis=redis_client,
    )

    assert order is not None
    assert order.side == OrderSide.SELL
    assert order.type == OrderType.MARKET
    assert order.qty == expected_qty
    assert order.trigger_reason == TriggerReason.STOP_LOSS
    assert order.status == OrderStatus.FILLED

    # `exit_plan_id` is NULL in the database, not the plan's id: the fire
    # closed the position, which spends the plan (fills.py), and deleting the
    # plan row fires `fk_orders_exit_plan`'s ON DELETE SET NULL. That is the
    # intended outcome -- the plan genuinely no longer exists, and
    # `trigger_reason` above is what still records why this order was placed.
    # Read back as a scalar column rather than off `order`: the in-memory
    # attribute was never marked dirty, so it still holds the id it was
    # constructed with and asserting on it would be asserting on a value the
    # database does not have.
    stored_plan_id = await db_session.scalar(select(Order.exit_plan_id).where(Order.id == order.id))
    assert stored_plan_id is None


async def test_a_stop_fill_is_worse_than_the_trigger_price(
    db_session, redis_client, clock, holding, plan_with_stop
) -> None:
    # Sell-side slippage moves the price down, never up. A stop that filled
    # at or above its trigger price would be flattering the simulation --
    # strictly below, not <=, is the actual claim (a mutation that ignores
    # `applies_slippage` would fill at exactly 1200.0000 and must fail this).
    decision = evaluate_tick(plan_with_stop, ltp=Decimal("1200.00"))
    assert decision is not None

    order = await fire_trigger(
        db_session,
        clock,
        plan=plan_with_stop,
        decision=decision,
        data_quality=DataQuality.LIVE,
        redis=redis_client,
    )
    assert order is not None
    fill = await db_session.scalar(select(Fill).where(Fill.order_id == order.id))
    assert fill is not None
    assert fill.price < Decimal("1200.0000")


async def test_a_target_fill_has_no_slippage(
    db_session, redis_client, clock, holding, plan_with_target
) -> None:
    # The mirror case: applies_slippage is False for a target, so the fill
    # must land exactly on the trigger price, not merely close to it (a
    # mutation that always applies slippage would fill strictly below
    # 1400.0000 and must fail this).
    decision = evaluate_tick(plan_with_target, ltp=Decimal("1400.00"))
    assert decision is not None

    order = await fire_trigger(
        db_session,
        clock,
        plan=plan_with_target,
        decision=decision,
        data_quality=DataQuality.LIVE,
        redis=redis_client,
    )
    assert order is not None
    fill = await db_session.scalar(select(Fill).where(Fill.order_id == order.id))
    assert fill is not None
    assert fill.price == Decimal("1400.0000")


async def test_firing_a_stop_clears_the_whole_plan_not_just_the_exit_date(
    db_session, db_sessionmaker, redis_client, clock, holding, plan_with_stop
) -> None:
    """C3 (fix round 3): every fire sells the whole position (`qty=

    holding.qty`, confirmed by the fixture's own qty=100 -> fully sold
    below), so there is never anything left for a stop/target to protect
    afterward. Round 2's attempt (null only `exit_date`, for the
    exit-date trigger specifically) left a stop/target still live against
    a qty-0 holding -- and because a stop that just fired is by
    definition at or above the current price, it would fire again the
    instant a re-buy made the holding positive, repeatedly.

    Asserted in the strong form the dispatch specifically called for: not
    just "a re-buy produces no second order" (which a fix that left the
    plan behind but happened not to re-fire in this fixture would also
    satisfy), but that the plan row is actually gone and the instrument
    has left the watch set. The no-re-fire check then runs through the
    real tick path (`evaluate_triggers_for`), not a second direct
    `fire_trigger` call, so it is also proof that the watch-set eviction
    itself is what keeps the tick path from ever reaching `fire_trigger`
    again for this holding.
    """
    await redis_client.sadd(WATCH_KEY, holding.instrument_id)
    decision = evaluate_tick(plan_with_stop, ltp=Decimal("1200.00"))
    assert decision is not None

    order = await fire_trigger(
        db_session,
        clock,
        plan=plan_with_stop,
        decision=decision,
        data_quality=DataQuality.LIVE,
        redis=redis_client,
    )

    assert order is not None and order.status == OrderStatus.FILLED
    assert await get_plan(db_session, holding_id=holding.id) is None  # gone, not blanked
    assert holding.instrument_id not in await watched_instruments(redis_client)

    # The re-buy: the same (now qty-0) holding row reused, exactly as
    # fills.py's own BUY path does -- modelled directly rather than
    # driving a full place_order round trip through live pricing.
    await db_session.refresh(holding)
    holding.qty = Decimal("50")
    await db_session.commit()

    fired = await evaluate_triggers_for(
        db_sessionmaker, clock, redis_client, quotes=[_tick(holding.instrument_id, "1150.00")]
    )

    assert fired == 0
    still_only_one = await db_session.scalars(
        select(Order).where(
            Order.instrument_id == holding.instrument_id, Order.status == OrderStatus.FILLED
        )
    )
    assert len(still_only_one.all()) == 1  # the original fire, nothing new


async def test_firing_twice_fills_once(
    db_session, redis_client, clock, holding, plan_with_stop
) -> None:
    # Two ticks a millisecond apart, same session: the second call must be a
    # no-op, not a short position. In this exact sequence (sequential, one
    # session) it is the zero-qty guard that stops the second call -- the
    # first call's execute_fill already drove the holding to zero and
    # committed before the second call starts, so the second never reaches
    # the insert at all. See test_a_pending_trigger_order_already_queued_is_
    # not_duplicated below for a test that actually exercises the unique
    # index's IntegrityError branch, and this file's report for why a truly
    # concurrent version of *this* test exercises the same guard, not that
    # branch (the holding lock already serializes the two calls before
    # either reaches the insert).
    decision = evaluate_tick(plan_with_stop, ltp=Decimal("1200.00"))
    assert decision is not None

    first = await fire_trigger(
        db_session,
        clock,
        plan=plan_with_stop,
        decision=decision,
        data_quality=DataQuality.LIVE,
        redis=redis_client,
    )
    second = await fire_trigger(
        db_session,
        clock,
        plan=plan_with_stop,
        decision=decision,
        data_quality=DataQuality.LIVE,
        redis=redis_client,
    )

    assert first is not None
    assert first.status == OrderStatus.FILLED
    assert second is None


async def test_a_trigger_on_a_closed_holding_is_a_no_op(
    db_session, redis_client, clock, holding, plan_with_stop
) -> None:
    # A manual sell got there first. Section 4.3 calls this "holding already
    # closed"; from the trigger's side it is a no-op, not an exception on
    # the tick path. Mutation: removing this zero-qty check would let
    # fire_trigger insert and fill a degenerate qty=0 sell order instead of
    # returning None, so this is the test that specifically pins it.
    holding.qty = Decimal("0")
    await db_session.flush()
    decision = evaluate_tick(plan_with_stop, ltp=Decimal("1200.00"))
    assert decision is not None

    assert (
        await fire_trigger(
            db_session,
            clock,
            plan=plan_with_stop,
            decision=decision,
            data_quality=DataQuality.LIVE,
            redis=redis_client,
        )
        is None
    )


async def test_a_trigger_against_an_archived_portfolio_is_a_no_op(
    db_session, redis_client, clock, holding, plan_with_stop
) -> None:
    # Section 4.5: a reset leaves the old portfolio read-only, but
    # `reset_portfolio` never touches holdings or exit plans -- both
    # survive, live, on the archived portfolio, so a tick can still fire
    # this plan. Checking only `result is None` would not distinguish this
    # guard from a bug that creates the order and then bails for some
    # other reason, so this asserts the stronger claim: no order row and no
    # fill row exist for this plan at all, proving fire_trigger never
    # reached the insert.
    portfolio = await db_session.get(Portfolio, holding.portfolio_id)
    assert portfolio is not None
    await reset_portfolio(db_session, clock, portfolio, redis=redis_client)  # archives it in place

    decision = evaluate_tick(plan_with_stop, ltp=Decimal("1200.00"))
    assert decision is not None

    result = await fire_trigger(
        db_session,
        clock,
        plan=plan_with_stop,
        decision=decision,
        data_quality=DataQuality.LIVE,
        redis=redis_client,
    )

    assert result is None
    orders = await db_session.scalars(select(Order).where(Order.exit_plan_id == plan_with_stop.id))
    assert orders.all() == []
    fills = await db_session.scalars(
        select(Fill)
        .join(Order, Order.id == Fill.order_id)
        .where(Order.exit_plan_id == plan_with_stop.id)
    )
    assert fills.all() == []


async def test_a_trigger_on_a_suspended_instrument_is_a_no_op(
    db_session, redis_client, clock, holding, plan_with_stop
) -> None:
    # Section 4.5: a suspended/delisted instrument is frozen at its last
    # traded price and explicitly "not sellable" -- a stop-loss on one must
    # not fire and fill today. Same strong assertion as the archived-
    # portfolio test above: no order row and no fill row at all, proving
    # this never reached the insert.
    instrument = await db_session.get(Instrument, holding.instrument_id)
    assert instrument is not None
    instrument.is_suspended = True
    await db_session.flush()

    decision = evaluate_tick(plan_with_stop, ltp=Decimal("1200.00"))
    assert decision is not None

    result = await fire_trigger(
        db_session,
        clock,
        plan=plan_with_stop,
        decision=decision,
        data_quality=DataQuality.LIVE,
        redis=redis_client,
    )

    assert result is None
    orders = await db_session.scalars(select(Order).where(Order.exit_plan_id == plan_with_stop.id))
    assert orders.all() == []
    fills = await db_session.scalars(
        select(Fill)
        .join(Order, Order.id == Fill.order_id)
        .where(Order.exit_plan_id == plan_with_stop.id)
    )
    assert fills.all() == []


async def test_a_pending_trigger_order_already_queued_is_not_duplicated(
    db_session, redis_client, clock, holding, plan_with_stop
) -> None:
    """Exercises the IntegrityError catch itself, deterministically.

    This repo's mandated lock order -- portfolio, then holding, held across
    the whole insert-to-commit span -- already serializes two concurrent
    `fire_trigger` calls on the *same* plan at the holding lock, long before
    either could reach the insert that the partial unique index guards. So a
    genuine two-session race against this same plan/holding always resolves
    via the zero-qty guard above, never via this catch (confirmed by
    running the sequential test above's logic under `asyncio.gather` with
    two sessions: the loser still sees qty=0, not an IntegrityError). What
    *does* reach this catch is a pending trigger order that exists for some
    other reason -- modelled directly here by inserting one -- which is
    exactly the end state the index defends regardless of how it arose.
    """
    other_pending = Order(
        portfolio_id=holding.portfolio_id,
        instrument_id=holding.instrument_id,
        side=OrderSide.SELL,
        type=OrderType.MARKET,
        qty=holding.qty,
        limit_price=None,
        validity=Validity.DAY,
        status=OrderStatus.PENDING,
        trigger_reason=TriggerReason.STOP_LOSS,
        exit_plan_id=plan_with_stop.id,
        placed_at=NOW,
    )
    db_session.add(other_pending)
    await db_session.flush()

    decision = evaluate_tick(plan_with_stop, ltp=Decimal("1200.00"))
    assert decision is not None

    result = await fire_trigger(
        db_session,
        clock,
        plan=plan_with_stop,
        decision=decision,
        data_quality=DataQuality.LIVE,
        redis=redis_client,
    )

    assert result is None
    # Never reached execute_fill: the holding is untouched by this call.
    await db_session.refresh(holding)
    assert holding.qty == Decimal("100")


async def test_an_unrelated_integrity_violation_is_not_swallowed(
    db_session, redis_client, clock, holding
) -> None:
    """The catch in fire_trigger is keyed on the partial index's *name*, not

    on IntegrityError broadly -- a blanket `except IntegrityError: return
    None` would pass every other test in this file while also turning a
    real schema fault into the same silent None as a routine double-fire.
    A plan whose id does not exist in `exit_plans` violates
    `fk_orders_exit_plan` instead, a different constraint, and that must
    propagate rather than be swallowed.
    """
    bogus_plan = ExitPlan(
        id=999_999,
        holding_id=holding.id,
        stop_loss=Decimal("1200.00"),
        target=None,
        exit_date=None,
        created_at=NOW,
        updated_at=NOW,
    )  # deliberately never added to the session -- fire_trigger only reads
    # plan.holding_id and plan.id off it, never queries exit_plans itself.

    decision = evaluate_tick(bogus_plan, ltp=Decimal("1200.00"))
    assert decision is not None

    with pytest.raises(IntegrityError, match="fk_orders_exit_plan"):
        await fire_trigger(
            db_session,
            clock,
            plan=bogus_plan,
            decision=decision,
            data_quality=DataQuality.LIVE,
            redis=redis_client,
        )


async def test_two_concurrent_fires_on_the_same_plan_fill_exactly_once(
    db_session, redis_client, db_sessionmaker, clock, holding, plan_with_stop
) -> None:
    """The end-to-end regression for "firing a trigger, exactly once": two

    genuinely concurrent callers (separate sessions, separate connections),
    racing on the same plan. Exactly one must come back with a filled
    order; the other must come back empty-handed, and the position must
    end up sold once, not twice or zero times.
    """
    await db_session.commit()  # make the fixtures visible to the other connections
    decision = evaluate_tick(plan_with_stop, ltp=Decimal("1200.00"))
    assert decision is not None

    async def attempt() -> Order | None:
        async with db_sessionmaker() as session:
            return await fire_trigger(
                session,
                clock,
                plan=plan_with_stop,
                decision=decision,
                data_quality=DataQuality.LIVE,
                redis=redis_client,
            )

    first, second = await asyncio.gather(attempt(), attempt())
    results = [first, second]
    filled = [r for r in results if r is not None]

    assert len(filled) == 1, "exactly one of the two concurrent fires should win"
    assert filled[0].status == OrderStatus.FILLED

    await db_session.refresh(holding)
    assert holding.qty == Decimal("0")  # sold once, not twice


# --- evaluate_triggers_for: the tick path's hook ---------------------------
#
# Built inline per this test file, same as the `holding`/`plan_with_stop`
# fixtures above: no other test module needs these.


def _tick(instrument_id: int, price: str, *, ts=NOW, mode: str = "live") -> Quote:
    return Quote(
        instrument_id=instrument_id,
        last_price=Decimal(price),
        close_price=None,
        volume=None,
        ts=ts,
        source="upstox_ws",
        mode=mode,  # type: ignore[arg-type]
    )


async def test_an_empty_intersection_never_opens_a_session(redis_client, clock) -> None:
    # The hot path: almost every tick batch has nothing watched in it. A
    # sessionmaker that counts its own calls (rather than one that merely
    # raises) is what keeps this test honest even though production code
    # wraps the call in a swallow-and-log try/except elsewhere -- a raise
    # here would get caught and logged just the same as a real bug would,
    # so only a side effect recorded *before* any exception can tell the
    # two apart.
    calls = 0

    def counting_sessionmaker():
        nonlocal calls
        calls += 1
        raise AssertionError("evaluate_triggers_for opened a session for an empty intersection")

    fired = await evaluate_triggers_for(
        counting_sessionmaker, clock, redis_client, quotes=[_tick(999_999, "1250.00")]
    )

    assert fired == 0
    assert calls == 0


async def test_a_watched_instruments_tick_fires_its_stop(
    db_session, db_sessionmaker, redis_client, clock, holding, plan_with_stop
) -> None:
    await redis_client.sadd(WATCH_KEY, holding.instrument_id)
    await db_session.commit()  # make the fixtures visible to db_sessionmaker's connection

    fired = await evaluate_triggers_for(
        db_sessionmaker, clock, redis_client, quotes=[_tick(holding.instrument_id, "1199.00")]
    )

    assert fired == 1
    order = await db_session.scalar(select(Order).where(Order.trigger_reason.is_not(None)))
    assert order is not None and order.status == OrderStatus.FILLED


async def test_a_delayed_ticks_fill_is_recorded_as_delayed_not_live(
    db_session, db_sessionmaker, redis_client, clock, holding, plan_with_stop
) -> None:
    # `quality = DataQuality.LIVE if quote.mode == "live" else DataQuality.DELAYED`
    # has two arms; every other test in this file only ever exercises the
    # `live` one. A reconnect-replayed tick (streamer.py's own age guard) or
    # a REST-polled one both arrive here labelled "delayed", and that label
    # must survive onto the fill it causes -- it is the honesty label a
    # trader's P&L and the blotter both rely on.
    await redis_client.sadd(WATCH_KEY, holding.instrument_id)
    await db_session.commit()

    fired = await evaluate_triggers_for(
        db_sessionmaker,
        clock,
        redis_client,
        quotes=[_tick(holding.instrument_id, "1199.00", mode="delayed")],
    )

    assert fired == 1
    order = await db_session.scalar(select(Order).where(Order.trigger_reason.is_not(None)))
    assert order is not None
    fill = await db_session.scalar(select(Fill).where(Fill.order_id == order.id))
    assert fill is not None and fill.data_quality == DataQuality.DELAYED


async def test_the_cursor_records_the_latest_evaluated_ticks_timestamp(
    db_sessionmaker, redis_client, clock
) -> None:
    # Task 14's restart reconciliation reads this cursor to replay only the
    # gap since the tick path's last evaluation, instead of always flooring
    # at the current session's start. Written even though neither id here
    # is watched by anyone -- the cursor means "ticks up to here were
    # evaluated", not "a trigger fired here" -- and pinned on the *later*
    # of two distinct timestamps, not just "a" timestamp, so a mutation
    # that wrote `min` instead of `max` (or the first/last quote rather
    # than the latest) would fail this.
    earlier = _tick(111, "1.00", ts=NOW - timedelta(minutes=1))
    later = _tick(222, "2.00", ts=NOW)

    await evaluate_triggers_for(db_sessionmaker, clock, redis_client, quotes=[earlier, later])

    cursor = await redis_client.get(TRIGGER_CURSOR_KEY)
    assert cursor is not None
    assert datetime.fromisoformat(cursor.decode()) == NOW


async def test_a_tick_that_crosses_neither_level_fires_nothing(
    db_session, db_sessionmaker, redis_client, clock, holding, plan_with_stop
) -> None:
    await redis_client.sadd(WATCH_KEY, holding.instrument_id)
    await db_session.commit()

    fired = await evaluate_triggers_for(
        db_sessionmaker, clock, redis_client, quotes=[_tick(holding.instrument_id, "1300.00")]
    )

    assert fired == 0
    assert await db_session.scalar(select(Order).where(Order.trigger_reason.is_not(None))) is None


async def test_an_id_with_no_matching_plan_in_the_batch_is_ignored(
    db_session, db_sessionmaker, redis_client, clock, holding, plan_with_stop
) -> None:
    # The batch carries a second instrument that is watched by nobody and
    # has no plan at all -- it must not make the whole batch's evaluation
    # fail, and must not be mistaken for the one that is actually watched.
    await redis_client.sadd(WATCH_KEY, holding.instrument_id)
    await db_session.commit()

    fired = await evaluate_triggers_for(
        db_sessionmaker,
        clock,
        redis_client,
        quotes=[_tick(999_999, "1.00"), _tick(holding.instrument_id, "1199.00")],
    )

    assert fired == 1


async def test_a_failure_opening_the_session_is_swallowed_and_logged(
    redis_client, clock, holding, caplog
) -> None:
    # Mutation this pins: removing the try/except around the body (or
    # narrowing it to skip the `sessionmaker()` call) would let this
    # RuntimeError escape -- which, called from `Streamer._record`, would
    # kill a tick-publish cycle over a database blip.
    await redis_client.sadd(WATCH_KEY, holding.instrument_id)

    def broken_sessionmaker():
        raise RuntimeError("database is down")

    with caplog.at_level(logging.ERROR):
        fired = await evaluate_triggers_for(
            broken_sessionmaker,
            clock,
            redis_client,
            quotes=[_tick(holding.instrument_id, "1.00")],
        )

    assert fired == 0
    assert any("evaluate_triggers_for failed" in r.message for r in caplog.records)


# --- the sequence the rule is actually for -------------------------------


async def _tradeable(db_session, store: TickStore, instrument_id: int, price: str) -> None:
    """A live tick and a prior daily close, so `place_order` can quote and

    fill a market order against this instrument at `price`.
    """
    await store.publish([_tick(instrument_id, price)])
    db_session.add(
        CandleDaily(
            instrument_id=instrument_id,
            trade_date=date(2026, 9, 25),
            open=Decimal(price),
            high=Decimal(price),
            low=Decimal(price),
            close=Decimal(price),
            prev_close=Decimal(price),
            volume=1_000_000,
            turnover=Decimal("1150000000"),
            source="nse_bhavcopy",
        )
    )
    await db_session.commit()


def _market(instrument_id: int, side: str, qty: str) -> OrderRequest:
    return OrderRequest(
        instrument_id=instrument_id,
        side=side,
        type=OrderType.MARKET,
        qty=Decimal(qty),
        limit_price=None,
        validity=Validity.DAY,
    )


async def test_a_hand_sold_and_rebought_position_is_not_liquidated_by_the_old_stop(
    db_session, db_sessionmaker, redis_client, clock, holding, plan_with_stop
) -> None:
    """The sequence a reviewer drove end to end, and the reason the rule is

    "a position reaching zero spends its plan" rather than "a trigger fire
    spends the plan": sell the whole position by hand, re-buy some, one tick.
    A stop that the market has already reached is at or above the last price
    by definition, so an old stop left behind on the re-bought holding fires
    on the very next tick and liquidates a position the trader never set it
    for -- identical harm to the route a trigger fire takes, via the
    sequence a user takes every day.

    Every step runs through real code: `place_order` for both the sell and
    the re-buy (so `execute_fill`'s own BUY-side holding-reuse path is what
    puts quantity back on the same row, not a hand-set `qty`), and
    `evaluate_triggers_for` for the tick.
    """
    store = TickStore(redis_client, clock)
    await redis_client.sadd(WATCH_KEY, holding.instrument_id)
    # 1150 is below the fixture's 1200 stop, so a surviving stop would fire
    # on the tick at the end -- which is what makes that assertion mean
    # something rather than pass vacuously.
    await _tradeable(db_session, store, holding.instrument_id, "1150.00")
    portfolio = await db_session.get(Portfolio, holding.portfolio_id)
    assert portfolio is not None

    sold = await place_order(
        db_session,
        clock,
        store,
        portfolio=portfolio,
        request=_market(holding.instrument_id, OrderSide.SELL, "100"),
        sessions=NseSessions(TradingCalendar([])),
    )
    assert sold.order.status == OrderStatus.FILLED
    assert holding.qty == Decimal("0")
    assert await get_plan(db_session, holding_id=holding.id) is None
    assert holding.instrument_id not in await watched_instruments(redis_client)

    rebought = await place_order(
        db_session,
        clock,
        store,
        portfolio=portfolio,
        request=_market(holding.instrument_id, OrderSide.BUY, "50"),
        sessions=NseSessions(TradingCalendar([])),
    )
    assert rebought.order.status == OrderStatus.FILLED
    assert holding.qty == Decimal("50")  # the same row, reused by execute_fill

    # Put the instrument back in the watch set by hand before the tick. Not
    # because anything would (a `refresh_watch_set` rebuild derives the set
    # from live plans, and there is none) but to make the Postgres half
    # independently load-bearing: with the entry restored, the tick path does
    # open a session and does run its query, so "nothing fires" can only be
    # because the plan row is gone -- not because the cheap Redis
    # short-circuit happened to hide a plan that was left behind.
    await redis_client.sadd(WATCH_KEY, holding.instrument_id)
    await db_session.commit()

    fired = await evaluate_triggers_for(
        db_sessionmaker, clock, redis_client, quotes=[_tick(holding.instrument_id, "1150.00")]
    )

    assert fired == 0
    await db_session.refresh(holding)
    assert holding.qty == Decimal("50")  # the new position is untouched
    sells = (
        await db_session.scalars(
            select(Order).where(
                Order.instrument_id == holding.instrument_id, Order.side == OrderSide.SELL
            )
        )
    ).all()
    assert len(sells) == 1  # the trader's own sell, and nothing else
    assert sells[0].trigger_reason is None
