"""`make arena-champions [WRITE=1] [BASIS=...]`: §5.7's champion, evaluated
and stored per horizon slot and ranking (M3e Task 7; R-E, R-F).

**What is evaluated.** Every registry entrant with an enabled `strategies`
row and a stored `oos` backtest on the ranking window the owner chose
(R-D: 2022-01-03), plus its live record once its model portfolio has booked
a session (`live.py`). The rule is `research.champion.choose_champion`,
unchanged: cash-sitters eligible (T3-R1), the worse-of-two drawdown gate
once twelve live months exist, the benchmark excluded by
`BENCHMARK_CODES` alone.

**`Entrant.horizon` is read from the strategy through the registry**
(`spec.factory().horizon`), closing M3c's deferred "supplied by the caller"
item. The benchmark is passed in like any entrant -- its class says
`LONG_TERM` -- so its exclusion stays where Task 3 made it load-bearing,
in `choose_champion`, and nowhere else (T7-R6).

**The incumbent is the latest stored row** for the (horizon, ranking)
(`latest_champions`). Hysteresis defends it; `since` carries forward while
the code is unchanged and resets to the evaluation's IST date on a change.
A slot with no champion -- Swing has no entrant until M4 (Ruling 60), and a
default view with nobody inside the limit -- is a NULL-code row with its
reason.

**`strategy_champions` is a history** (R-E): one row per (horizon, ranking)
per evaluation, appended, never updated. `basis` is `walk_forward` after a
backtest cycle (`backtests.run_cycle` ends by evaluating) and
`live_monthly` for the monthly job.

**`rationale` holds strings only**, per the project's Decimal-in-JSON rule:
`cagr` and `effective_drawdown` (the figures the rule read, `RATIO_SCALE`),
`constraint_met`, `incumbent_retained`, `live_weighted`, `traded`,
`holds_cash` (`"true"`/`"false"`), `basis`, `backtest_id`, plus
`live_months` and `window_start` for the reader.

**Dry run by default.** `evaluate(write=False)` computes and returns the
rows and writes nothing; the CLI runs it inside `SET TRANSACTION READ
ONLY`. `write=True` refuses while `settings.arena_ranking_window` is unset
(R-D). `evaluate` flushes and never commits (T4-R1); its callers commit.
"""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.config import Settings, get_settings
from paperbull.platform.clock import IST, Clock, SystemClock
from paperbull.platform.db import make_engine, make_sessionmaker
from paperbull.recommendations.arena.backtests import RANKING_WINDOW_CHOICES
from paperbull.recommendations.arena.live import LiveResult, benchmark_live, live_results
from paperbull.recommendations.arena.models import Strategy, StrategyBacktest
from paperbull.recommendations.arena.registry import ENTRANTS, EntrantSpec
from paperbull.recommendations.arena.repository import (
    RATIO_SCALE,
    append_champion,
    latest_backtests,
    latest_champions,
)
from paperbull.research.backtest import BacktestResult
from paperbull.research.champion import (
    BENCHMARK_CODES,
    DRAWDOWN_LIMIT,
    LIVE_WEIGHTING_MONTHS,
    Champion,
    Entrant,
    choose_champion,
    effective_cagr,
    effective_drawdown,
    within_drawdown_limit,
)
from paperbull.research.numeric import from_float, to_float
from paperbull.research.strategy import Horizon

SLOTS: tuple[Horizon, ...] = (Horizon.SWING, Horizon.POSITIONAL, Horizon.LONG_TERM)
RANKINGS: tuple[str, ...] = ("default", "max_return")
BASES: tuple[str, ...] = ("walk_forward", "live_monthly")


class RankingWindowUnset(RuntimeError):
    """R-D: the owner has not chosen the ranking window; nothing is written."""


@dataclass(frozen=True)
class Contender:
    """One entrant as the rule sees it, with what the rationale reports."""

    entrant: Entrant
    backtest_id: int
    window_start: date
    final_selection_empty: bool
    live: LiveResult | None


@dataclass(frozen=True)
class ChampionRow:
    """One (horizon, ranking) evaluation: the row `strategy_champions`
    stores, and `champion`, the rule's own answer, for a dry run's print."""

    horizon: str
    ranking: str
    strategy_code: str | None
    since: date | None
    decided_at: datetime
    basis: str
    backtest_id: int | None
    rationale: dict[str, str]
    champion: Champion | None


def ranking_window_start(settings: Settings) -> date | None:
    """R-D's ranking window start, or `None` while undecided."""
    key = settings.arena_ranking_window
    return RANKING_WINDOW_CHOICES[key] if key is not None else None


def _result(row: StrategyBacktest) -> BacktestResult:
    """A stored row back into the rule's type (`numeric.py`'s boundary)."""
    return BacktestResult(
        cagr_after_costs=to_float(row.cagr),
        max_drawdown=to_float(row.max_drawdown),
        sharpe=to_float(row.sharpe),
        hit_rate=to_float(row.hit_rate),
        avg_win=to_float(row.avg_win),
        avg_loss=to_float(row.avg_loss),
        turnover=to_float(row.turnover),
        cost_drag=to_float(row.cost_drag),
        trades=row.trades,
    )


async def contenders(
    session: AsyncSession,
    *,
    window_start: date | None,
    entrants: Sequence[EntrantSpec] = ENTRANTS,
) -> list[Contender]:
    """Every registry entrant that can stand: an enabled `strategies` row and
    a stored `oos` backtest (on `window_start`, when given). One per code,
    since `choose_champion` refuses a duplicate."""
    enabled = set(await session.scalars(select(Strategy.code).where(Strategy.enabled)))
    stored = {
        row.strategy_code: row
        for row in await latest_backtests(session, "oos", oos_start=window_start)
    }
    lives = await live_results(session)
    out: list[Contender] = []
    seen: set[str] = set()
    for spec in entrants:
        row = stored.get(spec.code)
        if row is None or spec.code not in enabled or spec.code in seen:
            continue
        seen.add(spec.code)
        live = (
            await benchmark_live(session, spec.code) if spec.is_benchmark else lives.get(spec.code)
        )
        counts = live is not None and live.result is not None
        out.append(
            Contender(
                entrant=Entrant(
                    code=spec.code,
                    horizon=spec.factory().horizon,
                    backtest=_result(row),
                    live=live.result if counts and live is not None else None,
                    live_months=live.live_months if counts and live is not None else 0,
                ),
                backtest_id=row.id,
                window_start=row.oos_start,
                final_selection_empty=row.final_selection_empty,
                live=live,
            )
        )
    return out


def _flag(value: bool) -> str:
    return "true" if value else "false"


def _ratio(value: float) -> str:
    """Fixed-point at `RATIO_SCALE`: a zero is `"0.0000000000"`, never
    `str(Decimal)`'s `"0E-10"`."""
    return f"{from_float(value, RATIO_SCALE):f}"


def _empty_reason(field: Sequence[Contender], horizon: Horizon, ranking: str) -> str:
    in_slot = [
        c for c in field if c.entrant.horizon == horizon and c.entrant.code not in BENCHMARK_CODES
    ]
    if not in_slot:
        reason = f"no entrant in the {horizon.value} slot"
        if horizon == Horizon.SWING:
            reason += " (Ruling 60: Swing has no entrant until M4)"
        return reason
    return (
        f"no {horizon.value} entrant within the {DRAWDOWN_LIMIT:.0%} drawdown limit "
        f"({ranking} view)"
    )


async def evaluate(
    session: AsyncSession,
    clock: Clock,
    *,
    basis: str,
    write: bool,
    settings: Settings | None = None,
    entrants: Sequence[EntrantSpec] = ENTRANTS,
) -> list[ChampionRow]:
    """§5.7's champion for every slot x ranking, appended if `write`.

    Raises `RankingWindowUnset` on `write` while the window is undecided,
    before reading anything. Flushes, never commits.
    """
    if basis not in BASES:
        raise ValueError(f"basis must be one of {BASES}, got {basis!r}")
    settings = settings or get_settings()
    start = ranking_window_start(settings)
    if write and start is None:
        raise RankingWindowUnset(
            "arena_ranking_window is unset: the owner has not chosen the ranking "
            "window (R-D); refusing to write a champion"
        )
    field = await contenders(session, window_start=start, entrants=entrants)
    by_code = {c.entrant.code: c for c in field}
    pool = [c.entrant for c in field]
    prior = {(r.horizon, r.ranking): r for r in await latest_champions(session)}
    decided_at = clock.now()
    today = decided_at.astimezone(IST).date()

    rows: list[ChampionRow] = []
    for horizon in SLOTS:
        for ranking in RANKINGS:
            last = prior.get((horizon.value, ranking))
            champion = choose_champion(
                pool,
                horizon=horizon,
                max_return=ranking == "max_return",
                incumbent=last.strategy_code if last is not None else None,
            )
            if champion is None:
                rows.append(
                    ChampionRow(
                        horizon=horizon.value,
                        ranking=ranking,
                        strategy_code=None,
                        since=None,
                        decided_at=decided_at,
                        basis=basis,
                        backtest_id=None,
                        rationale={
                            "reason": _empty_reason(field, horizon, ranking),
                            "basis": basis,
                        },
                        champion=None,
                    )
                )
                continue
            winner = by_code[champion.code]
            carried = last is not None and last.strategy_code == champion.code
            since = last.since if carried and last is not None and last.since else today
            booked = winner.live is not None and bool(winner.live.curve)
            holds_cash = (
                winner.live.holds_cash
                if booked and winner.live is not None
                else winner.final_selection_empty
            )
            live_weighted = (
                winner.entrant.live is not None
                and winner.entrant.live_months >= LIVE_WEIGHTING_MONTHS
            )
            rows.append(
                ChampionRow(
                    horizon=horizon.value,
                    ranking=ranking,
                    strategy_code=champion.code,
                    since=since,
                    decided_at=decided_at,
                    basis=basis,
                    backtest_id=winner.backtest_id,
                    rationale={
                        "cagr": _ratio(champion.cagr_after_costs),
                        "effective_drawdown": _ratio(champion.max_drawdown),
                        "constraint_met": _flag(champion.constraint_met),
                        "incumbent_retained": _flag(champion.incumbent_retained),
                        "live_weighted": _flag(live_weighted),
                        "traded": _flag(champion.traded),
                        "holds_cash": _flag(holds_cash),
                        "basis": basis,
                        "backtest_id": str(winner.backtest_id),
                        "live_months": str(winner.entrant.live_months),
                        "window_start": winner.window_start.isoformat(),
                    },
                    champion=champion,
                )
            )

    if write:
        for row in rows:
            await append_champion(
                session,
                horizon=row.horizon,
                ranking=row.ranking,
                strategy_code=row.strategy_code,
                since=row.since,
                decided_at=row.decided_at,
                basis=row.basis,
                backtest_id=row.backtest_id,
                rationale=row.rationale,
            )
    return rows


# ------------------------------------------------------------------- CLI --


def standings(field: Sequence[Contender], horizon: Horizon) -> list[Contender]:
    """A slot's entrants in the rule's ranking order (effective CAGR, then
    code), the benchmark included for reference."""
    return sorted(
        (c for c in field if c.entrant.horizon == horizon),
        key=lambda c: (-round(effective_cagr(c.entrant), 10), c.entrant.code),
    )


async def _main(*, write: bool, basis: str) -> None:
    settings = get_settings()
    engine = make_engine(settings.database_url)
    clock = SystemClock()
    try:
        sm = make_sessionmaker(engine)
        async with sm() as session:
            if not write:
                await session.execute(text("SET TRANSACTION READ ONLY"))
            try:
                field = await contenders(session, window_start=ranking_window_start(settings))
                rows = await evaluate(session, clock, basis=basis, write=write, settings=settings)
            except BaseException:
                await session.rollback()
                raise
            if write:
                await session.commit()
            else:
                await session.rollback()
    finally:
        await engine.dispose()

    for horizon in SLOTS:
        print(f"== {horizon.value}")
        for c in standings(field, horizon):
            e = c.entrant
            benchmark = "  (benchmark, never champion)" if e.code in BENCHMARK_CODES else ""
            print(
                f"   {e.code:18} cagr={effective_cagr(e):.4%}  "
                f"max_dd={effective_drawdown(e):.4%}  "
                f"within_limit={within_drawdown_limit(effective_drawdown(e))}  "
                f"live_months={e.live_months}{benchmark}"
            )
    print()
    for row in rows:
        print(
            f"{row.horizon:10} {row.ranking:10} -> {row.strategy_code or '(none)':18} "
            f"since={row.since}  {row.rationale}"
        )
    if not write:
        print("# dry run (READ ONLY): nothing written (pass --write to append)")


def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Evaluate §5.7's Arena champion per horizon and ranking (M3e Task 7). "
            "Dry run by default, inside a READ ONLY transaction. --write appends "
            "one strategy_champions row per (horizon, ranking) and refuses while "
            "the ranking window is unset (R-D)."
        )
    )
    parser.add_argument("--write", action="store_true", help="append (default: dry run)")
    parser.add_argument("--basis", choices=BASES, default="walk_forward")
    args = parser.parse_args()
    asyncio.run(_main(write=args.write, basis=args.basis))


if __name__ == "__main__":
    main()
