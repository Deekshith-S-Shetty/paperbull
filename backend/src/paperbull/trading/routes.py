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

from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.accounts.service import SessionContext
from paperbull.api.deps import Authed, ClockDep, DbSession, RedisDep, TickStoreDep, require_csrf
from paperbull.market_data.errors import InstrumentNotFound, InvalidDateRange
from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.instruments.service import InstrumentsService
from paperbull.market_data.last_known import last_known_quotes
from paperbull.market_data.live.store import TickStore
from paperbull.market_data.sessions import AssetClass, sessions_for
from paperbull.platform.clock import IST, Clock
from paperbull.trading import exit_plans, ledger, watchlist
from paperbull.trading import holdings as holdings_module
from paperbull.trading import orders as orders_module
from paperbull.trading import portfolios as portfolios_module
from paperbull.trading.benchmark import BenchmarkPoint, benchmark_series, index_on_shared_base
from paperbull.trading.enums import DataQuality, PortfolioStatus
from paperbull.trading.errors import (
    ExitPlanInvalid,
    ExitPlanNotFound,
    HoldingNotFound,
    OrderNotFound,
    OrderRejected,
)
from paperbull.trading.models import ExitPlan, Fill, Holding, Order, Portfolio, PortfolioSnapshot
from paperbull.trading.quoting import quote_order
from paperbull.trading.validation import OrderRequest

router = APIRouter(tags=["trading"])

# Column scales, matched on the way out regardless of what scale the ORM
# object in memory happens to be holding (e.g. a freshly-created row still
# carrying the exact Decimal a client sent, before Postgres's own NUMERIC
# scale has round-tripped through a refresh). Quantizing every money/price/
# quantity field through one of these three, rather than case-by-case, is
# what makes the same order/fill/holding serialise identically no matter
# which endpoint served it.
_PAISE = Decimal("0.01")  # NUMERIC(_, 2): starting_capital, cash, reserved_amount, realised_pnl,
# charges, charges_total, market_value, unrealised_pnl
_PRICE = Decimal("0.0001")  # NUMERIC(14, 4): limit_price, avg_cost, fill price, last_price
_QTY = Decimal("0.00000001")  # NUMERIC(18, 8): order qty, fill qty, holding qty
# portfolio_snapshots' five money columns are NUMERIC(18, 4) -- a coarser
# scale than every other money figure on this file's wire (_PAISE), because
# `snapshots.py` needs that extra precision to keep its four figures adding
# up exactly (see that module's docstring). Quantizing here matches the
# stored scale, not a second rounding of an already-rounded figure -- the
# brief for this route is explicit that these values are served, never
# recomputed.
_SNAPSHOT_MONEY = Decimal("0.0001")


def _money(value: Decimal) -> Decimal:
    return value.quantize(_PAISE, rounding=ROUND_HALF_UP)


def _snapshot_money(value: Decimal) -> Decimal:
    return value.quantize(_SNAPSHOT_MONEY, rounding=ROUND_HALF_UP)


def _price(value: Decimal) -> Decimal:
    return value.quantize(_PRICE, rounding=ROUND_HALF_UP)


def _qty(value: Decimal) -> Decimal:
    return value.quantize(_QTY, rounding=ROUND_HALF_UP)


# Percentages are displayed, not stored, so they get their own scale rather
# than borrowing a column's.
_PCT = Decimal("0.0001")


def _order_request(body: "OrderIn") -> OrderRequest:
    """The engine's request object from the HTTP body.

    Shared by placement and preview so the two can never drift in what they hand
    the quote -- which would defeat the point of their computing it once.
    """
    return OrderRequest(
        instrument_id=body.instrument_id,
        side=body.side,
        type=body.type,
        qty=body.qty,
        limit_price=body.limit_price,
        validity=body.validity,
    )


def _plain(value: Decimal) -> str:
    """Format a Decimal without scientific notation.

    `Decimal.__str__` switches to exponent form once the adjusted exponent
    drops below -6, so a *zero* at the quantity column's eight decimals
    stringifies as "0E-8" -- which fails the numeric pattern these fields
    publish and reads as nonsense in an order ticket. Quantizing cannot help:
    `Decimal("0.00000000")` and `Decimal("0E-8")` are the same value, and the
    exponent *is* the representation. Only the formatting can.

    Only needed where a zero can reach a scale finer than six decimals, which
    today is the previewed holding quantity: every other quantity on the wire
    comes from a Postgres NUMERIC or is constrained positive.
    """
    return format(value, "f")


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
    # "live" or "delayed", matching FillOut.data_quality / QuoteOut.mode; None
    # alongside the other three nulls when no price is known at all. A
    # delayed price backing a money figure must never be indistinguishable
    # from a live one -- that is a headline requirement of this project.
    data_quality: str | None
    # Spec Section 4.5: a suspended or delisted position is frozen -- validation
    # refuses to sell it (`validation.py`) and it stays valued at its last known
    # price. Without this field the browser cannot say *why*, so a user finds
    # out by trying to sell. `InstrumentOut` already publishes it; the holdings
    # screen needs it on the row itself, since it renders no instrument.
    is_suspended: bool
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
    # Why the *engine* cancelled this order, as opposed to the trader who
    # placed it -- `None` for a trader's own cancel or `reset_portfolio`'s
    # bulk cancel. Carried here deliberately, unlike `trigger_reason`
    # (M2d deferred item 21): a disconnected or later-reconnecting trader
    # reads this endpoint, not the `order_update` socket event, so a reason
    # absent from this schema would be undisplayable exactly the way
    # `trigger_reason` already is.
    cancel_reason: str | None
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


class SnapshotPointOut(BaseModel):
    date: date
    total_value: Decimal
    cash: Decimal
    invested: Decimal
    realised_pnl: Decimal
    unrealised_pnl: Decimal
    # Task 10b: `total_value` indexed to `PortfolioSnapshotsOut.base_date`,
    # base 100 -- the same figure, on the same base, that
    # `BenchmarkPointOut.indexed` carries, so the two curves share one axis
    # and one meaning for 100. `None` only when the value on the base date
    # is zero, which makes every ratio in the series undefined (see
    # `_on_base`) -- not reachable today, since a portfolio is always
    # created or reset at the ₹10L starting figure, but a None here is an
    # honest absence rather than a fabricated 0.0000.
    indexed: Decimal | None


class BenchmarkPointOut(BaseModel):
    date: date
    close: Decimal
    indexed: Decimal


class PortfolioSnapshotsOut(BaseModel):
    # The one date both `indexed` series read exactly 100 (M2d fix wave, F1).
    # Sent so the client can label the axis with the base rather than imply
    # that 100 is universal -- which it is not, and which is how a
    # twenty-point gap once stood for a one-point truth. `None` only when
    # there are no snapshots in the window, so there is nothing to index.
    base_date: date | None
    points: list[SnapshotPointOut]
    benchmark: list[BenchmarkPointOut]


class WatchlistItemOut(BaseModel):
    instrument_id: int
    symbol: str
    name: str


class WatchlistIn(BaseModel):
    instrument_id: int


class ExitPlanIn(BaseModel):
    stop_loss: Decimal | None = None
    target: Decimal | None = None
    exit_date: date | None = None


class ExitPlanOut(BaseModel):
    stop_loss: Decimal | None
    target: Decimal | None
    exit_date: date | None
    updated_at: datetime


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


class OrderPreviewOut(BaseModel):
    reference_price: Decimal
    estimated_price: Decimal
    slippage_pct: Decimal  # the fraction as a percentage, for display
    # Mirrors the shape stored on a fill, so the ticket and the blotter show the
    # same map. That shape carries its own `total` key, which duplicates
    # `charges_total` below -- kept deliberately rather than stripped, so the two
    # surfaces stay comparable key for key.
    charges: dict[str, str]
    charges_total: Decimal
    cash_required: Decimal
    # Signed effect on cash if this order fills at the quoted price: negative
    # when cash leaves the account (a buy), positive when it arrives (a sell).
    # `cash_required` is a buy-only quantity -- the figure a reservation and
    # its validation agree on -- so a sell screen needs this one instead, or
    # it tells a seller they need six figures of cash in order to *receive*
    # six figures of cash.
    net_cash_effect: Decimal
    available_cash: Decimal
    # A string, not a Decimal: this is the one field where a zero can arrive at
    # eight decimals, and `Decimal.__str__` would render that as "0E-8". See
    # `_plain`.
    holding_qty: str
    data_quality: str
    market_open: bool
    fills_now: bool
    warnings: list[str]


def _portfolio_out_with_cash(portfolio: Portfolio, cash: Decimal) -> PortfolioOut:
    return PortfolioOut(
        id=portfolio.id,
        name=portfolio.name,
        kind=portfolio.kind,
        status=portfolio.status,
        starting_capital=_money(portfolio.starting_capital),
        cash=_money(cash),
        created_at=portfolio.created_at,
    )


async def _portfolio_out(db: AsyncSession, portfolio: Portfolio) -> PortfolioOut:
    cash = await ledger.balance(db, portfolio.id)
    return _portfolio_out_with_cash(portfolio, cash)


def _order_out_with_symbol(order: Order, symbol: str) -> OrderOut:
    return OrderOut(
        id=order.id,
        instrument_id=order.instrument_id,
        symbol=symbol,
        side=order.side,
        type=order.type,
        qty=_qty(order.qty),
        limit_price=_price(order.limit_price) if order.limit_price is not None else None,
        validity=order.validity,
        status=order.status,
        reserved_amount=(
            _money(order.reserved_amount) if order.reserved_amount is not None else None
        ),
        rejection_reason=order.rejection_reason,
        cancel_reason=order.cancel_reason,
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
    # `orders.instrument_id` is a RESTRICT FK: the instrument an order points
    # to can never have been deleted out from under it.
    assert instrument is not None
    return _order_out_with_symbol(order, instrument.symbol)


def _fill_out(fill: Fill) -> FillOut:
    return FillOut(
        order_id=fill.order_id,
        qty=_qty(fill.qty),
        price=_price(fill.price),
        charges={component: _money(Decimal(amount)) for component, amount in fill.charges.items()},
        charges_total=_money(fill.charges_total),
        data_quality=fill.data_quality,
        filled_at=fill.filled_at,
    )


def _snapshot_point_out(snap: PortfolioSnapshot, indexed: Decimal | None) -> SnapshotPointOut:
    # Every stored figure quantised to the column's own scale and nothing
    # else -- no recomputation. In particular `cash` here is `snap.cash`,
    # the derived balance *as it stood that evening* (`snapshots.py`'s own
    # docstring); it is never re-derived from today's `cash_ledger`.
    return SnapshotPointOut(
        date=snap.snapshot_date,
        total_value=_snapshot_money(snap.total_value),
        cash=_snapshot_money(snap.cash),
        invested=_snapshot_money(snap.invested),
        realised_pnl=_snapshot_money(snap.realised_pnl),
        unrealised_pnl=_snapshot_money(snap.unrealised_pnl),
        # Already quantised by `_indexed`; re-quantising here is a no-op
        # that only guards consistency with every other figure this route
        # serves, not a second rounding of a different value -- same idiom
        # as `_benchmark_point_out` below. Being a no-op, it cannot pin a
        # rounding mode either: mutating this call's mode passes the whole
        # suite because the value already carries this scale. The mode that
        # matters is pinned in `tests/trading/test_benchmark.py`, on
        # `_indexed` itself.
        indexed=indexed.quantize(_PRICE, rounding=ROUND_HALF_UP) if indexed is not None else None,
    )


def _benchmark_point_out(point: BenchmarkPoint) -> BenchmarkPointOut:
    return BenchmarkPointOut(
        date=point.date,
        close=_price(point.close),
        # Already quantised by `benchmark_series`; re-quantising here is a
        # no-op that only guards consistency with every other figure this
        # route serves, not a second rounding of a different value.
        indexed=point.indexed.quantize(_PRICE, rounding=ROUND_HALF_UP),
    )


def _exit_plan_out(plan: ExitPlan) -> ExitPlanOut:
    return ExitPlanOut(
        stop_loss=_price(plan.stop_loss) if plan.stop_loss is not None else None,
        target=_price(plan.target) if plan.target is not None else None,
        exit_date=plan.exit_date,
        updated_at=plan.updated_at,
    )


async def _holding_or_404(db: AsyncSession, *, portfolio_id: int, instrument_id: int) -> Holding:
    """Resolve `(portfolio_id, instrument_id)` to a holding, the way the exit-plan

    routes are keyed: the client (an order ticket) knows which stock it is
    looking at, not which holding row names it.
    """
    holding = await holdings_module.holding_for(
        db, portfolio_id=portfolio_id, instrument_id=instrument_id
    )
    if holding is None:
        raise HoldingNotFound(f"No holding on instrument {instrument_id} in this portfolio")
    return holding


def _require_active(portfolio: Portfolio) -> None:
    """An archived portfolio is read-only: its exit plans cannot be changed.

    This milestone has twice found this guard missing on a new mutating route
    -- `POST /orders/preview` carries the same check (`routes.py`, above).
    """
    if portfolio.status != PortfolioStatus.ACTIVE:
        # Deliberately `ExitPlanInvalid`, not `OrderRejected` (what the
        # `/orders/preview` guard above raises for the same archived-status
        # check): that code is order-specific, and this endpoint's error
        # surface should stay self-consistent with its own 422 rather than
        # borrow one that answers a different question. Do not "fix" this
        # into matching `/orders/preview` -- it was reviewed and kept.
        raise ExitPlanInvalid(
            f"This portfolio is {portfolio.status} and its exit plans cannot be changed."
        )


def _holding_data_quality(mode: str) -> str:
    # Anything but a genuinely live tick is reported delayed, matching
    # `pricing.reference_quote` and `TickStore.decode`: a corrupt, forged, or
    # merely non-live payload must never reach the client labelled live.
    return DataQuality.LIVE if mode == "live" else DataQuality.DELAYED


async def _holdings_out(
    db: AsyncSession, store: TickStore, portfolio_id: int, *, as_of: date, clock: Clock
) -> list[HoldingOut]:
    rows = await holdings_module.list_holdings(db, portfolio_id)
    if not rows:
        return []
    instrument_ids = [h.instrument_id for h in rows]
    instruments = await db.scalars(select(Instrument).where(Instrument.id.in_(instrument_ids)))
    # Both fields off the same already-loaded rows, so the suspended flag costs
    # no extra query.
    by_id = {inst.id: inst for inst in instruments}
    # A live tick where one exists, the last stored close otherwise, in one
    # round trip for every held instrument -- not one per row, and not just
    # the tick store, so a holding still has a value when the market is
    # shut (the M2a deferred item this closes).
    quotes = await last_known_quotes(db, store, instrument_ids, as_of=as_of, clock=clock)

    out = []
    for holding in rows:
        quote = quotes.get(holding.instrument_id)
        # A missing price is not a zero price: market value, unrealised P&L
        # and data quality all stay None together rather than silently
        # reporting zero (or a live/delayed label with nothing behind it).
        last_price = _price(quote.last_price) if quote is not None else None
        market_value = _money(holding.qty * last_price) if last_price is not None else None
        unrealised_pnl = (
            _money((last_price - holding.avg_cost) * holding.qty)
            if last_price is not None
            else None
        )
        out.append(
            HoldingOut(
                instrument_id=holding.instrument_id,
                # RESTRICT FK: a holding's instrument can never be missing.
                symbol=by_id[holding.instrument_id].symbol,
                qty=_qty(holding.qty),
                avg_cost=_price(holding.avg_cost),
                realised_pnl=_money(holding.realised_pnl),
                last_price=last_price,
                market_value=market_value,
                unrealised_pnl=unrealised_pnl,
                data_quality=_holding_data_quality(quote.mode) if quote is not None else None,
                is_suspended=by_id[holding.instrument_id].is_suspended,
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
    # One grouped query for every portfolio's cash, not one `SELECT sum(...)`
    # per row -- `list_portfolios` never deletes an archived portfolio, so
    # this list only grows, and so would the query count without this.
    cash_by_id = await ledger.balances(db, [row.id for row in rows])
    return [_portfolio_out_with_cash(row, cash_by_id[row.id]) for row in rows]


@router.get("/portfolios/{portfolio_id}")
async def get_portfolio(portfolio_id: int, db: DbSession, ctx: Authed) -> PortfolioOut:
    portfolio = await portfolios_module.get_portfolio(db, portfolio_id, user_id=ctx.user.id)
    return await _portfolio_out(db, portfolio)


@router.post("/portfolios/{portfolio_id}/reset", status_code=201)
async def reset_portfolio(
    portfolio_id: int,
    db: DbSession,
    clock: ClockDep,
    redis: RedisDep,
    ctx: Annotated[SessionContext, Depends(require_csrf)],
) -> PortfolioOut:
    """Archive this portfolio (read-only from now on) and hand back a freshly funded one."""
    portfolio = await portfolios_module.get_portfolio(db, portfolio_id, user_id=ctx.user.id)
    fresh = await portfolios_module.reset_portfolio(db, clock, portfolio, redis=redis)
    return await _portfolio_out(db, fresh)


@router.get("/portfolios/{portfolio_id}/holdings")
async def get_holdings(
    portfolio_id: int, db: DbSession, store: TickStoreDep, clock: ClockDep, ctx: Authed
) -> list[HoldingOut]:
    portfolio = await portfolios_module.get_portfolio(db, portfolio_id, user_id=ctx.user.id)
    as_of = clock.now().astimezone(IST).date()
    return await _holdings_out(db, store, portfolio.id, as_of=as_of, clock=clock)


@router.get("/portfolios/{portfolio_id}/orders")
async def get_orders(
    portfolio_id: int,
    db: DbSession,
    ctx: Authed,
    status: Annotated[
        Literal["pending", "filled", "cancelled", "rejected", "expired"] | None, Query()
    ] = None,
    # Values match `TriggerReason` (enums.py) exactly -- a hand-placed order
    # carries no trigger reason at all, so this filter only ever narrows to
    # orders the engine itself placed, never to "no filter".
    trigger_reason: Annotated[Literal["stop_loss", "target", "exit_date"] | None, Query()] = None,
) -> list[OrderOut]:
    portfolio = await portfolios_module.get_portfolio(db, portfolio_id, user_id=ctx.user.id)
    statement = (
        select(Order, Instrument.symbol)
        .join(Instrument, Instrument.id == Order.instrument_id)
        .where(Order.portfolio_id == portfolio.id)
        # `id` breaks ties: under a fake (or merely coarse) clock, multiple
        # orders can share one `placed_at` instant, and `placed_at.desc()`
        # alone leaves their relative order to whatever Postgres feels like.
        .order_by(Order.placed_at.desc(), Order.id.desc())
    )
    if status is not None:
        statement = statement.where(Order.status == status)
    if trigger_reason is not None:
        # A second `.where()` ANDs onto the first -- a caller who sets both
        # gets the intersection, not either filter alone.
        statement = statement.where(Order.trigger_reason == trigger_reason)
    rows = await db.execute(statement)
    return [_order_out_with_symbol(order, symbol) for order, symbol in rows]


@router.get("/portfolios/{portfolio_id}/fills")
async def get_fills(portfolio_id: int, db: DbSession, ctx: Authed) -> list[FillOut]:
    portfolio = await portfolios_module.get_portfolio(db, portfolio_id, user_id=ctx.user.id)
    rows = await db.scalars(
        select(Fill)
        .join(Order, Order.id == Fill.order_id)
        .where(Order.portfolio_id == portfolio.id)
        .order_by(Fill.filled_at.desc(), Fill.id.desc())
    )
    return [_fill_out(fill) for fill in rows]


@router.get("/portfolios/{portfolio_id}/snapshots")
async def get_snapshots(
    portfolio_id: int,
    db: DbSession,
    clock: ClockDep,
    ctx: Authed,
    start: Annotated[date | None, Query(alias="from")] = None,
    end: Annotated[date | None, Query(alias="to")] = None,
) -> PortfolioSnapshotsOut:
    """A portfolio's daily equity curve, and the Nifty 50 beside it (spec §4.5, §8).

    `from`/`to` default the way `GET /instruments/{id}/candles` does: `to`
    to today (IST) and `from` to a year before it.

    Both `indexed` series share one base: `base_date`, the earliest date in
    this window for which the portfolio and the index both have a figure
    (`index_on_shared_base`, `trading/benchmark.py`). 100 therefore means
    the same instant on both lines, and `base_date` is sent so the client
    can say which instant that is. Neither series is trimmed to the shared
    window -- the index's own earlier history is real and worth drawing,
    and a point before the base honestly reads below or above 100.

    When the two series share no date at all, the benchmark comes back
    empty rather than indexed to a base the portfolio has no part in; see
    `index_on_shared_base` for why that is the honest answer rather than a
    degraded one.
    """
    portfolio = await portfolios_module.get_portfolio(db, portfolio_id, user_id=ctx.user.id)
    end = end or clock.now().astimezone(IST).date()
    start = start or end - timedelta(days=365)
    if start > end:
        raise InvalidDateRange("'from' must be on or before 'to'")

    rows = (
        await db.scalars(
            select(PortfolioSnapshot)
            .where(
                PortfolioSnapshot.portfolio_id == portfolio.id,
                PortfolioSnapshot.snapshot_date >= start,
                PortfolioSnapshot.snapshot_date <= end,
            )
            .order_by(PortfolioSnapshot.snapshot_date)
        )
    ).all()
    chart = index_on_shared_base(
        portfolio=[(row.snapshot_date, row.total_value) for row in rows],
        benchmark=await benchmark_series(db, start=start, end=end),
    )
    return PortfolioSnapshotsOut(
        base_date=chart.base_date,
        points=[
            _snapshot_point_out(row, point_indexed)
            for row, point_indexed in zip(rows, chart.portfolio, strict=True)
        ],
        benchmark=[_benchmark_point_out(point) for point in chart.benchmark],
    )


@router.post("/orders", status_code=201)
async def create_order(
    body: OrderIn,
    db: DbSession,
    clock: ClockDep,
    store: TickStoreDep,
    ctx: Annotated[SessionContext, Depends(require_csrf)],
) -> PlaceOrderOut:
    """Place an order.

    An order that cannot fill immediately is accepted and left pending, and
    is filled later without any further request: a pending market order at
    the next session's open, a pending limit order as soon as a tick reaches
    its price (or at the open, if the session opens past it). Stop-loss and
    target triggers on a holding's exit plan are evaluated on every tick and
    against the opening price; an exit date fires at 15:20 IST.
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
    # order ends up rejected for a reason unrelated to the instrument (e.g.
    # insufficient cash). But only for an id that actually names an
    # instrument: `pb:interest` is a shared set the streamer key-maps on
    # every poll (see live_routes.py), so registering an unvalidated id lets
    # any logged-in client pad it without bound with fresh, bogus ids --
    # `place_order` will reject a nonexistent instrument on its own moments
    # later regardless.
    if instrument is not None:
        await store.register_interest([body.instrument_id])
    placed = await orders_module.place_order(
        db,
        clock,
        store,
        portfolio=portfolio,
        request=_order_request(body),
        sessions=sessions,
    )
    return PlaceOrderOut(
        order=await _order_out(db, placed.order),
        fill=_fill_out(placed.fill) if placed.fill else None,
        warnings=placed.warnings,
    )


@router.post("/orders/preview")
async def preview_order(
    body: OrderIn,
    db: DbSession,
    clock: ClockDep,
    store: TickStoreDep,
    ctx: Annotated[SessionContext, Depends(require_csrf)],
) -> OrderPreviewOut:
    """What this order would cost, without placing it.

    Runs the same `quote_order` the placement runs, so the breakdown shown in
    the ticket is the breakdown the fill books. Writes nothing and registers no
    tick-store interest: nothing has been traded yet, so there is no lock to
    take and no reason to grow the streamer's interest set over an order that
    may never be placed.
    """
    portfolio = await portfolios_module.get_portfolio(db, body.portfolio_id, user_id=ctx.user.id)
    # A preview must refuse what a placement would refuse. An archived portfolio
    # keeps its ledger, so without this it would quote a comfortably affordable
    # order that `place_order` then rejects outright. A plain read is enough --
    # a quote is advisory, so there is nothing a lock would protect.
    if portfolio.status != PortfolioStatus.ACTIVE:
        raise OrderRejected(f"This portfolio is {portfolio.status} and cannot trade.")
    instrument = await InstrumentsService(db, clock).get(body.instrument_id)
    if instrument is None:
        raise OrderRejected(f"No instrument with id {body.instrument_id}")
    sessions = await sessions_for(instrument.asset_class, db)

    # No `now=` passed: unlike `place_order`, a preview has no placement
    # instant of its own to keep in step with, so `quote_order` just reads
    # the clock itself.
    quote = await quote_order(
        db,
        clock,
        store,
        portfolio=portfolio,
        instrument=instrument,
        request=_order_request(body),
        sessions=sessions,
    )
    return OrderPreviewOut(
        reference_price=_price(quote.reference_price),
        # `worst_case_price`, not `estimated_price`: for a limit order that is
        # not crossing, the slipped reference is a price the order can never
        # execute at, and every other figure here (charges, cash_required) is
        # already derived from the clamped one. Showing the reference instead
        # would leave the ticket's own numbers failing to reconcile. The two are
        # identical for every market order and every crossing limit.
        estimated_price=_price(quote.worst_case_price),
        slippage_pct=(quote.slippage_fraction * 100).quantize(_PCT, rounding=ROUND_HALF_UP),
        charges={k: str(_money(Decimal(v))) for k, v in quote.charges.to_json().items()},
        charges_total=_money(quote.charges.total),
        cash_required=_money(quote.cash_required),
        net_cash_effect=_money(quote.net_cash_effect),
        available_cash=_money(quote.available_cash),
        holding_qty=_plain(_qty(quote.holding_qty)),
        data_quality=quote.data_quality,
        market_open=quote.market_open,
        fills_now=quote.fills_now,
        warnings=quote.warnings,
    )


@router.post("/orders/{order_id}/cancel")
async def cancel_order(
    order_id: int,
    db: DbSession,
    clock: ClockDep,
    redis: RedisDep,
    ctx: Annotated[SessionContext, Depends(require_csrf)],
) -> OrderOut:
    order = await db.get(Order, order_id)
    if order is None:
        raise OrderNotFound(f"No order with id {order_id}")
    # Ownership is checked on the order's own portfolio, never on a
    # caller-supplied id, and before the order is touched.
    await portfolios_module.get_portfolio(db, order.portfolio_id, user_id=ctx.user.id)
    cancelled = await orders_module.cancel_order(db, clock, order=order, redis=redis)
    return await _order_out(db, cancelled)


@router.get("/watchlist")
async def get_watchlist(db: DbSession, ctx: Authed) -> list[WatchlistItemOut]:
    rows = await watchlist.list_for(db, ctx.user.id)
    return [WatchlistItemOut(instrument_id=i, symbol=s, name=n) for i, s, n in rows]


@router.post("/watchlist", status_code=201)
async def add_to_watchlist(
    body: WatchlistIn,
    db: DbSession,
    clock: ClockDep,
    store: TickStoreDep,
    ctx: Annotated[SessionContext, Depends(require_csrf)],
) -> WatchlistItemOut:
    instrument = await InstrumentsService(db, clock).get(body.instrument_id)
    if instrument is None:
        raise InstrumentNotFound(f"No instrument with id {body.instrument_id}")
    await watchlist.add(db, clock, user_id=ctx.user.id, instrument_id=instrument.id)
    # Register interest so the streamer subscribes to something the user is now
    # watching -- the same reason POST /orders does it, and only for an
    # instrument that exists (see market_data/live_routes.py).
    await store.register_interest([instrument.id])
    await db.commit()
    return WatchlistItemOut(
        instrument_id=instrument.id, symbol=instrument.symbol, name=instrument.name
    )


@router.delete("/watchlist/{instrument_id}", status_code=204)
async def remove_from_watchlist(
    instrument_id: int,
    db: DbSession,
    ctx: Annotated[SessionContext, Depends(require_csrf)],
) -> None:
    if not await watchlist.remove(db, user_id=ctx.user.id, instrument_id=instrument_id):
        raise InstrumentNotFound(f"Instrument {instrument_id} is not on your watchlist")
    await db.commit()


@router.get("/portfolios/{portfolio_id}/holdings/{instrument_id}/exit-plan")
async def get_exit_plan(
    portfolio_id: int, instrument_id: int, db: DbSession, ctx: Authed
) -> ExitPlanOut:
    """A read is allowed even on an archived portfolio -- only changing a plan

    is blocked there, not looking at the one it already has.
    """
    portfolio = await portfolios_module.get_portfolio(db, portfolio_id, user_id=ctx.user.id)
    holding = await _holding_or_404(db, portfolio_id=portfolio.id, instrument_id=instrument_id)
    plan = await exit_plans.get_plan(db, holding_id=holding.id)
    if plan is None:
        # 404, not an empty ExitPlanOut: the frontend must be able to tell "no
        # plan" apart from "a plan with every field null", and an empty
        # object would make the two indistinguishable on the wire.
        raise ExitPlanNotFound(f"No exit plan on instrument {instrument_id} in this portfolio")
    return _exit_plan_out(plan)


@router.put("/portfolios/{portfolio_id}/holdings/{instrument_id}/exit-plan")
async def put_exit_plan(
    portfolio_id: int,
    instrument_id: int,
    body: ExitPlanIn,
    db: DbSession,
    clock: ClockDep,
    redis: RedisDep,
    ctx: Annotated[SessionContext, Depends(require_csrf)],
) -> ExitPlanOut:
    portfolio = await portfolios_module.get_portfolio(db, portfolio_id, user_id=ctx.user.id)
    _require_active(portfolio)
    holding = await _holding_or_404(db, portfolio_id=portfolio.id, instrument_id=instrument_id)
    # `set_plan` is the only write this route makes, and it is left as the
    # last thing that happens before returning -- it commits internally (see
    # its docstring on the SAVEPOINT it uses to recover a create race), and a
    # caller write made earlier in this same transaction would be at risk if
    # that recovery ever fell back to a full `session.rollback()` instead.
    # Nothing is written here before it, so that risk does not apply yet, but
    # it is also why nothing should be added between `_holding_or_404` above
    # and this call without re-checking that invariant.
    plan = await exit_plans.set_plan(
        db,
        clock,
        redis,
        holding=holding,
        stop_loss=body.stop_loss,
        target=body.target,
        exit_date=body.exit_date,
    )
    return _exit_plan_out(plan)


@router.delete("/portfolios/{portfolio_id}/holdings/{instrument_id}/exit-plan", status_code=204)
async def delete_exit_plan(
    portfolio_id: int,
    instrument_id: int,
    db: DbSession,
    redis: RedisDep,
    ctx: Annotated[SessionContext, Depends(require_csrf)],
) -> None:
    portfolio = await portfolios_module.get_portfolio(db, portfolio_id, user_id=ctx.user.id)
    _require_active(portfolio)
    holding = await _holding_or_404(db, portfolio_id=portfolio.id, instrument_id=instrument_id)
    # Idempotent: a holding with no plan is not an error here (unlike GET),
    # since "already gone" is a fine outcome for a delete.
    await exit_plans.clear_plan(db, redis, holding_id=holding.id)
