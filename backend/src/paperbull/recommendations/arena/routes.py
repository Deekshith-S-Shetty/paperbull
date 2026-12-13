"""`GET /arena`, `GET /arena/strategies/{code}` (M3e Task 8; spec §5.7, §8.2).

**The Arena API's container has no `vectorbt`, and the live API on port
8000 runs this working tree with `--reload`.** `research/backtest.py` does
`import vectorbt` unconditionally at module scope, so importing *anything*
from it -- or from any module that imports it, even transitively -- would
crash this router's import the moment `api/app.py` wires it in, which would
crash the whole API's startup under `--reload`. This module therefore never
imports `research.backtest`, `research.champion`,
`recommendations.arena.live`, `.champions`, `.backtests`, `.launch`,
`.runner` or `.registry` -- every one of those reaches
`research.backtest` within a hop or two (`live.py` directly;
`champions.py`/`backtests.py`/`launch.py`/`runner.py` directly or through
`live.py`/`registry.py`; `registry.py` through `research.entrants.
mom_regime`, the one stateful entrant that needs `rebalance_bucket`).

What this module reads instead, every one of them vectorbt-free (and
proved so by `tests/api/test_arena_api.py`'s
`test_the_arena_api_starts_without_vectorbt`, this task's analogue of
`test_the_worker_and_beat_start_without_vectorbt`):

- `recommendations/arena/repository.py` and `.models` -- plain reads of
  `strategies`, `strategy_backtests` and `strategy_champions`;
- `recommendations/arena/live_data.py` and `.live_stats` (T8-R3) -- a
  second, hand-rolled implementation of `live.py`'s live-record reader,
  for `mode=live`, proved equivalent to it in
  `tests/recommendations/test_live_stats.py` (which runs in the backend's
  own dev/test environment, where `vectorbt` is installed; this route
  never performs that comparison itself);
- `research/curve_stats.py` (T8-R2) -- also extended this task with a
  vectorbt-free `cagr`/`max_drawdown`/`sharpe`, for the same reason;
- `trading.models`, `market_data.instruments.models`, `research.strategy`,
  `research.numeric` -- already vectorbt-free.

**The champion marker is never recomputed here.** `is_champion`,
`champion_since` and (for the champion's own row only) `holds_cash` are
read from the latest `strategy_champions` row for the matching
`(horizon, ranking)` -- never from comparing this response's own CAGR
figures, which `choose_champion`'s hysteresis and hazard rules (M3e Task 3)
could disagree with. See T8-R4.

**Every ratio figure is `Ratio`-typed** (a `Decimal` with a `PlainSerializer`,
defined below), so FastAPI/pydantic serialise it as a plain-decimal JSON
string on the wire -- the same convention `/market/mood` and
`trading/routes.py` use, never a raw `float` and never scientific notation.
See T8-R8.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, PlainSerializer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.api.deps import AppSettings, Authed, DbSession
from paperbull.market_data.instruments.models import Instrument
from paperbull.recommendations.arena.live_data import Curve, active_model_portfolios, launch_date
from paperbull.recommendations.arena.live_stats import (
    LIVE_WEIGHTING_MONTHS,
    LiveRowStats,
    benchmark_row_stats,
    live_row_stats,
)
from paperbull.recommendations.arena.models import ModelSignal, Strategy, StrategyBacktest
from paperbull.recommendations.arena.repository import (
    RATIO_SCALE,
    all_strategies,
    get_strategy,
    latest_backtests,
    latest_champions,
)
from paperbull.research.numeric import from_float
from paperbull.research.strategy import Horizon
from paperbull.trading.models import Holding

router = APIRouter(tags=["arena"])

#: §5.7's default-view gate, restated as a literal (T8-R10): `research.
#: champion.DRAWDOWN_LIMIT` is the same `0.25`, but that module imports
#: `research.backtest` (`vectorbt`) at load time, which this router may
#: never import. *Cost if wrong:* if the owner ever changes the spec's
#: drawdown limit, `champion.py` and this literal must be updated together,
#: or the leaderboard's `constraint_met` badge disagrees with the rule that
#: actually chose the champion.
DRAWDOWN_LIMIT = Decimal("0.25")

#: `recommendations/arena/backtests.py`'s `RANKING_WINDOW_CHOICES` (T8-R10),
#: restated as a literal for the same vectorbt reason (that module imports
#: `research.backtest` for `run_simulation`/`score_curve`). *Cost if
#: wrong:* if the owner ever adds a third ranking-window choice, this
#: dict and `backtests.py`'s must be extended together, or the API reads a
#: window the backtest cycle no longer recognises.
RANKING_WINDOW_CHOICES: dict[str, date] = {
    "2022": date(2022, 1, 3),
    "2018": date(2018, 1, 1),
}

_INDEX_SCALE = Decimal("0.0001")  # matches trading/benchmark.py's own `_LEVEL`


def _other_window(key: str) -> str:
    return "2018" if key == "2022" else "2022"


#: Every `Decimal` figure on this router's wire goes through this type
#: rather than a bare `Decimal` field (M3b Task 8's own "a field with a
#: default drops out of OpenAPI's `required`" trap has a sibling here:
#: `Decimal.__str__` switches to scientific notation once the adjusted
#: exponent drops below -6, so a *zero* at `RATIO_SCALE` (10 dp) --
#: `cost_drag`/`turnover` on the benchmark's own rows, measured for real on
#: `nifty50_bh` -- would serialise as `"0E-10"`, not a number any chart or
#: `formatPct` can parse. `trading/routes.py`'s `_plain` fixes the same
#: defect for an 8 dp quantity; `format(value, "f")` is that same fix,
#: applied once here for every ratio field this router serves.
Ratio = Annotated[Decimal, PlainSerializer(lambda v: format(v, "f"), return_type=str)]


# ------------------------------------------------------------------ wire shapes --


class WindowOut(BaseModel):
    kind: str
    start: date | None
    end: date | None


class RowOut(BaseModel):
    code: str
    name: str
    horizon: str
    is_benchmark: bool
    rank: int | None
    cagr: Ratio | None
    return_since_launch: Ratio | None
    max_drawdown: Ratio | None
    recovery_days: int | None
    recovered: bool | None
    volatility: Ratio | None
    sharpe: Ratio | None
    turnover: Ratio
    cost_drag: Ratio
    trades: int
    constraint_met: bool
    is_champion: bool
    champion_since: date | None
    holds_cash: bool
    live_months: int


class CurvePointOut(BaseModel):
    date: date
    value: Ratio


class CurveSeriesOut(BaseModel):
    code: str
    points: list[CurvePointOut]


class CurvesOut(BaseModel):
    base_date: date | None
    series: list[CurveSeriesOut]
    benchmark: list[CurvePointOut]


class ExtendedOut(BaseModel):
    window: WindowOut
    rows: list[RowOut]


class ArenaOut(BaseModel):
    mode: str
    ranking: str
    window: WindowOut
    rows: list[RowOut]
    curves: CurvesOut
    extended: ExtendedOut | None


class CalendarReturnOut(BaseModel):
    year: int
    return_pct: Ratio
    partial: bool


class DeclineSummaryOut(BaseModel):
    reason: str
    held_positive: bool
    count: int


class WindowRowOut(BaseModel):
    window_kind: str
    oos_start: date
    oos_end: date
    cagr: Ratio
    max_drawdown: Ratio
    recovery_days: int | None
    recovered: bool
    volatility: Ratio
    sharpe: Ratio
    turnover: Ratio
    cost_drag: Ratio
    trades: int
    holds_cash: bool
    calendar_returns: list[CalendarReturnOut]
    declines: list[DeclineSummaryOut]


class LiveSummaryOut(BaseModel):
    portfolio_id: int
    launched_on: date
    live_months: int
    return_since_launch: Ratio | None
    cagr: Ratio | None
    max_drawdown: Ratio | None
    recovery_days: int | None
    recovered: bool | None
    volatility: Ratio | None
    sharpe: Ratio | None
    cost_drag: Ratio
    holds_cash: bool


class ArenaHoldingOut(BaseModel):
    instrument_id: int
    symbol: str
    name: str
    qty: Ratio
    avg_cost: Ratio


class SignalOut(BaseModel):
    instrument_id: int
    symbol: str
    side: str
    status: str
    reason: str
    qty: Ratio | None
    weight: Ratio | None
    decline_reason: str | None


class LatestRebalanceOut(BaseModel):
    signal_date: date
    signals: list[SignalOut]


class StrategyDetailOut(BaseModel):
    code: str
    name: str
    description: str
    horizon: str
    rebalance: str
    is_benchmark: bool
    windows: list[WindowRowOut]
    live: LiveSummaryOut | None
    holdings: list[ArenaHoldingOut]
    latest_rebalance: LatestRebalanceOut | None


# ------------------------------------------------------------------------ helpers --


def _ratio(value: float | Decimal | None) -> Decimal | None:
    """Every ratio this router sends over the wire is quantised to

    `RATIO_SCALE` (T8-R7's quantise-consistently rule, applied beyond just
    `calendar_returns`): the same scale `strategy_backtests`' own
    NUMERIC(16,10) columns store at, so a backtest-mode figure (read
    straight from the column) and a live-mode figure (converted here from
    a freshly computed `float`) are never distinguishable by precision
    alone.
    """
    if value is None:
        return None
    if isinstance(value, Decimal):
        return value.quantize(RATIO_SCALE, rounding=ROUND_HALF_UP)
    return from_float(value, RATIO_SCALE)


def _equity_curve_from_json(raw: Any) -> Curve:
    """`[[date_iso, "decimal-string"], ...]` (R-L) back into the `(date,

    Decimal)` curve shape the rest of this module works with."""
    return tuple((date.fromisoformat(d), Decimal(v)) for d, v in raw)


def _calendar_returns_out(raw: Any) -> list[CalendarReturnOut]:
    """T8-R7: `strategy_backtests.calendar_returns` stores raw JSON floats

    (a known whole-branch review item -- the column itself is unchanged by
    this task). Every value is quantised through `_ratio` before it
    reaches the wire, so the API itself never emits a raw float even though
    the stored column still holds one.

    **The stored key is `"return"`, not `"return_pct"`** --
    `backtests.py`'s `_calendar_returns_json` writes `{"year":
    r.year, "return": r.return_pct, "partial": r.partial}`, renaming the
    dataclass field on the way into JSON. `CalendarReturn.return_pct`
    (`research/curve_stats.py`) is never the stored spelling; this reads
    the column's own key, confirmed against real rows (measured 2026-12-12,
    read-only against `paperbull`), not the dataclass's.
    """
    return [
        CalendarReturnOut(
            year=entry["year"],
            return_pct=_ratio(entry["return"]) or Decimal("0E-10"),
            partial=entry["partial"],
        )
        for entry in raw
    ]


def _declines_out(raw: Any) -> list[DeclineSummaryOut]:
    return [
        DeclineSummaryOut(
            reason=entry["reason"], held_positive=entry["held_positive"], count=entry["count"]
        )
        for entry in raw
    ]


def _ranking_window_start(settings_window: str | None) -> date | None:
    if settings_window is None:
        return None
    return RANKING_WINDOW_CHOICES[settings_window]


async def _champions_by_horizon(session: AsyncSession, ranking: str) -> dict[str, Any]:
    rows = await latest_champions(session)
    return {r.horizon: r for r in rows if r.ranking == ranking}


def _champion_flag(rationale: Any, key: str) -> bool | None:
    if not isinstance(rationale, dict):
        return None
    value = rationale.get(key)
    if value is None:
        return None
    return bool(value == "true")


def _rank_rows(rows: list[RowOut]) -> None:
    """Assigns `rank` in place: 1..N by descending `cagr`, computed

    separately **within each horizon slot** (T8-R5) -- a positional
    entrant's CAGR is not compared against a long-term one's, because the
    champion rule itself never compares across slots. The benchmark (and
    any row with no `cagr` to rank, e.g. a live row under two booked
    sessions) keeps `rank = None`.
    """
    by_horizon: dict[str, list[RowOut]] = defaultdict(list)
    for row in rows:
        if not row.is_benchmark and row.cagr is not None:
            by_horizon[row.horizon].append(row)
    for group in by_horizon.values():
        group.sort(key=lambda r: r.cagr, reverse=True)  # type: ignore[arg-type,return-value]
        for i, row in enumerate(group, start=1):
            row.rank = i


_HORIZON_ORDER = [Horizon.SWING.value, Horizon.POSITIONAL.value, Horizon.LONG_TERM.value]


def _sort_key(row: RowOut) -> tuple[int, int]:
    """Benchmark first, then slot order, then rank ascending (unranked

    rows -- no `cagr` to rank -- sort after every ranked row in their slot,
    by `code` for determinism)."""
    if row.is_benchmark:
        return (-1, 0)
    slot = (
        _HORIZON_ORDER.index(row.horizon) if row.horizon in _HORIZON_ORDER else len(_HORIZON_ORDER)
    )
    return (slot, row.rank if row.rank is not None else 10_000)


def _backtest_row(
    backtest: StrategyBacktest,
    strategy: Strategy,
    champion: Any,
) -> RowOut:
    is_benchmark = strategy.horizon == "benchmark"
    is_champion = champion is not None and champion.strategy_code == strategy.code
    holds_cash = backtest.final_selection_empty
    if is_champion:
        flag = _champion_flag(champion.rationale, "holds_cash")
        if flag is not None:
            holds_cash = flag
    return RowOut(
        code=strategy.code,
        name=strategy.name,
        horizon=strategy.horizon,
        is_benchmark=is_benchmark,
        rank=None,
        cagr=_ratio(backtest.cagr),
        return_since_launch=_curve_return_since(_equity_curve_from_json(backtest.equity_curve)),
        max_drawdown=_ratio(backtest.max_drawdown),
        recovery_days=backtest.recovery_days,
        recovered=backtest.recovered,
        volatility=_ratio(backtest.volatility),
        sharpe=_ratio(backtest.sharpe),
        turnover=_ratio(backtest.turnover) or Decimal("0E-10"),
        cost_drag=_ratio(backtest.cost_drag) or Decimal("0E-10"),
        trades=backtest.trades,
        constraint_met=backtest.max_drawdown <= DRAWDOWN_LIMIT,
        is_champion=is_champion,
        champion_since=champion.since if is_champion else None,
        holds_cash=holds_cash,
        live_months=0,
    )


def _curve_return_since(curve: Curve) -> Decimal | None:
    if len(curve) < 1:
        return None
    first, last = curve[0][1], curve[-1][1]
    if first == 0:
        return None
    return (last / first - 1).quantize(RATIO_SCALE, rounding=ROUND_HALF_UP)


def _live_row(
    strategy: Strategy,
    stats: LiveRowStats,
    champion: Any,
) -> RowOut:
    is_champion = champion is not None and champion.strategy_code == strategy.code
    cagr = stats.cagr if stats.live_months >= LIVE_WEIGHTING_MONTHS else None
    holds_cash = stats.holds_cash
    if is_champion:
        flag = _champion_flag(champion.rationale, "holds_cash")
        if flag is not None:
            holds_cash = flag
    return RowOut(
        code=strategy.code,
        name=strategy.name,
        horizon=strategy.horizon,
        is_benchmark=strategy.horizon == "benchmark",
        rank=None,
        cagr=_ratio(cagr),
        return_since_launch=stats.return_since_launch,
        max_drawdown=_ratio(stats.max_drawdown),
        recovery_days=stats.recovery_days,
        recovered=stats.recovered,
        volatility=_ratio(stats.volatility),
        sharpe=_ratio(stats.sharpe),
        turnover=Decimal("0E-10"),  # T7-R12: live trades/turnover are structurally zero
        cost_drag=_ratio(stats.cost_drag) or Decimal("0E-10"),
        trades=0,
        # Compared at `RATIO_SCALE`, as `research.champion.within_drawdown_limit`
        # compares at `_PLACES` (T11-R5): `score_curve` reports a drawdown of
        # exactly 25 % as 0.2500000000000001, which the rule counts as met.
        constraint_met=(
            stats.max_drawdown is not None
            and from_float(stats.max_drawdown, RATIO_SCALE) <= DRAWDOWN_LIMIT
        ),
        is_champion=is_champion,
        champion_since=champion.since if is_champion else None,
        holds_cash=holds_cash,
        live_months=stats.live_months,
    )


def _shared_base_date(curves: list[Curve]) -> date | None:
    """The latest "first date" among every curve (T8-R9): the base every

    curve has reached by then, so indexing never divides by a value a
    shorter-lived curve has not recorded yet."""
    starts = [c[0][0] for c in curves if c]
    return max(starts, default=None)


def _indexed(curve: Curve, base_date: date | None) -> list[CurvePointOut]:
    if base_date is None or not curve:
        return []
    base_value = next((v for d, v in curve if d == base_date), None)
    if base_value is None or base_value == 0:
        return []
    return [
        CurvePointOut(
            date=d, value=(v / base_value * 100).quantize(_INDEX_SCALE, rounding=ROUND_HALF_UP)
        )
        for d, v in curve
    ]


# --------------------------------------------------------------------- GET /arena --


@router.get("/arena")
async def get_arena(
    db: DbSession,
    settings: AppSettings,
    _: Authed,
    horizon: str = Query("all"),
    ranking: str = Query("default"),
    mode: str = Query("backtest"),
) -> ArenaOut:
    if horizon not in ("all", "swing", "positional", "long_term"):
        raise HTTPException(status_code=422, detail=f"invalid horizon: {horizon!r}")
    if ranking not in ("default", "max_return"):
        raise HTTPException(status_code=422, detail=f"invalid ranking: {ranking!r}")
    if mode not in ("backtest", "live"):
        raise HTTPException(status_code=422, detail=f"invalid mode: {mode!r}")

    strategies = {s.code: s for s in await all_strategies(db) if s.enabled}
    champions = await _champions_by_horizon(db, ranking)

    rows: list[RowOut] = []
    curves: list[tuple[str, Curve]] = []
    window = WindowOut(kind=mode, start=None, end=None)

    if mode == "backtest":
        ranking_window = settings.arena_ranking_window
        oos_start = _ranking_window_start(ranking_window)
        backtests = await latest_backtests(db, "oos", oos_start=oos_start)
        ends = [b.oos_end for b in backtests]
        window = WindowOut(
            kind="oos",
            start=oos_start,
            end=max(ends) if ends else None,
        )
        for backtest in backtests:
            strategy = strategies.get(backtest.strategy_code)
            if strategy is None:
                continue
            champion = champions.get(strategy.horizon)
            rows.append(_backtest_row(backtest, strategy, champion))
            curves.append((strategy.code, _equity_curve_from_json(backtest.equity_curve)))
    else:
        active = await active_model_portfolios(db)
        live_starts: list[date] = []
        live_ends: list[date] = []
        for strategy in strategies.values():
            portfolio = active.get(strategy.code)
            if portfolio is None:
                continue
            stats = await live_row_stats(db, portfolio.id)
            if not stats.curve:
                continue
            champion = champions.get(strategy.horizon)
            rows.append(_live_row(strategy, stats, champion))
            curves.append((strategy.code, stats.curve))
            if stats.first_session is not None:
                live_starts.append(stats.first_session)
            if stats.last_session is not None:
                live_ends.append(stats.last_session)

        benchmark_strategy = next(
            (s for s in strategies.values() if s.horizon == "benchmark"), None
        )
        if benchmark_strategy is not None:
            bench_stats = await benchmark_row_stats(db)
            if bench_stats is not None and bench_stats.curve:
                champion = champions.get(benchmark_strategy.horizon)
                rows.append(_live_row(benchmark_strategy, bench_stats, champion))
                curves.append((benchmark_strategy.code, bench_stats.curve))

        window = WindowOut(
            kind="live",
            start=min(live_starts) if live_starts else None,
            end=max(live_ends) if live_ends else None,
        )

    # T8-R6: the benchmark is kept for every single-slot filter too, since
    # `strategies.horizon` stores the literal "benchmark" for it (R-L) and
    # never equals a slot name -- a bare equality filter would drop it.
    if horizon != "all":
        rows = [r for r in rows if r.horizon == horizon or r.is_benchmark]
        kept_codes = {r.code for r in rows}
        curves = [(code, curve) for code, curve in curves if code in kept_codes]

    _rank_rows(rows)
    rows.sort(key=_sort_key)

    benchmark_curve = next(
        (
            curve
            for code, curve in curves
            if strategies.get(code) is not None and strategies[code].horizon == "benchmark"
        ),
        (),
    )
    entrant_curves = [
        (code, curve)
        for code, curve in curves
        if not (strategies.get(code) is not None and strategies[code].horizon == "benchmark")
    ]
    base_date = _shared_base_date([c for _c, c in curves])
    curves_out = CurvesOut(
        base_date=base_date,
        series=[
            CurveSeriesOut(code=code, points=_indexed(curve, base_date))
            for code, curve in entrant_curves
        ],
        benchmark=_indexed(benchmark_curve, base_date),
    )

    extended_out: ExtendedOut | None = None
    if mode == "backtest":
        ranking_window = settings.arena_ranking_window
        extended_start = (
            RANKING_WINDOW_CHOICES[_other_window(ranking_window)]
            if ranking_window is not None
            else None
        )
        extended_backtests = await latest_backtests(db, "extended", oos_start=extended_start)
        extended_rows = []
        for backtest in extended_backtests:
            strategy = strategies.get(backtest.strategy_code)
            if strategy is None:
                continue
            if horizon != "all" and not (
                strategy.horizon == horizon or strategy.horizon == "benchmark"
            ):
                continue
            extended_rows.append(_backtest_row(backtest, strategy, None))
        _rank_rows(extended_rows)
        extended_rows.sort(key=_sort_key)
        ends = [b.oos_end for b in extended_backtests]
        extended_out = ExtendedOut(
            window=WindowOut(
                kind="extended",
                start=extended_start,
                end=max(ends) if ends else None,
            ),
            rows=extended_rows,
        )

    return ArenaOut(
        mode=mode,
        ranking=ranking,
        window=window,
        rows=rows,
        curves=curves_out,
        extended=extended_out,
    )


# ------------------------------------------------------- GET /arena/strategies/{code} --


def _window_row_out(backtest: StrategyBacktest) -> WindowRowOut:
    return WindowRowOut(
        window_kind=backtest.window_kind,
        oos_start=backtest.oos_start,
        oos_end=backtest.oos_end,
        cagr=_ratio(backtest.cagr) or Decimal("0E-10"),
        max_drawdown=_ratio(backtest.max_drawdown) or Decimal("0E-10"),
        recovery_days=backtest.recovery_days,
        recovered=backtest.recovered,
        volatility=_ratio(backtest.volatility) or Decimal("0E-10"),
        sharpe=_ratio(backtest.sharpe) or Decimal("0E-10"),
        turnover=_ratio(backtest.turnover) or Decimal("0E-10"),
        cost_drag=_ratio(backtest.cost_drag) or Decimal("0E-10"),
        trades=backtest.trades,
        holds_cash=backtest.final_selection_empty,
        calendar_returns=_calendar_returns_out(backtest.calendar_returns),
        declines=_declines_out(backtest.declines),
    )


@router.get("/arena/strategies/{code}")
async def get_arena_strategy(code: str, db: DbSession, _: Authed) -> StrategyDetailOut:
    strategy = await get_strategy(db, code)
    if strategy is None:
        raise HTTPException(status_code=404, detail=f"unknown strategy code: {code!r}")

    oos = await latest_backtests(db, "oos")
    extended = await latest_backtests(db, "extended")
    windows = [_window_row_out(b) for b in (*oos, *extended) if b.strategy_code == code]

    live_out: LiveSummaryOut | None = None
    holdings_out: list[ArenaHoldingOut] = []
    latest_rebalance_out: LatestRebalanceOut | None = None

    active = (await active_model_portfolios(db)).get(code)
    if active is not None:
        stats = await live_row_stats(db, active.id)
        if stats.curve:
            cagr = stats.cagr if stats.live_months >= LIVE_WEIGHTING_MONTHS else None
            live_out = LiveSummaryOut(
                portfolio_id=active.id,
                launched_on=launch_date(active),
                live_months=stats.live_months,
                return_since_launch=stats.return_since_launch,
                cagr=_ratio(cagr),
                max_drawdown=_ratio(stats.max_drawdown),
                recovery_days=stats.recovery_days,
                recovered=stats.recovered,
                volatility=_ratio(stats.volatility),
                sharpe=_ratio(stats.sharpe),
                cost_drag=_ratio(stats.cost_drag) or Decimal("0E-10"),
                holds_cash=stats.holds_cash,
            )

        holdings_out = await _holdings_for(db, active.id)
        latest_rebalance_out = await _latest_rebalance_for(db, active.id)

    return StrategyDetailOut(
        code=strategy.code,
        name=strategy.name,
        description=strategy.description,
        horizon=strategy.horizon,
        rebalance=strategy.rebalance,
        is_benchmark=strategy.horizon == "benchmark",
        windows=windows,
        live=live_out,
        holdings=holdings_out,
        latest_rebalance=latest_rebalance_out,
    )


async def _holdings_for(db: AsyncSession, portfolio_id: int) -> list[ArenaHoldingOut]:
    rows = await db.execute(
        select(Holding, Instrument)
        .join(Instrument, Instrument.id == Holding.instrument_id)
        .where(Holding.portfolio_id == portfolio_id, Holding.qty > 0)
        .order_by(Instrument.symbol)
    )
    return [
        ArenaHoldingOut(
            instrument_id=instrument.id,
            symbol=instrument.symbol,
            name=instrument.name,
            qty=holding.qty,
            avg_cost=holding.avg_cost,
        )
        for holding, instrument in rows.tuples()
    ]


async def _latest_rebalance_for(db: AsyncSession, portfolio_id: int) -> LatestRebalanceOut | None:
    latest_date = await db.scalar(
        select(ModelSignal.signal_date)
        .where(ModelSignal.portfolio_id == portfolio_id)
        .order_by(ModelSignal.signal_date.desc())
        .limit(1)
    )
    if latest_date is None:
        return None
    rows = await db.execute(
        select(ModelSignal, Instrument)
        .join(Instrument, Instrument.id == ModelSignal.instrument_id)
        .where(ModelSignal.portfolio_id == portfolio_id, ModelSignal.signal_date == latest_date)
        .order_by(Instrument.symbol)
    )
    signals = [
        SignalOut(
            instrument_id=instrument.id,
            symbol=instrument.symbol,
            side=signal.side,
            status=signal.status,
            reason=signal.reason,
            qty=signal.qty,
            weight=signal.weight,
            decline_reason=signal.decline_reason,
        )
        for signal, instrument in rows.tuples()
    ]
    return LatestRebalanceOut(signal_date=latest_date, signals=signals)
