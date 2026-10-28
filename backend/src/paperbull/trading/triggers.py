"""The trigger decision, as pure functions, plus the locked execution path
that turns a fired decision into a real order.

`evaluate_tick` / `evaluate_open` / `evaluate_candle` are pure: given an exit
plan and a price, which trigger fires and at what price -- no database, no
Redis, no I/O. `fire_trigger` below is the one function in this module that
is not: it is Section 4.3's concurrency paragraph in code, and it is kept in
its own section at the bottom rather than mixed into the pure evaluators
above, since it is the only thing here a test needs a database for.

Three evaluator functions rather than one because the three callers
genuinely know different things: a live tick only has `ltp`, a session open
only has `open_price`, and a daily candle has `open_price`, `high` and `low`.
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

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from paperbull.market_data.candles.queries import average_daily_traded
from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.live.store import Quote
from paperbull.platform.clock import IST, Clock
from paperbull.trading import events
from paperbull.trading.charge_repository import rates_for
from paperbull.trading.enums import (
    DataQuality,
    OrderSide,
    OrderStatus,
    OrderType,
    PortfolioStatus,
    TriggerReason,
    Validity,
)
from paperbull.trading.exit_plans import settle_watch_entry, watched_instruments
from paperbull.trading.fills import execute_fill
from paperbull.trading.models import ExitPlan, Holding, Order, Portfolio
from paperbull.trading.pricing import apply_slippage, slippage_fraction

log = logging.getLogger("paperbull.trading.triggers")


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


# alembic/versions/0016_exit_plans.py: a partial UNIQUE index on
# orders(exit_plan_id) WHERE status = 'pending' AND exit_plan_id IS NOT NULL.
# Named explicitly (the same idiom exit_plans.py uses for its own unique
# constraint) so fire_trigger can recognise exactly this violation below and
# treat it as "another caller's trigger order already won," rather than
# swallowing every IntegrityError and risking a silent no-op over an
# unrelated schema fault.
_ACTIVE_TRIGGER_INDEX = "ix_orders_one_active_trigger"


async def fire_trigger(
    session: AsyncSession,
    clock: Clock,
    *,
    plan: ExitPlan,
    decision: TriggerDecision,
    data_quality: str,
    redis: Redis,
) -> Order | None:
    """Turn a fired trigger into a real sell order and a real fill -- exactly once.

    This is Section 4.3's concurrency paragraph in code: a trigger can fire
    on the same holding a person is manually selling, or that a racing tick
    already fired, at the same instant -- and at most one of those is
    allowed to win. Returns the filled order, or `None` when another caller
    got there first (a race on the unique index below), when there was
    nothing left to sell (the holding closed while this call waited for its
    lock), or when the portfolio is no longer active (a reset archived it
    out from under a still-live plan).

    Every successful fire sells `holding.qty` in full -- there is no
    partial-fill path here -- so it always closes the position, which means
    `execute_fill` deletes this plan as part of the same transaction (§4.3's
    "a position reaching zero spends its plan"; the rule, and the reasoning
    behind it, live in fills.py's sell branch and are deliberately not
    restated here). `redis` exists on this signature only to narrow the
    watch set afterwards, which can only be done once that transaction has
    committed.

    Lock order: portfolio, then holding, then order. This is NOT what a
    literal reading of this task's own step list says (lock the holding,
    *then* the portfolio) -- that ordering is wrong and is not followed here.
    `place_order`, `cancel_order` and `expire_due_orders` all lock
    portfolio-then-order; a `reset_portfolio` bug found earlier in this
    milestone locked order-then-portfolio instead, and a two-session probe
    reproduced a real `asyncpg.exceptions.DeadlockDetectedError` from exactly
    that inversion. Keeping one global acquisition order -- portfolio
    first, always -- across every writer in the engine is what rules that
    class of deadlock out by construction, so the portfolio lock is taken
    here before the holding lock even though the holding is this
    function's own primary subject.
    """
    # Unlocked: read only to learn which portfolio to lock next. A holding's
    # portfolio_id is fixed at creation and never reassigned anywhere in this
    # codebase, so reading it before any lock is safe -- unlike `qty`, which
    # is re-read FOR UPDATE below and is the only field this function
    # actually trusts.
    routing = await session.get(Holding, plan.holding_id)
    if routing is None:
        return None

    locked_portfolio = await session.scalar(
        select(Portfolio).where(Portfolio.id == routing.portfolio_id).with_for_update()
    )
    if locked_portfolio is None or locked_portfolio.status != PortfolioStatus.ACTIVE:
        # Section 4.5: a reset leaves the old portfolio read-only, and
        # `reset_portfolio` never touches holdings or exit plans -- both
        # can survive, live, on an archived portfolio. Checked here, under
        # the lock this function already holds, so a tick-path caller gets
        # a quiet no-op rather than an exception storm; `execute_fill`'s own
        # check (fills.py) is the backstop for whichever caller does not
        # check first -- belt and braces, each in the layer that fits it.
        return None
    holding = await session.scalar(
        select(Holding)
        .where(Holding.id == plan.holding_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if holding is None or holding.qty == 0:
        # A racing manual sell (or a racing trigger that won first) closed
        # the position while this call waited for the lock. Section 4.3
        # calls this "holding already closed"; from the trigger's side it
        # is a no-op, not an error -- this runs on the tick path, and
        # raising here would turn an ordinary race into a logged exception
        # storm rather than the routine non-event it actually is.
        return None

    instrument = await session.get(Instrument, holding.instrument_id)
    if instrument is not None and instrument.is_suspended:
        # Section 4.5: a suspended or delisted instrument is frozen at its
        # last traded price and explicitly "not sellable" -- checked here,
        # under the holding lock this function already holds, so a
        # tick-path caller gets a quiet no-op rather than an exception
        # storm, exactly the same split as the archived-portfolio check
        # above. `execute_fill`'s own check (fills.py) is the backstop for
        # whichever caller does not check first -- belt and braces, each
        # in the layer that fits it.
        return None

    order = Order(
        portfolio_id=holding.portfolio_id,
        instrument_id=holding.instrument_id,
        side=OrderSide.SELL,
        type=OrderType.MARKET,
        qty=holding.qty,  # the whole position -- partial fills are not supported
        limit_price=None,
        validity=Validity.DAY,
        status=OrderStatus.PENDING,
        trigger_reason=decision.reason,
        exit_plan_id=plan.id,
        placed_at=clock.now(),
    )
    try:
        # A SAVEPOINT, not the outer transaction: losing this race is
        # routine (another caller's trigger order already exists, pending,
        # against this same plan) and must not unwind the portfolio and
        # holding locks already taken above -- only the failed insert
        # itself needs to be undone. The unique index is left to settle the
        # race rather than a pre-SELECT: a check-then-insert here would be
        # exactly the TOCTOU the partial unique index exists to close, and
        # a reader cannot tell the two approaches apart by inspection alone.
        #
        # Measured, not assumed: at *this* call site the catch is defence
        # in depth, not the thing actually stopping the race. The portfolio
        # lock taken above is held across this whole insert-to-commit span,
        # so two concurrent `fire_trigger` calls on the same plan already
        # serialise there -- the loser always finds `holding.qty == 0` and
        # returns above, never reaching this insert. Verified directly: a
        # pre-SELECT in place of this catch, raced with two real sessions
        # 15 times, never once went flaky. Keep the catch anyway -- a
        # future caller that reaches this insert without holding the
        # holding lock throughout (unlike this one) has no other
        # protection, and this index is exactly what is supposed to be
        # there for it.
        #
        # `session.add(order)` happens INSIDE this block, not before it --
        # the real bug exit_plans.py's own comment warns about, reproduced
        # and confirmed here: `begin_nested()` flushes any already-pending
        # objects *before* it establishes the SAVEPOINT, to start the
        # savepoint's own change-tracking clean (SQLAlchemy's
        # `SessionTransaction._take_snapshot`). If `order` were added
        # beforehand, that preparatory flush is what actually tries (and
        # fails) to insert it -- outside any savepoint, since none exists
        # yet -- which forces a full session rollback rather than a scoped
        # one: every other object loaded in this session, `holding`
        # included, comes back `transient` instead of merely losing
        # `order`. Adding inside the block means nothing is pending when
        # that preparatory flush runs, so the failing insert happens under
        # the savepoint it is supposed to be under, and `ROLLBACK TO
        # SAVEPOINT` undoes only it.
        async with session.begin_nested():
            session.add(order)
            await session.flush()
    except IntegrityError as exc:
        if _ACTIVE_TRIGGER_INDEX not in str(exc.orig):
            # A genuine schema fault, not the routine double-fire race --
            # swallowing this too would turn a real bug into a silent None.
            raise
        return None

    price = decision.price
    today = clock.now().astimezone(IST).date()
    if decision.applies_slippage:
        # Honour the flag exactly: `applies_slippage` is False for a target
        # by the spec's own table (see the module docstring's ruling above
        # evaluate_tick) -- this is not the place to apply slippage
        # unconditionally or "fix" that asymmetry.
        instrument = await session.get(Instrument, holding.instrument_id)
        traded = await average_daily_traded(session, holding.instrument_id, today)
        fraction = slippage_fraction(
            order.qty * decision.price, traded.turnover if traded is not None else None
        )
        price = apply_slippage(
            side=OrderSide.SELL,
            reference=decision.price,
            fraction=fraction,
            tick=instrument.tick_size_rupees if instrument is not None else None,
        )

    rates = await rates_for(session, today)
    instrument_id = holding.instrument_id
    fill = await execute_fill(
        session, clock, order=order, price=price, data_quality=data_quality, rates=rates
    )
    # One commit for the whole call. `execute_fill` above sold `holding.qty`
    # in full, so it drove the holding to zero and deleted this plan on the
    # way (fills.py owns that rule) -- committing here is what makes the
    # fill, the holding's new quantity and the plan's disappearance land
    # together. A crash anywhere before this point leaves none of them, and
    # there is no point at which "filled" exists without "plan gone".
    await session.commit()
    # Strictly after that commit, never before (exit_plans.py's ordering
    # discipline). A failure here -- a Redis blip, nothing else -- can only
    # leave a *stale* watch-set entry, which costs one wasted tick query and
    # is corrected by the next `refresh_watch_set`; the opposite order could
    # evict an instrument whose plan is still live, which loses a trigger
    # outright. It is allowed to propagate: every caller runs this inside a
    # per-row guard that skips the row and carries on (sweeps.py,
    # reconcile.py) or swallows and logs (evaluate_triggers_for below), and
    # none of them can undo a commit that has already happened.
    await settle_watch_entry(session, redis, instrument_id=instrument_id)
    # Also strictly after the commit above, for the identical reason: both
    # calls only announce what is already durable, and `publish_fill` /
    # `publish_trigger_fired` swallow their own `RedisError` (events.py), so
    # a Redis fault here cannot turn this already-committed, already-filled
    # trigger into a reported failure. Two events for one trade, on purpose
    # -- `fill` is the generic "something filled" notice every fill gets,
    # `trigger_fired` is the specific "your stop-loss/target just fired" one
    # a plain fill never carries. One call site here covers all four of
    # `fire_trigger`'s own callers (sweeps.py x2, reconcile.py,
    # evaluate_triggers_for below), the same chokepoint argument this
    # project already relies on elsewhere.
    await events.publish_fill(redis, user_id=locked_portfolio.user_id, order=order, fill=fill)
    await events.publish_trigger_fired(
        redis, user_id=locked_portfolio.user_id, order=order, fill=fill
    )
    return order


# --- the tick path's hook -----------------------------------------------
#
# Everything above is reachable from a tick, an opening price, or the daily
# clock sweep -- but none of it decides *whether* a given tick is worth a
# database trip at all. That decision is this function's whole job.

# The latest tick timestamp this function has evaluated, written once per
# batch so `reconcile.py`'s startup replay can floor at the real gap ("since
# the last evaluation", per §4.3) instead of always flooring at the current
# session's start. Named here, not in `reconcile.py` or `streamer.py`, so
# both the writer (this module) and the reader (reconciliation) import one
# constant rather than each hard-coding the same string.
TRIGGER_CURSOR_KEY = "pb:trigger_cursor"


async def evaluate_triggers_for(
    sessionmaker: async_sessionmaker[AsyncSession],
    clock: Clock,
    redis: Redis,
    *,
    quotes: Sequence[Quote],
) -> int:
    """The tick path's hook into the trigger engine (spec §4.3).

    Owns the decide-whether-to-touch-Postgres-at-all decision, not merely the
    query inside it: a tick batch arrives every few seconds for up to 500
    instruments and almost none of them have a live plan, so the caller
    (`Streamer._record`) must not pay for an open session before knowing
    whether there is anything to check. `watched_instruments` is one Redis
    `SMEMBERS`; intersecting it with this batch's instrument ids and
    returning before `sessionmaker()` is ever called is the entire cost on
    the common (empty-intersection) case. This is why the parameter is a
    sessionmaker and not an already-open session -- an open session would
    mean the caller paid for one before this function got a say.

    Also records the latest evaluated tick's timestamp under
    `TRIGGER_CURSOR_KEY` -- one Redis `SET` per batch, not per tick, so the
    hot path pays for exactly one extra round trip. Written for *every*
    non-empty batch, including one where nothing turns out to be watched:
    the cursor means "ticks up to here were evaluated", not "a trigger
    fired here", and a reconciliation floor that only advanced on a match
    would drift back to the start of the outage on a quiet market.

    Swallows and logs its own exceptions rather than raising: this runs
    inline inside `_record`'s tick-publish path, and prices are the primary
    product -- a Redis blip, a Postgres blip, or a bad row in one plan must
    not stop the next tick from being published. Mirrors the "degrade,
    don't die" choice already made for `poll_loop`/`flush_loop`
    (`streamer.py:220`). Returns 0 on failure, exactly as it would for a
    tick batch with nothing to check -- the caller has no way, and no need,
    to tell the two apart.
    """
    try:
        if quotes:
            latest_ts = max(quote.ts for quote in quotes)
            await redis.set(TRIGGER_CURSOR_KEY, latest_ts.isoformat())

        watched = await watched_instruments(redis)
        relevant = {
            quote.instrument_id: quote for quote in quotes if quote.instrument_id in watched
        }
        if not relevant:
            return 0

        fired = 0
        async with sessionmaker() as session:
            # Multiple holdings (different portfolios, or the same portfolio
            # before M2's one-holding-per-instrument rule) can each carry
            # their own live plan on the same instrument -- this is why the
            # join is on Holding, not a direct instrument_id column on
            # ExitPlan, and why every matching plan is evaluated, not just
            # the first.
            rows = list(
                await session.execute(
                    select(ExitPlan, Holding.instrument_id)
                    .join(Holding, Holding.id == ExitPlan.holding_id)
                    .join(Portfolio, Portfolio.id == Holding.portfolio_id)
                    .where(
                        Holding.instrument_id.in_(relevant),
                        Holding.qty > 0,
                        Portfolio.status == PortfolioStatus.ACTIVE,
                    )
                )
            )
            for plan, instrument_id in rows:
                quote = relevant[instrument_id]
                decision = evaluate_tick(plan, ltp=quote.last_price)
                if decision is None:
                    continue
                # A stale reconnect replay is published as "delayed", never
                # "live" (streamer.py's own age guard) -- this just carries
                # that label through onto the fill it causes, rather than
                # relabelling it.
                quality = DataQuality.LIVE if quote.mode == "live" else DataQuality.DELAYED
                order = await fire_trigger(
                    session, clock, plan=plan, decision=decision, data_quality=quality, redis=redis
                )
                if order is not None:
                    fired += 1
        return fired
    except Exception:
        log.exception(
            "evaluate_triggers_for failed; this tick batch's triggers were skipped so the "
            "price stream could keep flowing"
        )
        return 0
