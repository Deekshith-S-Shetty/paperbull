from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from paperbull.market_data.live.store import Quote, TickStore
from paperbull.platform.clock import FakeClock
from paperbull.trading.enums import DataQuality, OrderSide
from paperbull.trading.pricing import (
    align_to_tick,
    apply_slippage,
    is_large_order,
    reference_quote,
    slippage_fraction,
)

NOW = datetime(2026, 9, 28, 5, 0, tzinfo=UTC)
TICK = Decimal("0.05")


def test_slippage_is_base_plus_impact_capped_at_three_percent() -> None:
    # Base only when the order is a rounding error against daily turnover.
    assert slippage_fraction(Decimal("10000"), Decimal("1000000000")) == pytest.approx(
        Decimal("0.000500"), abs=Decimal("0.000001")
    )
    # 1% of ADTV -> 0.05% + 10% x 0.01 = 0.15%
    assert slippage_fraction(Decimal("10000000"), Decimal("1000000000")) == Decimal("0.0015")
    # A monstrous order is capped, not unbounded.
    assert slippage_fraction(Decimal("10000000000"), Decimal("1000000000")) == Decimal("0.03")


def test_unknown_or_zero_adtv_falls_back_to_the_base_rate() -> None:
    assert slippage_fraction(Decimal("10000"), None) == Decimal("0.0005")
    assert slippage_fraction(Decimal("10000"), Decimal("0")) == Decimal("0.0005")


def test_alignment_rounds_away_from_the_trader() -> None:
    assert align_to_tick(Decimal("1250.031"), TICK, direction="up") == Decimal("1250.05")
    assert align_to_tick(Decimal("1250.031"), TICK, direction="down") == Decimal("1250.00")
    # Already on a tick: unchanged in both directions.
    assert align_to_tick(Decimal("1250.05"), TICK, direction="up") == Decimal("1250.05")
    assert align_to_tick(Decimal("1250.05"), TICK, direction="down") == Decimal("1250.05")
    # No known tick: paise.
    assert align_to_tick(Decimal("1250.0349"), None, direction="up") == Decimal("1250.04")


def test_a_buy_pays_up_and_a_sell_receives_down() -> None:
    buy = apply_slippage(
        side=OrderSide.BUY, reference=Decimal("1250.00"), fraction=Decimal("0.001"), tick=TICK
    )
    sell = apply_slippage(
        side=OrderSide.SELL, reference=Decimal("1250.00"), fraction=Decimal("0.001"), tick=TICK
    )
    # 1250 x 1.001 = 1251.25, already a multiple of 5 paise, so alignment is a no-op.
    assert buy == Decimal("1251.25")
    assert sell == Decimal("1248.75")  # 1250 x 0.999, also already on a tick
    assert buy > Decimal("1250.00") > sell


def test_align_to_tick_refuses_an_unknown_direction() -> None:
    # Not "defaults to down": a direction this function does not understand is a
    # programming error, and rounding a price the wrong way is invisible in the
    # output. M2b's trigger paths are new callers passing a direction through.
    with pytest.raises(ValueError, match="direction"):
        align_to_tick(Decimal("100.07"), Decimal("0.05"), direction="downwards")


def test_apply_slippage_refuses_an_unknown_side() -> None:
    with pytest.raises(ValueError, match="side"):
        apply_slippage(
            side="short", reference=Decimal("100.00"), fraction=Decimal("0.001"), tick=TICK
        )


def test_a_limit_order_has_no_slippage() -> None:
    assert apply_slippage(
        side=OrderSide.BUY, reference=Decimal("1250.00"), fraction=Decimal(0), tick=TICK
    ) == Decimal("1250.00")


def test_large_order_warning_threshold() -> None:
    assert is_large_order(Decimal("100000"), 1_000_000) is False  # exactly 10% is not "over"
    assert is_large_order(Decimal("100001"), 1_000_000) is True
    assert is_large_order(Decimal("100000"), None) is False  # unknown volume never warns


async def test_reference_quote_prefers_a_live_tick(db_session, redis_client) -> None:
    from .test_schema import make_instrument

    clock = FakeClock(NOW)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await store.publish(
        [
            Quote(
                instrument_id=inst.id,
                last_price=Decimal("1262.50"),
                close_price=Decimal("1250.00"),
                volume=None,
                ts=NOW,
                source="upstox_ws",
                mode="live",
            )
        ]
    )
    quote = await reference_quote(db_session, store, inst.id, as_of=date(2026, 9, 28))
    assert quote is not None
    assert quote.price == Decimal("1262.50")
    assert quote.data_quality == DataQuality.LIVE
    assert quote.source == "upstox_ws"


async def test_reference_quote_marks_a_delayed_tick_delayed(db_session, redis_client) -> None:
    from .test_schema import make_instrument

    clock = FakeClock(NOW)
    inst = await make_instrument(db_session, symbol="INFY", isin="INE009A01021")
    store = TickStore(redis_client, clock)
    await store.publish(
        [
            Quote(
                instrument_id=inst.id,
                last_price=Decimal("1037.70"),
                close_price=None,
                volume=None,
                ts=NOW,
                source="yfinance",
                mode="delayed",
            )
        ]
    )
    quote = await reference_quote(db_session, store, inst.id, as_of=date(2026, 9, 28))
    assert quote is not None and quote.data_quality == DataQuality.DELAYED


async def test_reference_quote_falls_back_to_the_last_close(db_session, redis_client) -> None:
    from .test_schema import make_instrument

    inst = await make_instrument(db_session, symbol="TCS", isin="INE467B01029")
    # A candle but no tick.
    from paperbull.market_data.candles.models import CandleDaily

    db_session.add(
        CandleDaily(
            instrument_id=inst.id,
            trade_date=date(2026, 9, 25),
            open=Decimal("3000"),
            high=Decimal("3050"),
            low=Decimal("2990"),
            close=Decimal("3020"),
            prev_close=Decimal("3000"),
            volume=1000,
            turnover=Decimal("3020000"),
            source="nse_bhavcopy",
        )
    )
    await db_session.flush()

    store = TickStore(redis_client, FakeClock(NOW))
    quote = await reference_quote(db_session, store, inst.id, as_of=date(2026, 9, 28))
    assert quote is not None
    assert quote.price == Decimal("3020.0000")
    assert quote.data_quality == DataQuality.DELAYED
    assert quote.source == "eod_close"


async def test_reference_quote_is_none_when_there_is_no_price_at_all(
    db_session, redis_client
) -> None:
    from .test_schema import make_instrument

    inst = await make_instrument(db_session, symbol="GHOST", isin="INE777Z01011")
    store = TickStore(redis_client, FakeClock(NOW))
    assert await reference_quote(db_session, store, inst.id, as_of=date(2026, 9, 28)) is None
