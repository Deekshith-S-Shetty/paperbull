"""What one corporate action does to one portfolio: the arithmetic, then the

plumbing. Spec §3.4's two portfolio rows live here.

**Two layers, deliberately in one file, and the line between them matters.**

* `adjust()` and everything above it is **pure arithmetic** -- no session, no
  I/O, no clock, plain `Decimal`s in and out. That is not a historical
  accident to be tidied away: it is what lets the §4.7 invariant suite check
  the engine's numbers against a function it can call with no database at
  all, and what keeps the one genuinely subtle thing in this module (the
  reciprocal factor, below) testable in isolation.
* `apply_to_portfolio()` and everything below it is **the application** --
  locks, a holding, an exit plan, pending orders, the cash ledger. It calls
  `adjust()`; `adjust()` knows nothing about it.

They share a file because splitting them would put ~50 lines of arithmetic
in one module and its only caller in another, and the two change together.
An earlier version of this docstring said "No session, no I/O" of the whole
module, which stopped being true the moment the second layer arrived --
rewritten rather than left, because a docstring is the claim a reader checks
a file against and the most-read line in it should not be false.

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
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.corporate_actions.models import CorporateAction
from paperbull.market_data.instruments.models import Instrument
from paperbull.platform.clock import Clock
from paperbull.trading import ledger
from paperbull.trading.enums import LedgerType, OrderStatus, OrderType
from paperbull.trading.errors import OrderNotCancellable
from paperbull.trading.models import ExitPlan, Holding, Order, Portfolio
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
    """

    adjusted: AdjustedPosition | None = None
    plan_adjusted: bool = False
    dividend: Decimal | None = None
    cancelled_order_ids: tuple[int, ...] = ()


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
    session: AsyncSession, clock: Clock, *, portfolio_id: int, instrument_id: int, redis: Redis
) -> tuple[int, ...]:
    """§3.4 row 1's second half: cancel this portfolio's pending limit orders
    on the instrument, releasing their reserved cash.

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
            await cancel_order(session, clock, order=order, redis=redis)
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

    **Lock order: portfolio, then holding, then exit plan, then order.**
    `corporate_actions` is not in that chain at all -- it is market data, read
    here and never locked -- so **this function enters the chain at its
    head**, taking the portfolio lock as its first statement, before anything
    it goes on to read or write. M2b reproduced a real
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

    **`applied_at` is deliberately not stamped here.** `corporate_actions`
    has no `portfolio_id` and only `uq_corporate_actions_isin_ex_subject`, so
    `applied_at` is **one global stamp**, read by §4.7's replay as "applied to
    every holding of this instrument, in every portfolio". A function scoped
    to *one* portfolio that stamped it would claim coverage after the first
    portfolio and leave every other one unadjusted behind a stamp saying
    otherwise. Writing it belongs to whatever applies the action across every
    portfolio, which also owns the idempotency it is there for.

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
       nothing anywhere recording that it was partial. The order residue is
       self-healing -- a re-run cancels what is still pending -- but the
       holding is not, because it has already been scaled and a re-run would
       scale it again. That is the `applied_at` window, it is Task 5's to
       close, and it is identical whether 0, 1 or N orders were cancelled.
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
        # rather than raising on a tick path.
        return Application()

    # `one_or_none()` rather than `session.scalar()`, which would silently take
    # the first of several rows. `uq_holdings_portfolio_instrument`
    # (alembic 0014) makes (portfolio, instrument) unique, so this can never
    # raise while the filters are right -- and it raises loudly the moment one
    # of them is wrong. That is not hypothetical tidiness: review measured
    # that deleting `Holding.instrument_id == instrument_id` left every test
    # in `test_corporate_actions.py` green, because `scalar()` happened to
    # return the correct row of the two on offer, and only the §4.7 suite
    # noticed. Enforcing the cardinality the schema already guarantees is what
    # makes that mutation fire wherever Postgres puts the rows.
    holding = (
        await session.scalars(
            select(Holding)
            .where(Holding.portfolio_id == portfolio_id, Holding.instrument_id == instrument_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).one_or_none()

    if action.price_factor is not None:
        return await _apply_factor(
            session,
            clock,
            action=action,
            portfolio_id=portfolio_id,
            instrument_id=instrument_id,
            holding=holding,
            factor=action.price_factor,
            redis=redis,
        )
    if action.dividend_amount is not None:
        return await _credit_dividend(
            session,
            clock,
            action=action,
            portfolio_id=portfolio_id,
            holding=holding,
            amount_per_share=action.dividend_amount,
        )
    # `ActionKind.OTHER`: no factor, no amount, no §3.4 portfolio effect. The
    # no-op is uniform across every portfolio -- there is nothing an
    # instrument's holdings could differ on -- so it cannot desynchronise the
    # global stamp from the holdings that stamp claims to cover.
    return Application()


async def _apply_factor(
    session: AsyncSession,
    clock: Clock,
    *,
    action: CorporateAction,
    portfolio_id: int,
    instrument_id: int,
    holding: Holding | None,
    factor: Decimal,
    redis: Redis,
) -> Application:
    """The split/bonus half of §3.4 row 1, under the locks already taken."""
    now = clock.now()
    adjusted: AdjustedPosition | None = None
    plan_adjusted = False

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

    # Independent of whether anything was held: a pending limit order is
    # priced in pre-adjustment rupees whether or not this portfolio also has
    # a position. Last, because `cancel_order` commits -- see this module's
    # `apply_to_portfolio` docstring.
    cancelled = await _cancel_pending_limit_orders(
        session, clock, portfolio_id=portfolio_id, instrument_id=instrument_id, redis=redis
    )
    return Application(
        adjusted=adjusted, plan_adjusted=plan_adjusted, cancelled_order_ids=cancelled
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
