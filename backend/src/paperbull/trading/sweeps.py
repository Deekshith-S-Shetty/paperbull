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

§4.2 has a second half `fill_at_session_open` does not cover: a limit order
the open never reached, left pending, that a *later* tick in the same
session crosses -- placed at 1,200 while the stock trades at 1,250, it never
fills at the open (the open is already above it) and has nowhere else to go
until the price comes down to it at noon. `fill_crossing_limits`, below, is
that other half: the tick path's hook, run from `Streamer._record` alongside
`evaluate_triggers_for`, with no opening price involved at all.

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
from collections.abc import Sequence
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from redis.asyncio import Redis
from sqlalchemy import or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from paperbull.market_data.candles.models import CandleDaily, CandleMinute
from paperbull.market_data.candles.queries import average_daily_traded
from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.live.store import Quote
from paperbull.market_data.sessions import MarketSessions
from paperbull.platform.clock import IST, Clock
from paperbull.platform.errors import DomainError
from paperbull.trading import events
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
from paperbull.trading.models import ExitPlan, Fill, Holding, Order, Portfolio
from paperbull.trading.opening import crosses, fills_at_open, opening_price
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
        # One (Order, Fill) pair per fill, alongside `touched` rather than
        # instead of it: `touched` is a deduplicated set of instrument ids
        # (all `settle_watch_entry` needs), but an event is owed per *fill*
        # -- two fills on the same instrument in this portfolio's batch are
        # two events, never collapsed into one.
        publishable: list[tuple[Order, Fill]] = []
        # Widened from `select(Portfolio.id)` to the full entity so
        # `owner_id` below is available for `publish_fill` -- the owner is
        # the one field Task 9's ownership filter uses (events.py), and
        # nothing upstream of this lock has it in hand. Only the row set a
        # lock covers is load-bearing for the global portfolio -> holding ->
        # order lock order; the columns it returns are not, so widening them
        # carries none of that deadlock risk. No `populate_existing`: unlike
        # the order lock just below, this read is `user_id` only, and
        # `user_id` is immutable (set at creation, never reassigned anywhere
        # in this codebase) -- the same reasoning `cancel_order` and
        # `fire_trigger` already rely on for their own `user_id`-only reads
        # of a locked portfolio (orders.py, triggers.py).
        locked_portfolio = await session.scalar(
            select(Portfolio).where(Portfolio.id == portfolio_id).with_for_update()
        )
        owner_id = locked_portfolio.user_id if locked_portfolio is not None else None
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

            try:
                fill = await execute_fill(
                    session,
                    clock,
                    order=order,
                    price=price,
                    data_quality=open_.data_quality,
                    rates=rates,
                )
            except DomainError:
                # The twin of `fill_crossing_limits`'s identical guard --
                # see that function's docstring for the full reasoning, in
                # particular why this catch needs no `session.rollback()`
                # and why adding one would be actively wrong here. In
                # short: every raise in `execute_fill` precedes that
                # function's first session write, so the refused order
                # leaves no partial work of its own behind, while this loop
                # commits once per *portfolio* -- so a rollback would throw
                # away every fill already made earlier in this portfolio's
                # batch, not merely the failing order's.
                #
                # The reachable case is the same one: two pending limit
                # sells each for the whole holding, both accepted at
                # placement because `validation.py` compares each against
                # the holding alone and nothing reserves shares against a
                # sibling pending sell. Without this, the first order's
                # legitimate fill was rolled back with the sweep and every
                # later portfolio's queued orders were never reached.
                #
                # Kept separate from the `ValueError` guard above (which
                # covers `opening_price`, the suspended check,
                # `fills_at_open` and `_priced`): a corrupt row and an
                # order the engine correctly refuses are different
                # failures, and the two log lines have to say which
                # happened. `SQLAlchemyError` stays uncaught in both, for
                # the reason set out in `fill_crossing_limits`'s docstring.
                log.warning(
                    "fill_at_session_open: order %s was resolved by the open but the fill "
                    "was refused; leaving it pending rather than stopping the whole sweep",
                    order.id,
                    exc_info=True,
                )
                continue
            filled += 1
            touched.add(order.instrument_id)
            publishable.append((order, fill))
        await session.commit()
        # Every fill in this portfolio's batch, published before the
        # settle-watch-entry sub-loop below even starts -- never interleaved
        # with it. That loop's own `SQLAlchemyError -> rollback()` guard
        # expires every object in this session's identity map, `order` and
        # `fill` included, not just the row involved in whatever statement
        # failed; a publish step still holding either across that boundary
        # would be exactly the identity-map hazard M2b spent three fix
        # rounds on. `publish_fill` never raises -- it swallows its own
        # `RedisError` with a warning (events.py) -- so nothing here needs a
        # guard of its own, and in particular no `rollback()`.
        for touched_order, touched_fill in publishable:
            await events.publish_fill(
                redis, user_id=owner_id, order=touched_order, fill=touched_fill
            )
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


async def fill_crossing_limits(
    sessionmaker: async_sessionmaker[AsyncSession],
    clock: Clock,
    *,
    quotes: Sequence[Quote],
    redis: Redis,
) -> int:
    """Section 4.2's other half: a pending limit order a *later* tick crosses.

    `fill_at_session_open` fills a limit order against the session's
    opening price; this fills the same kind of order against a live tick,
    for the order the open never reached -- placed at 1,200 while the stock
    traded at 1,250, it stays pending through the open and has nowhere else
    to go until the price comes down to 1,200, which can happen at any
    point in the session, not only at 09:15. `crosses` (opening.py) is the
    comparison; this is the sweep that finds which pending orders it
    applies to and fills them, run from the tick path
    (`Streamer._record`) rather than a scheduled job.

    Takes a sessionmaker, not an open session -- the same shape
    `evaluate_triggers_for` (triggers.py) uses for the identical reason: a
    tick batch arrives every few seconds for up to 500 instruments, almost
    none of which have a pending limit order, and the caller must not pay
    for an open session before this function has had a chance to decide
    there is nothing to do. `_record` reads the watch set itself (shared
    with `evaluate_triggers_for`'s own check -- one Redis set, now grown to
    cover both reasons, per exit_plans.py's module docstring) and passes
    down only the quotes for instruments actually worth checking; an empty
    `quotes` here costs nothing but the one check below.

    No slippage, ever: §4.2 gives a limit order none, and this fills at the
    tick price itself (quantized, never the order's own `limit_price`) --
    mirroring `_priced`'s treatment of a limit order above, not a market
    order's. `data_quality` is taken from the quote's own mode, mapped
    exactly as `pricing.reference_quote` maps it: a `live` tick is `LIVE`,
    anything else (a reconnect replay, a stale carry-forward) is `DELAYED`.
    Mislabelling a delayed tick's fill as live would overstate the
    confidence of a price that was not, in fact, observed live.

    Locking and commit shape mirror `fill_at_session_open` exactly:
    portfolio-then-order, `ACTIVE` portfolios only, commit per portfolio --
    so this sweep never holds every affected row across every portfolio
    locked at once, and inverting the order against `place_order` /
    `cancel_order` / `expire_due_orders` would buy a deadlock against them
    for nothing.

    Two per-order guards sit below, not one, because the two failures they
    absorb are different things and their log lines have to say which
    happened.

    The first wraps the fill *decision* -- `session.get(Instrument, ...)`,
    the suspended check, the quantize and `crosses` -- and catches
    `ValueError`: a corrupt type or side, which `crosses` raises rather
    than guess at. (There is no separate pricing step the way `_priced` is
    for a market order; a limit fill's price is just the quantized tick,
    which cannot raise.) The second wraps the `execute_fill` call alone
    and catches `DomainError`: an order the engine itself refuses. The
    reachable case is `OrderNotFillable` from the oversell guard
    (fills.py), because nothing reserves shares against another *pending*
    sell -- `validation.py` compares each order against the holding alone,
    so two limit sells each for the whole position are both accepted at
    placement, and when a tick crosses both only the first can fill.

    Neither catch rolls back, and the `DomainError` one does not need to:
    every raise in `execute_fill` happens before that function's first
    session write. Its guards are all reads -- the status check, the
    portfolio and instrument `get`s, the holding read and the derived-cash
    balance read -- so a refused order leaves none of its own partial work
    in the session and the transaction is not poisoned. Skipping it keeps
    the siblings' already-flushed fills intact for the commit below. A
    rollback would do the exact opposite: this loop commits once per
    *portfolio*, not once per order, so it would discard every fill made
    earlier in the same portfolio's batch, which is the harm this guard
    exists to prevent.

    `SQLAlchemyError` is deliberately *not* caught, even though the
    `session.get` inside the first guard can raise it. A database fault
    there poisons the transaction: catching it without a rollback runs
    straight into `PendingRollbackError` on the next statement, and
    catching it *with* one discards exactly the siblings the `DomainError`
    catch is here to protect. So a database fault still aborts the whole
    sweep -- the honest outcome, and no worse than having no guard at all.
    The post-commit settle loop at the end of this function is the one
    place `SQLAlchemyError` is caught, and the one place the rollback is
    safe: it runs after the commit and reads only plain ints afterwards.

    A suspended instrument is still checked proactively in the first
    guard rather than left to `execute_fill`'s backstop raise, even now
    that the backstop would be absorbed rather than escape: §4.5 treats
    "not sellable" as "stays pending", not an error, so it belongs in the
    quiet `continue` beside a limit the tick has not reached, not in a
    warning log beside genuine refusals. `execute_fill`'s own checks (the
    archived-portfolio guard and this same suspended-instrument guard)
    stay in place regardless, as the backstop for whichever caller skips
    them -- this one does not skip the portfolio guard, because the survey
    query and the `with_for_update` lock below already restrict to
    `ACTIVE` portfolios and that lock is held for the rest of this loop,
    so `execute_fill`'s own re-check can never actually fire here.
    """
    if not quotes:
        return 0
    by_instrument: dict[int, Quote] = {quote.instrument_id: quote for quote in quotes}

    async with sessionmaker() as session:
        due = list(
            await session.execute(
                select(Order.id, Order.portfolio_id)
                .join(Portfolio, Portfolio.id == Order.portfolio_id)
                .where(
                    Order.status == OrderStatus.PENDING,
                    Order.type == OrderType.LIMIT,
                    Order.instrument_id.in_(by_instrument),
                    Portfolio.status == PortfolioStatus.ACTIVE,
                )
            )
        )
        if not due:
            return 0

        today = clock.now().astimezone(IST).date()
        rates = await rates_for(session, today)
        filled = 0
        for portfolio_id in sorted({portfolio_id for _, portfolio_id in due}):
            # Collected across this portfolio's orders and settled only after
            # its commit below -- see fill_at_session_open's identical
            # comment on `touched` for why.
            touched: set[int] = set()
            # One (Order, Fill) pair per fill -- see fill_at_session_open's
            # identical `publishable` list for why this is kept separate
            # from `touched` rather than reusing it.
            publishable: list[tuple[Order, Fill]] = []
            # Widened to the full entity, and left without `populate_existing`,
            # for the identical reason as fill_at_session_open's own lock
            # just above: only `owner_id` (immutable) is read from this row.
            locked_portfolio = await session.scalar(
                select(Portfolio).where(Portfolio.id == portfolio_id).with_for_update()
            )
            owner_id = locked_portfolio.user_id if locked_portfolio is not None else None
            orders = list(
                await session.scalars(
                    select(Order)
                    .where(
                        Order.portfolio_id == portfolio_id,
                        Order.status == OrderStatus.PENDING,
                        Order.type == OrderType.LIMIT,
                        Order.instrument_id.in_(by_instrument),
                    )
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            )
            for order in orders:
                quote = by_instrument[order.instrument_id]
                try:
                    instrument = await session.get(Instrument, order.instrument_id)
                    if instrument is not None and instrument.is_suspended:
                        continue
                    ltp = quote.last_price.quantize(_PRICE, rounding=ROUND_HALF_UP)
                    if not crosses(order, ltp):
                        continue
                except ValueError:
                    log.warning(
                        "fill_crossing_limits: order %s has a corrupt type or side; "
                        "skipping it rather than stopping the whole sweep",
                        order.id,
                        exc_info=True,
                    )
                    continue

                quality = DataQuality.LIVE if quote.mode == "live" else DataQuality.DELAYED
                try:
                    fill = await execute_fill(
                        session, clock, order=order, price=ltp, data_quality=quality, rates=rates
                    )
                except DomainError:
                    # A second, separate `try` from the `ValueError` one
                    # above rather than one widened block, deliberately:
                    # the no-rollback claim in this function's docstring is
                    # a property of `execute_fill` specifically (every one
                    # of its raises precedes its first session write), so
                    # the guard that relies on it wraps that one call and
                    # nothing else. Widened over the `session.get` above,
                    # it would silently start covering a statement whose
                    # raise-before-write property nobody had checked.
                    #
                    # `DomainError` rather than `OrderNotFillable`, which is
                    # the only subclass `execute_fill`'s call graph can
                    # raise today, so the two are equivalent now and the
                    # narrower one looks like free future-proofing. It is
                    # not free. If a subclass ever does become reachable
                    # here, the narrow catch lets it escape -- and on the
                    # tick path `_record` swallows whatever escapes
                    # (streamer.py), so the sweep would abort silently on
                    # every tick for the rest of the session, denying fills
                    # to every later portfolio including other users'. That
                    # is precisely the defect this guard was added to close,
                    # re-created for the next subclass. Catching the base
                    # class confines any future member's harm to the one
                    # order it belongs to and logs a warning per
                    # occurrence, which is the strictly better failure.
                    #
                    # The order stays PENDING, which is correct: an
                    # oversell refusal is not a reason to cancel or reject
                    # the order, it is a reason to leave it alone -- it
                    # expires at end of day like any other limit order the
                    # market never resolved. Logged at WARNING rather than
                    # swallowed, because this is the engine refusing an
                    # order it was asked to fill, not a routine "the tick
                    # did not reach the limit" skip.
                    log.warning(
                        "fill_crossing_limits: order %s crossed its limit but the fill was "
                        "refused; leaving it pending rather than stopping the whole sweep",
                        order.id,
                        exc_info=True,
                    )
                    continue
                filled += 1
                touched.add(order.instrument_id)
                publishable.append((order, fill))
            await session.commit()
            # Every fill in this portfolio's batch, published before the
            # settle-watch-entry sub-loop below even starts -- see
            # fill_at_session_open's identical comment for why this must not
            # be interleaved with that loop's own rollback guard.
            for touched_order, touched_fill in publishable:
                await events.publish_fill(
                    redis, user_id=owner_id, order=touched_order, fill=touched_fill
                )
            # After the commit, never before -- same reasoning as
            # fill_at_session_open's identical post-commit loop: a fill that
            # closed a holding has already spent its exit plan (fills.py),
            # and this portfolio's fills may also have been the last pending
            # limit order on an instrument, so the watch set may only be
            # narrowed once both are durable. `settle_watch_entry` rechecks
            # Postgres for *either* reason itself, so this carries no copy
            # of that rule.
            for instrument_id in sorted(touched):
                try:
                    await settle_watch_entry(session, redis, instrument_id=instrument_id)
                except SQLAlchemyError:
                    # Safe to roll back here (unlike inside the per-order
                    # `try` above): this loop reads only plain ints
                    # afterwards, never an ORM object a rollback would
                    # expire.
                    await session.rollback()
                    log.warning(
                        "fill_crossing_limits: instrument %s's watch-set entry could not be "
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
    """The best price Postgres alone can offer for "right now", bounded to

    the previous trading session -- a close older than that is refused
    (returns `None`) rather than filled against.

    **The bound is counted in sessions, not days, and is deliberately not
    `MAX_CANDLE_AGE`.** This used `MAX_CANDLE_AGE` (`last_known.py`), which
    is 365 days and chosen for *display*: its own comment says "a close that
    old isn't worth showing", and `frontend/src/lib/dataQuality.ts` records
    that it was widened precisely so a suspended holding keeps its last
    print rather than blanking out. A bound for what is worth *showing* is
    the wrong bound for what is worth *filling at*: booking a full-position
    market sell against a print the market has not seen in months is a
    fabricated price, not a stale label, and the earlier fix that stopped a
    900-day-old close filling a sell at Rs 4,850 still permitted 365.

    Why the previous session exactly, and not something tighter:

    - §4.2 prices a market order at the LTP while the session is open, or at
      the next session's open while it is closed. It never prices one off a
      stored close, so the honest reading of §4.3's "Market sell" is "this
      session's price".
    - §3.3's only staleness rule -- "no data from any source > 5 min during
      market hours" -- cannot be applied here and is not meant to be:
      `fire_due_exit_dates` is a clock event at 15:20 IST with no
      `TickStore` on its signature at all (§4.3's exit date is a time, not a
      price crossing a level), so the freshest thing it can read is today's
      last minute bar.
    - "Today only" would delete the daily fallback's whole purpose. The
      bhavcopy lands around 18:30 IST (§3.2), hours after the 15:20 fire, so
      at fire time the freshest daily close on file is *always* the previous
      session's. The fallback exists for the day with no minute bars at all
      (a token-less deployment, an instrument the streamer never covered),
      and the previous session's close is exactly what it has.

    §4.5's "not sellable" for a suspended or delisted holding is enforced
    where the fact actually lives -- `instrument.is_suspended`, checked by
    `fire_trigger` and backstopped in `execute_fill` -- not by inferring
    suspension from a date here. What this bound answers is the narrower
    question of whether the price is real enough to book money at.

    Refusing leaves the plan armed: `fire_due_exit_dates` compares
    `effective <= today`, so the next sweep tries again, and the first
    session that prints a bar fires it. That is the established behaviour of
    this function's other refusal (no price data at all) and the reversible
    direction, which is why it wins over selling at a price nobody quoted.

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
    # Counted by the calendar, not by subtracting days: a Tuesday fire after
    # a Friday-to-Monday holiday stretch must still accept the Thursday
    # close that is genuinely the last session's, and a fixed day count
    # either refuses that or re-admits a week of silence to allow it.
    oldest_acceptable = sessions.previous_trading_day(today)
    if trade_date < oldest_acceptable:
        log.warning(
            "fire_due_exit_dates: instrument %s's latest close is from %s "
            "(%d days old) -- older than the previous trading session (%s), "
            "refusing to fire rather than sell at a price this stale",
            instrument_id,
            trade_date,
            (today - trade_date).days,
            oldest_acceptable,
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
