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


async def clear_plan(session: AsyncSession, redis: Redis, *, holding_id: int) -> None:
    """Delete a holding's exit plan, if it has one.

    An instrument leaves the watch set only once nothing watches it any
    longer: a different portfolio can hold the same instrument with its own
    live plan, and clearing this one must not stop that plan's triggers.
    """
    plan = await session.scalar(
        select(ExitPlan).where(ExitPlan.holding_id == holding_id).with_for_update()
    )
    if plan is None:
        return

    holding = await session.get(Holding, holding_id)
    # ExitPlan.holding_id FKs to holdings (ON DELETE CASCADE): a plan cannot
    # outlive the holding row it was read from above.
    assert holding is not None
    instrument_id = holding.instrument_id

    await session.delete(plan)
    await session.commit()

    # Recounted strictly AFTER the delete above has committed -- not before,
    # which is what this used to do and is exactly backwards: deciding
    # before commit and then committing anyway leaves a full commit
    # round-trip, with no re-check, between the decision and the `srem`
    # below. A plan created on a sibling holding of the same instrument in
    # that gap would have been missed, and evicting the instrument while
    # that plan is still live means its triggers silently stop firing --
    # the dangerous direction (see the module docstring: a stale entry only
    # costs one wasted tick query; a missing one loses a trigger outright).
    # Reading after commit, with nothing but this one statement between the
    # read and the `srem`, is as late as this check can be made.
    other_plan_on_instrument = await session.scalar(
        select(ExitPlan.id)
        .join(Holding, Holding.id == ExitPlan.holding_id)
        .where(Holding.instrument_id == instrument_id)
        .limit(1)
    )
    if other_plan_on_instrument is None:
        await redis.srem(WATCH_KEY, instrument_id)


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
