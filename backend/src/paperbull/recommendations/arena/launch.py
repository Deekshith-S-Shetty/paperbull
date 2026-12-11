"""`make arena-launch [WRITE=1]`: create the Arena's model portfolios (R-G).

**One `kind = 'model'` portfolio per enabled, non-benchmark entrant**: six
today. Each starts with `starting_capital = 1000000.00` (§4.6, §5.7's ₹10L),
`user_id NULL` and one `initial` ledger entry, exactly as
`trading.portfolios.create_portfolio` funds a user portfolio. `nifty50_bh`
gets none: an index is not tradeable, and its live row is the index series.

**Never backfilled** (§5.6): a launched portfolio has no history before its
launch date. The runner's first session is the first candle session on or
after the launch's IST date, and that session is always a rebalance day, so
the first rebalance happens on launch day (owner, R-G).

**A duplicate is refused**: an entrant that already has an active model
portfolio is skipped and reported, and `uq_portfolios_active_model` backs
that in the database.

**Owner-gated (O5).** Only the controller runs `WRITE=1`, once M3e is
reviewed. Without it the command is a dry run inside `SET TRANSACTION READ
ONLY`: it reports what would be created and the orders each entrant's first
rebalance would signal on the latest session.

`launch_models` flushes and never commits (T4-R1's convention); the CLI
commits.
"""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.platform.clock import IST, Clock, SystemClock
from paperbull.platform.db import make_engine, make_sessionmaker
from paperbull.recommendations.arena.registry import ENTRANTS, EntrantSpec
from paperbull.recommendations.arena.runner import latest_equity_session, plan_signal
from paperbull.research.backtest import RebalancePlan
from paperbull.research.strategy import TargetPosition
from paperbull.trading import ledger
from paperbull.trading.enums import LedgerType, PortfolioKind, PortfolioStatus
from paperbull.trading.models import Portfolio

MODEL_CAPITAL = Decimal("1000000.00")
"""§4.6/§5.7: "Every entrant runs its own live model portfolio (₹10L)"."""


@dataclass(frozen=True)
class LaunchedModel:
    code: str
    name: str
    #: The new portfolio's id; the existing one's for `already_active`;
    #: `None` on a dry run.
    portfolio_id: int | None
    #: `created`, `would_create` or `already_active`.
    status: str


@dataclass(frozen=True)
class LaunchReport:
    models: tuple[LaunchedModel, ...]
    launch_date: date
    write: bool


async def launch_models(
    session: AsyncSession,
    clock: Clock,
    *,
    write: bool,
    entrants: Sequence[EntrantSpec] = ENTRANTS,
) -> LaunchReport:
    """Create the missing model portfolios (if `write`) and report each."""
    models: list[LaunchedModel] = []
    for spec in entrants:
        if spec.is_benchmark:
            continue
        existing = await session.scalar(
            select(Portfolio.id).where(
                Portfolio.kind == PortfolioKind.MODEL,
                Portfolio.strategy_code == spec.code,
                Portfolio.status == PortfolioStatus.ACTIVE,
            )
        )
        if existing is not None:
            models.append(LaunchedModel(spec.code, spec.name, existing, "already_active"))
            continue
        if not write:
            models.append(LaunchedModel(spec.code, spec.name, None, "would_create"))
            continue
        portfolio = Portfolio(
            user_id=None,
            kind=PortfolioKind.MODEL,
            strategy_code=spec.code,
            name=spec.name,
            starting_capital=MODEL_CAPITAL,
            status=PortfolioStatus.ACTIVE,
            created_at=clock.now(),
        )
        session.add(portfolio)
        await session.flush()
        await ledger.append(
            session,
            portfolio_id=portfolio.id,
            amount=MODEL_CAPITAL,
            kind=LedgerType.INITIAL,
            clock=clock,
        )
        models.append(LaunchedModel(spec.code, spec.name, portfolio.id, "created"))
    return LaunchReport(tuple(models), clock.now().astimezone(IST).date(), write)


async def preview_first_rebalance(
    session: AsyncSession, spec: EntrantSpec, *, day: date, capital: Decimal = MODEL_CAPITAL
) -> tuple[list[TargetPosition], RebalancePlan]:
    """The orders a freshly launched ₹10L book would signal on `day`: the
    runner's own `plan_signal`, with an empty book. Reads only."""
    return await plan_signal(session, spec.factory(), day=day, book={}, equity=capital)


async def _main(*, write: bool) -> None:
    from paperbull.config import get_settings

    engine = make_engine(get_settings().database_url)
    clock = SystemClock()
    try:
        sm = make_sessionmaker(engine)
        async with sm() as session:
            if not write:
                await session.execute(text("SET TRANSACTION READ ONLY"))
            report = await launch_models(session, clock, write=write)
            for model in report.models:
                print(f"{model.code:18} {model.status:15} portfolio={model.portfolio_id}")
            if write:
                await session.commit()
                print(f"# launched on {report.launch_date}")
                return
            day = await latest_equity_session(session)
            if day is not None:
                for spec in ENTRANTS:
                    if spec.is_benchmark:
                        continue
                    _targets, plan = await preview_first_rebalance(session, spec, day=day)
                    print(f"\n{spec.code} on {day}: {len(plan.orders)} orders")
                    for order in plan.orders:
                        print(
                            f"  {order.side:4} {order.instrument_id:>6} qty={order.qty} "
                            f"close={order.reference_close} limit={order.limit}"
                        )
                    for decline in plan.declines:
                        print(f"  declined {decline.instrument_id} {decline.reason}")
            await session.rollback()
            print("# dry run (READ ONLY): nothing written (pass --write to launch)")
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Launch the Arena model portfolios (M3e Task 6, R-G): ₹10L each, one per "
            "non-benchmark entrant. Owner-gated (O5). Dry run by default."
        )
    )
    parser.add_argument("--write", action="store_true", help="create them (default: dry run)")
    args = parser.parse_args()
    asyncio.run(_main(write=args.write))


if __name__ == "__main__":
    main()
