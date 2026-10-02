"""What an order would cost, computed once and used twice.

The order ticket has to show an estimated price, a charge breakdown and a cash
requirement before anything is placed. Computing that on the client would mean a
second implementation of seven charge components, the slippage formula, tick
alignment and the 0.5% buffer -- and the first rate change would make the screen
lie about what a trade costs. So the arithmetic lives here, and both
`POST /orders/preview` and `place_order` call it.

This function reads and validates; it writes nothing and takes no locks. The
caller that intends to *place* the order takes the portfolio lock first and
passes the locked portfolio in, so a quote used for a placement is computed
under the same lock as the placement.
"""

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.candles.queries import average_daily_traded
from paperbull.market_data.instruments.models import Instrument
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
) -> OrderQuote:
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
        ),
    )

    fills_now = market_open and (
        is_market or _crossed(request.side, quote.price, request.limit_price or Decimal(0))
    )

    return OrderQuote(
        reference_price=quote.price,
        estimated_price=estimated_price,
        worst_case_price=worst_case_price,
        slippage_fraction=fraction,
        charges=charges,
        cash_required=cash_required(request.qty, worst_case_price, charges.total),
        available_cash=available,
        holding_qty=held,
        data_quality=quote.data_quality,
        market_open=market_open,
        fills_now=fills_now,
        warnings=warnings,
        rates=rates,
    )
