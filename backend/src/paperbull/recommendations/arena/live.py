"""Live results for the Arena's model portfolios (M3e Task 7; R-J, §5.6, §5.7).

**A live result is read from the engine's own records, never recomputed.**
The curve is the model portfolio's `portfolio_snapshots.total_value`, one
point per session the nightly runner has booked; the costs are its `fills`
(`charges_total`) and its `model_signals.reference_open`. Nothing here runs
an entrant, and nothing here writes.

**The curve stops at the last session the runner has booked**
(`arena_model_runs`), T7-R3. The 18:45 snapshot job also snapshots model
portfolios, before the runner's 23:50 fills (Task 6's interface drift), so a
snapshot for a session the runner has not booked yet is a pre-fill figure
the runner will overwrite. It is left out rather than read half-done.

**The curve is scored at the paisa** (`MONEY_SCALE`), as the backtester's
own curve is, so a live CAGR and a backtest CAGR are computed by one scorer
(`score_curve`) from values rounded the same way (T7-R4).

**Live cost drag (R-J)** is the CAGR of the curve with every fill's charges
and slippage added back, minus the curve's own CAGR. That is the
backtester's gross-versus-net definition exactly: its gross replay prices
each fill at the pre-slippage reference with zero charges, holds the same
quantities, and so differs from the net book only in cash -- by, per fill,
the charges plus the turnover difference between the fill price and the
reference (each turnover rounded to the paisa, as both paths round it).
`model_signals.reference_open` is that reference for a model fill.
`test_live_cost_drag_matches_the_backtesters_on_the_runners_own_books` pins
the equality on real runner books.

**No CAGR before twelve live months** (R-J): `LiveResult.cagr` is `None`
below `LIVE_WEIGHTING_MONTHS`; `return_since_launch` is the unannualised
figure shown instead. `result` is still scored when there are two points,
because §5.7's rule reads it from twelve months and a reader may want the
drawdown sooner; `score_curve`'s structurally-zero fields (`trades`,
`turnover`, `hit_rate`, `avg_*`, `cost_drag`) are **not live measurements**
-- the live cost drag is `LiveResult.cost_drag`.

**`live_months` counts whole calendar months** from the first booked
session to the last, never sessions / 21 (T7-R2).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from sqlalchemy import exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.series.keys import NIFTY_50
from paperbull.market_data.series.repository import load_series
from paperbull.platform.clock import IST
from paperbull.recommendations.arena.models import ModelSignal
from paperbull.recommendations.arena.repository import RATIO_SCALE, last_run_session
from paperbull.research.backtest import BacktestResult, DeclineReason, FillReason, score_curve
from paperbull.research.champion import LIVE_WEIGHTING_MONTHS
from paperbull.research.curve_stats import CurveStats, curve_statistics
from paperbull.research.numeric import MONEY_SCALE
from paperbull.trading.enums import OrderSide, PortfolioKind, PortfolioStatus
from paperbull.trading.models import Fill, Holding, Order, Portfolio, PortfolioSnapshot

Curve = tuple[tuple[date, Decimal], ...]


@dataclass(frozen=True)
class LiveResult:
    """One model portfolio's (or the benchmark's) live record.

    `portfolio_id` is `None` for the benchmark, whose live row is the Nifty
    50 series from the first launch (R-G). `curve` is empty until the runner
    has booked a session. `result`, `stats` and a non-zero `cost_drag` need
    two points. `return_since_launch` is the last point over the first,
    less one, at `RATIO_SCALE` (a `Decimal` ratio from two `Decimal`
    values: no float boundary is crossed for it).

    `holds_cash` (R-F) is True when the book holds no open position **and**
    has no pending buy signal: its current picks are empty. A launch-day
    book with its first buys signalled but not yet filled is not a
    cash-sitter (T7-R5). Always False for the benchmark.
    """

    strategy_code: str
    portfolio_id: int | None
    curve: Curve
    live_months: int
    return_since_launch: Decimal | None
    result: BacktestResult | None
    cost_drag: float
    stats: CurveStats | None
    holds_cash: bool

    @property
    def first_session(self) -> date | None:
        return self.curve[0][0] if self.curve else None

    @property
    def last_session(self) -> date | None:
        return self.curve[-1][0] if self.curve else None

    @property
    def cagr(self) -> float | None:
        """R-J: no CAGR before twelve live months."""
        if self.result is None or self.live_months < LIVE_WEIGHTING_MONTHS:
            return None
        return self.result.cagr_after_costs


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


def _paisa(value: Decimal) -> Decimal:
    return value.quantize(MONEY_SCALE, rounding=ROUND_HALF_UP)


def _return_since(curve: Curve) -> Decimal | None:
    if not curve:
        return None
    return (curve[-1][1] / curve[0][1] - 1).quantize(RATIO_SCALE, rounding=ROUND_HALF_UP)


def _scored(
    curve: Curve, add_back: Sequence[Decimal] | None = None
) -> tuple[BacktestResult | None, float, CurveStats | None]:
    """The curve's result, its cost drag against the gross curve, and its
    statistics -- or `(None, 0.0, None)` below two points."""
    if len(curve) < 2:
        return None, 0.0, None
    result = score_curve(curve)
    drag = 0.0
    if add_back is not None:
        gross = tuple(
            (day, value + extra) for (day, value), extra in zip(curve, add_back, strict=True)
        )
        drag = score_curve(gross).cagr_after_costs - result.cagr_after_costs
    return result, drag, curve_statistics(curve)


def _launch_date(portfolio: Portfolio) -> date:
    return portfolio.created_at.astimezone(IST).date()


async def _booked_curve(session: AsyncSession, portfolio: Portfolio) -> Curve:
    """The snapshots from launch through the last booked session (T7-R3)."""
    last = await last_run_session(session, portfolio.id)
    if last is None:
        return ()
    rows = await session.execute(
        select(PortfolioSnapshot.snapshot_date, PortfolioSnapshot.total_value)
        .where(
            PortfolioSnapshot.portfolio_id == portfolio.id,
            PortfolioSnapshot.snapshot_date >= _launch_date(portfolio),
            PortfolioSnapshot.snapshot_date <= last,
        )
        .order_by(PortfolioSnapshot.snapshot_date)
    )
    return tuple((day, _paisa(value)) for day, value in rows.tuples())


async def _cost_by_day(session: AsyncSession, portfolio_id: int) -> dict[date, Decimal]:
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
            paid = _paisa(qty * price)
            at_reference = _paisa(qty * reference)
            slippage = paid - at_reference if side == OrderSide.BUY else at_reference - paid
        costs[day] = costs.get(day, Decimal(0)) + charges + slippage
    return costs


def _cumulative(curve: Curve, costs: dict[date, Decimal]) -> list[Decimal]:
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


async def _holds_cash(session: AsyncSession, portfolio_id: int) -> bool:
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


async def live_result(session: AsyncSession, portfolio_id: int) -> LiveResult:
    """One model portfolio's live record. Read-only."""
    portfolio = await session.get(Portfolio, portfolio_id)
    if portfolio is None or portfolio.kind != PortfolioKind.MODEL:
        raise ValueError(f"portfolio {portfolio_id} is not a model portfolio")
    curve = await _booked_curve(session, portfolio)
    costs = await _cost_by_day(session, portfolio_id)
    result, drag, stats = _scored(curve, _cumulative(curve, costs))
    return LiveResult(
        strategy_code=str(portfolio.strategy_code),
        portfolio_id=portfolio_id,
        curve=curve,
        live_months=whole_months(curve[0][0], curve[-1][0]) if curve else 0,
        return_since_launch=_return_since(curve),
        result=result,
        cost_drag=drag,
        stats=stats,
        holds_cash=await _holds_cash(session, portfolio_id),
    )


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


async def live_results(session: AsyncSession) -> dict[str, LiveResult]:
    """Every active model portfolio's live record, by `strategy_code`."""
    return {
        code: await live_result(session, portfolio.id)
        for code, portfolio in (await active_model_portfolios(session)).items()
    }


async def benchmark_live(session: AsyncSession, code: str) -> LiveResult | None:
    """The benchmark's live row (R-G): the Nifty 50 series from the first
    active model portfolio's launch to the last session any of them has
    booked. `None` before any launch or booked session."""
    portfolios = list((await active_model_portfolios(session)).values())
    if not portfolios:
        return None
    since = min(_launch_date(p) for p in portfolios)
    booked = [await last_run_session(session, p.id) for p in portfolios]
    through = max((d for d in booked if d is not None), default=None)
    if through is None:
        return None
    points = (await load_series(session, [NIFTY_50], since, through)).get(NIFTY_50, [])
    curve = tuple((p.trade_date, p.value) for p in points)
    result, _drag, stats = _scored(curve)
    return LiveResult(
        strategy_code=code,
        portfolio_id=None,
        curve=curve,
        live_months=whole_months(curve[0][0], curve[-1][0]) if curve else 0,
        return_since_launch=_return_since(curve),
        result=result,
        cost_drag=0.0,
        stats=stats,
        holds_cash=False,
    )


async def live_declines(session: AsyncSession, portfolio_id: int) -> list[dict[str, Any]]:
    """§5.6's `not_taken` log, summarised the way the backtest cycle
    summarises its `declines`: counted by `(reason, held > 0)`.

    **T6-R4's hand-off:** a held name's `BELOW_ONE_SHARE` has no declined
    row of its own; it is carried by its liquidating sell, `reason =
    'resize'` with `whole_position`, which the planner emits exactly when a
    held name's target rounds to zero shares. Each such sell is counted
    here as `below_one_share` with `held_positive = true`, so the live
    summary and the backtest's count the same refusals.
    """
    declined = await session.execute(
        select(ModelSignal.decline_reason, ModelSignal.held_at_decline > 0, func.count())
        .where(ModelSignal.portfolio_id == portfolio_id, ModelSignal.status == "declined")
        .group_by(ModelSignal.decline_reason, ModelSignal.held_at_decline > 0)
    )
    counts: dict[tuple[str, bool], int] = {}
    for reason, held_positive, count in declined.tuples():
        key = (str(reason), bool(held_positive))
        counts[key] = counts.get(key, 0) + int(count)
    carried = await session.scalar(
        select(func.count()).where(
            ModelSignal.portfolio_id == portfolio_id,
            ModelSignal.side == OrderSide.SELL,
            ModelSignal.reason == FillReason.RESIZE,
            ModelSignal.whole_position.is_(True),
        )
    )
    if carried:
        key = (str(DeclineReason.BELOW_ONE_SHARE), True)
        counts[key] = counts.get(key, 0) + int(carried)
    return [
        {"reason": reason, "held_positive": held_positive, "count": count}
        for (reason, held_positive), count in sorted(counts.items())
    ]
