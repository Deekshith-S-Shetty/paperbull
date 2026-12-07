"""Order validation: the gate between a user's intent and the engine.

Hard rules raise `OrderRejected` with a message the user can act on. Legal
but risky situations (trade-to-trade, surveillance flags, oversized orders,
a closed market) return warnings instead -- warnings never block.

Circuit-band validation is deliberately absent: this project ingests no
circuit data from any source, so there is nothing to check a limit price
against. See the plan's Verified facts and the deferred-items note.
"""

from collections.abc import Callable
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.sessions import AssetClass
from paperbull.trading.enums import OrderSide, OrderType, Validity
from paperbull.trading.errors import OrderRejected
from paperbull.trading.pricing import LARGE_ORDER_ADV_SHARE, is_large_order

CASH_BUFFER = Decimal("0.005")  # Section 4.1 slippage buffer on the cash check
_PAISE = Decimal("0.01")


@dataclass(frozen=True)
class OrderRequest:
    instrument_id: int
    side: str
    type: str
    qty: Decimal
    limit_price: Decimal | None
    validity: str


@dataclass(frozen=True)
class OrderContext:
    instrument: Instrument
    market_open: bool
    holding_qty: Decimal
    available_cash: Decimal
    estimated_price: Decimal
    estimated_charges: Decimal
    adv_20d: int | None
    # The ISIN this listing now trades under, when an active succession
    # (ISIN-successions Task 4) has superseded it; `None` for a live listing.
    # Resolved by `quote_order` through `market_data`'s `successor_of`.
    successor_isin: str | None = None


def _equity_quantity_problem(qty: Decimal) -> str | None:
    if qty <= 0:
        return "Quantity must be at least 1 share."
    if qty != qty.to_integral_value():
        return "NSE equities trade in whole shares -- use a whole number."
    return None


# Quantity rules per asset class. An asset class absent from this map is
# rejected outright rather than falling through to equity validation -- that
# is what stops a future fractional instrument (e.g. crypto) from silently
# inheriting whole-share semantics.
_QUANTITY_RULES: dict[str, Callable[[Decimal], str | None]] = {
    AssetClass.NSE_EQUITY: _equity_quantity_problem,
}


def cash_required(qty: Decimal, price: Decimal, charges: Decimal) -> Decimal:
    """Cash a buy must reserve: order value plus a slippage buffer, plus charges.

    Shared by validation and by whatever later reserves cash for a pending
    order -- the two must never compute this differently, or a reservation
    and its validation would disagree on how much an order needs.
    """
    return (qty * price * (Decimal(1) + CASH_BUFFER) + charges).quantize(
        _PAISE, rounding=ROUND_HALF_UP
    )


def validate(request: OrderRequest, ctx: OrderContext) -> list[str]:
    """Raise `OrderRejected` on the first hard failure; otherwise return warnings.

    Checks are ordered so the more fundamental problem is reported first:
    can we trade this instrument/quantity at all, is the order well-formed,
    is the instrument tradeable right now, then the side-specific checks
    (no shorting, cash on buys). Only after every hard rule passes do we
    collect warnings.
    """
    instrument = ctx.instrument

    if instrument.asset_class == AssetClass.NSE_INDEX:
        # An index publishes levels, not a tradable unit -- there is no
        # quantity rule to look up and never will be, so this is checked
        # before (and separately from) the _QUANTITY_RULES lookup below.
        # That lookup's own message ("...yet.") is for an asset class that
        # might one day gain trading support (crypto); an index never will,
        # so it gets its own permanent refusal instead of borrowing that
        # wording. Section 4.5 puts facts about an instrument where the
        # engine reads them -- the same place the "not sellable" rule for a
        # suspended instrument lives, a few lines below.
        raise OrderRejected(f"{instrument.symbol} cannot be traded: it is an index.")

    if ctx.successor_isin is not None:
        # A superseded listing (ISIN-successions S-E): NSE moved the company to
        # a new ISIN and this one will never print again, so an order here
        # could only rest on a dead price. Both sides are refused -- a holder
        # is moved to the current listing by the engine, and sells there.
        # Checked before everything but the index rule, because nothing else
        # about the order matters once the listing itself is gone.
        raise OrderRejected(
            f"{instrument.symbol} now trades under ISIN {ctx.successor_isin}; "
            "trade the current listing."
        )

    quantity_rule = _QUANTITY_RULES.get(instrument.asset_class)
    if quantity_rule is None:
        raise OrderRejected(f"PaperBull cannot trade {instrument.asset_class} yet.")
    quantity_problem = quantity_rule(request.qty)
    if quantity_problem is not None:
        raise OrderRejected(quantity_problem)

    if request.validity not in (Validity.DAY, Validity.GTC):
        raise OrderRejected(f"Unsupported validity {request.validity!r} -- use DAY or GTC.")

    if request.type == OrderType.MARKET and request.limit_price is not None:
        raise OrderRejected("A market order cannot carry a limit price.")
    if request.type == OrderType.LIMIT and request.limit_price is None:
        raise OrderRejected("A limit order needs a limit price.")

    if instrument.is_suspended:
        raise OrderRejected(f"{instrument.symbol} is suspended from trading.")

    if request.type == OrderType.LIMIT:
        limit_price = request.limit_price
        assert limit_price is not None  # guarded above
        if limit_price <= 0:
            raise OrderRejected("Limit price must be greater than zero.")
        tick = instrument.tick_size_rupees
        if tick is not None and tick > 0 and (limit_price % tick) != 0:
            raise OrderRejected(
                f"Limit price ₹{limit_price} is not a multiple of the "
                f"₹{tick} tick size for {instrument.symbol}."
            )

    if request.side == OrderSide.SELL and request.qty > ctx.holding_qty:
        raise OrderRejected(
            f"You hold {ctx.holding_qty:g} {instrument.symbol}; "
            f"cannot sell {request.qty:g} -- short selling is not supported."
        )

    if request.side == OrderSide.BUY:
        needed = cash_required(request.qty, ctx.estimated_price, ctx.estimated_charges)
        if ctx.available_cash < needed:
            shortfall = (needed - ctx.available_cash).quantize(_PAISE, rounding=ROUND_HALF_UP)
            raise OrderRejected(
                f"Not enough cash for this order: ₹{needed} needed, "
                f"₹{ctx.available_cash} available (short by ₹{shortfall})."
            )
    else:
        # A sale is not automatically affordable. Its net effect on cash is
        # proceeds *minus* charges, and the depository charge is a flat ₹15.34
        # per scrip on any day you sell it -- so a small sale of a cheap scrip
        # costs more than it raises, and with little cash on hand it would
        # overdraw the portfolio. Nothing in the database would catch that,
        # because cash is the running sum of the ledger rather than a column.
        proceeds = (request.qty * ctx.estimated_price).quantize(_PAISE, rounding=ROUND_HALF_UP)
        if ctx.available_cash + proceeds < ctx.estimated_charges:
            shortfall = (ctx.estimated_charges - ctx.available_cash - proceeds).quantize(
                _PAISE, rounding=ROUND_HALF_UP
            )
            raise OrderRejected(
                f"The charges on this sale come to ₹{ctx.estimated_charges}, more than the "
                f"₹{proceeds} it raises, and there is only ₹{ctx.available_cash} of cash to "
                f"cover the difference (short by ₹{shortfall}). The ₹15.34 depository charge "
                f"applies once per scrip on any day you sell it."
            )

    warnings: list[str] = []
    if instrument.is_t2t:
        warnings.append(
            f"{instrument.symbol} is in the trade-to-trade segment: "
            "intraday squaring-off is not allowed."
        )
    if instrument.is_sme:
        warnings.append(f"{instrument.symbol} is an SME listing and can be thinly traded.")
    if instrument.surveillance:
        warnings.append(f"{instrument.symbol} is under {instrument.surveillance} surveillance.")
    if is_large_order(request.qty, ctx.adv_20d):
        share_pct = LARGE_ORDER_ADV_SHARE * 100
        warnings.append(
            f"This order is more than {share_pct:g}% of the 20-day average daily volume; "
            "a real fill would likely move the price."
        )
    if not ctx.market_open:
        warnings.append(
            "The market is closed -- this order will stay pending until the next session opens."
        )
    return warnings
