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

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.candles.models import CandleDaily, CandleMinute
from paperbull.market_data.candles.queries import average_daily_traded
from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.sessions import MarketSessions
from paperbull.platform.clock import IST, Clock
from paperbull.trading.charge_repository import rates_for
from paperbull.trading.enums import (
    DataQuality,
    OrderStatus,
    OrderType,
    PortfolioStatus,
    TriggerReason,
)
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
    session: AsyncSession, clock: Clock, *, sessions: MarketSessions
) -> int:
    """Fill every pending order the session's opening price now resolves.

    Mirrors `expire_due_orders`'s locking and commit shape exactly: a plain,
    unlocked survey to find which portfolios have work, then portfolio-then-
    order locking per portfolio (the same order `place_order` and
    `cancel_order` use -- inverting it here buys a deadlock against them),
    committing after each portfolio so this sweep never holds every affected
    row across every portfolio locked at once.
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
    plans = list(
        await session.execute(
            select(ExitPlan, Holding.instrument_id)
            .join(Holding, Holding.id == ExitPlan.holding_id)
            .join(Portfolio, Portfolio.id == Holding.portfolio_id)
            .where(
                Holding.qty > 0,
                Portfolio.status == PortfolioStatus.ACTIVE,
                or_(ExitPlan.stop_loss.is_not(None), ExitPlan.target.is_not(None)),
            )
        )
    )
    for plan, instrument_id in plans:
        open_ = await opening_price(session, instrument_id, day=today, sessions=sessions)
        if open_ is None:
            continue
        decision = evaluate_open(plan, open_price=open_.price)
        if decision is None:
            continue
        await fire_trigger(
            session, clock, plan=plan, decision=decision, data_quality=open_.data_quality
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
                if open_ is None or not fills_at_open(order, open_.price):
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
        await session.commit()
    return filled


async def _current_price(
    session: AsyncSession, instrument_id: int, *, today: date, sessions: MarketSessions
) -> tuple[Decimal, str] | None:
    """The best price Postgres alone can offer for "right now".

    Unlike the tick path, `fire_due_exit_dates` is a clock event with no live
    tick to read -- §4.3's "15:20 IST" is a time, not a price crossing a
    level -- and unlike `fill_at_session_open`'s queued-order loop, it has no
    `TickStore` parameter to ask either (`fire_due_exit_dates`'s own
    signature takes only a session, a clock and `sessions`). The latest
    minute bar still written for today is the freshest thing Postgres has
    recorded; the most recent daily close is the fallback for a day with no
    minute bars at all (a token-less deployment, or an instrument the
    streamer never covered) -- the same two-tier fallback `opening_price`
    uses, read from the other end of the session instead of the start of it.
    Never `DataQuality.LIVE`, for the same reason `opening_price` never is:
    by the time anything reads this, it describes a moment that has passed.
    """
    bounds = sessions.session_bounds(today)
    latest = None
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
        return Decimal(latest).quantize(_PRICE, rounding=ROUND_HALF_UP), DataQuality.DELAYED
    daily = await session.scalar(
        select(CandleDaily.close)
        .where(CandleDaily.instrument_id == instrument_id, CandleDaily.trade_date <= today)
        .order_by(CandleDaily.trade_date.desc())
        .limit(1)
    )
    if daily is None:
        return None
    return Decimal(daily).quantize(_PRICE, rounding=ROUND_HALF_UP), DataQuality.DELAYED


async def fire_due_exit_dates(
    session: AsyncSession, clock: Clock, *, sessions: MarketSessions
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
    """
    today = clock.now().astimezone(IST).date()
    rows = list(
        await session.execute(
            select(ExitPlan, Holding.instrument_id)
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
    for plan, instrument_id in rows:
        exit_date = plan.exit_date
        assert exit_date is not None  # guaranteed by the WHERE clause above
        effective = (
            exit_date
            if sessions.is_trading_day(exit_date)
            else sessions.previous_trading_day(exit_date)
        )
        if effective != today:
            continue
        priced = await _current_price(session, instrument_id, today=today, sessions=sessions)
        if priced is None:
            # No price data at all for this instrument -- logged, not
            # raised: one instrument missing every scrap of price history
            # must not stop every other plan due today from firing.
            log.warning(
                "fire_due_exit_dates: no price data for instrument %s; "
                "exit-date trigger for plan %s skipped",
                instrument_id,
                plan.id,
            )
            continue
        price, data_quality = priced
        decision = TriggerDecision(
            reason=TriggerReason.EXIT_DATE, price=price, applies_slippage=True
        )
        order = await fire_trigger(
            session, clock, plan=plan, decision=decision, data_quality=data_quality
        )
        if order is not None:
            fired += 1
    return fired
