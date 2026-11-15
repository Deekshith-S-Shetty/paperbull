"""§5.7's "same cost/slippage model" obligation, proved to the paisa.

Every fixture price below carries five decimal digits on purpose. A price
already exact at 4dp (or a turnover already exact at 2dp) would let a
rounding-scale sabotage -- 4dp quantized to 2dp, say -- pass unnoticed,
because `Decimal("x.00") == Decimal("x.0000")`. `test_pricing.py` and
`test_charges.py` cover the engine functions this module calls through to;
these tests cover the composition -- the quantization order and the
`dp_applies` derivation -- that is this module's own.
"""

from decimal import ROUND_HALF_UP, Decimal

import pytest

from paperbull.research.costs import slipped_price, trade_cost
from paperbull.trading.charges import ChargeRates, charge_breakdown
from paperbull.trading.enums import OrderSide
from paperbull.trading.pricing import align_to_tick

# The seeded, verified rates -- copied from tests/trading/test_charges.py's
# own RATES rather than imported, matching that file's convention of each
# test module owning its fixture data.
RATES = ChargeRates.from_json(
    {
        "brokerage_pct": "0",
        "brokerage_flat": "0",
        "stt_pct": "0.001",
        "exchange_txn_pct": "0.0000297",
        "ipft_pct": "0.000001",
        "sebi_pct": "0.000001",
        "stamp_duty_pct": "0.00015",
        "gst_pct": "0.18",
        "dp_charge": "15.34",
    }
)

_PRICE = Decimal("0.0001")
_PAISE = Decimal("0.01")

# A price with five decimal digits and a prime quantity: the 4dp
# pre-quantization step actually moves the turnover's last paisa on this
# fixture (34854.99 vs. a naive 34855.00), and the resulting totals are not
# round numbers of paise (41.38, 51.49) -- see the module docstring above.
PRICE = Decimal("2050.29384")
QTY = Decimal("17")


def test_the_backtest_cost_equals_the_engine_cost_to_the_paisa() -> None:
    """Not 'close to' -- equal. §5.4 compares backtest CAGR against the live
    record, and a cost model that disagrees makes that comparison meaningless.

    `engine` is computed by hand-reproducing the engine's own sequence
    (`fills.py:143-149`) rather than by calling `trade_cost` a second time,
    so this test cannot pass merely because both sides share a bug.
    """
    quantized_price = PRICE.quantize(_PRICE, rounding=ROUND_HALF_UP)
    turnover = (QTY * quantized_price).quantize(_PAISE, rounding=ROUND_HALF_UP)
    engine = charge_breakdown(side=OrderSide.BUY, turnover=turnover, rates=RATES, dp_applies=False)
    assert engine.total == Decimal("41.38")  # pinned: not a round number of paise
    assert trade_cost(side=OrderSide.BUY, price=PRICE, qty=QTY, rates=RATES) == engine.total


def test_dropping_the_four_decimal_price_quantization_changes_the_total() -> None:
    """The quantization order is load-bearing, not cosmetic: multiplying the
    raw 5dp price by `qty` and quantizing only once (skipping the engine's
    4dp pre-quantization) rounds the turnover up a paisa -- 34855.00 instead
    of 34854.99 -- which rounds STT up a paisa in turn and moves the total
    from 41.38 to 41.39. A `trade_cost` that dropped the 4dp step would
    return the wrong one of these two numbers, not merely an imprecise one.
    """
    correct = trade_cost(side=OrderSide.BUY, price=PRICE, qty=QTY, rates=RATES)
    assert correct == Decimal("41.38")

    naive_turnover = (QTY * PRICE).quantize(_PAISE, rounding=ROUND_HALF_UP)
    assert naive_turnover == Decimal("34855.00")
    naive_total = charge_breakdown(
        side=OrderSide.BUY, turnover=naive_turnover, rates=RATES, dp_applies=False
    ).total
    assert naive_total == Decimal("41.39")
    assert correct != naive_total


def test_a_sell_always_incurs_the_depository_charge_on_a_daily_bar() -> None:
    """`dp_charge_applies` (fills.py) is a database query a backtest cannot
    make; this module's ruling is that on daily bars `dp_applies = (side ==
    SELL)` is exactly equivalent to it, because a daily backtest places at
    most one sell per instrument per day. 51.49 (not 36.15, the no-DP figure)
    is only reachable if that charge is actually included.
    """
    assert trade_cost(side=OrderSide.SELL, price=PRICE, qty=QTY, rates=RATES) == Decimal("51.49")


def test_buy_and_sell_differ_by_stamp_duty_and_depository_not_by_stt() -> None:
    """The brief: 'a sell's STT differs from a buy's (if the rate table says
    so -- check, do not assume).' Checked below (not assumed): in this rate
    table it does not. The ₹10.11 gap between these two totals is exactly
    stamp duty (buy-only, ₹5.23) plus the depository charge (sell-only,
    ₹15.34); STT itself is identical on both sides -- pinned directly in
    `test_stt_is_not_side_dependent_in_this_rate_model` below.
    """
    buy = trade_cost(side=OrderSide.BUY, price=PRICE, qty=QTY, rates=RATES)
    sell = trade_cost(side=OrderSide.SELL, price=PRICE, qty=QTY, rates=RATES)
    assert buy == Decimal("41.38")
    assert sell == Decimal("51.49")
    assert sell - buy == Decimal("10.11")


def test_stt_is_not_side_dependent_in_this_rate_model() -> None:
    """Direct evidence for the 'check, do not assume' instruction: calling
    the engine's own `charge_breakdown` at the same turnover for both sides
    shows `stt` has no `is_buy` branch at all -- only `stamp_duty` (buy-only)
    and `dp` (sell-only) vary by side in this rate table.
    """
    turnover = Decimal("34854.99")
    buy = charge_breakdown(side=OrderSide.BUY, turnover=turnover, rates=RATES, dp_applies=False)
    sell = charge_breakdown(side=OrderSide.SELL, turnover=turnover, rates=RATES, dp_applies=False)
    assert buy.stt == sell.stt == Decimal("34.85")


def test_a_zero_quantity_trade_costs_nothing_not_a_minimum_brokerage() -> None:
    """A flat-brokerage broker (₹20/order) would otherwise still charge that
    flat fee -- and, on a sell, the depository charge too -- for a trade
    that moved no shares. `FLAT_RATES`'s nonzero flat fee makes this a real
    guard, not a coincidence of the seeded rates' brokerage_flat happening to
    be zero already.
    """
    flat_rates = ChargeRates.from_json({**RATES.to_json(), "brokerage_flat": "20"})
    assert trade_cost(side=OrderSide.BUY, price=PRICE, qty=Decimal("0"), rates=flat_rates) == (
        Decimal("0.00")
    )
    assert trade_cost(side=OrderSide.SELL, price=PRICE, qty=Decimal("0"), rates=flat_rates) == (
        Decimal("0.00")
    )


def test_an_unknown_side_is_refused() -> None:
    with pytest.raises(ValueError, match="side"):
        trade_cost(side="short", price=PRICE, qty=QTY, rates=RATES)


def test_slippage_pushes_the_price_against_the_trader_on_both_sides() -> None:
    """The engine's own `apply_slippage` contract (test_pricing.py), proved
    again at this module's own boundary: a buy executes above the
    reference, a sell below it, by the same fraction.
    """
    adtv = Decimal("20000000")
    tick = Decimal("0.05")
    buy = slipped_price(side=OrderSide.BUY, reference=PRICE, qty=QTY, adtv=adtv, tick=tick)
    sell = slipped_price(side=OrderSide.SELL, reference=PRICE, qty=QTY, adtv=adtv, tick=tick)
    assert buy == Decimal("2051.70")
    assert sell == Decimal("2048.90")
    assert buy > PRICE > sell


def test_a_larger_order_against_the_same_adtv_slips_more() -> None:
    """The fraction comes from `slippage_fraction(order_value, adtv)` --
    §4.2's formula -- not a constant invented for the backtest. A bigger
    order against the same average daily traded value slips more, which a
    fixed fraction could never show.
    """
    adtv = Decimal("20000000")
    tick = Decimal("0.05")
    small = slipped_price(
        side=OrderSide.BUY, reference=PRICE, qty=Decimal("1"), adtv=adtv, tick=tick
    )
    large = slipped_price(
        side=OrderSide.BUY, reference=PRICE, qty=Decimal("100000"), adtv=adtv, tick=tick
    )
    assert small < large


def test_an_unknown_adtv_still_slips_at_the_base_rate_not_zero() -> None:
    """§4.2's base rate (0.05%) applies even with no average-volume estimate
    -- an unknown ADTV must not silently become zero slippage."""
    tick = Decimal("0.05")
    buy = slipped_price(side=OrderSide.BUY, reference=PRICE, qty=QTY, adtv=None, tick=tick)

    # **`> PRICE` alone does not test this, and that is why it is not the
    # assertion.** `PRICE` is deliberately off-tick (2050.29384), so
    # `align_to_tick` rounds it up to 2050.30 for a buy *regardless of
    # slippage* -- which already satisfies `> PRICE`. Dropping slippage
    # entirely therefore passed that weaker form. Review caught it.
    #
    # Asserting the exact value is what makes the base rate load-bearing:
    # 0.05% of 2050.29384 is ~1.03, twenty tick-widths, so the slipped and
    # merely-aligned prices are far apart (2051.35 vs 2050.30) and no
    # rounding can reconcile them.
    assert buy == Decimal("2051.35")
    assert buy != align_to_tick(PRICE, tick, direction="up"), (
        "slippage was dropped and tick alignment alone satisfied the old assertion"
    )
