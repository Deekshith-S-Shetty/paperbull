"""What an order would cost, computed once and used twice.

The order ticket has to show an estimated price, a charge breakdown and a cash
requirement before anything is placed. Computing that on the client would mean a
second implementation of seven charge components, the slippage formula, tick
alignment and the 0.5% buffer -- and the first rate change would make the screen
lie about what a trade costs. So the arithmetic lives here, and both
`POST /orders/preview` and `place_order` call it.

This function reads and validates; it writes nothing and takes no locks. The
caller that intends to *place* the order locks the portfolio row first and
only calls this afterwards, so the balance and holding reads below run under
that lock -- a quote used for a placement is computed under the same lock as
the placement. `quote_order` itself only ever reads `portfolio.id`, never a
field that could be stale, so it does not matter that the object passed in
need not be the freshly locked one.
"""

from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.candles.queries import average_daily_traded
from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.instruments.successions import successor_of
from paperbull.market_data.live.store import TickStore
from paperbull.market_data.sessions import MarketSessions
from paperbull.platform.clock import IST, Clock
from paperbull.trading import fills as fills_module
from paperbull.trading import holdings as holdings_module
from paperbull.trading import ledger
from paperbull.trading.charge_repository import rates_for
from paperbull.trading.charges import ChargeBreakdown, ChargeRates, charge_breakdown
from paperbull.trading.enums import OrderSide, OrderType
from paperbull.trading.errors import OrderRejected
from paperbull.trading.models import Portfolio
from paperbull.trading.pricing import apply_slippage, reference_quote, slippage_fraction
from paperbull.trading.validation import OrderContext, OrderRequest, cash_required, validate

_PAISE = Decimal("0.01")


@dataclass(frozen=True)
class OrderQuote:
    reference_price: Decimal
    estimated_price: Decimal
    worst_case_price: Decimal
    slippage_fraction: Decimal
    charges: ChargeBreakdown
    cash_required: Decimal
    # Signed effect on cash if this order fills at the quoted price: negative
    # when cash leaves the account (a buy), positive when it arrives (a sell).
    # `cash_required` is a buy-only quantity -- it carries the reservation's
    # slippage buffer -- so a screen that renders it for a sell tells a seller
    # they need six figures of cash in order to *receive* six figures of cash.
    # This is the figure a user is shown; `cash_required` stays the figure a
    # reservation and its validation agree on.
    net_cash_effect: Decimal
    available_cash: Decimal
    holding_qty: Decimal
    data_quality: str
    market_open: bool
    fills_now: bool
    warnings: list[str]
    rates: ChargeRates


def _crossed(side: str, reference: Decimal, limit: Decimal) -> bool:
    return reference <= limit if side == OrderSide.BUY else reference >= limit


async def quote_order(
    session: AsyncSession,
    clock: Clock,
    store: TickStore,
    *,
    portfolio: Portfolio,
    instrument: Instrument,
    request: OrderRequest,
    sessions: MarketSessions,
    now: datetime | None = None,
) -> OrderQuote:
    # `place_order` passes its own `now` so that `placed_at`/`expires_at` and
    # everything this function reads (the trading date, whether the market is
    # open) come from one instant, not two separate `clock.now()` reads that a
    # real clock could straddle a session boundary or midnight between. The
    # preview endpoint has no second reading to agree with, so it omits `now`
    # and this just asks the clock itself.
    if now is None:
        now = clock.now()
    as_of = now.astimezone(IST).date()

    quote = await reference_quote(session, store, instrument.id, as_of=as_of)
    if quote is None:
        raise OrderRejected(f"No price available for {instrument.symbol} yet.")

    traded = await average_daily_traded(session, instrument.id, as_of)
    adtv = traded.turnover if traded else None
    adv = traded.volume if traded else None

    is_market = request.type == OrderType.MARKET
    fraction = slippage_fraction(request.qty * quote.price, adtv) if is_market else Decimal(0)
    estimated_price = apply_slippage(
        side=request.side,
        reference=quote.price,
        fraction=fraction,
        tick=instrument.tick_size_rupees,
    )

    # A limit order can never execute worse than its limit, so that is the price
    # a reservation and an affordability check must assume (M2a Task 9).
    worst_case_price = estimated_price
    if request.limit_price is not None:
        worst_case_price = (
            min(estimated_price, request.limit_price)
            if request.side == OrderSide.BUY
            else max(estimated_price, request.limit_price)
        )

    rates = await rates_for(session, as_of)
    held = await holdings_module.holding_qty(
        session, portfolio_id=portfolio.id, instrument_id=instrument.id
    )
    available = await ledger.balance(session, portfolio.id)
    market_open = sessions.is_open(now)

    # Ask the same authority the fill will: the depository charge is once per
    # scrip per day, so assuming it always applies would overstate a second
    # same-day sale and refuse a sale the fill would make.
    turnover = (request.qty * worst_case_price).quantize(_PAISE, rounding=ROUND_HALF_UP)
    charges = charge_breakdown(
        side=request.side,
        turnover=turnover,
        rates=rates,
        dp_applies=request.side == OrderSide.SELL
        and await fills_module.dp_charge_applies(
            session, portfolio_id=portfolio.id, instrument_id=instrument.id, on=as_of
        ),
    )

    # Signed effect on cash if this order fills at the quoted price: negative
    # when cash leaves the account, positive when it arrives. Reuses `turnover`
    # exactly as computed above for the charge breakdown -- a second rounding
    # rule here would risk this figure and the charges it nets against
    # disagreeing on a paise. The sell case can legitimately come out
    # negative (a small sale where the flat DP charge exceeds the proceeds);
    # that must stay representable, not be clamped to zero.
    net_cash_effect = (
        -(turnover + charges.total) if request.side == OrderSide.BUY else turnover - charges.total
    )

    successor_id = await successor_of(session, instrument.id, on=as_of)
    successor_isin = (
        None
        if successor_id is None
        else await session.scalar(select(Instrument.isin).where(Instrument.id == successor_id))
    )

    warnings = validate(
        request,
        OrderContext(
            instrument=instrument,
            market_open=market_open,
            holding_qty=held,
            available_cash=available,
            estimated_price=worst_case_price,
            estimated_charges=charges.total,
            adv_20d=adv,
            successor_isin=successor_isin,
        ),
    )

    # Crossing is a question about the market -- did the raw reference clear
    # the limit -- not about the price the order ends up paying, so it stays
    # on `quote.price` even though the fill itself books at `worst_case_price`.
    # Swapping in `worst_case_price` here would not merely compare a different
    # price, it would be tautological: that value is `min`/`max`-clamped to the
    # limit a few lines above, so it clears the limit by construction and every
    # limit order would report as crossed.
    #
    # `request.limit_price is not None` is checked explicitly rather than
    # defaulting a missing limit to zero: `validate()` only rejects a
    # mismatched type/limit_price for `market` and `limit` specifically, so a
    # request whose `type` is neither carries no limit at all and must not be
    # treated as one that has already crossed -- for a sell, "cleared a limit
    # of zero" is true of any positive price, which would claim an immediate,
    # unprotected fill that nothing validated.
    fills_now = market_open and (
        is_market
        or (
            request.limit_price is not None
            and _crossed(request.side, quote.price, request.limit_price)
        )
    )

    return OrderQuote(
        reference_price=quote.price,
        estimated_price=estimated_price,
        worst_case_price=worst_case_price,
        slippage_fraction=fraction,
        charges=charges,
        cash_required=cash_required(request.qty, worst_case_price, charges.total),
        net_cash_effect=net_cash_effect,
        available_cash=available,
        holding_qty=held,
        data_quality=quote.data_quality,
        market_open=market_open,
        fills_now=fills_now,
        warnings=warnings,
        rates=rates,
    )
