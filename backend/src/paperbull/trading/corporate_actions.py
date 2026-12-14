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
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_FLOOR, ROUND_HALF_UP, Decimal
from typing import Any, cast

from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import case, exists, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.calendar.domain import REGULAR_OPEN
from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.corporate_actions.models import CorporateAction
from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.instruments.successions import (
    ActiveSuccession,
    active_successions,
    chain_members,
    last_session,
    succession_out_of,
    successions_into,
    successor_of,
)
from paperbull.platform.clock import IST, Clock
from paperbull.platform.errors import DomainError
from paperbull.trading import exit_plans, ledger, watchlist
from paperbull.trading.enums import (
    CancelReason,
    LedgerType,
    OrderSide,
    OrderStatus,
    OrderType,
    PortfolioStatus,
)
from paperbull.trading.errors import OrderNotCancellable
from paperbull.trading.models import (
    CorporateActionApplication,
    ExitPlan,
    Fill,
    Holding,
    InstrumentSuccessionApplication,
    Order,
    Portfolio,
    WatchlistEntry,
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

    **`applied_at` is the fence, and the fence is the whole reason
    cancellation can safely sit outside the once-only gate.** Only orders with
    `placed_at <= applied_at` are cancelled: those are the orders whose limit
    price was chosen against the *pre*-adjustment share count, which is what
    §3.4 is about. The caller passes `_cancellation_fence`'s answer: the
    recorded application's own time when it was claimed before the ex-date's
    open, and the open itself when it was claimed later (T12-R2).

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
      orders placed at or before `_cancellation_fence(claim.applied_at,
      ex_date)`: the claim's own time, or the ex-date's 09:15 open if the claim
      came after it (T12-R2). On an on-time first application that admits
      everything; on a re-run it admits only what the earlier pass should
      already have cancelled. Without it, a re-run cancels a valid limit order
      the user placed afterwards at post-adjustment prices -- measured, before
      the fence existed.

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
    tell from the holding alone. Two things keep it honest, at two layers:

    * the sweep's third selection stage (`_opened_after_the_ex_date`) keeps a
      position bought *entirely* after the ex-date from ever being offered
      here -- a selection, not a check in this function, because the gate row
      is written above both §3.4 branches and "recorded but not applied" is
      the state that makes §4.7's invariant 2 false forever;
    * for a position held at the ex-date and traded since, **this function
      dates it from `fills`** (T12-R4, `_since_the_ex_date`): a split or bonus
      scales only what was held at the boundary, and a dividend is credited on
      it. That is "recorded *and* applied", and §4.7's replay folds a factor at
      the earlier of its claim and its ex-date boundary, which is the same
      quantity. A shape the record cannot reconstruct raises
      `LateApplicationRefused` before anything commits, so it is "neither
      recorded nor applied" -- never the third state.

    On an on-time run no fill can sit in that window (the market has not
    opened), so both layers read nothing and change nothing.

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
    holding = await _locked_holding(session, portfolio_id=portfolio_id, instrument_id=instrument_id)
    held_at_ex_date: Decimal | None = None
    if holding is not None:
        # §3.4's "qty held at ex-date" (T12-R4): the current quantity less the
        # window's net fills, exact for every shape, a position since closed
        # included -- a dividend needs no cost. Refused, after the gate and
        # before the credit (the caller's rollback discards the claim), only
        # where the fills do not date every share.
        since = await _since_the_ex_date(
            session, action=action, portfolio_id=portfolio_id, instrument_id=instrument_id
        )
        if since.rescaled:
            raise LateApplicationRefused(
                action_id=action.id,
                portfolio_id=portfolio_id,
                reason="a split or bonus going ex on or after this dividend was applied to the "
                "holding first, so it is in another share base than the ex-date's",
            )
        if since.lineage_traded:
            raise LateApplicationRefused(
                action_id=action.id,
                portfolio_id=portfolio_id,
                reason="a listing the holding migrated from traded since the ex-date",
            )
        held_at_ex_date = holding.qty - since.net
    return await _credit_dividend(
        session,
        clock,
        action=action,
        portfolio_id=portfolio_id,
        holding=holding,
        amount_per_share=action.dividend_amount,
        qty=held_at_ex_date,
    )


def _cancellation_fence(applied_at: datetime, ex_date: date) -> datetime:
    """The newest `placed_at` a split's cancellation may reach:
    **`min(claim time, the ex-date's 09:15 IST open)`** (T12-R2, which
    replaces T11-R2's midnight fence).

    One rule, because the question is one fact about the order: **was its
    price chosen before the exchange adjusted the quote?** Before the ex-date's
    open the only price a trader could see was the previous close, in
    pre-adjustment rupees, so such an order is stale and §3.4 cancels it. From
    the open on, the live quote is the adjusted one, so an order placed then
    is priced correctly and cancelling it is the defect.

    * **An on-time claim** (the 08:45 run, before the open) fences on its own
      time, exactly as `_cancel_pending_limit_orders` describes, and so does
      any re-run of it: a re-run can finish a leftover, never reach an order
      placed after the claim.
    * **A claim made after the open** -- days late, or the same day (an 08:45
      run that failed and was redelivered at 11:00) -- fences at the open: the
      orders placed before it are cancelled, the ones after it survive. T11-R2
      fenced the days-late case at midnight, which spared the stale orders
      placed between midnight and the open, and left the same-day case
      cancelling every post-open order up to the claim.
    * **A re-run of either** reads the same claim, so it fences where the
      first pass did.

    `REGULAR_OPEN` rather than the session calendar: an ex-date is a trading
    session by construction, and only a special session (Muhurat) opens at
    another time -- T12-R2 states what that costs. `_ex_date_boundary`
    (midnight) is still the *entitlement* instant, which dates fills; this is
    the *price* instant, which dates orders.
    """
    return min(applied_at, _ex_date_open(ex_date))


def _ex_date_open(ex_date: date) -> datetime:
    """09:15 IST on the ex-date (`REGULAR_OPEN`): the first instant a trader
    could see the exchange-adjusted price. See `_cancellation_fence`."""
    return datetime.combine(ex_date, REGULAR_OPEN, tzinfo=IST).astimezone(UTC)


# --- The late path: what was held at the ex-date (T12-R4, F6) --------------
#
# An action applied on time (08:45 on its ex-date, before the open) meets a
# holding no fill has touched since the ex-date began, so "qty held at
# ex-date" is the current qty. An action applied later -- ingested or linked
# late, held back, a missed morning, or the same morning redelivered after the
# open -- meets a holding the window's own fills have already changed. Those
# fills were made in the exchange's adjusted shares at adjusted prices, so the
# action must scale only what was held at the boundary and leave the window's
# net change as it is. Every function below reads the window from `fills` and
# the application records; `holdings` keeps no history, so a shape those
# records cannot date is refused, never guessed.


class LateApplicationRefused(DomainError):
    """A late corporate action this engine will not apply to one portfolio
    (T12-R4): the stored record cannot say what the portfolio held at the
    ex-date, or what its sales since then realised.

    Raised before anything commits. The sweep rolls the pair back, leaves the
    action unstamped, logs a warning and reports the pair (` refused=N` in
    the 08:45 job's detail, flagged on the status page); a person applies it
    by hand. Never a guess, because a guess here is a user's share count.
    """

    code = "late_application_refused"

    def __init__(
        self, *, action_id: int, portfolio_id: int, reason: str, blocked_by: int | None = None
    ) -> None:
        super().__init__(f"corporate action {action_id} on portfolio {portfolio_id}: {reason}")
        self.action_id = action_id
        self.portfolio_id = portfolio_id
        self.reason = reason
        # The earlier refused action this one waits behind (T12-R9), or `None`
        # for a refusal of its own -- the one a person has to resolve. The
        # 08:45 job counts only these (T12-R16).
        self.blocked_by = blocked_by


@dataclass(frozen=True)
class _Since:
    """What one portfolio did to one listing from an action's ex-date boundary on.

    `fills` are the listing's own, oldest first, as `(side, qty, price)`.
    `lineage_traded`: a listing the holding migrated *from* traded in the
    window, so the fills here do not account for every share that arrived.
    `migrated`: a migration moved shares into the holding in the window.
    `rescaled`: another split or bonus that takes effect at or after this
    action's ex-date was applied to the portfolio first, so the holding is in
    a share base later than the ex-date's.
    `engine_writes`: the claim times of every split or bonus applied to this
    portfolio on these listings in the window. `_apply_factor` stamps the plan
    it scales with its claim's time, so a plan whose `updated_at` is one of
    these was last written by the engine, not by the trader (T12-R10).
    """

    fills: tuple[tuple[str, Decimal, Decimal], ...] = ()
    lineage_traded: bool = False
    migrated: bool = False
    rescaled: bool = False
    engine_writes: frozenset[datetime] = frozenset()

    @property
    def net(self) -> Decimal:
        return sum(
            (qty if side == OrderSide.BUY else -qty for side, qty, _price in self.fills),
            Decimal(0),
        )


async def _since_the_ex_date(
    session: AsyncSession, *, action: CorporateAction, portfolio_id: int, instrument_id: int
) -> _Since:
    """The window from `action`'s ex-date boundary to now, for one portfolio.

    Fills are dated by `filled_at` against midnight IST on the ex-date
    (`_ex_date_boundary`): the entitlement instant, which no fill can reach on
    an on-time run (the market opens at 09:15), so an on-time application reads
    an empty window and behaves exactly as before.

    `rescaled` counts another factor-bearing application to this portfolio in
    the window on an action going ex **after** this one -- or, for a dividend,
    on or after it, because the sweep credits a dividend before a split or
    bonus sharing its ex-date (it was declared on the pre-split count). An
    action going ex *earlier* but applied in the window is not counted: from
    its application on, the holding is in the exchange's own shares again, the
    same shares the window's fills are in.
    """
    boundary = _ex_date_boundary(action.ex_date)
    fills = tuple(
        (side, qty, price)
        for side, qty, price in (
            await session.execute(
                select(Order.side, Fill.qty, Fill.price)
                .select_from(Order)
                .join(Fill, Fill.order_id == Order.id)
                .where(
                    Order.portfolio_id == portfolio_id,
                    Order.instrument_id == instrument_id,
                    Fill.filled_at >= boundary,
                )
                .order_by(Fill.filled_at, Fill.id)
            )
        ).tuples()
    )
    lineage = [
        member
        for member, _factors in (
            await _lineage(session, instrument_id=instrument_id, portfolio_ids=[portfolio_id])
        ).get(portfolio_id, [])
    ]
    lineage_traded = migrated = False
    if lineage:
        lineage_traded = bool(
            await session.scalar(
                select(
                    exists().where(
                        Fill.order_id == Order.id,
                        Order.portfolio_id == portfolio_id,
                        Order.instrument_id.in_(lineage),
                        Fill.filled_at >= boundary,
                    )
                )
            )
        )
        migrated = bool(
            await session.scalar(
                select(
                    exists().where(
                        InstrumentSuccessionApplication.portfolio_id == portfolio_id,
                        InstrumentSuccessionApplication.predecessor_id.in_(lineage),
                        InstrumentSuccessionApplication.applied_at >= boundary,
                    )
                )
            )
        )
    engine_writes = frozenset(
        await session.scalars(
            select(CorporateActionApplication.applied_at)
            .join(
                CorporateAction,
                CorporateAction.id == CorporateActionApplication.corporate_action_id,
            )
            .where(
                CorporateActionApplication.portfolio_id == portfolio_id,
                CorporateActionApplication.applied_at >= boundary,
                CorporateAction.id != action.id,
                CorporateAction.instrument_id.in_([instrument_id, *lineage]),
                CorporateAction.price_factor.is_not(None),
            )
        )
    )
    later = (
        CorporateAction.ex_date > action.ex_date
        if action.price_factor is not None
        else CorporateAction.ex_date >= action.ex_date
    )
    rescaled = bool(
        await session.scalar(
            select(
                exists().where(
                    CorporateActionApplication.corporate_action_id == CorporateAction.id,
                    CorporateActionApplication.portfolio_id == portfolio_id,
                    CorporateActionApplication.applied_at >= boundary,
                    CorporateAction.id != action.id,
                    CorporateAction.instrument_id.in_([instrument_id, *lineage]),
                    CorporateAction.price_factor.is_not(None),
                    later,
                )
            )
        )
    )
    return _Since(
        fills=fills,
        lineage_traded=lineage_traded,
        migrated=migrated,
        rescaled=rescaled,
        engine_writes=engine_writes,
    )


def _scale_what_was_held(
    *,
    action_id: int,
    portfolio_id: int,
    held: AdjustedPosition,
    realised_pnl: Decimal,
    plan_written_at: datetime | None,
    since: _Since,
    factor: Decimal,
    ex_date: date,
) -> tuple[AdjustedPosition, Decimal] | None:
    """A split or bonus applied to a holding the window has traded (T12-R4).

    `held` is the holding and its plan as they stand. Returns the adjusted
    position and the realised P&L, `None` when nothing was held at the
    ex-date, or raises `LateApplicationRefused`. Pure: no session.

    The quantity held at the boundary is `held.qty - since.net` -- exact,
    since every term is an 8dp share count. That quantity is scaled exactly
    as `adjust()` scales a whole holding; the window's net change is added
    back unscaled. Two shapes are supported, because only these two leave
    enough in the record to reconstruct the cost:

    * **Bought only** (a top-up). Under the average-cost method a split
      changes no cost and a buy adds its own, so the on-time book's
      invested amount is the late book's: `avg_cost` is the holding's cost
      over the new quantity, the shape `apply_through_migration` already
      uses. Realised P&L is untouched (nothing was sold).
    * **Sold only, the position still open** (a trim). A sale never moves
      `avg_cost`, so the late book sold against today's `avg_cost`; the
      on-time book would have sold against that times the factor. So
      `avg_cost` is `adjust()`'s, and each sale's realised P&L is restated
      at the adjusted cost: `fills.py`'s own `(price - avg_cost) x qty` to
      the paisa, the late figure taken out and the on-time one put in.
      Exact, not approximate.

    Refused: a window that both bought and sold (the cost each sale
    realised against is not stored); a position closed in the window
    (`fills.py` zeroes `avg_cost` at the close, so the ex-date's cost is
    gone); a sale the adjusted holding could not have covered, or that
    exactly closed it (a consolidation); a plan the trader wrote since the
    ex-date's open (a replaced plan is already in adjusted prices, a re-saved
    one is not, and the record cannot tell them apart -- a write by this
    engine's own earlier application in the window is recognised and
    ignored); a holding in a later share base (`rescaled`);
    and one a migration reached in the window (`migrated`: shares the fills
    here did not bring, and an `avg_cost` a sale may not have seen).
    """

    def refused(reason: str) -> LateApplicationRefused:
        return LateApplicationRefused(action_id=action_id, portfolio_id=portfolio_id, reason=reason)

    if since.rescaled:
        raise refused(
            "a split or bonus going ex later was applied to this holding first, so it is in "
            "another share base than the ex-date's"
        )
    if since.migrated:
        raise refused("a succession moved shares into this holding since the ex-date")
    net = since.net
    at_ex_date = held.qty - net
    if at_ex_date <= 0:
        # Everything held now arrived in the window: nothing to scale. (A
        # negative figure needs a sale of shares never held, which `fills.py`
        # refuses; it is read the same way rather than given a branch.)
        return None
    bought = any(side == OrderSide.BUY for side, _qty, _price in since.fills)
    sold = any(side == OrderSide.SELL for side, _qty, _price in since.fills)
    if bought and sold:
        raise refused(
            "it bought and sold since the ex-date, so the average cost its sales realised "
            "against is not stored"
        )
    if sold and held.qty == 0:
        raise refused(
            "it closed the position since the ex-date, which zeroed the average cost the "
            "ex-date's shares carried"
        )
    if (
        plan_written_at is not None
        and plan_written_at >= _ex_date_open(ex_date)
        and plan_written_at not in since.engine_writes
    ):
        raise refused(
            "its exit plan was written since the ex-date's open, so the plan's prices may "
            "already be adjusted"
        )
    scaled = adjust(
        qty=at_ex_date,
        avg_cost=held.avg_cost,
        factor=factor,
        stop_loss=held.stop_loss,
        target=held.target,
    )
    qty = scaled.qty + net
    if qty <= 0:
        # A consolidation only (a split or bonus multiplies the ex-date
        # holding, so a sale the late book could make always fits). Below
        # zero the on-time book could not have sold it; at exactly zero it
        # would have closed the position, zeroing its cost and spending its
        # plan, which is `fills.py`'s to do, not this function's (T12-R12).
        raise refused(
            "since the ex-date it sold at least the whole adjusted ex-date holding (a "
            "consolidation): the on-time book would have closed the position, or could not "
            "have made the sale"
        )
    if not sold:
        return replace(
            scaled, qty=qty, avg_cost=_quantize(held.qty * held.avg_cost / qty, _MONEY_SCALE)
        ), realised_pnl
    restated = realised_pnl
    for _side, sale, price in since.fills:
        restated += _quantize((price - scaled.avg_cost) * sale, _PAISE) - _quantize(
            (price - held.avg_cost) * sale, _PAISE
        )
    return replace(scaled, qty=qty), restated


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

    **Only what was held at the ex-date is scaled (T12-R4).** With no fill in
    the window since the ex-date began -- every on-time run -- that is the
    whole holding, as it always was. With fills in it, `_scale_what_was_held`
    scales the quantity held at the boundary and leaves the window's net
    change unscaled, or refuses. A refusal raises *after* the gate's insert
    and before anything commits (no cancellation has run), so the caller's
    rollback discards the claim with everything else -- the same rollback
    `apply_due_corporate_actions` already needs for any raise past the gate.
    """
    # The claim's own time, not a second `clock.now()`: a later late factor
    # recognises a plan this application scaled by exactly this instant
    # (`_Since.engine_writes`, T12-R10). Read only when `claim.first`, when
    # it is this call's own claim.
    now = claim.applied_at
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
        held = AdjustedPosition(
            qty=holding.qty,
            avg_cost=holding.avg_cost,
            stop_loss=None if plan is None else plan.stop_loss,
            target=None if plan is None else plan.target,
        )
        since = await _since_the_ex_date(
            session, action=action, portfolio_id=portfolio_id, instrument_id=instrument_id
        )
        late = (
            _scale_what_was_held(
                action_id=action.id,
                portfolio_id=portfolio_id,
                held=held,
                realised_pnl=holding.realised_pnl,
                plan_written_at=None if plan is None else plan.updated_at,
                since=since,
                factor=factor,
                ex_date=action.ex_date,
            )
            if since.fills or since.lineage_traded
            else (
                adjust(
                    qty=held.qty,
                    avg_cost=held.avg_cost,
                    factor=factor,
                    stop_loss=held.stop_loss,
                    target=held.target,
                ),
                holding.realised_pnl,
            )
        )
        if late is not None:
            adjusted, holding.realised_pnl = late
            holding.qty = adjusted.qty
            holding.avg_cost = adjusted.avg_cost
            holding.updated_at = now
        if adjusted is not None and plan is not None:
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
        applied_at=_cancellation_fence(claim.applied_at, action.ex_date),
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
    qty: Decimal | None = None,
) -> Application:
    """§3.4 row 2: `amount per share x qty held at ex-date`, as a `dividend`
    entry in `cash_ledger` and nothing else.

    `LedgerType.DIVIDEND` has existed since M2a with no writer; this is it.
    `qty`, when given, overrides the holding's: `apply_through_migration`
    credits the predecessor quantity a migrated holder carried off.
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
    if qty is None:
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
    arms, so the two cannot drift apart: a status filter (Ruling 19's archived
    behaviour) that held on only one arm would be a silent hole in whichever
    arm lost it.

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

    **Every `kind`, user and model alike (ISIN-successions S-G).** Until that
    milestone this read "Only `kind = user`": §4.6 model portfolios were out of
    M2e's scope, so this filter kept the engine away from them. The filter is
    gone because §4.6 says model portfolios use *the same engine*, and the
    M3e pre-flight found the gap: a model book holding a stock through a split
    would be wrong by the whole factor forever, exactly as an unswept user
    book would. A model portfolio is an ordinary book with ordinary holdings
    and orders, so it is selected on the same two arms and the same Ruling 19
    status rule, and its `user_id` is NULL only for event delivery
    (`cancel_order` publishes nothing for it). `apply_to_portfolio` carried no
    kind check before and still carries none.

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
    spread over 20 instruments (50 of them on the target one), the plan was
    the one below. **It is the M2e-era measurement**: its `kind = 'user'`
    term is the filter ISIN-successions S-G removed, leaving `status` as the
    only per-row filter on `portfolios`. That changes no access path, so it
    was not re-measured.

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
    # lost it would be a silent hole in exactly one half of §3.4 row 1. No
    # `kind` term: model portfolios are admitted (S-G).
    eligible = (Portfolio.status.in_(statuses),)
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
    boundary -- which is what `>=` means wherever fills are dated against it
    (`_bought_entirely_since`, `_since_the_ex_date`). Orders are dated
    against the ex-date's open instead (`_cancellation_fence`): an order's
    question is which price it saw, not who was entitled.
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

    **Where the predicate stops, and what takes over.** A portfolio that held
    some at the ex-date and traded the name afterwards is **not** excluded
    here -- it is entitled to the action. Until T12-R4 the whole of its
    position, the post-ex-date tranche included, was then scaled (the
    whole-branch review's F6). Now the applier itself dates it:
    `_scale_what_was_held` scales only the quantity held at the boundary and
    leaves the window's net change unscaled, or refuses a shape the record
    cannot reconstruct. This stage stays as the *selection* half: a portfolio
    whose whole position arrived in the window records no application row at
    all, which is what keeps §4.7's replay true for it.

    **Two guards against being wrong in the dangerous direction.** Excluding
    a portfolio that *did* hold at the ex-date is the harmful mistake -- it
    leaves a real position unscaled against an exchange-adjusted price feed
    forever (the same argument that makes Ruling 19 apply a split to an
    archived portfolio). So:

    * **The fills sum behaves as an inner join.** A portfolio with no fill
      at or after the boundary has no sum and is never excluded. That is not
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
      could make a genuine holder look like a latecomer. The `scaled_since`
      set below drops any portfolio with a factor-bearing application on this
      instrument at or after the boundary out of the *exclusion* set, so such
      a portfolio is treated exactly as it was before this fence existed.
      Both unsound directions are therefore "behave as the old code did",
      never "skip a real holder".

    **A holding that crossed a succession is dated by its predecessor's fills
    too** (ISIN-successions Task 4; the Task 3b review's hole). A migration
    moves the `holdings` row and leaves `orders` and `fills` keyed to the
    predecessor, because they are the record of what happened to that ISIN.
    Read against the successor alone, a migrated holding has no fills, so the
    inner join above would never exclude it, and every historical action
    linked late to the successor would reach it however recently it was
    bought. So the fills of every listing the portfolio's holding migrated
    *from* (`_lineage`, read from `instrument_succession_applications`) count
    as this instrument's, converted into this instrument's shares through
    the factors each migration applied, with the same per-step 8dp
    `ROUND_HALF_UP` the migration used, so a whole position bought after the
    ex-date compares *equal* to the holding rather than a rounding apart. A
    factor-bearing application on any of those listings inside the window
    suspends the exclusion, as it does for this instrument.

    **No `if not portfolio_ids: return set()` short-circuit**, deliberately,
    though one was written first. An empty candidate list is ordinary (a late
    dividend on an instrument nobody holds) and SQLAlchemy renders `IN ()` as
    a false predicate, so the queries below answer it correctly for the cost
    of a few trivial round trips -- whereas the short-circuit was a branch no
    test reached, which is the same shape as the dead predicate the fix
    wave's F3 was about. Covered by
    `test_a_late_action_with_no_candidates_at_all_still_completes`.
    """
    held: dict[int, Decimal] = {
        portfolio_id: qty
        for portfolio_id, qty in (
            await session.execute(
                select(Holding.portfolio_id, Holding.qty).where(
                    Holding.instrument_id == instrument_id,
                    Holding.portfolio_id.in_(portfolio_ids),
                    # `qty > 0` is load-bearing twice over: a holding at zero
                    # has nothing to scale wrongly (so excluding it would only
                    # lose §3.4's cancellation for no gain), and `net >= qty`
                    # would be true of every zero holding whose window
                    # contains a net sale.
                    Holding.qty > 0,
                )
            )
        ).tuples()
    }
    return await _bought_entirely_since(
        session, instrument_id=instrument_id, held=held, boundary=boundary
    )


async def _bought_entirely_since(
    session: AsyncSession,
    *,
    instrument_id: int,
    held: dict[int, Decimal],
    boundary: datetime,
) -> set[int]:
    """Of `held` (portfolio -> a positive quantity of `instrument_id`), those whose
    fills since `boundary`, on this listing and every listing it migrated
    from, account for all of it. `_opened_after_the_ex_date`'s test, shared
    with `_followers` (fix round, I-1), which asks it of the quantity a
    portfolio carried off a predecessor rather than of a current holding.
    """
    portfolio_ids = list(held)
    lineage = await _lineage(session, instrument_id=instrument_id, portfolio_ids=portfolio_ids)
    members = {instrument_id} | {
        member for ancestors in lineage.values() for member, _ in ancestors
    }
    # One signed sum per (candidate, listing), over fills from the ex-date
    # boundary on. `Order.side` is where a fill's direction lives -- `fills`
    # carries no side of its own -- exactly as §4.7's own replay reads it
    # (`_qty_rebuilt_from_fills_and_actions`).
    bought_since: dict[tuple[int, int], Decimal] = {
        (portfolio_id, member): net
        for portfolio_id, member, net in (
            await session.execute(
                select(
                    Order.portfolio_id,
                    Order.instrument_id,
                    func.sum(case((Order.side == OrderSide.SELL, -Fill.qty), else_=Fill.qty)),
                )
                .select_from(Order)
                .join(Fill, Fill.order_id == Order.id)
                .where(
                    Order.portfolio_id.in_(portfolio_ids),
                    Order.instrument_id.in_(members),
                    Fill.filled_at >= boundary,
                )
                .group_by(Order.portfolio_id, Order.instrument_id)
            )
        ).tuples()
    }
    # "Has *this* portfolio had a factor applied to *this* listing since the
    # boundary", per pair, not "has anyone".
    scaled_since = set(
        (
            await session.execute(
                select(CorporateActionApplication.portfolio_id, CorporateAction.instrument_id)
                .join(
                    CorporateAction,
                    CorporateAction.id == CorporateActionApplication.corporate_action_id,
                )
                .where(
                    CorporateActionApplication.portfolio_id.in_(portfolio_ids),
                    CorporateActionApplication.applied_at >= boundary,
                    CorporateAction.instrument_id.in_(members),
                    CorporateAction.price_factor.is_not(None),
                )
            )
        ).tuples()
    )
    latecomers: set[int] = set()
    for portfolio_id, qty in held.items():
        listings = [(instrument_id, ()), *lineage.get(portfolio_id, [])]
        if any((portfolio_id, member) in scaled_since for member, _ in listings):
            continue
        dated = [
            _in_successor_shares(bought_since[(portfolio_id, member)], factors)
            for member, factors in listings
            if (portfolio_id, member) in bought_since
        ]
        # No fill since the boundary on any listing: nothing dates this
        # position, so it is never excluded (the inner join's rule).
        if dated and sum(dated, Decimal(0)) >= qty:
            latecomers.add(portfolio_id)
    return latecomers


def _in_successor_shares(qty: Decimal, factors: Sequence[Decimal]) -> Decimal:
    """`qty` of a predecessor, in its successor's shares: each factor as `adjust()` divides."""
    for factor in factors:
        qty = _quantize(qty / factor, _QTY_SCALE)
    return qty


async def _lineage(
    session: AsyncSession, *, instrument_id: int, portfolio_ids: Sequence[int]
) -> dict[int, list[tuple[int, tuple[Decimal, ...]]]]:
    """For each portfolio, the listings its `instrument_id` holding migrated from.

    Each entry is `(predecessor_id, factors)`: the factors, in order, that
    turn the predecessor's shares into `instrument_id`'s. Walked back one
    succession at a time (a successor has at most one predecessor), and only
    through migrations that moved a holding (`moved` or `merged`). A chain
    A -> B -> C gives C's holder both B (B -> C's factors) and A (A -> B's,
    then B -> C's).
    """
    out: dict[int, list[tuple[int, tuple[Decimal, ...]]]] = {}
    following: dict[int, tuple[Decimal, ...]] = {p: () for p in portfolio_ids}
    current = instrument_id
    seen = {current}
    while following:
        into = await successions_into(session, current)
        if not into:
            break
        predecessor = into[0].predecessor_id
        if predecessor in seen:  # pragma: no cover - the table's CHECK and UNIQUE forbid it
            raise RuntimeError(f"instrument_successions has a cycle through {predecessor}")
        seen.add(predecessor)
        rows = (
            await session.execute(
                select(
                    InstrumentSuccessionApplication.portfolio_id,
                    InstrumentSuccessionApplication.detail,
                ).where(
                    InstrumentSuccessionApplication.predecessor_id == predecessor,
                    InstrumentSuccessionApplication.portfolio_id.in_(list(following)),
                )
            )
        ).tuples()
        reached: dict[int, tuple[Decimal, ...]] = {}
        for portfolio_id, detail in rows:
            if detail.get("mode") not in (_MOVED, _MERGED):
                continue
            raw = detail.get("factors") or []
            assert isinstance(raw, list)
            factors = tuple(Decimal(str(f)) for f in raw) + following[portfolio_id]
            out.setdefault(portfolio_id, []).append((predecessor, factors))
            reached[portfolio_id] = factors
        following = reached
        current = predecessor
    return out


async def _switch_owned_by_migration(
    session: AsyncSession, *, instrument_id: int, ex_date: date, portfolio_ids: Sequence[int]
) -> set[int]:
    """Of `portfolio_ids`, those a migration already carried across this action's switch.

    **RULING 1's engine half (ISIN-successions Task 4).** A split or bonus
    linked to a successor with `ex_date` inside its switch window,
    `(last_session(predecessor), effective_date]`, *is* the switch. A
    portfolio that migrated across that switch has had it accounted for by
    the migration: by a reviewed factor (when no linked action covered the
    switch at the time), by the successor's in-window actions the migration
    applied itself, or by the predecessor's in-window actions the sweep
    applied before the migration ran. Scaling it again here would be the
    double application RULING 1 exists to prevent: a reviewed factor, then
    the action it stood in for, linked a day later.

    Any application row counts, including one that only cancelled orders: a
    portfolio holding the successor *natively* bought it on or after its
    first session, which is on or after every in-window ex-date, so it was
    never entitled to the action either.

    Dividends are not owned by the migration and never come here: the
    migration credits nothing, so an in-window dividend still reaches a
    migrated holder, dated by `_opened_after_the_ex_date` through its lineage.
    """
    owned: set[int] = set()
    for link in await successions_into(session, instrument_id):
        if ex_date > link.effective_date:
            continue
        last = await last_session(session, link.predecessor_id)
        if last is not None and ex_date <= last:
            continue
        owned |= set(
            await session.scalars(
                select(InstrumentSuccessionApplication.portfolio_id).where(
                    InstrumentSuccessionApplication.predecessor_id == link.predecessor_id,
                    InstrumentSuccessionApplication.portfolio_id.in_(portfolio_ids),
                )
            )
        )
    return owned


@dataclass(frozen=True)
class HoldBack:
    """One model portfolio the sweep may have to hold back (T6-R21, T11-R1).

    `first_unbooked` is the first session the nightly runner has not booked;
    `instruments` is every listing an action must touch to reach the
    portfolio -- what it holds, and what its outstanding signals will trade
    (`recommendations.arena.live_data.touched`, the runner's own definition).
    **`None` means every instrument**: the 08:45 job's fallback when it could
    not read them (T11-R3), which holds the portfolio back from every action
    going ex after `first_unbooked` rather than from none.

    Built by the Arena side and only read here, so `trading` never imports
    `recommendations` (§2.2's one-way edge).
    """

    first_unbooked: date
    instruments: frozenset[int] | None

    def reaches(self, ex_date: date, chain: frozenset[int]) -> bool:
        """An action going ex `ex_date` on a listing in `chain` (its
        succession chain, itself included) can reach this portfolio's books
        before the runner has booked them up to it."""
        if self.first_unbooked >= ex_date:
            return False
        return self.instruments is None or not self.instruments.isdisjoint(chain)


@dataclass(frozen=True)
class SweepReach:
    """The portfolios the sweep applies one due action to, and the ones it skips.

    `latecomers` hold nothing they owned at the ex-date; `migrated` crossed
    this action's switch through a succession that already accounted for it
    (`_switch_owned_by_migration`, ISIN-successions Task 4). `followers`
    migrated *off* this action's listing before the action reached them, and
    are applied through their migration (`apply_through_migration`, fix
    round I-1); a follower that bought after the ex-date is a latecomer.
    """

    visited: tuple[int, ...]
    latecomers: tuple[int, ...]
    migrated: tuple[int, ...] = ()
    followers: tuple[int, ...] = ()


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
    `_candidate_portfolios`, minus (for a split or bonus) the portfolios a
    succession's migration already carried across this action's switch
    (`_switch_owned_by_migration`), then, **only when `ex_date < today`**
    (the late path), minus `_opened_after_the_ex_date`'s latecomers. The
    sweep itself calls this, so the preview and the 08:45 run cannot drift
    apart.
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
    owned: set[int] = set()
    if price_factor is not None:
        owned = await _switch_owned_by_migration(
            session, instrument_id=instrument_id, ex_date=ex_date, portfolio_ids=candidates
        )
    carried_off, owned_off = await _migrated_off(
        session, instrument_id=instrument_id, ex_date=ex_date, price_factor=price_factor
    )
    if price_factor is None and carried_off:
        # Ruling 19 for a follower too: a dividend credits no archived book.
        active = set(
            await session.scalars(
                select(Portfolio.id).where(
                    Portfolio.id.in_(list(carried_off)),
                    Portfolio.status == PortfolioStatus.ACTIVE,
                )
            )
        )
        carried_off = {p: q for p, q in carried_off.items() if p in active}
    owned |= owned_off
    migrated = tuple(sorted(owned))
    # A follower's old row (at qty 0 after a merge) must not be visited as an
    # ordinary holder: that visit would claim the gate row and credit zero.
    candidates = [p for p in candidates if p not in owned and p not in carried_off]
    if ex_date >= today:
        return SweepReach(tuple(candidates), (), migrated, tuple(sorted(carried_off)))
    # The retry path, and only it. For `ex_date == today` the 08:45
    # schedule already makes `holdings.qty` the quantity held at the
    # ex-date (no fill can have landed: the market has not opened), so
    # this costs nothing on the ordinary path and changes nothing about
    # it. See `_opened_after_the_ex_date` for what it excludes and why
    # the fence belongs here rather than inside the applier.
    boundary = _ex_date_boundary(ex_date)
    latecomers = await _opened_after_the_ex_date(
        session, instrument_id=instrument_id, portfolio_ids=candidates, boundary=boundary
    )
    # A follower is dated by the shares it carried off this listing, in this
    # listing's own units: everything it carried, it bought since the ex-date?
    late_followers = await _bought_entirely_since(
        session,
        instrument_id=instrument_id,
        held={p: q for p, q in carried_off.items() if q > 0},
        boundary=boundary,
    )
    return SweepReach(
        tuple(p for p in candidates if p not in latecomers),
        tuple(sorted(latecomers | late_followers)),
        migrated,
        tuple(sorted(p for p in carried_off if p not in late_followers)),
    )


async def _migrated_off(
    session: AsyncSession, *, instrument_id: int, ex_date: date, price_factor: Decimal | None
) -> tuple[dict[int, Decimal], set[int]]:
    """For an action on a listing its holders have migrated *off*: (followers, owned).

    **Fix round I-1.** An action on a predecessor that is linked or ingested
    after the migration used to reach nobody: the holding had left, and the
    sweep found no failure and stamped `applied_at`, so a dividend was lost
    or a bonus never applied, permanently. Now:

    * a portfolio whose migration off this listing moved a holding (`moved`
      or `merged`) **follows** the action, with the predecessor quantity it
      carried off (`detail.before.qty`) -- the quantity the action would have
      met had it been swept before the migration, since the old listing
      cannot be traded after its switch;
    * except a split or bonus **inside the switch window**
      `(last_session, effective_date]`, which is the switch itself and is
      **owned** by the migration (T4-R6, from the predecessor's side): those
      portfolios are skipped, so the closed row a merge leaves is not even
      visited.

    Only an action dated on or before the switch follows: one dated after it
    belongs to the successor, where pass 2 re-links it. Until it does, the
    sweep leaves it unstamped (`_misfiled_after_switch`, fix wave W-R3).
    """
    link = await succession_out_of(session, instrument_id)
    if link is None or ex_date > link.effective_date:
        return {}, set()
    rows = list(
        (
            await session.execute(
                select(
                    InstrumentSuccessionApplication.portfolio_id,
                    InstrumentSuccessionApplication.detail,
                ).where(InstrumentSuccessionApplication.predecessor_id == instrument_id)
            )
        ).tuples()
    )
    if not rows:
        return {}, set()
    last = await last_session(session, instrument_id)
    if price_factor is not None and (last is None or ex_date > last):
        return {}, {portfolio_id for portfolio_id, _ in rows}
    followers: dict[int, Decimal] = {}
    for portfolio_id, detail in rows:
        if detail.get("mode") not in (_MOVED, _MERGED):
            continue
        before = detail.get("before")
        assert isinstance(before, dict)
        followers[portfolio_id] = Decimal(str(before["qty"]))
    return followers, set()


async def _misfiled_after_switch(
    session: AsyncSession, *, instrument_id: int, ex_date: date
) -> bool:
    """Whether an action on `instrument_id` is dated after an active switch off it (W-R3).

    Such an action belongs to the successor (`_migrated_off` gives it no
    followers), and a superseded listing has no holders left to meet it. Swept
    as it stands it reaches nobody, `completed` stays `True` and `applied_at`
    is stamped, and once pass 2 re-links it the successor's holders never get
    it: the whole-branch review's I-1, measured as a lost ₹2,500 dividend
    when the 08:00 job was missed. `successor_of(on=ex_date - 1 day)` is an
    active succession effective strictly **before** `ex_date`: a split dated
    the switch itself (`ex_date == effective_date`) is the predecessor's own
    in-window action, which the sweep must apply before the migration
    (T4-R1, T4-R3).
    """
    return await successor_of(session, instrument_id, on=ex_date - timedelta(days=1)) is not None


async def apply_due_corporate_actions(
    session: AsyncSession,
    clock: Clock,
    *,
    redis: Redis,
    successions_live: bool = False,
    hold_back: Mapping[int, HoldBack] | None = None,
    refusals: list[LateApplicationRefused] | None = None,
) -> int:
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
    that arm, for Ruling 19's archived split and for why model portfolios
    are admitted (ISIN-successions S-G). A `price_factor` on an instrument
    nobody holds and has no pending limit order on, or a dividend every
    holder has sold to zero, are
    both ordinary and both show up here as a cheap, empty candidate list --
    not a bug.

    The third stage applies **only when `ex_date < today`**, which is the
    retry path (`ex_date == today` is every ordinary 08:45 run and is
    untouched by it): `_opened_after_the_ex_date` drops any candidate whose
    entire current position was bought at or after the ex-date. Without it a
    retry *widens* the candidate set -- a portfolio that opened a position in
    the window between the ex-date and this sweep would be scaled, or
    credited, for shares it never owned when the action was declared. Its own
    docstring carries the reproduction and the two directions the predicate
    is deliberately conservative in; the partial position it does not
    exclude is dated by the applier (T12-R4).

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

    **With `successions_live`, an action on a successor waits for the
    holders still on its predecessor** (ISIN-successions Task 4, S-F; narrowed
    in the fix round, M-2). Those portfolios are skipped and the action is
    left unstamped; every other holder of the successor gets it now. Stamped
    before they migrate, it would never be offered to them: they are
    economically the same holders. The 08:45 job therefore runs this sweep,
    then the migrations, then this sweep again. Off (the default, and
    `successions_live` is off until the milestone's last step), nothing waits.

    **An action on a listing its holders have migrated off follows them**
    (fix round I-1): `sweep_reach.followers`, applied by
    `apply_through_migration` to the holding now on the successor. It is
    stamped only once every follower that held it at the ex-date has it.

    **An action linked to a superseded listing but dated after its switch is
    skipped and left unstamped** (fix wave W-R3, `_misfiled_after_switch`):
    it belongs to the successor, and stamped here it would reach nobody.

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
    archived portfolio under a dividend, a portfolio with
    neither a holding nor -- for a factor-bearing action -- a pending limit
    order, a portfolio whose whole position post-dates a late action's
    ex-date), zero again for a pair an earlier run already recorded, and zero
    for a pair that was never offered to the gate at all -- this counts this
    call's own newly-claimed work, not the table's total row count and not
    the number of candidates merely visited. **One for a portfolio that held
    nothing and only had its pending limit order cancelled**: that pair is
    real §3.4 work and a real gate row, which is why F1's order arm moves this
    count as well as the orders.

    **`hold_back` (M3e Task 6, T6-R21): a portfolio whose own books are
    behind is held back from an action going ex after its first unbooked
    session**, the way `waiting` holds back a predecessor's holders: skipped,
    and the action left unstamped so a later sweep re-offers it. The 08:45
    job passes each Arena model portfolio's first calendar session the
    nightly runner has not booked. Applied now, the action would scale or
    credit a holding still missing that session's fills, and the runner could
    then never book it honestly. Held back, the runner books the late session
    first, and the next sweep applies the action through the ordinary late
    path (the ex-date fence dates those fills, stamped at their session's
    open, as held at the ex-date). Every other portfolio is applied as usual.

    **Only a portfolio the action can reach is held back (T11-R1, the
    whole-branch review's F1).** `HoldBack.reaches`: the action's succession
    chain must meet what the portfolio holds or its outstanding signals will
    trade. Held back on every action instead, one model portfolio behind kept
    every factor action going ex unstamped, and each re-offer then visited
    every user who had placed a limit order since -- which, before T11-R2's
    fence, cancelled it.

    **A late application the record cannot date is refused, not guessed
    (T12-R4).** `apply_to_portfolio` scales only what a holding held at the
    ex-date; where its fills since then cannot say what that was, it raises
    `LateApplicationRefused`. The pair is rolled back, the action stays
    unstamped (re-offered daily, refused again until a person applies it),
    and the refusal is appended to `refusals` when the caller passes a list
    -- the 08:45 job reports their count as ` refused=N`.

    **And every later action on the same chain is refused for that portfolio
    too (T12-R9).** The refused action leaves the holding in its pre-action
    share base, so a later dividend would be credited, or a later split
    scaled, on a quantity in the wrong base. `blocked` holds this call's
    refusals by chain; since `due` is ex-date ordered and the refused action
    stays unstamped, each sweep re-refuses it first and the block re-forms,
    until a person records the first pair. An action ordered *before* the
    refused one (an earlier ex-date, or a dividend sharing its ex-date) is
    not affected: it precedes the missing factor in share-base terms.
    """
    today = clock.now().astimezone(IST).date()
    behind = dict(hold_back or {})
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
    awaiting = await successors_awaiting_migration(session, today=today) if successions_live else {}
    claimed = 0
    # T12-R9 (I-1): portfolio -> (chain, refused action id) for every refusal
    # this call has made. A refused action leaves the holding in its
    # pre-action share base, so every later action on the same chain would
    # meet a quantity it cannot read; each is refused in turn. `due` is in
    # ex-date order and a refused action stays unstamped, so every sweep
    # re-refuses it before reaching the later ones -- the block re-forms on
    # every morning's run until a person records the first pair.
    blocked: dict[int, list[tuple[frozenset[int], int]]] = {}
    for action_id, instrument_id, price_factor, ex_date in due:
        assert instrument_id is not None  # `due` filters IS NOT NULL
        chain: frozenset[int] | None = None
        if await _misfiled_after_switch(session, instrument_id=instrument_id, ex_date=ex_date):
            # Fix wave W-R3: never stamped here. Pass 2 moves it to the
            # listing its holders hold, and the next sweep applies it there.
            log.warning(
                "apply_due_corporate_actions: action %s (ex_date %s) is linked to superseded "
                "listing %s but dated after its switch; leaving it unstamped until pass 2 "
                "re-links it to the listing its holders hold",
                action_id,
                ex_date,
                instrument_id,
            )
            continue
        waiting = awaiting.get(instrument_id, set())
        reach = await sweep_reach(
            session,
            instrument_id=instrument_id,
            ex_date=ex_date,
            price_factor=price_factor,
            today=today,
        )
        if reach.migrated:
            log.info(
                "apply_due_corporate_actions: action %s (ex_date %s) skips portfolios %s, "
                "whose migration across this switch already accounted for it",
                action_id,
                ex_date,
                list(reach.migrated),
            )
        if reach.latecomers:
            log.info(
                "apply_due_corporate_actions: action %s (ex_date %s, applied late) skips "
                "portfolios %s, which hold nothing they owned at the ex-date",
                action_id,
                ex_date,
                list(reach.latecomers),
            )
        completed = True
        if waiting:
            # Fix round M-2: only the portfolios still holding the
            # predecessor wait; every other holder of the successor gets the
            # action now. The action stays unstamped, so the next sweep after
            # the migration offers it to the waiting ones (the gate declines
            # everyone already done).
            log.info(
                "apply_due_corporate_actions: action %s on successor %s waits for portfolios "
                "%s, which still hold its predecessor; the others proceed",
                action_id,
                instrument_id,
                sorted(waiting),
            )
            completed = False
        held: set[int] = set()
        if behind:
            # No cheaper pre-test on the dates: it would shadow `reaches`'
            # own (T11-R1), and this runs only with the Arena flag on.
            chain = frozenset(
                link.instrument_id for link in await chain_members(session, instrument_id)
            )
            held = {p for p, back in behind.items() if back.reaches(ex_date, chain)}
        if held:
            log.info(
                "apply_due_corporate_actions: action %s (ex_date %s) holds back model "
                "portfolios %s, whose books are behind its ex-date; left unstamped",
                action_id,
                ex_date,
                sorted(held),
            )
            completed = False
        skip = waiting | held
        candidates = [(p, False) for p in reach.visited if p not in skip] + [
            (p, True) for p in reach.followers if p not in skip
        ]
        for portfolio_id, follows in candidates:
            action = await session.get(CorporateAction, action_id)
            # Nothing in this codebase deletes a `corporate_actions` row, and
            # this is the same transaction that selected it moments ago --
            # asserted rather than silently skipped, matching this module's
            # own `assert instrument is not None` a few functions up.
            assert action is not None
            if portfolio_id in blocked and chain is None:
                chain = frozenset(
                    link.instrument_id for link in await chain_members(session, instrument_id)
                )
            # An `OTHER` row (no factor, no dividend) changes nothing on any
            # holding, so it has no share base to be wrong in: it passes the
            # block and is stamped as the no-op it is (T12-R17).
            no_op = action.price_factor is None and action.dividend_amount is None
            earlier = next(
                (
                    refused_id
                    for refused_chain, refused_id in blocked.get(portfolio_id, ())
                    if chain is not None and not refused_chain.isdisjoint(chain) and not no_op
                ),
                None,
            )
            try:
                if earlier is not None:
                    raise LateApplicationRefused(
                        action_id=action_id,
                        portfolio_id=portfolio_id,
                        reason=f"an earlier action on this holding (corporate action {earlier}) "
                        "is refused and unapplied, so the holding is not in this action's "
                        "share base",
                        blocked_by=earlier,
                    )
                application = await (apply_through_migration if follows else apply_to_portfolio)(
                    session, clock, action=action, portfolio_id=portfolio_id, redis=redis
                )
            except LateApplicationRefused as refusal:
                # T12-R4: not a fault to retry into success -- the record
                # cannot date this holding, and tomorrow it still will not.
                # Rolled back (the claim with it), left unstamped, named, and
                # the portfolio blocked on this chain for the rest of the call.
                await session.rollback()
                log.warning(
                    "apply_due_corporate_actions: refused a late application, which a person "
                    "must apply by hand: %s",
                    refusal.message,
                )
                if refusals is not None:
                    refusals.append(refusal)
                if chain is None:
                    chain = frozenset(
                        link.instrument_id for link in await chain_members(session, instrument_id)
                    )
                blocked.setdefault(portfolio_id, []).append((chain, action_id))
                completed = False
                continue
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


# --- Successions: a holding follows its listing to the next ISIN -----------
#
# ISIN-successions Task 4 (S-E, S-F, S-G). NSE usually issues a new ISIN when a
# face-value split takes effect, and `instruments` is keyed by ISIN, so the
# company continues under a second instrument id (`instrument_successions`,
# alembic `0022`). The predecessor never prints again: a holding left on it is
# frozen at its last close forever, which §4.5 reserves for a real suspension
# or delisting. So every portfolio's open holding on the predecessor moves to
# the successor, once, recorded in `instrument_succession_applications`.
#
# What moves and what stays:
#
# * an open holding (`qty > 0`) moves **in place** when the portfolio has no
#   row on the successor -- its id, `opened_at`, `realised_pnl` and exit plan
#   survive -- or is **merged** into the successor's row when it has one;
# * a closed holding (`qty = 0`), orders, fills, ledger and snapshots stay on
#   the predecessor: they are the record of what happened to that ISIN;
# * every pending order on the predecessor is cancelled
#   (`CancelReason.CORPORATE_ACTION`, reservation released, `order_update`
#   published) -- the trader re-places on the current listing;
# * watchlist entries move (per user, not per portfolio).
#
# Every portfolio kind and status migrates: a model book is an ordinary book
# (S-G), and an archived holding left behind is wrong forever (Ruling 19's
# reasoning, S-E).

_MOVED = "moved"
_MERGED = "merged"
_ORDERS_ONLY = "orders_only"
# `cash_ledger.ref_type` for a cash-in-lieu credit; `ref_id` is the
# predecessor's instrument id, the succession's primary key.
_SUCCESSION_REF = "succession"


@dataclass(frozen=True)
class _Lieu:
    whole: Decimal
    fraction: Decimal
    price: Decimal
    price_basis: str
    amount: Decimal


async def _cash_in_lieu(
    session: AsyncSession, *, plan: "SwitchPlan", carried: AdjustedPosition, active: bool
) -> _Lieu | None:
    """A consolidation's fractional share, floored off and priced for cash (fix round M-1).

    **Indian market practice for a fractional entitlement**: the company
    consolidates the fractions, sells them in the market and pays each holder
    the proceeds pro rata. So a migration whose factors include one above 1
    (a consolidation: CCAVENUE's 10:1 is the one real case) keeps the whole
    shares and pays the fraction in cash, `LedgerType.CASH_IN_LIEU`.

    **Price basis: the successor's first close** (its bar on
    `effective_date`), the market's own first price for the new shares and
    the nearest the engine has to what the fractions were sold at. The
    carried cost was rejected: it would make the payment P&L-neutral by
    construction and pay what the holder paid, not what the market gave.
    With no bar on that day (a reviewed gap, RULING 3), the carried cost is
    used and named in `price_basis`.

    Only for an active portfolio: an archived book is read-only (§4.5, Ruling
    19) and keeps the fraction. A factor below 1 never comes here: its
    8-place residue (1/3 stored to ten places) is a representation artefact,
    not an entitlement, and stays as M2e left it.
    """
    if not active or not any(f > 1 for f in plan.factors):
        return None
    whole = carried.qty.to_integral_value(rounding=ROUND_FLOOR)
    fraction = carried.qty - whole
    if fraction == 0:
        return None
    close = await session.scalar(
        select(CandleDaily.close).where(
            CandleDaily.instrument_id == plan.successor_id,
            CandleDaily.trade_date == plan.effective_date,
        )
    )
    price, basis = (
        (close, "successor_first_close")
        if close is not None
        else (carried.avg_cost, "carried_cost")
    )
    return _Lieu(
        whole=whole,
        fraction=fraction,
        price=price,
        price_basis=basis,
        amount=_quantize(fraction * price, _PAISE),
    )


# Where a migration's factor came from (S-B, S-F). One source is named per switch.
_FROM_SUCCESSOR_ACTIONS = "successor_actions"
_FROM_PREDECESSOR_ACTIONS = "predecessor_actions"
_FROM_REVIEWED = "reviewed"
_FROM_NOTHING = "none"


@dataclass(frozen=True)
class SwitchPlan:
    """What one succession does to every portfolio it reaches. The same for all of them.

    **Each event at the switch is applied once** (S-F). The window is
    `(predecessor_last_session, effective_date]`, the window the scan's
    coverage and `_stale_factors` use, and inside it one action counts per
    (kind, factor, ex-date) across the two listings (`_not_filed_twice`,
    fix wave W-R4): the same split filed under both ISINs is one split. In
    order:

    1. factor-bearing actions linked to the **successor** inside the window,
       less any the predecessor's side also carries: the migration applies
       them, in `(ex_date, id)` order, because the sweep never offered them
       to a holder still on the predecessor
       (`factor_source = "successor_actions"`), and
       `_switch_owned_by_migration` keeps the sweep from applying them again.
       Any predecessor-side action in the window was already applied by the
       sweep, so a same-day split on one side and bonus on the other are
       each applied once, by different paths;
    2. else actions linked to the **predecessor** inside the window: the
       08:45 sweep has already applied them to the predecessor holding (the
       migration waits for it, see `blocked`), so the migration applies
       nothing (`"predecessor_actions"`);
    3. else the succession's reviewed `price_factor`, which S-B stores only
       when no action covers the switch (`"reviewed"`);
    4. else nothing: a continuous switch (`"none"`).

    A reviewed factor is never applied beside a linked action, even one
    stored a moment before `store` clears the factor (RULING 1's window).

    `blocked` is why the migration waits, or None: an action linked to the
    predecessor that is due and not yet swept. Migrating first would carry the
    holding away from an action that was owed to it (S-F's step 1 before step
    2); the next sweep applies it and the next migration run proceeds.
    """

    predecessor_id: int
    successor_id: int
    effective_date: date
    predecessor_last_session: date | None
    factors: tuple[Decimal, ...]
    factor_source: str
    action_ids: tuple[int, ...]
    blocked: str | None


@dataclass(frozen=True)
class _WindowAction:
    id: int
    kind: str
    ex_date: date
    factor: Decimal

    @property
    def key(self) -> tuple[str, Decimal, date]:
        """One corporate event: the same split filed under both ISINs shares this (W-R4)."""
        return (self.kind, self.factor, self.ex_date)


async def _window_actions(
    session: AsyncSession, *, instrument_id: int, after: date | None, through: date
) -> list[_WindowAction]:
    """Factor-bearing actions linked to `instrument_id` with `after < ex_date <= through`."""
    statement = select(
        CorporateAction.id,
        CorporateAction.kind,
        CorporateAction.ex_date,
        CorporateAction.price_factor,
    ).where(
        CorporateAction.instrument_id == instrument_id,
        CorporateAction.price_factor.is_not(None),
        CorporateAction.ex_date <= through,
    )
    if after is not None:
        statement = statement.where(CorporateAction.ex_date > after)
    rows = await session.execute(
        statement.order_by(CorporateAction.ex_date.asc(), CorporateAction.id.asc())
    )
    return [
        _WindowAction(action_id, kind, ex_date, factor)
        for action_id, kind, ex_date, factor in rows.tuples()
        if factor is not None
    ]


def _not_filed_twice(
    on_successor: Sequence[_WindowAction], on_predecessor: Sequence[_WindowAction]
) -> list[_WindowAction]:
    """The successor's in-window actions, less any the predecessor's side already carries.

    **Fix wave W-R4 (the whole-branch review's I-2).** One split can be filed
    under both ISINs. Both copies fall in the switch window, the 08:45 sweep
    applies the predecessor's copy to the holding still there, and the
    successor's copy has no holder yet, so it is stamped. Taking the
    successor's copy at the migration as well scaled the switch twice
    (2,500 @ 50.0260 for 500 @ 250.1300). So the window counts one action
    per (kind, factor, ex-date) across the chain: a successor copy whose key
    the predecessor's side carries is dropped, and so is a second successor
    copy of one key. A same-day split *and* bonus differ in kind and both
    stay, as do two different factors on one day.
    """
    seen = {action.key for action in on_predecessor}
    kept: list[_WindowAction] = []
    for action in on_successor:
        if action.key in seen:
            continue
        seen.add(action.key)
        kept.append(action)
    return kept


async def plan_switch(
    session: AsyncSession, switch: ActiveSuccession, *, today: date
) -> SwitchPlan:
    """The factor and the wait for one succession. Read-only; see `SwitchPlan`."""
    last = await last_session(session, switch.predecessor_id)
    on_predecessor = await _window_actions(
        session, instrument_id=switch.predecessor_id, after=last, through=switch.effective_date
    )
    on_successor = _not_filed_twice(
        await _window_actions(
            session, instrument_id=switch.successor_id, after=last, through=switch.effective_date
        ),
        on_predecessor,
    )
    unswept = await session.scalar(
        select(CorporateAction.id)
        .where(
            CorporateAction.instrument_id == switch.predecessor_id,
            CorporateAction.ex_date <= today,
            CorporateAction.applied_at.is_(None),
        )
        .order_by(CorporateAction.id)
        .limit(1)
    )
    blocked = (
        None
        if unswept is None
        else f"corporate action {unswept} on the predecessor is due and not yet swept"
    )
    if on_successor:
        factors = tuple(action.factor for action in on_successor)
        source, ids = _FROM_SUCCESSOR_ACTIONS, tuple(action.id for action in on_successor)
    elif on_predecessor:
        factors, source = (), _FROM_PREDECESSOR_ACTIONS
        ids = tuple(action.id for action in on_predecessor)
    elif switch.price_factor is not None:
        factors, source, ids = (switch.price_factor,), _FROM_REVIEWED, ()
    else:
        factors, source, ids = (), _FROM_NOTHING, ()
    return SwitchPlan(
        predecessor_id=switch.predecessor_id,
        successor_id=switch.successor_id,
        effective_date=switch.effective_date,
        predecessor_last_session=last,
        factors=factors,
        factor_source=source,
        action_ids=ids,
        blocked=blocked,
    )


def _carried(
    *,
    qty: Decimal,
    avg_cost: Decimal,
    factors: Sequence[Decimal],
    stop_loss: Decimal | None = None,
    target: Decimal | None = None,
) -> AdjustedPosition:
    """The predecessor position in successor shares: `adjust()` once per factor, in order.

    One factor after another, each rounded to its column, exactly as the sweep
    would have applied the same actions one at a time -- not one product,
    whose rounding would differ from the per-action path in the 8th place.
    """
    carried = AdjustedPosition(qty=qty, avg_cost=avg_cost, stop_loss=stop_loss, target=target)
    for factor in factors:
        carried = adjust(
            qty=carried.qty,
            avg_cost=carried.avg_cost,
            factor=factor,
            stop_loss=carried.stop_loss,
            target=carried.target,
        )
    return carried


def merged_avg_cost(
    *, successor_qty: Decimal, successor_avg: Decimal, carried_qty: Decimal, carried_avg: Decimal
) -> Decimal:
    """The weighted average cost of two positions, at `avg_cost`'s `(14,4)`, `ROUND_HALF_UP`.

    The same shape `fills.py` uses for a buy into an existing holding:
    total cost over total quantity, rounded once.
    """
    total = successor_qty + carried_qty
    cost = successor_qty * successor_avg + carried_qty * carried_avg
    return _quantize(cost / total, _MONEY_SCALE)


@dataclass(frozen=True)
class Migration:
    """What one succession did to one portfolio. `attempted=False`: the portfolio is gone."""

    portfolio_id: int
    mode: str | None = None
    holding_id: int | None = None
    cancelled_order_ids: tuple[int, ...] = ()
    plan_on_successor: bool = False
    already_applied: bool = False
    attempted: bool = True


def _money(value: Decimal | None) -> str | None:
    return None if value is None else str(value)


async def _record_succession(
    session: AsyncSession,
    clock: Clock,
    *,
    predecessor_id: int,
    portfolio_id: int,
    detail: dict[str, object],
) -> _Claim:
    """Claim this (succession, portfolio) pair: `_record_application`'s gate, for `0022`'s table.

    The same three properties, for the same reasons: the row survives the
    commit `cancel_order` forces, the primary key makes a second claim
    impossible, and `ON CONFLICT DO NOTHING` plus the `rowcount == 1` branch
    makes it a clean no-op rather than a fatal error.
    """
    now = clock.now()
    result = cast(
        "CursorResult[Any]",
        await session.execute(
            insert(InstrumentSuccessionApplication)
            .values(
                predecessor_id=predecessor_id,
                portfolio_id=portfolio_id,
                applied_at=now,
                detail=detail,
            )
            .on_conflict_do_nothing(index_elements=["predecessor_id", "portfolio_id"])
        ),
    )
    if result.rowcount == 1:
        return _Claim(first=True, applied_at=now)
    existing = await session.scalar(
        select(InstrumentSuccessionApplication.applied_at).where(
            InstrumentSuccessionApplication.predecessor_id == predecessor_id,
            InstrumentSuccessionApplication.portfolio_id == portfolio_id,
        )
    )
    if existing is None:  # pragma: no cover - requires a CASCADE mid-statement
        raise RuntimeError(
            "instrument_succession_applications: the primary key refused an insert but no "
            f"conflicting row is visible (predecessor={predecessor_id}, portfolio={portfolio_id})"
        )
    return _Claim(first=False, applied_at=existing)


async def _cancel_pending_orders_on(
    session: AsyncSession,
    clock: Clock,
    *,
    portfolio_id: int,
    instrument_id: int,
    applied_at: datetime,
    redis: Redis,
) -> tuple[int, ...]:
    """Cancel **every** pending order on a superseded listing: limit and market, buy and sell.

    Unlike a split's cancellation (`_cancel_pending_limit_orders`, limit
    orders only), nothing pending on a predecessor can ever fill well: the
    listing prints no further price, so a queued market order would sit on
    its reservation until it expired (a GTC order for 30 days), and a limit
    order names a price for a share whose count may have changed.
    Cancellation, not migration to the successor, is ruled in T4-R2.
    Fenced on the application's own time and run last, for the reasons
    `_cancel_pending_limit_orders` gives: `cancel_order` commits.
    """
    pending = list(
        await session.scalars(
            select(Order)
            .where(
                Order.portfolio_id == portfolio_id,
                Order.instrument_id == instrument_id,
                Order.status == OrderStatus.PENDING,
                Order.placed_at <= applied_at,
            )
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
            continue
        cancelled.append(order.id)
    return tuple(cancelled)


async def migrate_portfolio(
    session: AsyncSession,
    clock: Clock,
    *,
    plan: SwitchPlan,
    portfolio_id: int,
    redis: Redis,
) -> Migration:
    """Move one portfolio off a superseded listing. S-E's table, for one portfolio.

    **Lock order: portfolio, then both holdings rows in ascending id, then
    their exit plans, then orders** -- the global chain, entered at its head.
    Holdings are read `FOR UPDATE` with `populate_existing` for the reason
    `apply_to_portfolio` gives: a stale identity-map row would migrate a
    quantity a concurrent fill has already changed.

    **The gate comes before any write and decides every holding write**
    (`_record_succession`). The order cancellation sits outside it and is
    fenced on the recorded time, as a split's does, so a re-run can finish a
    cancellation set the forced commit left half-done and can never re-move a
    holding.

    **In place** (no successor row): `instrument_id` is rewritten on the
    same row, so its id, `opened_at`, `realised_pnl` and exit plan survive.
    **Merge** (the portfolio also has a successor row, open or closed): qty
    summed, `avg_cost` weighted (`merged_avg_cost`), realised P&L moved onto
    the successor row and **zeroed on the predecessor's** (a snapshot sums
    every row's realised P&L, so leaving it would count it twice; T4-R4), the
    earlier `opened_at`. The successor's exit plan wins; with none, the
    predecessor's plan is re-pointed to the successor row; a losing plan is
    deleted and its figures recorded in `detail`. The predecessor row is left
    at `qty = 0` and `avg_cost = 0`, as `fills.py` leaves a closed position.

    The plan's stop and target are scaled by the same factors and aligned to
    the **successor's** tick (`_aligned_plan_figures`), only when a factor
    applied: an unscaled plan is already on a tick. `exit_date` never changes.

    No cash moves and no fill is booked: a migration is not a trade, so the
    DP charge, the ledger and invariant 3 are untouched. Commits only through
    `cancel_order`; the caller commits per portfolio.
    """
    status = await session.scalar(
        select(Portfolio.status).where(Portfolio.id == portfolio_id).with_for_update()
    )
    if status is None:
        return Migration(portfolio_id=portfolio_id, attempted=False)
    now = clock.now()
    rows = list(
        await session.scalars(
            select(Holding)
            .where(
                Holding.portfolio_id == portfolio_id,
                Holding.instrument_id.in_([plan.predecessor_id, plan.successor_id]),
            )
            .order_by(Holding.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    )
    predecessor = next((h for h in rows if h.instrument_id == plan.predecessor_id), None)
    successor = next((h for h in rows if h.instrument_id == plan.successor_id), None)
    moving = predecessor is not None and predecessor.qty > 0

    plans: dict[int, ExitPlan] = {}
    if moving:
        plans = {
            p.holding_id: p
            for p in await session.scalars(
                select(ExitPlan)
                .where(ExitPlan.holding_id.in_([h.id for h in rows]))
                .order_by(ExitPlan.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        }

    detail: dict[str, object] = {
        "successor_id": plan.successor_id,
        "effective_date": plan.effective_date.isoformat(),
        "predecessor_last_session": (
            None
            if plan.predecessor_last_session is None
            else plan.predecessor_last_session.isoformat()
        ),
        "factor_source": plan.factor_source,
        "factors": [str(f) for f in plan.factors],
        "action_ids": list(plan.action_ids),
        "mode": _ORDERS_ONLY,
    }
    carried: AdjustedPosition | None = None
    predecessor_plan: ExitPlan | None = None
    successor_plan: ExitPlan | None = None
    if moving:
        assert predecessor is not None
        predecessor_plan = plans.get(predecessor.id)
        successor_plan = plans.get(successor.id) if successor is not None else None
        carried = _carried(
            qty=predecessor.qty,
            avg_cost=predecessor.avg_cost,
            factors=plan.factors,
            stop_loss=None if predecessor_plan is None else predecessor_plan.stop_loss,
            target=None if predecessor_plan is None else predecessor_plan.target,
        )
        lieu = await _cash_in_lieu(
            session, plan=plan, carried=carried, active=status == PortfolioStatus.ACTIVE
        )
        if lieu is not None:
            carried = replace(carried, qty=lieu.whole)
            detail["cash_in_lieu"] = {
                "fraction": str(lieu.fraction),
                "price": str(lieu.price),
                "price_basis": lieu.price_basis,
                "amount": str(lieu.amount),
            }
        detail.update(
            mode=_MOVED if successor is None else _MERGED,
            holding_id=predecessor.id if successor is None else successor.id,
            predecessor_holding_id=predecessor.id,
            before={
                "qty": str(predecessor.qty),
                "avg_cost": str(predecessor.avg_cost),
                "realised_pnl": str(predecessor.realised_pnl),
            },
            successor_before=(
                None
                if successor is None
                else {
                    "qty": str(successor.qty),
                    "avg_cost": str(successor.avg_cost),
                    "realised_pnl": str(successor.realised_pnl),
                }
            ),
            carried={"qty": str(carried.qty), "avg_cost": str(carried.avg_cost)},
            deleted_plan=(
                None
                if successor_plan is None or predecessor_plan is None
                else {
                    "stop_loss": _money(predecessor_plan.stop_loss),
                    "target": _money(predecessor_plan.target),
                    "exit_date": (
                        None
                        if predecessor_plan.exit_date is None
                        else predecessor_plan.exit_date.isoformat()
                    ),
                }
            ),
        )

    claim = await _record_succession(
        session,
        clock,
        predecessor_id=plan.predecessor_id,
        portfolio_id=portfolio_id,
        detail=detail,
    )

    mode: str | None = None
    holding_id: int | None = None
    plan_on_successor = False
    if claim.first and moving:
        assert predecessor is not None and carried is not None
        if successor is None:
            predecessor.instrument_id = plan.successor_id
            predecessor.qty = carried.qty
            predecessor.avg_cost = carried.avg_cost
            predecessor.updated_at = now
            target_holding, moved_plan = predecessor, predecessor_plan
            mode = _MOVED
        else:
            successor.avg_cost = merged_avg_cost(
                successor_qty=successor.qty,
                successor_avg=successor.avg_cost,
                carried_qty=carried.qty,
                carried_avg=carried.avg_cost,
            )
            successor.qty = successor.qty + carried.qty
            successor.realised_pnl = successor.realised_pnl + predecessor.realised_pnl
            successor.opened_at = min(successor.opened_at, predecessor.opened_at)
            successor.updated_at = now
            predecessor.qty = Decimal("0")
            predecessor.avg_cost = Decimal("0.0000")
            predecessor.realised_pnl = Decimal("0.00")
            predecessor.updated_at = now
            target_holding = successor
            if successor_plan is None and predecessor_plan is not None:
                predecessor_plan.holding_id = successor.id
                moved_plan = predecessor_plan
            else:
                if predecessor_plan is not None:
                    await session.delete(predecessor_plan)
                moved_plan = None
            mode = _MERGED
        if lieu is not None:
            # The fraction is sold for cash at `lieu.price`; its gain or loss
            # against the carried cost is realised, like any sale's.
            target_holding.realised_pnl = _quantize(
                target_holding.realised_pnl + (lieu.price - carried.avg_cost) * lieu.fraction,
                _PAISE,
            )
            if lieu.amount > 0:
                await ledger.append(
                    session,
                    portfolio_id=portfolio_id,
                    amount=lieu.amount,
                    kind=LedgerType.CASH_IN_LIEU,
                    clock=clock,
                    ref_type=_SUCCESSION_REF,
                    ref_id=plan.predecessor_id,
                )
            if target_holding.qty == 0:
                # Everything held was the fraction: the position is closed,
                # as `fills.py` closes one, and a closed position has no plan.
                target_holding.avg_cost = Decimal("0.0000")
                if moved_plan is not None:
                    await session.delete(moved_plan)
                    moved_plan = None
        if moved_plan is not None:
            if plan.factors:
                instrument = await session.get(Instrument, plan.successor_id)
                assert instrument is not None  # ON DELETE RESTRICT on holdings.instrument_id
                moved_plan.stop_loss, moved_plan.target = _aligned_plan_figures(
                    carried, tick=instrument.tick_size_rupees
                )
            moved_plan.updated_at = now
        holding_id = target_holding.id
        plan_on_successor = moved_plan is not None or successor_plan is not None
        await session.flush()
    elif claim.first:
        mode = _ORDERS_ONLY

    cancelled = await _cancel_pending_orders_on(
        session,
        clock,
        portfolio_id=portfolio_id,
        instrument_id=plan.predecessor_id,
        applied_at=claim.applied_at,
        redis=redis,
    )
    return Migration(
        portfolio_id=portfolio_id,
        mode=mode,
        holding_id=holding_id,
        cancelled_order_ids=cancelled,
        plan_on_successor=plan_on_successor,
        already_applied=not claim.first,
    )


async def _follow_forward(
    session: AsyncSession, *, detail: dict[str, Any], portfolio_id: int
) -> tuple[int, tuple[Decimal, ...]]:
    """The holding a migration's shares live in now, and the factors of any later migration.

    A holding that migrated A -> B can migrate again B -> C: in place (same
    row) or merged (the C row). Followed one recorded migration at a time.
    """
    holding_id = int(detail["holding_id"])
    current = int(detail["successor_id"])
    later: tuple[Decimal, ...] = ()
    seen = {current}
    while True:
        link = await succession_out_of(session, current)
        if link is None:
            return holding_id, later
        nxt: dict[str, Any] | None = await session.scalar(
            select(InstrumentSuccessionApplication.detail).where(
                InstrumentSuccessionApplication.predecessor_id == current,
                InstrumentSuccessionApplication.portfolio_id == portfolio_id,
            )
        )
        if nxt is None or nxt.get("mode") not in (_MOVED, _MERGED):
            return holding_id, later
        holding_id = int(nxt["holding_id"])
        later += tuple(Decimal(str(f)) for f in nxt.get("factors") or [])
        current = link.successor_id
        if current in seen:  # pragma: no cover - the table's constraints forbid a cycle
            raise RuntimeError(f"instrument_successions has a cycle through {current}")
        seen.add(current)


async def _carried_at_ex_date(
    session: AsyncSession,
    *,
    predecessor_id: int,
    portfolio_id: int,
    carried_off: Decimal,
    ex_date: date,
    migrated_at: datetime,
) -> Decimal:
    """The carried-off quantity in the units held at `ex_date` (fix wave W-R5).

    **The whole-branch review's I-3.** `detail.before.qty` is the predecessor
    quantity at the migration, *after* every split or bonus the sweep applied
    to it there. A dividend dated before such a split, linked only after the
    migration, was credited on the post-split count: ₹5,000 for 100 shares
    held at the ex-date, split 1:5 at the switch, ₹10 a share, against the
    ₹1,000 owed. So the carried quantity is taken back through each
    factor-bearing action on the predecessor that this portfolio was applied
    **at or before its migration** and that went ex **on or after**
    `ex_date` (on the same day too, because the sweep applies a dividend
    before a split or bonus sharing its ex-date: it was declared on the
    pre-split count), latest first, multiplying by the factor `adjust()` divided by, quantized
    to `holdings.qty`'s 8 places, `ROUND_HALF_UP`. A factor stored to ten
    places (1/3) can leave a 1e-8 share residue, which the ledger's paise
    rounding absorbs. An application after the migration is a follower's
    (`apply_through_migration`), which never touched `before.qty`.

    *Not reached:* a follower split or bonus dated before `ex_date` that is
    applied in the same sweep. `before.qty` lacks its shares, so the dividend
    is credited on fewer shares than were held; T4-R14's current-quantity
    limitation, unchanged.
    """
    factors = (
        await session.scalars(
            select(CorporateAction.price_factor)
            .join(
                CorporateActionApplication,
                CorporateActionApplication.corporate_action_id == CorporateAction.id,
            )
            .where(
                CorporateActionApplication.portfolio_id == portfolio_id,
                CorporateActionApplication.applied_at <= migrated_at,
                CorporateAction.instrument_id == predecessor_id,
                CorporateAction.price_factor.is_not(None),
                CorporateAction.ex_date >= ex_date,
            )
            .order_by(CorporateAction.ex_date.desc(), CorporateAction.id.desc())
        )
    ).all()
    qty = carried_off
    for factor in factors:
        assert factor is not None  # the WHERE clause
        qty = _quantize(qty * factor, _QTY_SCALE)
    return qty


async def apply_through_migration(
    session: AsyncSession,
    clock: Clock,
    *,
    action: CorporateAction,
    portfolio_id: int,
    redis: Redis,
) -> Application:
    """Apply an action filed on a listing this portfolio has migrated off (fix round I-1).

    The sweep selects the pair (`sweep_reach.followers`), having already
    excluded a portfolio that bought everything it carried off after the
    ex-date. The same once-only gate as `apply_to_portfolio`
    (`corporate_action_applications`, one row per action and portfolio).

    * **A dividend** is credited on the predecessor quantity the portfolio
      carried off (`detail.before.qty`), taken back through any split or
      bonus the sweep applied to it on the old listing after the dividend's
      ex-date (`_carried_at_ex_date`, fix wave W-R5): the quantity it held on
      the old listing at the migration, in the units of the ex-date, which
      is what the sweep would have met had the action been swept on time.
      **That is not always the
      quantity held at the ex-date.** The old listing trades until its last
      session, and the fence excludes only a pair whose *whole* carried
      quantity was bought since the ex-date. So a holder who sold part
      between the ex-date and the switch is credited on what it carried off
      (held 100, sold 40: ₹420 of the ₹700 owed), and one who added is
      credited on the larger quantity -- M2e's current-quantity limitation on
      the late path, in both directions (T4-R14). Selling the successor
      *since* the migration does not undo an entitlement fixed at the
      ex-date.
    * **A split or bonus** adds the shares the carried quantity would have
      gained: the carried quantity re-run through the migration's own
      factors with and without this one (`_carried`), the difference
      converted through any later migration. Those shares join the holding
      at no added cost, so `avg_cost` becomes the holding's unchanged cost
      over the new quantity -- the cost-preserving shape `adjust()` has. A
      position since closed gets them at zero cost (T4-R16).
    * **The exit plan is not moved** (T4-R16): every price the holder has
      seen since the switch was already adjusted for an action dated before
      it, so a plan set since is right as it stands, and a plan carried from
      before the ex-date has already met those prices.
    * Nothing is cancelled: no order can be pending on a superseded listing
      once its holders have migrated, and the successor's prices are already
      adjusted for this action.
    """
    if action.price_factor is None and action.dividend_amount is None:
        return Application(attempted=False)
    if action.price_factor is not None and action.dividend_amount is not None:
        raise ValueError(
            f"corporate action {action.id} carries both a price_factor and a dividend_amount, "
            "so which §3.4 row applies is undefined"
        )
    locked = await session.scalar(
        select(Portfolio.id).where(Portfolio.id == portfolio_id).with_for_update()
    )
    if locked is None:
        return Application(attempted=False)
    migration = (
        await session.execute(
            select(
                InstrumentSuccessionApplication.detail, InstrumentSuccessionApplication.applied_at
            ).where(
                InstrumentSuccessionApplication.predecessor_id == action.instrument_id,
                InstrumentSuccessionApplication.portfolio_id == portfolio_id,
            )
        )
    ).one_or_none()
    detail: dict[str, Any] | None = None if migration is None else migration[0]
    if migration is None or detail is None or detail.get("mode") not in (_MOVED, _MERGED):
        raise ValueError(
            f"portfolio {portfolio_id} has no migration off instrument {action.instrument_id} "
            f"for corporate action {action.id} to follow"
        )
    predecessor_id = action.instrument_id
    assert predecessor_id is not None  # the migration row above was found by it
    before = detail["before"]
    carried_off = Decimal(str(before["qty"]))
    claim = await _record_application(
        session, clock, corporate_action_id=action.id, portfolio_id=portfolio_id
    )
    if not claim.first:
        return Application(already_applied=True)
    since = await _since_the_ex_date(
        session, action=action, portfolio_id=portfolio_id, instrument_id=predecessor_id
    )
    if since.fills or since.lineage_traded:
        # T12-R5. The carried-off quantity includes whatever the old listing
        # traded between the ex-date and the switch, and the follower's holding
        # has since been merged, re-rounded and possibly traded on the new
        # listing, so neither the ex-date quantity's cost nor its share of the
        # realised P&L can be taken apart again. The sweep has already excluded
        # a follower whose window bought everything it carried; this is the rest.
        # After the gate, so a re-run of an applied pair is still a no-op; the
        # caller's rollback discards this claim.
        raise LateApplicationRefused(
            action_id=action.id,
            portfolio_id=portfolio_id,
            reason="it traded the old listing between the ex-date and its switch, so what "
            "it carried off is not what it held at the ex-date",
        )
    if action.dividend_amount is not None:
        return await _credit_dividend(
            session,
            clock,
            action=action,
            portfolio_id=portfolio_id,
            holding=None,
            amount_per_share=action.dividend_amount,
            qty=await _carried_at_ex_date(
                session,
                predecessor_id=predecessor_id,
                portfolio_id=portfolio_id,
                carried_off=carried_off,
                ex_date=action.ex_date,
                migrated_at=migration[1],
            ),
        )
    factor = action.price_factor
    assert factor is not None
    own = tuple(Decimal(str(f)) for f in detail.get("factors") or [])
    holding_id, later = await _follow_forward(session, detail=detail, portfolio_id=portfolio_id)
    without = _carried(qty=carried_off, avg_cost=Decimal(0), factors=own).qty
    with_action = _carried(
        qty=_quantize(carried_off / factor, _QTY_SCALE), avg_cost=Decimal(0), factors=own
    ).qty
    extra = _in_successor_shares(with_action, later) - _in_successor_shares(without, later)
    holding = (
        await session.scalars(
            select(Holding)
            .where(Holding.id == holding_id, Holding.portfolio_id == portfolio_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).one()
    qty = holding.qty + extra
    avg_cost = (
        _quantize(holding.qty * holding.avg_cost / qty, _MONEY_SCALE)
        if qty > 0
        else holding.avg_cost
    )
    holding.qty, holding.avg_cost, holding.updated_at = qty, avg_cost, clock.now()
    await session.flush()
    return Application(
        adjusted=AdjustedPosition(qty=qty, avg_cost=avg_cost, stop_loss=None, target=None)
    )


async def _due_switches(session: AsyncSession, today: date) -> list[ActiveSuccession]:
    """Active successions effective by `today`, oldest first, so a chain migrates in order."""
    return sorted(
        (s for s in await active_successions(session) if s.effective_date <= today),
        key=lambda s: (s.effective_date, s.predecessor_id),
    )


async def _migration_candidates(
    session: AsyncSession, predecessor_ids: Sequence[int]
) -> dict[int, set[int]]:
    """predecessor -> portfolios with an open holding or a pending order on it. Every kind/status.

    A closed holding (`qty = 0`) is not a candidate: it is realised history
    and stays where it is (S-E).
    """
    out: dict[int, set[int]] = {}
    for instrument_id, portfolio_id in (
        await session.execute(
            select(Holding.instrument_id, Holding.portfolio_id).where(
                Holding.instrument_id.in_(predecessor_ids), Holding.qty > 0
            )
        )
    ).tuples():
        out.setdefault(instrument_id, set()).add(portfolio_id)
    for instrument_id, portfolio_id in (
        await session.execute(
            select(Order.instrument_id, Order.portfolio_id).where(
                Order.instrument_id.in_(predecessor_ids), Order.status == OrderStatus.PENDING
            )
        )
    ).tuples():
        out.setdefault(instrument_id, set()).add(portfolio_id)
    return out


async def _unmigrated(session: AsyncSession, *, today: date) -> list[tuple[int, int, int]]:
    """(predecessor, successor, portfolio): every open holding still on an effective predecessor."""
    switches = await _due_switches(session, today)
    if not switches:
        return []
    successor_of_ = {s.predecessor_id: s.successor_id for s in switches}
    applied = set(
        (
            await session.execute(
                select(
                    InstrumentSuccessionApplication.predecessor_id,
                    InstrumentSuccessionApplication.portfolio_id,
                ).where(InstrumentSuccessionApplication.predecessor_id.in_(list(successor_of_)))
            )
        ).tuples()
    )
    return sorted(
        (instrument_id, successor_of_[instrument_id], portfolio_id)
        for instrument_id, portfolio_id in (
            await session.execute(
                select(Holding.instrument_id, Holding.portfolio_id).where(
                    Holding.instrument_id.in_(list(successor_of_)), Holding.qty > 0
                )
            )
        ).tuples()
        if (instrument_id, portfolio_id) not in applied
    )


async def successors_awaiting_migration(
    session: AsyncSession, *, today: date
) -> dict[int, set[int]]:
    """successor -> the portfolios still holding its effective predecessor, not yet migrated.

    `apply_due_corporate_actions` holds back a successor's actions for these
    portfolios only (with `successions_live`; fix round M-2 narrowed it from
    every holder), so a successor's action reaches its predecessor's holders
    too, once they arrive.
    """
    out: dict[int, set[int]] = {}
    for _, successor_id, portfolio_id in await _unmigrated(session, today=today):
        out.setdefault(successor_id, set()).add(portfolio_id)
    return out


@dataclass(frozen=True)
class SuccessionRun:
    """One `run_due_successions`: pairs claimed, and the holders still waiting after it.

    `waiting` is every (predecessor, portfolio) whose open holding is still
    on an effective predecessor once the run is over -- held back by an
    unswept action (`SwitchPlan.blocked`) or by a failed migration. The jobs
    put its size in their detail (`waiting=N`), which the status page flags
    (fix round M-2): it is the only state in which a holder is stuck on a
    listing that never prints again.
    """

    claimed: int
    waiting: tuple[tuple[int, int], ...]

    def detail(self) -> str:
        if not self.waiting:
            return f"migrated={self.claimed} waiting=0"
        predecessors = ",".join(str(p) for p in sorted({p for p, _ in self.waiting}))
        return f"migrated={self.claimed} waiting={len(self.waiting)} on={predecessors}"


async def apply_due_successions(session: AsyncSession, clock: Clock, *, redis: Redis) -> int:
    """`run_due_successions`, returning only the pairs claimed."""
    return (await run_due_successions(session, clock, redis=redis)).claimed


async def run_due_successions(
    session: AsyncSession, clock: Clock, *, redis: Redis
) -> SuccessionRun:
    """Migrate every portfolio off every superseded listing.

    S-E's sweep, on `apply_due_corporate_actions`'s shape: per-portfolio
    commit (`cancel_order` commits), per-portfolio rollback on failure so a
    failed portfolio's gate row cannot ride a sibling's commit, and the
    count of pairs claimed for the first time. Run by the 08:45 job between
    two corporate-action sweeps, and after `eod_ingest` (S-E), both behind
    `successions_live`.

    Only `active` successions effective by today are followed; a
    `needs_factor` succession is never applied (S-B). A succession whose
    predecessor still has a due, unswept action waits (`SwitchPlan.blocked`),
    but its pending orders are cancelled anyway (fix round M-2, T4-R19):
    nothing on a superseded listing can fill well, so the wait must not hold
    a reservation for up to 30 days.
    Watchlist entries move whether or not the holdings wait: a watchlist
    carries no quantity for an action to be owed against.

    After each portfolio's commit, the successor joins the watch set if a
    plan now names it, and the predecessor's entry is settled. Redis after
    Postgres, as everywhere (`exit_plans.py`).
    """
    today = clock.now().astimezone(IST).date()
    switches = await _due_switches(session, today)
    if not switches:
        return SuccessionRun(claimed=0, waiting=())
    predecessor_ids = [s.predecessor_id for s in switches]
    candidates = await _migration_candidates(session, predecessor_ids)
    watched = set(
        await session.scalars(
            select(WatchlistEntry.instrument_id)
            .where(WatchlistEntry.instrument_id.in_(predecessor_ids))
            .distinct()
        )
    )
    claimed = 0
    for switch in switches:
        portfolios = sorted(candidates.get(switch.predecessor_id, ()))
        if portfolios:
            plan = await plan_switch(session, switch, today=today)
            if plan.blocked is not None:
                log.warning(
                    "apply_due_successions: %s -> %s waits for %d portfolios: %s",
                    switch.predecessor_id,
                    switch.successor_id,
                    len(portfolios),
                    plan.blocked,
                )
                for portfolio_id in portfolios:
                    try:
                        await _cancel_while_waiting(
                            session,
                            clock,
                            portfolio_id=portfolio_id,
                            instrument_id=switch.predecessor_id,
                            redis=redis,
                        )
                    except (DomainError, SQLAlchemyError):
                        await session.rollback()
                        log.warning(
                            "apply_due_successions: cancelling portfolio %s's orders on %s failed",
                            portfolio_id,
                            switch.predecessor_id,
                            exc_info=True,
                        )
                        continue
                    await session.commit()
            else:
                for portfolio_id in portfolios:
                    try:
                        migration = await migrate_portfolio(
                            session, clock, plan=plan, portfolio_id=portfolio_id, redis=redis
                        )
                    except (ValueError, DomainError, SQLAlchemyError):
                        await session.rollback()
                        log.warning(
                            "apply_due_successions: migrating portfolio %s off %s failed; "
                            "a later run retries it",
                            portfolio_id,
                            switch.predecessor_id,
                            exc_info=True,
                        )
                        continue
                    await session.commit()
                    if migration.attempted and not migration.already_applied:
                        claimed += 1
                    await _settle_watch_after_migration(
                        session, redis, migration=migration, plan=plan
                    )
        if switch.predecessor_id in watched:
            await watchlist.move(
                session,
                clock,
                from_instrument_id=switch.predecessor_id,
                to_instrument_id=switch.successor_id,
            )
            await session.commit()
    waiting = tuple(
        (predecessor_id, portfolio_id)
        for predecessor_id, _, portfolio_id in await _unmigrated(session, today=today)
    )
    return SuccessionRun(claimed=claimed, waiting=waiting)


async def _cancel_while_waiting(
    session: AsyncSession, clock: Clock, *, portfolio_id: int, instrument_id: int, redis: Redis
) -> None:
    """Cancel a waiting portfolio's pending orders on a superseded listing, without the gate.

    Portfolio lock first, as everywhere; no application row, because nothing
    has migrated. Fenced at now, so an order placed after this run (which the
    refusal forbids anyway) is not touched.
    """
    locked = await session.scalar(
        select(Portfolio.id).where(Portfolio.id == portfolio_id).with_for_update()
    )
    if locked is None:
        return
    await _cancel_pending_orders_on(
        session,
        clock,
        portfolio_id=portfolio_id,
        instrument_id=instrument_id,
        applied_at=clock.now(),
        redis=redis,
    )


async def _settle_watch_after_migration(
    session: AsyncSession, redis: Redis, *, migration: Migration, plan: SwitchPlan
) -> None:
    """The watch set after a committed migration: add the successor if a plan names it now.

    Adding is never wrong to do twice; a missing entry would stop the moved
    plan's triggers until the next `refresh_watch_set`, so it is added
    first. The predecessor's entry is then recounted (`settle_watch_entry`),
    which evicts it once nothing names it. Neither failure undoes the
    committed migration, so both are logged, not raised.
    """
    if migration.plan_on_successor:
        try:
            await redis.sadd(exit_plans.WATCH_KEY, plan.successor_id)
        except RedisError:
            log.warning(
                "apply_due_successions: instrument %s could not be added to the watch set; "
                "the next refresh_watch_set will add it",
                plan.successor_id,
                exc_info=True,
            )
    try:
        await exit_plans.settle_watch_entry(session, redis, instrument_id=plan.predecessor_id)
    except SQLAlchemyError:
        await session.rollback()
        log.warning(
            "apply_due_successions: instrument %s's watch-set entry could not be settled",
            plan.predecessor_id,
            exc_info=True,
        )


@dataclass(frozen=True)
class PlannedMigration:
    """What `apply_due_successions` would do to one portfolio. `dry_run_successions`' row."""

    predecessor_id: int
    successor_id: int
    portfolio_id: int
    mode: str
    factor_source: str
    factors: tuple[Decimal, ...]
    qty_before: Decimal | None
    avg_cost_before: Decimal | None
    qty_after: Decimal | None
    avg_cost_after: Decimal | None
    pending_order_ids: tuple[int, ...]
    already_applied: bool
    blocked: str | None
    #: A consolidation's fraction, paid in cash (M-1); `qty_after` is then whole.
    cash_in_lieu: Decimal | None = None


async def dry_run_successions(session: AsyncSession, *, today: date) -> list[PlannedMigration]:
    """What every portfolio would see from the next `apply_due_successions`. Writes nothing.

    The same candidates, the same `plan_switch` and the same arithmetic
    (`_carried`, `merged_avg_cost`) as the real run, read without a lock, so
    it runs inside `SET TRANSACTION READ ONLY` (Task 5's dry run). `today` is
    passed rather than read from a clock: a dry run is asked about a day.
    """
    switches = await _due_switches(session, today)
    if not switches:
        return []
    candidates = await _migration_candidates(session, [s.predecessor_id for s in switches])
    out: list[PlannedMigration] = []
    for switch in switches:
        portfolios = sorted(candidates.get(switch.predecessor_id, ()))
        if not portfolios:
            continue
        plan = await plan_switch(session, switch, today=today)
        applied = set(
            await session.scalars(
                select(InstrumentSuccessionApplication.portfolio_id).where(
                    InstrumentSuccessionApplication.predecessor_id == switch.predecessor_id,
                    InstrumentSuccessionApplication.portfolio_id.in_(portfolios),
                )
            )
        )
        for portfolio_id in portfolios:
            holdings = {
                h.instrument_id: h
                for h in await session.scalars(
                    select(Holding).where(
                        Holding.portfolio_id == portfolio_id,
                        Holding.instrument_id.in_([switch.predecessor_id, switch.successor_id]),
                    )
                )
            }
            predecessor = holdings.get(switch.predecessor_id)
            successor = holdings.get(switch.successor_id)
            pending = tuple(
                await session.scalars(
                    select(Order.id)
                    .where(
                        Order.portfolio_id == portfolio_id,
                        Order.instrument_id == switch.predecessor_id,
                        Order.status == OrderStatus.PENDING,
                    )
                    .order_by(Order.id)
                )
            )
            qty_after: Decimal | None = None
            avg_after: Decimal | None = None
            lieu_amount: Decimal | None = None
            mode = _ORDERS_ONLY
            if predecessor is not None and predecessor.qty > 0:
                carried = _carried(
                    qty=predecessor.qty, avg_cost=predecessor.avg_cost, factors=plan.factors
                )
                status = await session.scalar(
                    select(Portfolio.status).where(Portfolio.id == portfolio_id)
                )
                lieu = await _cash_in_lieu(
                    session, plan=plan, carried=carried, active=status == PortfolioStatus.ACTIVE
                )
                if lieu is not None:
                    carried = replace(carried, qty=lieu.whole)
                    lieu_amount = lieu.amount
                if successor is None:
                    mode, qty_after, avg_after = _MOVED, carried.qty, carried.avg_cost
                else:
                    mode = _MERGED
                    qty_after = successor.qty + carried.qty
                    avg_after = merged_avg_cost(
                        successor_qty=successor.qty,
                        successor_avg=successor.avg_cost,
                        carried_qty=carried.qty,
                        carried_avg=carried.avg_cost,
                    )
            out.append(
                PlannedMigration(
                    predecessor_id=switch.predecessor_id,
                    successor_id=switch.successor_id,
                    portfolio_id=portfolio_id,
                    mode=mode,
                    factor_source=plan.factor_source,
                    factors=plan.factors,
                    qty_before=None if predecessor is None else predecessor.qty,
                    avg_cost_before=None if predecessor is None else predecessor.avg_cost,
                    qty_after=qty_after,
                    avg_cost_after=avg_after,
                    pending_order_ids=pending,
                    already_applied=portfolio_id in applied,
                    blocked=plan.blocked,
                    cash_in_lieu=lieu_amount,
                )
            )
    return out
