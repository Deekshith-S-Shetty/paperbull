"""The one orchestration (Task 7): `compute_mood` serves both the nightly

job and the history command. Each loads series through `through`, computes
breadth over the range it composes, assembles features, fits whichever
half-year folds the data now supports, composes every requested day, and
upserts when `write` says to.

**`through` is the one boundary.** `load_series` reads `[_EPOCH, through]`,
`compute_breadth` is called with `end=through`, and `fit.walk_forward` only
ever sees `spine()`'s sessions, which cannot run past `through` because
`load_series` itself cannot return a row dated after it. Nothing in this
module reads a wall clock or a later row by any other path, which is what
makes §9.3's guarantee ("truncating the data at t must give the same score
at t") a property of the *bounds*, not of what happens to be deleted in a
test -- `compute_mood(through=t)` against the full database and against one
with every row dated after t removed read identically, because both read
through the same `through=t` filters. Every fold this function ever writes
also carries `effective_from <= through` for the same reason: `in_memory`
below is `walk_forward` over `spine()`'s own sessions, which cannot name an
index past `through`
(`test_a_past_through_never_writes_a_fold_dated_after_it`, Task 7 fix round).

**A stored fold is a point-in-time record (RULING 13, controller, Task 7
fix round).** `walk_forward` still refits every half-year fold from
scratch, in memory, on every call -- it is cheap (Task 5 measured 0.1s
over ten years) -- but what each mode *does* with that refit now differs
from a first draft this fix round replaces:

- `refit=True` (the history default, `make mood-history WRITE=1`, with no
  separate `REFIT=` flag needed): every in-memory fold is written,
  replacing whatever was stored, and every day is composed with the fresh
  refit. This is the explicit "rewrite everything" path.
- `refit=False` (the nightly default): a fold whose `effective_from` is
  **not yet stored** is written and composed with as usual. A fold that
  **is already stored** is never rewritten and never overridden -- every
  day in its era is composed with the *stored* fold, reconstructed via
  `repository.fold_weights_from_row`, not the fresh in-memory one. If the
  fresh refit's `weight`/`sign` for any component differs from the stored
  fold's (a corrected historical input: a weekly flow gap-fill, a settled
  global bar replacing a partial one, a PCR/flow-history rerun), that
  `effective_from` is reported in `MoodRun.stale_folds` and logged as a
  warning -- never silently scored with the newer numbers, and never
  overwritten. `make mood-history WRITE=1` (an explicit `refit=True` run)
  is what rewrites a stale fold.

  The first draft instead always composed with the fresh in-memory refit
  regardless of what was stored, which the review measured drifting from
  storage on real data the very night it went live (finding 2): `ic`/`n`
  for VIX matched exactly, but all four breadth components differed
  between the stored fold (no breadth history yet, `insufficient_history`)
  and a same-night refit that already had more. T5-R1's stated cost
  ("none") was wrong for exactly this reason -- the stated cost is now
  this paragraph.

**Breadth is computed only over the range being composed, not the full
history** (`compose_start` to `through`), because `compute_breadth(t, t)`
builds the identical rolling state a call spanning years would (its own
docstring) -- a nightly run recomputes one day, not ten years. The result
overlays `market_series`'s stored `breadth:*` rows for whichever dates it
actually covers (a recompute is authoritative, R-J); a date `compute_breadth`
has nothing for -- no candles that day, or simply outside the composed range
-- keeps whatever `load_series` already loaded for it. That is what lets a
test seed `breadth:*` directly and never touch `compute_breadth` at all: an
empty candle table makes `compute_breadth` return `[]`, which overlays
nothing.
"""

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.breadth import BreadthDay, compute_breadth, store_breadth
from paperbull.market_data.series import keys
from paperbull.market_data.series.models import MarketSeriesPoint
from paperbull.market_data.series.repository import load_series
from paperbull.platform.clock import Clock
from paperbull.sentiment.mood.features import assemble, spine
from paperbull.sentiment.mood.fit import FoldWeights, fold_in_force, target, walk_forward
from paperbull.sentiment.mood.percentiles import rolling_percentiles
from paperbull.sentiment.mood.repository import load_stored_folds, upsert_days, upsert_weights
from paperbull.sentiment.mood.score import MoodResult, compose

log = logging.getLogger("paperbull.sentiment.mood")

#: Before `market_series`'s earliest real row (2016-11-25, M3b pre-flight) --
#: a floor for `load_series`'s own range, never a claim about when data
#: starts. Harmless if too early: `load_series` simply returns nothing for
#: dates nobody wrote.
_EPOCH = date(2000, 1, 1)

#: Every `market_series` key the 17 components read (Ruling R-G). Not 17:
#: several components share a series (`vix_level`/`vix_5d` both read
#: `INDIA_VIX`, `fii_1d`/`fii_5d` both read `FII_NET`, and so on).
SERIES_KEYS: tuple[str, ...] = (
    keys.NIFTY_50,
    keys.INDIA_VIX,
    keys.FII_NET,
    keys.DII_NET,
    keys.PCR_NIFTY,
    keys.SP500,
    keys.NASDAQ,
    keys.USDINR,
    keys.BRENT,
    keys.UST10Y,
    keys.BREADTH_ADV_FRAC,
    keys.BREADTH_ABOVE_50,
    keys.BREADTH_ABOVE_200,
    keys.BREADTH_NH_NL,
)

_BREADTH_KEYS: tuple[str, ...] = (
    keys.BREADTH_ADV_FRAC,
    keys.BREADTH_ABOVE_50,
    keys.BREADTH_ABOVE_200,
    keys.BREADTH_NH_NL,
)


@dataclass(frozen=True)
class MoodRun:
    """One `compute_mood` call's outcome.

    `folds` is every fold actually used to compose a day this call --
    `history.py` prints each one's own report (`ComponentWeight` already
    carries ic/n/floor/reason) straight off this list. With `refit=True` it
    is the fresh in-memory refit; with `refit=False` an already-stored
    `effective_from` is the *stored* fold (RULING 13), not the fresh one.
    `stale_folds` names every `effective_from` (always empty under
    `refit=True`, which rewrites rather than reports) where the fresh
    in-memory refit's `weight`/`sign` disagree with what is stored --
    reported, logged, never scored with and never overwritten.
    """

    results: tuple[MoodResult, ...]
    folds: tuple[FoldWeights, ...]
    stale_folds: tuple[date, ...] = ()


def _merge_breadth(
    series: dict[str, list[MarketSeriesPoint]],
    breadth_days: Sequence[BreadthDay],
    *,
    computed_at: datetime,
) -> None:
    """Overlay `breadth_days`'s points onto `series`, keyed by trade date.

    Only dates `compute_breadth` actually returned a row for are replaced;
    every other stored date -- older history from a previous write, or
    simply a date outside the range just computed -- is left exactly as
    `load_series` loaded it. A recompute is authoritative on the dates it
    covers (R-J), never on the dates it does not. Rewrapped as
    `MarketSeriesPoint` (never stored -- these never touch the session)
    rather than used as `breadth.BreadthDay.points()`'s own `SeriesPoint`,
    because `features.assemble` is typed against `MarketSeriesPoint`, and
    this dict is exactly what it reads.
    """
    fresh: dict[str, dict[date, MarketSeriesPoint]] = {}
    for day in breadth_days:
        for point in day.points():
            row = MarketSeriesPoint(
                series_key=point.series_key,
                trade_date=point.trade_date,
                value=point.value,
                open=point.open,
                high=point.high,
                low=point.low,
                source="computed",
                updated_at=computed_at,
            )
            fresh.setdefault(point.series_key, {})[point.trade_date] = row
    for key in _BREADTH_KEYS:
        by_date = {p.trade_date: p for p in series.get(key, [])}
        by_date.update(fresh.get(key, {}))
        series[key] = sorted(by_date.values(), key=lambda p: p.trade_date)


def _fold_signature(fold: FoldWeights) -> dict[str, tuple[Decimal, int]]:
    """`{key: (weight, sign)}` -- RULING 13's own notion of "the same

    fold": `ic`/`n`/`floor` may move by a hair as history grows without
    the fold's actual *weighting* changing at all, and that is not staleness
    worth reporting every night. Only a `weight` that differs, or the `sign`
    of a component that carries weight, is. A zero-weight component's sign
    is the sign of an IC that can sit within a hair of zero (stored ICs go
    as low as 0.000562), and it changes nothing the score reads, so it is
    recorded as 0 here and a flip of it is never reported (review L2).
    """
    return {c.key: (c.weight, c.sign if c.weight > 0 else 0) for c in fold.components}


async def compute_mood(
    session: AsyncSession,
    clock: Clock,
    *,
    through: date,
    start: date | None = None,
    write: bool,
    refit: bool = False,
) -> MoodRun:
    """Score every session in `[start or through, through]`.

    `start=None` (the nightly default) composes only `through` itself.
    `refit=True` (the history default) replaces every fold and composes
    with the fresh refit. `refit=False` (the nightly default) writes only
    a fold not already in `mood_weights`, and composes every day with the
    *stored* fold wherever one exists for its `effective_from` (RULING 13)
    -- never the fresh in-memory refit, which is still computed, but only
    to decide what is new and to detect staleness (`MoodRun.stale_folds`).
    Nothing here is written unless `write` is true. With `refit=False` an
    already-stored fold is never rewritten at all. With `refit=True` every
    fold is *re-derived* from scratch and (re)written deliberately --
    that is what "replaces every fold" means, and it is the explicit,
    named way to clear a `stale_folds` report (`make mood-history WRITE=1`).
    """
    compose_start = start if start is not None else through

    loaded = await load_series(session, SERIES_KEYS, _EPOCH, through)
    series: dict[str, list[MarketSeriesPoint]] = {key: list(rows) for key, rows in loaded.items()}

    breadth_days = await compute_breadth(session, compose_start, through)
    if write:
        await store_breadth(session, breadth_days, clock=clock)
    _merge_breadth(series, breadth_days, computed_at=clock.now())

    sessions = spine(series)
    features = assemble(series, sessions)
    closes: list[Decimal] = [p.value for p in series.get(keys.NIFTY_50, [])]
    tgt = target(closes)
    percentiles: dict[str, list[Decimal | None]] = {
        key: rolling_percentiles(values) for key, values in features.items()
    }

    # `walk_forward` bounds every fold's `effective_from` at `sessions[-1]`,
    # which cannot exceed `through` -- `sessions` is `spine(series)`, and
    # `series` was loaded with `load_series(..., through)` above. That is
    # the one place a past `END` could otherwise write a fold dated after
    # it, and nothing below widens this bound again.
    in_memory_folds = tuple(walk_forward(percentiles, tgt, sessions))

    stale: list[date] = []
    compose_folds: tuple[FoldWeights, ...]
    if refit:
        if write and in_memory_folds:
            await upsert_weights(session, in_memory_folds, clock=clock)
        compose_folds = in_memory_folds
    else:
        stored_by_date = {f.effective_from: f for f in await load_stored_folds(session)}
        new_folds = tuple(f for f in in_memory_folds if f.effective_from not in stored_by_date)
        for f in in_memory_folds:
            existing = stored_by_date.get(f.effective_from)
            if existing is not None and _fold_signature(f) != _fold_signature(existing):
                stale.append(f.effective_from)
        if stale:
            log.warning(
                "mood fold(s) %s are stale: a fresh refit no longer matches the stored "
                "weight/sign for at least one component. Scored with the stored fold; "
                "run `make mood-history WRITE=1` to rewrite it.",
                stale,
            )
        if write and new_folds:
            await upsert_weights(session, new_folds, clock=clock)
        merged = dict(stored_by_date)
        merged.update({f.effective_from: f for f in new_folds})
        compose_folds = tuple(sorted(merged.values(), key=lambda f: f.effective_from))

    results: list[MoodResult] = []
    for idx, day in enumerate(sessions):
        if not (compose_start <= day <= through):
            continue
        values_on_day = {key: values[idx] for key, values in features.items()}
        pct_on_day = {key: values[idx] for key, values in percentiles.items()}
        weights = fold_in_force(compose_folds, day)
        results.append(compose(day, values_on_day, pct_on_day, weights))

    if write and results:
        await upsert_days(session, results, clock=clock)

    return MoodRun(tuple(results), compose_folds, tuple(stale))
