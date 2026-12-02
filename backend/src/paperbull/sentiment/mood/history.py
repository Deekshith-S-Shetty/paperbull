"""The mood history command (Task 7): `make mood-history [START=] [END=] [WRITE=1] [REFIT=1]`.

The same `compute_mood` the nightly job calls -- there is no second scoring
function here to drift from the nightly one. **Two modes, and only one of
them rewrites folds** (RULING 16, M3b fix wave):

- **A full run** (no `START`) is `refit=True` from `DEFAULT_START`: every
  fold is refit and rewritten, and every day is rescored with the fresh
  folds. This is the explicit, named way to clear a `stale_folds` report.
  `REFIT=1` names it outright and refuses a `START`.
- **A windowed repair** (`START=...`) is `refit=False`: it rescores only
  `[START, END]`, with the **stored** folds (RULING 13), writes only a fold
  not stored yet, and reports a stale one rather than rewriting it.

The windowed repair used to be `refit=True` too, which rewrote *every*
fold while recomposing only `[START, END]` -- so every day before `START`
kept a score composed with the old fold, next to a `mood_weights` row that
now held the new one. That is exactly the record-describes-a-different-
fold failure RULING 13 exists to prevent (whole-branch review, M2). Fold
rewriting is therefore all-or-nothing: rewrite the folds, rescore every day.

**A dry run (no `--write`) opens its own transaction `SET TRANSACTION
READ ONLY`** before calling `compute_mood(write=False)`. `compute_mood`
itself already does not write when `write` is false, so in the honest case
this changes nothing -- but it is the second line of defence the sabotage
table's last row checks for: a bug that called a write path anyway would be
refused by Postgres itself, not merely skipped by an `if write` this
process happens to take. The transaction is always rolled back, never
committed, whether or not anything was (attempted to be) written.

`--write` runs the identical call with `write=True` and commits.

`DEFAULT_START` is well before `market_series`'s earliest real row
(2016-11-25) -- `compute_mood` only ever composes a day that is actually in
its loaded spine, so an earlier floor costs nothing.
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


class RefitNeedsFullRun(ValueError):
    """`REFIT=1` with a `START`: refitting rewrites every fold, so it must

    rescore every day too (RULING 16).
    """


async def run_history(
    session: AsyncSession,
    clock: Clock,
    *,
    start: date | None,
    end: date,
    write: bool,
    refit: bool = False,
) -> MoodRun:
    """The one call both `_main` and the tests drive.

    `start=None` is the full run (`refit=True` from `DEFAULT_START`); a
    `start` is the windowed repair (`refit=False`, stored folds). `refit`
    only names the full run explicitly, and refuses a `start`.

    A dry run's `SET TRANSACTION READ ONLY` is issued on `session` before
    anything else runs on it, so it covers every statement `compute_mood`
    goes on to issue -- not just the write calls it already skips when
    `write` is false.
    """
    if refit and start is not None:
        raise RefitNeedsFullRun("a refit rewrites every fold, so it rescores every day: drop START")
    full = start is None
    if not write:
        await session.execute(text("SET TRANSACTION READ ONLY"))
    run = await compute_mood(
        session,
        clock,
        through=end,
        start=DEFAULT_START if full else start,
        write=write,
        refit=full,
    )
    if write:
        await session.commit()
    else:
        await session.rollback()
    return run


async def _main(start: date | None, end: date, *, write: bool, refit: bool) -> None:
    settings = get_settings()
    clock = SystemClock()
    engine = make_engine(settings.database_url)
    try:
        async with make_sessionmaker(engine)() as session:
            run = await run_history(session, clock, start=start, end=end, write=write, refit=refit)
    finally:
        await engine.dispose()

    for fold in run.folds:
        _print_fold(fold)
    _print_summary(run)
    if run.stale_folds:
        print(
            f"stale folds (scored as stored, not rewritten): {list(run.stale_folds)}; "
            "a full run (no START) rewrites them and rescores every day"
        )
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
    parser.add_argument(
        "--start",
        type=date.fromisoformat,
        default=None,
        help="rescore from here with the stored folds (default: a full run that refits)",
    )
    parser.add_argument("--end", type=date.fromisoformat, default=today)
    parser.add_argument(
        "--write", action="store_true", help="persist (default: dry run, read-only)"
    )
    parser.add_argument(
        "--refit",
        action="store_true",
        help="rewrite every fold and rescore every day (refuses --start)",
    )
    args = parser.parse_args()
    if args.refit and args.start is not None:
        parser.error("--refit rewrites every fold, so it rescores every day: drop --start")
    asyncio.run(_main(args.start, args.end, write=args.write, refit=args.refit))


if __name__ == "__main__":
    main()
