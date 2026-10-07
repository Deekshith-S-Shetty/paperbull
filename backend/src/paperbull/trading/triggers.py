"""The trigger decision, as pure functions: given an exit plan and a price,

which trigger fires and at what price. No database, no Redis, no I/O --
turning a decision into an order is the next module's job (the locked
execution path), not this one's.

Three functions rather than one because the three callers genuinely know
different things: a live tick only has `ltp`, a session open only has
`open_price`, and a daily candle has `open_price`, `high` and `low`.
Collapsing them into one signature would mean passing `None` (or a sentinel
like a `high` of zero) for the parts a given caller cannot supply, which is
exactly how a tick would end up evaluated against a candle's fields by
mistake.

Ruling on the spec's fill-price asymmetry (recorded for Task 16's note, not
fixed here): Section 4.3's table gives a stop-loss fill of `LTP - slippage`
and a target fill of plain `LTP`, with no slippage term at all -- even
though the sentence beneath the table says both create "a normal market
sell order", which would imply slippage on both. The table is the more
specific statement, so it wins: `applies_slippage` is `True` for a stop and
`False` for a target. This asymmetry flatters the simulation on the target
side, and a paper-trading engine should arguably err the other way -- but
changing a fill rule is the spec owner's decision, not an implementer's, so
it is implemented literally here and left visible rather than silently
"corrected".
"""

from dataclasses import dataclass
from decimal import Decimal

from paperbull.trading.enums import TriggerReason
from paperbull.trading.models import ExitPlan


@dataclass(frozen=True)
class TriggerDecision:
    reason: str  # TriggerReason.STOP_LOSS | .TARGET
    price: Decimal  # the price to fill at, before slippage
    applies_slippage: bool


def evaluate_tick(plan: ExitPlan, *, ltp: Decimal) -> TriggerDecision | None:
    """A live tick: the only price that exists is `ltp` itself, so both

    triggers, if they fire, fill at `ltp`.

    Stop is checked before target. An earlier task's service layer enforces
    `stop_loss < target` whenever both are set, which already makes a single
    tick satisfying both impossible -- but the check order is written
    deliberately rather than leaned on that invariant, so this function stays
    correct (pessimistic) if that validation is ever relaxed.
    """
    if plan.stop_loss is not None and ltp <= plan.stop_loss:
        return TriggerDecision(reason=TriggerReason.STOP_LOSS, price=ltp, applies_slippage=True)
    if plan.target is not None and ltp >= plan.target:
        return TriggerDecision(reason=TriggerReason.TARGET, price=ltp, applies_slippage=False)
    return None


def evaluate_open(plan: ExitPlan, *, open_price: Decimal) -> TriggerDecision | None:
    """The session open: the gap case. A stop (or target) that the open

    price has already passed never traded at its own level -- the open is
    the first price that existed for the session, so a fired trigger here
    always fills at `open_price`, never at `stop_loss`/`target`.
    """
    if plan.stop_loss is not None and open_price <= plan.stop_loss:
        return TriggerDecision(
            reason=TriggerReason.STOP_LOSS, price=open_price, applies_slippage=True
        )
    if plan.target is not None and open_price >= plan.target:
        return TriggerDecision(
            reason=TriggerReason.TARGET, price=open_price, applies_slippage=False
        )
    return None


def evaluate_candle(
    plan: ExitPlan, *, open_price: Decimal, high: Decimal, low: Decimal
) -> TriggerDecision | None:
    """A daily candle: open/high/low with no record of which came first.

    The gap check runs first and, if it fires, is returned as-is -- the gap
    rule outranks everything here, because the open is the first price that
    existed and nothing inside the candle's range can have happened before
    it.

    Only once the open has cleared both levels does the candle's body get
    checked, and the stop is checked before the target. With candle-only
    data there is no way to know whether the low or the high came first
    within the session, so §4.3 has us assume the pessimistic order -- the
    stop came first -- rather than guess a profit the trader may never have
    had. This ordering is the substance of the function: swapping it changes
    the answer whenever a candle's range holds both levels.
    """
    gapped = evaluate_open(plan, open_price=open_price)
    if gapped is not None:
        return gapped
    if plan.stop_loss is not None and low <= plan.stop_loss:
        return TriggerDecision(
            reason=TriggerReason.STOP_LOSS, price=plan.stop_loss, applies_slippage=True
        )
    if plan.target is not None and high >= plan.target:
        return TriggerDecision(
            reason=TriggerReason.TARGET, price=plan.target, applies_slippage=False
        )
    return None
