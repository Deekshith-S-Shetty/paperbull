from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from paperbull.market_data.calendar.domain import TradingCalendar
from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.live.store import Quote, TickStore
from paperbull.market_data.sessions import NseSessions
from paperbull.platform.clock import FakeClock
from paperbull.trading.enums import DataQuality, OrderSide, OrderType, Validity
from paperbull.trading.errors import OrderRejected
from paperbull.trading.quoting import quote_order
from paperbull.trading.validation import OrderRequest

from .test_ledger import make_portfolio
from .test_schema import make_instrument

OPEN = datetime(2026, 9, 28, 5, 0, tzinfo=UTC)  # Monday 10:30 IST
CLOSED = datetime(2026, 9, 28, 13, 0, tzinfo=UTC)  # Monday 18:30 IST


def sessions() -> NseSessions:
    return NseSessions(TradingCalendar([]))


async def seed(db_session, store, inst, price="1250.00", mode="live") -> None:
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


def market_buy(inst, qty="100") -> OrderRequest:
    return OrderRequest(
        instrument_id=inst.id,
        side=OrderSide.BUY,
        type=OrderType.MARKET,
        qty=Decimal(qty),
        limit_price=None,
        validity=Validity.DAY,
    )


async def test_a_market_buy_quote_matches_the_figures_a_fill_would_book(
    db_session, redis_client
) -> None:
    clock = FakeClock(OPEN)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await seed(db_session, store, inst)

    quote = await quote_order(
        db_session,
        clock,
        store,
        portfolio=portfolio,
        instrument=inst,
        request=market_buy(inst),
        sessions=sessions(),
    )

    # The same arithmetic Task 9 of M2a pinned: fraction 0.000510 on a ₹125,000
    # order against ₹125cr ADTV, 1250 x 1.000510 = 1250.6375, up to the 5-paise
    # tick = 1250.65. Turnover 125,065.00 → charges 148.51.
    assert quote.reference_price == Decimal("1250.0000")
    assert quote.estimated_price == Decimal("1250.6500")
    assert quote.charges.total == Decimal("148.51")
    assert quote.cash_required == Decimal("125838.84")
    assert quote.available_cash == Decimal("1000000.00")
    assert quote.data_quality == DataQuality.LIVE
    assert quote.market_open is True
    assert quote.fills_now is True
    assert quote.warnings == []


async def test_a_quote_while_closed_says_so_and_will_not_fill_now(db_session, redis_client) -> None:
    clock = FakeClock(CLOSED)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await seed(db_session, store, inst)

    quote = await quote_order(
        db_session,
        clock,
        store,
        portfolio=portfolio,
        instrument=inst,
        request=market_buy(inst),
        sessions=sessions(),
    )

    assert quote.market_open is False
    assert quote.fills_now is False
    assert any("closed" in w.lower() for w in quote.warnings)


async def test_a_limit_buy_quote_prices_against_its_own_limit(db_session, redis_client) -> None:
    clock = FakeClock(OPEN)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await seed(db_session, store, inst)

    quote = await quote_order(
        db_session,
        clock,
        store,
        portfolio=portfolio,
        instrument=inst,
        request=OrderRequest(
            instrument_id=inst.id,
            side=OrderSide.BUY,
            type=OrderType.LIMIT,
            qty=Decimal("10"),
            limit_price=Decimal("1200.00"),
            validity=Validity.DAY,
        ),
        sessions=sessions(),
    )

    # A pending limit buy can never pay more than its limit, so that is what it
    # must reserve against -- the figure M2a's Task 9 fix established.
    assert quote.worst_case_price == Decimal("1200.00")
    assert quote.cash_required == Decimal("12074.25")
    assert quote.fills_now is False


async def test_a_quote_reports_a_delayed_price_as_delayed(db_session, redis_client) -> None:
    clock = FakeClock(OPEN)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await seed(db_session, store, inst, mode="delayed")

    quote = await quote_order(
        db_session,
        clock,
        store,
        portfolio=portfolio,
        instrument=inst,
        request=market_buy(inst),
        sessions=sessions(),
    )
    assert quote.data_quality == DataQuality.DELAYED


async def test_quoting_an_unaffordable_order_still_rejects(db_session, redis_client) -> None:
    clock = FakeClock(OPEN)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await seed(db_session, store, inst)

    with pytest.raises(OrderRejected, match="cash"):
        await quote_order(
            db_session,
            clock,
            store,
            portfolio=portfolio,
            instrument=inst,
            request=market_buy(inst, "100000"),
            sessions=sessions(),
        )


async def test_an_instrument_with_no_price_cannot_be_quoted(db_session, redis_client) -> None:
    clock = FakeClock(OPEN)
    portfolio = await make_portfolio(db_session)
    ghost = await make_instrument(db_session, symbol="GHOST", isin="INE777Z01011")
    store = TickStore(redis_client, clock)

    with pytest.raises(OrderRejected, match="price"):
        await quote_order(
            db_session,
            clock,
            store,
            portfolio=portfolio,
            instrument=ghost,
            request=market_buy(ghost),
            sessions=sessions(),
        )
