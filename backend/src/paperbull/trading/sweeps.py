"""The sweep that fills orders queued while the market was shut, at the price

the next session opened at (spec §4.2). `place_order` already books a fill
immediately when the market is open and the price is right; this is the
other half -- the order that had nowhere to go but `PENDING` because the
exchange itself was closed, or a limit order that missed the market and is
still waiting for a price to come to it.

§4.3 also wants exit-plan triggers (a stop or target) evaluated against this
same opening price, *before* queued orders are filled -- a stop that gapped
down overnight has to sell before a queued buy adds to the same position, so
the trader's own protective instruction wins over an order they placed
before the gap existed. `fill_at_session_open` does that below, immediately
above the queued-order loop.

This module also carries `fire_due_exit_dates`: §4.3's *other* clock-driven
trigger, a market sell at 15:20 IST on the last trading day at or before a
plan's exit date. It has nothing to do with the opening price -- it is run
by its own Celery schedule (`exit-date-triggers`, 15:20 IST), not by this
sweep -- but it lives here rather than in `triggers.py` because, like
`fill_at_session_open`, its whole job is deciding which rows are due and
then calling `fire_trigger`; `triggers.py` is the engine, this module is
callers of it.
"""

import logging
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from redis.asyncio import Redis
from sqlalchemy import or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.candles.models import CandleDaily, CandleMinute
from paperbull.market_data.candles.queries import average_daily_traded
from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.last_known import MAX_CANDLE_AGE
from paperbull.market_data.sessions import MarketSessions
from paperbull.platform.clock import IST, Clock
from paperbull.platform.errors import DomainError
from paperbull.trading.charge_repository import rates_for
from paperbull.trading.enums import (
    DataQuality,
    OrderStatus,
    OrderType,
    PortfolioStatus,
    TriggerReason,
)
from paperbull.trading.exit_plans import settle_watch_entry
from paperbull.trading.fills import execute_fill
from paperbull.trading.models import ExitPlan, Holding, Order, Portfolio
from paperbull.trading.opening import fills_at_open, opening_price
from paperbull.trading.pricing import apply_slippage, slippage_fraction
from paperbull.trading.triggers import TriggerDecision, evaluate_open, fire_trigger

log = logging.getLogger("paperbull.trading.sweeps")

_PRICE = Decimal("0.0001")


async def _priced(
    session: AsyncSession, order: Order, open_price: Decimal, *, today: date
) -> Decimal:
    """What `order` pays at the open: slippage for a market order, none for a limit.

    (Global Constraints: a limit order's price is the limit itself, or in this
    case the open that already cleared it -- never adjusted by slippage.)
    `order.type` is guaranteed MARKET or LIMIT here -- `fills_at_open` already
    raised on anything else before this is reached.
    """
    if order.type != OrderType.MARKET:
        return open_price
    instrument = await session.get(Instrument, order.instrument_id)
    traded = await average_daily_traded(session, order.instrument_id, today)
    fraction = slippage_fraction(order.qty * open_price, traded.turnover if traded else None)
    return apply_slippage(
        side=order.side,
        reference=open_price,
        fraction=fraction,
        tick=instrument.tick_size_rupees if instrument is not None else None,
    )


async def fill_at_session_open(
    session: AsyncSession, clock: Clock, *, sessions: MarketSessions, redis: Redis
) -> int:
    """Fill every pending order the session's opening price now resolves.

    Mirrors `expire_due_orders`'s locking and commit shape exactly: a plain,
    unlocked survey to find which portfolios have work, then portfolio-then-
    order locking per portfolio (the same order `place_order` and
    `cancel_order` use -- inverting it here buys a deadlock against them),
    committing after each portfolio so this sweep never holds every affected
    row across every portfolio locked at once.

    `redis` exists on this signature only to narrow the watch set: a fill
    that closes a holding spends its exit plan (fills.py), and both the
    trigger pass below and the queued-order loop can produce one.
    """
    today = clock.now().astimezone(IST).date()
    if sessions.session_bounds(today) is None:
        # A holiday or weekend the scheduler fired on anyway: there is no
        # "today's open" to fill against, and the last thing this should do
        # is fill against a stale price from a day that already happened.
        return 0

    # Triggers first, orders second (§4.3): evaluate every live stop/target
    # against today's opening price and fire the ones it crosses, to
    # completion, *before* the queued-order loop below even starts. A stop
    # that gapped through overnight must sell before a queued buy is
    # allowed to add to the same position -- filling the queued order first
    # would let a stale buy add to a position that is already being stopped
    # out, which is exactly backwards: the trader's own protective
    # instruction is supposed to outrank an order they placed before the gap
    # existed. Exit-date plans are excluded here on purpose: that trigger is
    # a clock event fired by its own sweep (`fire_due_exit_dates`), not a
    # price event this one evaluates against the open, so a plan with
    # neither a stop nor a target is nothing for this query to find anyway.
    # Scalar columns (`ExitPlan.id`, not the ORM entity itself): a plan
    # loaded here and held across a *later* plan's rollback would be
    # exactly as expired as that other plan's own object -- `rollback()`
    # expires every object in the identity map, not just the one involved
    # in the failed statement. Re-fetching by id, fresh, inside the loop
    # (below) is what stays correct regardless of what happened on an
    # earlier iteration.
    plan_ids = list(
        await session.execute(
            select(ExitPlan.id, Holding.instrument_id)
            .join(Holding, Holding.id == ExitPlan.holding_id)
            .join(Portfolio, Portfolio.id == Holding.portfolio_id)
            .where(
                Holding.qty > 0,
                Portfolio.status == PortfolioStatus.ACTIVE,
                or_(ExitPlan.stop_loss.is_not(None), ExitPlan.target.is_not(None)),
            )
        )
    )
    for plan_id, instrument_id in plan_ids:
        try:
            open_ = await opening_price(session, instrument_id, day=today, sessions=sessions)
            if open_ is None:
                continue
            plan = await session.get(ExitPlan, plan_id)
            if plan is None:
                continue  # cleared between the survey above and now
            decision = evaluate_open(plan, open_price=open_.price)
            if decision is None:
                continue
            await fire_trigger(
                session,
                clock,
                plan=plan,
                decision=decision,
                data_quality=open_.data_quality,
                redis=redis,
            )
        except (ValueError, DomainError, SQLAlchemyError):
            # Same reasoning as the per-order `try` in the queued-order loop
            # directly below this one: both loops run over every live row
            # in every active portfolio, so letting one plan's failure
            # escape here would abort every *other* plan's trigger -- and
            # the queued-order loop below, never reached at all -- over one
            # bad row. Narrowed from a bare `except Exception` (fix round
            # 1's version): that also swallowed a genuine code defect,
            # which would fail identically on *every* plan and produce a
            # silent market-wide trigger outage -- the opposite of what
            # this guard is for. The three types here are the enumerable
            # set `fire_trigger`'s own call chain can actually raise:
            # `ValueError` (a corrupt type/side, `fills_at_open`-style,
            # though `fire_trigger` itself has no such check today);
            # `DomainError` (`OrderNotFillable` from `execute_fill`'s
            # guards, including the `is_suspended` backstop); and
            # `SQLAlchemyError` (an `IntegrityError` `fire_trigger`
            # deliberately re-raises for an unrelated schema fault, or any
            # other database-layer failure).
            #
            # `RedisError` was here (fix round 3) and is deliberately gone
            # again (round 5). It is now unreachable rather than tolerated:
            # the one Redis call under `fire_trigger` is the watch-set `srem`
            # at the end of `settle_watch_entry`, and that function swallows
            # its own `RedisError` because its post-commit precondition makes
            # the failure un-actionable by any caller. Nothing else in this
            # module's call chain touches Redis. Catching it here was not
            # merely redundant, it was harmful: a Redis blip made a fire that
            # really happened arrive as "trigger evaluation failed; skipping
            # it", and cost the caller its count of it.
            #
            # The rollback is not optional: a real SQL-level failure (as
            # opposed to a plain Python raise) leaves Postgres refusing
            # every further statement on this transaction with
            # `InFailedSQLTransactionError` until one happens -- logging a
            # "handled" message and continuing without it would make the
            # very next plan's otherwise-healthy processing fail too. A
            # full `session.rollback()`, not a per-plan `SAVEPOINT`, is
            # correct here specifically because every *successful*
            # `fire_trigger` call already commits for real (triggers.py) --
            # so nothing earlier in this loop is ever left uncommitted by
            # the time a later plan fails, and rolling back only ever
            # discards the failing plan's own, never-committed partial
            # work. (A `begin_nested()` SAVEPOINT wrapped around this call
            # would also have to coexist with `fire_trigger`'s own internal
            # `session.commit()` -- SQLAlchemy resolves a commit issued
            # while a SAVEPOINT is the active transaction by releasing that
            # SAVEPOINT rather than performing a real commit, which is
            # exactly the kind of mismatch this avoids by never nesting
            # one.)
            await session.rollback()
            log.warning(
                "fill_at_session_open: exit plan %s's trigger evaluation failed; "
                "skipping it rather than stopping the whole sweep",
                plan_id,
                exc_info=True,
            )

    due = list(
        await session.execute(
            select(Order.id, Order.portfolio_id)
            .join(Portfolio, Portfolio.id == Order.portfolio_id)
            .where(
                Order.status == OrderStatus.PENDING,
                Portfolio.status == PortfolioStatus.ACTIVE,
            )
        )
    )
    if not due:
        return 0

    rates = await rates_for(session, today)
    filled = 0
    for portfolio_id in sorted({portfolio_id for _, portfolio_id in due}):
        # Collected across this portfolio's orders and settled only after its
        # commit below -- the portfolio row stays locked for the whole loop,
        # so there is no committing earlier (see the per-portfolio commit
        # shape this mirrors from `expire_due_orders`).
        touched: set[int] = set()
        await session.execute(
            select(Portfolio.id).where(Portfolio.id == portfolio_id).with_for_update()
        )
        orders = list(
            await session.scalars(
                select(Order)
                .where(Order.portfolio_id == portfolio_id, Order.status == OrderStatus.PENDING)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        )
        for order in orders:
            try:
                open_ = await opening_price(
                    session, order.instrument_id, day=today, sessions=sessions
                )
                if open_ is None:
                    continue
                instrument = await session.get(Instrument, order.instrument_id)
                if instrument is not None and instrument.is_suspended:
                    # Section 4.5: suspended/delisted is "not sellable" --
                    # this order stays pending, exactly like a limit order
                    # the open hasn't reached yet, not an error state. Checked
                    # here (the queued-order loop never goes through
                    # `fire_trigger`'s own proactive check), with
                    # `execute_fill`'s check (fills.py) as the backstop for
                    # whichever caller skips this.
                    continue
                if not fills_at_open(order, open_.price):
                    continue
                price = await _priced(session, order, open_.price, today=today)
            except ValueError:
                # `fills_at_open` (and, for a market order with a corrupt
                # side, `apply_slippage` just above) raises on an order type
                # or side that validation should never have let through --
                # i.e. a corrupted row, not a price question. This sweep
                # runs over every pending order in every active portfolio, so
                # letting that raise escape would turn one bad row into a
                # silent whole-market outage: every *other* order failing to
                # fill this session with nothing on any screen to say why.
                # That is strictly worse than the silent type/side default
                # this milestone just finished removing from `pricing.py` --
                # so this logs loudly, skips only the one row, and the batch
                # carries on.
                log.warning(
                    "fill_at_session_open: order %s has a corrupt type or side; "
                    "skipping it rather than stopping the whole sweep",
                    order.id,
                    exc_info=True,
                )
                continue

            await execute_fill(
                session,
                clock,
                order=order,
                price=price,
                data_quality=open_.data_quality,
                rates=rates,
            )
            filled += 1
            touched.add(order.instrument_id)
        await session.commit()
        # After the commit, never before: a sell this loop filled may have
        # taken its holding to zero, in which case `execute_fill` deleted
        # that holding's exit plan (fills.py), and the watch set may only be
        # narrowed once the deletion is durable. `settle_watch_entry` rechecks
        # Postgres itself, so this carries no copy of the rule and is a plain
        # indexed read for every instrument that still has a live plan.
        for instrument_id in sorted(touched):
            try:
                await settle_watch_entry(session, redis, instrument_id=instrument_id)
            except SQLAlchemyError:
                # Absorbed here rather than at a per-row guard, because this
                # necessarily sits *outside* the per-order `try` above: it
                # can only run once this portfolio's fills are committed.
                # Letting it escape would abandon every later portfolio's
                # queued orders over bookkeeping that corrects itself.
                #
                # `SQLAlchemyError` only: `settle_watch_entry` swallows its
                # own `RedisError`, so the sole fault that still reaches here
                # is a database failure in its one SELECT -- and that one
                # does need the rollback below, because a poisoned
                # transaction would otherwise fail the *next* instrument and
                # the next portfolio's fills too. The rollback is safe here
                # in a way it is not in `place_order`: this loop reads only
                # plain ints afterwards, never an ORM object a rollback would
                # expire.
                await session.rollback()
                log.warning(
                    "fill_at_session_open: instrument %s's watch-set entry could not be "
                    "settled after portfolio %s's fills; the next watch-set refresh will "
                    "correct it",
                    instrument_id,
                    portfolio_id,
                    exc_info=True,
                )
    return filled


async def _current_price(
    session: AsyncSession, instrument_id: int, *, today: date, sessions: MarketSessions
) -> tuple[Decimal, str, date] | None:
    """The best price Postgres alone can offer for "right now", bounded by

    `MAX_CANDLE_AGE` -- the same staleness rule `last_known_quotes`
    (`market_data/last_known.py`) already enforces, reused rather than
    reinvented. A close older than that is not "the best price we have":
    §4.5 calls a holding this stale suspended or delisted, frozen at its
    last traded price and explicitly *not sellable* -- so this refuses
    (returns `None`) rather than widening the bound and filling anyway.
    Unbounded, this function was the only price source anywhere in the
    codebase with no staleness check at all: `opening_price` bounds its own
    daily fallback to the exact day, and `last_known_quotes` bounds to
    `MAX_CANDLE_AGE` the same way this now does.

    The source date comes back alongside the price on every path, not just
    the refusing one: `fire_due_exit_dates` logs it on a successful fire
    too (see that function), so the audit trail is real rather than a
    value computed, returned and then discarded -- a stale refusal and a
    successful-but-old fire are both auditable by date, never
    indistinguishable from "no price data at all". Both of this
    function's own failure branches (no row at all; a row too stale) log
    their own specific reason here, so `fire_due_exit_dates` does not need
    -- and must not add -- a second, generic log line that could describe
    either case inaccurately for the other.

    Unlike the tick path, `fire_due_exit_dates` is a clock event with no live
    tick to read -- §4.3's "15:20 IST" is a time, not a price crossing a
    level -- and unlike `fill_at_session_open`'s queued-order loop, it has no
    `TickStore` parameter to ask either (`fire_due_exit_dates`'s own
    signature takes only a session, a clock and `sessions`). The latest
    minute bar still written for today is the freshest thing Postgres has
    recorded; the most recent daily close (subject to the same bound) is the
    fallback for a day with no minute bars at all (a token-less deployment,
    or an instrument the streamer never covered) -- the same two-tier
    fallback `opening_price` uses, read from the other end of the session
    instead of the start of it. Never `DataQuality.LIVE`, for the same
    reason `opening_price` never is: by the time anything reads this, it
    describes a moment that has passed.
    """
    bounds = sessions.session_bounds(today)
    if bounds is not None:
        opens_at, closes_at = bounds
        latest = await session.scalar(
            select(CandleMinute.close)
            .where(
                CandleMinute.instrument_id == instrument_id,
                CandleMinute.ts >= opens_at,
                CandleMinute.ts < closes_at,
            )
            .order_by(CandleMinute.ts.desc())
            .limit(1)
        )
        if latest is not None:
            return (
                Decimal(latest).quantize(_PRICE, rounding=ROUND_HALF_UP),
                DataQuality.DELAYED,
                today,
            )
    row = (
        await session.execute(
            select(CandleDaily.close, CandleDaily.trade_date)
            .where(CandleDaily.instrument_id == instrument_id, CandleDaily.trade_date <= today)
            .order_by(CandleDaily.trade_date.desc())
            .limit(1)
        )
    ).first()
    if row is None:
        # No minute bar and no daily close at all, ever -- logged here,
        # not by the caller: a caller-side generic message would have no
        # way to tell this case apart from the "found but too stale" one
        # just below, and would describe one of the two inaccurately.
        log.warning(
            "fire_due_exit_dates: instrument %s has no price data at all "
            "(no minute bar for today, no daily close ever) -- exit-date "
            "trigger skipped",
            instrument_id,
        )
        return None
    close, trade_date = row
    if today - trade_date > MAX_CANDLE_AGE:
        log.warning(
            "fire_due_exit_dates: instrument %s's latest close is from %s "
            "(%d days old) -- older than the %d-day staleness bound, "
            "refusing to fire rather than sell at a price this stale",
            instrument_id,
            trade_date,
            (today - trade_date).days,
            MAX_CANDLE_AGE.days,
        )
        return None
    return (
        Decimal(close).quantize(_PRICE, rounding=ROUND_HALF_UP),
        DataQuality.DELAYED,
        trade_date,
    )


async def fire_due_exit_dates(
    session: AsyncSession, clock: Clock, *, sessions: MarketSessions, redis: Redis
) -> int:
    """Section 4.3's other clock-driven trigger: a market sell at 15:20 IST

    on the last trading day at or before each plan's exit date. Run by its
    own Celery schedule (`exit-date-triggers`), not by `fill_at_session_open`
    -- this has nothing to do with the opening price.

    "Today" is not "exit_date == today": a Saturday exit date has no session
    of its own, so §4.3 fires on the last trading day *at or before* it --
    the Friday -- and that is the comparison made below, not equality. A
    plan with no price condition at all has nothing for `evaluate_tick`,
    `evaluate_open` or `evaluate_candle` to evaluate, which is why this
    builds its own `TriggerDecision` directly rather than asking one of them
    for it: none of the three answer a question that has no price in it.
    `applies_slippage=True` because §4.3's own text calls this "a normal
    market sell order" -- the same slippage any other market sell gets, not
    the target's spec-mandated exemption (see triggers.py's module
    docstring for that asymmetry; it is specific to the target row of the
    table and does not extend here).

    `redis` exists on this signature only for `fire_trigger`: its fire
    closes the position, which spends the plan (fills.py), and the watch
    set has to be narrowed to match.
    """
    today = clock.now().astimezone(IST).date()
    # Scalar columns, not the ORM entity: a plan loaded here and held
    # across a *later* plan's rollback (in the except branch below) would
    # be exactly as expired as that other plan's own object --
    # `rollback()` expires every object in the identity map, not just the
    # one involved in the failed statement. `exit_date` is captured as a
    # plain `date` here too, for the same reason -- re-fetching the
    # `ExitPlan` by id, fresh, happens only once it is actually needed
    # (right before `fire_trigger`), which is what stays correct
    # regardless of what happened on an earlier iteration.
    rows = list(
        await session.execute(
            select(ExitPlan.id, ExitPlan.exit_date, Holding.instrument_id)
            .join(Holding, Holding.id == ExitPlan.holding_id)
            .join(Portfolio, Portfolio.id == Holding.portfolio_id)
            .where(
                ExitPlan.exit_date.is_not(None),
                Holding.qty > 0,
                Portfolio.status == PortfolioStatus.ACTIVE,
            )
        )
    )
    fired = 0
    for plan_id, exit_date, instrument_id in rows:
        assert exit_date is not None  # guaranteed by the WHERE clause above
        effective = (
            exit_date
            if sessions.is_trading_day(exit_date)
            else sessions.previous_trading_day(exit_date)
        )
        if effective > today:
            # Not due yet. Deliberately *not* `effective != today`: this
            # sweep is the only consumer of `exit_date` anywhere in the
            # codebase, so a missed Celery Beat run (an outage spanning the
            # scheduled 15:20 IST tick) must not mean the instruction never
            # executes at all -- §4.3 says "on the last trading day at or
            # before the exit date", which a catch-up run on a later day
            # still satisfies. This alone does *not* make re-firing safe
            # without further bookkeeping, though it looks like it would:
            # a holding that is fully sold and then *re-bought* reuses the
            # same row (`fills.py`), reappears in the `qty > 0` filter
            # above, and this same past `exit_date` would still compare
            # `<= today` on every later sweep -- liquidating the new
            # position too. That gap is closed in the fill path: any sell
            # that takes a holding to zero deletes its plan (fills.py), so
            # the re-bought holding has no plan left to re-fire and there is
            # nothing for this function to bookkeep.
            continue
        try:
            priced = await _current_price(session, instrument_id, today=today, sessions=sessions)
            if priced is None:
                # `_current_price` has already logged the specific reason
                # (no data at all, or data too stale) -- nothing generic
                # to add here that would not risk describing the wrong one.
                continue
            price, data_quality, source_date = priced
            decision = TriggerDecision(
                reason=TriggerReason.EXIT_DATE, price=price, applies_slippage=True
            )
            plan = await session.get(ExitPlan, plan_id)
            if plan is None:
                continue  # cleared between the survey above and now
            order = await fire_trigger(
                session,
                clock,
                plan=plan,
                decision=decision,
                data_quality=data_quality,
                redis=redis,
            )
            if order is not None:
                fired += 1
                # `fire_trigger` has already committed the fill, the closed
                # holding and the plan's deletion, and narrowed the watch
                # set -- nothing left to do here but record the audit line
                # C1 asked for.
                log.info(
                    "fire_due_exit_dates: plan %s fired against instrument %s's %s close from %s",
                    plan_id,
                    instrument_id,
                    data_quality,
                    source_date,
                )
        except (ValueError, DomainError, SQLAlchemyError):
            # Same guard, same reasoning, as the trigger pass in
            # `fill_at_session_open` above -- see its comment for why the
            # exception set is this specific enumerable one, why `RedisError`
            # is deliberately absent again (round 5: it is unreachable now
            # that `settle_watch_entry` swallows its own, and catching it
            # here reported real fires as skipped *and* lost the §4.3 audit
            # line below), and why the rollback (not a per-plan `SAVEPOINT`)
            # is mandatory rather than optional.
            await session.rollback()
            log.warning(
                "fire_due_exit_dates: plan %s's exit-date trigger failed; "
                "skipping it rather than stopping the sweep",
                plan_id,
                exc_info=True,
            )
    return fired
