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

A plan "lives" by row presence: there is no active/inactive flag, so a row
in `exit_plans` is live and the absence of one is not. `refresh_watch_set`
rebuilds the set from Postgres from scratch and is meant to run once at
streamer startup, so a flushed or expired Redis degrades to a rebuild rather
than to triggers that silently never fire again.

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

from datetime import date
from decimal import Decimal

from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.instruments.models import Instrument
from paperbull.platform.clock import IST, SystemClock
from paperbull.trading.errors import ExitPlanInvalid
from paperbull.trading.models import ExitPlan, Holding
from paperbull.trading.pricing import align_to_tick

WATCH_KEY = "pb:exit_watch"  # a Redis set of instrument ids with a live plan

# alembic/versions/0016_exit_plans.py: sa.UniqueConstraint("holding_id", name=...).
# Named explicitly (not auto-generated) so set_plan can recognise exactly this
# violation below and retry as a replace, rather than swallowing every
# IntegrityError and risking a silent success over an unrelated schema fault.
_UNIQUE_HOLDING_CONSTRAINT = "uq_exit_plans_holding"


def _validate(stop_loss: Decimal | None, target: Decimal | None, exit_date: date | None) -> None:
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
    if exit_date is not None:
        # "Not in the past" is judged in IST (NSE's clock), not the server's
        # local time or UTC -- matching every other trading-day boundary in
        # this codebase (see fills.py, sweeps.py, quoting.py).
        today = SystemClock().now().astimezone(IST).date()
        if exit_date < today:
            raise ExitPlanInvalid("The exit date must not be in the past.")


async def set_plan(
    session: AsyncSession,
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
    """
    _validate(stop_loss, target, exit_date)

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

    now = SystemClock().now()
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
    still names `instrument_id` and evicts the watch-set entry only if none
    does. That makes it safe -- and cheap, one indexed read and nothing else
    -- to call after any fill at all, a buy included, so no caller has to
    re-decide whether a plan was spent. The decision lives in exactly one
    place (`execute_fill`); this is only the Redis bookkeeping that follows
    from it.

    The recount is what keeps an instrument watched when a *different*
    portfolio holds it with its own live plan: an unconditional `srem` would
    silently stop that plan's triggers from ever firing.

    Call this strictly AFTER the transaction that deleted the plan has
    committed, never before -- see the module docstring. Because it rechecks
    Postgres rather than trusting the caller's intent, a call that follows a
    transaction which ended up rolling back is harmless: the plan is still
    there, so nothing is evicted.

    Raises rather than swallowing, so a caller inside a per-row loop can skip
    the row and carry on. **Every failure here is in the safe direction**:
    the plan's deletion is already durable by the time this runs, so the only
    consequence of not reaching the `srem` is a *stale* watch-set entry --
    one wasted tick query, corrected by the next `refresh_watch_set` -- never
    an evicted entry for a plan still live in Postgres. A caller with nothing
    above it to catch (a request path, or work already committed) should
    therefore absorb the failure and log it rather than report the committed
    work as having failed.
    """
    other_plan_on_instrument = await session.scalar(
        select(ExitPlan.id)
        .join(Holding, Holding.id == ExitPlan.holding_id)
        .where(Holding.instrument_id == instrument_id)
        .limit(1)
    )
    if other_plan_on_instrument is None:
        await redis.srem(WATCH_KEY, instrument_id)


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
    """Rebuild the watch set from Postgres from scratch.

    Meant to run once at streamer startup: a flushed or expired Redis then
    degrades to paying for this rebuild rather than to every live exit plan
    silently never firing again. Returns the number of distinct instruments
    now watched.
    """
    instrument_ids = set(
        await session.scalars(
            select(Holding.instrument_id)
            .join(ExitPlan, ExitPlan.holding_id == Holding.id)
            .distinct()
        )
    )
    async with redis.pipeline(transaction=True) as pipe:
        pipe.delete(WATCH_KEY)
        if instrument_ids:
            pipe.sadd(WATCH_KEY, *instrument_ids)
        await pipe.execute()
    return len(instrument_ids)
