"""The price a session opened at, and which queued orders that price fills.

`pricing.reference_quote` answers "what is this worth now". Sections 4.2 and
4.3 both fill specifically *at the open*, which is a different question: a
fact about the first minute of a session rather than about the latest tick.
Keeping it in its own module is what stops a later caller reaching for the
convenient function instead of the correct one.
"""

from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.candles.models import CandleDaily, CandleMinute
from paperbull.market_data.sessions import MarketSessions
from paperbull.trading.enums import DataQuality, OrderSide, OrderType
from paperbull.trading.models import Order

_PRICE = Decimal("0.0001")


@dataclass(frozen=True)
class OpeningPrice:
    price: Decimal
    data_quality: str


async def opening_price(
    session: AsyncSession, instrument_id: int, *, day: date, sessions: MarketSessions
) -> OpeningPrice | None:
    """The price `instrument_id` opened at on `day`, or `None` with no data at all.

    The opening price comes from the first `candles_1m` bar of the session,
    whose `open` is the first tick the streamer saw -- falling back to
    `CandleDaily.open` for the day when no minute bar exists (a token-less
    deployment, or a backfilled day). It is never `DataQuality.LIVE`: by the
    time anything reads it, it describes a moment that has already passed.
    """
    bounds = sessions.session_bounds(day)
    if bounds is None:
        return None
    opens_at, closes_at = bounds
    # The *first* bar of the session, by timestamp -- not the latest, and not
    # one from before the opening bell (a pre-open auction print would answer
    # a different question than "where did trading start").
    first = await session.scalar(
        select(CandleMinute.open)
        .where(
            CandleMinute.instrument_id == instrument_id,
            CandleMinute.ts >= opens_at,
            CandleMinute.ts < closes_at,
        )
        .order_by(CandleMinute.ts)
        .limit(1)
    )
    if first is not None:
        return OpeningPrice(
            price=Decimal(first).quantize(_PRICE, rounding=ROUND_HALF_UP),
            data_quality=DataQuality.DELAYED,
        )
    daily = await session.scalar(
        select(CandleDaily.open).where(
            CandleDaily.instrument_id == instrument_id, CandleDaily.trade_date == day
        )
    )
    if daily is None:
        return None
    return OpeningPrice(
        price=Decimal(daily).quantize(_PRICE, rounding=ROUND_HALF_UP),
        data_quality=DataQuality.DELAYED,
    )


def fills_at_open(order: Order, open_price: Decimal) -> bool:
    """Section 4.2, for an order that was already pending when the session opened.

    A market order fills at whatever the session opened at -- that is what
    queueing it meant. This function only answers *whether* it fills, not
    *at what price*: a market fill still owes slippage (0.05% + 10% x order
    value / ADTV, capped at 3%) applied downstream at the fill step, while a
    limit fill owes none. Mixing that calculation in here would make this
    module answer two questions at once.

    A limit order fills only if the open is already on the right side of its
    limit; if it is not, the order stays pending and the tick path can still
    pick it up later in the session if the price comes to it.

    `open_price` is expected already quantized (as `opening_price` returns
    it) -- this function trusts its caller rather than re-quantizing, so it
    never compares a quantized limit against an unquantized reference.

    An unrecognised `type` or `side` raises rather than guessing: both are
    validated at order placement, so a bad value here is a corrupted row,
    and there is no safe default to fall back on -- only a guess that risks
    a silently mispriced fill, the exact failure mode `pricing.apply_slippage`
    was closed against one commit earlier in this file's neighbour. A
    missing `limit_price` on a limit order is deliberately *not* one of
    these: it has an unambiguous safe answer ("stay pending"), where an
    unrecognised type/side has none. The blast radius differs too -- this
    function runs in a loop over every pending order in a portfolio, so
    raising on one corrupt row here would stop every *other* order in that
    sweep from filling this session, which is worse than the silent default
    this leaves in place. The caller guards per order instead of this
    function doing it (specified for the next task).
    """
    if order.type == OrderType.MARKET:
        return True
    if order.type != OrderType.LIMIT:
        raise ValueError(f"fills_at_open: unknown order type {order.type!r}")
    limit = order.limit_price
    if limit is None:
        # A limit order with no limit is not something validation permits, so
        # reaching this is a corrupt row rather than a price question.
        # Refusing to fill is the safe answer: it leaves the order visible
        # and pending instead of filling it at a price nobody specified.
        return False
    if order.side == OrderSide.BUY:
        return open_price <= limit
    if order.side == OrderSide.SELL:
        return open_price >= limit
    raise ValueError(f"fills_at_open: unknown order side {order.side!r}")


def crosses(order: Order, ltp: Decimal) -> bool:
    """Section 4.2, for a limit order still pending after the session opened.

    The intraday twin of `fills_at_open`, with the identical comparison --
    `ltp <= limit` for a buy, `ltp >= limit` for a sell -- and deliberately
    a separate function rather than one `price`-taking function the two
    share. `fills_at_open` is asked about the *session's opening price*, a
    fact about the first minute of a session that exists exactly once;
    `crosses` is asked about *a tick*, which exists every few seconds, live
    or delayed, for as long as the order stays pending. Collapsing the two
    into one signature would make every call site pass a bare `price` and
    lose that distinction -- a caller could pass an opening price here, or a
    tick to `fills_at_open`, and nothing in either function's signature
    would say so.

    Only a LIMIT order can "cross" like this at all: a market order was
    always going to fill immediately, either at placement (the market was
    open) or at the next session's open (`fill_at_session_open`, above) --
    it never has a limit for a later tick to compare against. The caller
    (`fill_crossing_limits`, sweeps.py) only ever queries for PENDING LIMIT
    orders, so reaching here with anything else is a corrupted row, not a
    price question, and this raises for the same reason `fills_at_open`
    raises on an unrecognised type: there is no safe default to guess at,
    and the caller's own per-order `try` (mirroring `fill_at_session_open`'s,
    for the same reason: a corrupt `side` must not abort every *other*
    order's intraday check) is what turns this into a skipped row rather
    than a dead sweep.

    `ltp` is expected already quantized to `_PRICE`, exactly as `open_price`
    is expected quantized when it reaches `fills_at_open` -- this function
    trusts its caller rather than re-quantizing.
    """
    if order.type != OrderType.LIMIT:
        raise ValueError(f"crosses: unknown order type {order.type!r}")
    limit = order.limit_price
    if limit is None:
        # Same unreachable-in-practice case `fills_at_open` guards: validated
        # out at placement, so this is a corrupted row. Refusing to cross
        # (not raising) is the same safe answer for the same reason -- it
        # leaves the order visible and pending rather than crossing it
        # against a limit nobody specified.
        return False
    if order.side == OrderSide.BUY:
        return ltp <= limit
    if order.side == OrderSide.SELL:
        return ltp >= limit
    raise ValueError(f"crosses: unknown order side {order.side!r}")
