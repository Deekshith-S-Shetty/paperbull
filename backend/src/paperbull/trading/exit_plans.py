"""The exit-plan service: a stop-loss/target/exit-date per holding, and the

Redis watch set that keeps the tick path cheap.

Spec Section 4.3 evaluates triggers on every tick for held instruments. A
tick batch arrives every few seconds for up to 500 instruments, and asking
Postgres "does anyone have a plan on this?" for each one would put a query on
the hot path for a question whose answer is almost always no. So this module
keeps a Redis set (`WATCH_KEY`) of instrument ids that currently have at
least one live exit plan -- exactly as the streamer already keeps its own
interest set -- and the tick path is expected to read that set once per batch
and touch the database only for instruments it names.

Section 4.2 gives the tick path a second reason to care about an
instrument's ticks: a pending LIMIT order the session's open didn't resolve,
still waiting for a later price to cross it (`fill_crossing_limits`,
sweeps.py). `WATCH_KEY` covers both reasons in one set rather than two,
because the tick path's hook (`Streamer._record`) needs exactly one
question answered per instrument -- "is this worth a database trip at
all" -- and a second, parallel set would mean reading (and keeping
consistent) two sets for what is one yes/no decision downstream. Every
function below that decides whether an instrument still belongs in the set
(`settle_watch_entry`, `refresh_watch_set`) now checks both sources; nothing
that only adds to the set (`set_plan`, `place_order`) needs to know about
the other source at all, because adding is never wrong to do twice.

A plan "lives" by row presence: there is no active/inactive flag, so a row
in `exit_plans` is live and the absence of one is not. A pending limit
order "lives" the same way: `orders.status == 'pending'` and
`orders.type == 'limit'`, with no separate flag either. `refresh_watch_set`
rebuilds the set from Postgres from scratch and is meant to run once at
streamer startup, so a flushed or expired Redis degrades to a rebuild rather
than to triggers (or crossing limits) that silently never fire again.

Every write to the watch set in this module happens *after* the Postgres
write it reflects has committed, never before. Redis is not transactional
with Postgres, so a crash between the two instants is always possible; this
ordering decides which way it fails. Committing first means a crash before
the Redis write leaves a *stale* entry -- the tick path wastes one query on
an instrument that turns out to have nothing to check, corrected by the next
`refresh_watch_set`. The opposite order would let a crash erase a watch-set
entry for a plan that is still live in Postgres, which silently stops that
plan's triggers from ever firing -- not an acceptable failure mode.
"""

import logging
from datetime import date
from decimal import Decimal

from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.instruments.models import Instrument
from paperbull.platform.clock import IST, Clock
from paperbull.trading.enums import OrderStatus, OrderType
from paperbull.trading.errors import ExitPlanInvalid
from paperbull.trading.models import ExitPlan, Holding, Order
from paperbull.trading.pricing import align_to_tick

log = logging.getLogger("paperbull.trading.exit_plans")

WATCH_KEY = "pb:exit_watch"  # instrument ids with a live plan *or* a pending limit order

# alembic/versions/0016_exit_plans.py: sa.UniqueConstraint("holding_id", name=...).
# Named explicitly (not auto-generated) so set_plan can recognise exactly this
# violation below and retry as a replace, rather than swallowing every
# IntegrityError and risking a silent success over an unrelated schema fault.
_UNIQUE_HOLDING_CONSTRAINT = "uq_exit_plans_holding"


def _validate(
    stop_loss: Decimal | None,
    target: Decimal | None,
    exit_date: date | None,
    *,
    today: date,
) -> None:
    if stop_loss is None and target is None and exit_date is None:
        # An empty plan is a deletion, not a no-op update -- the caller
        # should have called `clear_plan` instead.
        raise ExitPlanInvalid(
            "A plan needs at least one of stop-loss, target or exit date; "
            "call clear_plan to remove one instead."
        )
    if stop_loss is not None and target is not None and stop_loss >= target:
        # Deliberately NOT checked against avg_cost: a stop above cost locks
        # in a gain and a target below cost cuts a loss on a bounce, both
        # legitimate. Only a stop at or above the target is contradictory
        # under every reading, so that is the only pair this rejects.
        raise ExitPlanInvalid("The stop-loss must sit below the target.")
    if exit_date is not None and exit_date < today:
        raise ExitPlanInvalid("The exit date must not be in the past.")


async def set_plan(
    session: AsyncSession,
    clock: Clock,
    redis: Redis,
    *,
    holding: Holding,
    stop_loss: Decimal | None,
    target: Decimal | None,
    exit_date: date | None,
) -> ExitPlan:
    """Create or replace the one exit plan a holding may have.

    Upserts on `holding_id` by reading the existing row `FOR UPDATE` and
    mutating it if present, inserting if not -- deliberately not
    `ON CONFLICT`: the `updated_at` bookkeeping and the watch-set write both
    belong to this same call, and an explicit read makes the replace
    semantics (buying more of a held stock keeps one plan, per Section 4.3)
    obvious to the next reader. The UNIQUE constraint on `holding_id` is what
    makes "at most one plan" true rather than merely likely; this upsert
    works with that constraint, not around it.

    Two concurrent first-time calls on the same holding (a double-submitted
    form, two tabs) can both read no existing row and both attempt an
    insert; Postgres serializes the two at the unique index, so the loser's
    `flush` raises `IntegrityError` rather than racing to a second row. A
    double submit is routine, not exceptional, so the loser retries as a
    replace instead of surfacing an opaque 500 -- the winner's row becomes
    the one this call updates, and the loser's (this call's) values are what
    end up stored, exactly as if the two calls had arrived a second apart.

    `clock` is §2.4's injected one, not the wall clock, and it decides two
    things: which day an exit date is compared against, and the row's
    `created_at`/`updated_at`. Both come from one `now()` call, so a plan's
    timestamps and the date its exit date was judged against can never
    describe two different instants -- and a caller that fakes the clock
    (the suite, `ReplaySource`, §4.6's model portfolios) gets a plan written
    on the same clock as the `orders.placed_at` and `fills.filled_at` of the
    operation it belongs to. Reading `SystemClock()` here instead, as this
    did, made an exit-date fixture's validity depend on the real calendar:
    the suite had to pin every such fixture to a real future date, which is
    an expiry date on the test suite rather than a test.
    """
    if holding.qty <= 0:
        # A closed position cannot be given a plan. This is NOT a second copy
        # of "a position reaching zero spends its plan" -- that rule lives in
        # `execute_fill`'s sell branch (fills.py) and stays there, the only
        # place anything deletes a plan. This is the other direction, which
        # nothing enforced: `holding_for` deliberately keeps the qty-0 row
        # after a full sell (fills.py reuses it on a re-buy), so
        # `_holding_or_404` resolves it happily and a `PUT /exit-plan`
        # arriving right after a closing sell wrote a live plan back onto it.
        # fills.py:218-248 spells out what that costs: a stop stranded on a
        # zero holding fires the instant a later re-buy makes that row
        # positive again, liquidating a position the trader never set it for.
        # The order ticket could reach this with a full sell plus anything
        # typed; the guard belongs here rather than only in that client,
        # because the next client would reach it too.
        raise ExitPlanInvalid(
            "You no longer hold this stock, so there is no position to attach an exit plan to."
        )

    now = clock.now()
    # "Not in the past" is judged in IST (NSE's clock), not the server's
    # local time or UTC -- matching every other trading-day boundary in this
    # codebase (see fills.py, sweeps.py, quoting.py). Injecting the clock
    # changes which instant is read, never which timezone decides the day.
    _validate(stop_loss, target, exit_date, today=now.astimezone(IST).date())

    if stop_loss is not None or target is not None:
        instrument = await session.get(Instrument, holding.instrument_id)
        # ON DELETE RESTRICT on holdings.instrument_id: a holding's
        # instrument can never be removed out from under it.
        assert instrument is not None
        tick = instrument.tick_size_rupees
        if stop_loss is not None:
            # Rounds down: a seller receiving less than they asked never
            # happens by rounding alone.
            stop_loss = align_to_tick(stop_loss, tick, direction="down")
        if target is not None:
            # Rounds up: a target that fires early (at a worse price than
            # chosen) never happens by rounding alone.
            target = align_to_tick(target, tick, direction="up")

    existing = await session.scalar(
        select(ExitPlan).where(ExitPlan.holding_id == holding.id).with_for_update()
    )
    if existing is not None:
        plan = existing
    else:
        plan = ExitPlan(holding_id=holding.id, created_at=now, updated_at=now)
        try:
            # A SAVEPOINT, not the outer transaction: losing the create race
            # below is routine, and must not unwind whatever the caller
            # already did earlier in this same session -- only the failed
            # insert itself needs to be undone.
            async with session.begin_nested():
                session.add(plan)
                await session.flush()
        except IntegrityError as exc:
            if _UNIQUE_HOLDING_CONSTRAINT not in str(exc.orig):
                raise
            # The SAVEPOINT rollback above already expunges `plan` -- it was
            # never more than pending -- so there is nothing to undo here
            # but find the row that won the race.
            existing = await session.scalar(
                select(ExitPlan).where(ExitPlan.holding_id == holding.id).with_for_update()
            )
            # The constraint we just lost to guarantees the winner's row
            # exists now.
            assert existing is not None
            plan = existing

    plan.stop_loss = stop_loss
    plan.target = target
    plan.exit_date = exit_date
    plan.updated_at = now
    await session.flush()
    await session.commit()

    # See the module docstring: written only after the commit above has
    # succeeded, never before.
    await redis.sadd(WATCH_KEY, holding.instrument_id)
    return plan


async def get_plan(session: AsyncSession, *, holding_id: int) -> ExitPlan | None:
    plan: ExitPlan | None = await session.scalar(
        select(ExitPlan).where(ExitPlan.holding_id == holding_id)
    )
    return plan


async def delete_plan(session: AsyncSession, *, holding_id: int) -> bool:
    """Delete a holding's exit plan row, if it has one, without committing.

    The transactional half of `clear_plan`, split out so a caller that is
    already mid-transaction can spend a plan as part of its own work: the
    delete belongs to whatever transaction is open, so the thing that spent
    the plan and the plan's disappearance commit together or not at all.
    `execute_fill` (fills.py) is that caller -- a sell that takes a holding
    to zero spends its plan, and the fill and the deletion must not be able
    to land separately.

    Deliberately does NOT touch the watch set. That write may only happen
    once the delete above is durable (see this module's docstring), which is
    by definition after the *caller's* commit, not this function's -- so it
    is `settle_watch_entry`'s job, and the caller runs that afterwards.
    Returns True if a row was actually deleted.
    """
    plan = await session.scalar(
        select(ExitPlan).where(ExitPlan.holding_id == holding_id).with_for_update()
    )
    if plan is None:
        return False
    await session.delete(plan)
    await session.flush()
    return True


async def settle_watch_entry(session: AsyncSession, redis: Redis, *, instrument_id: int) -> None:
    """Make the watch set agree with Postgres about one instrument.

    Carries no rule of its own: it asks Postgres whether *any* live plan
    still names `instrument_id`, OR whether any pending LIMIT order still
    does, and evicts the watch-set entry only if neither does. That makes it
    safe -- and cheap, one query and nothing else -- to call after any fill,
    cancellation or expiry at all, a buy included, so no caller has to
    re-decide whether a plan was spent or a limit order was the last one on
    this instrument. The decision lives in exactly two places (`execute_fill`
    for a plan; `status == PENDING` for an order); this is only the Redis
    bookkeeping that follows from either.

    The recount is what keeps an instrument watched when a *different*
    portfolio holds it with its own live plan, or has its own pending limit
    order on it: an unconditional `srem` would silently stop that plan's
    triggers -- or that order's intraday fill -- from ever happening. Two
    users with limit orders on the same stock is exactly this case: the
    first one filling must not evict the instrument out from under the
    second's still-pending order.

    The two conditions are checked as one query (two `EXISTS` subqueries
    joined by `OR`), not two round trips -- this runs after every fill in
    every sweep and on the tick path, so halving its own query count here is
    not a micro-optimisation to skip.

    Call this strictly AFTER the transaction that deleted the plan has
    committed, never before -- see the module docstring. Because it rechecks
    Postgres rather than trusting the caller's intent, a call that follows a
    transaction which ended up rolling back is harmless: the plan is still
    there, so nothing is evicted.

    **The `srem`'s own failure is swallowed and logged here, not raised.**
    That post-commit precondition is what makes this the right place for it,
    and it holds at every call site that can exist: by the time this runs,
    the plan's deletion and the fill that spent it are already durable. So a
    Redis failure here cannot mean the caller's work failed -- it means one
    *stale* watch-set entry survives, costing a single wasted tick query
    until the next `refresh_watch_set` recounts it, and never an evicted
    entry for a plan still live in Postgres. Raising instead made every
    caller pay for a fault none of them could act on: a fired trigger went
    uncounted, `fire_due_exit_dates` skipped the §4.3 audit line that
    establishes a real fire's price provenance and logged "trigger failed;
    skipping it" when it had neither failed nor been skipped, and
    `DELETE /exit-plan` answered 500 for a plan it had in fact deleted.

    The Postgres read above is deliberately *not* swallowed: it is the one
    statement here that can poison the caller's transaction, and only the
    caller knows whether recovering means rolling back and continuing to the
    next row (the sweeps) or simply returning committed work (`place_order`).
    """
    plan_exists = (
        select(ExitPlan.id)
        .join(Holding, Holding.id == ExitPlan.holding_id)
        .where(Holding.instrument_id == instrument_id)
        .exists()
    )
    pending_limit_order_exists = (
        select(Order.id)
        .where(
            Order.instrument_id == instrument_id,
            Order.status == OrderStatus.PENDING,
            Order.type == OrderType.LIMIT,
        )
        .exists()
    )
    still_watched = await session.scalar(select(or_(plan_exists, pending_limit_order_exists)))
    if not still_watched:
        try:
            await redis.srem(WATCH_KEY, instrument_id)
        except RedisError:
            log.warning(
                "settle_watch_entry: instrument %s's watch-set entry could not be removed, "
                "so it stays watched with no live plan; the next refresh_watch_set will "
                "recount it. The plan's deletion itself is already committed.",
                instrument_id,
                exc_info=True,
            )


async def clear_plan(session: AsyncSession, redis: Redis, *, holding_id: int) -> None:
    """Delete a holding's exit plan, if it has one, and commit.

    The whole operation, for a caller whose only job is removing a plan --
    today the explicit `DELETE /holdings/{id}/exit-plan` route. A caller that
    is spending a plan as part of a larger transaction wants the two halves
    separately (`delete_plan`, then `settle_watch_entry` after its own
    commit) rather than this function's commit landing in the middle of its
    work.

    An instrument leaves the watch set only once nothing watches it any
    longer: a different portfolio can hold the same instrument with its own
    live plan, and clearing this one must not stop that plan's triggers.
    """
    holding = await session.get(Holding, holding_id)
    if holding is None:
        # Nothing to clear, and no instrument to settle against. ExitPlan
        # FKs to holdings ON DELETE CASCADE, so a missing holding means a
        # missing plan too.
        return
    instrument_id = holding.instrument_id

    if not await delete_plan(session, holding_id=holding_id):
        return
    await session.commit()

    # Recounted strictly AFTER the delete above has committed -- not before,
    # which is what this used to do and is exactly backwards: deciding
    # before commit and then committing anyway leaves a full commit
    # round-trip, with no re-check, between the decision and the `srem`.
    # A plan created on a sibling holding of the same instrument in that gap
    # would have been missed, and evicting the instrument while that plan is
    # still live means its triggers silently stop firing -- the dangerous
    # direction (see the module docstring: a stale entry only costs one
    # wasted tick query; a missing one loses a trigger outright).
    await settle_watch_entry(session, redis, instrument_id=instrument_id)


async def watched_instruments(redis: Redis) -> set[int]:
    members = await redis.smembers(WATCH_KEY)
    return {int(member) for member in members}


async def refresh_watch_set(session: AsyncSession, redis: Redis) -> int:
    """Rebuild the watch set from Postgres from scratch, from both sources.

    Meant to run once at streamer startup: a flushed or expired Redis then
    degrades to paying for this rebuild rather than to every live exit plan
    -- or every pending limit order -- silently never firing/filling again.
    Returns the number of distinct instruments now watched.

    Two queries, not a single `UNION`: this runs rarely (streamer startup,
    then every `watch_refresh_interval` as a drift backstop), so there is no
    hot-path reason to fuse them, and two plain `distinct()` selects read
    more directly than a `UNION` would for the one-off cost of a second
    round trip.
    """
    plan_instrument_ids = set(
        await session.scalars(
            select(Holding.instrument_id)
            .join(ExitPlan, ExitPlan.holding_id == Holding.id)
            .distinct()
        )
    )
    pending_limit_order_instrument_ids = set(
        await session.scalars(
            select(Order.instrument_id)
            .where(Order.status == OrderStatus.PENDING, Order.type == OrderType.LIMIT)
            .distinct()
        )
    )
    instrument_ids = plan_instrument_ids | pending_limit_order_instrument_ids
    async with redis.pipeline(transaction=True) as pipe:
        pipe.delete(WATCH_KEY)
        if instrument_ids:
            pipe.sadd(WATCH_KEY, *instrument_ids)
        await pipe.execute()
    return len(instrument_ids)
