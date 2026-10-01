"""Spec §4.7: the four invariants the paper-trading engine must never break.

The brief for this task only generated market buy/sell orders, which fill
immediately under a fixed open-market clock and so never touch
`reserved_amount` at all -- the reservation half of the engine (`ledger.reserve`,
`ledger.release`, and the outstanding-reservation term in the reconciliation
below) would go completely unexercised. This version widens the action
strategy to four kinds so a pending limit buy reserves cash and a cancel
releases it, which is exactly where this milestone's cash races have lived.

It also trades two instruments per example, not one: a big one at a fixed
₹1,250 and a low-priced one at a fixed ₹2.00. A single fixed price made the
flat ₹15.34 DP charge irrelevant to every generated sequence -- a one-share
sell always cleared its own charges by roughly eighty times over, so no
sequence this strategy could generate ever reached a sale whose charges
exceed its proceeds (the Critical this suite failed to catch).

A second instrument alone is not enough, though. Each action used to draw an
*absolute* share count (1-50): with a ten-lakh portfolio and a ₹1,250
instrument, no sequence of a dozen such orders can dent the balance enough to
make a flat ₹15.34 charge relevant, no matter which instrument it trades --
the reviewer's own reproduction only got there by *computing* each buy's
quantity from the cash actually left, greedily, in a loop. So each action now
draws a *percentage* (1-100) of the relevant live capacity -- available cash
for a buy, current holding for a sell -- and the concrete share count is
derived at the moment the action runs, against real state, the same way that
reproduction sized its own orders. A sequence heavy on high percentages
drives cash down geometrically (each such buy leaves roughly the slippage
buffer's worth behind, regardless of instrument), and once cash is down to
the low-priced instrument's own price range, further high-percentage buys on
*it* converge the remainder to a handful of rupees in one or two more steps.
A generated sell then only ever asks for "some percentage of what I hold",
which is always at least one share when anything is held -- so a small sale
of the low-priced instrument, into a portfolio funnelled down like this, is a
sequence this strategy can and does reach.
"""

import contextlib
from datetime import UTC, date, datetime
from decimal import ROUND_FLOOR, ROUND_HALF_UP, Decimal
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
from paperbull.trading.holdings import holding_for, holding_qty
from paperbull.trading.models import Fill, Order
from paperbull.trading.orders import cancel_order, place_order
from paperbull.trading.portfolios import STARTING_CAPITAL
from paperbull.trading.validation import OrderRequest

from .test_ledger import make_portfolio
from .test_schema import make_instrument

OPEN = datetime(2026, 9, 28, 5, 0, tzinfo=UTC)  # Monday 10:30 IST
_PAISE = Decimal("0.01")

BIG = "big"
PENNY = "penny"
PRICES = {BIG: Decimal("1250.00"), PENNY: Decimal("2.00")}
# Far enough below each instrument's own price that a buy at this limit can
# never cross -- this is what keeps the order pending so it reserves cash
# instead of filling.
PENDING_LIMIT_PRICES = {BIG: Decimal("1000.00"), PENNY: Decimal("1.00")}

# Four kinds of action, not just buy/sell: a pending limit buy makes
# `ledger.reserve` and the reconstruction's outstanding-reservation term
# load-bearing, and cancelling the oldest pending order exercises
# `ledger.release`. Keeping prices fixed per instrument per example (per the
# brief) means the limit above can never cross regardless of how the actions
# are sequenced.
MARKET_BUY = "market_buy"
MARKET_SELL = "market_sell"
LIMIT_BUY_PENDING = "limit_buy_pending"
CANCEL_OLDEST = "cancel_oldest"

# A percentage of live capacity, not an absolute share count -- see the
# module docstring for why an absolute count can never reach the bug this
# test exists to catch. Buys and sells are weighted in opposite directions,
# on top of each still covering the full 1-100 range uniformly:
#
# * A buy's percentage is weighted towards 90-100 because reaching a
#   near-zero balance needs a *run* of several successive "spend nearly all
#   of it" buys -- at a uniform 1-100 draw, that specific run is too rare to
#   show up reliably in only 25 examples.
# * A sell's percentage is weighted towards 1-15 because it is specifically a
#   *small* sale that a low-priced instrument's flat DP charge can dwarf: a
#   sell of a large chunk of a holding raises proceeds large enough to cover
#   the charge easily even from a near-zero cash balance.
_high_pct = st.one_of(
    st.integers(min_value=90, max_value=100),
    st.integers(min_value=90, max_value=100),
    st.integers(min_value=1, max_value=100),
)
_low_pct = st.one_of(
    st.integers(min_value=1, max_value=15),
    st.integers(min_value=1, max_value=15),
    st.integers(min_value=1, max_value=100),
)
_either = st.sampled_from([BIG, PENNY])
# A sell's instrument is weighted towards the low-priced one for the same
# reason its percentage is weighted low: a sell of the ₹1,250 instrument has
# large proceeds almost by construction and can never be the small sale this
# test needs, no matter how small a slice of the holding it asks for.
_mostly_penny = st.one_of(st.just(PENNY), st.just(PENNY), st.just(PENNY), _either)

# All four kinds still occur, but heavily skewed towards buying: driving cash
# down to where the flat DP charge matters takes a *run* of several buys in a
# row, and each non-buy action in the run's way makes that run geometrically
# less likely -- at an even 1-in-4 chance per kind, a five-buy run (needed to
# fund enough of the low-priced instrument to matter) shows up far too rarely
# to be reliable in only 25 examples. Every kind still occurs, so a sell can
# still oversell and a cancel can still release a reservation; buys just
# dominate the mix so a long enough run of them is a common event, not a
# freak one.
action = st.one_of(
    st.tuples(st.just(MARKET_BUY), _high_pct, _either),
    st.tuples(st.just(MARKET_BUY), _high_pct, _either),
    st.tuples(st.just(MARKET_BUY), _high_pct, _either),
    st.tuples(st.just(MARKET_BUY), _high_pct, _either),
    st.tuples(st.just(LIMIT_BUY_PENDING), _high_pct, _either),
    st.tuples(st.just(LIMIT_BUY_PENDING), _high_pct, _either),
    st.tuples(st.just(MARKET_SELL), _low_pct, _mostly_penny),
    st.tuples(st.just(MARKET_SELL), _low_pct, _mostly_penny),
    st.tuples(st.just(CANCEL_OLDEST), _low_pct, _either),
)

actions = st.lists(action, min_size=1, max_size=12)


def _buy_qty(pct: int, available_cash: Decimal, price: Decimal) -> Decimal:
    """Whole shares of `price` that `pct`% of `available_cash` affords.

    Deliberately ignores the cash buffer and charges that `cash_required`
    would add on top -- so a high `pct` routinely overshoots by a hair and
    gets rejected (a legitimate no-op), while anything that fits leaves
    roughly that buffer's share of `available_cash` behind. That leftover is
    what a following high-`pct` action converges towards zero, the same
    geometry as the reviewer's own greedy reproduction.
    """
    return ((Decimal(pct) * available_cash) / (Decimal(100) * price)).to_integral_value(
        rounding=ROUND_FLOOR
    )


def _sell_qty(pct: int, held_qty: Decimal) -> Decimal:
    """Linearly interpolate from "sell 1 share" (`pct=1`) to "sell everything
    held" (`pct=100`), rather than a straight percentage of `held_qty`.

    A straight percentage would make even the smallest `pct` sell a large
    absolute quantity once the holding itself is large -- and converging cash
    down to a few rupees by repeatedly buying the ₹2 instrument necessarily
    builds a holding in the hundreds. It is specifically a *small absolute*
    sale (a handful of shares, proceeds of a few rupees) that lets the flat DP
    charge dominate, so `pct` has to control the share count directly,
    independent of how large the holding has grown.
    """
    if held_qty <= 1:
        return Decimal("1") if held_qty >= 1 else Decimal("0")
    steps = ((Decimal(pct - 1) * (held_qty - 1)) / Decimal(99)).to_integral_value(
        rounding=ROUND_FLOOR
    )
    return Decimal("1") + steps


async def _request_for(
    db_session, kind: str, which: str, pct: int, instrument_id: int, portfolio_id: int
) -> OrderRequest:
    """Build the order request for a generated (kind, pct, which) action.

    The share count is derived here, against live state, from the generated
    percentage -- `CANCEL_OLDEST` never reaches here at all, it has no
    request of its own and acts on an existing order instead.
    """
    if kind == MARKET_SELL:
        held = await holding_qty(db_session, portfolio_id=portfolio_id, instrument_id=instrument_id)
        return OrderRequest(
            instrument_id=instrument_id,
            side=OrderSide.SELL,
            type=OrderType.MARKET,
            qty=_sell_qty(pct, held),
            limit_price=None,
            validity=Validity.DAY,
        )
    available = await ledger.balance(db_session, portfolio_id)
    if kind == MARKET_BUY:
        return OrderRequest(
            instrument_id=instrument_id,
            side=OrderSide.BUY,
            type=OrderType.MARKET,
            qty=_buy_qty(pct, available, PRICES[which]),
            limit_price=None,
            validity=Validity.DAY,
        )
    assert kind == LIMIT_BUY_PENDING
    limit_price = PENDING_LIMIT_PRICES[which]
    return OrderRequest(
        instrument_id=instrument_id,
        side=OrderSide.BUY,
        type=OrderType.LIMIT,
        qty=_buy_qty(pct, available, limit_price),
        limit_price=limit_price,
        validity=Validity.DAY,
    )


async def _cancel_oldest_pending(db_session, clock: FakeClock, portfolio_id: int) -> None:
    """Cancel the oldest still-pending order in this portfolio, or do nothing.

    Every order in one example shares a single `FakeClock` instant, so
    `placed_at` cannot distinguish "oldest" -- `Order.id`, an Identity column,
    reflects insertion order instead. This is instrument-agnostic: the oldest
    pending order is cancelled regardless of which of the two instruments it
    trades.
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
    is what makes invariant 3 a real check. This sums across both
    instruments at once -- cash is portfolio-wide, not per-instrument.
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
        # construction, not by accident -- and unlike the old fixed-price
        # version of this test, the ₹2.00 instrument's turnover really can
        # land on a rounding boundary, so this is no longer a formality.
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
    db_session, redis_client, sequence: list[tuple[str, int, str]]
) -> None:
    clock = FakeClock(OPEN)

    # A fresh portfolio and two fresh instruments per example, with genuinely
    # unique keys: hashing the action sequence would collide across examples
    # and trip the unique constraints on users.email and instruments.isin.
    unique = uuid4().hex[:8]
    user_portfolio = await make_portfolio(db_session, f"prop-{unique}@example.com")
    big = await make_instrument(
        db_session,
        symbol=f"SYM{unique}",
        isin=f"INE{unique}A",  # exactly 12 characters, matching the isin column width
    )
    penny = await make_instrument(
        db_session,
        symbol=f"PEN{unique}",
        isin=f"INE{unique}B",
    )
    instruments = {BIG: big, PENNY: penny}
    store = TickStore(redis_client, clock)
    await store.publish(
        [
            Quote(
                instrument_id=instruments[which].id,
                last_price=PRICES[which],
                close_price=PRICES[which],
                volume=None,
                ts=OPEN,
                source="upstox_ws",
                mode="live",
            )
            for which in (BIG, PENNY)
        ]
    )
    for which in (BIG, PENNY):
        db_session.add(
            CandleDaily(
                instrument_id=instruments[which].id,
                trade_date=date(2026, 9, 25),
                open=PRICES[which],
                high=PRICES[which],
                low=PRICES[which],
                close=PRICES[which],
                prev_close=PRICES[which],
                volume=1_000_000,
                turnover=PRICES[which] * 1_000_000,
                source="nse_bhavcopy",
            )
        )
    await db_session.flush()
    sessions = NseSessions(TradingCalendar([]))

    for kind, pct, which in sequence:
        if kind == CANCEL_OLDEST:
            await _cancel_oldest_pending(db_session, clock, user_portfolio.id)
        else:
            request = await _request_for(
                db_session, kind, which, pct, instruments[which].id, user_portfolio.id
            )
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

    # Invariant 2: each instrument's holding equals the fills that made it.
    rows = (
        await db_session.execute(
            select(Order.instrument_id, Order.side, Fill.qty)
            .join(Fill, Fill.order_id == Order.id)
            .where(Order.portfolio_id == user_portfolio.id)
        )
    ).all()
    net_qty: dict[int, Decimal] = {big.id: Decimal("0"), penny.id: Decimal("0")}
    for instrument_id, side, filled_qty in rows:
        delta = Decimal(filled_qty) if side == OrderSide.BUY else -Decimal(filled_qty)
        net_qty[instrument_id] += delta
    held_by_instrument: dict[int, Decimal] = {}
    for instrument_id, expected in net_qty.items():
        holding = await holding_for(
            db_session, portfolio_id=user_portfolio.id, instrument_id=instrument_id
        )
        held = holding.qty if holding is not None else Decimal("0")
        assert held == expected
        held_by_instrument[instrument_id] = held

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
    assert all(qty >= 0 for qty in held_by_instrument.values())
