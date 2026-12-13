"""Applying one corporate action: the arithmetic, then the plumbing.

Two sections, matching the two layers of
`paperbull.trading.corporate_actions`:

* **The arithmetic** (`adjust`) -- no session, no fixtures from the shared
  conftest, plain Decimals in and out, so every test in that section is
  self-contained.
* **The application** (`apply_to_portfolio`) -- a real database, a real
  portfolio, a real pending order. §3.4's two portfolio rows end up here.

A reminder for whoever next touches this file, because it is easy to get
backwards: `factor` is `corporate_actions.price_factor` as the parser
stores it, not the ratio `r` spec §3.4 talks about. See
`paperbull.trading.corporate_actions`'s module docstring for the full
derivation; the short version is `tests/market_data/test_corporate_actions.py`
confirms `Bonus 1:1` stores `0.5` and `Bonus 2:1` stores `1/3`, so a bonus
*divides* qty by its stored factor (and *multiplies* every money figure by
it) to get the spec's intended effect.

**Why the second section is the only cover the exit-plan wiring has.** Task
3's review measured this directly: `plan.stop_loss` and `plan.target` could
be inverted, swapped or dropped and `test_invariants.py` would stay green,
because nothing in that file asserts on either field -- Task 2's live
factor-inverting mutations sat in the working tree through a whole run of it
without failing anything. The arithmetic section below pins `adjust()`'s
numbers; only the application section pins that those numbers reach the two
columns they are for, the right way round and tick-aligned.
"""

import asyncio
import logging
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import delete, select, text, update
from sqlalchemy.exc import DBAPIError, SQLAlchemyError

from paperbull.market_data.corporate_actions.models import CorporateAction
from paperbull.market_data.corporate_actions.parser import ActionKind
from paperbull.market_data.instruments.models import InstrumentSuccession
from paperbull.platform.clock import FakeClock
from paperbull.trading import corporate_actions, exit_plans, ledger
from paperbull.trading.corporate_actions import (
    Application,
    HoldBack,
    adjust,
    apply_due_corporate_actions,
    apply_to_portfolio,
    sweep_reach,
)
from paperbull.trading.enums import (
    CancelReason,
    DataQuality,
    LedgerType,
    OrderSide,
    OrderStatus,
    OrderType,
    PortfolioKind,
    PortfolioStatus,
    Validity,
)
from paperbull.trading.holdings import holding_for
from paperbull.trading.models import (
    CashLedgerEntry,
    CorporateActionApplication,
    ExitPlan,
    Fill,
    Holding,
    Order,
    Portfolio,
)
from paperbull.trading.portfolios import STARTING_CAPITAL
from paperbull.trading.triggers import evaluate_tick, fire_trigger

from .test_ledger import NOW, make_portfolio
from .test_schema import make_holding, make_instrument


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


# --- apply_to_portfolio: §3.4's two portfolio rows -------------------------
#
# Built inline here rather than added to the shared trading conftest, matching
# `test_triggers.py`'s and `test_exit_plans.py`'s own holding fixtures -- no
# other test module needs a holding with a corporate action pending on it.

# `make_instrument` sets `tick_size_paise=5`, so every instrument below has a
# five-paise tick. Named rather than inlined because Ruling 8's whole subject
# is that an adjusted stop or target must land on a multiple of it.
_TICK = Decimal("0.05")
# One trading day before the holdings below were created, which is the state
# `corporate_actions` is really in when the applier runs: the 07:30 ingest has
# written the row and nothing has applied it yet.
_EX_DATE = date(2026, 9, 28)
# 08:45 IST on the ex-date: the scheduled run, before the 09:15 open. `NOW`
# (09:30 IST) is *after* the open, so since T12-R2 a claim made then fences
# cancellation at the open and spares an order placed at 09:30 -- which is
# right, and is not what a test of the on-time path is about. Tests of the
# on-time cancellation run on this clock instead.
_BEFORE_OPEN = NOW - timedelta(minutes=45)


async def _seed_action(
    db_session,
    instrument,
    *,
    kind: ActionKind,
    subject: str,
    price_factor: Decimal | None = None,
    dividend_amount: Decimal | None = None,
    applied_at: datetime | None = None,
    ex_date: date = _EX_DATE,
) -> CorporateAction:
    """One `corporate_actions` row.

    `parser.py` writes a factor **or** a dividend amount, never both -- but
    this helper deliberately does not enforce that, because two kinds of
    caller here need the shapes the parser never produces: the `OTHER` tests
    pass **neither** (which the parser does write, in four of its six return
    paths), and the both-columns test passes **both**, to prove the applier
    raises on a row only a broken ingest could create. An earlier version of
    this docstring claimed "never both and never neither", which was already
    false of the `OTHER` callers when it was written.
    """
    action = CorporateAction(
        instrument_id=instrument.id,
        isin=instrument.isin,
        symbol=instrument.symbol,
        ex_date=ex_date,
        record_date=None,
        kind=kind.value,
        price_factor=price_factor,
        dividend_amount=dividend_amount,
        subject=subject,
        created_at=NOW,
        applied_at=applied_at,
    )
    db_session.add(action)
    await db_session.flush()
    return action


async def _pending_order(
    db_session,
    clock: FakeClock,
    *,
    portfolio_id: int,
    instrument_id: int,
    order_type: str,
    reserved: Decimal = Decimal("100500.00"),
) -> Order:
    """A pending buy with its cash reserved, exactly as `place_order` leaves
    one behind.

    Written directly rather than placed through `place_order`, which would
    need a tick store, a quote and a candle to reach the same two facts this
    needs -- a `PENDING` row and a matching `reserve` entry in the ledger.
    What is under test is whether the applier cancels it *through*
    `cancel_order` (so the reservation comes back), not how it came to exist.
    """
    order = Order(
        portfolio_id=portfolio_id,
        instrument_id=instrument_id,
        side=OrderSide.BUY,
        type=order_type,
        qty=Decimal("100"),
        limit_price=Decimal("1000.0000") if order_type == OrderType.LIMIT else None,
        validity=Validity.DAY,
        status=OrderStatus.PENDING,
        reserved_amount=reserved,
        placed_at=clock.now(),
    )
    db_session.add(order)
    await db_session.flush()
    await ledger.reserve(
        db_session,
        portfolio_id=portfolio_id,
        amount=reserved,
        clock=clock,
        ref_type="order",
        ref_id=order.id,
    )
    await db_session.flush()
    return order


async def _plan_on(
    db_session,
    holding: Holding,
    *,
    stop_loss: Decimal | None,
    target: Decimal | None,
    exit_date: date | None = None,
) -> ExitPlan:
    plan = ExitPlan(
        holding_id=holding.id,
        stop_loss=stop_loss,
        target=target,
        exit_date=exit_date,
        created_at=NOW,
        updated_at=NOW,
    )
    db_session.add(plan)
    await db_session.flush()
    return plan


async def _stored(db_session, holding: Holding) -> tuple[Decimal, Decimal]:
    """`holdings.qty` and `holdings.avg_cost` as Postgres actually holds them.

    Read back as scalar columns rather than off the ORM object, so a test can
    never pass on an in-memory value the column would have truncated or
    rounded differently on its way in.
    """
    row = (
        await db_session.execute(
            select(Holding.qty, Holding.avg_cost).where(Holding.id == holding.id)
        )
    ).one()
    return row[0], row[1]


async def _stored_plan(db_session, plan: ExitPlan) -> tuple[Decimal | None, Decimal | None]:
    row = (
        await db_session.execute(
            select(ExitPlan.stop_loss, ExitPlan.target).where(ExitPlan.id == plan.id)
        )
    ).one()
    return row[0], row[1]


async def test_a_split_adjusts_the_holding_and_leaves_the_action_unstamped(
    db_session, redis_client
) -> None:
    """A ₹10 -> ₹2 split stores `price_factor = 0.2` and quintuples the
    position: 100 shares at ₹1,250 becomes 500 at ₹250.

    Also pins the boundary with Tasks 5 and 6: `applied_at` is **one global
    stamp** on a table with no `portfolio_id`, so a function that applies one
    action to *one* portfolio must not set it -- stamping after the first
    portfolio is what would make the stamp claim coverage the holdings do not
    have. Writing it belongs to whatever applies the action across every
    portfolio.
    """
    clock = FakeClock(NOW)
    portfolio = await make_portfolio(db_session, "split@example.com")
    instrument = await make_instrument(db_session, symbol="SPLIT1", isin="INESPLIT1AB")
    holding = await make_holding(db_session, portfolio.id, instrument.id)  # 100 @ 1250.0000
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.SPLIT,
        subject="From Rs 10/- Per Share To Rs 2/- Per Share",
        price_factor=Decimal("0.2"),
    )

    applied = await apply_to_portfolio(
        db_session, clock, action=action, portfolio_id=portfolio.id, redis=redis_client
    )
    await db_session.commit()

    assert await _stored(db_session, holding) == (Decimal("500.00000000"), Decimal("250.0000"))
    assert applied.adjusted is not None
    assert applied.adjusted.qty == Decimal("500.00000000")
    assert applied.dividend is None
    assert applied.cancelled_order_ids == ()
    stamped = await db_session.scalar(
        select(CorporateAction.applied_at).where(CorporateAction.id == action.id)
    )
    assert stamped is None


async def test_a_bonus_doubles_the_holding_and_halves_its_cost(db_session, redis_client) -> None:
    """`Bonus 1:1` stores 0.5 -- the factor whose literal reading halves a
    position instead of doubling it, so this is the inversion guard at the
    application layer rather than inside `adjust()`.
    """
    clock = FakeClock(NOW)
    portfolio = await make_portfolio(db_session, "bonus@example.com")
    instrument = await make_instrument(db_session, symbol="BONUS1", isin="INEBONUS1AB")
    holding = await make_holding(db_session, portfolio.id, instrument.id)
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.BONUS,
        subject="Bonus 1:1",
        price_factor=Decimal("0.5"),
    )

    await apply_to_portfolio(
        db_session, clock, action=action, portfolio_id=portfolio.id, redis=redis_client
    )
    await db_session.commit()

    assert await _stored(db_session, holding) == (Decimal("200.00000000"), Decimal("625.0000"))


async def test_the_stop_and_target_move_with_the_factor_and_land_on_a_tick(
    db_session, redis_client
) -> None:
    """Ruling 8, which the plan omitted entirely: `set_plan` is the only other
    writer of these two columns and it *always* aligns to the instrument's
    tick, so every stop and target already in the database is on a tick.
    `adjust()` returns `stop_loss * factor` quantized to 4dp and nothing more
    -- a ₹100 stop under a `Bonus 2:1` becomes ₹33.3333, which is not a
    multiple of any NSE tick.

    **The two directions are load-bearing and must not be collapsed into one
    rounding**: a stop aligns *down* and a target *up*, so neither can move
    against the trader. Here that is the difference between ₹33.30/₹46.70
    (correct) and ₹33.35/₹46.65 (one rounding, both against the trader).

    This is also the swap guard. Scaling both fields by the same factor means
    every "each field times the factor" assertion passes just as happily with
    the two fields exchanged; these figures differ, so a swap fails here.
    """
    clock = FakeClock(NOW)
    portfolio = await make_portfolio(db_session, "ticks@example.com")
    instrument = await make_instrument(db_session, symbol="TICK1", isin="INETICK1ABC")
    holding = Holding(
        portfolio_id=portfolio.id,
        instrument_id=instrument.id,
        qty=Decimal("300"),
        avg_cost=Decimal("100.0000"),
        realised_pnl=Decimal("0.00"),
        opened_at=NOW,
        updated_at=NOW,
    )
    db_session.add(holding)
    await db_session.flush()
    plan = await _plan_on(
        db_session, holding, stop_loss=Decimal("100.0000"), target=Decimal("140.0000")
    )
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.BONUS,
        subject="Bonus 2:1",
        price_factor=Decimal("0.3333333333"),
    )

    await apply_to_portfolio(
        db_session, clock, action=action, portfolio_id=portfolio.id, redis=redis_client
    )
    await db_session.commit()

    # 100.0000 * 0.3333333333 = 33.3333 (4dp), then DOWN to the 5-paise tick.
    # 140.0000 * 0.3333333333 = 46.6667 (4dp), then UP.
    assert await _stored_plan(db_session, plan) == (Decimal("33.3000"), Decimal("46.7000"))
    stored_stop, stored_target = await _stored_plan(db_session, plan)
    assert stored_stop is not None and stored_target is not None
    assert stored_stop % _TICK == 0
    assert stored_target % _TICK == 0
    # Not vacuous: the unaligned figures `adjust()` returns are genuinely off
    # the tick, so alignment is doing something here rather than agreeing by
    # luck with a value that was already a multiple of five paise.
    unaligned = adjust(
        qty=holding.qty,
        avg_cost=Decimal("100.0000"),
        factor=Decimal("0.3333333333"),
        stop_loss=Decimal("100.0000"),
        target=Decimal("140.0000"),
    )
    assert unaligned.stop_loss == Decimal("33.3333")
    assert unaligned.target == Decimal("46.6667")
    assert unaligned.stop_loss % _TICK != 0
    assert unaligned.target % _TICK != 0


@pytest.mark.parametrize(
    ("factor", "expected_stop", "expected_target", "collapse_that_breaks"),
    [
        # Both rows start from a stop and a target exactly one tick apart --
        # the closest a real plan can be, since `set_plan` aligns both -- and
        # each row is the case where collapsing the two directions into one
        # makes them collide:
        #
        # * at 0.5 the pair scales to 50.0000 / 50.0250, so rounding *both*
        #   down gives 50.00 / 50.00;
        # * at 1/3 it scales to 33.3333 / 33.3500, so rounding *both* up gives
        #   33.35 / 33.35.
        (Decimal("0.5"), Decimal("50.0000"), Decimal("50.0500"), "both down"),
        (Decimal("0.3333333333"), Decimal("33.3000"), Decimal("33.3500"), "both up"),
    ],
)
async def test_an_adjusted_stop_still_sits_strictly_below_its_target(
    db_session,
    redis_client,
    factor: Decimal,
    expected_stop: Decimal,
    expected_target: Decimal,
    collapse_that_breaks: str,
) -> None:
    """What replaces `_validate`'s `stop_loss >= target` check, measured
    rather than asserted in prose.

    The applier mutates the `ExitPlan` row directly (Ruling 9), so
    `_validate` never runs. Its stop/target check cannot be violated by an
    adjustment because scaling both by the same strictly positive factor
    preserves their order -- and because the two alignment directions then
    push them *apart*: `align_down(s * f) <= s * f < t * f <= align_up(t * f)`.
    Collapse the directions and that chain breaks, which is what each row
    here reproduces.
    """
    clock = FakeClock(NOW)
    suffix = collapse_that_breaks.replace(" ", "")
    portfolio = await make_portfolio(db_session, f"order-{suffix}@example.com")
    instrument = await make_instrument(
        db_session, symbol=f"ORD{suffix}", isin=f"INEORD{suffix[:5]}"
    )
    holding = await make_holding(db_session, portfolio.id, instrument.id)
    plan = await _plan_on(
        db_session, holding, stop_loss=Decimal("100.0000"), target=Decimal("100.0500")
    )
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.BONUS,
        subject=f"Bonus for {collapse_that_breaks}",
        price_factor=factor,
    )

    await apply_to_portfolio(
        db_session, clock, action=action, portfolio_id=portfolio.id, redis=redis_client
    )
    await db_session.commit()

    stored_stop, stored_target = await _stored_plan(db_session, plan)
    assert (stored_stop, stored_target) == (expected_stop, expected_target)
    assert stored_stop is not None and stored_target is not None
    assert stored_stop < stored_target, collapse_that_breaks


async def test_the_exit_plan_survives_the_adjustment_with_its_exit_date(
    db_session, redis_client
) -> None:
    """An adjustment is not a close, so the plan must still be the same row
    afterwards -- M2b's rule is that *a position reaching zero* spends its
    plan, and 100 shares becoming 500 reaches nothing.

    The exit date is the half Ruling 9 is really about. `set_plan`'s
    `_validate` rejects an `exit_date` in the past, so re-supplying a stale
    one would turn this adjustment into an `ExitPlanInvalid` on a holding
    whose only irregularity is a date that has gone by. Mutating the row
    directly leaves the date alone, which is also what §3.4 asks for: a
    corporate action changes a share count and a price, never a calendar
    commitment the user made.
    """
    clock = FakeClock(NOW)
    portfolio = await make_portfolio(db_session, "survives@example.com")
    instrument = await make_instrument(db_session, symbol="SURV1", isin="INESURV1ABC")
    holding = await make_holding(db_session, portfolio.id, instrument.id)
    # Deliberately in the past relative to `clock`: this is the exact plan
    # `set_plan` would refuse to write back.
    stale = NOW.date() - timedelta(days=3)
    plan = await _plan_on(
        db_session,
        holding,
        stop_loss=Decimal("1200.0000"),
        target=Decimal("1400.0000"),
        exit_date=stale,
    )
    plan_id = plan.id
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.BONUS,
        subject="Bonus 1:1",
        price_factor=Decimal("0.5"),
    )

    await apply_to_portfolio(
        db_session, clock, action=action, portfolio_id=portfolio.id, redis=redis_client
    )
    await db_session.commit()

    survivor = await exit_plans.get_plan(db_session, holding_id=holding.id)
    assert survivor is not None
    assert survivor.id == plan_id
    assert survivor.exit_date == stale
    assert (survivor.stop_loss, survivor.target) == (Decimal("600.0000"), Decimal("700.0000"))


async def test_a_holding_with_no_plan_does_not_get_one(db_session, redis_client) -> None:
    clock = FakeClock(NOW)
    portfolio = await make_portfolio(db_session, "noplan@example.com")
    instrument = await make_instrument(db_session, symbol="NOPL1", isin="INENOPL1ABC")
    holding = await make_holding(db_session, portfolio.id, instrument.id)
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.BONUS,
        subject="Bonus 1:1",
        price_factor=Decimal("0.5"),
    )

    applied = await apply_to_portfolio(
        db_session, clock, action=action, portfolio_id=portfolio.id, redis=redis_client
    )
    await db_session.commit()

    assert applied.plan_adjusted is False
    assert await exit_plans.get_plan(db_session, holding_id=holding.id) is None


async def test_a_dividend_credits_the_ledger_and_moves_no_shares(db_session, redis_client) -> None:
    """`LedgerType.DIVIDEND` has existed since M2a with no writer; this is it.

    ₹12.50 a share on 100 shares is ₹1,250.00, written through
    `ledger.append` (which quantizes to paise with `ROUND_HALF_UP`) and
    traced back to the action that caused it by `ref_type`/`ref_id`. Cash is
    derived by summing `cash_ledger` and never stored, so this row *is* the
    credit -- there is nothing else to check it against.
    """
    clock = FakeClock(NOW)
    portfolio = await make_portfolio(db_session, "dividend@example.com")
    instrument = await make_instrument(db_session, symbol="DIV1", isin="INEDIV1ABCD")
    holding = await make_holding(db_session, portfolio.id, instrument.id)  # 100 @ 1250.0000
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.DIVIDEND,
        subject="Dividend - Rs 12.50 Per Share",
        dividend_amount=Decimal("12.5000"),
    )

    applied = await apply_to_portfolio(
        db_session, clock, action=action, portfolio_id=portfolio.id, redis=redis_client
    )
    await db_session.commit()

    assert applied.dividend == Decimal("1250.00")
    assert applied.adjusted is None
    assert await ledger.balance(db_session, portfolio.id) == STARTING_CAPITAL + Decimal("1250.00")
    entry = await db_session.scalar(
        select(CashLedgerEntry).where(
            CashLedgerEntry.portfolio_id == portfolio.id,
            CashLedgerEntry.type == LedgerType.DIVIDEND,
        )
    )
    assert entry is not None
    assert entry.amount == Decimal("1250.00")
    assert (entry.ref_type, entry.ref_id) == ("corporate_action", action.id)
    assert entry.created_at == clock.now()
    # A dividend is paid in cash, not in shares: nothing about the position
    # moves. `price_factor` is NULL on this row, and an applier that reached
    # for `adjust()` regardless would divide by None rather than quietly
    # mis-scale -- but it could also "helpfully" default the factor to 1 and
    # rewrite both columns with their own values, which this catches.
    assert await _stored(db_session, holding) == (Decimal("100.00000000"), Decimal("1250.0000"))


async def test_a_dividend_on_a_closed_position_writes_no_ledger_row(
    db_session, redis_client
) -> None:
    """The decision the plan left open, and the reasoning behind it.

    M2b deliberately keeps a holding row after a position closes (`fills.py`
    reuses it on a re-buy), so `qty` is routinely 0 at an ex-date. Zero times
    anything is zero, so the arithmetic is safe either way -- what is not
    safe is the row. `cash_ledger` is the **only** source of cash and the one
    log a user can audit, there is nothing that ever reclaims a row from it,
    and a `dividend` line reading ₹0.00 against a stock they sold months ago
    says "you were paid a dividend of nothing", which is both untrue and
    unexplainable. So no entitlement means no row.

    `cancel_order` is the precedent in this same engine: it releases cash
    only `if fresh.reserved_amount`, and writes no ₹0.00 `release` row for an
    order that reserved nothing.
    """
    clock = FakeClock(NOW)
    portfolio = await make_portfolio(db_session, "closed@example.com")
    instrument = await make_instrument(db_session, symbol="CLOSED1", isin="INECLOSE1AB")
    # Exactly what `execute_fill` leaves behind after a full sell.
    holding = Holding(
        portfolio_id=portfolio.id,
        instrument_id=instrument.id,
        qty=Decimal("0"),
        avg_cost=Decimal("0.0000"),
        realised_pnl=Decimal("0.00"),
        opened_at=NOW,
        updated_at=NOW,
    )
    db_session.add(holding)
    await db_session.flush()
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.DIVIDEND,
        subject="Dividend - Rs 12.50 Per Share",
        dividend_amount=Decimal("12.5000"),
    )
    before = await ledger.balance(db_session, portfolio.id)

    applied = await apply_to_portfolio(
        db_session, clock, action=action, portfolio_id=portfolio.id, redis=redis_client
    )
    await db_session.commit()

    # The row's absence is asserted first, deliberately. It is the whole
    # subject of the decision: a ₹0.00 credit leaves the *balance* unchanged
    # either way, so the balance assertion below can never distinguish "no
    # row" from "a row saying nothing", and failing on the returned field
    # first would report the weakest of the three facts.
    assert (
        await db_session.scalar(
            select(CashLedgerEntry.id).where(
                CashLedgerEntry.portfolio_id == portfolio.id,
                CashLedgerEntry.type == LedgerType.DIVIDEND,
            )
        )
        is None
    )
    assert await ledger.balance(db_session, portfolio.id) == before
    assert applied.dividend is None


async def test_a_dividend_on_a_portfolio_holding_nothing_writes_no_ledger_row(
    db_session, redis_client
) -> None:
    """No holding row at all -- the ordinary case for every portfolio that has
    never traded the stock, and the one the sweep will hit most often.
    """
    clock = FakeClock(NOW)
    portfolio = await make_portfolio(db_session, "nothing@example.com")
    instrument = await make_instrument(db_session, symbol="NONE1", isin="INENONE1ABC")
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.DIVIDEND,
        subject="Dividend - Rs 12.50 Per Share",
        dividend_amount=Decimal("12.5000"),
    )

    applied = await apply_to_portfolio(
        db_session, clock, action=action, portfolio_id=portfolio.id, redis=redis_client
    )
    await db_session.commit()

    assert applied == Application(
        adjusted=None, plan_adjusted=False, dividend=None, cancelled_order_ids=()
    )
    assert await ledger.balance(db_session, portfolio.id) == STARTING_CAPITAL


async def test_a_pending_limit_order_is_cancelled_and_its_reservation_released(
    db_session, redis_client
) -> None:
    """§3.4 row 1's second half: a pending limit order's price refers to a
    share that no longer exists at that price, so the order is cancelled --
    and a cancelled order's reserved cash comes back, through `cancel_order`
    rather than through a second copy of its ledger work.
    """
    clock = FakeClock(_BEFORE_OPEN)
    portfolio = await make_portfolio(db_session, "cancelled@example.com")
    instrument = await make_instrument(db_session, symbol="CANC1", isin="INECANC1ABC")
    await make_holding(db_session, portfolio.id, instrument.id)
    order = await _pending_order(
        db_session,
        clock,
        portfolio_id=portfolio.id,
        instrument_id=instrument.id,
        order_type=OrderType.LIMIT,
    )
    assert await ledger.balance(db_session, portfolio.id) == STARTING_CAPITAL - Decimal("100500.00")
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.SPLIT,
        subject="From Rs 10/- Per Share To Rs 2/- Per Share",
        price_factor=Decimal("0.2"),
    )

    applied = await apply_to_portfolio(
        db_session, clock, action=action, portfolio_id=portfolio.id, redis=redis_client
    )
    await db_session.commit()

    # The stored state is asserted before the returned ids, deliberately: a
    # mutation that skips the cancellation breaks both, and if the id tuple
    # were checked first it would be the only evidence the failure reported --
    # which is the weaker of the two facts by a long way.
    stored_status, stored_reserved = (
        await db_session.execute(
            select(Order.status, Order.reserved_amount).where(Order.id == order.id)
        )
    ).one()
    assert stored_status == OrderStatus.CANCELLED
    assert stored_reserved is None
    # The whole reservation is back, which is the fact a user can see.
    assert await ledger.balance(db_session, portfolio.id) == STARTING_CAPITAL
    assert applied.cancelled_order_ids == (order.id,)


async def test_the_cancelled_order_names_the_corporate_action_as_its_reason(
    db_session, redis_client
) -> None:
    """§3.4 row 1's "with a notification" needs attribution, not just a status

    change: `status == cancelled` is what a trader's own DELETE
    /orders/{id} and `reset_portfolio`'s bulk cancel both produce too, and
    is therefore not itself a notification of anything. `cancel_reason`
    is the field that tells those apart -- `None` for the other two,
    `CancelReason.CORPORATE_ACTION` only for this path.
    """
    clock = FakeClock(_BEFORE_OPEN)
    portfolio = await make_portfolio(db_session, "attributed@example.com")
    instrument = await make_instrument(db_session, symbol="ATTR1", isin="INEATTR1ABC")
    await make_holding(db_session, portfolio.id, instrument.id)
    order = await _pending_order(
        db_session,
        clock,
        portfolio_id=portfolio.id,
        instrument_id=instrument.id,
        order_type=OrderType.LIMIT,
    )
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.SPLIT,
        subject="From Rs 10/- Per Share To Rs 2/- Per Share",
        price_factor=Decimal("0.2"),
    )

    await apply_to_portfolio(
        db_session, clock, action=action, portfolio_id=portfolio.id, redis=redis_client
    )
    await db_session.commit()

    stored = await db_session.scalar(select(Order.cancel_reason).where(Order.id == order.id))
    assert stored == CancelReason.CORPORATE_ACTION


async def test_the_cancellation_reason_is_committed_before_it_is_published(
    db_session, db_sessionmaker, redis_client, monkeypatch
) -> None:
    """Step 4's requirement, measured rather than read off the source.

    `cancel_order` publishes through `events.publish_order_update`, whose
    last act is `redis.publish` -- patched here to open an *independent*
    session (`db_sessionmaker`, its own connection, no shared transaction)
    and read the order back before letting the real publish run. Postgres
    never shows an uncommitted write across connections, so the only way
    this second session can see `CANCELLED` with `cancel_reason` already
    set is if `cancel_order`'s commit had already landed -- exactly the
    "strictly after the commit" property `publish_order_update`'s docstring
    claims and `cancel_order`'s own ordering (commit, then publish) is
    supposed to guarantee.
    """
    clock = FakeClock(_BEFORE_OPEN)
    portfolio = await make_portfolio(db_session, "probe2@example.com")
    instrument = await make_instrument(db_session, symbol="PROBE2", isin="INEPROBE2AB")
    await make_holding(db_session, portfolio.id, instrument.id)
    order = await _pending_order(
        db_session,
        clock,
        portfolio_id=portfolio.id,
        instrument_id=instrument.id,
        order_type=OrderType.LIMIT,
    )
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.SPLIT,
        subject="From Rs 10/- Per Share To Rs 2/- Per Share",
        price_factor=Decimal("0.2"),
    )
    await db_session.commit()

    seen: dict[str, object] = {}
    real_publish = redis_client.publish

    async def spy_publish(channel: str, message: str) -> object:
        async with db_sessionmaker() as other:
            fresh = await other.get(Order, order.id)
            assert fresh is not None
            seen["status"] = fresh.status
            seen["cancel_reason"] = fresh.cancel_reason
        return await real_publish(channel, message)

    monkeypatch.setattr(redis_client, "publish", spy_publish)

    await apply_to_portfolio(
        db_session, clock, action=action, portfolio_id=portfolio.id, redis=redis_client
    )

    assert seen == {"status": OrderStatus.CANCELLED, "cancel_reason": CancelReason.CORPORATE_ACTION}


async def test_a_pending_market_order_on_the_instrument_is_left_alone(
    db_session, redis_client
) -> None:
    """§3.4 says *limit* orders, and that is the right reading rather than a
    narrow one. A limit order names a price, and a split makes that price
    refer to a different share; a market order names no price at all, so the
    open it fills at is already the adjusted one and there is nothing stale
    about it. A queued market buy's reservation carries §4.1's 0.5% buffer on
    the *pre*-split price, so a downward price adjustment leaves it
    over-reserved, never short.
    """
    clock = FakeClock(NOW)
    portfolio = await make_portfolio(db_session, "market@example.com")
    instrument = await make_instrument(db_session, symbol="MKT1", isin="INEMKT1ABCD")
    await make_holding(db_session, portfolio.id, instrument.id)
    order = await _pending_order(
        db_session,
        clock,
        portfolio_id=portfolio.id,
        instrument_id=instrument.id,
        order_type=OrderType.MARKET,
    )
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.SPLIT,
        subject="From Rs 10/- Per Share To Rs 2/- Per Share",
        price_factor=Decimal("0.2"),
    )

    applied = await apply_to_portfolio(
        db_session, clock, action=action, portfolio_id=portfolio.id, redis=redis_client
    )
    await db_session.commit()

    # Stored state before the returned ids, as everywhere else in this
    # section: an empty `cancelled_order_ids` is the weakest of the facts
    # here, and failing on it first would make it the only one reported.
    stored_status = await db_session.scalar(select(Order.status).where(Order.id == order.id))
    assert stored_status == OrderStatus.PENDING
    assert applied.cancelled_order_ids == ()


async def test_only_this_portfolio_and_this_instrument_are_touched(
    db_session, redis_client
) -> None:
    """The two scoping filters, each with a row that would be wrong to move.

    A sibling portfolio holding the same stock is a different application of
    the same action (the sweep's job, one call per portfolio), and a pending
    limit order on an unrelated instrument has nothing to do with this split
    at all.

    **`mine` holds a second, unrelated instrument, and that row is the whole
    reason this test can claim what its name claims.** Review measured the
    gap: with only one holding per portfolio, deleting
    `Holding.instrument_id == instrument_id` from the locked read left all 39
    tests in this file green, because `session.scalar` never had a second row
    to pick the wrong one from -- only `test_invariants.py` caught it. One
    extra holding turns the instrument filter from an unpinned claim into a
    checked one, at the unit level where the applier lives.
    """
    clock = FakeClock(NOW)
    mine = await make_portfolio(db_session, "mine@example.com")
    theirs = await make_portfolio(db_session, "theirs@example.com")
    instrument = await make_instrument(db_session, symbol="SCOPE1", isin="INESCOPE1AB")
    other = await make_instrument(db_session, symbol="SCOPE2", isin="INESCOPE2AB")
    my_holding = await make_holding(db_session, mine.id, instrument.id)
    my_other_holding = await make_holding(db_session, mine.id, other.id)
    their_holding = await make_holding(db_session, theirs.id, instrument.id)
    their_order = await _pending_order(
        db_session,
        clock,
        portfolio_id=theirs.id,
        instrument_id=instrument.id,
        order_type=OrderType.LIMIT,
    )
    my_unrelated_order = await _pending_order(
        db_session,
        clock,
        portfolio_id=mine.id,
        instrument_id=other.id,
        order_type=OrderType.LIMIT,
    )
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.BONUS,
        subject="Bonus 1:1",
        price_factor=Decimal("0.5"),
    )

    applied = await apply_to_portfolio(
        db_session, clock, action=action, portfolio_id=mine.id, redis=redis_client
    )
    await db_session.commit()

    # Stored state before the returned ids, as everywhere else in this
    # section: an empty `cancelled_order_ids` is the weakest of the facts
    # here, and failing on it first would make it the only one reported.
    assert await _stored(db_session, my_holding) == (Decimal("200.00000000"), Decimal("625.0000"))
    # The same portfolio's own other position, on an instrument this action
    # says nothing about. Without the instrument filter the locked read can
    # return this row instead, and then the applier doubles the wrong stock.
    assert await _stored(db_session, my_other_holding) == (
        Decimal("100.00000000"),
        Decimal("1250.0000"),
    )
    assert await _stored(db_session, their_holding) == (
        Decimal("100.00000000"),
        Decimal("1250.0000"),
    )
    for untouched in (their_order, my_unrelated_order):
        status = await db_session.scalar(select(Order.status).where(Order.id == untouched.id))
        assert status == OrderStatus.PENDING
    assert applied.cancelled_order_ids == ()


async def test_a_dividend_cancels_nothing(db_session, redis_client) -> None:
    """§3.4's table puts the cancellation in the split/bonus row only, and a
    dividend genuinely does not invalidate a limit price the way a split does
    -- the share is the same share, and the ex-date drop is an ordinary price
    movement a limit order is *for*. Pinned because "cancel pending orders on
    the instrument" is the easy over-generalisation here.
    """
    clock = FakeClock(NOW)
    portfolio = await make_portfolio(db_session, "divcancel@example.com")
    instrument = await make_instrument(db_session, symbol="DIVC1", isin="INEDIVC1ABC")
    await make_holding(db_session, portfolio.id, instrument.id)
    order = await _pending_order(
        db_session,
        clock,
        portfolio_id=portfolio.id,
        instrument_id=instrument.id,
        order_type=OrderType.LIMIT,
    )
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.DIVIDEND,
        subject="Dividend - Rs 12.50 Per Share",
        dividend_amount=Decimal("12.5000"),
    )

    applied = await apply_to_portfolio(
        db_session, clock, action=action, portfolio_id=portfolio.id, redis=redis_client
    )
    await db_session.commit()

    # Stored state before the returned ids, as everywhere else in this
    # section: an empty `cancelled_order_ids` is the weakest of the facts
    # here, and failing on it first would make it the only one reported.
    status = await db_session.scalar(select(Order.status).where(Order.id == order.id))
    assert status == OrderStatus.PENDING
    assert applied.cancelled_order_ids == ()


async def test_a_suspended_instruments_holding_is_still_adjusted(db_session, redis_client) -> None:
    """A split does not stop because trading did.

    `fire_trigger` and `fill_at_session_open` both return a quiet no-op on
    `instrument.is_suspended` (§4.5: suspended is "not sellable"), and an
    applier written by analogy to them would skip the holding -- while
    `applied_at`, which has no `portfolio_id` and is therefore one global
    stamp, still claimed the action was applied everywhere. Suspension
    governs whether a position can be *traded*, not whether its share count
    is real.
    """
    clock = FakeClock(NOW)
    portfolio = await make_portfolio(db_session, "suspended@example.com")
    instrument = await make_instrument(db_session, symbol="SUSP1", isin="INESUSP1ABC")
    instrument.is_suspended = True
    holding = await make_holding(db_session, portfolio.id, instrument.id)
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.BONUS,
        subject="Bonus 1:1",
        price_factor=Decimal("0.5"),
    )

    await apply_to_portfolio(
        db_session, clock, action=action, portfolio_id=portfolio.id, redis=redis_client
    )
    await db_session.commit()

    assert await _stored(db_session, holding) == (Decimal("200.00000000"), Decimal("625.0000"))


async def test_an_action_carrying_neither_a_factor_nor_an_amount_does_nothing(
    db_session, redis_client
) -> None:
    """`parser.py`'s `OTHER` kind: NCRPS, a buyback, a capital reduction. The
    row exists and will be swept, but it has no §3.4 portfolio effect at all.

    The no-op is uniform across every portfolio -- there is nothing an
    instrument's holdings could differ on -- so it cannot desynchronise the
    global `applied_at` stamp from the holdings that stamp claims to cover,
    which is the one thing a skip inside this function has to be able to say.
    """
    clock = FakeClock(NOW)
    portfolio = await make_portfolio(db_session, "other@example.com")
    instrument = await make_instrument(db_session, symbol="OTH1", isin="INEOTH1ABCD")
    holding = await make_holding(db_session, portfolio.id, instrument.id)
    order = await _pending_order(
        db_session,
        clock,
        portfolio_id=portfolio.id,
        instrument_id=instrument.id,
        order_type=OrderType.LIMIT,
    )
    before = await ledger.balance(db_session, portfolio.id)
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.OTHER,
        subject="Scheme of Arrangement",
    )

    applied = await apply_to_portfolio(
        db_session, clock, action=action, portfolio_id=portfolio.id, redis=redis_client
    )
    await db_session.commit()

    # Stored state before the returned ids, as everywhere else in this
    # section: an empty `cancelled_order_ids` is the weakest of the facts
    # here, and failing on it first would make it the only one reported.
    assert await _stored(db_session, holding) == (Decimal("100.00000000"), Decimal("1250.0000"))
    assert await ledger.balance(db_session, portfolio.id) == before
    status = await db_session.scalar(select(Order.status).where(Order.id == order.id))
    assert status == OrderStatus.PENDING
    assert applied.adjusted is None
    assert applied.dividend is None
    assert applied.cancelled_order_ids == ()


async def test_an_action_linked_to_no_instrument_is_refused(db_session, redis_client) -> None:
    """`corporate_actions.instrument_id` is nullable (ON DELETE SET NULL, and
    the ingest writes NULL for an ISIN this engine does not carry), so a row
    that names no instrument is a real state of that table -- and one no
    portfolio can be adjusted against, since a holding is keyed on an
    instrument id. Refused rather than treated as a no-op: a caller that
    selected such a row has a selection bug, and a silent no-op here is
    exactly how it would then be stamped as applied.
    """
    clock = FakeClock(NOW)
    portfolio = await make_portfolio(db_session, "unlinked@example.com")
    instrument = await make_instrument(db_session, symbol="UNLK1", isin="INEUNLK1ABC")
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.BONUS,
        subject="Bonus 1:1",
        price_factor=Decimal("0.5"),
    )
    action.instrument_id = None
    await db_session.flush()

    with pytest.raises(ValueError, match="no instrument"):
        await apply_to_portfolio(
            db_session, clock, action=action, portfolio_id=portfolio.id, redis=redis_client
        )


async def test_the_adjustment_uses_a_concurrent_fills_committed_quantity(
    db_session, db_sessionmaker, redis_client
) -> None:
    """Ruling 10, as a two-session probe rather than as reasoning.

    `.execution_options(populate_existing=True)` on the locked holding read
    is the one thing in this applier that **no single-transaction test can
    see**, which is exactly why it is the most likely piece of it to be
    deleted by a later reader as noise. Taking a `FOR UPDATE` lock does not
    refresh an instance SQLAlchemy already holds in its identity map: the
    lock succeeds and the ORM hands back the *pre-lock* column values, so
    `qty / factor` is computed from a stale `qty` and written back --
    silently discarding whatever another transaction committed in between.
    Applying twice is detectable; applying once to stale numbers is not.

    Removing that option was mutation 7 of this task's battery and it
    **survived the whole suite**, 45 tests green, before this test existed.
    It fires here: `200.00000000` instead of `400.00000000`, which is a
    hundred shares of a real fill erased.

    The sequence is the one the sweep really runs into. Session A reads
    holdings before it locks anything -- `_apply_corporate_action`'s own
    counter does precisely that, and so does `quote_order` on the
    `place_order` path -- then a user's fill lands and commits in session B,
    and only then does A take its lock. With `expire_on_commit=False`
    (`platform/db.py`) A's copy of that row survives its own commit, so by
    the time A locks it, the object is stale by one fill.
    """
    clock = FakeClock(NOW)
    portfolio = await make_portfolio(db_session, "stale@example.com")
    instrument = await make_instrument(db_session, symbol="STALE1", isin="INESTALE1AB")
    holding = await make_holding(db_session, portfolio.id, instrument.id)  # 100 @ 1250.0000
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.BONUS,
        subject="Bonus 1:1",
        price_factor=Decimal("0.5"),
    )
    await db_session.commit()

    # Session A's pre-lock read: this is what puts the row in A's identity map
    # at 100 shares and makes the staleness reachable at all.
    cached = await holding_for(db_session, portfolio_id=portfolio.id, instrument_id=instrument.id)
    assert cached is not None
    assert cached.qty == Decimal("100.00000000")

    # Session B: a buy of another 100 shares fills and commits, the way any
    # user's order would while a sweep is working through other portfolios.
    async with db_sessionmaker() as other:
        await other.execute(
            update(Holding).where(Holding.id == holding.id).values(qty=Decimal("200"))
        )
        await other.commit()

    await apply_to_portfolio(
        db_session, clock, action=action, portfolio_id=portfolio.id, redis=redis_client
    )
    await db_session.commit()

    # 200 shares doubled, not the 100 session A still had in hand.
    assert await _stored(db_session, holding) == (Decimal("400.00000000"), Decimal("625.0000"))


async def test_the_adjustment_uses_a_concurrent_plan_edits_committed_figures(
    db_session, db_sessionmaker, redis_client
) -> None:
    """The sibling of the probe above, for the `ExitPlan` row -- and the one
    that pins the argument this applier won against Ruling 9.

    Ruling 9 said a `FOR UPDATE` on the plan row did not belong inside this
    already-locked transaction. The reason it does is that **`set_plan` takes
    no portfolio lock at all** -- `put_exit_plan` (`routes.py`) reaches it
    through `get_portfolio` and `_holding_or_404`, both unlocked reads -- so
    the portfolio lock this applier holds does *not* serialise a concurrent
    `PUT /exit-plan` against it. The plan lock plus `populate_existing` is
    doing work no other lock in the chain can do.

    Review measured that neither half had any cover: removing
    `populate_existing` from the plan read left **103 tests green** across
    `test_corporate_actions.py`, `test_invariants.py`, `test_exit_plans.py`
    and `test_triggers.py`. This is that gap closed, on the same shape as the
    holding probe: session A has the plan in its identity map, session B
    commits the user's new figures, and A must adjust the **new** stop and
    target rather than a scaled copy of the ones it still had in hand.

    Stale would be far worse than wrong-by-a-rounding. The user moved their
    stop from ₹1,200 to ₹1,000 and would end up protected at **₹400.00**
    (₹1,200 x 1/3, aligned) instead of **₹333.30** (₹1,000 x 1/3, aligned) --
    a stop 20% higher than they asked for, on a position that just tripled,
    firing on an ordinary day's move.

    **The residual this probe cannot close, stated rather than left to be
    discovered.** The lock serialises a concurrent *update* of an existing
    plan row, because that is a row to lock. It cannot serialise a concurrent
    `set_plan` **INSERT** when the holding has no plan at read time: there is
    no row, `FOR UPDATE` locks nothing, and the unique constraint on
    `holding_id` settles the race afterwards. That case is benign **on the
    expected timeline** -- the plan the user creates is written against the
    post-split price they are looking at, so it needs no adjustment -- but
    note that this half rests on what the UI is showing, not on a mechanism:
    a user looking at unadjusted figures between the 07:30 ingest and the
    09:17 open would create a pre-split plan on a post-split position. Narrow
    window, and either way it is the boundary of the guarantee rather than
    part of it.
    """
    clock = FakeClock(NOW)
    portfolio = await make_portfolio(db_session, "staleplan@example.com")
    instrument = await make_instrument(db_session, symbol="STPLAN1", isin="INESTPLN1AB")
    holding = await make_holding(db_session, portfolio.id, instrument.id)  # 100 @ 1250.0000
    plan = await _plan_on(
        db_session, holding, stop_loss=Decimal("1200.0000"), target=Decimal("1600.0000")
    )
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.BONUS,
        subject="Bonus 2:1",
        price_factor=Decimal("0.3333333333"),
    )
    await db_session.commit()

    # Session A's pre-lock read of the plan: this is what puts the row in A's
    # identity map at the old figures and makes the staleness reachable.
    cached = await exit_plans.get_plan(db_session, holding_id=holding.id)
    assert cached is not None
    assert (cached.stop_loss, cached.target) == (Decimal("1200.0000"), Decimal("1600.0000"))

    # Session B: the user moves their stop and target through
    # `PUT /exit-plan`, which holds no portfolio lock and so is not blocked by
    # the one this applier is about to take.
    async with db_sessionmaker() as other:
        await other.execute(
            update(ExitPlan)
            .where(ExitPlan.id == plan.id)
            .values(stop_loss=Decimal("1000.0000"), target=Decimal("1400.0000"))
        )
        await other.commit()

    await apply_to_portfolio(
        db_session, clock, action=action, portfolio_id=portfolio.id, redis=redis_client
    )
    await db_session.commit()

    # 1000.0000 x 1/3 = 333.3333 (4dp) -> DOWN to the tick -> 333.30.
    # 1400.0000 x 1/3 = 466.6667 (4dp) -> UP   to the tick -> 466.70.
    # The stale pair would be 400.0000 / 533.3500, neither of which is a
    # figure the user ever chose.
    assert await _stored_plan(db_session, plan) == (Decimal("333.3000"), Decimal("466.7000"))


async def test_the_plan_row_is_locked_against_a_concurrent_edit(
    db_session, db_sessionmaker, redis_client
) -> None:
    """The other half of the plan read: the lock itself, not the refresh.

    `populate_existing` is what makes an *already committed* edit visible.
    The `FOR UPDATE` does something different and narrower: it makes the
    applier block **before it reads the figures** it is about to scale, so it
    can never compute from values a concurrent writer is in the middle of
    replacing. `set_plan` takes its own `FOR UPDATE` on this row, so with
    both in place the two serialise at the read; and the portfolio lock
    cannot stand in, because `set_plan` does not take one.

    Proved with Postgres's own `lock_timeout` rather than by cancelling a
    task: session B holds the plan row locked and uncommitted, and session A
    is given 250ms to acquire it. A statement-level timeout is deterministic
    and leaves the session in the ordinary "statement failed, roll back"
    state; cancelling an in-flight asyncpg operation does not. asyncpg raises
    `LockNotAvailableError`, which SQLAlchemy's asyncpg dialect wraps as a
    plain `DBAPIError` (not `OperationalError`).

    **The assertion is on *which statement* blocked, and that is the whole
    test -- measured, after the obvious version of it failed to fire.**
    Asserting only that a lock timeout happened passes with the
    `.with_for_update()` deleted: Postgres takes a row lock at `UPDATE` time
    regardless, so the applier still blocks, just one statement later. The
    instrumented run named it --
    `UPDATE exit_plans SET stop_loss=$1, target=$2 WHERE exit_plans.id = $3`
    -- which is the same shadowing shape Task 3 hit, where an earlier
    predicate discarded the row a later one was supposed to be tested on.

    And the difference between the two statements is exactly the harm. Blocked
    at the **SELECT**, the applier waits, then reads the user's new stop and
    scales that. Blocked at the **UPDATE**, it has already read the old stop,
    already computed from it, and waits only to overwrite the user's
    committed edit with a scaled copy of the figure they replaced -- a lost
    update, with the lock *appearing* to have done its job.
    """
    clock = FakeClock(NOW)
    portfolio = await make_portfolio(db_session, "planlock@example.com")
    instrument = await make_instrument(db_session, symbol="PLOCK1", isin="INEPLOCK1AB")
    holding = await make_holding(db_session, portfolio.id, instrument.id)
    plan = await _plan_on(
        db_session, holding, stop_loss=Decimal("1200.0000"), target=Decimal("1600.0000")
    )
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.BONUS,
        subject="Bonus 1:1",
        price_factor=Decimal("0.5"),
    )
    await db_session.commit()

    async with db_sessionmaker() as blocker:
        # Only the plan row, deliberately: the portfolio and the holding are
        # left free, so the single row session A can block on is this one.
        await blocker.execute(select(ExitPlan.id).where(ExitPlan.id == plan.id).with_for_update())
        await db_session.execute(text("SET LOCAL lock_timeout = '250ms'"))
        with pytest.raises(DBAPIError, match="lock timeout") as excinfo:
            await apply_to_portfolio(
                db_session, clock, action=action, portfolio_id=portfolio.id, redis=redis_client
            )
        blocked = excinfo.value.statement
        assert blocked is not None
        # The *read* is what waited, not the later write. Delete
        # `.with_for_update()` from the plan read and this becomes
        # `UPDATE exit_plans SET ...`, which is the lost-update shape the
        # docstring describes.
        assert blocked.strip().upper().startswith("SELECT"), blocked
        assert "exit_plans" in blocked
        assert "FOR UPDATE" in blocked.upper()
        await db_session.rollback()
        await blocker.rollback()


async def test_two_pending_limit_orders_are_both_cancelled(db_session, redis_client) -> None:
    """The cancellation loop with more than one order in it, which every other
    test in this file leaves unexercised.

    With one order the loop body runs exactly once, so nothing covers a
    `break` written where `continue` belongs, a loop that stops after the
    first cancellation, or the `except OrderNotCancellable: continue` arm's
    position in it. Two orders is the cheapest shape that does.

    It is also the shape the forced commit is least tidy in: `cancel_order`
    commits per call, so these two cancellations land in *two* transactions,
    and a failure between them leaves the first cancelled and the second
    pending with its cash still reserved. That is a real partial state (it is
    written up in `apply_to_portfolio`'s docstring); what this test pins is
    that the ordinary path gets through all of them.
    """
    clock = FakeClock(_BEFORE_OPEN)
    portfolio = await make_portfolio(db_session, "twoorders@example.com")
    instrument = await make_instrument(db_session, symbol="TWO1", isin="INETWO1ABCD")
    await make_holding(db_session, portfolio.id, instrument.id)
    first = await _pending_order(
        db_session,
        clock,
        portfolio_id=portfolio.id,
        instrument_id=instrument.id,
        order_type=OrderType.LIMIT,
        reserved=Decimal("10050.00"),
    )
    second = await _pending_order(
        db_session,
        clock,
        portfolio_id=portfolio.id,
        instrument_id=instrument.id,
        order_type=OrderType.LIMIT,
        reserved=Decimal("20100.00"),
    )
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.SPLIT,
        subject="From Rs 10/- Per Share To Rs 2/- Per Share",
        price_factor=Decimal("0.2"),
    )

    applied = await apply_to_portfolio(
        db_session, clock, action=action, portfolio_id=portfolio.id, redis=redis_client
    )
    await db_session.commit()

    statuses = list(
        await db_session.scalars(
            select(Order.status).where(Order.id.in_([first.id, second.id])).order_by(Order.id)
        )
    )
    assert statuses == [OrderStatus.CANCELLED, OrderStatus.CANCELLED]
    # Both reservations back, not just the first -- the fact a loop that
    # stopped early would get wrong in the one place a user can see it.
    assert await ledger.balance(db_session, portfolio.id) == STARTING_CAPITAL
    # In id order, which is what `.order_by(Order.id)` on the batch read is
    # for: oldest order cancelled first, as `reset_portfolio` does it.
    assert applied.cancelled_order_ids == (first.id, second.id)


async def test_a_bonus_makes_a_fractional_position_that_still_exits_in_full(
    db_session, redis_client
) -> None:
    """Ruling 14: `adjust()` on a `Bonus 1:3` (factor 0.75) turns 100 shares
    into `133.33333333`, and that is intended -- `holdings.qty` is
    NUMERIC(18,8), §4.1's "Integer >= 1" binds *user-placed order quantity*
    where it is written, and this project must stay open to crypto, where
    holdings are fractional by nature.

    **But M2e makes a new path reachable and this is it.** `fire_trigger`
    places its exit with `qty=holding.qty`, and §4.1's integer check lives on
    the `place_order` path, not in `fire_trigger`. Before this milestone a
    fractional holding could not exist, because fills only ever add integer
    quantities -- so no test has ever driven an engine-placed sell of a
    fraction of a share through `execute_fill`'s charge, cash and holding
    arithmetic. This drives the whole path: bonus, then stop, then full exit.
    """
    clock = FakeClock(NOW)
    portfolio = await make_portfolio(db_session, "fractional@example.com")
    instrument = await make_instrument(db_session, symbol="FRAC1", isin="INEFRAC1ABC")
    holding = await make_holding(db_session, portfolio.id, instrument.id)  # 100 @ 1250.0000
    plan = await _plan_on(db_session, holding, stop_loss=Decimal("1200.0000"), target=None)
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.BONUS,
        subject="Bonus 1:3",
        price_factor=Decimal("0.75"),
    )

    await apply_to_portfolio(
        db_session, clock, action=action, portfolio_id=portfolio.id, redis=redis_client
    )
    await db_session.commit()

    # 100 / 0.75 = 133.333... -> 133.33333333 at qty's own 8dp; the stop
    # scales to 900.0000, which is already on the five-paise tick.
    assert await _stored(db_session, holding) == (Decimal("133.33333333"), Decimal("937.5000"))
    assert await _stored_plan(db_session, plan) == (Decimal("900.0000"), None)

    decision = evaluate_tick(plan, ltp=Decimal("900.00"))
    assert decision is not None
    order = await fire_trigger(
        db_session,
        clock,
        plan=plan,
        decision=decision,
        data_quality=DataQuality.LIVE,
        redis=redis_client,
    )

    assert order is not None
    assert order.qty == Decimal("133.33333333")
    assert order.status == OrderStatus.FILLED
    # The whole position, to the last satoshi-scale fraction of a share.
    assert await _stored(db_session, holding) == (Decimal("0.00000000"), Decimal("0.0000"))
    assert await exit_plans.get_plan(db_session, holding_id=holding.id) is None


# --- Applied exactly once, under concurrency -------------------------------
#
# The whole point of a once-only gate. A split applied twice quadruples a
# position; a dividend paid twice credits money that does not exist, and cash
# is derived by summing `cash_ledger`, so a duplicate credit is
# indistinguishable from real money the moment it lands.


async def _applications(db_session, action: CorporateAction) -> list[int]:
    """Which portfolios this action is recorded against, in id order.

    The gate's own state, asserted as a *list* rather than a count so a test
    fails on which portfolio is recorded and not merely on how many are --
    `[]` against `[7]` and `[7]` against `[7, 8]` are different faults, and
    the second is the one a gate keyed too broadly produces.
    """
    return list(
        await db_session.scalars(
            select(CorporateActionApplication.portfolio_id)
            .where(CorporateActionApplication.corporate_action_id == action.id)
            .order_by(CorporateActionApplication.portfolio_id)
        )
    )


async def test_applying_the_same_split_twice_adjusts_the_holding_once(
    db_session, redis_client
) -> None:
    """The simplest shape of the fault, and the one that is invisible after it
    happens: 100 shares at a factor of 0.2 is 500 shares at ₹250, and applying
    the same row twice makes it 2,500 at ₹50 with nothing in the schema or the
    numbers afterwards to say which it was.
    """
    clock = FakeClock(NOW)
    portfolio = await make_portfolio(db_session, "twice@example.com")
    instrument = await make_instrument(db_session, symbol="TWICE1", isin="INETWICE1AB")
    holding = await make_holding(db_session, portfolio.id, instrument.id)  # 100 @ 1250.0000
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.SPLIT,
        subject="From Rs 10/- Per Share To Rs 2/- Per Share",
        price_factor=Decimal("0.2"),
    )

    first = await apply_to_portfolio(
        db_session, clock, action=action, portfolio_id=portfolio.id, redis=redis_client
    )
    await db_session.commit()
    second = await apply_to_portfolio(
        db_session, clock, action=action, portfolio_id=portfolio.id, redis=redis_client
    )
    await db_session.commit()

    assert await _stored(db_session, holding) == (Decimal("500.00000000"), Decimal("250.0000"))
    # One record, for this portfolio, written by the first pass.
    assert await _applications(db_session, action) == [portfolio.id]
    # Timed by §2.4's injected clock, not the wall clock. Nothing reads this
    # column back today, which is exactly why it is asserted here: a
    # `datetime.now(UTC)` in the gate would otherwise be invisible until
    # whatever reconciliation first trusts the figure.
    assert (
        await db_session.scalar(
            select(CorporateActionApplication.applied_at).where(
                CorporateActionApplication.corporate_action_id == action.id
            )
        )
        == clock.now()
    )
    assert (first.already_applied, second.already_applied) == (False, True)
    # Reported last, because it is the weakest of the three facts: the second
    # pass did no arithmetic at all, which the stored qty above already says.
    assert second.adjusted is None


async def test_applying_the_same_dividend_twice_credits_once(db_session, redis_client) -> None:
    """₹12.50 a share on 100 shares is ₹1,250.00 -- once.

    The ledger row is asserted before the balance, which is the house order in
    this file: cash is derived by summing `cash_ledger`, so two rows and one
    row of twice the value produce the same balance, and the row count is the
    only thing that says which happened.
    """
    clock = FakeClock(NOW)
    portfolio = await make_portfolio(db_session, "divtwice@example.com")
    instrument = await make_instrument(db_session, symbol="DIVTW1", isin="INEDIVTW1AB")
    await make_holding(db_session, portfolio.id, instrument.id)  # 100 @ 1250.0000
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.DIVIDEND,
        subject="Dividend - Rs 12.50 Per Share",
        dividend_amount=Decimal("12.5000"),
    )

    await apply_to_portfolio(
        db_session, clock, action=action, portfolio_id=portfolio.id, redis=redis_client
    )
    await db_session.commit()
    await apply_to_portfolio(
        db_session, clock, action=action, portfolio_id=portfolio.id, redis=redis_client
    )
    await db_session.commit()

    credits = list(
        await db_session.scalars(
            select(CashLedgerEntry.amount).where(
                CashLedgerEntry.portfolio_id == portfolio.id,
                CashLedgerEntry.type == LedgerType.DIVIDEND,
            )
        )
    )
    assert credits == [Decimal("1250.00")]
    assert await ledger.balance(db_session, portfolio.id) == STARTING_CAPITAL + Decimal("1250.00")
    assert await _applications(db_session, action) == [portfolio.id]


async def test_two_concurrent_appliers_in_separate_sessions_apply_once(
    db_session, db_sessionmaker, redis_client
) -> None:
    """Two appliers racing on one portfolio, each in its own session and its
    own transaction, as two overlapping sweep processes would be.

    The portfolio lock serialises them -- which is exactly why this test is
    not sufficient on its own and why the forced-commit probe below exists.
    Serialised is not the same as gated: without a gate the second applier
    simply waits its turn and then scales the *already scaled* holding, which
    is how a lock-only design produces 2,500 shares with no error anywhere.
    """
    portfolio = await make_portfolio(db_session, "race@example.com")
    instrument = await make_instrument(db_session, symbol="RACE1", isin="INERACE1ABC")
    holding = await make_holding(db_session, portfolio.id, instrument.id)  # 100 @ 1250.0000
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.SPLIT,
        subject="From Rs 10/- Per Share To Rs 2/- Per Share",
        price_factor=Decimal("0.2"),
    )
    await db_session.commit()

    async def race() -> Application:
        async with db_sessionmaker() as session:
            mine = await session.get(CorporateAction, action.id)
            assert mine is not None
            applied = await apply_to_portfolio(
                session,
                FakeClock(NOW),
                action=mine,
                portfolio_id=portfolio.id,
                redis=redis_client,
            )
            await session.commit()
            return applied

    both = await asyncio.gather(race(), race())

    assert await _stored(db_session, holding) == (Decimal("500.00000000"), Decimal("250.0000"))
    assert await _applications(db_session, action) == [portfolio.id]
    # Exactly one claimer, whichever of the two won the lock.
    assert sorted(applied.already_applied for applied in both) == [False, True]


async def test_a_second_portfolio_is_not_blocked_by_the_first_portfolios_application(
    db_session, redis_client
) -> None:
    """The reason the gate cannot be keyed on the action alone, which is the
    whole of why `corporate_actions.applied_at` cannot be it.

    Two portfolios hold the same stock through the same split. Key the record
    on `corporate_action_id` by itself -- which is the shape `applied_at`
    forces, since `corporate_actions` has no `portfolio_id` -- and the second
    portfolio is skipped the instant the first one finishes, leaving it
    unadjusted behind a marker that says otherwise.
    """
    clock = FakeClock(NOW)
    first = await make_portfolio(db_session, "firstpf@example.com")
    second = await make_portfolio(db_session, "secondpf@example.com")
    instrument = await make_instrument(db_session, symbol="BOTH1", isin="INEBOTH1ABC")
    first_holding = await make_holding(db_session, first.id, instrument.id)
    second_holding = await make_holding(db_session, second.id, instrument.id)
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.SPLIT,
        subject="From Rs 10/- Per Share To Rs 2/- Per Share",
        price_factor=Decimal("0.2"),
    )

    await apply_to_portfolio(
        db_session, clock, action=action, portfolio_id=first.id, redis=redis_client
    )
    await db_session.commit()
    await apply_to_portfolio(
        db_session, clock, action=action, portfolio_id=second.id, redis=redis_client
    )
    await db_session.commit()

    assert await _stored(db_session, first_holding) == (
        Decimal("500.00000000"),
        Decimal("250.0000"),
    )
    assert await _stored(db_session, second_holding) == (
        Decimal("500.00000000"),
        Decimal("250.0000"),
    )
    # Two records for one action, which is the shape `applied_at` cannot have.
    assert await _applications(db_session, action) == sorted([first.id, second.id])


async def test_a_re_run_does_not_credit_a_dividend_on_shares_bought_afterwards(
    db_session, redis_client
) -> None:
    """Why an application that credited nothing is still recorded.

    The portfolio held nothing at the ex-date, so the first pass writes no
    ledger row -- there is no entitlement and a ₹0.00 `dividend` line would
    say something untrue. Then the user buys 100 shares. A re-run that gated
    on "is there a dividend row for this action?" would see none, decide the
    dividend was never paid, and credit ₹1,250 against a position bought
    *after* the ex-date -- money the portfolio was never entitled to, in the
    one column a user audits.

    So the record is of the application, not of its effect: "nothing was due"
    is a result, and it is as final as a credit.
    """
    clock = FakeClock(NOW)
    portfolio = await make_portfolio(db_session, "boughtlater@example.com")
    instrument = await make_instrument(db_session, symbol="LATER1", isin="INELATER1AB")
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.DIVIDEND,
        subject="Dividend - Rs 12.50 Per Share",
        dividend_amount=Decimal("12.5000"),
    )

    await apply_to_portfolio(
        db_session, clock, action=action, portfolio_id=portfolio.id, redis=redis_client
    )
    await db_session.commit()

    # The buy that makes the re-run dangerous: a real position, held now, that
    # did not exist at the ex-date.
    await make_holding(db_session, portfolio.id, instrument.id)  # 100 @ 1250.0000
    await db_session.commit()

    await apply_to_portfolio(
        db_session, clock, action=action, portfolio_id=portfolio.id, redis=redis_client
    )
    await db_session.commit()

    assert (
        await db_session.scalar(
            select(CashLedgerEntry.id).where(
                CashLedgerEntry.portfolio_id == portfolio.id,
                CashLedgerEntry.type == LedgerType.DIVIDEND,
            )
        )
        is None
    )
    assert await ledger.balance(db_session, portfolio.id) == STARTING_CAPITAL
    # Recorded by the first pass even though it credited nothing: that record
    # is the only thing standing between the position above and ₹1,250 it was
    # never entitled to.
    assert await _applications(db_session, action) == [portfolio.id]


class _CancellationFailed(Exception):
    """A fault injected between two `cancel_order` calls, which is the one
    place an application can genuinely land in halves."""


async def test_a_re_run_repairs_the_order_a_partial_application_left_pending(
    db_session, db_sessionmaker, redis_client, monkeypatch
) -> None:
    """The partial-application path, measured, then re-run.

    `cancel_order` commits (`orders.py`), so with two pending limit orders an
    application lands in two transactions and a failure between them is
    durable: the holding is scaled and committed, order 1 is cancelled, order
    2 is still pending with its cash reserved, and **nothing anywhere records
    that it was partial.** This is the state Task 4 measured and documented.

    What the gate decides is what a re-run does with it, and the two halves
    want opposite treatment:

    * the holding has already been scaled, and scaling it again is the
      unrecoverable fault this task exists to prevent -- so the gate must
      refuse it;
    * order 2 is still priced in pre-adjustment rupees, and cancelling an
      order that is already cancelled is impossible rather than harmful
      (`cancel_order` raises `OrderNotCancellable`, which the loop catches) --
      so the cancellation is **outside** the gate and a re-run repairs it.

    Gate the cancellation too and this test's second half leaves order 2
    pending forever with ₹20,100 of the user's cash reserved against a price
    that no longer refers to anything.
    """
    clock = FakeClock(_BEFORE_OPEN)
    portfolio = await make_portfolio(db_session, "partial@example.com")
    instrument = await make_instrument(db_session, symbol="PART1", isin="INEPART1ABC")
    holding = await make_holding(db_session, portfolio.id, instrument.id)  # 100 @ 1250.0000
    first = await _pending_order(
        db_session,
        clock,
        portfolio_id=portfolio.id,
        instrument_id=instrument.id,
        order_type=OrderType.LIMIT,
        reserved=Decimal("10050.00"),
    )
    second = await _pending_order(
        db_session,
        clock,
        portfolio_id=portfolio.id,
        instrument_id=instrument.id,
        order_type=OrderType.LIMIT,
        reserved=Decimal("20100.00"),
    )
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.SPLIT,
        subject="From Rs 10/- Per Share To Rs 2/- Per Share",
        price_factor=Decimal("0.2"),
    )
    await db_session.commit()
    # Captured before the injected failure: the rollback below expires every
    # object this session holds, so an `.id` read afterwards would be a lazy
    # load from a sync context (`MissingGreenlet`) rather than a test failure.
    portfolio_id, holding_id, action_id = portfolio.id, holding.id, action.id
    first_id, second_id = first.id, second.id

    real_cancel = corporate_actions.cancel_order
    calls: list[int] = []

    async def flaky_cancel(session, clock_, *, order, redis, reason=None):
        calls.append(order.id)
        if len(calls) > 1:
            raise _CancellationFailed(f"injected failure cancelling order {order.id}")
        return await real_cancel(session, clock_, order=order, redis=redis, reason=reason)

    # Patched on the module attribute the applier resolves at call time, not
    # on a statement count inside `_cancel_pending_limit_orders`: this stays
    # honest the next time that function gains a query.
    monkeypatch.setattr(corporate_actions, "cancel_order", flaky_cancel)
    with pytest.raises(_CancellationFailed):
        await apply_to_portfolio(
            db_session, clock, action=action, portfolio_id=portfolio_id, redis=redis_client
        )
    await db_session.rollback()
    monkeypatch.undo()
    assert calls == [first_id, second_id]

    # The measured partial state, read through a *second* session so that
    # "durable" means committed rather than merely present in the identity
    # map of the session that wrote it.
    async with db_sessionmaker() as observer:
        assert (
            await observer.scalar(select(Holding.qty).where(Holding.id == holding_id))
        ) == Decimal("500.00000000")
        assert list(
            await observer.scalars(
                select(Order.status).where(Order.id.in_([first_id, second_id])).order_by(Order.id)
            )
        ) == [OrderStatus.CANCELLED, OrderStatus.PENDING]
        assert (
            await observer.scalar(
                select(CorporateAction.applied_at).where(CorporateAction.id == action_id)
            )
        ) is None
        # The record is durable too, and by the same commit: this is what
        # makes the re-run below a repair rather than a second application.
        assert list(
            await observer.scalars(
                select(CorporateActionApplication.portfolio_id).where(
                    CorporateActionApplication.corporate_action_id == action_id
                )
            )
        ) == [portfolio_id]

    # The re-run re-selects its rows, which is what a second sweep pass does
    # and what this session has to do anyway after the rollback.
    rerun_action = await db_session.get(CorporateAction, action_id)
    assert rerun_action is not None
    applied = await apply_to_portfolio(
        db_session, clock, action=rerun_action, portfolio_id=portfolio_id, redis=redis_client
    )
    await db_session.commit()

    # Not compounded: 500, not 2,500.
    assert (
        await db_session.execute(
            select(Holding.qty, Holding.avg_cost).where(Holding.id == holding_id)
        )
    ).one() == (Decimal("500.00000000"), Decimal("250.0000"))
    # And repaired: order 2 cancelled and its ₹20,100 back.
    assert list(
        await db_session.scalars(
            select(Order.status).where(Order.id.in_([first_id, second_id])).order_by(Order.id)
        )
    ) == [OrderStatus.CANCELLED, OrderStatus.CANCELLED]
    assert await ledger.balance(db_session, portfolio_id) == STARTING_CAPITAL
    assert applied.cancelled_order_ids == (second_id,)
    assert applied.adjusted is None
    assert applied.already_applied is True


async def test_the_record_outlives_the_commit_the_cancellation_forces(
    db_session, db_sessionmaker, redis_client, monkeypatch
) -> None:
    """The probe that decides the mechanism, and the one no single-transaction
    guard can pass.

    `cancel_order` commits, and that commit **releases the portfolio lock**
    this applier took as its first statement. So there is a real window,
    inside one application, where a second applier can acquire the portfolio
    lock and walk the same path -- and the only thing standing in front of it
    is whatever the first applier has already made *durable*.

    A `SELECT ... FOR UPDATE` on the `corporate_actions` row -- the plan's
    other candidate -- is released by that same commit and leaves nothing
    behind, so the second applier takes it unopposed and scales the holding
    again. A record committed by that commit does not.

    The second session is given a 250ms `lock_timeout` deliberately: it is far
    more than enough when the lock is free, and nowhere near enough if the
    first applier still held it. So this probe also *proves* the window it
    claims to exploit, rather than assuming the commit dropped the lock.
    """
    clock = FakeClock(_BEFORE_OPEN)
    portfolio = await make_portfolio(db_session, "window@example.com")
    instrument = await make_instrument(db_session, symbol="WIND1", isin="INEWIND1ABC")
    holding = await make_holding(db_session, portfolio.id, instrument.id)  # 100 @ 1250.0000
    await _pending_order(
        db_session,
        clock,
        portfolio_id=portfolio.id,
        instrument_id=instrument.id,
        order_type=OrderType.LIMIT,
        reserved=Decimal("10050.00"),
    )
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.SPLIT,
        subject="From Rs 10/- Per Share To Rs 2/- Per Share",
        price_factor=Decimal("0.2"),
    )
    await db_session.commit()

    real_cancel = corporate_actions.cancel_order
    second: dict[str, Application] = {}

    async def cancel_then_let_the_second_applier_in(session, clock_, *, order, redis, reason=None):
        cancelled = await real_cancel(session, clock_, order=order, redis=redis, reason=reason)
        async with db_sessionmaker() as other:
            await other.execute(text("SET LOCAL lock_timeout = '250ms'"))
            mine = await other.get(CorporateAction, action.id)
            assert mine is not None
            second["applied"] = await apply_to_portfolio(
                other, FakeClock(_BEFORE_OPEN), action=mine, portfolio_id=portfolio.id, redis=redis
            )
            await other.commit()
        return cancelled

    monkeypatch.setattr(corporate_actions, "cancel_order", cancel_then_let_the_second_applier_in)
    await apply_to_portfolio(
        db_session, clock, action=action, portfolio_id=portfolio.id, redis=redis_client
    )
    await db_session.commit()
    monkeypatch.undo()

    # One application, from two appliers that were never serialised by a lock.
    assert await _stored(db_session, holding) == (Decimal("500.00000000"), Decimal("250.0000"))
    assert await _applications(db_session, action) == [portfolio.id]
    assert second["applied"].already_applied is True
    assert second["applied"].adjusted is None


async def test_an_action_nothing_can_act_on_records_no_application(
    db_session, redis_client
) -> None:
    """`ActionKind.OTHER` is a third table state §3.4's two-row table does not
    cover -- `parser.py` writes it with neither a factor nor an amount (NCRPS,
    a buyback, a capital reduction) and those rows are in the table today.

    It is a no-op, and **the no-op must not be recorded.** A recorded
    application is permanent and the gate cites it forever, while
    `price_factor` and `dividend_amount` are plain nullable columns with no
    CHECK constraint behind them (alembic 0006) -- a corrected ingest or a
    manual fix can fill one in. Record the no-op and the corrected row is
    refused on the strength of an application that did nothing at all.
    """
    clock = FakeClock(NOW)
    portfolio = await make_portfolio(db_session, "other@example.com")
    instrument = await make_instrument(db_session, symbol="OTHER1", isin="INEOTHER1AB")
    holding = await make_holding(db_session, portfolio.id, instrument.id)
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.OTHER,
        subject="Scheme of Arrangement",
    )

    applied = await apply_to_portfolio(
        db_session, clock, action=action, portfolio_id=portfolio.id, redis=redis_client
    )
    await db_session.commit()

    assert await _applications(db_session, action) == []
    assert await _stored(db_session, holding) == (Decimal("100.00000000"), Decimal("1250.0000"))
    # `attempted=False`: the gate below is never even reached for a row with
    # neither a factor nor an amount -- see `Application`'s docstring.
    assert applied == Application(attempted=False)


async def test_a_corrected_action_can_still_be_applied(db_session, redis_client) -> None:
    """The cost of recording a no-op, as its own test rather than as the
    second half of the one above.

    Split deliberately: a sabotage that records the `OTHER` no-op fails the
    test above on `[1] == []`, which names the *rule* but not the harm. This
    one names the harm -- the same row, given the factor it should have had,
    is refused forever on the strength of an application that did nothing --
    and fails on `100` where `500` is owed, which is a share count a user
    would see.

    The scenario is not hypothetical. `alembic 0006` puts no CHECK constraint
    on `price_factor`/`dividend_amount` (both are plain nullable NUMERICs), so
    a row's shape is a `parser.py` guarantee rather than a schema one, and a
    corrected ingest or a manual fix can turn an `OTHER` row into a split.
    """
    clock = FakeClock(NOW)
    portfolio = await make_portfolio(db_session, "corrected@example.com")
    instrument = await make_instrument(db_session, symbol="CORR1", isin="INECORR1ABC")
    holding = await make_holding(db_session, portfolio.id, instrument.id)
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.OTHER,
        subject="From Rs 10/- Per Share To Rs 2/- Per Share",
    )
    await apply_to_portfolio(
        db_session, clock, action=action, portfolio_id=portfolio.id, redis=redis_client
    )
    await db_session.commit()

    # The correction: the factor this row should have carried all along.
    action.price_factor = Decimal("0.2")
    await db_session.flush()
    await apply_to_portfolio(
        db_session, clock, action=action, portfolio_id=portfolio.id, redis=redis_client
    )
    await db_session.commit()

    assert await _stored(db_session, holding) == (Decimal("500.00000000"), Decimal("250.0000"))
    assert await _applications(db_session, action) == [portfolio.id]


async def test_a_deleted_portfolio_records_no_application(db_session, redis_client) -> None:
    """The portfolio-missing exit sits *before* the gate, and this pins that
    ordering rather than the exit itself (which Task 4 already covers).

    `corporate_action_applications.portfolio_id` has a foreign key, so a
    record for a portfolio that no longer exists cannot be written at all --
    the question is only whether the attempt raises `IntegrityError` into a
    sweep that was doing nothing wrong, or whether the quiet exit comes first.
    It comes first.
    """
    clock = FakeClock(NOW)
    portfolio = await make_portfolio(db_session, "deleted@example.com")
    instrument = await make_instrument(db_session, symbol="GONE1", isin="INEGONE1ABC")
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.SPLIT,
        subject="From Rs 10/- Per Share To Rs 2/- Per Share",
        price_factor=Decimal("0.2"),
    )
    portfolio_id = portfolio.id
    await db_session.commit()
    await db_session.execute(delete(Portfolio).where(Portfolio.id == portfolio_id))
    await db_session.commit()

    applied = await apply_to_portfolio(
        db_session, clock, action=action, portfolio_id=portfolio_id, redis=redis_client
    )
    await db_session.commit()

    # `attempted=False`: the gate below is never even reached for a
    # portfolio that no longer exists -- see `Application`'s docstring.
    assert applied == Application(attempted=False)
    assert await _applications(db_session, action) == []


async def test_an_order_placed_after_the_application_survives_a_re_run(
    db_session, redis_client
) -> None:
    """The cancellation is outside the gate, and this is the fence that makes
    that safe rather than merely self-healing.

    `cancel_order`'s idempotency covers re-cancelling **the same** order: it
    re-reads `FOR UPDATE` and raises before any write on anything not
    `PENDING`. It says nothing about the **first** cancellation of a
    *different* order that did not exist when the action was applied -- and a
    re-run is invited at any later time, so that order is an ordinary one a
    user placed at post-split prices with nothing stale about it.

    Measured as a real bug before `_cancel_pending_limit_orders` took
    `applied_at`: the re-run returned `already_applied=True`, cancelled the
    day-old order and released its ₹20,100. The fence is
    `Order.placed_at <= applied_at`, which admits everything on a first
    application (the record carries that same instant) and only the earlier
    pass's leftovers on a re-run.

    **The re-run is driven with a clock two days on, and that is the
    assertion rather than scene-setting.** Fencing on `clock.now()` instead of
    on the *recorded* `applied_at` is the obvious wrong implementation, and
    with both passes on one `FakeClock(NOW)` the two are the same instant --
    measured: that sabotage passed all 56 tests in this file. Advancing the
    clock is what separates them, because only the recorded time still sits
    before the order. It is also what a re-run really looks like: a later
    pass, reading an earlier application's record.
    """
    clock = FakeClock(NOW)
    portfolio = await make_portfolio(db_session, "afterwards@example.com")
    instrument = await make_instrument(db_session, symbol="AFTER1", isin="INEAFTER1AB")
    holding = await make_holding(db_session, portfolio.id, instrument.id)  # 100 @ 1250.0000
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.SPLIT,
        subject="From Rs 10/- Per Share To Rs 2/- Per Share",
        price_factor=Decimal("0.2"),
    )

    # A clean first application: nothing pending, nothing to cancel.
    first = await apply_to_portfolio(
        db_session, clock, action=action, portfolio_id=portfolio.id, redis=redis_client
    )
    await db_session.commit()
    assert first.cancelled_order_ids == ()
    assert await _stored(db_session, holding) == (Decimal("500.00000000"), Decimal("250.0000"))

    # A day later the user places an ordinary limit order, priced against the
    # post-split share count they can see.
    later = await _pending_order(
        db_session,
        FakeClock(NOW + timedelta(days=1)),
        portfolio_id=portfolio.id,
        instrument_id=instrument.id,
        order_type=OrderType.LIMIT,
        reserved=Decimal("20100.00"),
    )
    await db_session.commit()
    funded = await ledger.balance(db_session, portfolio.id)

    # Two days on: past the order above, so a fence reading this clock would
    # admit it and a fence reading the record would not.
    applied = await apply_to_portfolio(
        db_session,
        FakeClock(NOW + timedelta(days=2)),
        action=action,
        portfolio_id=portfolio.id,
        redis=redis_client,
    )
    await db_session.commit()

    # Still pending, still reserved: the stored state first, because the
    # returned tuple being empty cannot tell "left alone" from "nothing was
    # there to begin with".
    assert (
        await db_session.scalar(select(Order.status).where(Order.id == later.id))
    ) == OrderStatus.PENDING
    assert await ledger.balance(db_session, portfolio.id) == funded
    assert applied.cancelled_order_ids == ()
    assert applied.already_applied is True


async def test_the_gate_itself_serialises_two_uncommitted_claimers(
    db_session, db_sessionmaker
) -> None:
    """The gate's own concurrency claim, which neither of this file's other
    two-session tests reaches.

    `test_two_concurrent_appliers_in_separate_sessions_apply_once` is
    serialised by the portfolio lock, and
    `test_the_record_outlives_the_commit_the_cancellation_forces` has the
    record already committed before the second session opens -- both collide
    with a *committed* row. This one calls `_record_application` directly, so
    the portfolio lock is not in the way, and both inserts are **uncommitted**
    at the moment they collide. That is the only shape that would survive
    someone dropping the portfolio lock, which `apply_to_portfolio`'s own
    docstring contemplates.

    What it proves, and the order matters: the second insert **blocks** on the
    first's speculative insertion rather than reporting zero rows against a
    row it cannot see. A gate that returned `first=False` immediately here
    would be reading "no visible row" as "someone else claimed it" -- both
    appliers would decline and the action would never be applied at all.
    """
    clock = FakeClock(NOW)
    portfolio = await make_portfolio(db_session, "uncommitted@example.com")
    instrument = await make_instrument(db_session, symbol="UNCOM1", isin="INEUNCOM1AB")
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.SPLIT,
        subject="From Rs 10/- Per Share To Rs 2/- Per Share",
        price_factor=Decimal("0.2"),
    )
    await db_session.commit()
    action_id, portfolio_id = action.id, portfolio.id

    async with db_sessionmaker() as other:
        mine = await corporate_actions._record_application(
            db_session, clock, corporate_action_id=action_id, portfolio_id=portfolio_id
        )
        assert mine.first is True

        # The second claimer runs on a clock two days later, and that is the
        # only thing that makes the `applied_at` assertion below mean what its
        # comment says. Sharing one frozen `FakeClock` made the two instants
        # identical, so the assertion passed just as happily against the
        # claimer's own `now` as against the recorded row -- measured: the
        # sabotage that makes `_record_application` return `now` on the
        # conflict path left this probe green. Same shape as the fence's own
        # first sabotage, one level down and inside the remedy for it.
        later = FakeClock(NOW + timedelta(days=2))
        theirs = asyncio.create_task(
            corporate_actions._record_application(
                other, later, corporate_action_id=action_id, portfolio_id=portfolio_id
            )
        )
        # Half a second is not a timing guess about how long a claim takes --
        # it is the whole assertion. An insert that returned without waiting
        # would already be done here.
        done, _ = await asyncio.wait({theirs}, timeout=0.5)
        assert done == set(), "the second claim did not wait on the first"

        await db_session.commit()
        settled = await asyncio.wait_for(theirs, timeout=5)
        await other.commit()

    assert settled.first is False
    # And it learned *when* the first application happened, not when it
    # itself ran -- which is what the cancellation fence depends on. `later`
    # is two days past `clock`, so this distinguishes the two.
    assert settled.applied_at == clock.now()
    assert settled.applied_at != later.now()
    assert await _applications(db_session, action) == [portfolio_id]


async def test_a_rolled_back_claim_leaves_the_pair_claimable(db_session, db_sessionmaker) -> None:
    """The other half of the gate's concurrency: a claimer that dies does not
    poison the pair.

    If `ON CONFLICT DO NOTHING` merely saw "a row is being inserted" and gave
    up, a crashed or rolled-back applier would leave the (action, portfolio)
    pair permanently unclaimable -- the action never applied, and the gate
    itself the reason. It does not: the waiting insert proceeds once the
    conflicting transaction aborts.
    """
    clock = FakeClock(NOW)
    portfolio = await make_portfolio(db_session, "rolledback@example.com")
    instrument = await make_instrument(db_session, symbol="RBACK1", isin="INERBACK1AB")
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.SPLIT,
        subject="From Rs 10/- Per Share To Rs 2/- Per Share",
        price_factor=Decimal("0.2"),
    )
    await db_session.commit()
    action_id, portfolio_id = action.id, portfolio.id

    async with db_sessionmaker() as other:
        mine = await corporate_actions._record_application(
            db_session, clock, corporate_action_id=action_id, portfolio_id=portfolio_id
        )
        assert mine.first is True

        theirs = asyncio.create_task(
            corporate_actions._record_application(
                other, clock, corporate_action_id=action_id, portfolio_id=portfolio_id
            )
        )
        done, _ = await asyncio.wait({theirs}, timeout=0.5)
        assert done == set(), "the second claim did not wait on the first"

        # The first applier crashes instead of committing.
        await db_session.rollback()
        settled = await asyncio.wait_for(theirs, timeout=5)
        await other.commit()

    assert settled.first is True
    assert list(
        await db_session.scalars(
            select(CorporateActionApplication.portfolio_id).where(
                CorporateActionApplication.corporate_action_id == action_id
            )
        )
    ) == [portfolio_id]


async def test_an_action_carrying_both_a_factor_and_an_amount_is_refused(
    db_session, redis_client
) -> None:
    """A shape `parser.py` never writes and `alembic 0006` does not forbid --
    both columns are plain nullable NUMERICs with no CHECK behind them.

    The branch order would take the factor and silently drop the dividend, and
    **the gate would make that permanent**: the record says "applied", so no
    later pass could ever pay the dividend half. Before this task the row was
    at least re-applicable, so the gate is what turns a latent hazard into a
    final one -- which is why this raises, and why it raises *before* the gate
    so nothing is recorded.

    Same reasoning as the NULL `instrument_id` refusal: a caller that selected
    this row has a selection bug, and a silent partial application is how that
    bug gets stamped as applied.
    """
    clock = FakeClock(NOW)
    portfolio = await make_portfolio(db_session, "bothcols@example.com")
    instrument = await make_instrument(db_session, symbol="BOTH2", isin="INEBOTH2ABC")
    holding = await make_holding(db_session, portfolio.id, instrument.id)
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.SPLIT,
        subject="From Rs 10/- Per Share To Rs 2/- Per Share",
        price_factor=Decimal("0.2"),
        dividend_amount=Decimal("12.5000"),
    )

    with pytest.raises(ValueError, match="both a price_factor and a dividend_amount"):
        await apply_to_portfolio(
            db_session, clock, action=action, portfolio_id=portfolio.id, redis=redis_client
        )

    # Nothing moved and nothing was claimed, so a corrected row still applies.
    assert await _applications(db_session, action) == []
    assert await _stored(db_session, holding) == (Decimal("100.00000000"), Decimal("1250.0000"))


# --- apply_due_corporate_actions: the sweep over every affected portfolio -
#
# Task 6. `apply_to_portfolio` above applies one action to one portfolio;
# these tests drive the caller that walks every unapplied, due action across
# every portfolio worth visiting for it.


async def _applied_at(db_session, action: CorporateAction) -> datetime | None:
    return await db_session.scalar(
        select(CorporateAction.applied_at).where(CorporateAction.id == action.id)
    )


async def _dividend_credit(db_session, portfolio_id: int) -> Decimal | None:
    return await db_session.scalar(
        select(CashLedgerEntry.amount).where(
            CashLedgerEntry.portfolio_id == portfolio_id,
            CashLedgerEntry.type == LedgerType.DIVIDEND,
        )
    )


async def _make_model_portfolio(db_session, *, strategy_code: str = "DEMO") -> Portfolio:
    """A `kind = model` portfolio, built directly.

    §4.6 model portfolios are blocked on §5's Strategy Arena, so
    `create_portfolio` -- which always writes `kind=user` -- has no path to
    one; this is the same direct-construction approach `_seed_action` uses
    for a shape its own normal callers never produce.

    `strategy_code` defaults to `"DEMO"` but is a parameter, not a literal,
    because M3e's `0023` adds `uq_portfolios_active_model`: one **active**
    model portfolio per `strategy_code`. A caller building two active model
    portfolios in the same test (`test_a_model_portfolios_holding_and_order_
    are_both_swept`) must give them different codes, or the second insert
    violates that index.
    """
    portfolio = Portfolio(
        user_id=None,
        kind=PortfolioKind.MODEL,
        strategy_code=strategy_code,
        name="Demo Strategy",
        starting_capital=Decimal("1000000.00"),
        status=PortfolioStatus.ACTIVE,
        created_at=NOW,
    )
    db_session.add(portfolio)
    await db_session.flush()
    return portfolio


async def test_two_portfolios_holding_the_same_instrument_are_both_adjusted(
    db_session, redis_client
) -> None:
    """The sweep's basic promise: every portfolio that holds the instrument
    is actually scaled, not just the first one the loop reaches.
    """
    clock = FakeClock(NOW)
    first = await make_portfolio(db_session, "sweep-first@example.com")
    second = await make_portfolio(db_session, "sweep-second@example.com")
    instrument = await make_instrument(db_session, symbol="SWEEP1", isin="INESWEEP1AB")
    first_holding = await make_holding(db_session, first.id, instrument.id)
    second_holding = await make_holding(db_session, second.id, instrument.id)
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.SPLIT,
        subject="From Rs 10/- Per Share To Rs 2/- Per Share",
        price_factor=Decimal("0.2"),
    )

    claimed = await apply_due_corporate_actions(db_session, clock, redis=redis_client)

    assert claimed == 2
    assert await _stored(db_session, first_holding) == (
        Decimal("500.00000000"),
        Decimal("250.0000"),
    )
    assert await _stored(db_session, second_holding) == (
        Decimal("500.00000000"),
        Decimal("250.0000"),
    )
    assert await _applications(db_session, action) == sorted([first.id, second.id])
    assert await _applied_at(db_session, action) == clock.now()

    # Idempotent re-run: `applied_at` is set, so the action is no longer
    # selected at all -- a second pass claims nothing and moves nothing.
    again = await apply_due_corporate_actions(db_session, clock, redis=redis_client)
    assert again == 0
    assert await _stored(db_session, first_holding) == (
        Decimal("500.00000000"),
        Decimal("250.0000"),
    )


async def test_a_portfolio_with_neither_a_holding_nor_an_order_is_untouched(
    db_session, redis_client
) -> None:
    """What the sweep's selection narrows to, and what it must not narrow
    past. **This test used to assert the narrowing itself was right, under the
    name `test_a_portfolio_not_holding_the_instrument_is_untouched`, and in
    doing so it pinned the whole-branch review's blocker (F1) as intended
    behaviour.** §3.4 row 1 cancels pending limit orders on the instrument
    with no reference to a holding, and `holdings` rows are written only by
    `fills.py` -- a *pending* order creates none -- so a holder-only
    selection never visits the portfolio whose pending limit **buy** is how
    it was about to open a position. That is the commonest pending limit
    order there is, and under the old selection its order survived the sweep
    while `applied_at` was stamped, which made the loss permanent (`due`
    filters `applied_at IS NULL`).

    So this now measures four portfolios against one split:

    * `holder` holds the instrument: scaled, as before.
    * `order_only` holds **nothing** and has a pending limit order on it: it
      is visited, its order is cancelled and its reservation released, and it
      costs the gate a row. This is the case that was broken.
    * `other_holder` holds a *different* instrument, and `bystander` holds
      nothing and has ordered nothing: neither is visited, and neither costs
      the gate a row -- which is the half of the original assertion that was
      always right, and the reason the narrowing exists at all
      (`corporate_action_applications` is never pruned).
    """
    clock = FakeClock(_BEFORE_OPEN)
    holder = await make_portfolio(db_session, "holder@example.com")
    order_only = await make_portfolio(db_session, "order-only@example.com")
    other_holder = await make_portfolio(db_session, "other-holder@example.com")
    bystander = await make_portfolio(db_session, "bystander@example.com")
    other_instrument = await make_instrument(db_session, symbol="OTHERINST", isin="INEOTHRINST1")
    instrument = await make_instrument(db_session, symbol="NARROW1", isin="INENARROW1AB")
    holder_holding = await make_holding(db_session, holder.id, instrument.id)
    await make_holding(db_session, other_holder.id, other_instrument.id)
    # No holding for this one, deliberately -- a pending limit buy is how a
    # position is opened, so there is nothing in `holdings` yet to find it by.
    order = await _pending_order(
        db_session,
        clock,
        portfolio_id=order_only.id,
        instrument_id=instrument.id,
        order_type=OrderType.LIMIT,
    )
    assert await ledger.balance(db_session, order_only.id) == STARTING_CAPITAL - Decimal(
        "100500.00"
    )
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.SPLIT,
        subject="From Rs 10/- Per Share To Rs 2/- Per Share",
        price_factor=Decimal("0.2"),
    )

    claimed = await apply_due_corporate_actions(db_session, clock, redis=redis_client)

    assert claimed == 2  # the holder and the order-only portfolio
    assert await _stored(db_session, holder_holding) == (
        Decimal("500.00000000"),
        Decimal("250.0000"),
    )
    # The order-only portfolio's whole effect: a ₹1,000 limit buy on a stock
    # that just went from ₹1,250 to ₹250 would otherwise fill instantly for a
    # fifth of the intended exposure.
    stored_status, stored_reserved = (
        await db_session.execute(
            select(Order.status, Order.reserved_amount).where(Order.id == order.id)
        )
    ).one()
    assert stored_status == OrderStatus.CANCELLED
    assert stored_reserved is None
    assert await ledger.balance(db_session, order_only.id) == STARTING_CAPITAL
    # The measured cost of the selection: out of four portfolios, exactly the
    # two §3.4 names -- not four, and not one.
    assert await _applications(db_session, action) == sorted([holder.id, order_only.id])
    assert bystander.id not in await _applications(db_session, action)
    assert other_holder.id not in await _applications(db_session, action)


async def test_a_dividend_does_not_visit_a_portfolio_that_only_has_an_order(
    db_session, redis_client
) -> None:
    """The order arm is factor-bearing actions only, and this is what that
    costs if it is not.

    A dividend cancels nothing (`test_a_dividend_cancels_nothing`), so a
    portfolio admitted for having a pending limit order would be visited,
    claim a `corporate_action_applications` row and do precisely nothing with
    it -- the exact cost the selection's narrowing exists to avoid, on a
    table that is never pruned. The holder beside it is what proves the
    sweep ran at all rather than finding nothing due.
    """
    clock = FakeClock(NOW)
    holder = await make_portfolio(db_session, "div-holder@example.com")
    order_only = await make_portfolio(db_session, "div-order-only@example.com")
    instrument = await make_instrument(db_session, symbol="DIVARM1", isin="INEDIVARM1AB")
    await make_holding(db_session, holder.id, instrument.id)
    order = await _pending_order(
        db_session,
        clock,
        portfolio_id=order_only.id,
        instrument_id=instrument.id,
        order_type=OrderType.LIMIT,
    )
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.DIVIDEND,
        subject="Dividend - Rs 12.50 Per Share",
        dividend_amount=Decimal("12.5000"),
    )

    claimed = await apply_due_corporate_actions(db_session, clock, redis=redis_client)

    assert claimed == 1
    assert await _dividend_credit(db_session, holder.id) == Decimal("1250.00")
    assert await _applications(db_session, action) == [holder.id]
    # Still pending: a dividend does not reprice anything, so nothing about
    # this order became stale.
    assert (
        await db_session.scalar(select(Order.status).where(Order.id == order.id))
        == OrderStatus.PENDING
    )


async def test_a_split_still_adjusts_an_archived_portfolios_holding(
    db_session, redis_client
) -> None:
    """Ruling 19, value-neutral half: a split or bonus applies to an
    archived portfolio. The shares genuinely exist, and §4.7's replay has no
    notion of `Portfolio.status` -- skipping it would make the invariant
    false for this portfolio forever, silently.
    """
    clock = FakeClock(NOW)
    portfolio = await make_portfolio(db_session, "archived-split@example.com")
    instrument = await make_instrument(db_session, symbol="ARCHSPLIT", isin="INEARCHSPLIT")
    holding = await make_holding(db_session, portfolio.id, instrument.id)
    portfolio.status = PortfolioStatus.ARCHIVED
    await db_session.commit()
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.SPLIT,
        subject="From Rs 10/- Per Share To Rs 2/- Per Share",
        price_factor=Decimal("0.2"),
    )

    claimed = await apply_due_corporate_actions(db_session, clock, redis=redis_client)

    assert claimed == 1
    assert await _stored(db_session, holding) == (Decimal("500.00000000"), Decimal("250.0000"))
    assert await _applications(db_session, action) == [portfolio.id]
    assert await _applied_at(db_session, action) is not None


async def test_a_dividend_is_not_credited_or_recorded_for_an_archived_portfolio(
    db_session, redis_client
) -> None:
    """Ruling 19, value-additive half: a dividend does not apply to an
    archived portfolio, and the decline is not recorded at all -- not even
    as a no-op -- which is what keeps the ruling reversible. The action
    still completes: there was nothing eligible to visit.
    """
    clock = FakeClock(NOW)
    portfolio = await make_portfolio(db_session, "archived-div@example.com")
    instrument = await make_instrument(db_session, symbol="ARCHDIV1", isin="INEARCHDIV1A")
    await make_holding(db_session, portfolio.id, instrument.id)
    portfolio.status = PortfolioStatus.ARCHIVED
    await db_session.commit()
    before = await ledger.balance(db_session, portfolio.id)
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.DIVIDEND,
        subject="Dividend - Rs 12.50 Per Share",
        dividend_amount=Decimal("12.5000"),
    )

    claimed = await apply_due_corporate_actions(db_session, clock, redis=redis_client)

    assert claimed == 0
    assert await ledger.balance(db_session, portfolio.id) == before
    assert await _dividend_credit(db_session, portfolio.id) is None
    assert await _applications(db_session, action) == []
    assert await _applied_at(db_session, action) is not None


async def test_a_model_portfolios_holding_and_order_are_both_swept(
    db_session, redis_client
) -> None:
    """ISIN-successions S-G: §4.6 model portfolios use the same engine, so a
    split reaches them on **both** of the selection's arms.

    Until that milestone this test was
    `test_a_model_portfolios_holding_and_order_are_both_excluded` and pinned
    the opposite. Two model portfolios, because the arms are separate
    statements and a `kind` filter left on either one would be half an
    exclusion: `holder` holds 100 @ 1,250 (scaled to 500 @ 250 by the 0.2),
    and `order_only` holds nothing and has a pending limit buy, which is
    cancelled and its ₹100,500.00 released (a model portfolio's ledger here
    holds only that reservation, so the release brings it back to 0.00).
    """
    clock = FakeClock(_BEFORE_OPEN)
    holder = await _make_model_portfolio(db_session, strategy_code="DEMO_HOLDER")
    order_only = await _make_model_portfolio(db_session, strategy_code="DEMO_ORDER")
    instrument = await make_instrument(db_session, symbol="MODEL1", isin="INEMODEL1ABC")
    holding = await make_holding(db_session, holder.id, instrument.id)
    order = await _pending_order(
        db_session,
        clock,
        portfolio_id=order_only.id,
        instrument_id=instrument.id,
        order_type=OrderType.LIMIT,
    )
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.SPLIT,
        subject="From Rs 10/- Per Share To Rs 2/- Per Share",
        price_factor=Decimal("0.2"),
    )

    claimed = await apply_due_corporate_actions(db_session, clock, redis=redis_client)

    assert await _stored(db_session, holding) == (Decimal("500.00000000"), Decimal("250.0000"))
    assert (
        await db_session.scalar(select(Order.status).where(Order.id == order.id))
        == OrderStatus.CANCELLED
    )
    assert await ledger.balance(db_session, order_only.id) == Decimal("0.00")
    assert claimed == 2
    assert await _applications(db_session, action) == sorted([holder.id, order_only.id])
    assert await _applied_at(db_session, action) == clock.now()


async def test_a_model_portfolio_is_credited_a_dividend(db_session, redis_client) -> None:
    """S-G's other §3.4 row: 100 shares x ₹12.50 = ₹1,250.00, to a book with
    no user behind it (`user_id` NULL)."""
    clock = FakeClock(NOW)
    model = await _make_model_portfolio(db_session)
    instrument = await make_instrument(db_session, symbol="MODELDIV", isin="INEMODELDIV1")
    await make_holding(db_session, model.id, instrument.id)
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.DIVIDEND,
        subject="Dividend - Rs 12.50 Per Share",
        dividend_amount=Decimal("12.5000"),
    )

    claimed = await apply_due_corporate_actions(db_session, clock, redis=redis_client)

    assert await _dividend_credit(db_session, model.id) == Decimal("1250.00")
    assert claimed == 1
    assert await _applications(db_session, action) == [model.id]


async def test_a_future_ex_date_is_not_swept_yet(db_session, redis_client) -> None:
    """`ex_date <= today` is load-bearing: an action dated tomorrow is not
    due, however unapplied it already is.
    """
    clock = FakeClock(NOW)
    portfolio = await make_portfolio(db_session, "future@example.com")
    instrument = await make_instrument(db_session, symbol="FUTURE1", isin="INEFUTURE1AB")
    holding = await make_holding(db_session, portfolio.id, instrument.id)
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.SPLIT,
        subject="From Rs 10/- Per Share To Rs 2/- Per Share",
        price_factor=Decimal("0.2"),
        ex_date=_EX_DATE + timedelta(days=1),
    )

    claimed = await apply_due_corporate_actions(db_session, clock, redis=redis_client)

    assert claimed == 0
    assert await _stored(db_session, holding) == (Decimal("100.00000000"), Decimal("1250.0000"))
    assert await _applications(db_session, action) == []
    assert await _applied_at(db_session, action) is None


async def test_an_action_naming_no_instrument_is_not_yet_due(
    db_session, redis_client, caplog
) -> None:
    """A real bug this test used to pin as correct, found by Task 7's review.

    `corporate_actions.instrument_id` is nullable (`ON DELETE SET NULL`, and
    the 07:30 ingest leaves it `NULL` whenever the ISIN is not yet in
    `instruments` -- a same-day new listing, or a morning where the later
    instrument-linking sync failed or ran late). `_candidate_portfolios`
    correctly returns no candidates for such a row, but the *old* `due`
    selection had no filter excluding it either, so `completed` -- initialised
    `True` before the (empty) candidate loop and only ever set `False` inside
    it -- stayed `True` with nothing to set it otherwise, and this function
    stamped `applied_at` on an action it had never actually resolved to an
    instrument. Measured as the real consequence: a genuine holder's
    dividend, silently and permanently lost, with `claimed=0` -- identical to
    an ordinary quiet day -- and no error, no warning, anywhere.

    **The fix, and why it is this shape rather than a candidate-side one.**
    `due` now also requires `CorporateAction.instrument_id.is_not(None)`, so
    an unlinked action is simply **not yet due** -- it is not selected at
    all, `applied_at` stays `NULL`, and the next sweep re-selects it the
    moment the link lands, with no special recovery path (see
    `test_a_dividend_waiting_on_instrument_linking_is_applied_once_the_link_lands`
    below for that full story with a real holder). This is the same
    reasoning F4 already accepted for a permanently-malformed action: an
    action you cannot resolve to an instrument is not one you have applied,
    and stamping it asserts otherwise -- so it is excluded at *selection*,
    the same layer the malformed-row decision lives at, rather than papering
    over it with a candidate-side skip that would still let `completed`
    default `True`.

    That also means an ISIN this engine's `instruments` table will *never*
    carry (not merely "not yet") retries forever too, logging the warning
    below once per sweep, every day, until someone notices or corrects it --
    accepted for the identical reason F4's daily traceback was: the quieter
    alternative (stamp anyway) is irreversible at this function's own
    selection, and a loud, recoverable cost beats a silent, permanent one.
    """
    clock = FakeClock(NOW)
    instrument = await make_instrument(db_session, symbol="UNLINK2", isin="INEUNLINK2AB")
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.BONUS,
        subject="Bonus 1:1",
        price_factor=Decimal("0.5"),
    )
    action.instrument_id = None
    await db_session.flush()

    with caplog.at_level(logging.WARNING):
        claimed = await apply_due_corporate_actions(db_session, clock, redis=redis_client)

    assert claimed == 0
    assert await _applications(db_session, action) == []
    # Not stamped: this action was never resolved to an instrument, so the
    # sweep has not applied it -- it has not even been offered the chance.
    assert await _applied_at(db_session, action) is None
    assert any(
        "no instrument_id" in r.message and str(action.id) in r.message for r in caplog.records
    )


async def test_a_dividend_waiting_on_instrument_linking_is_applied_once_the_link_lands(
    db_session, redis_client, caplog
) -> None:
    """The full recovery story the bug above would have made impossible.

    A real holder (`qty=100`), a dividend ingested with `instrument_id`
    still `NULL` (exactly the 07:30-ingest-before-the-linking-sync window),
    and a sweep run before the link lands: nothing is credited, nothing is
    recorded, and `applied_at` stays `NULL` -- not the old behaviour, which
    stamped it and made the loss permanent. Linking the instrument afterwards
    (what `market_data`'s own sync does to the real column) and sweeping
    again now finds the action due, credits it once, and stamps it. Before
    the fix this second call found `applied_at` already set and changed
    nothing -- the dividend was gone, measured, before this test existed to
    catch it.
    """
    clock = FakeClock(NOW)
    portfolio = await make_portfolio(db_session, "waiting-on-link@example.com")
    instrument = await make_instrument(db_session, symbol="WAITLINK1", isin="INEWAITLNK1A")
    await make_holding(db_session, portfolio.id, instrument.id)  # 100 @ 1250.0000
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.DIVIDEND,
        subject="Dividend - Rs 12.50 Per Share",
        dividend_amount=Decimal("12.5000"),
    )
    action.instrument_id = None
    await db_session.flush()

    with caplog.at_level(logging.WARNING):
        first_pass = await apply_due_corporate_actions(db_session, clock, redis=redis_client)

    assert first_pass == 0
    assert await ledger.balance(db_session, portfolio.id) == STARTING_CAPITAL
    assert await _applications(db_session, action) == []
    assert await _applied_at(db_session, action) is None

    # The link lands -- what `market_data`'s instrument-linking sync does to
    # the real column, reproduced directly rather than through that sync.
    action.instrument_id = instrument.id
    await db_session.flush()

    second_pass = await apply_due_corporate_actions(db_session, clock, redis=redis_client)

    assert second_pass == 1
    assert await ledger.balance(db_session, portfolio.id) == STARTING_CAPITAL + Decimal("1250.00")
    assert await _applications(db_session, action) == [portfolio.id]
    assert await _applied_at(db_session, action) is not None


async def test_a_suspended_instruments_holding_is_still_swept(db_session, redis_client) -> None:
    """F3: the suspended-instrument rule, pinned at the sweep's own
    selection, not just at `apply_to_portfolio`'s.

    `fire_trigger` and `fill_at_session_open` both return a quiet no-op on
    `instrument.is_suspended`, and a sweep "written by analogy" to them is
    exactly where that filter would plausibly, wrongly, land --
    `_candidate_portfolios` has no such filter, and this pins that through
    the actual entry point rather than only through `apply_to_portfolio`
    (`test_a_suspended_instruments_holding_is_still_adjusted`, above).
    Measured: adding `Instrument.is_suspended.is_(False)` to the candidate
    query passed 394/394 trading tests before this test existed to catch it.
    """
    clock = FakeClock(NOW)
    portfolio = await make_portfolio(db_session, "suspended-sweep@example.com")
    instrument = await make_instrument(db_session, symbol="SUSPSWP1", isin="INESUSPSWP1A")
    instrument.is_suspended = True
    holding = await make_holding(db_session, portfolio.id, instrument.id)
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.BONUS,
        subject="Bonus 1:1",
        price_factor=Decimal("0.5"),
    )

    claimed = await apply_due_corporate_actions(db_session, clock, redis=redis_client)

    assert claimed == 1
    assert await _stored(db_session, holding) == (Decimal("200.00000000"), Decimal("625.0000"))
    assert await _applications(db_session, action) == [portfolio.id]


async def test_an_other_kind_actions_sweep_count_is_zero_even_with_holders(
    db_session, redis_client
) -> None:
    """F2: `claimed` must not count a pair where nothing was applied and

    nothing was recorded. An `ActionKind.OTHER` row (no factor, no amount,
    no §3.4 effect for anyone) is visited for both of its two holders --
    `_candidate_portfolios` has no reason to exclude either -- and
    `apply_to_portfolio` returns a bare `Application()` for each, whose
    `already_applied` defaults `False` exactly like a genuine first claim's
    would. Before `Application.attempted` existed to tell the two apart,
    this returned `2`; replacing
    `if application.attempted and not application.already_applied` with
    `if not application.already_applied` reproduces that regression
    exactly (measured while fixing this, not merely asserted).
    """
    clock = FakeClock(NOW)
    first = await make_portfolio(db_session, "other-count-first@example.com")
    second = await make_portfolio(db_session, "other-count-second@example.com")
    instrument = await make_instrument(db_session, symbol="OTHCNT1", isin="INEOTHCNT1AB")
    first_holding = await make_holding(db_session, first.id, instrument.id)
    second_holding = await make_holding(db_session, second.id, instrument.id)
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.OTHER,
        subject="Scheme of Arrangement",
    )

    claimed = await apply_due_corporate_actions(db_session, clock, redis=redis_client)

    assert claimed == 0
    assert await _applications(db_session, action) == []
    assert await _stored(db_session, first_holding) == (
        Decimal("100.00000000"),
        Decimal("1250.0000"),
    )
    assert await _stored(db_session, second_holding) == (
        Decimal("100.00000000"),
        Decimal("1250.0000"),
    )
    assert await _applied_at(db_session, action) is not None


async def test_a_rerun_after_a_partial_sweep_counts_only_the_newly_applied_pair(
    db_session, redis_client, monkeypatch
) -> None:
    """F2's second gap: `not application.already_applied` alone is untested

    on the one case where it is actually right -- a pair an *earlier* run
    already recorded. Two portfolios hold the same instrument under one
    dividend action; the second one's credit fails on the first pass, so
    only the first is claimed (`claimed == 1`, not `2`). The fault clears
    and the sweep runs again: the first portfolio is now `already_applied`
    and must not be re-counted, so the second pass's count must be exactly
    `1` -- the one pair genuinely newly claimed this call, not `2`.
    Measured: replacing the guarded increment with a bare
    `claimed += 1` passes every other test in this file but fails this one,
    which is the gap F2 named.
    """
    clock = FakeClock(NOW)
    first = await make_portfolio(db_session, "partial-count-first@example.com")
    second = await make_portfolio(db_session, "partial-count-second@example.com")
    instrument = await make_instrument(db_session, symbol="PARTCNT1", isin="INEPARTCNT1A")
    await make_holding(db_session, first.id, instrument.id)
    await make_holding(db_session, second.id, instrument.id)
    await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.DIVIDEND,
        subject="Dividend - Rs 12.50 Per Share",
        dividend_amount=Decimal("12.5000"),
    )
    await db_session.commit()
    second_id = second.id

    real_append = ledger.append

    async def flaky_append(
        session, *, portfolio_id, amount, kind, clock, ref_type=None, ref_id=None
    ):
        if portfolio_id == second_id:
            raise SQLAlchemyError("simulated ledger failure")
        return await real_append(
            session,
            portfolio_id=portfolio_id,
            amount=amount,
            kind=kind,
            clock=clock,
            ref_type=ref_type,
            ref_id=ref_id,
        )

    monkeypatch.setattr(ledger, "append", flaky_append)
    first_pass = await apply_due_corporate_actions(db_session, clock, redis=redis_client)
    monkeypatch.undo()

    assert first_pass == 1  # first only; second raised

    second_pass = await apply_due_corporate_actions(db_session, clock, redis=redis_client)

    # Exactly the pair newly claimed by *this* call -- not 2, which is what
    # `claimed += 1` unconditionally would report by re-counting `first`.
    assert second_pass == 1


async def test_one_portfolios_failure_during_the_sweep_leaves_the_others_committed(
    db_session, db_sessionmaker, redis_client, monkeypatch, caplog
) -> None:
    """The per-portfolio commit boundary, proven rather than asserted.

    Three portfolios hold the same instrument under one dividend action.
    The middle one's credit is made to fail with a database-shaped error;
    the other two -- one processed before it, one after -- are read back
    through a *fresh* session on its own connection, because the point is
    what actually committed, not what this session's identity map believes.

    The middle portfolio's own failure is asserted too, and the sharper
    half of that claim is the gate row, not the missing credit: without the
    per-portfolio rollback, the gate's `INSERT` for the middle pair -- already
    executed, uncommitted, before the ledger write raises -- would still be
    sitting in the transaction when the *stranger*'s commit lands, and that
    commit cannot tell the two apart.
    """
    clock = FakeClock(NOW)
    first = await make_portfolio(db_session, "iso-first@example.com")
    middle = await make_portfolio(db_session, "iso-middle@example.com")
    stranger = await make_portfolio(db_session, "iso-stranger@example.com")
    # Every id this test needs after the sweep runs is captured here, as a
    # plain int, and nothing below ever reads `.id` off `first`/`middle`/
    # `stranger`/`action` again. `session.rollback()` -- inside the sweep's
    # own per-portfolio catch, the moment the middle credit raises --
    # expires *every* ORM object this session holds, not just the one
    # involved; a bare `.id` read on any of them afterwards is a lazy load
    # from a sync context, which fails with `MissingGreenlet` rather than a
    # mismatched count. Measured, not assumed: this test failed exactly that
    # way (inside the `flaky_append` closure below) before the capture was
    # added -- the same hazard
    # `test_a_re_run_repairs_the_order_a_partial_application_left_pending`
    # already captures ids to avoid.
    first_id, middle_id, stranger_id = first.id, middle.id, stranger.id
    assert first_id < middle_id < stranger_id
    instrument = await make_instrument(db_session, symbol="ISOLATE1", isin="INEISOLATE1A")
    await make_holding(db_session, first_id, instrument.id)
    await make_holding(db_session, middle_id, instrument.id)
    await make_holding(db_session, stranger_id, instrument.id)
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.DIVIDEND,
        subject="Dividend - Rs 12.50 Per Share",
        dividend_amount=Decimal("12.5000"),
    )
    # Committed, not merely flushed, before the sweep ever runs -- matching
    # production, where the ingest and the trading engine have already
    # committed the action and the holdings in transactions of their own
    # long before any sweep reads them. Skipping this would leave the
    # instrument, the holdings and the action itself sitting *uncommitted*
    # in the same transaction the sweep opens, so `middle`'s own rollback
    # below would discard them along with its failed claim -- which a
    # successful sibling processed first happens to paper over (its own
    # commit absorbs the pending fixture rows too) but a test must not rely
    # on that ordering accident, the next test down proves it is one.
    await db_session.commit()
    action_id = action.id

    real_append = ledger.append

    async def flaky_append(
        session, *, portfolio_id, amount, kind, clock, ref_type=None, ref_id=None
    ):
        if portfolio_id == middle_id:
            raise SQLAlchemyError("simulated ledger failure")
        return await real_append(
            session,
            portfolio_id=portfolio_id,
            amount=amount,
            kind=kind,
            clock=clock,
            ref_type=ref_type,
            ref_id=ref_id,
        )

    # Patched on the module attribute `corporate_actions.py` resolves at call
    # time (`from paperbull.trading import ledger`; it calls `ledger.append`),
    # matching this file's own `cancel_order` monkeypatch convention.
    monkeypatch.setattr(ledger, "append", flaky_append)
    with caplog.at_level(logging.WARNING):
        claimed = await apply_due_corporate_actions(db_session, clock, redis=redis_client)
    monkeypatch.undo()

    assert claimed == 2  # first and stranger; middle raised and was skipped
    assert any(
        "application to portfolio" in r.message and "failed" in r.message for r in caplog.records
    )

    async with db_sessionmaker() as fresh:
        for portfolio_id in (first_id, stranger_id):
            credit = await fresh.scalar(
                select(CashLedgerEntry.amount).where(
                    CashLedgerEntry.portfolio_id == portfolio_id,
                    CashLedgerEntry.type == LedgerType.DIVIDEND,
                )
            )
            assert credit == Decimal("1250.00")
            recorded = await fresh.scalar(
                select(CorporateActionApplication.portfolio_id).where(
                    CorporateActionApplication.corporate_action_id == action_id,
                    CorporateActionApplication.portfolio_id == portfolio_id,
                )
            )
            assert recorded == portfolio_id

        middle_credit = await fresh.scalar(
            select(CashLedgerEntry.id).where(
                CashLedgerEntry.portfolio_id == middle_id,
                CashLedgerEntry.type == LedgerType.DIVIDEND,
            )
        )
        assert middle_credit is None
        middle_recorded = await fresh.scalar(
            select(CorporateActionApplication.id).where(
                CorporateActionApplication.corporate_action_id == action_id,
                CorporateActionApplication.portfolio_id == middle_id,
            )
        )
        assert middle_recorded is None

        # One candidate failed, so the sweep did not run to completion for
        # this action -- the global stamp stays unset.
        applied_at = await fresh.scalar(
            select(CorporateAction.applied_at).where(CorporateAction.id == action_id)
        )
        assert applied_at is None


async def test_a_mid_sweep_failure_leaves_the_action_unstamped_and_a_rerun_completes_it(
    db_session, redis_client, monkeypatch
) -> None:
    """Mid-sweep crash recovery: a transient failure leaves the action
    retryable -- never half-credited, and never double-credited once the
    fault clears and the sweep is simply run again.
    """
    clock = FakeClock(NOW)
    portfolio = await make_portfolio(db_session, "recover@example.com")
    instrument = await make_instrument(db_session, symbol="RECOVER1", isin="INERECOVER1A")
    await make_holding(db_session, portfolio.id, instrument.id)
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.DIVIDEND,
        subject="Dividend - Rs 12.50 Per Share",
        dividend_amount=Decimal("12.5000"),
    )
    # Committed before the first (failing) pass -- this is the *only*
    # candidate in this test, so there is no earlier successful sibling
    # whose own commit would durably carry these fixture rows along with it
    # (contrast the isolation test above, which has one and must not rely on
    # it either). Without this, the first pass's rollback below discards the
    # instrument, the holding and the action itself as uncommitted work,
    # leaving the second pass nothing to find -- measured: this test failed
    # `assert 0 == 1` on `second_pass` before this commit was added.
    await db_session.commit()
    # And captured as plain ints for the same reason as the isolation test
    # above: `session.rollback()` expires every object in the identity map,
    # so a `.id` read on `portfolio`/`action` after the first pass would be a
    # lazy load from a sync context (`MissingGreenlet`), not a clean read.
    portfolio_id, action_id = portfolio.id, action.id

    async def always_fails(*args, **kwargs):
        raise SQLAlchemyError("simulated transient failure")

    monkeypatch.setattr(ledger, "append", always_fails)
    first_pass = await apply_due_corporate_actions(db_session, clock, redis=redis_client)
    monkeypatch.undo()

    assert first_pass == 0
    assert (
        await db_session.scalar(
            select(CorporateAction.applied_at).where(CorporateAction.id == action_id)
        )
    ) is None
    assert await ledger.balance(db_session, portfolio_id) == STARTING_CAPITAL
    # **This assertion is what catches a missing per-portfolio `rollback()`,
    # and it catches it here rather than on the retry below.** The failed pass
    # has already executed the gate's `INSERT`; without the rollback that row
    # is still pending in *this* session, so an ordinary
    # read-your-own-uncommitted-write finds it immediately -- no second call
    # and no sibling commit is involved. Worth stating because the obvious
    # reading is that a later call "lands" the dangling claim, and that is not
    # the mechanism: contrast the isolation test above, whose `assert 2 is
    # None` genuinely does need a sibling's commit to make the row durable and
    # reads it back through a *fresh* session to prove it.
    assert (
        await db_session.scalar(
            select(CorporateActionApplication.id).where(
                CorporateActionApplication.corporate_action_id == action_id
            )
        )
    ) is None

    # The fault has cleared -- an ordinary re-run, not a special recovery path.
    second_pass = await apply_due_corporate_actions(db_session, clock, redis=redis_client)

    assert second_pass == 1
    assert await ledger.balance(db_session, portfolio_id) == STARTING_CAPITAL + Decimal("1250.00")
    credits = list(
        await db_session.scalars(
            select(CashLedgerEntry.amount).where(
                CashLedgerEntry.portfolio_id == portfolio_id,
                CashLedgerEntry.type == LedgerType.DIVIDEND,
            )
        )
    )
    assert credits == [Decimal("1250.00")]
    assert list(
        await db_session.scalars(
            select(CorporateActionApplication.portfolio_id).where(
                CorporateActionApplication.corporate_action_id == action_id
            )
        )
    ) == [portfolio_id]
    assert (
        await db_session.scalar(
            select(CorporateAction.applied_at).where(CorporateAction.id == action_id)
        )
    ) is not None


# --- A late ex-date: the retry path must not widen the candidate set ------
#
# The whole-branch review's F2. `due` selects `ex_date <= today`, so an action
# can reach the sweep days after its ex-date -- an instrument link that landed
# late, an earlier per-portfolio failure, a day the worker was down, an NSE row
# published with a past ex-date (the shape `frontend/e2e/corporate-actions.spec.ts`
# seeds). On that path the candidate set is recomputed, so a portfolio that
# opened a position *after* the ex-date became a candidate and was scaled, or
# credited, for shares it never owned. `NOW` is 09:30 IST on 2026-09-28 and
# `_EX_DATE` is that same day, so every test above runs the ordinary
# `ex_date == today` path; these push the clock a day on to reach the other one.


_NEXT_DAY = NOW + timedelta(days=1)


async def _filled_buy(
    db_session,
    *,
    portfolio_id: int,
    instrument_id: int,
    at: datetime,
    qty: Decimal = Decimal("100"),
    price: Decimal = Decimal("1250.0000"),
) -> Fill:
    """A filled buy order and its fill -- the only record this engine keeps of
    *when* a position was acquired.

    `make_holding` writes a `holdings` row with no fill behind it, which is
    right for every test about the arithmetic and useless for these: "when did
    these shares arrive" is answerable only from `fills`, through its order's
    side (`fills` carries no side of its own). Written directly rather than
    through `execute_fill`, which would need a quote, a candle, a tick store
    and a cash check to reach the same two rows -- what is under test is the
    sweep's reading of the fills log, not how a fill comes to exist.
    """
    order = Order(
        portfolio_id=portfolio_id,
        instrument_id=instrument_id,
        side=OrderSide.BUY,
        type=OrderType.MARKET,
        qty=qty,
        limit_price=None,
        validity=Validity.DAY,
        status=OrderStatus.FILLED,
        reserved_amount=None,
        placed_at=at,
    )
    db_session.add(order)
    await db_session.flush()
    fill = Fill(
        order_id=order.id,
        qty=qty,
        price=price,
        charges={},
        charges_total=Decimal("0.00"),
        data_quality=DataQuality.LIVE,
        filled_at=at,
    )
    db_session.add(fill)
    await db_session.flush()
    return fill


async def test_a_position_bought_after_a_late_actions_ex_date_is_not_adjusted(
    db_session, redis_client
) -> None:
    """F2, reproduced then fixed: the retry that scaled a portfolio which
    bought *after* the ex-date.

    Both portfolios hold 100 shares at ₹1,250 when the sweep runs on 09-29
    against an `ex_date` of 09-28. The difference is in `fills`, which is the
    only place the difference exists: `holder` bought on 09-27 and is
    genuinely entitled to the bonus; `newcomer` bought on 09-29, at prices
    the exchange had already adjusted, and owned nothing at the ex-date.

    Before the fix `newcomer` went `100.00000000/1250.0000` ->
    `200.00000000/625.0000` -- handed 100 shares it never owned. Two things
    hid that: `invested` is preserved (200 x 625 == 100 x 1250), so a cost
    basis looks untouched while the market position doubles against an
    already-adjusted price; and §4.7's invariant 2 cannot catch it, because
    the replay folds the application row in and agrees with the engine by
    design. Which is also why the fix is a *selection* fence: `newcomer`
    records no application row, so the replay folds no factor for it and
    still agrees.
    """
    clock = FakeClock(_NEXT_DAY)
    holder = await make_portfolio(db_session, "ex-holder@example.com")
    newcomer = await make_portfolio(db_session, "ex-newcomer@example.com")
    instrument = await make_instrument(db_session, symbol="LATEEX1", isin="INELATEEX1AB")
    holder_holding = await make_holding(db_session, holder.id, instrument.id)
    newcomer_holding = await make_holding(db_session, newcomer.id, instrument.id)
    await _filled_buy(
        db_session,
        portfolio_id=holder.id,
        instrument_id=instrument.id,
        at=NOW - timedelta(days=1),  # 09-27, before the 09-28 ex-date
    )
    await _filled_buy(
        db_session,
        portfolio_id=newcomer.id,
        instrument_id=instrument.id,
        at=_NEXT_DAY,  # 09-29, after it
    )
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.BONUS,
        subject="Bonus 1:1",
        price_factor=Decimal("0.5"),
    )

    claimed = await apply_due_corporate_actions(db_session, clock, redis=redis_client)

    # The newcomer's own figures first, deliberately -- the same ordering
    # `test_a_pending_limit_order_is_cancelled_and_its_reservation_released`
    # uses and for the same reason. Every assertion here breaks if the fence
    # goes, and this is the one whose numbers say what went wrong: the review
    # reproduced `100.00000000/1250.0000` becoming `200.00000000/625.0000`.
    assert await _stored(db_session, newcomer_holding) == (
        Decimal("100.00000000"),
        Decimal("1250.0000"),
    )
    assert await _stored(db_session, holder_holding) == (
        Decimal("200.00000000"),
        Decimal("625.0000"),
    )
    assert claimed == 1
    # Not recorded either, which is what keeps §4.7's replay true for it: a
    # gate row with no adjustment behind it would make invariant 2 false for
    # this portfolio permanently and silently.
    assert await _applications(db_session, action) == [holder.id]
    # The action still completes -- `newcomer` was never a candidate, so
    # nothing failed and there is nothing to retry.
    assert await _applied_at(db_session, action) == clock.now()


async def test_a_dividend_is_not_credited_on_a_position_bought_after_a_late_ex_date(
    db_session, redis_client
) -> None:
    """F2's other half: §3.4 row 2 says *"qty held at ex-date"*, and on the
    retry path the current qty is not that.

    Same two portfolios, same 09-28 ex-date, swept on 09-29, under a dividend
    instead of a bonus. `newcomer` bought on 09-29 and is entitled to
    nothing: an NSE dividend belongs to whoever held the shares going into
    the ex-date, and the stock was marked down by it on that date, which is
    the whole reason a later buyer paying the lower price has no claim on it.
    """
    clock = FakeClock(_NEXT_DAY)
    holder = await make_portfolio(db_session, "div-ex-holder@example.com")
    newcomer = await make_portfolio(db_session, "div-ex-newcomer@example.com")
    instrument = await make_instrument(db_session, symbol="LATEDIV1", isin="INELATEDIV1A")
    await make_holding(db_session, holder.id, instrument.id)
    await make_holding(db_session, newcomer.id, instrument.id)
    await _filled_buy(
        db_session,
        portfolio_id=holder.id,
        instrument_id=instrument.id,
        at=NOW - timedelta(days=1),
    )
    await _filled_buy(
        db_session, portfolio_id=newcomer.id, instrument_id=instrument.id, at=_NEXT_DAY
    )
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.DIVIDEND,
        subject="Dividend - Rs 12.50 Per Share",
        dividend_amount=Decimal("12.5000"),
    )

    claimed = await apply_due_corporate_actions(db_session, clock, redis=redis_client)

    # The money first, for the same reason as the bonus test above: without
    # the fence this reads ₹1,250.00 credited to a portfolio that owned
    # nothing on the ex-date.
    assert await _dividend_credit(db_session, newcomer.id) is None
    assert await ledger.balance(db_session, newcomer.id) == STARTING_CAPITAL
    assert await _dividend_credit(db_session, holder.id) == Decimal("1250.00")
    assert claimed == 1
    assert await _applications(db_session, action) == [holder.id]


async def test_a_late_action_still_reaches_a_portfolio_the_fills_log_cannot_date(
    db_session, redis_client
) -> None:
    """The direction the ex-date fence is deliberately conservative in, and
    the two shapes that reach it.

    Excluding a portfolio that *did* hold at the ex-date is the harmful
    mistake: it leaves a real position unscaled against an exchange-adjusted
    price feed forever, which is the same argument that makes Ruling 19 apply
    a split to an *archived* portfolio. So the fence acts only on evidence it
    actually has, and both arms of that are measured here against one 09-28
    bonus swept on 09-29:

    * **`undated` holds 100 shares with no fill behind them at all.** The
      fills join is an inner join, so there is no row to exclude it by and it
      is scaled exactly as it would have been before the fence existed. In
      production `fills.py` is the only writer of `holdings`, so this shape
      does not arise there -- but it is every direct test fixture and the e2e
      spec's own seeded holding, and the point is which way the fence errs
      when the log cannot date a position.
    * **`rescaled` bought its whole position on 09-29 *and* already has a
      factor-bearing application recorded inside the window** (an
      earlier-ex-date bonus, itself applied late, on this same instrument).
      That suspends the *selection's* exclusion, because the comparison it
      makes -- "the fills since the ex-date already account for everything
      held" -- is only valid while nothing but fills has moved that
      quantity. A consolidation (`price_factor > 1`) applied inside the
      window shrinks a holding while the fill sum keeps its full magnitude,
      which could make a genuine holder look like a latecomer; rather than
      reason about which factors can do that, any factor in the window
      returns this portfolio to the applier. Until T12-R4 the applier then
      scaled it whole, to 200 @ 625 -- the imprecision the deferred note
      carried as F6. Now the applier dates it itself (`_since_the_ex_date`):
      the earlier action went ex *before* this one, so it does not make the
      holding's share base later than the ex-date's, and the window's 100
      bought account for all 100 held. Nothing was held at the ex-date, so it
      is visited and recorded (the replay folds 0 / 0.5 = 0) and left at
      100 @ 1,250.

    **`newcomer` is here to make that `NOT EXISTS` correlated rather than
    merely present.** It is the same latecomer shape as `rescaled` -- a whole
    position bought on 09-29 -- with no application row of its own, and it
    must still be excluded. An uncorrelated `EXISTS` ("has *anyone* had a
    factor applied to this instrument since the boundary") would be satisfied
    by `rescaled`'s row and would exempt `newcomer` too, which is the
    shadowed-predicate shape that has cost this project several non-firing
    mutations. Measured: dropping the
    `CorporateActionApplication.portfolio_id == Holding.portfolio_id` clause
    fails this test on `newcomer`'s figures.
    """
    clock = FakeClock(_NEXT_DAY)
    undated = await make_portfolio(db_session, "ex-undated@example.com")
    rescaled = await make_portfolio(db_session, "ex-rescaled@example.com")
    newcomer = await make_portfolio(db_session, "ex-plain-newcomer@example.com")
    instrument = await make_instrument(db_session, symbol="LATEEV1", isin="INELATEEV1AB")
    undated_holding = await make_holding(db_session, undated.id, instrument.id)
    rescaled_holding = await make_holding(db_session, rescaled.id, instrument.id)
    newcomer_holding = await make_holding(db_session, newcomer.id, instrument.id)
    for portfolio_id in (rescaled.id, newcomer.id):
        await _filled_buy(
            db_session, portfolio_id=portfolio_id, instrument_id=instrument.id, at=_NEXT_DAY
        )
    # The earlier action, already applied to `rescaled` inside the window --
    # written directly, because what matters is only that the gate row exists
    # with a factor behind it and a time inside the window.
    earlier = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.SPLIT,
        subject="From Rs 10/- Per Share To Rs 5/- Per Share",
        price_factor=Decimal("0.5"),
        ex_date=_EX_DATE - timedelta(days=1),
        applied_at=_NEXT_DAY,
    )
    db_session.add(
        CorporateActionApplication(
            corporate_action_id=earlier.id, portfolio_id=rescaled.id, applied_at=_NEXT_DAY
        )
    )
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.BONUS,
        subject="Bonus 1:1",
        price_factor=Decimal("0.5"),
    )

    claimed = await apply_due_corporate_actions(db_session, clock, redis=redis_client)

    # Figures before the count, so a fence that over-reaches reports the
    # position it left unscaled rather than only a smaller number.
    assert await _stored(db_session, undated_holding) == (
        Decimal("200.00000000"),
        Decimal("625.0000"),
    )
    assert await _stored(db_session, rescaled_holding) == (
        Decimal("100.00000000"),
        Decimal("1250.0000"),
    )
    assert await _stored(db_session, newcomer_holding) == (
        Decimal("100.00000000"),
        Decimal("1250.0000"),
    )
    assert claimed == 2
    assert await _applications(db_session, action) == sorted([undated.id, rescaled.id])


async def test_a_dividend_sharing_an_ex_date_with_a_bonus_is_credited_first(
    db_session, redis_client
) -> None:
    """One ex-date, two actions, and the order of the two is arithmetic.

    A company announcing a bonus and a dividend with the same ex-date is
    ordinary. The dividend's per-share amount was declared against the
    *pre*-bonus share count, so crediting it after the bonus pays it on a
    quantity that did not exist when it was declared. `due` was ordered
    `ex_date ASC, id ASC` -- pure ingest order within a day -- so whichever
    row NSE's file listed first won that race: with the bonus first, 100
    shares became 200 and ₹12.50 a share paid ₹2,500 instead of ₹1,250.

    The bonus is seeded first here on purpose, so `id ASC` alone would still
    put it first; the ordering under test is the `price_factor IS NOT NULL`
    key between them. Both halves are asserted, because "the dividend was
    right" and "the bonus still happened" are different facts and a sort key
    that dropped one of the two rows would satisfy only the first.
    """
    clock = FakeClock(NOW)
    portfolio = await make_portfolio(db_session, "same-ex-date@example.com")
    instrument = await make_instrument(db_session, symbol="SAMEEX1", isin="INESAMEEX1AB")
    holding = await make_holding(db_session, portfolio.id, instrument.id)
    bonus = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.BONUS,
        subject="Bonus 1:1",
        price_factor=Decimal("0.5"),
    )
    dividend = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.DIVIDEND,
        subject="Dividend - Rs 12.50 Per Share",
        dividend_amount=Decimal("12.5000"),
    )
    assert bonus.id < dividend.id

    claimed = await apply_due_corporate_actions(db_session, clock, redis=redis_client)

    assert claimed == 2
    # 100 shares at ₹12.50, not 200: the quantity the dividend was declared
    # against.
    assert await _dividend_credit(db_session, portfolio.id) == Decimal("1250.00")
    assert await _stored(db_session, holding) == (Decimal("200.00000000"), Decimal("625.0000"))


async def test_a_late_action_with_no_candidates_at_all_still_completes(
    db_session, redis_client
) -> None:
    """A late action whose instrument nobody holds and nobody has an order on.

    Ordinary, and the one path through the ex-date fence that has no candidate
    to judge: a dividend ingested with a past ex-date (NSE publishes those) on
    a stock none of this engine's portfolios has ever touched. The fence runs
    its query against an empty candidate list -- `IN ()`, which SQLAlchemy
    renders as a false predicate -- and the sweep completes rather than
    leaving the action to be re-selected every day forever.
    """
    clock = FakeClock(_NEXT_DAY)
    await make_portfolio(db_session, "no-candidates@example.com")
    instrument = await make_instrument(db_session, symbol="NOCAND1", isin="INENOCAND1AB")
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.DIVIDEND,
        subject="Dividend - Rs 12.50 Per Share",
        dividend_amount=Decimal("12.5000"),
    )

    claimed = await apply_due_corporate_actions(db_session, clock, redis=redis_client)

    assert claimed == 0
    assert await _applications(db_session, action) == []
    assert await _applied_at(db_session, action) == clock.now()


# --- ISIN-successions Task 3b: historical actions ingested years late ------
#
# The ETF and SME history (`make corporate-actions-history WRITE=1`) and the
# linker's third pass make thousands of historical actions due at once:
# `applied_at` NULL, `ex_date` in 2016-2026, now linked. Every live position
# was opened after the platform went live (2026-09-30), so every one of them
# is a latecomer to every such action.


async def test_a_historical_unit_split_ingested_late_never_touches_a_live_position(
    db_session, redis_client
) -> None:
    """GOLDBEES's 100:1 unit split (ex 2019-12-19, factor 0.01), linked years
    late, against a holder who bought on 09-29: not scaled, and the action
    completes. Scaled, the holding would read 10,000 units at ₹12.50.
    """
    clock = FakeClock(_NEXT_DAY)
    owner = await make_portfolio(db_session, "late-etf@example.com")
    instrument = await make_instrument(db_session, symbol="GOLDBEES", isin="INF732E01102")
    holding = await make_holding(db_session, owner.id, instrument.id)
    await _filled_buy(db_session, portfolio_id=owner.id, instrument_id=instrument.id, at=_NEXT_DAY)
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.SPLIT,
        subject="Face Value Split (Sub-Division) - From Rs 100/- To Rs 1/-",
        price_factor=Decimal("0.01"),
        ex_date=date(2019, 12, 19),
    )

    reach = await sweep_reach(
        db_session,
        instrument_id=instrument.id,
        ex_date=date(2019, 12, 19),
        price_factor=Decimal("0.01"),
        today=date(2026, 9, 29),
    )
    assert (reach.visited, reach.latecomers) == ((), (owner.id,))

    claimed = await apply_due_corporate_actions(db_session, clock, redis=redis_client)

    assert claimed == 0
    assert await _stored(db_session, holding) == (Decimal("100.00000000"), Decimal("1250.0000"))
    assert await _applications(db_session, action) == []
    assert await _applied_at(db_session, action) == clock.now()


async def test_sweep_reach_visits_an_on_time_holder_without_the_latecomer_fence(
    db_session,
) -> None:
    """On the ex-date itself (`ex_date == today`) the fence is not consulted:
    a holder who bought *that morning* is still visited, because at 08:45 the
    market has not opened and no such fill exists in production."""
    owner = await make_portfolio(db_session, "on-time@example.com")
    instrument = await make_instrument(db_session, symbol="ONTIME", isin="INEONTIME0AB")
    await make_holding(db_session, owner.id, instrument.id)
    await _filled_buy(db_session, portfolio_id=owner.id, instrument_id=instrument.id, at=NOW)

    reach = await sweep_reach(
        db_session,
        instrument_id=instrument.id,
        ex_date=_EX_DATE,
        price_factor=Decimal("0.5"),
        today=_EX_DATE,
    )
    assert (reach.visited, reach.latecomers) == ((owner.id,), ())


# --- M3e Task 11: the hold-back reaches only what an action can affect -------
#
# The whole-branch review's F1 and F7. `hold_back` is built by the 08:45 job
# from the Arena side (`live_data.hold_backs`); here it is passed directly, so
# each test names exactly which listings the model portfolio's books touch.
#
# Instants, by hand: `NOW` is 2026-09-28 04:00 UTC, 09:30 IST on `_EX_DATE`.
# The ex-date boundary is midnight IST, 2026-09-27 18:30 UTC.

_BEHIND_SINCE = date(2026, 9, 25)  # the Friday before `_EX_DATE`: one session behind
_BOUNDARY = datetime(2026, 9, 27, 18, 30, tzinfo=UTC)
_OPEN = datetime(2026, 9, 28, 3, 45, tzinfo=UTC)  # 09:15 IST on `_EX_DATE`


def _behind_on(*instrument_ids: int) -> HoldBack:
    return HoldBack(first_unbooked=_BEHIND_SINCE, instruments=frozenset(instrument_ids))


async def _status_and_reason(db_session, order_id: int) -> tuple[str, str | None]:
    row = (
        await db_session.execute(
            select(Order.status, Order.cancel_reason)
            .where(Order.id == order_id)
            .execution_options(populate_existing=True)
        )
    ).one()
    return row[0], row[1]


async def _recorded_for(db_session, action_id: int) -> list[int]:
    return list(
        await db_session.scalars(
            select(CorporateActionApplication.portfolio_id)
            .where(CorporateActionApplication.corporate_action_id == action_id)
            .order_by(CorporateActionApplication.portfolio_id)
        )
    )


async def test_a_held_back_model_portfolio_never_holds_back_a_user_holder(
    db_session, redis_client
) -> None:
    """F7, the review's probe (a), with F1's "a model that does hold the
    instrument still holds the action back". The model holds the split's
    instrument and is one session behind: it is skipped and the action left
    unstamped -- and the user holding the same instrument is scaled now,
    100 @ 1,250 to 500 @ 250. The review's sabotage (skip every portfolio
    whenever anything is held) left 172 tests green; this one fails on it."""
    clock = FakeClock(NOW)
    user = await make_portfolio(db_session, "t11-user@example.com")
    model = await _make_model_portfolio(db_session, strategy_code="T11_HELD")
    instrument = await make_instrument(db_session, symbol="T11A", isin="INET11A00001")
    user_holding = await make_holding(db_session, user.id, instrument.id)
    model_holding = await make_holding(db_session, model.id, instrument.id)
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.SPLIT,
        subject="From Rs 10/- Per Share To Rs 2/- Per Share",
        price_factor=Decimal("0.2"),
    )
    await db_session.commit()

    claimed = await apply_due_corporate_actions(
        db_session, clock, redis=redis_client, hold_back={model.id: _behind_on(instrument.id)}
    )

    assert claimed == 1
    assert await _stored(db_session, user_holding) == (Decimal("500.00000000"), Decimal("250.0000"))
    assert await _stored(db_session, model_holding) == (
        Decimal("100.00000000"),
        Decimal("1250.0000"),
    )
    assert await _recorded_for(db_session, action.id) == [user.id]
    assert await _applied_at(db_session, action) is None


async def test_a_model_portfolio_holding_nothing_on_the_instrument_does_not_hold_it_back(
    db_session, redis_client
) -> None:
    """F1. The model is behind, but its books touch only another listing, so
    the split cannot reach them: it is applied to the user and stamped, and
    never re-offered. Before the narrowing it stayed unstamped for as long as
    the model stayed behind."""
    clock = FakeClock(NOW)
    user = await make_portfolio(db_session, "t11-other@example.com")
    model = await _make_model_portfolio(db_session, strategy_code="T11_ELSEWHERE")
    instrument = await make_instrument(db_session, symbol="T11B", isin="INET11B00001")
    elsewhere = await make_instrument(db_session, symbol="T11C", isin="INET11C00001")
    user_holding = await make_holding(db_session, user.id, instrument.id)
    await make_holding(db_session, model.id, elsewhere.id)
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.SPLIT,
        subject="From Rs 10/- Per Share To Rs 2/- Per Share",
        price_factor=Decimal("0.2"),
    )
    await db_session.commit()

    await apply_due_corporate_actions(
        db_session, clock, redis=redis_client, hold_back={model.id: _behind_on(elsewhere.id)}
    )

    assert await _stored(db_session, user_holding) == (Decimal("500.00000000"), Decimal("250.0000"))
    assert await _applied_at(db_session, action) == NOW


async def test_a_model_portfolio_on_another_listing_of_the_company_still_holds_it_back(
    db_session, redis_client
) -> None:
    """F1's "or its successions chain". The model's books name the
    predecessor (a holding not yet migrated, or a signal on it); the split is
    on the successor. Same company, so the action can reach the model's books
    and it is held back, while the user on the successor is applied."""
    clock = FakeClock(NOW)
    user = await make_portfolio(db_session, "t11-chain@example.com")
    model = await _make_model_portfolio(db_session, strategy_code="T11_CHAIN")
    predecessor = await make_instrument(db_session, symbol="T11P", isin="INET11P00001")
    successor = await make_instrument(db_session, symbol="T11S", isin="INET11S00001")
    db_session.add(
        InstrumentSuccession(
            predecessor_id=predecessor.id,
            successor_id=successor.id,
            effective_date=_EX_DATE - timedelta(days=10),
            rule="auto",
            status="active",
            price_factor=None,
            evidence="test fixture",
            detected_at=NOW,
        )
    )
    user_holding = await make_holding(db_session, user.id, successor.id)
    action = await _seed_action(
        db_session,
        successor,
        kind=ActionKind.SPLIT,
        subject="From Rs 10/- Per Share To Rs 2/- Per Share",
        price_factor=Decimal("0.2"),
    )
    await db_session.commit()

    await apply_due_corporate_actions(
        db_session, clock, redis=redis_client, hold_back={model.id: _behind_on(predecessor.id)}
    )

    assert await _stored(db_session, user_holding) == (Decimal("500.00000000"), Decimal("250.0000"))
    assert await _applied_at(db_session, action) is None


async def test_a_model_portfolio_not_behind_the_ex_date_holds_nothing_back(
    db_session, redis_client
) -> None:
    """T6-R21's own half of `HoldBack.reaches`: a model whose first unbooked
    session is the ex-date itself has booked everything before it, so even
    holding the instrument it is applied now, with everyone else."""
    clock = FakeClock(NOW)
    model = await _make_model_portfolio(db_session, strategy_code="T11_CURRENT")
    instrument = await make_instrument(db_session, symbol="T11D", isin="INET11D00001")
    model_holding = await make_holding(db_session, model.id, instrument.id)
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.SPLIT,
        subject="From Rs 10/- Per Share To Rs 2/- Per Share",
        price_factor=Decimal("0.2"),
    )
    await db_session.commit()

    current = HoldBack(first_unbooked=_EX_DATE, instruments=frozenset({instrument.id}))
    await apply_due_corporate_actions(
        db_session, clock, redis=redis_client, hold_back={model.id: current}
    )

    assert await _stored(db_session, model_holding) == (
        Decimal("500.00000000"),
        Decimal("250.0000"),
    )
    assert await _applied_at(db_session, action) == NOW


async def test_a_users_post_split_limit_order_survives_a_re_offer(db_session, redis_client) -> None:
    """F1(c), the review's measured probe. A model holding the instrument is
    behind, so the split stays unstamped and the next morning's sweep offers
    it again. A user who placed a limit order at 12:30 IST on the ex-date, at
    post-split prices, is a first-time candidate on that re-offer (the
    pending-limit-order arm). Fenced on the late claim's own time, the order
    was cancelled; fenced at the ex-date (T11-R2's midnight, now T12-R2's
    09:15 open) it is kept.

    The gate row is asserted too: it proves the re-offer really visited the
    latecomer, so the order survives the fence and not a missed visit."""
    holder = await make_portfolio(db_session, "t11-holder@example.com")
    latecomer = await make_portfolio(db_session, "t11-late@example.com")
    model = await _make_model_portfolio(db_session, strategy_code="T11_REOFFER")
    instrument = await make_instrument(db_session, symbol="T11E", isin="INET11E00001")
    await make_holding(db_session, holder.id, instrument.id)
    await make_holding(db_session, model.id, instrument.id)
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.SPLIT,
        subject="From Rs 10/- Per Share To Rs 2/- Per Share",
        price_factor=Decimal("0.2"),
    )
    await db_session.commit()
    behind = {model.id: _behind_on(instrument.id)}

    await apply_due_corporate_actions(
        db_session, FakeClock(NOW), redis=redis_client, hold_back=behind
    )
    await db_session.commit()
    assert await _applied_at(db_session, action) is None

    order = await _pending_order(
        db_session,
        FakeClock(NOW + timedelta(hours=3)),
        portfolio_id=latecomer.id,
        instrument_id=instrument.id,
        order_type=OrderType.LIMIT,
    )
    await db_session.commit()

    await apply_due_corporate_actions(
        db_session, FakeClock(NOW + timedelta(days=1)), redis=redis_client, hold_back=behind
    )
    await db_session.commit()

    assert await _recorded_for(db_session, action.id) == sorted([holder.id, latecomer.id])
    assert await _status_and_reason(db_session, order.id) == (OrderStatus.PENDING, None)
    assert await _applied_at(db_session, action) is None


async def test_a_late_first_claim_cancels_only_orders_placed_before_the_ex_dates_open(
    db_session, redis_client
) -> None:
    """T12-R2's boundary, to the minute. A split first offered two days late
    (the worker was down, say) reaches two order-only users. The order placed
    at 09:14 IST on the ex-date was priced on the previous close, the only
    quote there was before the open, and is cancelled; the one placed at 09:16
    IST was priced on the adjusted quote and is kept. T11-R2's midnight fence
    kept both; a fence on the claim's own time cancels both."""
    before = await make_portfolio(db_session, "t12-before@example.com")
    after = await make_portfolio(db_session, "t12-after@example.com")
    instrument = await make_instrument(db_session, symbol="T12F", isin="INET12F00001")
    stale = await _pending_order(
        db_session,
        FakeClock(_OPEN - timedelta(minutes=1)),
        portfolio_id=before.id,
        instrument_id=instrument.id,
        order_type=OrderType.LIMIT,
    )
    fresh = await _pending_order(
        db_session,
        FakeClock(_OPEN + timedelta(minutes=1)),
        portfolio_id=after.id,
        instrument_id=instrument.id,
        order_type=OrderType.LIMIT,
    )
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.SPLIT,
        subject="From Rs 10/- Per Share To Rs 2/- Per Share",
        price_factor=Decimal("0.2"),
    )
    await db_session.commit()

    late = FakeClock(NOW + timedelta(days=2))
    claimed = await apply_due_corporate_actions(db_session, late, redis=redis_client)
    await db_session.commit()

    assert claimed == 2
    assert await _status_and_reason(db_session, stale.id) == (
        OrderStatus.CANCELLED,
        CancelReason.CORPORATE_ACTION,
    )
    assert await _status_and_reason(db_session, fresh.id) == (OrderStatus.PENDING, None)
    assert await _applied_at(db_session, action) == NOW + timedelta(days=2)


async def test_a_same_day_late_claim_spares_the_orders_placed_after_the_open(
    db_session, redis_client
) -> None:
    """T12-R2, the case T11-R2 left open (the T11 re-review's N-2). The 08:45
    run failed and the job was redelivered, so the first claim lands at 11:00
    IST on the ex-date itself. An order placed at 09:14 is stale and is
    cancelled; one placed at 10:00, on the adjusted quote, is kept. T11-R2
    called any claim before midnight "on time" and fenced it on its own 11:00,
    so it cancelled both."""
    before = await make_portfolio(db_session, "t12-sd-before@example.com")
    after = await make_portfolio(db_session, "t12-sd-after@example.com")
    instrument = await make_instrument(db_session, symbol="T12S", isin="INET12S00001")
    stale = await _pending_order(
        db_session,
        FakeClock(_OPEN - timedelta(minutes=1)),
        portfolio_id=before.id,
        instrument_id=instrument.id,
        order_type=OrderType.LIMIT,
    )
    fresh = await _pending_order(
        db_session,
        FakeClock(_OPEN + timedelta(minutes=45)),
        portfolio_id=after.id,
        instrument_id=instrument.id,
        order_type=OrderType.LIMIT,
    )
    await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.SPLIT,
        subject="From Rs 10/- Per Share To Rs 2/- Per Share",
        price_factor=Decimal("0.2"),
    )
    await db_session.commit()

    claimed = await apply_due_corporate_actions(
        db_session, FakeClock(_OPEN + timedelta(hours=1, minutes=45)), redis=redis_client
    )
    await db_session.commit()

    assert claimed == 2
    assert await _status_and_reason(db_session, stale.id) == (
        OrderStatus.CANCELLED,
        CancelReason.CORPORATE_ACTION,
    )
    assert await _status_and_reason(db_session, fresh.id) == (OrderStatus.PENDING, None)


async def _claimed_at(db_session, action: CorporateAction, portfolio_id: int, at: datetime) -> None:
    """A gate row as an earlier pass left it: claimed at `at`."""
    db_session.add(
        CorporateActionApplication(
            corporate_action_id=action.id, portfolio_id=portfolio_id, applied_at=at
        )
    )
    await db_session.flush()


async def test_a_later_re_run_of_an_on_time_claim_still_repairs_its_leftover(
    db_session, redis_client
) -> None:
    """The fence keys "late" on when the pair was *claimed*, not on today.
    Claimed on time at 08:45 IST on the ex-date (`_BEFORE_OPEN`), the pass
    should have cancelled an order placed at 08:15 that morning and did not (a
    failure between two `cancel_order` commits). A re-run the next day is past
    the ex-date, but it is repairing an on-time claim, so it fences on the
    claim and cancels it. (Until fix round 12b this claimed at 09:30, which
    T12-R2 makes a same-day *late* claim fenced at the open.)"""
    portfolio = await make_portfolio(db_session, "t11-repair@example.com")
    instrument = await make_instrument(db_session, symbol="T11G", isin="INET11G00001")
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.SPLIT,
        subject="From Rs 10/- Per Share To Rs 2/- Per Share",
        price_factor=Decimal("0.2"),
    )
    leftover = await _pending_order(
        db_session,
        FakeClock(_BEFORE_OPEN - timedelta(minutes=30)),
        portfolio_id=portfolio.id,
        instrument_id=instrument.id,
        order_type=OrderType.LIMIT,
    )
    await _claimed_at(db_session, action, portfolio.id, _BEFORE_OPEN)
    await db_session.commit()

    applied = await apply_to_portfolio(
        db_session,
        FakeClock(NOW + timedelta(days=1)),
        action=action,
        portfolio_id=portfolio.id,
        redis=redis_client,
    )

    assert applied.already_applied is True
    assert applied.cancelled_order_ids == (leftover.id,)


async def test_an_on_time_claims_re_run_spares_an_order_placed_between_the_claim_and_the_open(
    db_session, redis_client
) -> None:
    """The on-time half of `min(claim, open)` (T12-R2; the review's M-4,
    probe P4). Claimed at 08:45 IST on the ex-date; an order placed at 08:50,
    after the claim and before the open; a re-run at 10:45. The fence is the
    claim, 08:45, so the order survives. A fence at the open would cancel it
    on the re-run, days after the pass that should have decided it. (That
    such an order was priced on the old close is T12-R2's named cost: it
    predates T12, and the direction is a kept order.)"""
    portfolio = await make_portfolio(db_session, "t12b-ontime-rerun@example.com")
    instrument = await make_instrument(db_session, symbol="T12OR", isin="INET12OR0001")
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.SPLIT,
        subject="From Rs 10/- Per Share To Rs 2/- Per Share",
        price_factor=Decimal("0.2"),
    )
    after_claim = await _pending_order(
        db_session,
        FakeClock(_BEFORE_OPEN + timedelta(minutes=5)),
        portfolio_id=portfolio.id,
        instrument_id=instrument.id,
        order_type=OrderType.LIMIT,
    )
    await _claimed_at(db_session, action, portfolio.id, _BEFORE_OPEN)
    await db_session.commit()

    applied = await apply_to_portfolio(
        db_session,
        FakeClock(_BEFORE_OPEN + timedelta(hours=2)),
        action=action,
        portfolio_id=portfolio.id,
        redis=redis_client,
    )

    assert applied.already_applied is True
    assert applied.cancelled_order_ids == ()
    assert await _status_and_reason(db_session, after_claim.id) == (OrderStatus.PENDING, None)


async def test_a_later_re_run_of_a_late_claim_spares_what_the_claim_spared(
    db_session, redis_client
) -> None:
    """The other side of the same rule. Claimed late, a day after the
    ex-date, the pass kept an order placed at 11:30 IST on the ex-date (after
    the open). A re-run two days on must keep it too: fenced on the claim's
    own time it would cancel what the first pass deliberately spared.

    **The gate row is the shape T11's code wrote** (a claim the day after),
    and the re-run fences it at the open, not at T11-R2's midnight (T12-R2).
    So the order placed at 09:00 IST on the ex-date, priced before the open,
    is cancelled now where T11's own pass would have spared it. No such row
    existed in `paperbull` when T12-R2 was made (0 gate rows, read-only,
    2026-12-13)."""
    portfolio = await make_portfolio(db_session, "t11-spare@example.com")
    instrument = await make_instrument(db_session, symbol="T11H", isin="INET11H00001")
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.SPLIT,
        subject="From Rs 10/- Per Share To Rs 2/- Per Share",
        price_factor=Decimal("0.2"),
    )
    spared = await _pending_order(
        db_session,
        FakeClock(NOW + timedelta(hours=2)),
        portfolio_id=portfolio.id,
        instrument_id=instrument.id,
        order_type=OrderType.LIMIT,
    )
    pre_open = await _pending_order(
        db_session,
        FakeClock(_OPEN - timedelta(minutes=15)),
        portfolio_id=portfolio.id,
        instrument_id=instrument.id,
        order_type=OrderType.LIMIT,
    )
    await _claimed_at(db_session, action, portfolio.id, NOW + timedelta(days=1))
    await db_session.commit()

    applied = await apply_to_portfolio(
        db_session,
        FakeClock(NOW + timedelta(days=2)),
        action=action,
        portfolio_id=portfolio.id,
        redis=redis_client,
    )

    assert applied.already_applied is True
    assert applied.cancelled_order_ids == (pre_open.id,)
    assert await _status_and_reason(db_session, spared.id) == (OrderStatus.PENDING, None)
