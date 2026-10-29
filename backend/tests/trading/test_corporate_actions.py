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


def test_the_position_is_worth_exactly_the_same_when_both_sides_terminate() -> None:
    # qty * avg_cost is invariant under adjustment, which is the property
    # that makes a split not a gain or a loss. price_factor 0.2 (new/old,
    # "From Rs 10/- To Rs 2/-") divides 250 shares and multiplies 480.0000
    # exactly on both sides (250 / 0.2 == 1250 exactly; 480.0000 * 0.2 ==
    # 96.0000 exactly), so this is a genuine zero-error case, not merely a
    # small one -- unlike the factor used below (1/3), where *neither*
    # side terminates.
    #
    # Kept distinct from that worst case because an implementation that
    # rounds the two fields *inconsistently* (e.g. derives avg_cost from
    # qty's unrounded exact value, or vice versa, rather than quantizing
    # each independently to its own stored scale) would still fail this
    # exact equality even though neither side has a repeating decimal of
    # its own to blame here.
    qty = Decimal("250")
    avg_cost = Decimal("480.0000")
    adjusted = adjust(qty=qty, avg_cost=avg_cost, factor=Decimal("0.2"))
    assert adjusted.qty == Decimal("1250.00000000")
    assert adjusted.avg_cost == Decimal("96.0000")
    assert adjusted.qty * adjusted.avg_cost == qty * avg_cost


def test_the_position_is_worth_the_same_within_the_scale_limit_on_the_worst_case() -> None:
    # Bonus 2:1 (price_factor = 1/3, stored and so supplied here as
    # Decimal("0.3333333333")) is this module's genuine worst case for the
    # invariant above, not factor=0.75: avg_cost's own multiplication does
    # NOT terminate here either (100.0000 * 0.3333333333 = 33.33333333,
    # itself rounded to 33.3333), so qty and avg_cost both carry
    # independent rounding error and the two do not cancel.
    #
    # The deviation from the original basis is bounded by
    # `adjusted.qty * Decimal("0.00005")` -- half of avg_cost's own 0.0001
    # quantum, carried across every share of the adjusted position (qty's
    # own rounding contributes a second term bounded by
    # `avg_cost * Decimal("0.000000005")`, many orders of magnitude
    # smaller for any realistic price, so it is not what the bound below
    # is built from). This is a scale limit of the schema -- avg_cost's
    # 4dp binding against qty's 8dp -- not a bug: checking the two
    # neighbouring quantizations of avg_cost confirms 33.3333 is already
    # the closest representable value (33.3332 is off by 12 paise on this
    # position's own share count, 33.3334 by 6, 33.3333 by 3), so no
    # rounding placement at these scales does better. See the module
    # docstring for the measured sweep that confirms this bound as a true
    # upper bound, not just for this one fixture.
    qty = Decimal("300")
    avg_cost = Decimal("100.0000")
    adjusted = adjust(qty=qty, avg_cost=avg_cost, factor=Decimal("0.3333333333"))
    assert adjusted.qty == Decimal("900.00000009")
    assert adjusted.avg_cost == Decimal("33.3333")

    original_value = qty * avg_cost
    adjusted_value = adjusted.qty * adjusted.avg_cost
    bound = adjusted.qty * Decimal("0.00005")
    assert abs(adjusted_value - original_value) <= bound
    # Not vacuous: the measured deviation here is ~0.03 (three paise),
    # observable at `invested`'s own 4dp scale -- "sub-paisa" would be
    # wrong. The bound contains it with room to spare, which is expected
    # (it does not account for the small, usually-offsetting qty-side
    # term), not a sign the bound is loose enough to hide a real bug.
    assert abs(adjusted_value - original_value) > Decimal("0.01")


@pytest.mark.parametrize(
    ("label", "factor"),
    [
        # 11 ordinary bonus/split ratios -- price_factor as parser.py's
        # formula would actually produce and NUMERIC(20,10) would actually
        # store it (bonus ratios are rounded to 10dp; split ratios already
        # terminate). One representative (qty, avg_cost) pair per ratio is
        # enough to pin the bound as a regression guard; the broader claim
        # (it holds generally, not just for these 11 pairs) is backed by
        # the 20,000-sample sweep described in the module docstring, which
        # is a verification exercise rather than a committed test because
        # it is a derived mathematical bound, not a figure specific to any
        # one input.
        ("Bonus 1:1", Decimal("0.5")),
        ("Bonus 1:2", Decimal("0.6666666667")),
        ("Bonus 1:3", Decimal("0.75")),
        ("Bonus 1:5", Decimal("0.8333333333")),
        ("Bonus 2:1", Decimal("0.3333333333")),
        ("Bonus 3:1", Decimal("0.25")),
        ("Bonus 5:1", Decimal("0.1666666667")),
        ("Split 10->5", Decimal("0.5")),
        ("Split 10->2", Decimal("0.2")),
        ("Split 10->1", Decimal("0.1")),
        ("Consolidation 1->10", Decimal("10")),
    ],
)
def test_the_drift_bound_holds_across_ordinary_bonus_and_split_ratios(
    label: str, factor: Decimal
) -> None:
    qty = Decimal("123457")
    avg_cost = Decimal("873.4600")
    adjusted = adjust(qty=qty, avg_cost=avg_cost, factor=factor)
    drift = abs(adjusted.qty * adjusted.avg_cost - qty * avg_cost)
    assert drift <= adjusted.qty * Decimal("0.00005"), label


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
