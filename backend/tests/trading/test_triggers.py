from decimal import Decimal

from paperbull.trading.enums import TriggerReason
from paperbull.trading.models import ExitPlan
from paperbull.trading.triggers import evaluate_candle, evaluate_open, evaluate_tick


def plan(*, stop: str | None = None, target: str | None = None) -> ExitPlan:
    # No session needed: constructing an ExitPlan is a plain Python object
    # until it is added to one, and this module touches no database.
    return ExitPlan(
        holding_id=1,
        stop_loss=None if stop is None else Decimal(stop),
        target=None if target is None else Decimal(target),
        exit_date=None,
    )


def test_a_tick_at_or_below_the_stop_fires_it() -> None:
    p = plan(stop="1200.00")
    assert evaluate_tick(p, ltp=Decimal("1201.00")) is None
    fired = evaluate_tick(p, ltp=Decimal("1200.00"))
    assert fired is not None
    assert fired.reason == TriggerReason.STOP_LOSS
    assert fired.price == Decimal("1200.00")
    assert fired.applies_slippage is True


def test_a_tick_at_or_above_the_target_fires_it_without_slippage() -> None:
    p = plan(target="1400.00")
    assert evaluate_tick(p, ltp=Decimal("1399.00")) is None
    fired = evaluate_tick(p, ltp=Decimal("1400.00"))
    assert fired is not None
    assert fired.reason == TriggerReason.TARGET
    # §4.3's table gives the target no slippage. See the module docstring.
    assert fired.applies_slippage is False


def test_a_gap_down_fills_at_the_open_not_at_the_stop() -> None:
    # The stop price never traded. Filling at 1200 would invent 100 rupees a
    # share that the market never offered.
    fired = evaluate_open(plan(stop="1200.00"), open_price=Decimal("1100.00"))
    assert fired is not None
    assert fired.reason == TriggerReason.STOP_LOSS
    assert fired.price == Decimal("1100.00")


def test_a_gap_up_fills_at_the_open_not_at_the_target() -> None:
    fired = evaluate_open(plan(target="1400.00"), open_price=Decimal("1500.00"))
    assert fired is not None and fired.price == Decimal("1500.00")


def test_an_open_that_reaches_neither_level_fires_nothing() -> None:
    assert (
        evaluate_open(plan(stop="1200.00", target="1400.00"), open_price=Decimal("1300.00")) is None
    )


def test_a_candle_holding_both_levels_assumes_the_stop_came_first() -> None:
    # §4.3, explicitly: with candle-only data we cannot know the order, so we
    # take the pessimistic one. A simulation that guessed the target here would
    # report a profit the trader may never have had.
    fired = evaluate_candle(
        plan(stop="1200.00", target="1400.00"),
        open_price=Decimal("1300.00"),
        high=Decimal("1450.00"),
        low=Decimal("1150.00"),
    )
    assert fired is not None
    assert fired.reason == TriggerReason.STOP_LOSS
    assert fired.price == Decimal("1200.00")


def test_a_candle_that_gapped_through_the_stop_still_fills_at_the_open() -> None:
    # The gap rule outranks the intrabody rule: if the session opened below the
    # stop, the open is the first price that existed.
    fired = evaluate_candle(
        plan(stop="1200.00"),
        open_price=Decimal("1100.00"),
        high=Decimal("1180.00"),
        low=Decimal("1050.00"),
    )
    assert fired is not None and fired.price == Decimal("1100.00")


def test_a_plan_with_only_an_exit_date_fires_on_no_price() -> None:
    # The exit-date trigger is a clock event, not a price event (Task 12).
    assert evaluate_tick(plan(), ltp=Decimal("1200.00")) is None


def test_a_broken_invariant_still_resolves_stop_first_on_a_tick() -> None:
    # Task 8's service layer is supposed to keep stop_loss < target, which
    # makes a single tick satisfy both checks impossible -- so a normal plan
    # can never exercise the order of the two `if`s in evaluate_tick. Build a
    # plan that violates the invariant directly (bypassing that service
    # layer, as this module must be able to) to prove the order is really
    # there and not dead code: if target were checked first, this would
    # report a profit the trader never had.
    p = plan(stop="1200.00", target="1100.00")
    fired = evaluate_tick(p, ltp=Decimal("1150.00"))
    assert fired is not None
    assert fired.reason == TriggerReason.STOP_LOSS
    assert fired.price == Decimal("1150.00")


def test_a_broken_invariant_still_resolves_stop_first_on_the_open() -> None:
    # Same reasoning as above, for evaluate_open's gap check.
    p = plan(stop="1200.00", target="1100.00")
    fired = evaluate_open(p, open_price=Decimal("1150.00"))
    assert fired is not None
    assert fired.reason == TriggerReason.STOP_LOSS
    assert fired.price == Decimal("1150.00")
