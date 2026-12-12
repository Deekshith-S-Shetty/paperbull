"""Vectorbt-free reads for a model portfolio's live record (M3e Task 8, T8-R3).

**Hoisted out of `recommendations/arena/live.py` (Task 7), unchanged.** Every
function here is exactly the body Task 7 wrote, moved rather than rewritten,
so Task 7's own test suite (`tests/recommendations/test_live.py`,
`test_champions.py`) is the regression check that the move changed nothing
-- `live.py` re-exports every one of these names at its old import path, so
no existing `from paperbull.recommendations.arena.live import whole_months`
(or similar) call site needed to change.

**Why they moved.** `live.py` imports `score_curve`, `BacktestResult`,
`DeclineReason` and `FillReason` from `research.backtest`, which does
`import vectorbt` unconditionally at module scope -- so importing anything
from `live.py` pulls `vectorbt` in, whatever name is actually used. The
Arena API's container has no `vectorbt` (Task 8's hard constraint: nothing
on a request path may import `research/backtest.py`), so the API's live
mode cannot import `live.py` at all, even for a function that itself never
touches `score_curve`. Every function below reads `portfolio_snapshots`,
`fills`, `model_signals` and `holdings` through plain SQLAlchemy and
`Decimal` arithmetic -- none of them ever needed `research.backtest`, which
is why hoisting them changes nothing about what they compute.

`recommendations/arena/routes.py` (Task 8) builds each live row's CAGR, max
drawdown, Sharpe and cost drag from these functions' outputs plus
`research.curve_stats.curve_statistics` (also vectorbt-free, T8-R2) --
never through `live.py`'s `live_result`, which still exists for Task 7's
callers (the monthly champion job, which does run where `vectorbt` is
installed).
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.platform.clock import IST
from paperbull.recommendations.arena.models import ModelSignal
from paperbull.recommendations.arena.repository import last_run_session
from paperbull.research.numeric import MONEY_SCALE
from paperbull.trading.enums import OrderSide, PortfolioKind, PortfolioStatus
from paperbull.trading.models import Fill, Holding, Order, Portfolio, PortfolioSnapshot

#: `RATIO_SCALE`, copied from `repository.py` rather than imported, to avoid
#: this vectorbt-free module depending on anything beyond what it needs;
#: the two must agree, which `test_live_data.py`'s round-trip test pins.
RATIO_SCALE = Decimal("0.0000000001")

Curve = tuple[tuple[date, Decimal], ...]


def whole_months(first: date, last: date) -> int:
    """Whole calendar months from `first` to `last` (T7-R2).

    A month is complete on the same day-of-month: 2027-01-05 -> 2028-01-05 is
    12, and -> 2028-01-04 is 11. A month-end start counts conservatively:
    2027-01-31 -> 2027-02-28 is 0, because the 31st has not come round.
    """
    if last < first:
        raise ValueError(f"whole_months: {last} is before {first}")
    months = (last.year - first.year) * 12 + (last.month - first.month)
    if last.day < first.day:
        months -= 1
    return months


def paisa(value: Decimal) -> Decimal:
    return value.quantize(MONEY_SCALE, rounding=ROUND_HALF_UP)


def return_since(curve: Curve) -> Decimal | None:
    if not curve:
        return None
    return (curve[-1][1] / curve[0][1] - 1).quantize(RATIO_SCALE, rounding=ROUND_HALF_UP)


def launch_date(portfolio: Portfolio) -> date:
    return portfolio.created_at.astimezone(IST).date()


async def booked_curve(session: AsyncSession, portfolio: Portfolio) -> Curve:
    """The snapshots from launch through the last booked session (T7-R3)."""
    last = await last_run_session(session, portfolio.id)
    if last is None:
        return ()
    rows = await session.execute(
        select(PortfolioSnapshot.snapshot_date, PortfolioSnapshot.total_value)
        .where(
            PortfolioSnapshot.portfolio_id == portfolio.id,
            PortfolioSnapshot.snapshot_date >= launch_date(portfolio),
            PortfolioSnapshot.snapshot_date <= last,
        )
        .order_by(PortfolioSnapshot.snapshot_date)
    )
    return tuple((day, paisa(value)) for day, value in rows.tuples())


async def cost_by_day(session: AsyncSession, portfolio_id: int) -> dict[date, Decimal]:
    """Per fill session, the charges plus slippage its fills paid (R-J).

    Slippage is the turnover difference against `reference_open`, each side
    rounded to the paisa: a buy paid `qty x price` where the gross book paid
    `qty x reference`; a sell received less by the same difference. A fill
    with no `reference_open` (none is booked without one today) adds back
    its charges only.
    """
    rows = await session.execute(
        select(
            Fill.filled_at,
            Fill.qty,
            Fill.price,
            Fill.charges_total,
            Order.side,
            ModelSignal.reference_open,
        )
        .join(Order, Order.id == Fill.order_id)
        .outerjoin(ModelSignal, ModelSignal.order_id == Order.id)
        .where(Order.portfolio_id == portfolio_id)
    )
    costs: dict[date, Decimal] = {}
    for filled_at, qty, price, charges, side, reference in rows.tuples():
        day = filled_at.astimezone(IST).date()
        slippage = Decimal(0)
        if reference is not None:
            paid = paisa(qty * price)
            at_reference = paisa(qty * reference)
            slippage = paid - at_reference if side == OrderSide.BUY else at_reference - paid
        costs[day] = costs.get(day, Decimal(0)) + charges + slippage
    return costs


def cumulative_costs(curve: Curve, costs: dict[date, Decimal]) -> list[Decimal]:
    """The add-back at each curve point: every cost paid on or before it."""
    days = sorted(costs)
    out: list[Decimal] = []
    total = Decimal(0)
    i = 0
    for day, _value in curve:
        while i < len(days) and days[i] <= day:
            total += costs[days[i]]
            i += 1
        out.append(total)
    return out


async def holds_cash(session: AsyncSession, portfolio_id: int) -> bool:
    holding = await session.scalar(
        select(exists().where(Holding.portfolio_id == portfolio_id, Holding.qty > 0))
    )
    pending_buy = await session.scalar(
        select(
            exists().where(
                ModelSignal.portfolio_id == portfolio_id,
                ModelSignal.status == "pending",
                ModelSignal.side == OrderSide.BUY,
            )
        )
    )
    return not holding and not pending_buy


async def active_model_portfolios(session: AsyncSession) -> dict[str, Portfolio]:
    """`strategy_code` -> its one active model portfolio
    (`uq_portfolios_active_model`). An archived one is history: a relaunch
    restarts the live record (T6-R14)."""
    rows = await session.scalars(
        select(Portfolio).where(
            Portfolio.kind == PortfolioKind.MODEL, Portfolio.status == PortfolioStatus.ACTIVE
        )
    )
    return {str(p.strategy_code): p for p in rows}


def gross_curve(curve: Curve, add_back: Sequence[Decimal]) -> Curve:
    """The curve with each point's cumulative cost-to-date added back --

    the "what if nothing had cost anything" curve T7-R4's cost drag compares
    the net curve against. Matches `live.py`'s private `_scored`'s own
    `gross` construction exactly.
    """
    return tuple((day, value + extra) for (day, value), extra in zip(curve, add_back, strict=True))
