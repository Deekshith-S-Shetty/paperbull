"""Storage for `mood_weights` and `market_mood_daily` (migration `0021`).

**`upsert_weights` takes an injected `Clock`, though the plan's own
signature for it does not (T6-R2).** The Global Constraints section is
explicit -- "The clock is the injected `Clock`, never the wall clock" -- and
without one, `fitted_at` would have to come from SQL `now()`, which (a)
breaks "the upserts are idempotent: running twice gives identical rows"
across two separate commits, since Postgres's `now()` is frozen only within
one transaction, and (b) is the one wall-clock read this codebase's own
rule forbids. `upsert_days` already takes `clock` in the plan's own
signature; `upsert_weights` is brought in line with it.

**Numbers inside JSONB are strings, never floats.** `_weight_json` and
`_score_json` are the only two places a `Decimal` becomes JSON, and both
go through `str()`. `None` stays `None` (`null` in JSON), never `"None"`.
"""

from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from itertools import batched
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.platform.clock import Clock
from paperbull.sentiment.mood.fit import HORIZON, ComponentWeight, FoldWeights
from paperbull.sentiment.mood.models import MarketMoodDay, MoodWeights
from paperbull.sentiment.mood.score import ComponentScore, MoodResult

#: asyncpg caps a statement at 32,767 bind parameters (measured, M3b Task 7
#: review finding 1 -- not Postgres's own 65,535-parameter wire limit). At 7
#: params per row in either table here, that is a real ceiling at 4,681
#: rows -- `market_mood_daily` reaches it in about eight more years of daily
#: writes. `market_data/series/repository.py`'s own `_BATCH = 1000` (itself
#: following `candles/ingest.py`'s convention) is reused here unchanged.
_BATCH = 1000


def _str(value: Decimal | None) -> str | None:
    return None if value is None else str(value)


def _weight_json(c: ComponentWeight) -> dict[str, Any]:
    return {
        "key": c.key,
        "ic": _str(c.ic),
        "n": c.n,
        "floor": _str(c.floor),
        "sign": c.sign,
        "weight": str(c.weight),
        "reason": c.reason,
    }


def _score_json(c: ComponentScore) -> dict[str, Any]:
    return {
        "key": c.key,
        "value": _str(c.value),
        "percentile": _str(c.percentile),
        "adjusted": _str(c.adjusted),
        "weight": str(c.weight),
        "contribution": _str(c.contribution),
        "status": c.status,
    }


async def upsert_weights(
    session: AsyncSession, folds: Sequence[FoldWeights], *, clock: Clock
) -> int:
    """Upsert one `mood_weights` row per fold, keyed by `effective_from`."""
    if not folds:
        return 0
    now = clock.now()
    for chunk in batched(folds, _BATCH):
        stmt = insert(MoodWeights).values(
            [
                {
                    "effective_from": f.effective_from,
                    "method": f.method,
                    "horizon": HORIZON,
                    "trained_through": f.trained_through,
                    "components": [_weight_json(c) for c in f.components],
                    "metrics": {"prior_oos_ic": _str(f.prior_oos_ic)},
                    "fitted_at": now,
                }
                for f in chunk
            ]
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=[MoodWeights.effective_from],
            set_={
                "method": stmt.excluded.method,
                "horizon": stmt.excluded.horizon,
                "trained_through": stmt.excluded.trained_through,
                "components": stmt.excluded.components,
                "metrics": stmt.excluded.metrics,
                "fitted_at": stmt.excluded.fitted_at,
            },
        )
        await session.execute(stmt)
    await session.commit()
    return len(folds)


async def upsert_days(session: AsyncSession, results: Sequence[MoodResult], *, clock: Clock) -> int:
    """Upsert one `market_mood_daily` row per result, keyed by `trade_date`."""
    if not results:
        return 0
    now = clock.now()
    for chunk in batched(results, _BATCH):
        stmt = insert(MarketMoodDay).values(
            [
                {
                    "trade_date": r.trade_date,
                    "score": r.score,
                    "regime": None if r.regime is None else r.regime.value,
                    "components": [_score_json(c) for c in r.components],
                    "weights_version": r.weights_version,
                    "null_reason": r.null_reason,
                    "computed_at": now,
                }
                for r in chunk
            ]
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=[MarketMoodDay.trade_date],
            set_={
                "score": stmt.excluded.score,
                "regime": stmt.excluded.regime,
                "components": stmt.excluded.components,
                "weights_version": stmt.excluded.weights_version,
                "null_reason": stmt.excluded.null_reason,
                "computed_at": stmt.excluded.computed_at,
            },
        )
        await session.execute(stmt)
    await session.commit()
    return len(results)


def _decimal(value: str | None) -> Decimal | None:
    return None if value is None else Decimal(value)


def _component_weight_from_json(d: dict[str, Any]) -> ComponentWeight:
    return ComponentWeight(
        key=d["key"],
        ic=_decimal(d["ic"]),
        n=d["n"],
        floor=_decimal(d["floor"]),
        sign=d["sign"],
        weight=Decimal(d["weight"]),
        reason=d["reason"],
    )


def fold_weights_from_row(row: MoodWeights) -> FoldWeights:
    """Reconstruct a `FoldWeights` from a stored `mood_weights` row -- the

    inverse of `_weight_json`/`upsert_weights`'s own serialisation.

    **RULING 13 (controller, M3b Task 7 fix round): a stored fold is a
    point-in-time record.** This function is what makes `score.compose`'s
    own docstring claim ("`weights_in_force`'s result, reconstructed") a
    real code path, not an aspiration the review found no caller took
    (finding 8): `compute_mood`'s nightly path (`refit=False`) scores every
    day with the *stored* fold wherever one exists for its
    `effective_from`, never a fresh in-memory refit that happens to carry
    the same name -- a corrected historical input (a weekly flow gap-fill,
    a settled global bar replacing a partial one, a PCR/flow history
    rerun) must not silently change what an already-scored day's fold was
    composed with.
    """
    return FoldWeights(
        effective_from=row.effective_from,
        trained_through=row.trained_through,
        method=row.method,
        components=tuple(_component_weight_from_json(c) for c in row.components),
        prior_oos_ic=_decimal(row.metrics.get("prior_oos_ic")),
    )


async def load_stored_folds(session: AsyncSession) -> list[FoldWeights]:
    """Every stored fold, reconstructed, ordered by `effective_from`.

    `compute_mood` (RULING 13) uses this to tell which `effective_from`
    values are new (not yet stored -- those alone get written when
    `refit=False`) from which are already stored (those are composed with
    as-is, and compared against a fresh in-memory refit to detect
    staleness).
    """
    rows = (await session.scalars(select(MoodWeights).order_by(MoodWeights.effective_from))).all()
    return [fold_weights_from_row(row) for row in rows]


async def weights_in_force(session: AsyncSession, day: date) -> MoodWeights | None:
    """The `mood_weights` row with the greatest `effective_from <= day`,

    or `None` before the first fold. Point-in-time, matching
    `fit.fold_in_force`'s own rule over the fitted (not yet stored) folds.
    """
    row: MoodWeights | None = await session.scalar(
        select(MoodWeights)
        .where(MoodWeights.effective_from <= day)
        .order_by(MoodWeights.effective_from.desc())
        .limit(1)
    )
    return row


async def mood_on_or_before(session: AsyncSession, day: date) -> MarketMoodDay | None:
    """The `market_mood_daily` row with the greatest `trade_date <= day`,

    or `None` if nothing has been computed up to `day`. The reader M3d
    uses: a day the nightly job skipped (a non-trading day, or a gap) does
    not stop the Dashboard from showing the last row that exists.
    """
    row: MarketMoodDay | None = await session.scalar(
        select(MarketMoodDay)
        .where(MarketMoodDay.trade_date <= day)
        .order_by(MarketMoodDay.trade_date.desc())
        .limit(1)
    )
    return row
