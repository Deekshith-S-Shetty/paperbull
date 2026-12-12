"""Vectorbt-free live-row statistics for the Arena API (M3e Task 8, T8-R3).

**Why this module exists beside `recommendations/arena/live.py`.** Task 7's
`live_result`/`benchmark_live` are the authoritative live-record readers,
but they import `score_curve` from `research.backtest`, which does
`import vectorbt` unconditionally at module scope. The Arena API's
container has no `vectorbt` (Task 8's hard constraint: nothing on a
request path may import `research/backtest.py`, directly or transitively),
so `recommendations/arena/routes.py` can never import `live.py`.

This module computes the same figures `LiveResult` carries --
CAGR, max drawdown, Sharpe, recovery, volatility, cost drag,
`return_since_launch`, `live_months`, `holds_cash` -- from the same inputs
(`portfolio_snapshots`, `fills`, `model_signals`), reusing `live_data.py`'s
hoisted DB queries and `research.curve_stats.curve_statistics` (T8-R2, also
vectorbt-free) for the arithmetic `score_curve` would otherwise supply.

**Measured equivalent, not argued.**
`tests/recommendations/test_live_stats.py`'s
`test_live_row_stats_matches_live_result_on_the_same_book` runs both this
module's `live_row_stats` and `live.py`'s `live_result` against the same
fixture (in the backend's own dev/test environment, which has `vectorbt`;
the API container never runs this comparison) and asserts every figure,
cost drag included, agrees to float precision. If a future change to
`live.py`'s cost-drag or scoring logic is not mirrored here, that test is
what goes red.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.series.keys import NIFTY_50
from paperbull.market_data.series.repository import load_series
from paperbull.recommendations.arena.live_data import (
    Curve,
    active_model_portfolios,
    booked_curve,
    cost_by_day,
    cumulative_costs,
    gross_curve,
    holds_cash,
    launch_date,
    return_since,
    whole_months,
)
from paperbull.recommendations.arena.repository import last_run_session
from paperbull.research.curve_stats import curve_statistics
from paperbull.trading.models import Portfolio

#: Duplicated from `research/champion.py`'s `LIVE_WEIGHTING_MONTHS` (T8-R10):
#: that module imports `research.backtest` (`vectorbt`) at load time, so the
#: API cannot import it. §5.7's own text ("once >= 12 months of live results
#: exist") is the source of truth for both literals; if the owner ever
#: changes `champion.py`'s constant without updating this one, the API's
#: live CAGR gating would silently disagree with the champion rule's.
LIVE_WEIGHTING_MONTHS = 12


@dataclass(frozen=True)
class LiveRowStats:
    """One strategy's (or the benchmark's) live figures, ungated.

    `cagr` is always populated here when there are >= 2 curve points --
    unlike `live.py`'s `LiveResult.cagr` property, this type does not apply
    R-J's "no CAGR before twelve live months" rule itself; the caller
    (`routes.py`) applies that gate when building the wire row, the same
    way it is the one place that decides what `None` means for every other
    field below two points.
    """

    curve: Curve
    live_months: int
    return_since_launch: Decimal | None
    cagr: float | None
    max_drawdown: float | None
    recovery_days: int | None
    recovered: bool | None
    volatility: float | None
    sharpe: float | None
    cost_drag: float
    holds_cash: bool

    @property
    def first_session(self) -> date | None:
        return self.curve[0][0] if self.curve else None

    @property
    def last_session(self) -> date | None:
        return self.curve[-1][0] if self.curve else None


def _scored(
    curve: Curve, add_back: list[Decimal] | None = None
) -> tuple[float | None, float | None, int | None, bool | None, float | None, float | None, float]:
    """`(cagr, max_drawdown, recovery_days, recovered, volatility, sharpe,
    cost_drag)` -- `(None, None, None, None, None, None, 0.0)` below two
    points, matching `live.py`'s `_scored`'s own early return."""
    if len(curve) < 2:
        return None, None, None, None, None, None, 0.0
    stats = curve_statistics(curve)
    drag = 0.0
    if add_back is not None:
        gross_stats = curve_statistics(gross_curve(curve, add_back))
        drag = gross_stats.cagr - stats.cagr
    return (
        stats.cagr,
        stats.max_drawdown,
        stats.recovery_days,
        stats.recovered,
        stats.volatility,
        stats.sharpe,
        drag,
    )


async def live_row_stats(session: AsyncSession, portfolio_id: int) -> LiveRowStats:
    """One model portfolio's live figures. Read-only, vectorbt-free."""
    portfolio = await session.get(Portfolio, portfolio_id)
    if portfolio is None:
        raise ValueError(f"portfolio {portfolio_id} does not exist")
    curve = await booked_curve(session, portfolio)
    costs = await cost_by_day(session, portfolio_id)
    cagr, max_dd, recovery_days, recovered, volatility, sharpe, drag = _scored(
        curve, cumulative_costs(curve, costs)
    )
    return LiveRowStats(
        curve=curve,
        live_months=whole_months(curve[0][0], curve[-1][0]) if curve else 0,
        return_since_launch=return_since(curve),
        cagr=cagr,
        max_drawdown=max_dd,
        recovery_days=recovery_days,
        recovered=recovered,
        volatility=volatility,
        sharpe=sharpe,
        cost_drag=drag,
        holds_cash=await holds_cash(session, portfolio_id),
    )


async def benchmark_row_stats(session: AsyncSession) -> LiveRowStats | None:
    """The benchmark's live row (R-G): the Nifty 50 series from the first

    active model portfolio's launch to the last session any of them has
    booked. `None` before any launch or booked session -- matches
    `live.py`'s `benchmark_live` exactly, vectorbt-free.
    """
    portfolios = list((await active_model_portfolios(session)).values())
    if not portfolios:
        return None
    since = min(launch_date(p) for p in portfolios)
    booked = [await last_run_session(session, p.id) for p in portfolios]
    through = max((d for d in booked if d is not None), default=None)
    if through is None:
        return None
    points = (await load_series(session, [NIFTY_50], since, through)).get(NIFTY_50, [])
    curve = tuple((p.trade_date, p.value) for p in points)
    cagr, max_dd, recovery_days, recovered, volatility, sharpe, _drag = _scored(curve)
    return LiveRowStats(
        curve=curve,
        live_months=whole_months(curve[0][0], curve[-1][0]) if curve else 0,
        return_since_launch=return_since(curve),
        cagr=cagr,
        max_drawdown=max_dd,
        recovery_days=recovery_days,
        recovered=recovered,
        volatility=volatility,
        sharpe=sharpe,
        cost_drag=0.0,
        holds_cash=False,
    )
