from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from paperbull.market_data.calendar.domain import TradingCalendar
from paperbull.market_data.candles.models import CandleMinute
from paperbull.market_data.sessions import NseSessions
from paperbull.platform.clock import FakeClock
from paperbull.trading.enums import DataQuality
from paperbull.trading.exit_plans import set_plan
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
        await reconcile_missed_triggers(db_session, clock, sessions=nse_sessions, since=None) == 0
    )


async def test_reconciliation_is_idempotent(
    db_session, clock, holding, nse_sessions, redis_client
) -> None:
    # A crash loop must not sell the same holding five times. Task 7's unique
    # index and Task 11's zero-qty check are what make the second run a no-op.
    await set_plan(
        db_session,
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

    first = await reconcile_missed_triggers(db_session, clock, sessions=nse_sessions, since=since)
    second = await reconcile_missed_triggers(db_session, clock, sessions=nse_sessions, since=since)
    assert first == 1
    assert second == 0

    # Exactly one order, one fill, one sale -- not five.
    orders = await db_session.scalars(select(Order).where(Order.trigger_reason.is_not(None)))
    assert len(orders.all()) == 1
    await db_session.refresh(holding)
    assert holding.qty == Decimal("0")
