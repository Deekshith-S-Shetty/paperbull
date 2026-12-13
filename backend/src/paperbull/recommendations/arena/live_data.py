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

**The runner's "what can an action reach" reads live here too (M3e Task 11,
whole-branch review F1/F2).** `listing_on`, `open_holdings`, `touched` and
`first_unbooked_sessions` were the runner's own, and `runner.py` imports
`research.backtest`. The 08:45 corporate-actions job needs the last two to
decide which model portfolios hold an action back, and that job must not be
able to fail because `vectorbt` is missing, so they moved here unchanged and
the runner imports them back. `touched` is the one definition of a
portfolio's reach: the runner's two guards and the sweep's hold-back
(`hold_backs`) both read it, so they cannot drift apart.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.instruments.successions import successor_of
from paperbull.market_data.sessions import MarketSessions
from paperbull.platform.clock import IST
from paperbull.recommendations.arena.models import ModelSignal
from paperbull.recommendations.arena.repository import (
    RATIO_SCALE,
    last_run_session,
    outstanding_signals,
)
from paperbull.research.numeric import MONEY_SCALE
from paperbull.trading.corporate_actions import HoldBack
from paperbull.trading.enums import OrderSide, PortfolioKind, PortfolioStatus
from paperbull.trading.models import Fill, Holding, Order, Portfolio, PortfolioSnapshot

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


# ------------------------------------------- a model portfolio's reach --


async def listing_on(session: AsyncSession, instrument_id: int, day: date) -> int:
    """The listing trading on `day` as the company `instrument_id` is a
    listing of: `successor_of` followed while each step is effective by `day`
    (T1-R1). A holding the engine has not yet migrated is named by its
    successor, as the backtester's book names it."""
    current = instrument_id
    seen = {current}
    while True:
        nxt = await successor_of(session, current, on=day)
        if nxt is None:
            return current
        if nxt in seen:
            raise RuntimeError(f"instrument_successions has a cycle through {nxt}")
        seen.add(nxt)
        current = nxt


async def open_holdings(session: AsyncSession, portfolio_id: int) -> list[Holding]:
    return list(
        await session.scalars(
            select(Holding)
            .where(Holding.portfolio_id == portfolio_id, Holding.qty > 0)
            .order_by(Holding.instrument_id)
        )
    )


async def touched(session: AsyncSession, portfolio_id: int, day: date) -> tuple[set[int], set[int]]:
    """(held, traded): the listings this portfolio holds, and the listings
    `day`'s fills will trade -- every outstanding signal's own instrument and
    the listing it would be re-pointed to on `day`."""
    held = {holding.instrument_id for holding in await open_holdings(session, portfolio_id)}
    traded: set[int] = set()
    for signal in await outstanding_signals(session, portfolio_id, before=day):
        traded.add(signal.instrument_id)
        traded.add(await listing_on(session, signal.instrument_id, day))
    return held, traded


async def first_unbooked_sessions(
    session: AsyncSession, sessions: MarketSessions
) -> dict[int, date]:
    """Each active model portfolio's first calendar trading session not yet
    booked: the day after its last `arena_model_runs` session (or its launch
    date), stepped to a trading day. The 08:45 sweep holds a portfolio back
    from an action going ex after that session (T6-R21), so a late bhavcopy
    can never leave it behind an applied action."""
    found: dict[int, date] = {}
    for portfolio in await session.scalars(
        select(Portfolio).where(
            Portfolio.kind == PortfolioKind.MODEL, Portfolio.status == PortfolioStatus.ACTIVE
        )
    ):
        previous = await last_run_session(session, portfolio.id)
        probe = (previous + timedelta(days=1)) if previous is not None else launch_date(portfolio)
        for _ in range(30):
            if sessions.is_trading_day(probe):
                break
            probe += timedelta(days=1)
        found[portfolio.id] = probe
    return found


async def hold_backs(session: AsyncSession, sessions: MarketSessions) -> dict[int, HoldBack]:
    """The 08:45 sweep's `hold_back` (T6-R21, narrowed by T11-R1): for each
    active model portfolio, its first unbooked session and the listings an
    action must touch to reach it -- `touched` at that session, `held |
    traded`, the same set the runner's own guards check when it books it.

    Evaluated at the first unbooked session because that is the session the
    runner books next: the signals outstanding now are exactly the ones it
    will fill there (a portfolio that is behind has signalled nothing since).
    What the catch-up will signal *after* that session cannot be known
    today; T11-R1 records what that costs."""
    found: dict[int, HoldBack] = {}
    for portfolio_id, first in (await first_unbooked_sessions(session, sessions)).items():
        held, traded = await touched(session, portfolio_id, first)
        found[portfolio_id] = HoldBack(first_unbooked=first, instruments=frozenset(held | traded))
    return found
