"""Reconciliation: the triggers that fired while nobody was watching.

Every other path into `fire_trigger` evaluates a price the moment it arrived
-- a tick (`evaluate_triggers_for`) or a session open. This module is the one
exception: on streamer restart, the websocket (and the pollers behind it) may
have been down for minutes, and a stop or target can have been breached by a
candle nobody evaluated at the time. Section 4.3 requires that gap be closed
on restart, by replaying the 1-minute candles the market-data pipeline kept
writing regardless -- `candles_1m` does not stop filling just because the
trigger engine was offline.

Because this is the one path that fills at a price nobody watched arrive, it
must be honest about exactly that: every fill `reconcile_missed_triggers`
produces carries `data_quality = DataQuality.RECONCILED` (never LIVE or
DELAYED), which the holdings table and the blotter already render
distinctly. Labelling a reconciled fill as live would be indistinguishable
from a genuine live fill downstream -- exactly the dishonesty this project's
data-quality discipline exists to prevent.

Two rules make the replay itself honest, not just the label:

- **Earliest breach, not worst.** `evaluate_candle` is run over each
  instrument's candles in ascending `ts` order, and the walk stops at the
  first bar that fires. The trigger happened at one moment; picking the
  lowest low in the window would report a loss the trader never took, and
  picking the latest bar would report a price they could have escaped by
  then. `fire_trigger` is still called at most once per plan either way --
  this module's job is choosing *which* bar to call it with.

- **A cold start reconciles only the current session, and a stale cursor
  can never widen that window.** `since` is meant to be the last minute the
  tick path evaluated (`triggers.TRIGGER_CURSOR_KEY`), so a normal restart
  only replays the gap. When no such cursor is available -- `since=None`, a
  fresh Redis, a first deployment -- the walk starts at today's session open
  instead of the beginning of `candles_1m`. And a cursor that *is* present
  is not trusted blindly either: one left over from a previous session (the
  streamer never got to overwrite it, a Redis restore from an old snapshot)
  is floored up to today's session start the same way a missing cursor is,
  because replaying months -- or even one stale day -- of history on a cold
  start would fire a long-closed stop against a holding that may have been
  bought since.
"""

import logging
from datetime import datetime

from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.candles.models import CandleMinute
from paperbull.market_data.sessions import MarketSessions
from paperbull.platform.clock import IST, Clock
from paperbull.platform.errors import DomainError
from paperbull.trading.enums import DataQuality, PortfolioStatus
from paperbull.trading.models import ExitPlan, Holding, Portfolio
from paperbull.trading.triggers import evaluate_candle, fire_trigger

log = logging.getLogger("paperbull.trading.reconcile")


async def reconcile_missed_triggers(
    session: AsyncSession,
    clock: Clock,
    *,
    sessions: MarketSessions,
    redis: Redis,
    since: datetime | None = None,
) -> int:
    """Replay missed candles and fire any trigger they would have hit.

    Returns the number of plans that fired. Idempotent across repeated
    calls (a crash loop restarting the streamer several times in a row):
    once a plan's holding is sold, it drops out of the `qty > 0` query
    below on the very next call, and even if two calls raced on the same
    still-open holding, `fire_trigger` itself is safe to call twice (Task
    7's partial unique index on `orders(exit_plan_id) WHERE status =
    'pending'`, backed by the zero-quantity guard once the first fill has
    gone through) -- this function adds no locking of its own because it
    does not need to.

    `redis` exists on this signature only because a fire closes the position
    it was protecting, which spends that position's plan (fills.py), and the
    watch set has to be narrowed to match. A reconciled fire is a closing
    fire exactly like any other -- there is nothing special about this
    module that would exempt it.

    One bad plan is skipped, not allowed to abort the rest: unlike the
    sweeps, this runs exactly once per streamer start and the tick path then
    advances `TRIGGER_CURSOR_KEY` past the window it was replaying, so a
    plan this call never looked at is not reconciled on a later restart
    either -- the window has moved on. "Skipped one plan" and "silently
    abandoned every plan after the first bad one, permanently" are very
    different failures, and only a per-plan guard keeps it to the first.
    """
    now = clock.now()
    bounds = sessions.session_bounds(now.astimezone(IST).date())
    # No session today (a weekend or holiday restart) leaves nothing from
    # "today" to replay. `now` itself is a safe empty floor here: every
    # real candle is stamped in the past, so none can be >= a bound set to
    # this instant.
    session_start = bounds[0] if bounds is not None else now
    # `since` is untrusted the moment it leaves this function's control --
    # it is normally a cursor read back from Redis by the caller, written
    # by a *previous* session's tick path and never guaranteed fresh (a
    # Redis restore, a streamer that never got to overwrite it). Flooring
    # it up to (never down from) today's session start is the same
    # guarantee the missing-cursor branch above already gives `None`; a
    # stale cursor must not widen the window into yesterday's close any
    # more than no cursor at all should widen it into last quarter's.
    floor = session_start if since is None else max(since, session_start)

    # Mirrors evaluate_triggers_for's own join: a plan only matters while its
    # holding is still open and its portfolio is still tradeable -- an
    # archived portfolio's plans are read-only history, not something a
    # restart should be firing orders against (fire_trigger would refuse
    # them anyway, but there is no reason to pay for the candle walk first).
    # Scalar columns (`ExitPlan.id`), not the ORM entity, for the same
    # reason the two sweeps survey this way (sweeps.py): the per-plan guard
    # below rolls back, and `rollback()` expires *every* object in the
    # identity map, not only the one involved in the failed statement -- so
    # a plan entity loaded here and first touched on a later iteration would
    # need an implicit lazy reload, which AsyncSession refuses outside its
    # own greenlet bridge (`MissingGreenlet`). Re-fetching by id inside the
    # loop is a properly bridged call that refreshes an expired row
    # correctly regardless of what an earlier iteration did.
    rows = (
        await session.execute(
            select(ExitPlan.id, Holding.instrument_id)
            .join(Holding, Holding.id == ExitPlan.holding_id)
            .join(Portfolio, Portfolio.id == Holding.portfolio_id)
            .where(Holding.qty > 0, Portfolio.status == PortfolioStatus.ACTIVE)
        )
    ).all()

    fired = 0
    for plan_id, instrument_id in rows:
        try:
            # Fetched in full before any fire_trigger call below: fire_trigger
            # commits the session, and holding an open result cursor for this
            # instrument's candles across that commit is not something to rely
            # on -- the walk itself is pure Python once the rows are in hand.
            candles = (
                await session.scalars(
                    select(CandleMinute)
                    .where(CandleMinute.instrument_id == instrument_id, CandleMinute.ts >= floor)
                    .order_by(CandleMinute.ts.asc())
                )
            ).all()

            plan = await session.get(ExitPlan, plan_id)
            if plan is None:
                continue  # cleared between the survey above and now
            for candle in candles:
                decision = evaluate_candle(
                    plan, open_price=candle.open, high=candle.high, low=candle.low
                )
                if decision is None:
                    continue
                order = await fire_trigger(
                    session,
                    clock,
                    plan=plan,
                    decision=decision,
                    data_quality=DataQuality.RECONCILED,
                    redis=redis,
                )
                if order is not None:
                    fired += 1
                # The moment this trigger happened is fixed by the first
                # breaching bar, whether or not fire_trigger actually won (a
                # concurrent manual sell could have closed the holding first):
                # trying a later bar after this one would report a trigger that
                # never happened at that later price.
                break
        except (ValueError, DomainError, SQLAlchemyError):
            # One plan's failure skips that plan, not the rest. Same shape as
            # the two per-plan guards in sweeps.py, and the stakes are higher
            # here: a sweep runs again tomorrow, whereas this runs once per
            # start and the cursor moves past the replayed window as soon as
            # ticks resume, so a plan abandoned here is abandoned for good.
            #
            # The set is the two types this call chain can actually raise
            # today -- `DomainError` (`OrderNotFillable` from `execute_fill`'s
            # guards) and `SQLAlchemyError` (the `IntegrityError`
            # `fire_trigger` deliberately re-raises for an unrelated schema
            # fault, the `MissingGreenlet` the survey above is shaped to
            # avoid, or any other database-layer failure) -- plus
            # `ValueError`, which is carried rather than reachable:
            # `fire_trigger`'s chain reaches `apply_slippage`, whose
            # unknown-side guard raises `ValueError`, and only its hard-coded
            # `OrderSide.SELL` keeps that out of reach. Checked, not copied:
            # `evaluate_candle` is pure Decimal comparisons and raises
            # nothing at all.
            #
            # `RedisError` is deliberately absent (round 5): the watch-set
            # `srem` at the end of a successful `fire_trigger` swallows its
            # own, because it runs strictly after the commit and so cannot
            # mean this replay failed. Catching it here would have reported a
            # breach that *was* reconciled as one that was skipped.
            #
            # The rollback is not optional. A real SQL-level failure leaves
            # Postgres refusing every further statement on this transaction
            # until one happens, so logging and continuing without it would
            # make the *next* plan's otherwise-healthy replay fail too --
            # which is precisely the "every remaining plan skipped" outcome
            # this guard exists to prevent. A full rollback rather than a
            # SAVEPOINT, for the same reason as in sweeps.py: every
            # successful `fire_trigger` has already committed for real, so
            # there is never earlier, uncommitted work here for a rollback to
            # discard.
            await session.rollback()
            log.warning(
                "reconcile_missed_triggers: exit plan %s's replay failed; skipping it "
                "rather than abandoning every plan after it",
                plan_id,
                exc_info=True,
            )
    return fired
