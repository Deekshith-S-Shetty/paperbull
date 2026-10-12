import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from redis.exceptions import RedisError
from sqlalchemy import select

from paperbull.market_data.calendar.domain import TradingCalendar
from paperbull.market_data.candles.models import CandleMinute
from paperbull.market_data.sessions import NseSessions
from paperbull.platform.clock import FakeClock
from paperbull.trading import reconcile as reconcile_module
from paperbull.trading.enums import DataQuality, OrderSide, OrderStatus, OrderType, Validity
from paperbull.trading.exit_plans import get_plan, set_plan, watched_instruments
from paperbull.trading.models import Fill, Holding, Order
from paperbull.trading.reconcile import reconcile_missed_triggers

from .test_ledger import NOW, make_portfolio
from .test_schema import make_holding, make_instrument

# No module-level conftest.py exists under tests/trading -- test_triggers.py's
# own fixtures (`clock`, `holding`) are already built inline per test file
# rather than shared, and this module follows the same convention rather than
# introducing a conftest.py this package has deliberately never had.


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(NOW)


@pytest.fixture
def nse_sessions() -> NseSessions:
    # An empty TradingCalendar falls back to the plain Mon-Fri 09:15-15:30
    # IST session, same as test_orders.py's own `sessions()` helper -- no
    # test here needs a holiday or a special-session override.
    return NseSessions(TradingCalendar([]))


@pytest.fixture
async def holding(db_session) -> Holding:
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    return await make_holding(db_session, portfolio.id, inst.id)  # qty=100, avg_cost=1250.0000


async def test_a_stop_breached_during_a_streamer_outage_fires_on_restart(
    db_session, clock, holding, nse_sessions, redis_client
) -> None:
    await set_plan(
        db_session,
        clock,
        redis_client,
        holding=holding,
        stop_loss=Decimal("1200.00"),
        target=None,
        exit_date=None,
    )
    # The streamer was down from 10:00 to 10:05 and the price went through the
    # stop in that window. Nothing was evaluating ticks, so nothing fired.
    for minute, low in enumerate(["1240.00", "1210.00", "1180.00", "1195.00", "1230.00"]):
        db_session.add(
            CandleMinute(
                instrument_id=holding.instrument_id,
                ts=datetime(2026, 9, 11, 4, 30, tzinfo=UTC) + timedelta(minutes=minute),
                open=Decimal("1240.00"),
                high=Decimal("1245.00"),
                low=Decimal(low),
                close=Decimal(low),
                volume=100,
                source="upstox_ws",
            )
        )
    await db_session.commit()
    clock.set(datetime(2026, 9, 11, 4, 36, tzinfo=UTC))

    fired = await reconcile_missed_triggers(
        db_session,
        clock,
        sessions=nse_sessions,
        redis=redis_client,
        since=datetime(2026, 9, 11, 4, 30, tzinfo=UTC),
    )
    assert fired == 1
    order = await db_session.scalar(select(Order).where(Order.trigger_reason.is_not(None)))
    assert order is not None
    fill = await db_session.scalar(select(Fill).where(Fill.order_id == order.id))
    assert fill is not None
    # Honest about what it is: nobody watched this price arrive.
    assert fill.data_quality == DataQuality.RECONCILED
    # Fired at the stop, from the candle whose low first reached it -- not at the
    # worst low in the window, and not at the latest close.
    assert fill.price <= Decimal("1200.0000")


async def test_reconciliation_fires_the_earliest_breach_not_the_worst(
    db_session, clock, holding, nse_sessions, redis_client
) -> None:
    # Two candles both breach. The trigger fired once, in the first of them --
    # a simulation that picked the worse price would be inventing a loss.
    # Both candles gap the open below the stop (so each, evaluated alone,
    # fires at its *own* open) -- the only honest answer is the earlier
    # candle's 1190, not the later candle's far-worse 1000.
    await set_plan(
        db_session,
        clock,
        redis_client,
        holding=holding,
        stop_loss=Decimal("1200.00"),
        target=None,
        exit_date=None,
    )
    db_session.add(
        CandleMinute(
            instrument_id=holding.instrument_id,
            ts=datetime(2026, 9, 11, 4, 30, tzinfo=UTC),
            open=Decimal("1190.00"),
            high=Decimal("1195.00"),
            low=Decimal("1185.00"),
            close=Decimal("1190.00"),
            volume=100,
            source="upstox_ws",
        )
    )
    db_session.add(
        CandleMinute(
            instrument_id=holding.instrument_id,
            ts=datetime(2026, 9, 11, 4, 31, tzinfo=UTC),
            open=Decimal("1000.00"),
            high=Decimal("1050.00"),
            low=Decimal("950.00"),
            close=Decimal("1000.00"),
            volume=100,
            source="upstox_ws",
        )
    )
    await db_session.commit()
    clock.set(datetime(2026, 9, 11, 4, 36, tzinfo=UTC))

    fired = await reconcile_missed_triggers(
        db_session,
        clock,
        sessions=nse_sessions,
        redis=redis_client,
        since=datetime(2026, 9, 11, 4, 30, tzinfo=UTC),
    )
    assert fired == 1
    order = await db_session.scalar(select(Order).where(Order.trigger_reason.is_not(None)))
    assert order is not None
    fill = await db_session.scalar(select(Fill).where(Fill.order_id == order.id))
    assert fill is not None
    # Gapped through the stop, so it fills at the triggering candle's own
    # open (minus slippage) -- the first candle's ~1190, nowhere near the
    # second candle's 1000. A `.desc()` walk would reach the second candle
    # first and report that invented, far worse loss instead.
    assert fill.price <= Decimal("1190.0000")
    assert fill.price > Decimal("1100.0000")


async def test_a_cold_start_reconciles_only_this_session(
    db_session, clock, holding, nse_sessions, redis_client
) -> None:
    # No cursor in Redis (since=None). A months-old candle that breached the
    # stop must not fire today -- the holding may have been bought since.
    # The plan's stop (1050) sits squarely inside this candle's range, so
    # without the session-start floor this candle would fire.
    await set_plan(
        db_session,
        clock,
        redis_client,
        holding=holding,
        stop_loss=Decimal("1050.00"),
        target=None,
        exit_date=None,
    )
    db_session.add(
        CandleMinute(
            instrument_id=holding.instrument_id,
            ts=datetime(2026, 6, 1, 5, 0, tzinfo=UTC),
            open=Decimal("1100.00"),
            high=Decimal("1100.00"),
            low=Decimal("1000.00"),
            close=Decimal("1050.00"),
            volume=100,
            source="upstox_ws",
        )
    )
    await db_session.commit()
    # `clock` defaults to NOW (2026-09-28, a Monday), well after the June
    # candle -- today's session starts 2026-09-28 03:45 UTC, which is the
    # floor a cold start must fall back to.
    assert (
        await reconcile_missed_triggers(
            db_session, clock, sessions=nse_sessions, redis=redis_client, since=None
        )
        == 0
    )


async def test_reconciliation_is_idempotent(
    db_session, clock, holding, nse_sessions, redis_client
) -> None:
    # A crash loop must not sell the same holding five times. Task 7's unique
    # index and Task 11's zero-qty check are what make the second run a no-op.
    await set_plan(
        db_session,
        clock,
        redis_client,
        holding=holding,
        stop_loss=Decimal("1200.00"),
        target=None,
        exit_date=None,
    )
    db_session.add(
        CandleMinute(
            instrument_id=holding.instrument_id,
            ts=datetime(2026, 9, 11, 4, 30, tzinfo=UTC),
            open=Decimal("1210.00"),
            high=Decimal("1215.00"),
            low=Decimal("1190.00"),
            close=Decimal("1190.00"),
            volume=100,
            source="upstox_ws",
        )
    )
    await db_session.commit()
    clock.set(datetime(2026, 9, 11, 4, 36, tzinfo=UTC))
    since = datetime(2026, 9, 11, 4, 30, tzinfo=UTC)

    first = await reconcile_missed_triggers(
        db_session, clock, sessions=nse_sessions, redis=redis_client, since=since
    )
    second = await reconcile_missed_triggers(
        db_session, clock, sessions=nse_sessions, redis=redis_client, since=since
    )
    assert first == 1
    assert second == 0

    # Exactly one order, one fill, one sale -- not five.
    orders = await db_session.scalars(select(Order).where(Order.trigger_reason.is_not(None)))
    assert len(orders.all()) == 1
    await db_session.refresh(holding)
    assert holding.qty == Decimal("0")


# --- fix round 1 ------------------------------------------------------------


async def test_the_per_plan_break_prevents_selling_a_reopened_holding_at_a_stale_price(
    db_session, clock, holding, nse_sessions, redis_client, monkeypatch
) -> None:
    """What the `break` at the end of reconcile.py's inner candle loop

    actually guards against. It is *not* a second, harmless no-op fire on
    the same still-closed holding -- fire_trigger's own zero-qty guard
    already covers that, and masks a missing `break` in the simple case:
    three escalating-breach candles against an ordinary holding still give
    `fired == 1` at the correct earliest price even with the `break`
    deleted, because every candle after the first finds `holding.qty == 0`
    and fire_trigger returns `None`.

    What actually breaks without it: a concurrent buy -- the API process
    accepting a new order while this startup walk is still iterating --
    landing right after the first fire closes the position and reopening
    it before the walk reaches a later candle. Without `break`, the walk
    keeps going, re-evaluates that later (worse) candle against the now-
    reopened holding, and sells the newly bought shares at an invented,
    historical price nobody actually got.
    """
    await set_plan(
        db_session,
        clock,
        redis_client,
        holding=holding,
        stop_loss=Decimal("1200.00"),
        target=None,
        exit_date=None,
    )
    # Fires first: gaps to 1190. If the walk ever reached it, the second
    # candle would also fire, far worse, at 1000.
    db_session.add(
        CandleMinute(
            instrument_id=holding.instrument_id,
            ts=datetime(2026, 9, 11, 4, 30, tzinfo=UTC),
            open=Decimal("1190.00"),
            high=Decimal("1195.00"),
            low=Decimal("1185.00"),
            close=Decimal("1190.00"),
            volume=100,
            source="upstox_ws",
        )
    )
    db_session.add(
        CandleMinute(
            instrument_id=holding.instrument_id,
            ts=datetime(2026, 9, 11, 4, 31, tzinfo=UTC),
            open=Decimal("1000.00"),
            high=Decimal("1050.00"),
            low=Decimal("950.00"),
            close=Decimal("1000.00"),
            volume=100,
            source="upstox_ws",
        )
    )
    await db_session.commit()
    clock.set(datetime(2026, 9, 11, 4, 36, tzinfo=UTC))

    real_fire_trigger = reconcile_module.fire_trigger

    async def _reopening_fire_trigger(session, clock, *, plan, decision, data_quality, redis):
        order = await real_fire_trigger(
            session, clock, plan=plan, decision=decision, data_quality=data_quality, redis=redis
        )
        if order is not None:
            # The concurrent buy: lands in the exact window `break` closes
            # -- after this fire commits, before the walk (if it kept
            # going) would reach the next candle.
            holding.qty = Decimal("50")
            holding.avg_cost = Decimal("1190.0000")
            await session.commit()
        return order

    monkeypatch.setattr(reconcile_module, "fire_trigger", _reopening_fire_trigger)

    fired = await reconcile_missed_triggers(
        db_session,
        clock,
        sessions=nse_sessions,
        redis=redis_client,
        since=datetime(2026, 9, 11, 4, 30, tzinfo=UTC),
    )

    assert fired == 1
    orders = (
        await db_session.scalars(select(Order).where(Order.trigger_reason.is_not(None)))
    ).all()
    assert len(orders) == 1
    fill = await db_session.scalar(select(Fill).where(Fill.order_id == orders[0].id))
    assert fill is not None
    # The earliest candle's ~1190, not the second candle's invented 999.50
    # against shares that were not even held when the walk started.
    assert fill.price <= Decimal("1190.0000")
    assert fill.price > Decimal("1100.0000")


async def test_a_cold_start_on_a_non_trading_day_still_bounds_the_floor(
    db_session, clock, holding, nse_sessions, redis_client
) -> None:
    # No session exists "today" at all (a weekend restart) -- this exercises
    # the `else now` branch of the floor computation, which the weekday
    # cold-start test above never reaches (Monday always has a session, so
    # `bounds` is never `None` there). The floor must still be a real
    # instant, not an open door back to unbounded history: this milestone
    # has just finished treating an unbounded price source as a Critical (a
    # 900-day-old close filled a real sell at Rs 4850).
    await set_plan(
        db_session,
        clock,
        redis_client,
        holding=holding,
        stop_loss=Decimal("1050.00"),
        target=None,
        exit_date=None,
    )
    db_session.add(
        CandleMinute(
            instrument_id=holding.instrument_id,
            ts=datetime(2026, 6, 1, 5, 0, tzinfo=UTC),
            open=Decimal("1100.00"),
            high=Decimal("1100.00"),
            low=Decimal("1000.00"),
            close=Decimal("1050.00"),
            volume=100,
            source="upstox_ws",
        )
    )
    await db_session.commit()
    clock.set(datetime(2026, 9, 12, 5, 0, tzinfo=UTC))  # Saturday: no session today

    assert (
        await reconcile_missed_triggers(
            db_session, clock, sessions=nse_sessions, redis=redis_client, since=None
        )
        == 0
    )


async def test_a_since_cursor_inside_todays_session_narrows_the_walk(
    db_session, clock, holding, nse_sessions, redis_client
) -> None:
    # A real cursor (not None, not stale) should narrow the walk past
    # today's session start, not just default back to it -- otherwise a
    # restart would re-evaluate (and safely no-op on) every minute of the
    # session every time, rather than only the genuine gap.
    await set_plan(
        db_session,
        clock,
        redis_client,
        holding=holding,
        stop_loss=Decimal("1200.00"),
        target=None,
        exit_date=None,
    )
    # Before the cursor: breaches, but must be skipped.
    db_session.add(
        CandleMinute(
            instrument_id=holding.instrument_id,
            ts=datetime(2026, 9, 11, 4, 0, tzinfo=UTC),
            open=Decimal("1190.00"),
            high=Decimal("1195.00"),
            low=Decimal("1185.00"),
            close=Decimal("1190.00"),
            volume=100,
            source="upstox_ws",
        )
    )
    await db_session.commit()
    clock.set(datetime(2026, 9, 11, 4, 36, tzinfo=UTC))

    fired = await reconcile_missed_triggers(
        db_session,
        clock,
        sessions=nse_sessions,
        redis=redis_client,
        since=datetime(2026, 9, 11, 4, 30, tzinfo=UTC),  # after the only candle
    )

    assert fired == 0
    assert await db_session.scalar(select(Order).where(Order.trigger_reason.is_not(None))) is None


async def test_a_stale_since_cursor_from_an_earlier_session_is_clamped(
    db_session, clock, holding, nse_sessions, redis_client
) -> None:
    # A cursor the tick path wrote yesterday (or earlier) and never got to
    # overwrite -- a crashed streamer that stayed down across a session
    # boundary -- must not widen today's walk back into history, exactly
    # like a missing cursor must not. The stale candle breaches; only
    # today's session start is allowed to act as the real floor.
    await set_plan(
        db_session,
        clock,
        redis_client,
        holding=holding,
        stop_loss=Decimal("1050.00"),
        target=None,
        exit_date=None,
    )
    db_session.add(
        CandleMinute(
            instrument_id=holding.instrument_id,
            ts=datetime(2026, 9, 10, 5, 0, tzinfo=UTC),  # yesterday (Thursday)
            open=Decimal("1100.00"),
            high=Decimal("1100.00"),
            low=Decimal("1000.00"),
            close=Decimal("1050.00"),
            volume=100,
            source="upstox_ws",
        )
    )
    await db_session.commit()
    clock.set(datetime(2026, 9, 11, 4, 36, tzinfo=UTC))  # Friday, same session cursor is stale for

    fired = await reconcile_missed_triggers(
        db_session,
        clock,
        sessions=nse_sessions,
        redis=redis_client,
        since=datetime(2026, 9, 10, 5, 0, tzinfo=UTC),  # yesterday's stale cursor
    )

    assert fired == 0


# --- fix round 4: one bad plan must not abandon every plan after it -------


async def _unusable_srem(*args, **kwargs):
    raise RedisError("the watch set is unavailable")


async def test_a_watch_set_failure_costs_a_reconciled_fire_nothing_but_a_stale_entry(
    db_session, clock, nse_sessions, redis_client, monkeypatch, caplog
) -> None:
    """A broken watch-set write must not make a reconciled breach look

    unreconciled. Round 4 had `RedisError` in this function's per-plan
    guard, so a Redis hiccup reported a breach that *was* replayed, filled
    and committed as "replay failed; skipping it" -- and this matters more
    here than anywhere else, because this runs once per streamer start and
    the tick path then advances `TRIGGER_CURSOR_KEY` past the window just
    replayed. A breach recorded as skipped is one nobody will ever look at
    again.

    Round 5 moved that failure's handling into `settle_watch_entry`, which
    swallows and logs it: the `srem` runs strictly after the commit, so the
    fill is already durable and "this replay failed" is not a true thing to
    say. The guard itself -- and the scalar-id survey it needs -- is pinned
    by `test_a_poisoned_transaction_is_rolled_back_so_the_next_plan_can_replay`
    below, whose fault really does poison the transaction.
    """
    portfolio = await make_portfolio(db_session)
    first_inst = await make_instrument(db_session, symbol="FRST", isin="INE0000FRST1")
    second_inst = await make_instrument(db_session, symbol="SCND", isin="INE0000SCND1")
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
    outage_start = datetime(2026, 9, 11, 4, 30, tzinfo=UTC)
    for inst in (first_inst, second_inst):
        db_session.add(
            CandleMinute(
                instrument_id=inst.id,
                ts=outage_start,
                open=Decimal("1240.00"),
                high=Decimal("1245.00"),
                low=Decimal("1180.00"),  # through the stop, so both plans fire
                close=Decimal("1190.00"),
                volume=100,
                source="upstox_ws",
            )
        )
    await db_session.commit()
    # Plain ints before the call: the guard's `rollback()` expires every
    # object in the identity map, these fixtures included.
    pairs = ((first_inst.id, first_holding.id), (second_inst.id, second_holding.id))
    clock.set(datetime(2026, 9, 11, 4, 36, tzinfo=UTC))
    monkeypatch.setattr(redis_client, "srem", _unusable_srem)

    with caplog.at_level(logging.WARNING):
        fired = await reconcile_missed_triggers(
            db_session,
            clock,
            sessions=nse_sessions,
            redis=redis_client,
            since=outage_start,
        )

    # Both breaches counted. Round 4 returned 0 here, because `fire_trigger`
    # raised on the `srem` after committing and so never returned the orders
    # it had already filled.
    assert fired == 2
    for instrument_id, holding_id in pairs:
        order = await db_session.scalar(
            select(Order).where(
                Order.instrument_id == instrument_id, Order.trigger_reason.is_not(None)
            )
        )
        assert order is not None
        fill = await db_session.scalar(select(Fill).where(Fill.order_id == order.id))
        assert fill is not None and fill.data_quality == DataQuality.RECONCILED
        assert await get_plan(db_session, holding_id=holding_id) is None
    # The whole cost: both instruments stay watched with no live plan left.
    watched = await watched_instruments(redis_client)
    assert {instrument_id for instrument_id, _ in pairs} <= watched
    assert any("watch-set entry could not be removed" in r.message for r in caplog.records)
    # Nothing reported as failed or skipped, because nothing was.
    assert not any("replay failed" in r.message for r in caplog.records)


async def test_a_poisoned_transaction_is_rolled_back_so_the_next_plan_can_replay(
    db_session, clock, nse_sessions, redis_client, monkeypatch, caplog
) -> None:
    # The guard's rollback, specifically. A real SQL-level fault (not a bare
    # Python raise) leaves Postgres refusing every further statement on the
    # transaction until one happens, so a guard that caught and logged without
    # rolling back would still abandon every later plan -- round 2's mistake,
    # found and fixed in the sweeps, and this function's guard is new enough
    # to have repeated it. The fault is injected on the first plan reached,
    # whichever that is, so the test does not depend on row order.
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
            stop_loss=Decimal("1200.00"),
            target=None,
            exit_date=None,
        )
    outage_start = datetime(2026, 9, 11, 4, 30, tzinfo=UTC)
    for inst in (first_inst, second_inst):
        db_session.add(
            CandleMinute(
                instrument_id=inst.id,
                ts=outage_start,
                open=Decimal("1240.00"),
                high=Decimal("1245.00"),
                low=Decimal("1180.00"),
                close=Decimal("1190.00"),
                volume=100,
                source="upstox_ws",
            )
        )
    await db_session.commit()
    instrument_ids = (first_inst.id, second_inst.id)
    clock.set(datetime(2026, 9, 11, 4, 36, tzinfo=UTC))

    real_fire_trigger = reconcile_module.fire_trigger
    calls = 0

    async def _flaky_fire_trigger(session, clock, *, plan, decision, data_quality, redis):
        nonlocal calls
        calls += 1
        if calls == 1:
            # A foreign-key violation reached by a real flush, with no
            # savepoint of its own around it -- so the transaction is
            # genuinely poisoned, not merely interrupted.
            session.add(
                Order(
                    portfolio_id=999_999_999,
                    instrument_id=plan.holding_id,
                    side=OrderSide.SELL,
                    type=OrderType.MARKET,
                    qty=Decimal("1"),
                    limit_price=None,
                    validity=Validity.DAY,
                    status=OrderStatus.PENDING,
                    placed_at=clock.now(),
                )
            )
            await session.flush()  # raises IntegrityError: fk_orders_portfolio
            return None  # unreachable
        return await real_fire_trigger(
            session, clock, plan=plan, decision=decision, data_quality=data_quality, redis=redis
        )

    monkeypatch.setattr(reconcile_module, "fire_trigger", _flaky_fire_trigger)

    with caplog.at_level(logging.WARNING):
        fired = await reconcile_missed_triggers(
            db_session,
            clock,
            sessions=nse_sessions,
            redis=redis_client,
            since=outage_start,
        )

    # The second plan fired for real, which it could only do on a transaction
    # the guard actually recovered.
    assert fired == 1
    assert calls == 2
    reconciled = (
        await db_session.scalars(
            select(Order).where(
                Order.instrument_id.in_(instrument_ids), Order.trigger_reason.is_not(None)
            )
        )
    ).all()
    assert len(reconciled) == 1
    assert any("replay failed" in r.message for r in caplog.records)
