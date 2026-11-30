"""The mood history command (Task 7): `make mood-history [START=] [END=] [WRITE=1]`.

A full recompute (`refit=True`) over `[start, end]`, the same `compute_mood`
the nightly job calls -- there is no second scoring function here to drift
from the nightly one. `refit=True` always composes with the fresh
in-memory refit and rewrites every fold; RULING 13's "score with the
stored fold, report a difference rather than overwrite it" is `refit=False`'s
own rule, which this command never uses. This is the explicit, named way
to clear a `stale_folds` report the nightly job logged.

**A dry run (no `--write`) opens its own transaction `SET TRANSACTION
READ ONLY`** before calling `compute_mood(write=False)`. `compute_mood`
itself already does not write when `write` is false, so in the honest case
this changes nothing -- but it is the second line of defence the sabotage
table's last row checks for: a bug that called a write path anyway would be
refused by Postgres itself, not merely skipped by an `if write` this
process happens to take. The transaction is always rolled back, never
committed, whether or not anything was (attempted to be) written.

`--write` runs the identical call with `write=True` and commits.

`start` defaults to `DEFAULT_START`, well before `market_series`'s earliest
real row (2016-11-25) -- `compute_mood` only ever composes a day that is
actually in its loaded spine, so an earlier floor costs nothing. This is
what makes the *command's* default differ from `compute_mood`'s own
`start=None` default (which composes only `through`, the nightly shape):
the history command always wants the full range unless told otherwise.
"""

import argparse
import asyncio
from collections import Counter
from datetime import date

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.config import get_settings
from paperbull.platform.clock import IST, Clock, SystemClock
from paperbull.platform.db import make_engine, make_sessionmaker
from paperbull.sentiment.mood.fit import FoldWeights
from paperbull.sentiment.mood.service import MoodRun, compute_mood

#: Well before market_series's earliest real row (2016-11-25, pre-flight 1).
DEFAULT_START = date(2000, 1, 1)


def _print_fold(fold: FoldWeights) -> None:
    print(f"fold effective_from={fold.effective_from} trained_through={fold.trained_through}")
    for c in fold.components:
        print(
            f"  {c.key:16} ic={c.ic} n={c.n} floor={c.floor} sign={c.sign} "
            f"weight={c.weight} reason={c.reason}"
        )
    print(f"  prior_oos_ic={fold.prior_oos_ic}")


def _print_summary(run: MoodRun) -> None:
    scored = [r for r in run.results if r.score is not None]
    first = scored[0].trade_date if scored else None
    print(f"first scored date: {first}")
    counts: Counter[tuple[int, str]] = Counter()
    for r in run.results:
        label = r.regime.value if r.regime is not None else f"null:{r.null_reason}"
        counts[(r.trade_date.year, label)] += 1
    for (year, label), n in sorted(counts.items()):
        print(f"  {year} {label}: {n}")


async def run_history(
    session: AsyncSession, clock: Clock, *, start: date, end: date, write: bool
) -> MoodRun:
    """The one call both `_main` and the sabotage test drive.

    A dry run's `SET TRANSACTION READ ONLY` is issued on `session` before
    anything else runs on it, so it covers every statement `compute_mood`
    goes on to issue -- not just the write calls it already skips when
    `write` is false.
    """
    if not write:
        await session.execute(text("SET TRANSACTION READ ONLY"))
    run = await compute_mood(session, clock, through=end, start=start, write=write, refit=True)
    if write:
        await session.commit()
    else:
        await session.rollback()
    return run


async def _main(start: date, end: date, *, write: bool) -> None:
    settings = get_settings()
    clock = SystemClock()
    engine = make_engine(settings.database_url)
    try:
        async with make_sessionmaker(engine)() as session:
            run = await run_history(session, clock, start=start, end=end, write=write)
    finally:
        await engine.dispose()

    for fold in run.folds:
        _print_fold(fold)
    _print_summary(run)
    if not write:
        print("dry run: nothing written (pass --write to persist)")


def main() -> None:
    today = SystemClock().now().astimezone(IST).date()
    parser = argparse.ArgumentParser(
        description=(
            "Recompute the market mood score over history. Dry run by "
            "default, inside a READ ONLY transaction."
        )
    )
    parser.add_argument("--start", type=date.fromisoformat, default=DEFAULT_START)
    parser.add_argument("--end", type=date.fromisoformat, default=today)
    parser.add_argument(
        "--write", action="store_true", help="persist (default: dry run, read-only)"
    )
    args = parser.parse_args()
    asyncio.run(_main(args.start, args.end, write=args.write))


if __name__ == "__main__":
    main()
