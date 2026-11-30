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
through the same `through=t` filters.

**Folds are always refit from scratch, in memory.** `walk_forward` over ten
years of sessions is cheap (Task 5 measured 0.1s), so there is no separate
incremental code path to keep in sync with it -- `compute_mood` calls it in
full every time, for both `refit=True` and `refit=False`, and the two modes
differ only in *which* resulting folds get written:

- `refit=True` (the history default): every fold is (re)written, replacing
  whatever was stored.
- `refit=False` (the nightly default): only a fold whose `effective_from`
  is not already in `mood_weights` gets written. An already-stored fold is
  never rewritten (its `fitted_at` is left alone), but it is still
  recomputed here, in memory, to feed `fold_in_force` for composing days --
  and by determinism (the point above) that recomputation always agrees
  with what is already stored. This sidesteps T5-R1's own warning (a
  nightly path that reconstructs `previous` from storage and forgets to
  pass it records a `None` `prior_oos_ic` where history records a number):
  since every fold here is freshly fit via `walk_forward`, which always
  passes the fold it emitted last as `previous`, there is no reconstruction
  step to forget.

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

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.breadth import BreadthDay, compute_breadth, store_breadth
from paperbull.market_data.series import keys
from paperbull.market_data.series.models import MarketSeriesPoint
from paperbull.market_data.series.repository import load_series
from paperbull.platform.clock import Clock
from paperbull.sentiment.mood.features import assemble, spine
from paperbull.sentiment.mood.fit import FoldWeights, fold_in_force, target, walk_forward
from paperbull.sentiment.mood.models import MoodWeights
from paperbull.sentiment.mood.percentiles import rolling_percentiles
from paperbull.sentiment.mood.repository import upsert_days, upsert_weights
from paperbull.sentiment.mood.score import MoodResult, compose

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
    """One `compute_mood` call's outcome: every day it composed, and every

    fold in force over that span (not only the ones newly written) --
    `history.py` prints each fold's own report (`ComponentWeight` already
    carries ic/n/floor/reason) straight off this list.
    """

    results: tuple[MoodResult, ...]
    folds: tuple[FoldWeights, ...]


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


async def _stored_fold_dates(session: AsyncSession) -> set[date]:
    return set(await session.scalars(select(MoodWeights.effective_from)))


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
    `refit=False` (the nightly default) writes only a fold not already in
    `mood_weights`; `refit=True` (the history default) replaces every fold.
    Nothing here is written unless `write` is true, and even then only the
    rows actually changed -- an already-stored fold is never rewritten.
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

    folds = tuple(walk_forward(percentiles, tgt, sessions))

    if write:
        if refit:
            to_write = folds
        else:
            stored = await _stored_fold_dates(session)
            to_write = tuple(f for f in folds if f.effective_from not in stored)
        if to_write:
            await upsert_weights(session, to_write, clock=clock)

    results: list[MoodResult] = []
    for idx, day in enumerate(sessions):
        if not (compose_start <= day <= through):
            continue
        values_on_day = {key: values[idx] for key, values in features.items()}
        pct_on_day = {key: values[idx] for key, values in percentiles.items()}
        weights = fold_in_force(folds, day)
        results.append(compose(day, values_on_day, pct_on_day, weights))

    if write and results:
        await upsert_days(session, results, clock=clock)

    return MoodRun(tuple(results), folds)
