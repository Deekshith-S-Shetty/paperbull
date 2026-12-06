"""What one corporate action does to one portfolio, and then to every

portfolio: the arithmetic, the plumbing, then the sweep. Spec §3.4's two
portfolio rows live here, and Task 6's caller that drives them over the
whole system.

**Three layers, deliberately in one file, and the lines between them
matter.**

* `adjust()` and everything above it is **pure arithmetic** -- no session, no
  I/O, no clock, plain `Decimal`s in and out. That is not a historical
  accident to be tidied away: it is what lets the §4.7 invariant suite check
  the engine's numbers against a function it can call with no database at
  all, and what keeps the one genuinely subtle thing in this module (the
  reciprocal factor, below) testable in isolation.
* `apply_to_portfolio()` and everything below it up to `_candidate_portfolios`
  is **the application** -- locks, a holding, an exit plan, pending orders,
  the cash ledger, for one action and one portfolio. It calls `adjust()`;
  `adjust()` knows nothing about it.
* `apply_due_corporate_actions()` and `_candidate_portfolios` are **the
  sweep** -- every unapplied, due action, across every portfolio worth
  visiting for it. It calls `apply_to_portfolio()` once per (action,
  portfolio) pair and commits once per call; neither of the first two layers
  knows this one exists.

They share a file because splitting them would scatter ~50 lines of
arithmetic, its only caller, and that caller's own only caller across three
modules that all change together. An earlier version of this docstring said
"No session, no I/O" of the whole module, which stopped being true the
moment the second layer arrived -- rewritten rather than left, because a
docstring is the claim a reader checks a file against and the most-read line
in it should not be false.

**Tick alignment belongs to the second layer for a reason** (see
`_aligned_plan_figures`): the tick size is a column on `instruments`, so
aligning needs a database read. Pushing that into `adjust()` would cost the
purity above for nothing. Do not let the second layer leak into the first.

**The one fact that makes the arithmetic worth writing on its own.** Spec
§3.4's table describes the effect in terms of a ratio `r`: "Holding qty x r;
avg cost, stop-loss, target / r". The column this module is actually handed,
`corporate_actions.price_factor`, is **not** `r` -- it is the factor the
*price* is multiplied by, which is exactly why
`market_data/candles/queries.py::apply_price_factors` uses it directly on a
candle's close. `market_data/corporate_actions/parser.py` stores, for a
bonus of `new:held` shares, `price_factor = held / (new + held)`: a 1:1
bonus (one new share for every one already held) stores **0.5**, and a
`Bonus 2:1` (two new for every one held) stores **1/3**, not 2 or 3 --
confirmed against this repo's own parametrized parser test,
`tests/market_data/test_corporate_actions.py::test_parse_subject`. So in
terms of the stored column, the spec's table inverts to:

    holdings.qty           -> qty          / price_factor
    holdings.avg_cost      -> avg_cost     * price_factor
    exit_plans.stop_loss   -> stop_loss    * price_factor
    exit_plans.target      -> target       * price_factor

A `Bonus 2:1` (stored factor 1/3) **triples** a position -- two new shares
for every one held, `qty / (1/3) == qty * 3` -- not the halving or thirding
you would get by implementing the spec's wording directly against this
column. Reading the wording literally while holding `price_factor` inverts
all four of the fields above; a 1:1 bonus would halve the position instead
of doubling it. Settling this once, here, tested, is the whole reason this
module is a separate task from the four call sites that will use it.

**Scales**, checked against the migrations that create these columns (not
assumed from the spec):

    holdings.qty                     NUMERIC(18, 8)  alembic 0014_orders_fills_holdings.py
    holdings.avg_cost                NUMERIC(14, 4)  alembic 0014_orders_fills_holdings.py
    exit_plans.stop_loss             NUMERIC(14, 4)  alembic 0016_exit_plans.py
    exit_plans.target                NUMERIC(14, 4)  alembic 0016_exit_plans.py
    corporate_actions.price_factor   NUMERIC(20, 10) alembic 0006_corporate_actions.py

Every returned figure is quantized to its *own* stored scale with explicit
`ROUND_HALF_UP` -- never `float`, and never Python's `ROUND_HALF_EVEN`
context default -- matching the rounding convention used everywhere else
money or quantity is computed in this codebase (`pricing.py`, `charges.py`,
`candles/queries.py::apply_price_factors`).

**Non-terminating division is not hypothetical.** `Bonus 2:1`'s stored
factor is 1/3, and `price_factor` itself is a NUMERIC(20,10) column, so by
the time this module ever sees it in production it is already rounded to
ten decimal places (e.g. `Decimal("0.3333333333")`), not an infinite-
precision fraction. Dividing `qty` by that is still a repeating decimal at
`holdings.qty`'s 8-place scale, and quantizing it with explicit
`ROUND_HALF_UP` is the only thing this module does about it -- there is no
attempt to detect or special-case a non-terminating quotient, because
`Decimal.quantize` already does the right, auditable thing with an explicit
rounding mode.

**A split or bonus is not a gain or a loss.** In exact arithmetic,
`(qty / f) * (avg_cost * f) == qty * avg_cost` for any nonzero `f` -- the
factor cancels, so the position is worth exactly what it was, in a different
number of shares. But `holdings.qty` and `holdings.avg_cost` are stored at
*different* scales (8dp vs 4dp), and most factors (anything that is not a
clean decimal like 0.5 or 0.2) make at least one side a repeating decimal
that cannot be represented exactly at its own scale. Each figure here is
rounded independently to its own column's scale -- never by deriving one
field from the other to force an exact match, which would couple two
otherwise-independent stored columns for no reason a reader of either one
would expect.

**The resulting deviation is bounded by `adjusted.qty * Decimal("0.00005")`
-- it is NOT sub-paisa, and must not be described as such.** `0.00005` is
half of `avg_cost`'s own `0.0001` quantum: `avg_cost`'s rounding error is
at most that much per share, carried across every share of the *adjusted*
position, which is where almost all of the deviation comes from (`qty`'s
own rounding contributes a second term bounded by
`avg_cost * Decimal("0.000000005")` -- half of qty's last place -- many
orders of magnitude smaller for any realistic price, so it is not what
this bound is built from). For the repo's own `Bonus 2:1` fixture (300
shares at ₹100.0000, factor `1/3`) this is a measured **3-paise drift**,
observable at `invested`'s own 4dp scale, not an unobservable rounding
artefact -- see
`test_the_position_is_worth_the_same_within_the_scale_limit_on_the_worst_case`.
A 20,000-sample sweep across 11 ordinary bonus/split ratios and realistic
(qty, avg_cost) pairs found roughly a third showing 4dp-observable drift
and no sample exceeding this bound; the worst observed was ~₹41 on a
position with over a million shares of a sub-₹10 stock.

This is a **relative** precision limit, of order `0.00005 / avg_cost` per
share -- around 1e-9 for a large-cap trading near ₹50,000, much larger
(but still a small fraction of a rupee per share) for a stock trading near
₹1. The *absolute* currency drift is that per-share figure multiplied by
the number of shares in the adjusted position, which is why the identical
bound reads as negligible on a small, high-priced holding and as tens of
rupees on a large, low-priced one -- a function of share count and price,
not of the corporate action itself or of the total value held.

**No arithmetic at these scales improves on this -- it is a schema scale
limit, not a rounding-placement choice.** Checking the fixture above against
its two neighbouring `avg_cost` quantizations confirms `33.3333` (what
`ROUND_HALF_UP` produces) is already the *closest* representable value:
`33.3332` is off by 12 paise on that position's own share count, `33.3334`
by 6, `33.3333` by 3. Reaching for exact invariance here would mean
storing the preserved cost basis directly, or widening `avg_cost`'s own
stored scale -- schema changes outside this task, not a change to how this
module rounds. The deviation is accepted, not eliminated, because at the
*current* schema it cannot be.
"""

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, cast

from redis.asyncio import Redis
from sqlalchemy import case, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.corporate_actions.models import CorporateAction
from paperbull.market_data.instruments.models import Instrument
from paperbull.platform.clock import IST, Clock
from paperbull.platform.errors import DomainError
from paperbull.trading import ledger
from paperbull.trading.enums import (
    CancelReason,
    LedgerType,
    OrderSide,
    OrderStatus,
    OrderType,
    PortfolioKind,
    PortfolioStatus,
)
from paperbull.trading.errors import OrderNotCancellable
from paperbull.trading.models import (
    CorporateActionApplication,
    ExitPlan,
    Fill,
    Holding,
    Order,
    Portfolio,
)
from paperbull.trading.orders import cancel_order
from paperbull.trading.pricing import align_to_tick

log = logging.getLogger("paperbull.trading.corporate_actions")

_QTY_SCALE = Decimal("0.00000001")  # holdings.qty NUMERIC(18, 8)
_MONEY_SCALE = Decimal("0.0001")  # avg_cost / stop_loss / target NUMERIC(14, 4)
_PAISE = Decimal("0.01")  # cash_ledger.amount NUMERIC(18, 2)

# `cash_ledger.ref_type` is String(16), and this is exactly 16 characters --
# checked, not assumed. The pair (`ref_type`, `ref_id`) is what makes a
# dividend credit traceable back to the row that caused it, which matters more
# here than for any other ledger kind: a `buy`/`sell`/`charges`/`reserve` entry
# has an order behind it that a user can open, and a dividend has nothing else.
_ACTION_REF = "corporate_action"


def _quantize(value: Decimal, scale: Decimal) -> Decimal:
    return value.quantize(scale, rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class AdjustedPosition:
    """A holding's `qty`/`avg_cost` and its exit plan's `stop_loss`/`target`,

    each already rounded to its own column's stored scale. `stop_loss` and
    `target` are `None` exactly when the corresponding input was `None` -- a
    holding with no exit plan has nothing here to adjust.
    """

    qty: Decimal
    avg_cost: Decimal
    stop_loss: Decimal | None
    target: Decimal | None


def adjust(
    *,
    qty: Decimal,
    avg_cost: Decimal,
    factor: Decimal,
    stop_loss: Decimal | None = None,
    target: Decimal | None = None,
) -> AdjustedPosition:
    """Apply one corporate action's stored `price_factor` to one holding.

    `factor` is `corporate_actions.price_factor` exactly as parsed and
    stored -- see the module docstring for why this is the reciprocal of
    the ratio the spec's own wording describes. `qty` divides by it; every
    money figure (`avg_cost`, `stop_loss`, `target`) multiplies by it.

    `factor` must be strictly positive: `parser.py` only ever divides two
    positive share counts (a bonus) or two positive face values (a split),
    so a stored `price_factor` is always > 0. A non-positive factor reaching
    this function means the caller passed something that was never a real
    corporate action's stored factor, so this raises rather than silently
    producing a zero or negative position.
    """
    if factor <= 0:
        raise ValueError(f"adjust: price_factor must be positive, got {factor!r}")

    return AdjustedPosition(
        qty=_quantize(qty / factor, _QTY_SCALE),
        avg_cost=_quantize(avg_cost * factor, _MONEY_SCALE),
        stop_loss=_quantize(stop_loss * factor, _MONEY_SCALE) if stop_loss is not None else None,
        target=_quantize(target * factor, _MONEY_SCALE) if target is not None else None,
    )


# --- The application: one action, one portfolio ----------------------------
#
# Everything below this line touches a session. Nothing above it does.


@dataclass(frozen=True)
class Application:
    """What one action did to one portfolio.

    Returned rather than logged, so a sweep can report what it changed
    without re-reading the rows it just wrote. Every field is "nothing
    happened"-shaped by default, because for most (portfolio, action) pairs
    nothing does: a dividend on a stock this portfolio has never held is the
    overwhelmingly common case.

    `adjusted` is `None` when there was no holding row to adjust -- which is
    not the same as a holding row at qty 0, where the arithmetic really ran
    and produced zeros. `dividend` is the credited amount in rupees, `None`
    when nothing was credited (see `apply_to_portfolio` for when that is).

    `already_applied` is the one field that is not about this portfolio's
    rows: it is `True` when the once-only gate found this (action, portfolio)
    pair already recorded, so **nothing in `adjusted`, `plan_adjusted` or
    `dividend` ran**. It is not redundant with "every other field is empty" --
    a dividend on a portfolio holding nothing returns exactly the same empty
    fields on its *first* application, and the sweep needs to tell "nothing
    was due" from "this was done already". `cancelled_order_ids` can still be
    non-empty alongside it; see `apply_to_portfolio` on why cancellation sits
    outside the gate.

    `attempted` is `False` in exactly the two cases where the gate was never
    even *offered* this pair: a row with neither `price_factor` nor
    `dividend_amount` (`ActionKind.OTHER`, no §3.4 effect for any portfolio),
    and a portfolio that no longer exists by the time this ran. Both return
    bare `Application()` -- `attempted` defaults `True`, so every one of
    this dataclass's other construction sites (every real application,
    including one that claimed the gate and then found nothing to credit or
    adjust) is `attempted=True` without having to say so. **This is not the
    same distinction as `already_applied`, and a caller counting
    "newly applied" pairs needs both**: `already_applied=True` means the
    gate ran and found a *conflicting* row (something else already claimed
    it); `attempted=False` means the gate never ran *at all*. A sweep that
    counts every pair with `already_applied is False` is counting these two
    in with every genuine first claim -- measured and corrected in Task 6,
    see `apply_due_corporate_actions`'s own docstring.
    """

    adjusted: AdjustedPosition | None = None
    plan_adjusted: bool = False
    dividend: Decimal | None = None
    cancelled_order_ids: tuple[int, ...] = ()
    already_applied: bool = False
    attempted: bool = True


@dataclass(frozen=True)
class _Claim:
    """The gate's answer: who claimed this (action, portfolio) pair, and when.

    `first` is `True` only for the caller whose insert affected a row -- the
    one application allowed to move shares or credit cash.

    `applied_at` is the *effective* record's time, which is this caller's
    `clock.now()` when it claimed and the earlier claimer's otherwise. It is
    not bookkeeping: `_cancel_pending_limit_orders` fences on it, so an order
    placed after the application was recorded survives a re-run. That makes
    the field load-bearing on exactly the path where `first` is `False`.
    """

    first: bool
    applied_at: datetime


async def _record_application(
    session: AsyncSession, clock: Clock, *, corporate_action_id: int, portfolio_id: int
) -> _Claim:
    """Claim this (action, portfolio) pair. **`first` only for the claimer.**

    This is the once-only gate, and the three things about it that matter are
    all in the one statement below.

    **1. The record is per portfolio, because the thing being tracked is.**
    §3.4 says "applied once, tracked by `applied_at`", and
    `corporate_actions.applied_at` cannot do it: that table has no
    `portfolio_id`, so the stamp is global and §4.7's replay reads it as
    "applied to every holding of this instrument, in every portfolio". A
    per-portfolio applier that set it would claim that coverage after the
    first portfolio and skip every other one. `applied_at` keeps the only
    meaning it can honestly carry -- *the sweep ran to completion* -- and is
    not written here.

    **2. A row's existence survives the commit; a lock does not.** The other
    candidate was `SELECT ... FOR UPDATE` on the `corporate_actions` row. It
    cannot work *here*, whatever its isolation level, because an application
    is not one transaction: `cancel_order` commits (`orders.py`), and that
    commit releases the portfolio lock this applier took as its first
    statement, so a second applier can enter the same path mid-application.
    An action-row lock is released by that same commit and leaves nothing
    behind; this row is committed *by* it.
    `test_the_record_outlives_the_commit_the_cancellation_forces` is that
    window, reproduced.

    **3. The branch on the affected-row count is the whole guarantee, and the
    UNIQUE constraint is what makes the branch honest.** The constraint
    (`uq_corporate_action_applications_action_portfolio`, alembic 0019) is
    what makes two applications *impossible*; `ON CONFLICT DO NOTHING` plus
    this branch is what makes the second one a clean no-op instead of an
    `IntegrityError` that would abort a sweep part-way through. Both halves
    are load-bearing and they guarantee different things: delete the
    constraint and a double application becomes possible; delete the
    `ON CONFLICT` and it stays impossible but a re-run becomes fatal.

    `rowcount == 1` rather than `bool(rowcount)`: this inserts exactly one row
    and Postgres reports `INSERT 0 0` for a skipped conflict, so the only two
    honest answers are 1 and 0. A driver that reported `-1` for "unknown"
    would make this take the conflict path forever -- `first=False` on every
    application, so every one of them skipped and every test red -- where
    `bool(-1)` would make it claim forever and silently apply everything
    twice. The comparison fails loudly in the one direction that can be
    wrong. (The `-1` case is red rather than merely skipped because the
    read-back below then finds this transaction's *own* uncommitted insert,
    so it returns a `_Claim` whose time is right and whose `first` is not.)

    **Concurrency, measured rather than argued** (see
    `test_the_gate_itself_serialises_two_uncommitted_claimers`, which calls
    this function directly so that the portfolio lock is *not* in the way).
    Two appliers reaching this statement in overlapping, uncommitted
    transactions do not both claim: the second one's insert **blocks** on the
    first's speculative insertion -- it does not report zero rows against a
    row it cannot yet see -- and then reports zero once the first commits. And
    if the first **rolls back**, the second claims, so a crashed claimer does
    not permanently poison the pair. The portfolio lock above makes this
    redundant today; the property is what keeps the gate correct if a future
    caller ever stops holding it.
    """
    now = clock.now()
    result = cast(
        "CursorResult[Any]",
        await session.execute(
            insert(CorporateActionApplication)
            .values(
                corporate_action_id=corporate_action_id,
                portfolio_id=portfolio_id,
                # §2.4's injected clock, never the wall clock.
                applied_at=now,
            )
            .on_conflict_do_nothing(index_elements=["corporate_action_id", "portfolio_id"])
        ),
    )
    if result.rowcount == 1:
        return _Claim(first=True, applied_at=now)
    # Zero rows means the UNIQUE constraint refused the insert, so the row it
    # conflicted with exists and is committed -- `ON CONFLICT DO NOTHING`
    # waits for an uncommitted conflicter rather than returning past it, and
    # READ COMMITTED gives this statement a fresh snapshot that includes it.
    # Read rather than assumed, because the fence below depends on *when* the
    # earlier application happened and this caller's clock does not know.
    existing = await session.scalar(
        select(CorporateActionApplication.applied_at).where(
            CorporateActionApplication.corporate_action_id == corporate_action_id,
            CorporateActionApplication.portfolio_id == portfolio_id,
        )
    )
    # "The constraint refused my insert but the row it refused against is
    # gone" is a genuine invariant violation, not a state to paper over. The
    # only way to reach it is an action row deleted (CASCADE) between the two
    # statements, and the portfolio lock rules out the portfolio side. Failing
    # loudly beats the alternative, which would be falling back to `now` and
    # silently cancelling orders placed long after the application.
    #
    # A `raise` rather than this module's usual `assert`, and deliberately so
    # even though it departs from a 16-site house pattern: with assertions
    # stripped (`-O` / `PYTHONOPTIMIZE`, which nothing here sets today) every
    # other such site fails loudly a line later, whereas this one would hand
    # `None` to the fence, where `placed_at <= NULL` matches nothing and the
    # cancellation **quietly does nothing** -- the exact silent failure the
    # comment above claims to be avoiding.
    if existing is None:  # pragma: no cover - requires a CASCADE mid-statement
        raise RuntimeError(
            "corporate_action_applications: the unique constraint refused an "
            "insert but no conflicting row is visible "
            f"(action={corporate_action_id}, portfolio={portfolio_id})"
        )
    return _Claim(first=False, applied_at=existing)


async def _locked_holding(
    session: AsyncSession, *, portfolio_id: int, instrument_id: int
) -> Holding | None:
    """This portfolio's holding in this instrument, locked and refreshed.

    `one_or_none()` rather than `session.scalar()`, which would silently take
    the first of several rows. `uq_holdings_portfolio_instrument`
    (alembic 0014) makes (portfolio, instrument) unique, so this can never
    raise while the filters are right -- and it raises loudly the moment one
    of them is wrong. That is not hypothetical tidiness: review measured that
    deleting `Holding.instrument_id == instrument_id` left every test in
    `test_corporate_actions.py` green, because `scalar()` happened to return
    the correct row of the two on offer, and only the §4.7 suite noticed.
    Enforcing the cardinality the schema already guarantees is what makes that
    mutation fire wherever Postgres puts the rows.

    `populate_existing=True` is not optional and its absence is invisible --
    see `apply_to_portfolio`'s docstring, and the two-session probe
    `test_the_adjustment_uses_a_concurrent_fills_committed_quantity`.
    """
    return (
        await session.scalars(
            select(Holding)
            .where(Holding.portfolio_id == portfolio_id, Holding.instrument_id == instrument_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).one_or_none()


def _aligned_plan_figures(
    adjusted: AdjustedPosition, *, tick: Decimal | None
) -> tuple[Decimal | None, Decimal | None]:
    """`adjusted`'s stop and target, moved onto the instrument's tick.

    **`set_plan` is the only other writer of these two columns and it always
    aligns** (`exit_plans.py`), so every stop and target already in the
    database sits on a multiple of its instrument's tick. `adjust()` returns
    `stop_loss * factor` quantized to 4dp and nothing more, and most factors
    take an aligned price off the tick -- a ₹100 stop under a `Bonus 2:1`
    becomes ₹33.3333, a multiple of no NSE tick there has ever been. Written
    unchanged, these would be the only unaligned stops in the system.

    **The two directions are load-bearing and must not be collapsed into a
    single rounding.** A stop rounds *down* (a seller never receives less
    than they asked by rounding alone) and a target rounds *up* (a target
    never fires early at a worse price by rounding alone) -- that is
    `align_to_tick`'s entire contract and the reason `set_plan` passes
    different directions for the two fields.

    Those directions also carry the ordering guarantee that replaces
    `_validate`'s `stop_loss >= target` check, which never runs here (see
    `apply_to_portfolio`). Scaling both by the same strictly positive factor
    preserves their order, and then the directions push them apart rather
    than together:

        align_down(s * f)  <=  s * f  <  t * f  <=  align_up(t * f)

    so an adjusted stop is *strictly* below its adjusted target whenever the
    original was, with no dependence on how close the two started. Collapse
    the directions and the chain breaks -- two levels one tick apart can land
    on the same tick -- which is what
    `test_an_adjusted_stop_still_sits_strictly_below_its_target` reproduces
    from both sides.

    `align_to_tick` rounds with `ROUND_FLOOR`/`ROUND_CEILING` rather than
    `ROUND_HALF_UP`, and that is not a departure from this codebase's rounding
    rule: the `ROUND_HALF_UP` quantization to the column's own 4dp scale has
    already happened inside `adjust()`, and the directional step afterwards is
    the tick rule, not a rounding choice. It lands on paise, which NUMERIC(14,4)
    holds exactly.
    """
    stop_loss = (
        align_to_tick(adjusted.stop_loss, tick, direction="down")
        if adjusted.stop_loss is not None
        else None
    )
    target = (
        align_to_tick(adjusted.target, tick, direction="up")
        if adjusted.target is not None
        else None
    )
    return stop_loss, target


async def _cancel_pending_limit_orders(
    session: AsyncSession,
    clock: Clock,
    *,
    portfolio_id: int,
    instrument_id: int,
    applied_at: datetime,
    redis: Redis,
) -> tuple[int, ...]:
    """§3.4 row 1's second half: cancel this portfolio's pending limit orders
    on the instrument, releasing their reserved cash.

    **`applied_at` fences this on the recorded application's own time, and
    that fence is the whole reason cancellation can safely sit outside the
    once-only gate.** Only orders with `placed_at <= applied_at` are
    cancelled: those are the orders whose limit price was chosen against the
    *pre*-adjustment share count, which is what §3.4 is about.

    Both halves of that are load-bearing, and the second was a measured bug
    before this parameter existed:

    * **On a first application the fence admits everything**, because
      `applied_at` is the same `clock.now()` the record was written with and
      no order can be placed after it while this transaction holds the
      portfolio lock. So the ordinary path is unchanged.
    * **On a re-run it admits only what the earlier pass should have
      cancelled.** `cancel_order`'s idempotency makes re-cancelling *the same*
      order harmless -- it re-reads `FOR UPDATE` and raises before any write
      on anything not `PENDING` -- but it says nothing about the *first*
      cancellation of a **different** order that did not exist when the action
      was applied. Without the fence, a user who places a perfectly valid
      limit order at post-split prices has it cancelled by the next re-run,
      with nothing stale about it. Pinned by
      `test_an_order_placed_after_the_application_survives_a_re_run`.

    This still cancels an order placed *before* the application but after the
    user's quote, which is not something a timestamp can tell apart and is the
    same pre-existing race Task 4 recorded for a concurrent `set_plan` INSERT.

    **Limit orders only, and that is the spec's reading rather than a narrow
    one.** A limit order names a price, and a split makes that price refer to
    a share that no longer exists -- a ₹1,000 limit buy on a stock that just
    went from ₹1,250 to ₹250 fills instantly for a fifth of the intended
    exposure. A *market* order names no price, so the open it fills at is
    already the adjusted one; and a queued market buy's reservation carries
    §4.1's 0.5% buffer on the pre-split price, so a downward adjustment
    leaves it over-reserved, never short. Both sides are cancelled (no
    `side` filter): a limit *sell* is priced in pre-adjustment rupees too,
    and its quantity was chosen against a pre-adjustment share count.

    **Cancellation goes through `cancel_order`, which commits.** That is not
    an oversight and it is why this runs last: `cancel_order` releases the
    reservation through the ledger, re-reads the order `FOR UPDATE` with
    `populate_existing`, settles the watch set and publishes the
    `order_update` event §3.4's "with a notification" asks for -- five things
    this must not own a second copy of. The consequence a caller has to know
    is in `apply_to_portfolio`'s own docstring.

    **`reason=CancelReason.CORPORATE_ACTION` is the notification's actual
    content, not the event alone.** A status change to `cancelled` is also
    what a trader's own cancel and `reset_portfolio`'s bulk cancel produce,
    so it tells a trader nothing about *why* -- Task 8's finding was that the
    `order_update` event already existed (M2d) and the missing half was
    attribution, not delivery. `cancel_order` stores this on `fresh` in the
    same transaction it sets `status`, so it reaches the stored row (`GET
    .../orders`'s `OrderOut`, for a trader who was not connected when this
    ran) and the event (`_order_json`, `events.py`) from one write, not two.

    `OrderNotCancellable` is caught per order, and only because
    `cancel_order`'s own commit is what makes it reachable: that commit drops
    the portfolio lock taken above, so between the first cancellation and the
    second a concurrent fill *can* land on the next order in this list. "No
    longer pending" is exactly the outcome this function wanted, so it is not
    an error -- and `cancel_order` raises it before its first write (both
    raises sit above the `ledger.release` call), so catching it leaves the
    session clean, the same property M2b relies on for `execute_fill`'s
    `DomainError`s. A `SQLAlchemyError` is deliberately not caught.
    """
    pending = list(
        await session.scalars(
            select(Order)
            .where(
                Order.portfolio_id == portfolio_id,
                Order.instrument_id == instrument_id,
                Order.status == OrderStatus.PENDING,
                Order.type == OrderType.LIMIT,
                # The fence, and the fifth filter -- last of the five so a
                # reader meets §3.4's four conditions first and this one as
                # the qualifier it is.
                Order.placed_at <= applied_at,
            )
            # Locked, matching `reset_portfolio`'s bulk-cancel loop, which is
            # the closest precedent for cancelling a set of orders inside a
            # larger operation. No `populate_existing` here, unlike the
            # holding read in `apply_to_portfolio`: nothing in this function
            # reads a column off these objects, and `cancel_order` re-reads
            # each one `FOR UPDATE` with `populate_existing` itself -- which
            # is the read whose freshness actually decides anything.
            #
            # **This batch lock has a one-iteration lifetime**, and that is
            # worth saying rather than leaving to be discovered: the first
            # `cancel_order` commits, which releases every lock this statement
            # took, so orders 2..N are unlocked for the rest of the loop. It
            # is harmless only because `cancel_order` re-locks each one
            # itself, and it is why the `OrderNotCancellable` catch below is
            # reachable at all rather than merely defensive.
            .with_for_update()
            .order_by(Order.id)
        )
    )
    cancelled: list[int] = []
    for order in pending:
        try:
            await cancel_order(
                session, clock, order=order, redis=redis, reason=CancelReason.CORPORATE_ACTION
            )
        except OrderNotCancellable:
            log.info(
                "corporate action %s: order %s stopped being pending before it could be "
                "cancelled, so there is nothing left to cancel",
                instrument_id,
                order.id,
            )
            continue
        cancelled.append(order.id)
    return tuple(cancelled)


async def apply_to_portfolio(
    session: AsyncSession,
    clock: Clock,
    *,
    action: CorporateAction,
    portfolio_id: int,
    redis: Redis,
) -> Application:
    """Apply one corporate action to one portfolio. §3.4's two portfolio rows.

    A split or bonus (`price_factor` set) adjusts the holding's `qty` and
    `avg_cost` and its exit plan's `stop_loss` and `target`, then cancels the
    portfolio's pending limit orders on the instrument. A dividend
    (`dividend_amount` set) credits `amount per share x qty held` to
    `cash_ledger` and moves no shares. `parser.py` writes one or the other
    and never both, so the two paths are exclusive; a row with neither
    (`ActionKind.OTHER` -- NCRPS, a buyback, a capital reduction) has no §3.4
    portfolio effect and is a no-op.

    **Applied exactly once, and the record is what says so.** Between the
    portfolio lock and the first write, this claims the (action, portfolio)
    pair by inserting a `corporate_action_applications` row
    `ON CONFLICT DO NOTHING`; **only an insert that affected one row lets the
    holding, plan and ledger writes run.** `_record_application` carries the
    reasoning, including why `corporate_actions.applied_at` cannot be the gate
    and why no single-transaction guard can be either. Two consequences a
    caller has to know:

    * A re-run of an already-recorded application returns
      `Application(already_applied=True)` with no arithmetic performed. It is
      not an error: a sweep re-entering a portfolio it already finished is the
      expected recovery path, not a fault. **It is also not a pure no-op** --
      see the next point -- so it is safe to re-enter at any later time, but
      not free of side effects.
    * **Cancellation is deliberately outside the gate** and runs on every
      pass, **fenced on the recorded application's own time.** The holding
      scaling and the dividend credit are not idempotent, so they are gated;
      cancelling an order is, because `cancel_order` re-reads it `FOR UPDATE`
      and refuses anything not `PENDING`. So a re-run cannot re-scale a
      holding and *can* finish a cancellation set the forced commit left
      half-done -- which is the only self-healing available for the partial
      state described at the end of this docstring, and the reason consequence
      3 below reads "the orders heal, the holding is held" and not "nothing
      heals".

      That idempotency argument has a limit, and the fence is where it stops:
      re-cancelling *the same* order is harmless, but **the first
      cancellation of a different order that did not exist when the action was
      applied is not.** So `_cancel_pending_limit_orders` only considers
      orders with `placed_at <= claim.applied_at`. On a first application that
      admits everything; on a re-run it admits only what the earlier pass
      should already have cancelled. Without it, a re-run cancels a valid
      limit order the user placed afterwards at post-adjustment prices --
      measured, before the fence existed.

    **Lock order: portfolio, then holding, then exit plan, then order.**
    `corporate_actions` is not in that chain at all -- it is market data, read
    here and never locked -- so **this function enters the chain at its
    head**, taking the portfolio lock as its first statement, before anything
    it goes on to read or write. The gate's insert adds one lock that is worth
    naming because it is not in the chain: a foreign key takes a `FOR KEY
    SHARE` lock on each parent row, so the insert touches the
    `corporate_actions` row as well as the already-`FOR UPDATE`-locked
    portfolio. It adds no cycle. `FOR KEY SHARE` conflicts only with `FOR
    UPDATE` and with an update of the key itself; nothing in this codebase
    locks a `corporate_actions` row at all (the ingest's upsert and the
    instrument-linking update both touch non-key columns, which `FOR KEY
    SHARE` permits), and nothing that writes that table ever reaches for a
    `portfolios` row. M2b reproduced a real
    `asyncpg.DeadlockDetectedError` from an inversion of exactly this
    sequence, and this function touches every link in it. `exit_plans` is not
    in the published chain either (`set_plan` locks only the plan row, and
    nothing else holds a plan lock while reaching for a portfolio or a
    holding), so inserting it between holding and order adds no cycle.

    **The holding/order half of that order is inverted relative to
    `sweeps.py`, and that is not a bug in either.** `fill_at_session_open`
    takes portfolio -> order -> holding -> exit plan; this takes portfolio ->
    holding -> exit plan -> order. Both are safe for a reason worth stating,
    because the next reader who takes the published "portfolio -> holding ->
    order" chain literally will conclude one of us is wrong: **the portfolio
    row is the real global mutex, not the holding/order ordering.** Every path
    in the engine that touches more than one of these rows takes the
    `Portfolio` lock first and holds it for as long as it holds any of the
    others, and all four rows belong to one portfolio -- so two such paths can
    never interleave their inner acquisitions at all, whatever order those are
    in. ("For as long as it holds any of the others" rather than "across the
    whole span", because *this* function is the exception that proves the
    rule: `cancel_order`'s commit drops the portfolio lock mid-loop, as
    `_cancel_pending_limit_orders` and the batch-read comment both say. The
    deadlock argument survives because each of the N+1 transactions
    individually begins with the portfolio lock, and no holding or plan lock
    is ever held outside one of them.) The chain's
    inner ordering is a convention that keeps the code readable and would
    matter the moment any path stopped taking the portfolio lock first; it is
    not what rules the deadlock out today.

    **`populate_existing=True` on every row this locks and then mutates.** A
    `FOR UPDATE` lock does *not* refresh an instance already in the session's
    identity map: the lock succeeds and the ORM still hands back the pre-lock
    column values, so `qty / factor` would be computed from a stale `qty` and
    written back -- **silently discarding a concurrent transaction's
    committed change.** `sweeps.py` draws the same distinction explicitly for
    its own locked `Order` read. Applying twice is detectable; applying once
    to stale numbers is not, which is why this matters more than
    double-application. The sweep that calls this reads holdings across many
    portfolios in one long-lived session (and `expire_on_commit=False`, see
    `platform/db.py`), so a stale instance here is the expected case, not an
    exotic one.

    **`applied_at` is deliberately not stamped here**, and the gate above is
    not a substitute for it -- the two say different things. `applied_at` is
    **one global stamp** on a table with no `portfolio_id`, read by §4.7's
    replay as "applied to every holding of this instrument, in every
    portfolio"; the only claim it can honestly carry is *the sweep ran to
    completion*, which is a fact about every portfolio and therefore belongs
    to whatever walks all of them. A function scoped to one portfolio that
    stamped it would claim that coverage after the first portfolio and leave
    every other one unadjusted behind a stamp saying otherwise.

    **No skip conditions, and the two tempting ones are wrong.** A suspended
    instrument's holding is still adjusted -- `fire_trigger` and
    `fill_at_session_open` both no-op on `is_suspended` because §4.5 makes a
    suspended instrument "not sellable", but a split does not stop because
    trading did, and suspension governs whether a position can be *traded*,
    not whether its share count is real. Nor is `Portfolio.status` checked:
    whether an archived portfolio is adjusted is the sweep's decision (§4.5
    makes it read-only), and it is a decision with a cost either way, because
    skipping one while the global stamp still claims it was applied is
    exactly what leaves §4.7's reconciliation false for that portfolio. This
    function therefore carries no skip that could desynchronise the stamp
    from the holdings it covers; the only refusal is a row naming no
    instrument, which no portfolio could be adjusted against at all.

    **"Qty held at ex-date" is the current qty, and the schedule is what
    makes that true.** This runs between the 07:30 IST actions ingest and the
    09:17 session-open pass (Task 7), so the position it reads is the one
    held at the previous close -- which is the entitlement an Indian ex-date
    settles. Running it after the open would read a quantity the ex-date's own
    trading had already changed.

    **That holds for an action applied *on* its ex-date, which is not every
    action, and the difference is the caller's to police rather than this
    function's.** `apply_due_corporate_actions` selects `ex_date <= today`, so
    an action can reach here days late -- an instrument link that landed
    later, an earlier per-portfolio failure, a day the worker was down, an NSE
    row published with a past ex-date. On that path "the current qty" and "the
    qty held at the ex-date" are different numbers, and this function cannot
    tell: it is handed one portfolio and asked to apply. The sweep's third
    selection stage (`_opened_after_the_ex_date`) is what keeps a position
    bought *after* the ex-date from ever being offered here, and that is
    deliberately a selection and not a check inside this function -- the gate
    row is written above both §3.4 branches, so a fence here could only
    produce "recorded but not applied", which is exactly the state that makes
    §4.7's invariant 2 false for that portfolio forever.

    **Commits: this function does not, *except* through `cancel_order`.**
    With no pending limit order to cancel -- every dividend, and every split
    on a portfolio with a clean order book -- every write here belongs to the
    caller's transaction and the caller commits. `cancel_order` commits
    internally (its ledger release, its watch-set settle and its event
    publish are all built around that commit), so an application that cancels
    an order is committed by the first such call, carrying this function's
    holding and plan writes with it. That is why the cancellations run last:
    everything else is already flushed, so the commit they force carries a
    *finished* holding and plan rather than half of one. `reset_portfolio`
    has the same shape for the same reason.

    Three consequences of that forced commit, all of them the caller's to
    live with rather than this function's to fix:

    1. **Recovery is by detection, never by rollback.** On an exception the
       caller gets no `Application` back at all, so it cannot tell from the
       return value whether a commit already landed. `session.rollback()`
       after a failure part-way through is therefore not an undo -- whatever
       `cancel_order` committed is already durable, and the rollback discards
       only what came after it. A caller that needs to know what happened has
       to read the rows.
    2. **The commit makes everything else open in the caller's session
       durable too**, not just this application's writes. So a sweep **must
       commit per portfolio and must never batch several portfolios into one
       transaction**: portfolio A's cancellation would make portfolio B's
       half-finished work permanent. `fill_at_session_open`'s per-portfolio
       commit is the shape to copy, and this is a second, independent reason
       for it beyond the one it already has.
    3. **With two or more orders to cancel the set itself can land partly.**
       Each `cancel_order` is its own transaction, so a failure between them
       leaves a measured state like `qty=500.00000000`,
       `statuses=['cancelled', 'pending']`, one reservation still held, and
       nothing in `corporate_actions` recording that it was partial. **The
       orders heal and the holding is held**: the gate's record was committed
       by the same `cancel_order` call that made the scaled holding durable,
       so a re-run refuses to scale it again, while the cancellation -- which
       sits outside the gate -- finishes the set and returns the reservation
       the failure left held. Measured in
       `test_a_re_run_repairs_the_order_a_partial_application_left_pending`.
       The residue is bounded the same way at 0, 1 or N orders.
    """
    if action.instrument_id is None:
        # `corporate_actions.instrument_id` is nullable: ON DELETE SET NULL,
        # and the ingest writes NULL for an ISIN this engine does not carry.
        # A holding is keyed on an instrument id, so there is no portfolio
        # this row could be applied to -- raised rather than no-op'd, because
        # a caller that selected it has a selection bug and a silent no-op is
        # how that bug would get stamped as applied.
        raise ValueError(f"corporate action {action.id} names no instrument, so nothing can apply")
    instrument_id = action.instrument_id

    if action.price_factor is None and action.dividend_amount is None:
        # `ActionKind.OTHER`: no factor, no amount, no §3.4 portfolio effect
        # (NCRPS, a buyback, a capital reduction, a scheme of arrangement).
        # **Checked before the gate, so nothing is recorded**, which is the
        # one thing the gate must not get wrong in this direction: a recorded
        # application is permanent, and `price_factor`/`dividend_amount` are
        # plain nullable columns that a corrected ingest or a manual fix can
        # fill in later. Record the no-op and the corrected row would be
        # refused forever by a gate citing an application that did nothing.
        # The no-op is also uniform across every portfolio -- there is nothing
        # an instrument's holdings could differ on -- so skipping it cannot
        # desynchronise the global stamp from the holdings it covers.
        #
        # `attempted=False`: the gate below is never even reached, which is
        # the fact a caller counting newly-claimed pairs needs and
        # `already_applied`'s own default cannot supply -- see `Application`'s
        # docstring.
        return Application(attempted=False)

    if action.price_factor is not None and action.dividend_amount is not None:
        # A row carrying **both** columns, which `parser.py` never writes (it
        # returns one or the other or neither) and `alembic 0006` does not
        # forbid -- both are plain nullable NUMERICs with no CHECK behind
        # them. The branch order below would take the factor and silently drop
        # the dividend, and **the gate would then make that permanent**: the
        # record says "applied", so no later pass can ever pay the dividend
        # half. Before this task the row was at least re-applicable.
        #
        # Raised rather than half-applied, and checked **before the gate** so
        # nothing is recorded, for exactly the reason the NULL
        # `instrument_id` above raises: a caller that selected this row has a
        # selection bug, and a silent partial application is how that bug gets
        # stamped as applied. The real fix is a CHECK constraint on
        # `corporate_actions` -- a migration against another milestone's table
        # and against data this task cannot see, so it is recorded here and in
        # the deferred note rather than added.
        raise ValueError(
            f"corporate action {action.id} carries both a price_factor and a dividend_amount, "
            "so which §3.4 row applies is undefined"
        )

    # The head of the lock chain, taken before any read this function trusts.
    # Id-only: nothing here needs a column off the portfolio row, and
    # `cancel_order` re-reads it itself for the `user_id` its event needs.
    locked = await session.scalar(
        select(Portfolio.id).where(Portfolio.id == portfolio_id).with_for_update()
    )
    if locked is None:
        # The portfolio was deleted between the caller selecting it and this
        # lock (users.id cascades to portfolios). Its holdings and orders went
        # with it, so there is nothing to apply and nothing to report --
        # `fire_trigger`'s own missing-row branch takes the same quiet exit
        # rather than raising on a tick path. Before the gate, deliberately:
        # the record's foreign key would refuse the row anyway, and refusing
        # it here keeps that an exit rather than an `IntegrityError`.
        #
        # `attempted=False`, same reason as the `ActionKind.OTHER` exit
        # above: the gate never ran for this pair at all.
        return Application(attempted=False)

    # The gate. Everything below this line is conditional on it.
    claim = await _record_application(
        session, clock, corporate_action_id=action.id, portfolio_id=portfolio_id
    )

    if action.price_factor is not None:
        return await _apply_factor(
            session,
            clock,
            action=action,
            portfolio_id=portfolio_id,
            instrument_id=instrument_id,
            factor=action.price_factor,
            claim=claim,
            redis=redis,
        )
    if not claim.first:
        # The credit *is* the whole of a dividend's effect, so a re-run has
        # nothing it can usefully do -- unlike the factor path, which still
        # has cancellations to finish. Returned here rather than left to
        # `_credit_dividend` to decline on a `None` holding: that would make
        # the gate's effect indistinguishable from "nothing was held", so a
        # gate that stopped working would be invisible in exactly the test
        # that is supposed to see it.
        return Application(already_applied=True)
    # `action.dividend_amount` is not None: the pair of branches above is
    # exhaustive given the `OTHER` exit at the top.
    assert action.dividend_amount is not None
    return await _credit_dividend(
        session,
        clock,
        action=action,
        portfolio_id=portfolio_id,
        holding=await _locked_holding(
            session, portfolio_id=portfolio_id, instrument_id=instrument_id
        ),
        amount_per_share=action.dividend_amount,
    )


async def _apply_factor(
    session: AsyncSession,
    clock: Clock,
    *,
    action: CorporateAction,
    portfolio_id: int,
    instrument_id: int,
    factor: Decimal,
    claim: _Claim,
    redis: Redis,
) -> Application:
    """The split/bonus half of §3.4 row 1, under the locks already taken.

    `claim` is the gate's answer, and **both of its fields are used here.**
    `claim.first is False` means this (action, portfolio) pair is already
    recorded, so the holding and its plan must not be touched -- and are not
    even *read*, since the lock that read would take is on a row the
    application has no business in. The cancellation below still runs, fenced
    on `claim.applied_at`; `apply_to_portfolio`'s docstring says why that
    asymmetry is the right one and `_cancel_pending_limit_orders`'s says why
    the fence is what makes it safe.
    """
    now = clock.now()
    adjusted: AdjustedPosition | None = None
    plan_adjusted = False

    holding = (
        await _locked_holding(session, portfolio_id=portfolio_id, instrument_id=instrument_id)
        if claim.first
        else None
    )
    if holding is not None:
        plan = await session.scalar(
            select(ExitPlan)
            .where(ExitPlan.holding_id == holding.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        adjusted = adjust(
            qty=holding.qty,
            avg_cost=holding.avg_cost,
            factor=factor,
            stop_loss=None if plan is None else plan.stop_loss,
            target=None if plan is None else plan.target,
        )
        holding.qty = adjusted.qty
        holding.avg_cost = adjusted.avg_cost
        holding.updated_at = now
        if plan is not None:
            # **The `ExitPlan` row is mutated directly rather than pushed
            # through `set_plan`, and `_validate` therefore never runs.**
            # `set_plan` is a full replace whose `exit_date` keyword is
            # required, and `_validate` rejects `exit_date < today`
            # (exit_plans.py) -- so re-supplying a holding's own existing,
            # now-stale exit date would raise `ExitPlanInvalid` and fail the
            # whole application on a holding whose only irregularity is a
            # date that has gone by. It would also take a second lock on this
            # row, write the Redis watch set and commit, none of which
            # belongs inside this transaction.
            #
            # What stands in for each of `_validate`'s three checks:
            #
            # * "at least one of stop-loss, target or exit date" -- `adjust()`
            #   returns `None` exactly where its input was `None` and nothing
            #   here touches `exit_date`, so an adjustment preserves which
            #   fields are set and can never empty a plan that was valid when
            #   written.
            # * "the stop-loss must sit below the target" -- a strictly
            #   positive factor preserves the order, and the two alignment
            #   directions then separate them; the chain is written out in
            #   `_aligned_plan_figures`. This is the one check being *relied
            #   on* rather than made structurally impossible, so it has its
            #   own test from both collapse directions.
            # * "the exit date must not be in the past" -- never evaluated,
            #   because the date is never written. §3.4 moves a share count
            #   and a price; a calendar commitment the user made is neither.
            #
            # What is deliberately *not* replaced is `set_plan`'s watch-set
            # `sadd`. The plan existed before this call and still exists
            # after, so the instrument's watch-set entry is already correct
            # and an `sadd` would be a no-op -- the one piece of `set_plan`'s
            # work that is safe to skip precisely because nothing about the
            # plan's *existence* changed.
            instrument = await session.get(Instrument, instrument_id)
            # ON DELETE RESTRICT on holdings.instrument_id: a holding's
            # instrument can never be removed out from under it. Same
            # assertion, same reason, as `set_plan`'s.
            assert instrument is not None
            plan.stop_loss, plan.target = _aligned_plan_figures(
                adjusted, tick=instrument.tick_size_rupees
            )
            plan.updated_at = now
            plan_adjusted = True
        await session.flush()

    # Independent of whether anything was held *and of the gate*: a pending
    # limit order is priced in pre-adjustment rupees whether or not this
    # portfolio also has a position, and whether or not an earlier pass
    # already scaled it. Last, because `cancel_order` commits -- see this
    # module's `apply_to_portfolio` docstring.
    cancelled = await _cancel_pending_limit_orders(
        session,
        clock,
        portfolio_id=portfolio_id,
        instrument_id=instrument_id,
        applied_at=claim.applied_at,
        redis=redis,
    )
    return Application(
        adjusted=adjusted,
        plan_adjusted=plan_adjusted,
        cancelled_order_ids=cancelled,
        already_applied=not claim.first,
    )


async def _credit_dividend(
    session: AsyncSession,
    clock: Clock,
    *,
    action: CorporateAction,
    portfolio_id: int,
    holding: Holding | None,
    amount_per_share: Decimal,
) -> Application:
    """§3.4 row 2: `amount per share x qty held at ex-date`, as a `dividend`
    entry in `cash_ledger` and nothing else.

    `LedgerType.DIVIDEND` has existed since M2a with no writer; this is it.
    Cash is derived by summing `cash_ledger` and is never stored, so this row
    *is* the credit -- there is no balance column to agree with it.

    **A zero credit writes no row.** M2b deliberately keeps a holding row
    after a position closes (`fills.py` reuses it on a re-buy), so `qty` is
    routinely 0 at an ex-date, and most portfolios have no row at all. Zero
    times anything is zero, so the arithmetic is safe either way; the row is
    what is not. `cash_ledger` is the only source of cash and the only
    cash log a user can audit, nothing ever reclaims a row from it (a reset
    archives a portfolio, it does not delete its ledger), and a `dividend`
    line reading ₹0.00 against a stock the user sold months ago states
    something untrue in the one place they would go to check. Every portfolio
    that ever held the stock would collect one such row per dividend,
    forever. `cancel_order` sets the precedent in this same engine: it
    releases cash only `if fresh.reserved_amount`, and writes no ₹0.00
    `release` row for an order that reserved nothing.

    The gate is on the **quantized** credit, not on `qty`, because paise is
    the scale the ledger stores: a credit that rounds to ₹0.00 records
    nothing whether or not a position was held, so it would be the same
    unexplainable row. `ledger.append` quantizes identically
    (`ROUND_HALF_UP` to paise), so passing the already-quantized figure is
    idempotent rather than a second, different rounding.

    **`credit <= 0` rather than `== 0`, and the inequality is doing work.**
    It also swallows a *negative* `dividend_amount`, which is not a thing a
    dividend can be -- and swallowing is deliberately not what
    `apply_to_portfolio` does with the other impossible input it meets, a row
    naming no instrument, which raises. The asymmetry is on purpose: a NULL
    `instrument_id` is a *selection* fault in the caller, and a silent no-op
    there is how a row that was never applicable gets stamped as applied,
    whereas a negative amount is a corrupt *value* in one row and refusing to
    pay a negative dividend is the right answer to it in every case. Nothing
    is lost by not raising: the row is still unapplied, and it is visible as
    a negative in a column no other code reads.

    **One thing this relies on that the schema does not enforce.** The two
    paths are exclusive because `parser.py` makes them exclusive -- it
    returns a `price_factor` or a `dividend_amount` or neither, never both.
    `alembic 0006_corporate_actions.py` has **no CHECK constraint** on that;
    both columns are plain nullable NUMERICs. So a row carrying both would
    take `apply_to_portfolio`'s factor branch and silently drop the dividend.
    That exclusivity is a parser guarantee, not a schema one, and a future
    writer of that table (a manual correction, a second ingest source) would
    not inherit it.
    """
    qty = holding.qty if holding is not None else Decimal("0")
    credit = _quantize(amount_per_share * qty, _PAISE)
    if credit <= 0:
        return Application()
    await ledger.append(
        session,
        portfolio_id=portfolio_id,
        amount=credit,
        kind=LedgerType.DIVIDEND,
        clock=clock,
        ref_type=_ACTION_REF,
        ref_id=action.id,
    )
    return Application(dividend=credit)


# --- The sweep: every unapplied, due action, across every portfolio -------
#
# Task 6. Everything above this line applies one action to one portfolio;
# this is the caller that drives it over the whole system.


async def _candidate_portfolios(
    session: AsyncSession,
    *,
    instrument_id: int | None,
    include_archived: bool,
    include_pending_limit_orders: bool,
) -> list[int]:
    """Which portfolios `apply_due_corporate_actions` is worth visiting for

    one action -- narrowed by Ruling 19, not visited indiscriminately.

    **Narrowed to holders *and* to portfolios with a pending limit order on
    the instrument, not to every portfolio.** `corporate_action_applications`
    gets a row for every (action, portfolio) pair *visited*, whether or not
    there was anything to adjust, and that table is never pruned -- so a
    selection that visited every portfolio for every action would be correct
    and would grow that table by the full portfolio count on every row this
    system ever ingests. Narrowed to the two arms below, it grows only by the
    portfolios §3.4 actually names -- a holding at `qty == 0` counts (M2b
    keeps the row after a position closes, so it is a real "has held this"
    fact, not noise), and a portfolio with neither a holding nor a pending
    limit order on this instrument is never visited and costs this sweep
    nothing.

    **The order arm is not a nicety: without it §3.4 row 1's cancellation
    never reaches the commonest pending limit order there is.** This was the
    whole-branch review's blocker (F1). §3.4 cancels pending limit orders on
    the instrument *unconditionally*, with no reference to a holding, and
    `holdings` rows are written only by `fills.py` -- **a pending order
    creates none**. So a holder-only selection never visits a portfolio whose
    pending limit *buy* is how it was about to open a position, which is the
    ordinary shape of a pending limit order. `apply_to_portfolio` handles that
    pair correctly and deliberately already (`_apply_factor` cancels
    "Independent of whether anything was held"); this selection was what
    never offered it the pair. Measured before the fix: a split's sweep
    reported `claimed=1`, the order-only portfolio's order stayed `pending`,
    and `applied_at` was stamped -- which made it permanent, since `due`
    filters `applied_at IS NULL`. GTC orders live 30 days (`orders.py`), so
    they survive overnight to meet the 08:45 sweep; so does a DAY order
    placed the same morning.

    **`include_pending_limit_orders` is `price_factor is not None`, resolved
    by the caller for the same reason `include_archived` is.** A dividend
    cancels nothing (`test_a_dividend_cancels_nothing`), so admitting a
    portfolio that merely has a pending order would write a gate row for a
    pair with nothing whatever to do -- the exact cost the narrowing above
    exists to avoid.

    **Two statements, not one SQL `UNION`.** The de-duplication is
    `sorted(set(...))`, which this function already did for the holder arm
    alone (a portfolio can hold an instrument once, but it can have several
    pending limit orders on it). Keeping them apart lets each arm drive from
    its own index -- the holder arm from `uq_holdings_portfolio_instrument`,
    the order arm from `ix_orders_open (status, instrument_id)`, which is an
    exact match for its two filters -- rather than hoping one plan serves
    both. The `kind`/`status` predicate is built **once** and spread into both
    arms, so the two cannot drift apart: a `kind = user` filter or Ruling 19's
    archived behaviour that held on only one arm would be a silent hole in
    whichever arm lost it.

    **The `None` short-circuit is now unreachable from the only caller, and
    is kept deliberately.** `corporate_actions.instrument_id` is nullable
    (`ON DELETE SET NULL`, for an ISIN this engine does not carry), and this
    guard originally existed because the query below would find nothing for a
    `NULL` anyway: SQLAlchemy renders `Holding.instrument_id == None` as
    `IS NULL`, which no row matches, rather than a literal `NULL = NULL` that
    would silently fail to filter.

    What changed is upstream. `apply_due_corporate_actions` is the sole call
    site in `src/`, and its `due` selection now filters
    `instrument_id IS NOT NULL` — because treating an unlinked action as
    "nothing to visit" let the sweep stamp `applied_at` on it and lose a real
    holder's dividend permanently. So this branch can no longer be reached in
    production, which is a stronger statement than the "reached but
    non-load-bearing" one an earlier version of this paragraph made (it also
    cited a test by a name that no longer exists: that test was rewritten to
    assert the opposite behaviour, and renamed
    `test_an_action_naming_no_instrument_is_not_yet_due`).

    It stays because a second caller is plausible and would not inherit the
    upstream filter, and because a function that answers "which portfolios
    hold this instrument" should return an empty set for "no instrument"
    rather than depend on its caller having excluded that case. Do not read
    it as load-bearing today, and do not delete it on the grounds that
    nothing fails.

    **`include_archived` is Ruling 19's whole effect, resolved by the caller**
    from the action's own `price_factor` rather than re-read here, so this
    stays a plain filter and the ruling lives in one place
    (`apply_due_corporate_actions`).

    **A split or bonus must apply to an archived portfolio, and the reason
    is correctness, not harmlessness.** The live price feed is
    exchange-adjusted from the ex-date on, so a holding left unscaled is
    wrong by the whole factor against every later price this system reads
    -- and `apply_to_portfolio` applies with no `Portfolio.status` check of
    its own, so an archived holding skipped here would make §4.7's
    invariant 2 false for that portfolio **forever**, silently, because
    `Portfolio.status` has no notion in that invariant to ever correct it.
    (An earlier version of this docstring argued this from "it does not
    move an equity curve nothing is still writing" -- true but beside the
    point, and the *dividend* paragraph below is where that framing
    actually belongs, correctly this time.)

    **A dividend does not, and this is a free choice, not a forced one.**
    Cash is derived by summing `cash_ledger` and never stored, so there is
    no cash invariant on either side of this decision -- crediting or not
    crediting a dividend is equally "correct" by any invariant this engine
    checks. The reason to decline is §4.5: an archived portfolio is
    read-only, `ledger.append` is a write, and a closed book gets no new
    entries. (This also closes the objection the equity-curve framing
    invited: NSE marks a stock down by the dividend on the ex-date, so a
    *held* dividend is what keeps total equity conserved for a holder who
    is still being valued -- `worker/tasks.py`'s snapshot job already
    selects `ACTIVE` portfolios only, so no curve is being written for an
    archived one either way, and the point was never that crediting would
    move one.)

    Either way, those pairs are narrowed out **here**, before
    `apply_to_portfolio` is ever called, which is what keeps a decline
    unrecorded (Ruling 19's reversibility) rather than recorded as one --
    confirmed by `test_a_dividend_is_not_credited_or_recorded_for_an_archived_portfolio`,
    which also pins something stronger than "unrecorded": the action's
    `applied_at` **is** stamped once its only candidate is declined, so a
    declined pair is not silently re-tried forever either -- it is a
    *settled*, reversible no-op. **Reversing this ruling later therefore
    needs `UPDATE corporate_actions SET applied_at = NULL WHERE ...` for
    every action whose only holders were declined, not just a code
    change** -- the global stamp already claims those actions are done, and
    a future implementer who only edits this function will find the
    corrected code never runs against the rows it was meant to fix.

    **This filter reads `Portfolio.status` unlocked**, the same way the
    outer sweep's whole candidate query runs with no lock at all -- a
    portfolio `ACTIVE` here that is archived by the time
    `apply_to_portfolio` takes its own lock a moment later still gets its
    dividend credited, because that function never re-checks status either
    (by design; Ruling 19 lives entirely in selection). Narrow, and the same
    class of race this codebase already accepts elsewhere (the
    quote-versus-application race in `_cancel_pending_limit_orders`'s own
    docstring) -- worth naming here specifically because `status` is this
    milestone's most contested decision input, not because it is worse than
    those other accepted races.

    **Only `kind = user`.** §4.6 model portfolios are out of M2e's scope
    (blocked on §5's Strategy Arena) but are ordinary rows with ordinary
    holdings, so nothing upstream of this filter would otherwise notice them.
    Excluding them here is this function's one job on their behalf;
    `apply_to_portfolio` carries no kind check of its own, by design.

    **Suspended instruments are not filtered here either, and that absence
    is deliberate and tested at this level, not just at the applier's.** A
    split does not stop because trading did (`apply_to_portfolio`'s own
    docstring); `test_a_suspended_instruments_holding_is_still_swept` pins
    it through this function specifically, because a sweep "written by
    analogy to `fire_trigger`" is exactly where a `is_suspended` filter
    would plausibly, wrongly, land.

    **Read cost, measured rather than assumed -- and the first measurement
    of this was a toy-scale artefact, corrected by a second one.** `0019`
    added `ix_corporate_action_applications_portfolio` because every
    sibling table in this codebase indexes `portfolio_id` first and that
    one did not; this query runs the other way, keyed on `instrument_id`,
    which leads no index on `holdings` (alembic `0014` gives only
    `btree (portfolio_id, instrument_id)`). `EXPLAIN` against a handful of
    rows initially showed an efficient plan driven from `portfolios` -- a
    result of there being almost nothing to scan either side, not of a
    real access path. Re-run against 2,000 portfolios and ~6,000 holdings
    spread over 20 instruments (50 of them on the target one), the plan is:

        Nested Loop
          ->  Index Only Scan using uq_holdings_portfolio_instrument on holdings
                Index Cond: (instrument_id = 1)
          ->  Index Scan using portfolios_pkey on portfolios
                Index Cond: (id = holdings.portfolio_id)
                Filter: (kind = 'user' AND status = 'active')

    Postgres uses the existing unique index as an **index-only scan over
    its trailing column** -- every entry is still visited (there is no
    index leading with `instrument_id` to narrow the range), it just never
    touches the heap to do it. So the cost scales with the *total* number
    of `holdings` rows across every instrument and every portfolio, once
    per due action this sweep processes, not with how many of them hold
    the one instrument an action names -- the same shape `0019`'s own
    comment already names for a different table and the opposite
    direction. Not fixed here: unlike `0019`, this is one new caller
    rather than every sibling converging on the same gap, and a 6,050-row
    index-only scan costs single-digit milliseconds, not seconds, at this
    milestone's expected scale. An index is one line
    (`CREATE INDEX ... ON holdings (instrument_id)`) if production volumes
    ever make the scan worth avoiding; recorded, measured twice, and not
    added, because the case for it is not yet as clear as `0019`'s was.

    The order arm added for F1 has no such gap: `ix_orders_open` leads with
    `status` and carries `instrument_id` second (alembic `0014`), which is
    exactly that arm's two filters, so it is an index range scan over
    pending orders on the one instrument rather than a scan whose cost
    tracks the whole table.
    """
    if instrument_id is None:
        return []
    statuses = (
        (PortfolioStatus.ACTIVE, PortfolioStatus.ARCHIVED)
        if include_archived
        else (PortfolioStatus.ACTIVE,)
    )
    # Built once, spread into both arms below. See the docstring: an arm that
    # lost either of these would be a silent hole in exactly one half of
    # §3.4 row 1.
    eligible = (Portfolio.kind == PortfolioKind.USER, Portfolio.status.in_(statuses))
    rows = list(
        await session.scalars(
            select(Holding.portfolio_id)
            .join(Portfolio, Portfolio.id == Holding.portfolio_id)
            .where(Holding.instrument_id == instrument_id, *eligible)
        )
    )
    if include_pending_limit_orders:
        rows += list(
            await session.scalars(
                select(Order.portfolio_id)
                .join(Portfolio, Portfolio.id == Order.portfolio_id)
                .where(
                    Order.instrument_id == instrument_id,
                    # The same four §3.4 filters `_cancel_pending_limit_orders`
                    # applies to the orders themselves, minus its `applied_at`
                    # fence -- which cannot be evaluated here, because the
                    # application that defines it has not happened yet. A
                    # portfolio admitted by this arm whose only pending order
                    # was placed after the application is visited, claims a
                    # gate row and cancels nothing: the same harmless no-op a
                    # holder at `qty == 0` already produces.
                    Order.status == OrderStatus.PENDING,
                    Order.type == OrderType.LIMIT,
                    *eligible,
                )
            )
        )
    return sorted(set(rows))


def _ex_date_boundary(ex_date: date) -> datetime:
    """Midnight IST at the start of the ex-date -- the instant "qty held at
    ex-date" is measured at.

    §3.4 says *"qty held at ex-date"*, and the sweep's 08:45 IST schedule is
    what has stood in for that so far: at 08:45 on the ex-date the market has
    not opened, so `holdings.qty` is exactly the quantity carried into the
    ex-date and nothing since. This is that same instant written down, for
    the one path where the schedule no longer supplies it (`ex_date < today`).

    It is also NSE's own entitlement rule rather than a convenience: a buyer
    who trades *on* the ex-date does not receive the dividend or the bonus, so
    a fill at any time on the ex-date itself is on the wrong side of this
    boundary -- which is what `>=` means at the two call sites below.
    `datetime.combine(day, time.min, tzinfo=IST)` is this codebase's own
    idiom for an IST day boundary (`market_data/routes.py`,
    `market_data/last_known.py`); trading-day boundaries are judged in IST
    (§2.4), never UTC.
    """
    return datetime.combine(ex_date, time.min, tzinfo=IST).astimezone(UTC)


async def _opened_after_the_ex_date(
    session: AsyncSession,
    *,
    instrument_id: int,
    portfolio_ids: Sequence[int],
    boundary: datetime,
) -> set[int]:
    """Of `portfolio_ids`, the ones holding **nothing but** shares bought at
    or after the ex-date -- which §3.4's action must not touch.

    **Why this exists: a retry widens the candidate set.** This was the
    whole-branch review's F2. Leaving `applied_at` NULL when one candidate
    fails is the correct, documented recovery path, and `due` selects on
    `ex_date <= today` for four deliberate reasons (an unlinked action whose
    instrument link landed later, a per-portfolio failure, a day the worker
    was down, an NSE row published with a past ex-date -- the e2e spec seeds
    exactly that last shape). But `_candidate_portfolios` is recomputed on
    every sweep, so a portfolio that acquired its position *between* the
    ex-date and the retry becomes a candidate and gets scaled -- at prices
    that were already exchange-adjusted when it bought. Reproduced: a buyer
    who opened on 09-29 against an `ex_date` of 09-28 went
    `100.00000000/1250.0000` to `200.00000000/625.0000`, handed 100 shares it
    never owned.

    Two things make that worse than it looks, and both are reasons to fix it
    at the *selection* rather than inside the applier. **`invested` is
    preserved** (200 x 625 == 100 x 1250), so nothing looks wrong on a cost
    basis while the market position doubles against an already-adjusted
    price. And **§4.7's invariant 2 cannot catch it**: the replay folds the
    application row in and agrees with the engine, by design. That second
    point cuts both ways, which is what settles *where* the fence goes -- a
    portfolio excluded here records no application row, so the replay folds
    no factor and still agrees; a portfolio visited and recorded but *not*
    scaled would make invariant 2 false for it, permanently and silently.
    There is no third option: the gate row is written before either §3.4
    branch runs, so "recorded but not scaled" is the only shape an
    applier-side fence could take.

    **The test, and why it is this one.** A portfolio is excluded when it
    holds a positive quantity now and the signed sum of its fills on this
    instrument at or after the ex-date boundary already accounts for all of
    it -- *everything it holds, it bought on or after the ex-date*. That
    covers both shapes of the bug with one predicate:

    * it never held the instrument and bought in after the ex-date (the
      reproduction above), and
    * it held the instrument, sold out to zero before the ex-date and
      re-bought after -- which a "first fill post-dates the ex-date" test
      misses entirely, because M2b deliberately keeps the `holdings` row
      after a position closes and reuses it on the re-buy, so its first fill
      is old and its position is new.

    **Where the predicate stops, stated rather than left to be found.** A
    portfolio that held some at the ex-date and *added* to the position
    afterwards is **not** excluded, and the whole of its position -- the
    post-ex-date tranche included -- is still scaled. Scaling only the part
    held at the ex-date is a different and much larger piece of work: the
    position would have to be re-derived at a past instant and `avg_cost`
    re-blended across two tranches at two different bases, which is the
    applier re-implementing a replay. Recorded in the deferred note instead,
    with its shape, rather than half-fixed here.

    **Two guards against being wrong in the dangerous direction.** Excluding
    a portfolio that *did* hold at the ex-date is the harmful mistake -- it
    leaves a real position unscaled against an exchange-adjusted price feed
    forever (the same argument that makes Ruling 19 apply a split to an
    archived portfolio). So:

    * **The fills join is an inner join.** A portfolio with no fill at or
      after the boundary produces no row and is never excluded. That is not
      only cheap, it is what keeps the predicate honest about evidence it
      does not have: the fills log is the only record of *when* a position
      was acquired, and a holding with no fills behind it (every direct test
      fixture, and the e2e spec's seeded holding) has nothing that could
      contradict the holding row. In production `fills.py` is the only writer
      of `holdings`, so the evidence is always there.
    * **A factor applied inside the window suspends the exclusion.** The
      signed fill sum is only comparable with `holdings.qty` while no
      corporate action has scaled that quantity in between; a *reverse* split
      (`price_factor > 1`, an NSE consolidation) applied after the boundary
      shrinks the holding while the fill sum keeps its full magnitude, which
      could make a genuine holder look like a latecomer. The `NOT EXISTS`
      below drops any portfolio with a factor-bearing application on this
      instrument at or after the boundary out of the *exclusion* set, so such
      a portfolio is treated exactly as it was before this fence existed.
      Both unsound directions are therefore "behave as the old code did",
      never "skip a real holder".

    **No `if not portfolio_ids: return set()` short-circuit**, deliberately,
    though one was written first. An empty candidate list is ordinary (a late
    dividend on an instrument nobody holds) and SQLAlchemy renders `IN ()` as
    a false predicate, so the query below answers it correctly for the cost of
    one trivial round trip -- whereas the short-circuit was a branch no test
    reached, which is the same shape as the dead predicate the fix wave's F3
    was about. One query, always, and nothing to keep honest. Covered by
    `test_a_late_action_with_no_candidates_at_all_still_completes`.
    """
    # One signed sum per candidate, over this instrument's fills from the
    # ex-date boundary on. `Order.side` is where a fill's direction lives --
    # `fills` carries no side of its own -- exactly as §4.7's own replay
    # reads it (`_qty_rebuilt_from_fills_and_actions`).
    bought_since = (
        select(
            Order.portfolio_id.label("portfolio_id"),
            func.sum(case((Order.side == OrderSide.SELL, -Fill.qty), else_=Fill.qty)).label("net"),
        )
        .select_from(Order)
        .join(Fill, Fill.order_id == Order.id)
        .where(
            Order.portfolio_id.in_(portfolio_ids),
            Order.instrument_id == instrument_id,
            Fill.filled_at >= boundary,
        )
        .group_by(Order.portfolio_id)
        .subquery()
    )
    scaled_since = (
        select(CorporateActionApplication.id)
        .join(
            CorporateAction,
            CorporateAction.id == CorporateActionApplication.corporate_action_id,
        )
        .where(
            # Correlated on the outer `holdings` row, so this is "has *this*
            # portfolio had a factor applied to *this* instrument since the
            # boundary", not "has anyone".
            CorporateActionApplication.portfolio_id == Holding.portfolio_id,
            CorporateActionApplication.applied_at >= boundary,
            CorporateAction.instrument_id == instrument_id,
            CorporateAction.price_factor.is_not(None),
        )
        .exists()
    )
    return set(
        await session.scalars(
            select(Holding.portfolio_id)
            .join(bought_since, bought_since.c.portfolio_id == Holding.portfolio_id)
            .where(
                Holding.instrument_id == instrument_id,
                Holding.portfolio_id.in_(portfolio_ids),
                # `qty > 0` is load-bearing twice over: a holding at zero has
                # nothing to scale wrongly (so excluding it would only lose
                # §3.4's cancellation for no gain), and `net >= qty` would be
                # true of every zero holding whose window contains a net sale.
                Holding.qty > 0,
                bought_since.c.net >= Holding.qty,
                ~scaled_since,
            )
        )
    )


@dataclass(frozen=True)
class SweepReach:
    """The portfolios the sweep applies one due action to, and the latecomers it skips."""

    visited: tuple[int, ...]
    latecomers: tuple[int, ...]


async def sweep_reach(
    session: AsyncSession,
    *,
    instrument_id: int,
    ex_date: date,
    price_factor: Decimal | None,
    today: date,
) -> SweepReach:
    """Which portfolios `apply_due_corporate_actions` visits for one due action. Read-only.

    The sweep's own selection, extracted so a dry run can ask it without
    applying anything (ISIN-successions Task 3b: the corporate-action history
    command lists every current holder its first write would expose). It is
    `_candidate_portfolios`, then, **only when `ex_date < today`** (the
    late path), minus `_opened_after_the_ex_date`'s latecomers. The sweep
    itself calls this, so the preview and the 08:45 run cannot drift apart.
    """
    candidates = await _candidate_portfolios(
        session,
        instrument_id=instrument_id,
        include_archived=price_factor is not None,
        # Both resolved from the same fact, and deliberately passed as two
        # parameters rather than one: Ruling 19 is about *whose* holdings a
        # factor reaches, and F1's order arm is about §3.4 row 1's second
        # half reaching a portfolio that holds nothing at all. A dividend
        # wants neither.
        include_pending_limit_orders=price_factor is not None,
    )
    if ex_date >= today:
        return SweepReach(tuple(candidates), ())
    # The retry path, and only it. For `ex_date == today` the 08:45
    # schedule already makes `holdings.qty` the quantity held at the
    # ex-date (no fill can have landed: the market has not opened), so
    # this costs nothing on the ordinary path and changes nothing about
    # it. See `_opened_after_the_ex_date` for what it excludes and why
    # the fence belongs here rather than inside the applier.
    latecomers = await _opened_after_the_ex_date(
        session,
        instrument_id=instrument_id,
        portfolio_ids=candidates,
        boundary=_ex_date_boundary(ex_date),
    )
    return SweepReach(
        tuple(p for p in candidates if p not in latecomers), tuple(sorted(latecomers))
    )


async def apply_due_corporate_actions(session: AsyncSession, clock: Clock, *, redis: Redis) -> int:
    """§3.4's sweep: every unapplied, due action, across every portfolio

    `_candidate_portfolios` says is worth visiting for it. The caller that
    drives `apply_to_portfolio` (one action, one portfolio) over the whole
    system -- the shape to copy for this is `fill_at_session_open`
    (`sweeps.py`), and the reasons it is copied rather than reinvented are
    all in `apply_to_portfolio`'s own docstring, which this one does not
    repeat.

    **Selection, in three stages.** The outer query is `applied_at IS NULL AND
    ex_date <= today`: every action whose ex-date has arrived and whose
    *sweep* -- this function, not any one portfolio's application -- has not
    yet run to completion for it. For each such action,
    `_candidate_portfolios` narrows to the portfolios actually worth
    visiting -- holders, plus (for a factor-bearing action only) portfolios
    with a pending limit order on the instrument, which §3.4 row 1 names
    without reference to a holding; see that function's own docstring for
    that arm, for Ruling 19's archived split and for the model-portfolio
    exclusion. A `price_factor` on an instrument nobody holds and has no
    pending limit order on, or a dividend every holder has sold to zero, are
    both ordinary and both show up here as a cheap, empty candidate list --
    not a bug.

    The third stage applies **only when `ex_date < today`**, which is the
    retry path (`ex_date == today` is every ordinary 08:45 run and is
    untouched by it): `_opened_after_the_ex_date` drops any candidate whose
    entire current position was bought at or after the ex-date. Without it a
    retry *widens* the candidate set -- a portfolio that opened a position in
    the window between the ex-date and this sweep would be scaled, or
    credited, for shares it never owned when the action was declared. Its own
    docstring carries the reproduction, the two directions the predicate is
    deliberately conservative in, and the partial-position case it does not
    reach.

    **Per-portfolio commit, never one commit for the whole sweep.**
    `cancel_order` commits internally (`apply_to_portfolio`'s own docstring,
    consequence 2), so a sweep that batched several portfolios into one
    transaction would let one portfolio's forced commit carry every other
    open portfolio's half-finished work along with it -- not merely slower,
    silently unsafe. `await session.commit()` sits inside the innermost loop,
    once per (action, portfolio) pair that did not raise, exactly where
    `fill_at_session_open`'s own per-portfolio commit sits.

    **On a per-portfolio exception this rolls back and moves on to the next
    portfolio, and the rollback is not optional -- not for "recovery", for a
    sharper reason.** `apply_to_portfolio` can execute the gate's `INSERT`
    and then raise later in the very same call (a corrupt `price_factor`
    reaching `adjust()`, a database fault inside the plan read or the ledger
    write) -- unlike `execute_fill`, it makes no "every raise precedes the
    first write" guarantee, by its own docstring's admission. Left
    uncommitted and un-rolled-back, that dangling insert would still be
    sitting in this session's open transaction when the *next* portfolio's
    call succeeds and this loop commits -- and a commit does not distinguish
    the two, so the failed portfolio's gate row would land anyway, falsely
    claiming an application that never happened and permanently refusing a
    retry once the UNIQUE constraint has it. The rollback discards only
    ever-*uncommitted* work: anything `cancel_order` already committed for an
    *earlier* portfolio in this same loop is untouched, because a commit
    ends that transaction outright and a later rollback has nothing of it
    left to discard. This is "recovery is by detection, never by rollback"
    (that docstring's consequence 1) read from the caller's side: the
    rollback here is not how this sweep *recovers* anything -- it cannot;
    `apply_to_portfolio` hands back no `Application` to recover from on an
    exception -- it is what keeps a failed portfolio's leftovers from being
    mistaken, by the next commit, for a sibling's. Measured by deleting just
    this `rollback()` (commit kept): it fires on two tests, not one -- the
    isolation test's own "nothing recorded for the failed portfolio"
    assertion, *and* separately the mid-sweep-recovery test, because the
    same false gate row also makes a later retry decline a pair it was
    never actually granted.

    **A permanently-malformed action (both `price_factor` and
    `dividend_amount` set) retries forever, and that is accepted rather than
    bounded.** Every candidate raises the same `ValueError` every day --
    `completed` never becomes `True`, `applied_at` never gets stamped, one
    `exc_info=True` traceback per holder lands in the log daily until a human
    corrects the row. A narrower catch (stamp on a data-shape `ValueError`,
    never on a `SQLAlchemyError`) would quiet that, but it would reintroduce
    the exact hazard `test_a_corrected_action_can_still_be_applied` exists
    to rule out one layer up: once `applied_at` is set, this function's own
    `due` query excludes the action forever, so a later manual fix
    (clearing one of the two columns) would never be re-offered to the
    sweep at all -- correct at the applier, silently dead at the selection
    that feeds it. Left as daily, loud, and fully recoverable, which is the
    safer direction to be wrong in.

    **This function cannot tell "nothing was due" from "every candidate
    failed"; both return `0`.** `fill_at_session_open` has the identical
    property for the identical reason (a count, not a status), so this is
    not a gap Task 6 introduced -- worth naming because `claimed == 0` is
    now also what a fully quiet, successful day looks like, and whoever
    wires this into a scheduled job (Task 7) should read the log line this
    function emits per failure, not just the return value, to tell the two
    apart.

    **`CorporateAction.applied_at` is stamped only once every candidate for
    that action got through this run without raising**, and the once-only
    gate (`corporate_action_applications`, keyed per portfolio, not here) is
    what makes a partially-completed action safe to leave unstamped: the
    next sweep re-selects it (because `applied_at` is still `NULL`),
    re-visits every candidate, and the gate silently declines the ones
    already recorded while this loop's logic retries only the one that
    failed. A crash mid-sweep is therefore invisible from the outside except
    as a slower convergence to "every candidate recorded", never a lost or a
    duplicated application -- see `apply_to_portfolio`'s own docstring for
    why the cancellation half of a split additionally *repairs* across such a
    retry rather than merely not-regressing.

    **Only `CorporateAction.id`, `.instrument_id` and `.price_factor` are
    carried across the per-portfolio loop below -- never the ORM row
    itself.** `session.rollback()` (above) expires every object in the
    identity map, not just the one involved in the failed statement, so an
    action object held across a *sibling* portfolio's rollback would be
    exactly as expired as that portfolio's own objects -- and a plain
    attribute access on it afterwards (not an `await`) would raise under
    asyncio rather than silently refetch. `apply_to_portfolio` is handed a
    fresh `await session.get(CorporateAction, action_id)` every iteration
    instead: an identity-map hit, not a query, whenever nothing upstream has
    expired it, and a real but cheap re-fetch the one time something has.
    The analogous hazard for `ExitPlan` is exactly why `fill_at_session_open`'s
    own trigger pass re-fetches by id inside its loop rather than holding the
    plan across a prior iteration's rollback.

    **Suspended instruments are not filtered anywhere in this call chain.**
    `apply_to_portfolio` already says why: a split does not stop because
    trading did, and `is_suspended` governs whether a position can be
    *traded*, not whether its share count is real.

    **Returns the number of (action, portfolio) pairs this call claimed for
    the first time -- `application.attempted and not
    application.already_applied`, not `not application.already_applied`
    alone.** The weaker condition over-counts: an `ActionKind.OTHER` action
    (no §3.4 effect for anyone) and a portfolio deleted out from under the
    call both return a bare `Application()`, whose `already_applied`
    defaults `False` exactly like a genuine first claim's does --
    `attempted` is the field that tells them apart (see `Application`'s own
    docstring), and without it this count would report, say, `2` for an
    `OTHER`-kind action with two holders that moved nothing and recorded
    nothing. Zero for a pair this sweep declines to visit at all (an
    archived portfolio under a dividend, a model portfolio, a portfolio with
    neither a holding nor -- for a factor-bearing action -- a pending limit
    order, a portfolio whose whole position post-dates a late action's
    ex-date), zero again for a pair an earlier run already recorded, and zero
    for a pair that was never offered to the gate at all -- this counts this
    call's own newly-claimed work, not the table's total row count and not
    the number of candidates merely visited. **One for a portfolio that held
    nothing and only had its pending limit order cancelled**: that pair is
    real §3.4 work and a real gate row, which is why F1's order arm moves this
    count as well as the orders.
    """
    today = clock.now().astimezone(IST).date()
    # Logged *before* the selection below excludes these rows, because that
    # exclusion would otherwise be perfectly silent -- the only other
    # `WARNING` in this function is the per-portfolio one inside the loop,
    # which an unlinked action never reaches. `instrument_id` is nullable
    # until whatever market-data job resolves the ISIN against `instruments`
    # (not the 07:30 ingest itself, which only sets it when the ISIN is
    # already in that table) links it, and the window between an ex-date
    # landing and that link resolving is exactly the case this would
    # otherwise desynchronise silently -- see the selection's own comment
    # below for why "not yet due" and not "applied" is the right reading of
    # it. `WARNING`, not `INFO`: a per-portfolio application failure is
    # already `WARNING` at this same call site, and an operator needs to
    # see this one without having to notice a missing dividend months later,
    # which is exactly how it was found.
    for unlinked_id in await session.scalars(
        select(CorporateAction.id).where(
            CorporateAction.applied_at.is_(None),
            CorporateAction.ex_date <= today,
            CorporateAction.instrument_id.is_(None),
        )
    ):
        log.warning(
            "apply_due_corporate_actions: action %s is due (ex_date <= %s) but has no "
            "instrument_id yet; treating it as not yet due rather than stamping an "
            "action nothing has been resolved against -- a later sweep will pick it "
            "up once the instrument is linked",
            unlinked_id,
            today,
        )
    due = list(
        await session.execute(
            select(
                CorporateAction.id,
                CorporateAction.instrument_id,
                CorporateAction.price_factor,
                CorporateAction.ex_date,
            )
            .where(
                CorporateAction.applied_at.is_(None),
                CorporateAction.ex_date <= today,
                # **Load-bearing, not defensive.** `_candidate_portfolios`
                # already returns `[]` for a `NULL` instrument_id, but with
                # zero candidates the loop below never runs and `completed`
                # (initialised `True` above it, only ever set `False` inside
                # it) stays `True` -- so without this filter, an action this
                # sweep could not resolve to any instrument still gets
                # `applied_at` stamped, which is irreversible at this
                # function's own selection: `due`'s own `applied_at IS NULL`
                # excludes it from every later sweep, forever, with the
                # action's real effect never applied. A real holder's
                # dividend was measured lost exactly this way before this
                # filter existed -- "not yet due" is the correct reading of
                # an unresolved instrument, not "applied", for the same
                # reason a permanently-malformed (both-columns) action is
                # left unstamped rather than stamped to quiet its own daily
                # warning: an action this function cannot resolve is not one
                # it has applied, and stamping it asserts otherwise.
                CorporateAction.instrument_id.is_not(None),
            )
            .order_by(
                CorporateAction.ex_date.asc(),
                # **A dividend sharing an ex-date with a split or bonus is
                # applied first, and the order is arithmetic, not taste.**
                # `price_factor IS NOT NULL` is `False` for a dividend (and
                # for an `ActionKind.OTHER` row, harmlessly), and `False`
                # sorts first, so every factorless row on a given ex-date is
                # applied before any row that scales a quantity on it. A
                # dividend's entitlement is `amount per share x qty held at
                # the ex-date`, and the per-share amount was declared against
                # the *pre*-bonus share count, so crediting after the bonus
                # pays it on a quantity that did not exist when it was
                # declared. Ordered only by `ex_date, id` -- as this was
                # before the fix wave -- a bonus ingested first simply won
                # that race and doubled the dividend. A company announcing
                # both with one ex-date is ordinary; `id` is ingest order and
                # carries no meaning at all here.
                CorporateAction.price_factor.is_not(None).asc(),
                CorporateAction.id.asc(),
            )
        )
    )
    claimed = 0
    for action_id, instrument_id, price_factor, ex_date in due:
        assert instrument_id is not None  # `due` filters IS NOT NULL
        reach = await sweep_reach(
            session,
            instrument_id=instrument_id,
            ex_date=ex_date,
            price_factor=price_factor,
            today=today,
        )
        if reach.latecomers:
            log.info(
                "apply_due_corporate_actions: action %s (ex_date %s, applied late) skips "
                "portfolios %s, which hold nothing they owned at the ex-date",
                action_id,
                ex_date,
                list(reach.latecomers),
            )
        candidates = list(reach.visited)
        completed = True
        for portfolio_id in candidates:
            action = await session.get(CorporateAction, action_id)
            # Nothing in this codebase deletes a `corporate_actions` row, and
            # this is the same transaction that selected it moments ago --
            # asserted rather than silently skipped, matching this module's
            # own `assert instrument is not None` a few functions up.
            assert action is not None
            try:
                application = await apply_to_portfolio(
                    session, clock, action=action, portfolio_id=portfolio_id, redis=redis
                )
            except (ValueError, DomainError, SQLAlchemyError):
                await session.rollback()
                log.warning(
                    "apply_due_corporate_actions: action %s's application to portfolio "
                    "%s failed; leaving the action unstamped so a later sweep retries it",
                    action_id,
                    portfolio_id,
                    exc_info=True,
                )
                completed = False
                continue
            await session.commit()
            # `attempted and not already_applied` is `claim.first is True`
            # read from the outside: `attempted=False` is the `OTHER`/
            # deleted-portfolio exits, which reach neither the gate nor a
            # write, and `already_applied=True` is a pair the gate found
            # already recorded. Neither is new work this call did -- see
            # `Application`'s own docstring and this function's for why
            # `not application.already_applied` alone over-counts both.
            if application.attempted and not application.already_applied:
                claimed += 1
        if completed:
            action = await session.get(CorporateAction, action_id)
            assert action is not None
            action.applied_at = clock.now()
            await session.commit()
    return claimed
