from datetime import UTC, datetime
from decimal import Decimal

import pytest

from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.sessions import AssetClass
from paperbull.trading.enums import OrderSide, OrderType, Validity
from paperbull.trading.errors import OrderRejected
from paperbull.trading.validation import OrderContext, OrderRequest, cash_required, validate

NOW = datetime(2026, 9, 28, 5, 0, tzinfo=UTC)


def instrument(**overrides: object) -> Instrument:
    defaults: dict[str, object] = dict(
        id=1,
        isin="INE002A01018",
        symbol="RELIANCE",
        name="Reliance Industries Ltd",
        series="EQ",
        symbol_as_of=NOW.date(),
        created_at=NOW,
        updated_at=NOW,
        tick_size_paise=5,
        asset_class="nse_equity",
        is_suspended=False,
        surveillance=None,
    )
    return Instrument(**{**defaults, **overrides})


def context(**overrides: object) -> OrderContext:
    defaults: dict[str, object] = dict(
        instrument=instrument(),
        market_open=True,
        holding_qty=Decimal("0"),
        available_cash=Decimal("1000000.00"),
        estimated_price=Decimal("1250.00"),
        estimated_charges=Decimal("148.43"),
        adv_20d=1_000_000,
    )
    return OrderContext(**{**defaults, **overrides})


def buy(**overrides: object) -> OrderRequest:
    defaults: dict[str, object] = dict(
        instrument_id=1,
        side=OrderSide.BUY,
        type=OrderType.MARKET,
        qty=Decimal("100"),
        limit_price=None,
        validity=Validity.DAY,
    )
    return OrderRequest(**{**defaults, **overrides})


def test_a_clean_market_buy_has_no_warnings() -> None:
    assert validate(buy(), context()) == []


def test_cash_required_includes_the_buffer_and_charges() -> None:
    # 100 x 1250 x 1.005 + 148.43
    assert cash_required(Decimal("100"), Decimal("1250.00"), Decimal("148.43")) == Decimal(
        "125773.43"
    )


def test_a_buy_beyond_available_cash_is_rejected() -> None:
    with pytest.raises(OrderRejected, match="cash"):
        validate(buy(qty=Decimal("1000")), context(available_cash=Decimal("100000.00")))


def test_fractional_quantity_is_rejected_for_equities() -> None:
    with pytest.raises(OrderRejected, match="whole"):
        validate(buy(qty=Decimal("0.5")), context())


def test_zero_or_negative_quantity_is_rejected() -> None:
    for qty in (Decimal("0"), Decimal("-5")):
        with pytest.raises(OrderRejected):
            validate(buy(qty=qty), context())


def test_an_unknown_asset_class_is_rejected_rather_than_assumed_equity() -> None:
    with pytest.raises(OrderRejected, match="cannot trade"):
        validate(buy(), context(instrument=instrument(asset_class="crypto")))


def test_a_suspended_instrument_is_rejected() -> None:
    with pytest.raises(OrderRejected, match="suspended"):
        validate(buy(), context(instrument=instrument(is_suspended=True)))


def test_an_order_on_an_index_is_refused() -> None:
    # An index has no real ISIN and no meaningful series -- "NO-ISIN-IDX"
    # and "IDX" are honest placeholders, not real identifiers: the hyphens
    # alone make the ISIN unable to collide with a real one (a real ISIN is
    # only ever letters and digits), and "IDX" is not an NSE series code.
    index = instrument(
        symbol="NIFTY 50",
        isin="NO-ISIN-IDX",
        series="IDX",
        asset_class=AssetClass.NSE_INDEX,
    )
    with pytest.raises(OrderRejected, match="cannot be traded"):
        validate(buy(), context(instrument=index))


def test_an_order_on_a_superseded_listing_is_refused_on_either_side() -> None:
    """ISIN-successions S-E: the listing's company now trades under another
    ISIN. Refused before every check but the index rule -- here a sell of
    more than is held, which would otherwise be the reported problem."""
    ctx = context(successor_isin="INE002A01034")
    expected = "RELIANCE now trades under ISIN INE002A01034; trade the current listing."
    for request in (buy(), buy(side=OrderSide.SELL, qty=Decimal("5"))):
        with pytest.raises(OrderRejected) as refused:
            validate(request, ctx)
        assert str(refused.value) == expected


def test_a_live_listing_carries_no_successor_and_is_not_refused() -> None:
    assert validate(buy(), context(successor_isin=None)) == []


def test_selling_more_than_held_is_rejected() -> None:
    sell = buy(side=OrderSide.SELL, qty=Decimal("10"))
    with pytest.raises(OrderRejected, match="hold"):
        validate(sell, context(holding_qty=Decimal("5")))


def test_selling_exactly_the_holding_is_allowed() -> None:
    sell = buy(side=OrderSide.SELL, qty=Decimal("5"))
    assert validate(sell, context(holding_qty=Decimal("5"))) == []


def test_a_sell_whose_charges_exceed_its_proceeds_is_rejected_without_cash_to_cover_it() -> None:
    # One penny share at Rs 2.00 raises Rs 2.00; the flat Rs 15.34 DP charge
    # alone dwarfs that, and there is no other cash to make up the gap.
    sell = buy(side=OrderSide.SELL, qty=Decimal("1"))
    ctx = context(
        holding_qty=Decimal("1"),
        available_cash=Decimal("0.00"),
        estimated_price=Decimal("2.00"),
        estimated_charges=Decimal("15.34"),
    )
    with pytest.raises(OrderRejected, match="charges"):
        validate(sell, ctx)


def test_a_sell_whose_charges_exceed_proceeds_is_allowed_when_cash_covers_the_gap() -> None:
    sell = buy(side=OrderSide.SELL, qty=Decimal("1"))
    ctx = context(
        holding_qty=Decimal("1"),
        available_cash=Decimal("20.00"),
        estimated_price=Decimal("2.00"),
        estimated_charges=Decimal("15.34"),
    )
    assert validate(sell, ctx) == []


def test_a_sell_exactly_covering_its_own_charges_shortfall_is_allowed() -> None:
    # available_cash + proceeds == estimated_charges exactly: the check is
    # strictly "<", so this boundary is accepted, not rejected.
    sell = buy(side=OrderSide.SELL, qty=Decimal("1"))
    ctx = context(
        holding_qty=Decimal("1"),
        available_cash=Decimal("13.34"),
        estimated_price=Decimal("2.00"),
        estimated_charges=Decimal("15.34"),
    )
    assert validate(sell, ctx) == []


def test_a_limit_price_off_tick_is_rejected() -> None:
    order = buy(type=OrderType.LIMIT, limit_price=Decimal("1250.03"))
    with pytest.raises(OrderRejected, match="tick"):
        validate(order, context())


def test_a_limit_price_on_tick_is_accepted() -> None:
    order = buy(type=OrderType.LIMIT, limit_price=Decimal("1250.05"))
    assert validate(order, context()) == []


def test_an_unknown_tick_size_skips_the_alignment_check() -> None:
    order = buy(type=OrderType.LIMIT, limit_price=Decimal("1250.03"))
    assert validate(order, context(instrument=instrument(tick_size_paise=None))) == []


def test_mismatched_type_and_limit_price_are_rejected() -> None:
    with pytest.raises(OrderRejected, match="limit price"):
        validate(buy(type=OrderType.MARKET, limit_price=Decimal("1250.00")), context())
    with pytest.raises(OrderRejected, match="limit price"):
        validate(buy(type=OrderType.LIMIT, limit_price=None), context())


def test_an_unknown_validity_is_rejected() -> None:
    with pytest.raises(OrderRejected, match="validity"):
        validate(buy(validity="IOC"), context())


def test_surveillance_and_t2t_warn_but_do_not_block() -> None:
    warnings = validate(
        buy(), context(instrument=instrument(series="BE", surveillance="ASM Stage I"))
    )
    assert any("trade-to-trade" in w.lower() for w in warnings)
    assert any("ASM Stage I" in w for w in warnings)


def test_a_large_order_warns() -> None:
    warnings = validate(buy(qty=Decimal("200000")), context(available_cash=Decimal("999999999.00")))
    assert any("average daily volume" in w for w in warnings)


def test_a_closed_market_warns_that_the_order_stays_pending() -> None:
    warnings = validate(buy(), context(market_open=False))
    assert any("pending" in w.lower() for w in warnings)
