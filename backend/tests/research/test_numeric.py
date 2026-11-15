from decimal import Decimal

import pytest

from paperbull.research.numeric import MONEY_SCALE, PRICE_SCALE, QTY_SCALE, from_float, to_float


def test_a_price_survives_the_round_trip_at_its_own_scale() -> None:
    # 4dp is candles_daily's OHLC scale. A price that round-trips is the
    # minimum bar for handing prices to vectorbt at all.
    price = Decimal("1250.6500")
    assert from_float(to_float(price), PRICE_SCALE) == price


def test_the_round_trip_is_not_claimed_to_be_exact_in_general() -> None:
    # 0.1 is not representable in binary. This asserts the *documented*
    # behaviour -- quantized back to scale, not bit-identical -- so nobody
    # later "fixes" the helper into something that silently loses paise.
    assert from_float(to_float(Decimal("0.1")), PRICE_SCALE) == Decimal("0.1000")


def test_from_float_rounds_half_up_not_bankers() -> None:
    # Python's default is ROUND_HALF_EVEN. This project's rule is HALF_UP
    # everywhere, and a backtester that disagreed with the engine on a tie
    # would produce figures that cannot be compared with paper trading.
    assert from_float(0.00005, Decimal("0.0001")) == Decimal("0.0001")


def test_to_float_refuses_a_non_decimal() -> None:
    # The whole point of this module is that conversions are deliberate.
    # Accepting a float input would make it a no-op people call by accident.
    with pytest.raises(TypeError):
        to_float(1250.65)  # type: ignore[arg-type]


def test_price_scale_keeps_the_fourth_decimal_place() -> None:
    # candles_daily is NUMERIC(14,4). The two round-trip tests above both use
    # fixture prices (1250.6500, 0.1000) that happen to be exactly
    # representable at 2dp too, so they would pass even with PRICE_SCALE
    # quantizing away the third and fourth decimal places -- a sabotage that
    # would fire silently. This fixture has real information past 2dp, so a
    # PRICE_SCALE of 0.01 instead of 0.0001 loses it and fails here.
    price = Decimal("1250.6549")
    assert from_float(to_float(price), PRICE_SCALE) == price


def test_money_scale_round_trips_at_its_own_scale() -> None:
    # cash_ledger.amount is NUMERIC(18,2). Only PRICE_SCALE was exercised
    # above; MONEY_SCALE is a different constant with its own column and
    # needs its own round-trip proof, not a free ride off PRICE_SCALE's.
    amount = Decimal("1234567.89")
    assert from_float(to_float(amount), MONEY_SCALE) == amount


def test_qty_scale_round_trips_at_realistic_trading_magnitudes() -> None:
    # holdings.qty is NUMERIC(18,8). Realistic position sizes -- up to a few
    # crore shares -- sit well inside float64's ~15-17 significant decimal
    # digits, so the round trip holds here even though (see the next test)
    # it does not hold at the column's own theoretical maximum.
    qty = Decimal("10000000.12345678")
    assert from_float(to_float(qty), QTY_SCALE) == qty


@pytest.mark.parametrize(
    ("scale", "column_max"),
    [
        (MONEY_SCALE, Decimal("9999999999999999.99")),  # NUMERIC(18,2)
        (QTY_SCALE, Decimal("9999999999.99999999")),  # NUMERIC(18,8)
    ],
    ids=["money", "qty"],
)
def test_the_column_maximum_round_trip_breaks_for_the_eighteen_digit_scales(
    scale: Decimal, column_max: Decimal
) -> None:
    # `cash_ledger.amount` is NUMERIC(18,2) and `holdings.qty` NUMERIC(18,8) --
    # 18 significant digits either way, against float64's ~15-17 -- so each
    # round-trips wrong at its own maximum.
    #
    # **`PRICE_SCALE` is deliberately NOT in this list, and an earlier version
    # of this test had it.** That version asserted the break at
    # `99999999999999.9999`, an 18-digit value `candles_daily`'s OHLC columns
    # cannot store: they are NUMERIC(14,4), not (18,4) as the plan and this
    # module's own comment both claimed. So the parametrized case passed while
    # pinning a limitation that does not exist at a price that cannot occur.
    # The real price maximum is exact -- see the test below, which is the
    # honest version of the same check.
    assert from_float(to_float(column_max), scale) != column_max


def test_a_price_at_its_real_column_maximum_is_exact() -> None:
    # The counterpart to the two breaking scales above, and the reason this
    # file no longer claims a universal ceiling: `candles_daily` OHLC is
    # NUMERIC(14,4) (`alembic/versions/0007_candles_daily.py:27`), so its
    # maximum carries 14 significant digits -- inside float64's ~15-17 -- and
    # round-trips exactly. Asserted rather than left implicit, because the
    # module docstring now states it as a positive fact.
    price_max = Decimal("9999999999.9999")
    assert from_float(to_float(price_max), PRICE_SCALE) == price_max
