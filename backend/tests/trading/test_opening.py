from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from paperbull.market_data.calendar.domain import TradingCalendar
from paperbull.market_data.candles.models import CandleDaily, CandleMinute
from paperbull.market_data.sessions import NseSessions
from paperbull.trading.enums import DataQuality, OrderSide, OrderType, Validity
from paperbull.trading.models import Order
from paperbull.trading.opening import fills_at_open, opening_price

from .test_schema import make_instrument

DAY = date(2026, 9, 11)  # a Friday -- a trading day with no calendar override needed
OPEN_TS = datetime(2026, 9, 11, 3, 45, tzinfo=UTC)  # 09:15 IST


def sessions() -> NseSessions:
    return NseSessions(TradingCalendar([]))


def _order(*, side: str, type_: str, limit: str | None) -> Order:
    return Order(
        portfolio_id=1,
        instrument_id=1,
        side=side,
        type=type_,
        qty=Decimal("10"),
        limit_price=None if limit is None else Decimal(limit),
        validity=Validity.DAY,
        status="pending",
        placed_at=OPEN_TS,
    )


def test_a_market_order_fills_at_the_open_whatever_the_price() -> None:
    order = _order(side=OrderSide.BUY, type_=OrderType.MARKET, limit=None)
    assert fills_at_open(order, Decimal("1250.00")) is True


def test_a_limit_buy_fills_only_when_the_session_opens_at_or_below_the_limit() -> None:
    order = _order(side=OrderSide.BUY, type_=OrderType.LIMIT, limit="1200.00")
    assert fills_at_open(order, Decimal("1199.00")) is True
    assert fills_at_open(order, Decimal("1200.00")) is True  # at the limit counts
    assert fills_at_open(order, Decimal("1201.00")) is False  # stays pending


def test_a_limit_sell_mirrors_the_buy() -> None:
    order = _order(side=OrderSide.SELL, type_=OrderType.LIMIT, limit="1300.00")
    assert fills_at_open(order, Decimal("1301.00")) is True
    assert fills_at_open(order, Decimal("1300.00")) is True
    assert fills_at_open(order, Decimal("1299.00")) is False


def test_a_limit_order_with_no_limit_price_stays_pending_rather_than_fill_blind() -> None:
    # Validation never actually produces this row (a limit order without a
    # limit is rejected before it reaches here), but a corrupt one must not
    # fill at a price nobody specified -- it should stay visibly pending.
    # Deliberately *not* a raise (contrast the two tests below): a missing
    # limit has an unambiguous safe answer, so this pins `False` against a
    # later reader "tidying up" the asymmetry into a third raise.
    order = _order(side=OrderSide.BUY, type_=OrderType.LIMIT, limit=None)
    assert fills_at_open(order, Decimal("1.00")) is False


def test_fills_at_open_raises_on_an_unrecognised_order_type() -> None:
    # "stop" is not a type validation ever lets through order placement, so
    # reaching this is a corrupted row -- there is no safe default to guess
    # at a price with, unlike the null-limit case above.
    order = _order(side=OrderSide.BUY, type_="stop", limit=None)
    with pytest.raises(ValueError, match="type"):
        fills_at_open(order, Decimal("1250.00"))


def test_fills_at_open_raises_on_an_unrecognised_order_side() -> None:
    order = _order(side="short", type_=OrderType.LIMIT, limit="1200.00")
    with pytest.raises(ValueError, match="side"):
        fills_at_open(order, Decimal("1199.00"))


async def test_opening_price_is_the_first_minute_bar_not_the_latest(db_session) -> None:
    inst = await make_instrument(db_session)
    # Three bars in the session; the opening price is the first one's `open`,
    # which is the only one that answers "where did this session start".
    for minute, (o, c) in enumerate(
        [("1250.00", "1255.00"), ("1255.00", "1260.00"), ("1260.00", "1240.00")]
    ):
        db_session.add(
            CandleMinute(
                instrument_id=inst.id,
                ts=OPEN_TS + timedelta(minutes=minute),
                open=Decimal(o),
                high=Decimal(c),
                low=Decimal(o),
                close=Decimal(c),
                volume=100,
                source="upstox_ws",
            )
        )
    await db_session.flush()

    found = await opening_price(db_session, inst.id, day=DAY, sessions=sessions())
    assert found is not None
    assert found.price == Decimal("1250.0000")
    # Never live: by the time anything reads this, it describes a past moment.
    assert found.data_quality == DataQuality.DELAYED


async def test_opening_price_falls_back_to_the_daily_open(db_session) -> None:
    inst = await make_instrument(db_session)
    # No minute bars at all -- a token-less deployment, or a backfilled day.
    db_session.add(
        CandleDaily(
            instrument_id=inst.id,
            trade_date=DAY,
            open=Decimal("1248.00"),
            high=Decimal("1260.00"),
            low=Decimal("1240.00"),
            close=Decimal("1255.00"),
            prev_close=Decimal("1255.00"),
            volume=10_000,
            turnover=Decimal("12480000.00"),
            source="nse_bhavcopy",
        )
    )
    await db_session.flush()

    found = await opening_price(db_session, inst.id, day=DAY, sessions=sessions())
    assert found is not None
    assert found.price == Decimal("1248.0000")
    # Still never live -- a backfilled daily bar is exactly as past-tense as a
    # minute bar would have been.
    assert found.data_quality == DataQuality.DELAYED


async def test_opening_price_does_not_fall_back_to_an_earlier_days_daily_candle(
    db_session,
) -> None:
    """The daily fallback must key on `trade_date == day` exactly, not

    "the most recent day at or before `day`". The two readings only differ
    on a day with no candle of its own -- and reaching backward there would
    be a fill at a stale price from a session that already happened, which
    is exactly the defect this function exists to prevent.
    """
    inst = await make_instrument(db_session)
    earlier = DAY - timedelta(days=3)
    db_session.add(
        CandleDaily(
            instrument_id=inst.id,
            trade_date=earlier,
            open=Decimal("999.00"),
            high=Decimal("999.00"),
            low=Decimal("999.00"),
            close=Decimal("999.00"),
            prev_close=Decimal("999.00"),
            volume=10_000,
            turnover=Decimal("9990000.00"),
            source="nse_bhavcopy",
        )
    )
    await db_session.flush()

    assert await opening_price(db_session, inst.id, day=DAY, sessions=sessions()) is None


async def test_opening_price_is_none_on_a_day_with_no_data_at_all(db_session) -> None:
    inst = await make_instrument(db_session)
    # The caller turns this into "leave the order pending", never into a fill
    # at an invented price.
    assert await opening_price(db_session, inst.id, day=DAY, sessions=sessions()) is None


async def test_opening_price_is_none_on_a_non_trading_day(db_session) -> None:
    inst = await make_instrument(db_session)
    saturday = date(2026, 9, 12)
    # `session_bounds` returns `None` for a non-trading day; this must come
    # straight back rather than going looking for candles that cannot exist.
    assert await opening_price(db_session, inst.id, day=saturday, sessions=sessions()) is None
