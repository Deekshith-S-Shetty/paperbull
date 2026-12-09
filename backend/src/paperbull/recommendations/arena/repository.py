"""Storage for the Arena tables (migration `0023`): plain reads and upserts.

**T4-R1: no function here commits.** `sentiment/mood/repository.py`'s
`upsert_weights`/`upsert_days` each call `session.commit()` themselves, but
that convention is not followed here, on purpose: R-H fixes the nightly
runner's transaction shape at "one transaction per (portfolio, session)"
(fill, signal, snapshot, `arena_model_runs` row, one commit), and Task 5's
backtest cycle runs each simulation's read in its own read-only transaction
with "the writes happen in another" -- a repository function that commits
on its own cannot sit inside either shape without the caller losing control
of the boundary. Every function here `flush`es (so a caller can read back
an identity column, e.g. `upsert_backtest`'s returned id, before deciding
whether to commit) and leaves `commit`/`rollback` to its caller.

**Every `Decimal` inside a JSONB column is a string, never a JSON number**
(the project's unconditional rule for Numeric-in-JSON). `_equity_curve_json`
is the one place this module turns a `Decimal` into JSON for `equity_curve`,
and it always goes through `str()`, so `Decimal("1000000.00")` keeps its
trailing zeros. `calendar_returns` and `declines` are passed through as
given -- their shape is Task 5's (the backtest cycle and `curve_stats.py`)
-- so the same rule binds their caller: any `Decimal` inside either value
must already be a string before it reaches `upsert_backtest`.

`RATIO_SCALE` is this package's scale for every `strategy_backtests` ratio
column (`NUMERIC(16,10)`), matching `research/champion.py`'s `_PLACES = 10`.
Storing a ratio means `from_float(x, RATIO_SCALE)` in the caller
(`research/numeric.py` is the only `Decimal`<->`float` boundary); this
module never calls `from_float` itself, since it never computes a ratio.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.platform.clock import Clock
from paperbull.recommendations.arena.models import (
    ArenaModelRun,
    ModelSignal,
    Strategy,
    StrategyBacktest,
    StrategyChampion,
)

#: `strategy_backtests`'s ratio columns are `NUMERIC(16,10)`; `_PLACES = 10`
#: in `research/champion.py` is the same scale by a different name, kept
#: separate because the two modules do not import each other.
RATIO_SCALE = Decimal("0.0000000001")


def _str(value: Decimal | None) -> str | None:
    return None if value is None else str(value)


def _equity_curve_json(curve: Sequence[tuple[date, Decimal]]) -> list[list[str]]:
    """`[[date, "decimal-string"], ...]` (R-L). `str(Decimal(...))` keeps

    trailing zeros, e.g. `Decimal("1000000.00")` -> `"1000000.00"`.
    """
    return [[d.isoformat(), str(v)] for d, v in curve]


@dataclass(frozen=True)
class StrategyRow:
    """What `upsert_strategies` needs for one `strategies` row."""

    code: str
    name: str
    horizon: str
    rebalance: str
    description: str
    is_ml: bool
    enabled: bool


@dataclass(frozen=True)
class BacktestRow:
    """What `upsert_backtest` needs for one `strategy_backtests` row.

    Every ratio field is already a `Decimal` at `RATIO_SCALE` (the caller's
    `from_float` call); this dataclass stores, it does not convert.
    `calendar_returns` and `declines` are passed through to JSONB as given
    -- see the module docstring's rule about `Decimal`-as-string.
    """

    strategy_code: str
    window_kind: str
    data_snapshot_date: date
    oos_start: date
    oos_end: date
    cagr: Decimal
    max_drawdown: Decimal
    recovery_days: int | None
    recovered: bool
    volatility: Decimal
    sharpe: Decimal
    hit_rate: Decimal
    avg_win: Decimal
    avg_loss: Decimal
    turnover: Decimal
    cost_drag: Decimal
    trades: int
    final_selection_empty: bool
    calendar_returns: Any
    declines: Any
    equity_curve: Sequence[tuple[date, Decimal]]


@dataclass(frozen=True)
class ModelSignalRow:
    """What `insert_signals` needs for one `model_signals` row, at write

    time: a signal is always written `pending` or `declined` (R-H -- "a
    declined signal never creates an `Order`"); it is never written
    `filled` directly. `resolve_signal` is the only path to `filled`.
    """

    portfolio_id: int
    signal_date: date
    fill_date: date
    instrument_id: int
    side: str
    qty: Decimal | None
    whole_position: bool
    reason: str
    status: str
    weight: Decimal | None = None
    reference_close: Decimal | None = None
    dont_chase_limit: Decimal | None = None
    decline_reason: str | None = None
    held_at_decline: Decimal | None = None


async def upsert_strategies(
    session: AsyncSession, rows: Sequence[StrategyRow], *, clock: Clock
) -> int:
    """Upsert `strategies`, keyed by `code`. Does not commit."""
    if not rows:
        return 0
    now = clock.now()
    stmt = insert(Strategy).values(
        [
            {
                "code": r.code,
                "name": r.name,
                "horizon": r.horizon,
                "rebalance": r.rebalance,
                "description": r.description,
                "is_ml": r.is_ml,
                "enabled": r.enabled,
                "updated_at": now,
            }
            for r in rows
        ]
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=[Strategy.code],
        set_={
            "name": stmt.excluded.name,
            "horizon": stmt.excluded.horizon,
            "rebalance": stmt.excluded.rebalance,
            "description": stmt.excluded.description,
            "is_ml": stmt.excluded.is_ml,
            "enabled": stmt.excluded.enabled,
            "updated_at": stmt.excluded.updated_at,
        },
    )
    await session.execute(stmt)
    await session.flush()
    return len(rows)


async def upsert_backtest(session: AsyncSession, row: BacktestRow, *, clock: Clock) -> int:
    """Upsert one `strategy_backtests` row, keyed by `(strategy_code,

    window_kind, oos_start, oos_end)` -- Task 5's idempotence requirement
    ("Idempotent on the unique key"): running the same window twice updates
    the same row in place rather than creating a second one. Returns the
    row's `id`, for `append_champion`'s `backtest_id`.
    """
    now = clock.now()
    values = {
        "strategy_code": row.strategy_code,
        "window_kind": row.window_kind,
        "run_at": now,
        "data_snapshot_date": row.data_snapshot_date,
        "oos_start": row.oos_start,
        "oos_end": row.oos_end,
        "cagr": row.cagr,
        "max_drawdown": row.max_drawdown,
        "recovery_days": row.recovery_days,
        "recovered": row.recovered,
        "volatility": row.volatility,
        "sharpe": row.sharpe,
        "hit_rate": row.hit_rate,
        "avg_win": row.avg_win,
        "avg_loss": row.avg_loss,
        "turnover": row.turnover,
        "cost_drag": row.cost_drag,
        "trades": row.trades,
        "final_selection_empty": row.final_selection_empty,
        "calendar_returns": row.calendar_returns,
        "declines": row.declines,
        "equity_curve": _equity_curve_json(row.equity_curve),
    }
    stmt = (
        insert(StrategyBacktest)
        .values(**values)
        .on_conflict_do_update(
            index_elements=[
                StrategyBacktest.strategy_code,
                StrategyBacktest.window_kind,
                StrategyBacktest.oos_start,
                StrategyBacktest.oos_end,
            ],
            set_={k: v for k, v in values.items() if k not in ("strategy_code", "window_kind")},
        )
        .returning(StrategyBacktest.id)
    )
    result = await session.execute(stmt)
    await session.flush()
    backtest_id: int = result.scalar_one()
    return backtest_id


async def latest_backtests(session: AsyncSession, window_kind: str) -> list[StrategyBacktest]:
    """The most recent `strategy_backtests` row per `strategy_code`, for

    the given `window_kind` -- "most recent" meaning the greatest
    `oos_end`, ties broken by the greatest `run_at`.
    """
    stmt = (
        select(StrategyBacktest)
        .distinct(StrategyBacktest.strategy_code)
        .where(StrategyBacktest.window_kind == window_kind)
        .order_by(
            StrategyBacktest.strategy_code,
            StrategyBacktest.oos_end.desc(),
            StrategyBacktest.run_at.desc(),
        )
    )
    return list((await session.scalars(stmt)).all())


async def append_champion(
    session: AsyncSession,
    *,
    horizon: str,
    ranking: str,
    strategy_code: str | None,
    since: date | None,
    decided_at: datetime,
    basis: str,
    backtest_id: int | None,
    rationale: Any,
) -> int:
    """Append one `strategy_champions` row -- a history table (R-E), never

    updated in place. Returns the new row's `id`.
    """
    row = StrategyChampion(
        horizon=horizon,
        ranking=ranking,
        strategy_code=strategy_code,
        since=since,
        decided_at=decided_at,
        basis=basis,
        backtest_id=backtest_id,
        rationale=rationale,
    )
    session.add(row)
    await session.flush()
    return row.id


async def latest_champions(session: AsyncSession) -> list[StrategyChampion]:
    """The most recent `strategy_champions` row per `(horizon, ranking)`,

    matching `ix_strategy_champions_horizon_ranking_decided_at`'s own
    ordering. The incumbent for hysteresis (R-E) is this row's `code`.
    """
    stmt = (
        select(StrategyChampion)
        .distinct(StrategyChampion.horizon, StrategyChampion.ranking)
        .order_by(
            StrategyChampion.horizon,
            StrategyChampion.ranking,
            StrategyChampion.decided_at.desc(),
        )
    )
    return list((await session.scalars(stmt)).all())


async def insert_signals(
    session: AsyncSession, rows: Sequence[ModelSignalRow], *, clock: Clock
) -> int:
    """Insert `model_signals` rows -- pending fills and `not_taken` declines

    (R-H). Not an upsert: the unique key on `(portfolio_id, signal_date,
    instrument_id)` means a replayed write for a session already recorded
    in `arena_model_runs` is a caller bug, not a case this function papers
    over.
    """
    if not rows:
        return 0
    now = clock.now()
    session.add_all(
        ModelSignal(
            portfolio_id=r.portfolio_id,
            signal_date=r.signal_date,
            fill_date=r.fill_date,
            instrument_id=r.instrument_id,
            side=r.side,
            qty=r.qty,
            whole_position=r.whole_position,
            reason=r.reason,
            weight=r.weight,
            reference_close=r.reference_close,
            dont_chase_limit=r.dont_chase_limit,
            reference_open=None,
            status=r.status,
            decline_reason=r.decline_reason,
            held_at_decline=r.held_at_decline,
            order_id=None,
            created_at=now,
            resolved_at=None,
        )
        for r in rows
    )
    await session.flush()
    return len(rows)


async def pending_signals(
    session: AsyncSession, portfolio_id: int, fill_date: date
) -> list[ModelSignal]:
    """Pending signals for one portfolio whose `fill_date` is the given day

    -- the runner's step 1 input, "the signals whose `fill_date` is D"
    (R-H). Ordered by `instrument_id`, matching R-H's fill order
    ("within a side, ascending `instrument_id`").
    """
    stmt = (
        select(ModelSignal)
        .where(
            ModelSignal.portfolio_id == portfolio_id,
            ModelSignal.fill_date == fill_date,
            ModelSignal.status == "pending",
        )
        .order_by(ModelSignal.instrument_id)
    )
    return list((await session.scalars(stmt)).all())


async def resolve_signal(
    session: AsyncSession, signal_id: int, *, order_id: int, resolved_at: datetime
) -> None:
    """Mark a pending signal `filled`, recording the `Order` it produced."""
    stmt = (
        update(ModelSignal)
        .where(ModelSignal.id == signal_id)
        .values(status="filled", order_id=order_id, resolved_at=resolved_at)
    )
    await session.execute(stmt)
    await session.flush()


async def last_run_session(session: AsyncSession, portfolio_id: int) -> date | None:
    """The latest `session_date` this portfolio has an `arena_model_runs`

    row for, or `None` if it has never run -- the runner's catch-up marker
    (R-I).
    """
    stmt = (
        select(ArenaModelRun.session_date)
        .where(ArenaModelRun.portfolio_id == portfolio_id)
        .order_by(ArenaModelRun.session_date.desc())
        .limit(1)
    )
    latest: date | None = await session.scalar(stmt)
    return latest


async def record_run(
    session: AsyncSession,
    portfolio_id: int,
    session_date: date,
    *,
    filled: int,
    declined: int,
    signalled: int,
    snapshot: bool,
    completed_at: datetime,
) -> None:
    """Record that one (portfolio, session) has been processed (R-H step 4)."""
    session.add(
        ArenaModelRun(
            portfolio_id=portfolio_id,
            session_date=session_date,
            filled=filled,
            declined=declined,
            signalled=signalled,
            snapshot=snapshot,
            completed_at=completed_at,
        )
    )
    await session.flush()
