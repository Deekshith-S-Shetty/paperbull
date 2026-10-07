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
before the gap existed. That half is not built yet: the function that fires
a trigger (`fire_trigger`) does not exist until a later task. The seam for it
is marked below, immediately above the queued-order loop, so inserting it
later is additive rather than a rewrite.
"""

import logging
from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.candles.queries import average_daily_traded
from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.sessions import MarketSessions
from paperbull.platform.clock import IST, Clock
from paperbull.trading.charge_repository import rates_for
from paperbull.trading.enums import OrderStatus, OrderType, PortfolioStatus
from paperbull.trading.fills import execute_fill
from paperbull.trading.models import Order, Portfolio
from paperbull.trading.opening import fills_at_open, opening_price
from paperbull.trading.pricing import apply_slippage, slippage_fraction

log = logging.getLogger("paperbull.trading.sweeps")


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

    # Task 12's final step inserts the trigger pass here: evaluate_open +
    # fire_trigger against today's opening price, run to completion *before*
    # the queued-order loop below. Triggers first, orders second -- a stop
    # that gapped through overnight must sell before a queued buy is allowed
    # to add to the same position; filling the queued order first would let
    # a stale buy add to a position that is already being stopped out.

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
