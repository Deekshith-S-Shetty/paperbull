"""Composition into a stored score, and the regime labels (Task 6).

**Composition itself is not redefined here (T5-R2).** `fit.compose_fold` is
the one definition of the renormalised weighted mean, the coverage floor
and the two "nothing to score" reasons (`all_unweighted`,
`insufficient_coverage`); `fit.adjusted_percentile` is the one definition of
the sign flip. This module imports all three rather than re-deriving any of
them -- re-deriving even one would let the per-day breakdown reported here
drift from the score `fit.py` actually composed, which is exactly T5-R2's
own cost-if-wrong.

**Quantize, then label (R-M).** `compose` multiplies the unquantized
composite by 100 and rounds to 2dp `ROUND_HALF_UP` *before* deriving the
regime, so a raw 34.996 stores `35.00` and reads "neutral", never a score
that contradicts the label beside it.

**Contributions (R-L).** With weight renormalised over the *present*
weighted components (`present_weight`, read off `compose_fold`'s own
`Composition` -- never re-summed here), contribution
`c_k = 100 * (weight_k / present_weight) * (adjusted_k - 1/2)`. Summed over
every component with a contribution, that totals `100 * value - 50`, i.e.
`score - 50`, before either side's own quantization.

**Never flip an unweighted component (the one rule this task adds on top of
R-C).** A component the fold gave no weight to -- `below_noise_floor`,
`insufficient_history`, or simply no fold at all -- gets `adjusted = None`
and `contribution = None` regardless of whether it has a percentile that
day. The 1 - pct flip is meaningless for a component the composite does not
use, and reporting it invites a reader to believe it moved a score it had
no part in.

**The four `MoodResult.null_reason` values split in two.** `compose_fold`
supplies the two that apply once a fold exists: `all_unweighted` (the fold
in force weights nothing at all -- true of every day in the first real
fold, 2021-07-01, per RULING 12) and `insufficient_coverage` (present
weight under the floor). The other two apply *before* any fold exists
(`weights is None`, i.e. before the walk-forward's first `effective_from`):
`warming_up` when not one component has reached its 756-observation
percentile window yet, and `no_weights` once some have but no fold has been
fitted over them (2019-12-19 to 2021-06-30 in the real data). Both read
only `compose`'s own two inputs (`percentiles`, `weights`) -- nothing else
decides them.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from enum import StrEnum

from paperbull.sentiment.mood.components import COMPONENTS
from paperbull.sentiment.mood.fit import FoldWeights, adjusted_percentile, compose_fold

_SCORE_SCALE = Decimal("0.01")
_HALF = Decimal("0.5")
_HUNDRED = Decimal(100)

#: Boundaries are R-M's: `< 35` risk_off, `35..65` neutral (both edges
#: included), `> 65` risk_on. Restate 35/65 as literals in any test that
#: must witness a change to either (catalogue B) -- do not import these.
_RISK_OFF_BELOW = Decimal(35)
_RISK_ON_ABOVE = Decimal(65)

#: `MoodResult.null_reason` values this module itself decides (the other
#: two, `ALL_UNWEIGHTED` and `INSUFFICIENT_COVERAGE`, are `fit.py`'s own --
#: imported there, via `Composition.null_reason`, never redefined here).
WARMING_UP = "warming_up"
NO_WEIGHTS = "no_weights"

#: `ComponentScore.status` values.
SCORED = "scored"
MISSING = "missing"
COMPONENT_WARMING_UP = "warming_up"
UNWEIGHTED = "unweighted"


class Regime(StrEnum):
    RISK_OFF = "risk_off"
    NEUTRAL = "neutral"
    RISK_ON = "risk_on"


def regime_of(score: Decimal) -> Regime:
    """R-M: the regime is derived from the *stored*, already-quantized

    score -- never from the unquantized composite. `< 35` is risk_off,
    `35 <= s <= 65` is neutral, `> 65` is risk_on; both boundary values
    themselves land in neutral.
    """
    if score < _RISK_OFF_BELOW:
        return Regime.RISK_OFF
    if score > _RISK_ON_ABOVE:
        return Regime.RISK_ON
    return Regime.NEUTRAL


@dataclass(frozen=True)
class ComponentScore:
    """One component's entry in a day's breakdown.

    `value` is the raw feature (`features.assemble`'s output for this key
    on this day), `percentile` the raw rolling percentile. `adjusted` is the
    sign-adjusted percentile the composite actually used -- `None` unless
    `status == "scored"`. `weight` is the fold's own (not renormalised)
    weight for this component, 0 when unweighted; renormalisation is folded
    into `contribution` alone, never stored as a second weight field.
    `contribution` is `None` whenever the *day* itself did not score, even
    for a component that is individually present and weighted: its
    `status` is still `"scored"`, because it is the day that failed the
    coverage floor, not this component.
    """

    key: str
    value: Decimal | None
    percentile: Decimal | None
    adjusted: Decimal | None
    weight: Decimal
    contribution: Decimal | None
    status: str


@dataclass(frozen=True)
class MoodResult:
    """One day's full composition: the score (or why not), and the

    per-component breakdown that must justify it.
    """

    trade_date: date
    score: Decimal | None
    regime: Regime | None
    components: tuple[ComponentScore, ...]
    weights_version: date | None
    null_reason: str | None

    def top_contributors(self, n: int = 3) -> list[ComponentScore]:
        """The `n` largest `|contribution|`, signed, largest magnitude

        first (R-L: "a negative c_k pushes toward fear" and ranks exactly
        as a positive one of the same size would). Omits every component
        without a contribution -- unweighted, missing, warming up, or
        scored on a day that itself did not score.
        """
        scored = [c for c in self.components if c.contribution is not None]
        scored.sort(key=_abs_contribution, reverse=True)
        return scored[:n]


def _abs_contribution(c: ComponentScore) -> Decimal:
    assert c.contribution is not None  # callers filter first; narrows for mypy
    return abs(c.contribution)


def _component_status(value: Decimal | None, percentile: Decimal | None, weight: Decimal) -> str:
    """Why `adjusted`/`contribution` are or are not reported for one

    component. `weight == 0` always wins to `"unweighted"`, regardless of
    whether a value or a percentile exists that day -- the override this
    task makes on top of R-C: the flip the composite never uses is never
    reported, whether the fold priced this component out (noise floor,
    insufficient history) or no fold exists at all yet.
    """
    if weight == 0:
        return UNWEIGHTED
    if percentile is not None:
        return SCORED
    return MISSING if value is None else COMPONENT_WARMING_UP


def _idle_component(
    key: str, values: Mapping[str, Decimal | None], percentiles: Mapping[str, Decimal | None]
) -> ComponentScore:
    """A component's entry when there is no fold in force at all (weight 0

    by construction -- nothing has ever been weighted for this day).
    """
    value = values.get(key)
    percentile = percentiles.get(key)
    status = _component_status(value, percentile, Decimal(0))
    return ComponentScore(key, value, percentile, None, Decimal(0), None, status)


def compose(
    trade_date: date,
    values: Mapping[str, Decimal | None],
    percentiles: Mapping[str, Decimal | None],
    weights: FoldWeights | None,
) -> MoodResult:
    """Compose one day's `MoodResult`.

    `values` and `percentiles` are each keyed by the 17 registry component
    keys, one day's worth (not a history). `weights` is the `FoldWeights` in
    force on `trade_date` -- `service.compute_mood`'s own composed-folds
    list, which is the *stored* fold reconstructed via
    `repository.fold_weights_from_row` wherever one exists (RULING 13) and
    the fresh in-memory refit only for a fold not yet stored -- or `None`
    before the walk-forward's first fold.
    """
    if weights is None:
        warming_up = all(percentiles.get(c.key) is None for c in COMPONENTS)
        components = tuple(_idle_component(c.key, values, percentiles) for c in COMPONENTS)
        reason = WARMING_UP if warming_up else NO_WEIGHTS
        return MoodResult(trade_date, None, None, components, None, reason)

    composition = compose_fold(weights, percentiles)
    out: list[ComponentScore] = []
    for cw in weights.components:
        value = values.get(cw.key)
        percentile = percentiles.get(cw.key)
        status = _component_status(value, percentile, cw.weight)
        adjusted: Decimal | None = None
        contribution: Decimal | None = None
        if status == SCORED:
            assert percentile is not None  # _component_status guarantees it; narrows for mypy
            adjusted = adjusted_percentile(percentile, cw.sign)
            if composition.value is not None:
                contribution = (
                    _HUNDRED * (cw.weight / composition.present_weight) * (adjusted - _HALF)
                ).quantize(_SCORE_SCALE, rounding=ROUND_HALF_UP)
        out.append(
            ComponentScore(cw.key, value, percentile, adjusted, cw.weight, contribution, status)
        )

    score = (
        None
        if composition.value is None
        else (_HUNDRED * composition.value).quantize(_SCORE_SCALE, rounding=ROUND_HALF_UP)
    )
    regime = None if score is None else regime_of(score)
    return MoodResult(
        trade_date, score, regime, tuple(out), weights.effective_from, composition.null_reason
    )
