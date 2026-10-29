"""The pure arithmetic of applying one corporate action to one holding.

No session, no fixtures from the shared conftest -- `adjust` takes plain
Decimals and returns plain Decimals, so every test here is self-contained.

A reminder for whoever next touches this file, because it is easy to get
backwards: `factor` is `corporate_actions.price_factor` as the parser
stores it, not the ratio `r` spec §3.4 talks about. See
`paperbull.trading.corporate_actions`'s module docstring for the full
derivation; the short version is `tests/market_data/test_corporate_actions.py`
confirms `Bonus 1:1` stores `0.5` and `Bonus 2:1` stores `1/3`, so a bonus
*divides* qty by its stored factor (and *multiplies* every money figure by
it) to get the spec's intended effect.
"""

from decimal import Decimal

import pytest

from paperbull.trading.corporate_actions import adjust


def test_a_one_for_one_bonus_doubles_the_position_and_halves_its_cost() -> None:
    # price_factor 0.5 (held/(new+held) for Bonus 1:1). 100 shares at
    # 1,200 becomes 200 at 600 -- the position is worth the same.
    adjusted = adjust(qty=Decimal("100"), avg_cost=Decimal("1200.0000"), factor=Decimal("0.5"))
    assert adjusted.qty == Decimal("200.00000000")
    assert adjusted.avg_cost == Decimal("600.0000")


def test_a_ten_to_two_split_quintuples_the_position() -> None:
    # price_factor 0.2 (new/old, "From Rs 10/- To Rs 2/-"). 100 at 1,200
    # becomes 500 at 240 -- five times the shares, a fifth of the cost.
    adjusted = adjust(qty=Decimal("100"), avg_cost=Decimal("1200.0000"), factor=Decimal("0.2"))
    assert adjusted.qty == Decimal("500.00000000")
    assert adjusted.avg_cost == Decimal("240.0000")


def test_the_position_is_worth_the_same_before_and_after() -> None:
    # qty * avg_cost is invariant under adjustment, which is the property
    # that makes a split not a gain or a loss. Asserted on a factor that
    # does NOT divide evenly: a 1:3 bonus (one new share for every three
    # held) stores price_factor = held/(new+held) = 3/4 = 0.75, and
    # qty / 0.75 == qty * 4/3, a repeating decimal at holdings.qty's 8dp
    # scale even though 0.75 itself is exact.
    #
    # avg_cost's own multiplication (1200 * 0.75) happens to terminate
    # exactly, so every bit of the residual below comes from qty's
    # rounding alone. The exact product before quantization is
    # 119999.999997 against an original 120000.0000 -- a shortfall of
    # three millionths of a rupee on a ₹120,000 position. That gap is
    # irreducible at these stored scales (see the module docstring): qty
    # must round to 8dp and avg_cost to 4dp, independently, so the two
    # quantization errors do not cancel. We accept it rather than deriving
    # one field from the other to force exact equality, because that
    # would couple two columns the schema keeps independent.
    qty = Decimal("100")
    avg_cost = Decimal("1200.0000")
    adjusted = adjust(qty=qty, avg_cost=avg_cost, factor=Decimal("0.75"))
    assert adjusted.qty == Decimal("133.33333333")
    assert adjusted.avg_cost == Decimal("900.0000")

    original_value = qty * avg_cost
    adjusted_value = adjusted.qty * adjusted.avg_cost
    # The residual is bounded by (half of qty's last place) * avg_cost --
    # here at most 0.00000001 * 900 / 2 = 0.0000045 -- which is tiny
    # against the paisa (0.01 rupee), the smallest unit any price in this
    # system is ever quoted or settled at. A bug that rounds the two
    # figures inconsistently (e.g. by computing avg_cost from the
    # *unrounded* qty, or vice versa) produces an error many orders of
    # magnitude larger than this bound.
    assert abs(adjusted_value - original_value) < Decimal("0.0001")


def test_a_two_for_one_bonus_triples_the_position() -> None:
    # Bonus 2:1 (two new shares for every one held) stores price_factor =
    # held/(new+held) = 1/3 -- confirmed against
    # tests/market_data/test_corporate_actions.py::test_parse_subject. By
    # the time this factor reaches this module it has already been
    # rounded to corporate_actions.price_factor's own NUMERIC(20,10)
    # scale, so the input here is Decimal("0.3333333333"), not an
    # infinite-precision 1/3 -- this is the non-terminating-division case
    # the brief calls out as not hypothetical: it is this repo's own test
    # data.
    #
    # 300 shares divided by a factor that is *itself* a 10dp approximation
    # of 1/3 comes out to 900.00000009, not exactly 900: the ninth
    # significant figure carries the stored factor's own rounding, not a
    # choice made here.
    adjusted = adjust(
        qty=Decimal("300"), avg_cost=Decimal("100.0000"), factor=Decimal("0.3333333333")
    )
    assert adjusted.qty == Decimal("900.00000009")
    assert adjusted.avg_cost == Decimal("33.3333")


def test_the_exit_plans_stop_loss_and_target_move_with_the_same_factor() -> None:
    # Same factor, same direction as avg_cost (multiply) -- §3.4's stop-loss
    # and target both move by dividing by r, which in terms of the stored
    # column is multiplying by price_factor, exactly like avg_cost.
    adjusted = adjust(
        qty=Decimal("100"),
        avg_cost=Decimal("1200.0000"),
        factor=Decimal("0.5"),
        stop_loss=Decimal("1100.0000"),
        target=Decimal("1400.0000"),
    )
    assert adjusted.stop_loss == Decimal("550.0000")
    assert adjusted.target == Decimal("700.0000")


def test_a_holding_with_no_exit_plan_gets_no_stop_loss_or_target() -> None:
    # stop_loss and target default to None -- a holding is never required
    # to have a plan, and adjusting one that doesn't must not invent one.
    adjusted = adjust(qty=Decimal("10"), avg_cost=Decimal("100.0000"), factor=Decimal("0.5"))
    assert adjusted.stop_loss is None
    assert adjusted.target is None


def test_avg_cost_rounds_half_up_at_an_exact_tie() -> None:
    # A deliberately constructed tie: 1000.0000 * 0.2500002500 ==
    # 250.00025000 exactly, sitting precisely between 250.0002 (even last
    # digit) and 250.0003 (odd). ROUND_HALF_UP must pick 250.0003;
    # Python's ROUND_HALF_EVEN default would pick 250.0002 instead,
    # because 2 is even. This is the test that catches a quantize call
    # left on (or reverted to) the context default rounding mode -- the
    # project's three earlier money/quantity tests in this file (0.5, 0.2,
    # 0.75) never land on an exact tie, so none of them would notice that
    # mistake.
    adjusted = adjust(
        qty=Decimal("1"), avg_cost=Decimal("1000.0000"), factor=Decimal("0.2500002500")
    )
    assert adjusted.avg_cost == Decimal("250.0003")


def test_a_non_positive_factor_is_rejected() -> None:
    # price_factor is always a ratio of two positive share counts or face
    # values (parser.py) -- zero or negative never comes from a real
    # corporate action, so a caller passing one gets a clear error rather
    # than a silently nonsensical (zero, negative, or division-by-zero)
    # position.
    with pytest.raises(ValueError, match="must be positive"):
        adjust(qty=Decimal("100"), avg_cost=Decimal("100.0000"), factor=Decimal("0"))
    with pytest.raises(ValueError, match="must be positive"):
        adjust(qty=Decimal("100"), avg_cost=Decimal("100.0000"), factor=Decimal("-0.5"))
