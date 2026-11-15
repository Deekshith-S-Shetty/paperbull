"""§5.7's `Strategy` contract: a types-only module, so these are types-only
tests.

There is no mutation battery here and there should not be one: nothing in
`strategy.py` has behaviour to sabotage -- `TargetPosition.__post_init__` is
the one line of logic in the whole file, and it is exercised directly below
rather than mutated, because there is nothing a mutation would catch that a
direct assertion does not already catch more plainly.

The one guarantee a plain pytest run cannot see for itself is whether
`mypy --strict` actually enforces `Strategy`'s shape. That was verified
separately with a throwaway probe file run through `uv run mypy --strict`
and deleted immediately after -- see the task report for both the
conforming and the deliberately non-conforming probe and mypy's exact
output for each.

**The enforced copy of that check is in `src`:
`entrants/nifty50_bh.py`'s `NIFTY50_BH: Strategy = Nifty50BuyAndHold()`**
(line 101 today; cited by symbol because this count has drifted before).
That assignment is annotated the same way and is read by the project's
actual gate, bare `uv run mypy`. Measured by review: drifting the committed
Protocol's
`async def select(self, as_of: date, ...)` to `as_of: int` produces two
errors in `src` -- at that assignment and at `backtest.py`'s `select` call
-- so Protocol drift already fails the gate today, without `tests/` being
type-checked at all.

`_ConformingStrategy` below and its `Strategy`-annotated assignment are a
**redundant second witness**, and the gate does not run over them: they are
harmless at runtime (a `Protocol` that is not `@runtime_checkable` enforces
nothing when merely assigned) and they fire only for someone who points
`mypy --strict` at `tests/` by hand. They are kept because they state the
contract where a reader of this file will see it, not because they enforce
it. An earlier version of this paragraph called the assignment "a live
tripwire", which in this project reads as gate-enforced; the enforcement is
real, but it lives in `src`.

(`mypy --strict tests/research` is clean as of the M3a fix wave. That is
cleanup, not a gate: adding one package's tests to the gate would set a
per-package precedent for a project-wide decision, and -- the guarantee
being already held in `src` -- would buy nothing the gate does not already
buy. If `tests/` is ever type-checked it should be one decision, with its
own plan, absorbing ~950 pre-existing tests at once.)
"""

from dataclasses import FrozenInstanceError
from datetime import date
from decimal import Decimal

import pytest

from paperbull.research.strategy import (
    Horizon,
    RebalanceSchedule,
    Strategy,
    TargetPosition,
)


def test_horizon_has_exactly_the_spec_s_three_members() -> None:
    """§5.7: swing | positional | long_term. §5.1's table confirms the same
    three names against their time barriers."""
    assert {member.value for member in Horizon} == {"swing", "positional", "long_term"}


def test_rebalance_schedule_has_the_spec_s_four_plus_ruling_7_s_quarterly() -> None:
    """§5.7's comment names four; the entrant table's `lowvol50` needs a
    fifth. See the module docstring's Ruling 7 for why `quarterly` is here
    despite the comment, and don't delete it back down to four."""
    assert {member.value for member in RebalanceSchedule} == {
        "daily",
        "weekly",
        "monthly",
        "quarterly",
        "semiannual",
    }


def test_rebalance_schedule_has_no_hyphenated_semi_annual() -> None:
    """The spec writes 'semi-annual' in prose and `semiannual` in the enum
    comment. Only the identifier-safe spelling is a member."""
    assert "semi-annual" not in {member.value for member in RebalanceSchedule}
    assert "semi_annual" not in {member.value for member in RebalanceSchedule}


class TestTargetPositionWeight:
    """§5.6 uses 10% equal-weight normally, 5% in risk-off -- i.e. `weight`
    is always a small, positive `Decimal`, never zero and never leverage."""

    def test_a_weight_of_one_tenth_is_accepted(self) -> None:
        position = TargetPosition(instrument_id=1, weight=Decimal("0.1"))
        assert position.weight == Decimal("0.1")

    def test_a_weight_of_exactly_one_is_accepted(self) -> None:
        """The upper bound is inclusive: `(0, 1]`, not `(0, 1)`."""
        position = TargetPosition(instrument_id=1, weight=Decimal("1"))
        assert position.weight == Decimal("1")

    def test_a_weight_of_zero_is_a_position_that_is_not_a_position(self) -> None:
        with pytest.raises(ValueError, match=r"\(0, 1\]"):
            TargetPosition(instrument_id=1, weight=Decimal("0"))

    def test_a_negative_weight_is_refused(self) -> None:
        with pytest.raises(ValueError, match=r"\(0, 1\]"):
            TargetPosition(instrument_id=1, weight=Decimal("-0.1"))

    def test_a_weight_above_one_is_leverage_this_product_does_not_have(self) -> None:
        with pytest.raises(ValueError, match=r"\(0, 1\]"):
            TargetPosition(instrument_id=1, weight=Decimal("1.0001"))

    def test_a_float_weight_is_refused_even_at_a_legal_magnitude(self) -> None:
        """`weight` is a `Decimal` and stays one -- a `float` that happens to
        be in range is still the wrong type, not a borderline-legal value."""
        with pytest.raises(TypeError, match="Decimal"):
            TargetPosition(instrument_id=1, weight=0.1)  # type: ignore[arg-type]

    def test_an_int_weight_is_refused(self) -> None:
        with pytest.raises(TypeError, match="Decimal"):
            TargetPosition(instrument_id=1, weight=1)  # type: ignore[arg-type]

    def test_a_nan_weight_is_refused_as_a_value_error_not_invalid_operation(self) -> None:
        """`Decimal("NaN") < Decimal(0)` raises `decimal.InvalidOperation`
        directly -- without `is_finite()` guarding the range check first,
        this would escape as the wrong exception type with a message that
        does not mention the `(0, 1]` bound at all."""
        with pytest.raises(ValueError, match=r"\(0, 1\]"):
            TargetPosition(instrument_id=1, weight=Decimal("NaN"))

    def test_an_infinite_weight_is_refused(self) -> None:
        with pytest.raises(ValueError, match=r"\(0, 1\]"):
            TargetPosition(instrument_id=1, weight=Decimal("Infinity"))


def test_target_position_is_frozen() -> None:
    position = TargetPosition(instrument_id=1, weight=Decimal("0.1"))
    with pytest.raises(FrozenInstanceError):
        position.weight = Decimal("0.2")  # type: ignore[misc]


class TestTargetPositionOptionalExits:
    """§5.7: rebalance strategies exit on removal at the next rebalance
    rather than carrying their own exits. `None` must mean that, and must
    stay distinguishable from a real exit at the zero boundary."""

    def test_a_rebalance_only_position_has_no_exits_by_default(self) -> None:
        position = TargetPosition(instrument_id=1, weight=Decimal("0.1"))
        assert position.target is None
        assert position.stop is None
        assert position.exit_date is None

    def test_a_triple_barrier_position_carries_its_own_exits(self) -> None:
        position = TargetPosition(
            instrument_id=1,
            weight=Decimal("0.1"),
            target=Decimal("105.00"),
            stop=Decimal("98.00"),
            exit_date=date(2026, 12, 1),
        )
        assert position.target == Decimal("105.00")
        assert position.stop == Decimal("98.00")
        assert position.exit_date == date(2026, 12, 1)

    def test_a_real_zero_target_is_not_confusable_with_no_exit(self) -> None:
        """A sentinel would make this assertion fail -- `None` cannot be
        mistaken for `Decimal("0")`, and `Decimal("0")` is accepted as a
        (nonsensical but distinct) real value rather than coerced to `None`."""
        no_exit = TargetPosition(instrument_id=1, weight=Decimal("0.1"))
        zero_target = TargetPosition(instrument_id=1, weight=Decimal("0.1"), target=Decimal("0"))
        assert no_exit.target is None
        assert zero_target.target == Decimal("0")
        assert zero_target.target is not None


class _ConformingStrategy:
    """A trivial, otherwise-pointless entrant whose only job is to satisfy
    `Strategy`'s shape. If this class and the assignment below it still
    compile under `mypy --strict`, the `Protocol` has not drifted."""

    code = "trivial_conforming"
    horizon = Horizon.SWING
    rebalance = RebalanceSchedule.WEEKLY

    async def select(self, as_of: date, data: "object") -> list[TargetPosition]:
        # `async` because the Protocol is: every `PointInTimeData` accessor a
        # real entrant needs is `async def`, so a sync `select` cannot read
        # its own argument. See `strategy.py`'s `select` docstring.
        return []


_typed_as_strategy: Strategy = _ConformingStrategy()


async def test_a_conforming_class_constructs_and_reports_the_protocol_s_fields() -> None:
    """The runtime half of the check above: `mypy --strict` is what proves
    the *shape* matches (see the task report for that evidence); this proves
    the instance pytest just built behaves the way a `Strategy` consumer
    would expect.

    This calls `select` on the concrete instance rather than through the
    `Strategy`-typed `_typed_as_strategy` above on purpose: once a value is
    typed as `Strategy`, `mypy --strict` holds a caller to the Protocol's own
    `data: PointInTimeData` parameter, not to this trivial class's wider
    `object` -- correctly, since a real caller only ever has a
    `PointInTimeData` to hand it. Routing the call through the concrete type
    keeps this a runtime check of the instance's behaviour, not a second,
    looser attempt at the static check `_typed_as_strategy` already makes.
    """
    strategy = _ConformingStrategy()
    assert strategy.code == "trivial_conforming"
    assert strategy.horizon is Horizon.SWING
    assert strategy.rebalance is RebalanceSchedule.WEEKLY
    assert await strategy.select(date(2026, 10, 1), data=object()) == []
