"""The trading HTTP API: portfolios, orders, fills and holdings.

Every mutating route (`POST /portfolios`, `POST /portfolios/{id}/reset`,
`POST /orders`, `POST /orders/{id}/cancel`) requires `require_csrf`, not just
a session -- this is a cookie-authenticated API, so a route that only checks
`Authed` would let a page on another origin place trades in a logged-in
user's account by riding the session cookie alone. Read routes only need
`Authed`.

Domain errors (`PortfolioNotFound`, `NotYourPortfolio`, `OrderRejected`,
`OrderNotCancellable`, ...) need no per-route handling: `DomainError` already
carries its own `status_code` and `code`, and one handler in `api/errors.py`
turns any of them into the right response.
"""

from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.accounts.service import SessionContext
from paperbull.api.deps import Authed, ClockDep, DbSession, TickStoreDep, require_csrf
from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.instruments.service import InstrumentsService
from paperbull.market_data.live.store import TickStore
from paperbull.market_data.sessions import AssetClass, sessions_for
from paperbull.trading import holdings as holdings_module
from paperbull.trading import ledger
from paperbull.trading import orders as orders_module
from paperbull.trading import portfolios as portfolios_module
from paperbull.trading.errors import OrderNotFound
from paperbull.trading.models import Fill, Order, Portfolio
from paperbull.trading.validation import OrderRequest

router = APIRouter(tags=["trading"])

_PAISE = Decimal("0.01")
_PRICE = Decimal("0.0001")


class PortfolioIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)


class PortfolioOut(BaseModel):
    id: int
    name: str
    kind: str
    status: str
    starting_capital: Decimal
    cash: Decimal
    created_at: datetime


class HoldingOut(BaseModel):
    instrument_id: int
    symbol: str
    qty: Decimal
    avg_cost: Decimal
    realised_pnl: Decimal
    last_price: Decimal | None
    market_value: Decimal | None
    unrealised_pnl: Decimal | None
    opened_at: datetime


class OrderOut(BaseModel):
    id: int
    instrument_id: int
    symbol: str
    side: str
    type: str
    qty: Decimal
    limit_price: Decimal | None
    validity: str
    status: str
    reserved_amount: Decimal | None
    rejection_reason: str | None
    placed_at: datetime
    expires_at: datetime | None


class FillOut(BaseModel):
    order_id: int
    qty: Decimal
    price: Decimal
    charges: dict[str, Decimal]
    charges_total: Decimal
    data_quality: str
    filled_at: datetime


class OrderIn(BaseModel):
    portfolio_id: int
    instrument_id: int
    side: Literal["buy", "sell"]
    type: Literal["market", "limit"]
    qty: Decimal = Field(gt=0)
    limit_price: Decimal | None = None
    validity: Literal["DAY", "GTC"] = "DAY"


class PlaceOrderOut(BaseModel):
    order: OrderOut
    fill: FillOut | None
    warnings: list[str]


async def _portfolio_out(db: AsyncSession, portfolio: Portfolio) -> PortfolioOut:
    cash = await ledger.balance(db, portfolio.id)
    return PortfolioOut(
        id=portfolio.id,
        name=portfolio.name,
        kind=portfolio.kind,
        status=portfolio.status,
        starting_capital=portfolio.starting_capital,
        cash=cash,
        created_at=portfolio.created_at,
    )


def _order_out_with_symbol(order: Order, symbol: str) -> OrderOut:
    return OrderOut(
        id=order.id,
        instrument_id=order.instrument_id,
        symbol=symbol,
        side=order.side,
        type=order.type,
        qty=order.qty,
        limit_price=order.limit_price,
        validity=order.validity,
        status=order.status,
        reserved_amount=order.reserved_amount,
        rejection_reason=order.rejection_reason,
        placed_at=order.placed_at,
        expires_at=order.expires_at,
    )


async def _order_out(db: AsyncSession, order: Order) -> OrderOut:
    """Join the instrument for its symbol.

    `db.get` checks the session's identity map before issuing a query, so on
    the `POST /orders` path -- where the instrument was already loaded once
    by `place_order` on this same session -- this costs nothing extra.
    """
    instrument = await db.get(Instrument, order.instrument_id)
    return _order_out_with_symbol(order, instrument.symbol if instrument is not None else "")


def _fill_out(fill: Fill) -> FillOut:
    return FillOut(
        order_id=fill.order_id,
        qty=fill.qty,
        price=fill.price,
        charges={component: Decimal(amount) for component, amount in fill.charges.items()},
        charges_total=fill.charges_total,
        data_quality=fill.data_quality,
        filled_at=fill.filled_at,
    )


async def _holdings_out(db: AsyncSession, store: TickStore, portfolio_id: int) -> list[HoldingOut]:
    rows = await holdings_module.list_holdings(db, portfolio_id)
    if not rows:
        return []
    instrument_ids = [h.instrument_id for h in rows]
    instruments = await db.scalars(select(Instrument).where(Instrument.id.in_(instrument_ids)))
    symbols = {inst.id: inst.symbol for inst in instruments}
    # One round trip to the tick store for every held instrument, not one per row.
    quotes = await store.get_many(instrument_ids)

    out = []
    for holding in rows:
        quote = quotes.get(holding.instrument_id)
        # A missing price is not a zero price: market value and unrealised
        # P&L stay None along with it rather than silently reporting zero.
        last_price = quote.last_price.quantize(_PRICE) if quote is not None else None
        market_value = (
            (holding.qty * last_price).quantize(_PAISE, rounding=ROUND_HALF_UP)
            if last_price is not None
            else None
        )
        unrealised_pnl = (
            ((last_price - holding.avg_cost) * holding.qty).quantize(_PAISE, rounding=ROUND_HALF_UP)
            if last_price is not None
            else None
        )
        out.append(
            HoldingOut(
                instrument_id=holding.instrument_id,
                symbol=symbols.get(holding.instrument_id, ""),
                qty=holding.qty,
                avg_cost=holding.avg_cost,
                realised_pnl=holding.realised_pnl,
                last_price=last_price,
                market_value=market_value,
                unrealised_pnl=unrealised_pnl,
                opened_at=holding.opened_at,
            )
        )
    return out


@router.post("/portfolios", status_code=201)
async def create_portfolio(
    body: PortfolioIn,
    db: DbSession,
    clock: ClockDep,
    ctx: Annotated[SessionContext, Depends(require_csrf)],
) -> PortfolioOut:
    """Create a new practice portfolio funded with the standard ₹10 lakh starting capital."""
    portfolio = await portfolios_module.create_portfolio(
        db, clock, user_id=ctx.user.id, name=body.name
    )
    return await _portfolio_out(db, portfolio)


@router.get("/portfolios")
async def list_portfolios(db: DbSession, ctx: Authed) -> list[PortfolioOut]:
    rows = await portfolios_module.list_portfolios(db, ctx.user.id)
    return [await _portfolio_out(db, row) for row in rows]


@router.get("/portfolios/{portfolio_id}")
async def get_portfolio(portfolio_id: int, db: DbSession, ctx: Authed) -> PortfolioOut:
    portfolio = await portfolios_module.get_portfolio(db, portfolio_id, user_id=ctx.user.id)
    return await _portfolio_out(db, portfolio)


@router.post("/portfolios/{portfolio_id}/reset", status_code=201)
async def reset_portfolio(
    portfolio_id: int,
    db: DbSession,
    clock: ClockDep,
    ctx: Annotated[SessionContext, Depends(require_csrf)],
) -> PortfolioOut:
    """Archive this portfolio (read-only from now on) and hand back a freshly funded one."""
    portfolio = await portfolios_module.get_portfolio(db, portfolio_id, user_id=ctx.user.id)
    fresh = await portfolios_module.reset_portfolio(db, clock, portfolio)
    return await _portfolio_out(db, fresh)


@router.get("/portfolios/{portfolio_id}/holdings")
async def get_holdings(
    portfolio_id: int, db: DbSession, store: TickStoreDep, ctx: Authed
) -> list[HoldingOut]:
    portfolio = await portfolios_module.get_portfolio(db, portfolio_id, user_id=ctx.user.id)
    return await _holdings_out(db, store, portfolio.id)


@router.get("/portfolios/{portfolio_id}/orders")
async def get_orders(
    portfolio_id: int,
    db: DbSession,
    ctx: Authed,
    status: Annotated[
        Literal["pending", "filled", "cancelled", "rejected", "expired"] | None, Query()
    ] = None,
) -> list[OrderOut]:
    portfolio = await portfolios_module.get_portfolio(db, portfolio_id, user_id=ctx.user.id)
    statement = (
        select(Order, Instrument.symbol)
        .join(Instrument, Instrument.id == Order.instrument_id)
        .where(Order.portfolio_id == portfolio.id)
        .order_by(Order.placed_at.desc())
    )
    if status is not None:
        statement = statement.where(Order.status == status)
    rows = await db.execute(statement)
    return [_order_out_with_symbol(order, symbol) for order, symbol in rows]


@router.get("/portfolios/{portfolio_id}/fills")
async def get_fills(portfolio_id: int, db: DbSession, ctx: Authed) -> list[FillOut]:
    portfolio = await portfolios_module.get_portfolio(db, portfolio_id, user_id=ctx.user.id)
    rows = await db.scalars(
        select(Fill)
        .join(Order, Order.id == Fill.order_id)
        .where(Order.portfolio_id == portfolio.id)
        .order_by(Fill.filled_at.desc())
    )
    return [_fill_out(fill) for fill in rows]


@router.post("/orders", status_code=201)
async def create_order(
    body: OrderIn,
    db: DbSession,
    clock: ClockDep,
    store: TickStoreDep,
    ctx: Annotated[SessionContext, Depends(require_csrf)],
) -> PlaceOrderOut:
    """Place an order.

    An order that cannot fill immediately is accepted and left pending. In
    this milestone nothing fills a pending order: session-open fills and
    stop-loss/target trigger evaluation arrive in the next milestone.
    """
    portfolio = await portfolios_module.get_portfolio(db, body.portfolio_id, user_id=ctx.user.id)
    # Sessions are looked up from the instrument's own asset class -- not
    # hard-coded to NSE equity -- so a future asset class needs no change
    # here. `db.get` below is a no-op query once `place_order` (on the same
    # session) has already loaded this instrument.
    instrument = await InstrumentsService(db, clock).get(body.instrument_id)
    asset_class = instrument.asset_class if instrument is not None else AssetClass.NSE_EQUITY
    sessions = await sessions_for(asset_class, db)
    # Register interest before placing, exactly as the quote endpoints do, so
    # the streamer subscribes to something the user just traded even if the
    # order ends up rejected.
    await store.register_interest([body.instrument_id])
    placed = await orders_module.place_order(
        db,
        clock,
        store,
        portfolio=portfolio,
        request=OrderRequest(
            instrument_id=body.instrument_id,
            side=body.side,
            type=body.type,
            qty=body.qty,
            limit_price=body.limit_price,
            validity=body.validity,
        ),
        sessions=sessions,
    )
    return PlaceOrderOut(
        order=await _order_out(db, placed.order),
        fill=_fill_out(placed.fill) if placed.fill else None,
        warnings=placed.warnings,
    )


@router.post("/orders/{order_id}/cancel")
async def cancel_order(
    order_id: int,
    db: DbSession,
    clock: ClockDep,
    ctx: Annotated[SessionContext, Depends(require_csrf)],
) -> OrderOut:
    order = await db.get(Order, order_id)
    if order is None:
        raise OrderNotFound(f"No order with id {order_id}")
    # Ownership is checked on the order's own portfolio, never on a
    # caller-supplied id, and before the order is touched.
    await portfolios_module.get_portfolio(db, order.portfolio_id, user_id=ctx.user.id)
    cancelled = await orders_module.cancel_order(db, clock, order=order)
    return await _order_out(db, cancelled)
