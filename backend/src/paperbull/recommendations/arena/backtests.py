"""`make arena-backtest [WRITE=1] [WINDOW=oos|extended|both]`: the backtest
cycle that runs every §5.7 entrant's out-of-sample backtest and stores it.

**One `SET TRANSACTION READ ONLY` transaction per (entrant, window), plus
one further write transaction for the whole cycle -- never one shared
across everything.** (Fix round F7: this heading used to say "two
transactions per (entrant, window)", which overstated it -- there is
exactly one write transaction total, not one per cell.) Each simulation
(`run_simulation`, or `score_curve` for the one benchmark row) runs in its
own read-only session, rolled back unconditionally once it returns --
Postgres itself refuses a write inside it, not merely this module's own
discipline (witnessed directly, fix round F3:
`test_an_entrant_that_writes_through_its_own_session_is_refused_and_leaves_no_trace`).
The writes, when `write=True`, happen afterwards in one separate session
that commits once, after every simulation has already finished and been
read back into plain Python values. **No row from a simulation's own
transaction is ever carried into the write transaction** -- only the
`BacktestRow`s this module builds from what each simulation returned.

**`nifty50_bh` is scored by `score_curve` over its index series, never by
`run_simulation`.** It is `EntrantSpec.is_benchmark`; an index is not
tradeable (`select()` always returns `[]`), so running it through the
engine would correctly report a book that never traded and uselessly waste
a transaction saying so (see `entrants/nifty50_bh.py`'s own docstring).

**`mom_regime` gets no `2018` row.** `market_mood_daily` is scored
continuously only from 2022-01-03 (M3b); any window asking for a backtest
that starts before that date is skipped for any `EntrantSpec.needs_mood`
entrant -- today, only `mom_regime` -- and recorded in `CycleReport.skipped`
rather than raised, so a cycle over both windows still produces the other
six entrants' rows.

**`final_selection_empty` is read from the last rebalance's `select()`
output**, for R-F's `holds_cash`: a cash-sitting champion's backtest should
say so. `research/backtest.py` has no hook for this (`_Simulation` never
exposes the raw `TargetPosition` list it acted on), and this task's own
file list does not touch that module, so `_SelectSpy` wraps the entrant
instead: it forwards every `select()` call to the real entrant and keeps
only the last answer. `_Simulation` calls `self._strategy.select(...)`
exactly where it always did; the spy is functionally invisible to it.

**Storage rounds the equity curve to 2 dp** (Task 4 review advice: a
full-precision curve runs 45-70 kB per row). `curve_statistics` and
`score_curve`/`_statistics` still see the curve at its native precision --
rounding happens once, on the copy that is actually stored.

**Ratios are `Decimal` only at the storage boundary.** Every statistic this
module computes (`BacktestResult`, `CurveStats`) is a `float`; `from_float`
(`research/numeric.py`) converts to `recommendations.arena.repository.
RATIO_SCALE` (`NUMERIC(16,10)`, the same scale `research/champion.py`'s
`_PLACES` reads at) only when building a `BacktestRow`, never earlier.

**`calendar_returns` and `declines` carry no `Decimal` and so need no
string conversion at the JSONB boundary.** T4-R4 flagged that whichever
task gave these two columns their shape must keep the project's
Decimal-as-string rule if a `Decimal` ever reaches them. Neither does:
`calendar_returns` is `CurveStats.calendar_returns`, itself built from
`float` ratios, and `declines` is grouped into plain `int` counts keyed by
`(reason: str, held_positive: bool)`. `repository.py`'s rule binds a value
that *carries* a `Decimal`; these two values never do, so nothing here
needs the conversion `_equity_curve_json` performs for the one column that
does.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from paperbull.config import Settings, get_settings
from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.series.keys import NIFTY_50
from paperbull.market_data.series.repository import load_series
from paperbull.platform.clock import Clock, SystemClock
from paperbull.platform.db import make_engine, make_sessionmaker
from paperbull.recommendations.arena.registry import ENTRANTS, EntrantSpec
from paperbull.recommendations.arena.repository import (
    RATIO_SCALE,
    BacktestRow,
    StrategyRow,
    upsert_backtest,
    upsert_strategies,
)
from paperbull.research.backtest import BacktestResult, Decline, run_simulation, score_curve
from paperbull.research.champion import BENCHMARK_CODES
from paperbull.research.curve_stats import CalendarReturn, curve_statistics
from paperbull.research.numeric import MONEY_SCALE, from_float
from paperbull.research.strategy import Strategy, TargetPosition
from paperbull.trading.charge_repository import rates_for
from paperbull.trading.charges import ChargeRates

if TYPE_CHECKING:
    from paperbull.recommendations.arena.champions import ChampionRow

log = logging.getLogger("paperbull.recommendations.arena.backtests")

#: R-D: the two windows the owner chose between. The owner decided "2022"
#: on 2026-12-09 (`config.py`'s `arena_ranking_window` default); the other
#: key is always the `extended`, display-only window.
RANKING_WINDOW_CHOICES: dict[str, date] = {
    "2022": date(2022, 1, 3),
    "2018": date(2018, 1, 1),
}

#: Pre-flight 6 / M3b: `market_mood_daily` is scored continuously from this
#: date on, with no NULL after it. A window starting earlier has no mood for
#: an `EntrantSpec.needs_mood` entrant to read, so such an entrant is
#: skipped for it (today, only `mom_regime`, and only the `2018` window).
MOOD_AVAILABLE_FROM = date(2022, 1, 3)

SessionFactory = Callable[[], AsyncSession]


class _SelectSpy:
    """Forwards `select()` to `inner` and remembers only the last answer.

    See the module docstring: this is how `final_selection_empty` is read
    without reaching into `_Simulation`'s private bookkeeping or changing
    `research/backtest.py`'s contract. It satisfies the `Strategy` protocol
    (`code`, `horizon`, `rebalance`, `select`) by delegating every
    attribute to `inner`, so `_Simulation` cannot tell it apart from the
    entrant it wraps.
    """

    def __init__(self, inner: Strategy) -> None:
        self._inner = inner
        self.code = inner.code
        self.horizon = inner.horizon
        self.rebalance = inner.rebalance
        self.calls = 0
        self.last_selection: list[TargetPosition] = []

    async def select(self, as_of: date, data: Any) -> list[TargetPosition]:
        targets = await self._inner.select(as_of, data)
        self.calls += 1
        self.last_selection = targets
        return targets


@dataclass(frozen=True)
class BacktestOutcome:
    """One (entrant, window) cell the cycle produced."""

    strategy_code: str
    window_kind: str
    row: BacktestRow


@dataclass(frozen=True)
class SkippedEntrant:
    """One (entrant, window) cell the cycle deliberately did not run."""

    strategy_code: str
    window_kind: str
    reason: str


@dataclass(frozen=True)
class CycleReport:
    """`run_cycle`'s result. `wrote` is `write` echoed back, so a caller
    that only has the report can tell a dry run from a real one."""

    outcomes: tuple[BacktestOutcome, ...]
    skipped: tuple[SkippedEntrant, ...]
    wrote: bool
    #: The evaluation a written cycle ends with (Task 7, R-E: "re-evaluated
    #: after each walk-forward cycle"), `basis = 'walk_forward'`. Empty on a
    #: dry run: a dry run's figures are not stored, and the champion reads
    #: stored rows.
    champions: tuple[ChampionRow, ...] = ()


def _window_start(window_kind: str, ranking_key: str) -> date:
    """`RANKING_WINDOW_CHOICES[ranking_key]` for `"oos"`, the other key's
    date for `"extended"` (R-D: the two windows are always complements)."""
    other_key = "2018" if ranking_key == "2022" else "2022"
    key = ranking_key if window_kind == "oos" else other_key
    return RANKING_WINDOW_CHOICES[key]


def _strategy_row(spec: EntrantSpec) -> StrategyRow:
    """One `strategies` row from the registry (R-L: `'benchmark'` for
    `BENCHMARK_CODES`, never the class's own `Horizon.LONG_TERM`)."""
    instance = spec.factory()
    assert (spec.code in BENCHMARK_CODES) == spec.is_benchmark, (
        f"{spec.code}: registry.is_benchmark disagrees with champion.BENCHMARK_CODES"
    )
    horizon = "benchmark" if spec.is_benchmark else str(instance.horizon)
    return StrategyRow(
        code=spec.code,
        name=spec.name,
        horizon=horizon,
        rebalance=str(instance.rebalance),
        description=spec.description,
        is_ml=False,
        enabled=True,
    )


def _summarise_declines(declines: Sequence[Decline]) -> list[dict[str, Any]]:
    """Counted by `(reason, held > 0)` -- a `Decline`'s `held` field, not
    its quantity. No `Decimal` reaches this value (see the module
    docstring), so it needs no string conversion at the JSONB boundary."""
    counts: dict[tuple[str, bool], int] = {}
    for decline in declines:
        key = (decline.reason, decline.held > 0)
        counts[key] = counts.get(key, 0) + 1
    return [
        {"reason": reason, "held_positive": held_positive, "count": count}
        for (reason, held_positive), count in sorted(counts.items())
    ]


def _calendar_returns_json(returns: Sequence[CalendarReturn]) -> list[dict[str, Any]]:
    """No `Decimal` reaches this value either; see the module docstring."""
    return [{"year": r.year, "return": r.return_pct, "partial": r.partial} for r in returns]


def _round_curve(curve: Sequence[tuple[date, Any]]) -> list[tuple[date, Any]]:
    """Round every stored equity-curve value to 2 dp (Task 4 review
    advice). Statistics are computed on the full-precision curve before
    this is ever called; this is the stored copy only."""
    return [(day, value.quantize(MONEY_SCALE, rounding=ROUND_HALF_UP)) for day, value in curve]


async def _run_one(
    session: AsyncSession,
    spec: EntrantSpec,
    *,
    window_kind: str,
    start: date,
    end: date,
    rates: ChargeRates,
) -> BacktestRow:
    """One (entrant, window)'s `BacktestRow`, from a single read-only
    simulation (or `score_curve` read, for the benchmark)."""
    curve: tuple[tuple[date, Any], ...]
    if spec.is_benchmark:
        series = await load_series(session, [NIFTY_50], start, end)
        points = series.get(NIFTY_50, [])
        curve = tuple((point.trade_date, point.value) for point in points)
        if len(curve) < 2:
            raise ValueError(f"{spec.code}: fewer than two {NIFTY_50} points in [{start}, {end}]")
        result: BacktestResult = score_curve(curve)
        declines: tuple[Decline, ...] = ()
        # `nifty50_bh.select()` is always `[]` by definition (an index is
        # not tradeable) -- no DB call is needed to know that.
        final_selection_empty = True
    else:
        strategy = spec.factory()
        spy = _SelectSpy(strategy)
        run = await run_simulation(session, spy, start=start, end=end, rates=rates)
        curve = run.equity_curve
        result = run.result
        declines = run.declines
        final_selection_empty = len(spy.last_selection) == 0

    stats = curve_statistics(curve)
    return BacktestRow(
        strategy_code=spec.code,
        window_kind=window_kind,
        data_snapshot_date=end,
        oos_start=start,
        oos_end=end,
        cagr=from_float(result.cagr_after_costs, RATIO_SCALE),
        max_drawdown=from_float(result.max_drawdown, RATIO_SCALE),
        recovery_days=stats.recovery_days,
        recovered=stats.recovered,
        volatility=from_float(stats.volatility, RATIO_SCALE),
        sharpe=from_float(result.sharpe, RATIO_SCALE),
        hit_rate=from_float(result.hit_rate, RATIO_SCALE),
        avg_win=from_float(result.avg_win, RATIO_SCALE),
        avg_loss=from_float(result.avg_loss, RATIO_SCALE),
        turnover=from_float(result.turnover, RATIO_SCALE),
        cost_drag=from_float(result.cost_drag, RATIO_SCALE),
        trades=result.trades,
        final_selection_empty=final_selection_empty,
        calendar_returns=_calendar_returns_json(stats.calendar_returns),
        declines=_summarise_declines(declines),
        equity_curve=_round_curve(curve),
    )


async def latest_session(sm: async_sessionmaker[AsyncSession]) -> date:
    """The most recent `candles_daily.trade_date` -- "the latest stored
    trading session", read inside its own `SET TRANSACTION READ ONLY`
    session, rolled back. Shared by the CLI (`_main`, the `--end` default)
    and the worker task (`worker/tasks.py::_arena_backtest_semiannual`,
    fix round F1): both need "today" and "the latest session" to be able
    to disagree, because a session that fires before the evening's EOD
    ingest sees no candle for "today" at all.
    """
    async with sm() as session:
        await session.execute(text("SET TRANSACTION READ ONLY"))
        found = await session.scalar(select(func.max(CandleDaily.trade_date)))
        await session.rollback()
    if found is None:
        raise RuntimeError("candles_daily is empty: nothing to backtest")
    return found


async def _ensure_write_is_safe(session: AsyncSession, settings: Settings) -> None:
    """The three conditions the plan's own trap names: the ranking window
    is decided, the succession milestone's migration (`0022`) is applied,
    and its data has actually landed. Raises `RuntimeError` naming whichever
    fails first; never silently downgrades to a dry run.

    **Called twice by `run_cycle`** (fix round F5): once before the sweep
    (so a bad `alembic_version` or an empty `instrument_successions` fails
    in seconds, not after the ~28-minute run) and once more immediately
    before the commit (defense in depth against a flag flipped mid-run).
    """
    if settings.arena_ranking_window is None:
        raise RuntimeError(
            "arena_ranking_window is unset: the owner has not chosen the ranking "
            "window (R-D); refusing to write"
        )
    version = await session.scalar(text("SELECT version_num FROM alembic_version"))
    if version is None or str(version) < "0022":
        raise RuntimeError(
            f"alembic_version is {version!r}: the ISIN-successions migration "
            f"(0022) is not applied; refusing to write (R-A)"
        )
    has_successions = await session.scalar(
        text("SELECT EXISTS(SELECT 1 FROM instrument_successions)")
    )
    if not has_successions:
        raise RuntimeError(
            "instrument_successions is empty: the succession milestone's data "
            "has not landed; refusing to write (R-A)"
        )


async def run_cycle(
    session_factory: SessionFactory,
    *,
    end: date,
    windows: Sequence[str],
    clock: Clock,
    write: bool,
) -> CycleReport:
    """Run every `ENTRANTS` row over every window in `windows` (each
    `"oos"` or `"extended"`), store the results if `write`, and report what
    happened. See the module docstring for the transaction shape.

    **`--write`'s full readiness check runs before the sweep, not only
    before the commit** (fix round F5): `_ensure_write_is_safe` needs a
    session, so it is called once here, read-only, immediately -- a bad
    `alembic_version` or an empty `instrument_successions` now fails in
    seconds rather than after the ~28-minute sweep. The pre-commit call
    stays, as T5-R3's own defense in depth against a flag flipped mid-run.
    """
    settings = get_settings()
    if write:
        async with session_factory() as session:
            await session.execute(text("SET TRANSACTION READ ONLY"))
            try:
                await _ensure_write_is_safe(session, settings)
            finally:
                await session.rollback()
    ranking_key = settings.arena_ranking_window or "2022"

    outcomes: list[BacktestOutcome] = []
    skipped: list[SkippedEntrant] = []

    for spec in ENTRANTS:
        for window_kind in windows:
            start = _window_start(window_kind, ranking_key)
            if spec.needs_mood and start < MOOD_AVAILABLE_FROM:
                skipped.append(
                    SkippedEntrant(
                        spec.code,
                        window_kind,
                        f"needs_mood, and the window starts {start.isoformat()}, "
                        f"before mood exists ({MOOD_AVAILABLE_FROM.isoformat()})",
                    )
                )
                continue
            started = clock.now()
            async with session_factory() as session:
                await session.execute(text("SET TRANSACTION READ ONLY"))
                try:
                    rates = await rates_for(session, end)
                    row = await _run_one(
                        session,
                        spec,
                        window_kind=window_kind,
                        start=start,
                        end=end,
                        rates=rates,
                    )
                finally:
                    await session.rollback()
            elapsed = (clock.now() - started).total_seconds()
            log.info(
                "%s/%s: cagr=%s max_dd=%s trades=%d (%.1fs)",
                spec.code,
                window_kind,
                row.cagr,
                row.max_drawdown,
                row.trades,
                elapsed,
            )
            outcomes.append(BacktestOutcome(spec.code, window_kind, row))

    if write:
        async with session_factory() as session:
            try:
                await _ensure_write_is_safe(session, settings)
                await upsert_strategies(
                    session, [_strategy_row(spec) for spec in ENTRANTS], clock=clock
                )
                for outcome in outcomes:
                    await upsert_backtest(session, outcome.row, clock=clock)
            except BaseException:
                await session.rollback()
                raise
            await session.commit()
        champions = await _evaluate_after_the_cycle(session_factory, clock=clock)
        return CycleReport(tuple(outcomes), tuple(skipped), write, champions)

    return CycleReport(tuple(outcomes), tuple(skipped), write)


async def _evaluate_after_the_cycle(
    session_factory: SessionFactory, *, clock: Clock
) -> tuple[ChampionRow, ...]:
    """R-E's walk-forward evaluation, in its own transaction **after** the
    backtests commit (T7-R8): a failure here leaves the cycle's rows stored
    (they are idempotent upserts) and is re-run with `make arena-champions
    WRITE=1`, instead of throwing away a ~15-minute sweep. The registry is
    this module's `ENTRANTS`, read at call time, so the cycle and its
    evaluation always see the same entrants.

    Imported here, not at module load: `champions` imports this module's
    `RANKING_WINDOW_CHOICES`.
    """
    from paperbull.recommendations.arena.champions import evaluate

    async with session_factory() as session:
        try:
            rows = await evaluate(
                session, clock, basis="walk_forward", write=True, entrants=ENTRANTS
            )
        except BaseException:
            await session.rollback()
            raise
        await session.commit()
    return tuple(rows)


# ------------------------------------------------------------------- CLI --


async def _main(*, write: bool, window: str, end: date | None) -> None:
    window_choices: dict[str, tuple[str, ...]] = {
        "oos": ("oos",),
        "extended": ("extended",),
        "both": ("oos", "extended"),
    }
    windows = window_choices[window]
    settings = get_settings()
    engine = make_engine(settings.database_url)
    clock = SystemClock()
    try:
        sm = make_sessionmaker(engine)
        resolved_end = end if end is not None else await latest_session(sm)
        report = await run_cycle(sm, end=resolved_end, windows=windows, clock=clock, write=write)
    finally:
        await engine.dispose()

    for outcome in report.outcomes:
        row = outcome.row
        print(
            f"{outcome.strategy_code:18} {outcome.window_kind:8} "
            f"{row.oos_start} -> {row.oos_end}  cagr={row.cagr}  "
            f"max_dd={row.max_drawdown}  recovery_days={row.recovery_days}  "
            f"trades={row.trades}  final_selection_empty={row.final_selection_empty}"
        )
    for skip in report.skipped:
        print(f"skipped {skip.strategy_code} ({skip.window_kind}): {skip.reason}")
    if not write:
        print("# dry run (READ ONLY): nothing written (pass --write to store)")


def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Run every Arena entrant's out-of-sample backtest (M3e Task 5). "
            "Dry run by default, each entrant's simulation inside its own "
            "READ ONLY transaction. --write stores strategies and "
            "strategy_backtests in one further transaction, after every "
            "simulation has finished, and refuses unless the succession "
            "milestone has landed and the ranking window is set (R-D)."
        )
    )
    parser.add_argument("--write", action="store_true", help="store (default: dry run)")
    parser.add_argument(
        "--window",
        choices=("oos", "extended", "both"),
        default="both",
        help="which window(s) to run (default: both)",
    )
    parser.add_argument(
        "--end",
        type=date.fromisoformat,
        default=None,
        help="the window's end date (default: the latest session in candles_daily)",
    )
    args = parser.parse_args()
    asyncio.run(_main(write=args.write, window=args.window, end=args.end))


if __name__ == "__main__":
    main()
