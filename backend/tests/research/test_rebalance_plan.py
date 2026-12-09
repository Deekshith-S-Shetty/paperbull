"""`plan_rebalance`: the one rule that turns an entrant's weights into orders.

M3e Task 1 extracted it from `_Simulation._rebalance` so the backtester and
the live model-portfolio runner (Task 6) cannot drift: both size, label and
decline with this function. It is pure -- no session, no clock -- so every
shape is asserted here with hand-derived literals and no database.

**The arithmetic, restated rather than imported** (the file header of
`test_backtest.py` gives the reason: an expectation that imports the constant
under test moves with it):

- ₹10,00,000 of equity and a ₹100 close. §5.5's don't-chase limit is
  `100 x 1.02 = 102.00`, and §4.1's 0.5 % `CASH_BUFFER` grows the sizing
  denominator to `102.00 x 1.005 = 102.51`.
- weight 0.25 -> `250000 / 102.51 = 2438.79...`, floored to **2438**.
- weight 0.0001 -> `100 / 102.51 = 0.9755`, floored to **0** -- the
  one-share boundary.

Without the buffer the 0.25 target would be `250000 / 102 = 2450.98`, so
2450: every quantity below moves, which is how the "denominator without
`CASH_BUFFER`" sabotage is seen here as well as in `test_r1_resize.py`.
"""

from datetime import date
from decimal import Decimal

import pytest

from paperbull.research.backtest import (
    Decline,
    DeclineReason,
    FillReason,
    PlannedOrder,
    RebalancePlan,
    plan_rebalance,
)
from paperbull.research.strategy import TargetPosition
from paperbull.trading.enums import OrderSide

DAY = date(2026, 6, 1)
EQUITY = Decimal("1000000.00")
CLOSE = Decimal("100")
LIMIT = Decimal("102.00")  # 100 x 1.02, by hand

# Instrument ids, one per shape, so a mislabelled order names its own shape.
ENTRY, TOP_UP, TRIM, REMOVED, AT_TARGET = 11, 12, 13, 14, 15
NO_BAR_NEW, NO_BAR_HELD, TINY_NEW, TINY_HELD = 21, 22, 23, 24


def _target(instrument_id: int, weight: str = "0.25") -> TargetPosition:
    return TargetPosition(instrument_id=instrument_id, weight=Decimal(weight))


def test_an_unheld_name_is_an_entry_sized_on_the_buffered_limit() -> None:
    plan = plan_rebalance(
        day=DAY, targets=[_target(ENTRY)], held={}, closes={ENTRY: CLOSE}, equity=EQUITY
    )
    assert plan == RebalancePlan(
        orders=(
            PlannedOrder(
                instrument_id=ENTRY,
                side=OrderSide.BUY,
                qty=Decimal(2438),
                reason=FillReason.ENTRY,
                limit=LIMIT,
                reference_close=CLOSE,
                whole_position=False,
                liquidates=False,
            ),
        ),
        declines=(),
    )


def test_a_held_name_below_target_is_topped_up_by_the_difference() -> None:
    """2438 wanted, 1000 held: a RESIZE buy of 1438, capped like any buy."""
    plan = plan_rebalance(
        day=DAY,
        targets=[_target(TOP_UP)],
        held={TOP_UP: Decimal(1000)},
        closes={TOP_UP: CLOSE},
        equity=EQUITY,
    )
    assert plan.orders == (
        PlannedOrder(
            instrument_id=TOP_UP,
            side=OrderSide.BUY,
            qty=Decimal(1438),
            reason=FillReason.RESIZE,
            limit=LIMIT,
            reference_close=CLOSE,
        ),
    )
    assert plan.declines == ()


def test_a_held_name_above_target_is_trimmed_without_a_cap() -> None:
    """2438 wanted, 3000 held: a RESIZE sell of 562. A sell has no
    don't-chase limit, and a trim does not liquidate."""
    plan = plan_rebalance(
        day=DAY,
        targets=[_target(TRIM)],
        held={TRIM: Decimal(3000)},
        closes={TRIM: CLOSE},
        equity=EQUITY,
    )
    assert plan.orders == (
        PlannedOrder(
            instrument_id=TRIM,
            side=OrderSide.SELL,
            qty=Decimal(562),
            reason=FillReason.RESIZE,
            limit=None,
            reference_close=CLOSE,
            whole_position=False,
            liquidates=False,
        ),
    )


def test_a_held_name_the_selection_dropped_is_removed_whole() -> None:
    """§5.7: "exit on removal at next rebalance". The quantity is the holding,
    and `whole_position` tells the live runner to sell whatever is held at
    fill time (a split between signal and fill changes the count). No close
    is needed or read: a removal is sized against the holding, not a price."""
    plan = plan_rebalance(
        day=DAY, targets=[], held={REMOVED: Decimal(700)}, closes={}, equity=EQUITY
    )
    assert plan.orders == (
        PlannedOrder(
            instrument_id=REMOVED,
            side=OrderSide.SELL,
            qty=Decimal(700),
            reason=FillReason.REMOVAL,
            limit=None,
            reference_close=None,
            whole_position=True,
            liquidates=False,
        ),
    )
    assert plan.declines == ()


def test_a_held_name_already_at_target_trades_nothing() -> None:
    plan = plan_rebalance(
        day=DAY,
        targets=[_target(AT_TARGET)],
        held={AT_TARGET: Decimal(2438)},
        closes={AT_TARGET: CLOSE},
        equity=EQUITY,
    )
    assert plan == RebalancePlan(orders=(), declines=())


@pytest.mark.parametrize(
    ("instrument_id", "held"), [(NO_BAR_NEW, Decimal(0)), (NO_BAR_HELD, Decimal(900))]
)
def test_no_signal_bar_declines_with_an_unknown_quantity_on_the_signal_day(
    instrument_id: int, held: Decimal
) -> None:
    """The signal-day-decline test. No close: nothing to size against, so the
    quantity is `None`, not zero, and a held name keeps its quantity -- it is
    neither removed nor re-weighted. The decline is dated `day`, the
    rebalance day, never the fill day the planner does not know."""
    holding = {instrument_id: held} if held else {}
    plan = plan_rebalance(
        day=DAY,
        targets=[_target(instrument_id)],
        held=holding,
        closes={instrument_id: None},
        equity=EQUITY,
    )
    assert plan.orders == ()
    assert plan.declines == (
        Decline(
            trade_date=DAY,
            instrument_id=instrument_id,
            qty=None,
            held=held,
            reason=DeclineReason.NO_SIGNAL_BAR,
        ),
    )


def test_below_one_share_with_nothing_held_orders_nothing() -> None:
    """weight 0.0001 at ₹100 is 0.9755 shares, floored to 0."""
    plan = plan_rebalance(
        day=DAY,
        targets=[_target(TINY_NEW, "0.0001")],
        held={},
        closes={TINY_NEW: CLOSE},
        equity=EQUITY,
    )
    assert plan.orders == ()
    assert plan.declines == (
        Decline(
            trade_date=DAY,
            instrument_id=TINY_NEW,
            qty=Decimal(0),
            held=Decimal(0),
            reason=DeclineReason.BELOW_ONE_SHARE,
        ),
    )


def test_below_one_share_with_a_holding_sells_it_as_a_resize_not_a_removal() -> None:
    """**M3c Ruling 23.** A zero target for a held name is a target, so the
    five shares are sold -- but the entrant still selected the name, so the
    sell is a RESIZE that liquidates, never a REMOVAL, and the decline is
    recorded with `held == 5` so "names this entrant selected and could not
    hold" still finds it."""
    plan = plan_rebalance(
        day=DAY,
        targets=[_target(TINY_HELD, "0.0001")],
        held={TINY_HELD: Decimal(5)},
        closes={TINY_HELD: CLOSE},
        equity=EQUITY,
    )
    assert plan.orders == (
        PlannedOrder(
            instrument_id=TINY_HELD,
            side=OrderSide.SELL,
            qty=Decimal(5),
            reason=FillReason.RESIZE,
            limit=None,
            reference_close=CLOSE,
            whole_position=True,
            liquidates=True,
        ),
    )
    assert plan.declines == (
        Decline(
            trade_date=DAY,
            instrument_id=TINY_HELD,
            qty=Decimal(0),
            held=Decimal(5),
            reason=DeclineReason.BELOW_ONE_SHARE,
        ),
    )


def test_only_a_sell_that_closes_the_holding_sells_whatever_is_held_at_the_fill() -> None:
    """**M3e review F2.** `whole_position` is the flag that tells the live
    runner to sell the holding as it stands at the fill, not the quantity
    planned at the signal. A bonus or split between the two rescales a fixed
    quantity: 5 shares through a 3:2 bonus is 7.5 against the 7 actually
    held, which leaves a share behind or oversells.

    So every sell meant to close the position carries it -- the removal and
    the RESIZE down to zero shares (M3c Ruling 23's liquidating resize) --
    and the partial trim, which means "sell this many", does not."""
    plan = plan_rebalance(
        day=DAY,
        targets=[_target(TINY_HELD, "0.0001"), _target(TRIM)],
        held={TINY_HELD: Decimal(5), TRIM: Decimal(3000), REMOVED: Decimal(700)},
        closes={TINY_HELD: CLOSE, TRIM: CLOSE},
        equity=EQUITY,
    )
    assert {
        o.instrument_id: (o.side, o.reason, o.liquidates, o.whole_position) for o in plan.orders
    } == {
        REMOVED: (OrderSide.SELL, FillReason.REMOVAL, False, True),
        TINY_HELD: (OrderSide.SELL, FillReason.RESIZE, True, True),
        TRIM: (OrderSide.SELL, FillReason.RESIZE, False, False),
    }


def test_every_shape_in_one_plan_keeps_removals_first_then_the_selection_order() -> None:
    """All nine shapes at once, so the order of `orders` and `declines` is
    pinned: removals in the book's order, then the selection's own order.
    The backtester records declines in exactly this order."""
    plan = plan_rebalance(
        day=DAY,
        targets=[
            _target(TINY_HELD, "0.0001"),
            _target(ENTRY),
            _target(NO_BAR_HELD),
            _target(TOP_UP),
            _target(TRIM),
            _target(AT_TARGET),
            _target(NO_BAR_NEW),
            _target(TINY_NEW, "0.0001"),
        ],
        held={
            TRIM: Decimal(3000),
            REMOVED: Decimal(700),
            TOP_UP: Decimal(1000),
            AT_TARGET: Decimal(2438),
            NO_BAR_HELD: Decimal(900),
            TINY_HELD: Decimal(5),
        },
        closes={
            ENTRY: CLOSE,
            TOP_UP: CLOSE,
            TRIM: CLOSE,
            AT_TARGET: CLOSE,
            NO_BAR_NEW: None,
            NO_BAR_HELD: None,
            TINY_NEW: CLOSE,
            TINY_HELD: CLOSE,
        },
        equity=EQUITY,
    )
    assert [(o.instrument_id, o.side, o.qty, o.reason) for o in plan.orders] == [
        (REMOVED, OrderSide.SELL, Decimal(700), FillReason.REMOVAL),
        (TINY_HELD, OrderSide.SELL, Decimal(5), FillReason.RESIZE),
        (ENTRY, OrderSide.BUY, Decimal(2438), FillReason.ENTRY),
        (TOP_UP, OrderSide.BUY, Decimal(1438), FillReason.RESIZE),
        (TRIM, OrderSide.SELL, Decimal(562), FillReason.RESIZE),
    ]
    assert [(d.instrument_id, d.qty, d.held, d.reason) for d in plan.declines] == [
        (TINY_HELD, Decimal(0), Decimal(5), DeclineReason.BELOW_ONE_SHARE),
        (NO_BAR_HELD, None, Decimal(900), DeclineReason.NO_SIGNAL_BAR),
        (NO_BAR_NEW, None, Decimal(0), DeclineReason.NO_SIGNAL_BAR),
        (TINY_NEW, Decimal(0), Decimal(0), DeclineReason.BELOW_ONE_SHARE),
    ]
    assert {d.trade_date for d in plan.declines} == {DAY}


def test_an_entry_carries_its_exit_triple_and_a_top_up_does_not() -> None:
    """The triple rides only on an order that opens a position; a held one
    keeps the plan it was entered with (backtest.py, Ruling 1's last
    paragraph)."""
    triple = {
        "target": Decimal("120"),
        "stop": Decimal("90"),
        "exit_date": date(2026, 9, 1),
    }
    plan = plan_rebalance(
        day=DAY,
        targets=[
            TargetPosition(instrument_id=ENTRY, weight=Decimal("0.25"), **triple),
            TargetPosition(instrument_id=TOP_UP, weight=Decimal("0.25"), **triple),
        ],
        held={TOP_UP: Decimal(1000)},
        closes={ENTRY: CLOSE, TOP_UP: CLOSE},
        equity=EQUITY,
    )
    by_id = {order.instrument_id: order for order in plan.orders}
    assert (by_id[ENTRY].target, by_id[ENTRY].stop, by_id[ENTRY].exit_date) == (
        Decimal("120"),
        Decimal("90"),
        date(2026, 9, 1),
    )
    assert (by_id[TOP_UP].target, by_id[TOP_UP].stop, by_id[TOP_UP].exit_date) == (
        None,
        None,
        None,
    )


def test_a_partial_exit_triple_is_refused() -> None:
    with pytest.raises(ValueError, match="all three exits or none"):
        plan_rebalance(
            day=DAY,
            targets=[
                TargetPosition(instrument_id=ENTRY, weight=Decimal("0.25"), stop=Decimal("90"))
            ],
            held={},
            closes={ENTRY: CLOSE},
            equity=EQUITY,
        )


def test_a_name_selected_twice_is_refused() -> None:
    """Two targets for one book key would silently keep whichever came last."""
    with pytest.raises(ValueError, match="more than once"):
        plan_rebalance(
            day=DAY,
            targets=[_target(ENTRY), _target(ENTRY, "0.5")],
            held={},
            closes={ENTRY: CLOSE},
            equity=EQUITY,
        )


def test_a_target_with_no_close_entry_is_refused() -> None:
    """`closes` must name every target, with `None` meaning "no bar". A
    missing key is the caller's bug, not a NO_SIGNAL_BAR."""
    with pytest.raises(ValueError, match="no close"):
        plan_rebalance(day=DAY, targets=[_target(ENTRY)], held={}, closes={}, equity=EQUITY)


@pytest.mark.parametrize("qty", [Decimal(0), Decimal(-3)])
def test_a_holding_that_is_not_positive_is_refused(qty: Decimal) -> None:
    """The book is long-only and holds no zero rows; a zero here would be
    planned as a removal of nothing."""
    with pytest.raises(ValueError, match="positive"):
        plan_rebalance(day=DAY, targets=[], held={REMOVED: qty}, closes={}, equity=EQUITY)


def test_the_inputs_are_not_mutated() -> None:
    held = {TRIM: Decimal(3000), REMOVED: Decimal(700)}
    closes: dict[int, Decimal | None] = {TRIM: CLOSE}
    targets = [_target(TRIM)]
    plan_rebalance(day=DAY, targets=targets, held=held, closes=closes, equity=EQUITY)
    assert held == {TRIM: Decimal(3000), REMOVED: Decimal(700)}
    assert closes == {TRIM: CLOSE}
    assert targets == [_target(TRIM)]
