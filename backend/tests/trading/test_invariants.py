"""Spec §4.7: the four invariants the paper-trading engine must never break.

The brief for this task only generated market buy/sell orders, which fill
immediately under a fixed open-market clock and so never touch
`reserved_amount` at all -- the reservation half of the engine (`ledger.reserve`,
`ledger.release`, and the outstanding-reservation term in the reconciliation
below) would go completely unexercised. This version widens the action
strategy to four kinds so a pending limit buy reserves cash and a cancel
releases it, which is exactly where this milestone's cash races have lived.
"""

import contextlib
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal
from uuid import uuid4

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import select

from paperbull.market_data.calendar.domain import TradingCalendar
from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.live.store import Quote, TickStore
from paperbull.market_data.sessions import NseSessions
from paperbull.platform.clock import FakeClock
from paperbull.trading import ledger
from paperbull.trading.enums import OrderSide, OrderStatus, OrderType, Validity
from paperbull.trading.errors import OrderNotCancellable, OrderRejected
from paperbull.trading.holdings import holding_for
from paperbull.trading.models import Fill, Order
from paperbull.trading.orders import cancel_order, place_order
from paperbull.trading.portfolios import STARTING_CAPITAL
from paperbull.trading.validation import OrderRequest

from .test_ledger import make_portfolio
from .test_schema import make_instrument

OPEN = datetime(2026, 9, 28, 5, 0, tzinfo=UTC)  # Monday 10:30 IST
_PAISE = Decimal("0.01")

MARKET_PRICE = Decimal("1250.00")
# Far enough below MARKET_PRICE that a buy at this limit can never cross --
# this is what keeps the order pending so it reserves cash instead of filling.
PENDING_LIMIT_PRICE = Decimal("1000.00")

# Four kinds of action, not just buy/sell: a pending limit buy makes
# `ledger.reserve` and the reconstruction's outstanding-reservation term
# load-bearing, and cancelling the oldest pending order exercises
# `ledger.release`. Keeping prices fixed per example (per the brief) means the
# limit above can never cross regardless of how the actions are sequenced.
MARKET_BUY = "market_buy"
MARKET_SELL = "market_sell"
LIMIT_BUY_PENDING = "limit_buy_pending"
CANCEL_OLDEST = "cancel_oldest"

actions = st.lists(
    st.tuples(
        st.sampled_from([MARKET_BUY, MARKET_SELL, LIMIT_BUY_PENDING, CANCEL_OLDEST]),
        st.integers(min_value=1, max_value=50),
    ),
    min_size=1,
    max_size=12,
)


def _request_for(kind: str, instrument_id: int, qty: int) -> OrderRequest:
    """Build the order request for a generated (kind, qty) action.

    `CANCEL_OLDEST` never reaches here -- it has no request of its own, it
    acts on an existing order -- so this only ever sees the three order-placing
    kinds.
    """
    if kind == MARKET_BUY:
        return OrderRequest(
            instrument_id=instrument_id,
            side=OrderSide.BUY,
            type=OrderType.MARKET,
            qty=Decimal(qty),
            limit_price=None,
            validity=Validity.DAY,
        )
    if kind == MARKET_SELL:
        return OrderRequest(
            instrument_id=instrument_id,
            side=OrderSide.SELL,
            type=OrderType.MARKET,
            qty=Decimal(qty),
            limit_price=None,
            validity=Validity.DAY,
        )
    assert kind == LIMIT_BUY_PENDING
    return OrderRequest(
        instrument_id=instrument_id,
        side=OrderSide.BUY,
        type=OrderType.LIMIT,
        qty=Decimal(qty),
        limit_price=PENDING_LIMIT_PRICE,
        validity=Validity.DAY,
    )


async def _cancel_oldest_pending(db_session, clock: FakeClock, portfolio_id: int) -> None:
    """Cancel the oldest still-pending order in this portfolio, or do nothing.

    Every order in one example shares a single `FakeClock` instant, so
    `placed_at` cannot distinguish "oldest" -- `Order.id`, an Identity column,
    reflects insertion order instead.
    """
    oldest = await db_session.scalar(
        select(Order)
        .where(Order.portfolio_id == portfolio_id, Order.status == OrderStatus.PENDING)
        .order_by(Order.id.asc())
        .limit(1)
    )
    if oldest is None:
        return
    # A no-op outcome (nothing pending to cancel any more) is legitimate, not
    # a bug -- same treatment as OrderRejected below.
    with contextlib.suppress(OrderNotCancellable):
        await cancel_order(db_session, clock, order=oldest)


async def _cash_rebuilt_from_fills(db_session, portfolio_id: int) -> Decimal:
    """Independent reconstruction of cash: never reads cash_ledger.

    Starting capital, minus every buy's turnover, plus every sell's turnover,
    minus every fill's own charges, minus whatever is still reserved against
    a pending order. Agreeing with `ledger.balance` despite being computed
    from a disjoint set of tables (`orders`/`fills` here, `cash_ledger` there)
    is what makes invariant 3 a real check.
    """
    rows = (
        await db_session.execute(
            select(Order.side, Fill.qty, Fill.price, Fill.charges_total)
            .join(Fill, Fill.order_id == Order.id)
            .where(Order.portfolio_id == portfolio_id)
        )
    ).all()
    cash = STARTING_CAPITAL
    for side, qty, price, charges_total in rows:
        # ROUND_HALF_UP to agree with fills.py's own turnover rounding by
        # construction, not by accident -- though at this fixed round price
        # no rounding actually bites today.
        turnover = (Decimal(qty) * Decimal(price)).quantize(_PAISE, rounding=ROUND_HALF_UP)
        cash += turnover if side == OrderSide.SELL else -turnover
        cash -= Decimal(charges_total)
    outstanding = (
        await db_session.scalars(
            select(Order.reserved_amount).where(
                Order.portfolio_id == portfolio_id,
                Order.status == OrderStatus.PENDING,
                Order.reserved_amount.is_not(None),
            )
        )
    ).all()
    for reserved in outstanding:
        cash -= Decimal(reserved)
    return cash.quantize(_PAISE)


@settings(
    deadline=None,
    max_examples=25,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(sequence=actions)
async def test_invariants_hold_for_any_sequence_of_orders(
    db_session, redis_client, sequence: list[tuple[str, int]]
) -> None:
    clock = FakeClock(OPEN)

    # A fresh portfolio and instrument per example, with genuinely unique keys:
    # hashing the action sequence would collide across examples and trip the
    # unique constraints on users.email and instruments.isin.
    unique = uuid4().hex[:8]
    user_portfolio = await make_portfolio(db_session, f"prop-{unique}@example.com")
    inst = await make_instrument(
        db_session,
        symbol=f"SYM{unique}",
        isin=f"INE{unique}A",  # exactly 12 characters, matching the isin column width
    )
    store = TickStore(redis_client, clock)
    await store.publish(
        [
            Quote(
                instrument_id=inst.id,
                last_price=MARKET_PRICE,
                close_price=MARKET_PRICE,
                volume=None,
                ts=OPEN,
                source="upstox_ws",
                mode="live",
            )
        ]
    )
    db_session.add(
        CandleDaily(
            instrument_id=inst.id,
            trade_date=date(2026, 9, 25),
            open=MARKET_PRICE,
            high=MARKET_PRICE,
            low=MARKET_PRICE,
            close=MARKET_PRICE,
            prev_close=MARKET_PRICE,
            volume=1_000_000,
            turnover=Decimal("1250000000"),
            source="nse_bhavcopy",
        )
    )
    await db_session.flush()
    sessions = NseSessions(TradingCalendar([]))

    for kind, qty in sequence:
        if kind == CANCEL_OLDEST:
            await _cancel_oldest_pending(db_session, clock, user_portfolio.id)
        else:
            request = _request_for(kind, inst.id, qty)
            # A rejection is a correct outcome (no cash, nothing held); the
            # invariants must hold just the same. Anything else escaping here
            # (e.g. OrderNotFillable) is a genuine bug, not a case to swallow.
            with contextlib.suppress(OrderRejected):
                await place_order(
                    db_session,
                    clock,
                    store,
                    portfolio=user_portfolio,
                    request=request,
                    sessions=sessions,
                )

        # Invariant 1: cash is never negative, checked after every action.
        assert await ledger.balance(db_session, user_portfolio.id) >= 0

    # Invariant 2: the holding equals the fills that made it.
    bought = sold = Decimal("0")
    rows = (
        await db_session.execute(
            select(Order.side, Fill.qty)
            .join(Fill, Fill.order_id == Order.id)
            .where(Order.portfolio_id == user_portfolio.id)
        )
    ).all()
    for side, filled_qty in rows:
        if side == OrderSide.BUY:
            bought += Decimal(filled_qty)
        else:
            sold += Decimal(filled_qty)
    holding = await holding_for(db_session, portfolio_id=user_portfolio.id, instrument_id=inst.id)
    held = holding.qty if holding is not None else Decimal("0")
    assert held == bought - sold

    # Invariant 3: the ledger agrees with a reconstruction that never read it.
    assert await ledger.balance(db_session, user_portfolio.id) == await _cash_rebuilt_from_fills(
        db_session, user_portfolio.id
    )

    # Invariant 4: one fill per order at most, and nothing went negative.
    order_ids = (
        await db_session.scalars(select(Order.id).where(Order.portfolio_id == user_portfolio.id))
    ).all()
    fill_order_ids = (
        await db_session.scalars(select(Fill.order_id).where(Fill.order_id.in_(order_ids)))
    ).all()
    assert len(fill_order_ids) == len(set(fill_order_ids))
    assert held >= 0
