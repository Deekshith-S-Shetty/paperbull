"""Composition into a stored score, and the regime labels (Task 6).

Pure: no database (the migration's CHECK constraints are
`tests/sentiment/test_mood_repository.py`'s job, since they need a real
Postgres to enforce). Expected values are hand-computed literals, never
read back from `score.py` or `fit.py` (test-discipline.md); 35/65/0.5 are
restated rather than imported, so a boundary or floor change is witnessed
even by a test that would otherwise still pass (catalogue B).

**Composition is `fit.py`'s (T5-R2); this file never re-derives it.** Every
test here either (a) pins something only `score.py` adds on top --
quantize-then-label, the contribution formula, `top_contributors`'
ordering, the never-flip-an-unweighted-component rule -- or (b) is the one
required anti-drift witness: the stored score equals
`100 * fit.composite(...)` on every day of a small history, NULL days
included, so `compose` calling `compose_fold` can never silently become a
second definition.
"""

from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from paperbull.sentiment.mood.components import COMPONENTS
from paperbull.sentiment.mood.fit import ComponentWeight, FoldWeights, composite
from paperbull.sentiment.mood.score import (
    ComponentScore,
    MoodResult,
    Regime,
    compose,
    regime_of,
)

# --- fixtures -----------------------------------------------------------------


def _fold(effective_from: date, weights: dict[str, tuple[str, int]]) -> FoldWeights:
    """A `FoldWeights` with exactly the given components weighted (sign,

    weight as given) and every other registry key `insufficient_history`
    (weight 0). Mirrors `test_fit.py`'s own `_fold` -- not imported from
    there, because a change to that helper must not silently change what
    this file's fixtures mean.
    """
    components = tuple(
        ComponentWeight(
            c.key,
            None,
            0,
            None,
            weights[c.key][1] if c.key in weights else 0,
            Decimal(weights[c.key][0]) if c.key in weights else Decimal(0),
            "weighted" if c.key in weights else "insufficient_history",
        )
        for c in COMPONENTS
    )
    return FoldWeights(effective_from, None, "ic_negvol21_v1", components, None)


def _by_key(result: MoodResult) -> dict[str, ComponentScore]:
    return {c.key: c for c in result.components}


_DAY = date(2026, 1, 5)

# --- regime boundaries (R-M) ---------------------------------------------------


def test_regime_boundaries_all_four() -> None:
    # 34.99 risk_off, 35.00 neutral, 65.00 neutral, 65.01 risk_on -- all four,
    # not just one side of one boundary (the trap this task names).
    assert regime_of(Decimal("34.99")) == Regime.RISK_OFF
    assert regime_of(Decimal("35.00")) == Regime.NEUTRAL
    assert regime_of(Decimal("65.00")) == Regime.NEUTRAL
    assert regime_of(Decimal("65.01")) == Regime.RISK_ON


# --- the score literal (plan's own worked example) -----------------------------


def test_score_literal_with_equal_weights_and_hand_computable_percentiles() -> None:
    # 0.5/0.5 weights, adjusted percentiles 0.2 and 0.4 (both sign +1, so
    # adjusted == raw): value = 0.5*0.2 + 0.5*0.4 = 0.3 -> score 30.00.
    fold = _fold(_DAY, {"vix_level": ("0.5", 1), "pcr": ("0.5", 1)})
    result = compose(
        _DAY,
        values={"vix_level": Decimal(1), "pcr": Decimal(1)},
        percentiles={"vix_level": Decimal("0.2"), "pcr": Decimal("0.4")},
        weights=fold,
    )
    assert result.score == Decimal("30.00")
    assert result.regime == Regime.RISK_OFF
    assert result.null_reason is None
    assert result.weights_version == _DAY


# --- direction, layer two (R-C) -------------------------------------------------


def test_raising_a_positive_sign_components_percentile_raises_the_score() -> None:
    fold = _fold(_DAY, {"vix_level": ("1", 1)})
    low = compose(_DAY, {"vix_level": Decimal(1)}, {"vix_level": Decimal("0.3")}, fold)
    high = compose(_DAY, {"vix_level": Decimal(1)}, {"vix_level": Decimal("0.7")}, fold)
    assert (low.score, high.score) == (Decimal("30.00"), Decimal("70.00"))
    assert high.score is not None and low.score is not None and high.score > low.score


def test_a_negative_sign_component_enters_as_one_minus_pct() -> None:
    # sign -1: raising the RAW percentile LOWERS the score, because the
    # composite uses 1 - pct, not pct.
    fold = _fold(_DAY, {"vix_level": ("1", -1)})
    calm = compose(_DAY, {"vix_level": Decimal(1)}, {"vix_level": Decimal("0.1")}, fold)
    fear = compose(_DAY, {"vix_level": Decimal(1)}, {"vix_level": Decimal("0.9")}, fold)
    assert (calm.score, fear.score) == (Decimal("90.00"), Decimal("10.00"))
    assert _by_key(calm)["vix_level"].adjusted == Decimal("0.9")
    assert _by_key(fear)["vix_level"].adjusted == Decimal("0.1")


# --- renormalisation (Task 6's own property, not just Task 5's) ---------------


def test_a_missing_components_weight_is_redistributed_not_zero_not_half() -> None:
    # vix 0.6 (sign -1) at pct 0.8, pcr 0.4 (sign +1) MISSING.
    # Present weight 0.6 of total 1.0 (60% >= 50% floor): renormalised value
    # = 0.6*(1-0.8) / 0.6 = 0.2 -> score 20.00. NOT 0.6*0.2 = 0.12 (missing
    # as 0) and NOT 0.6*0.2 + 0.4*0.5 = 0.32 (missing as neutral 0.5).
    fold = _fold(_DAY, {"vix_level": ("0.6", -1), "pcr": ("0.4", 1)})
    result = compose(_DAY, {"vix_level": Decimal(1)}, {"vix_level": Decimal("0.8")}, fold)
    assert result.score == Decimal("20.00")
    assert _by_key(result)["pcr"].status == "missing"
    assert _by_key(result)["pcr"].contribution is None
    # Contributions renormalise over the PRESENT weight too, so they still sum
    # to score - 50: vix = 100 * (0.6/0.6) * (0.2 - 0.5) = -30.00 = 20 - 50.
    # Over the fold's total weight it would read 100 * 0.6 * -0.3 = -18.00,
    # 12 points off the invariant. A fully-present fixture cannot see that,
    # because present weight equals total weight there.
    assert _by_key(result)["vix_level"].contribution == Decimal("-30.00")


# --- the coverage-floor straddle (0.5 restated as a literal) ------------------


def test_coverage_floor_straddle_49_null_50_scores() -> None:
    # vix weight 0.49, pcr weight 0.51; only vix present: present weight
    # 0.49 of 1.00. 0.49 < 0.5 -> NULL insufficient_coverage.
    below = _fold(_DAY, {"vix_level": ("0.49", 1), "pcr": ("0.51", 1)})
    result = compose(_DAY, {"vix_level": Decimal(1)}, {"vix_level": Decimal("0.8")}, below)
    assert (result.score, result.regime, result.null_reason) == (
        None,
        None,
        "insufficient_coverage",
    )
    # vix weight 0.50, pcr weight 0.50; only vix present: present weight
    # 0.50 of 1.00, exactly on the floor -> scores.
    at = _fold(_DAY, {"vix_level": ("0.50", 1), "pcr": ("0.50", 1)})
    scored = compose(_DAY, {"vix_level": Decimal(1)}, {"vix_level": Decimal("0.8")}, at)
    assert scored.score == Decimal("80.00")
    assert scored.null_reason is None


def test_every_weight_zero_is_all_unweighted_not_a_fallback_mean() -> None:
    # Mirrors the real first fold (2021-07-01, RULING 12): every component
    # `insufficient_history`, so nothing is weighted at all.
    fold = _fold(_DAY, {})
    result = compose(_DAY, {"vix_level": Decimal(1)}, {"vix_level": Decimal("0.9")}, fold)
    assert (result.score, result.regime, result.null_reason) == (None, None, "all_unweighted")
    assert all(c.status == "unweighted" for c in result.components)
    assert all(c.adjusted is None and c.contribution is None for c in result.components)


# --- quantize, then label (R-M) -------------------------------------------------


def test_a_raw_34_996_stores_35_00_and_labels_neutral_not_risk_off() -> None:
    # sign +1, weight 1.0, pct 0.34996 exactly: raw score 34.996, which
    # ROUND_HALF_UP to 2dp is 35.00 (not 34.99: the third decimal, 6, rounds
    # the second decimal up from 9 to 10, carrying).
    fold = _fold(_DAY, {"vix_level": ("1", 1)})
    result = compose(_DAY, {"vix_level": Decimal(1)}, {"vix_level": Decimal("0.34996")}, fold)
    assert result.score == Decimal("35.00")
    assert result.regime == Regime.NEUTRAL


# --- contributions (R-L) --------------------------------------------------------


def test_contributions_sum_to_score_minus_50_within_a_quantum() -> None:
    fold = _fold(_DAY, {"vix_level": ("0.6", -1), "pcr": ("0.3", 1), "fii_1d": ("0.1", 1)})
    values = {"vix_level": Decimal(1), "pcr": Decimal(1), "fii_1d": Decimal(1)}
    percentiles = {
        "vix_level": Decimal("0.7"),
        "pcr": Decimal("0.2"),
        "fii_1d": Decimal("0.9"),
    }
    result = compose(_DAY, values, percentiles, fold)
    assert result.score is not None
    total_c = sum(
        (c.contribution for c in result.components if c.contribution is not None), Decimal(0)
    )
    assert abs(total_c - (result.score - Decimal(50))) <= Decimal("0.01")


def test_top_contributors_orders_by_absolute_value_and_omits_unweighted() -> None:
    # vix: adjusted 0.1 (sign -1, pct 0.9), weight 0.7 -> large NEGATIVE c.
    # pcr: adjusted 0.6 (sign +1, pct 0.6), weight 0.3 -> small positive c.
    # fii_1d: weighted but MISSING that day -> no contribution.
    # dii_1d: below the noise floor (weight 0) -> unweighted, never counted
    # even though its own percentile (0.99) would look dramatic.
    fold = _fold(
        _DAY,
        {"vix_level": ("0.7", -1), "pcr": ("0.3", 1), "fii_1d": ("0.5", 1)},
    )
    values = {"vix_level": Decimal(1), "pcr": Decimal(1), "dii_1d": Decimal(1)}
    percentiles = {
        "vix_level": Decimal("0.9"),
        "pcr": Decimal("0.6"),
        "dii_1d": Decimal("0.99"),
    }
    result = compose(_DAY, values, percentiles, fold)
    top = result.top_contributors(2)
    assert [c.key for c in top] == ["vix_level", "pcr"]
    assert top[0].contribution is not None and top[0].contribution < 0
    assert top[1].contribution is not None and top[1].contribution > 0
    assert abs(top[0].contribution) > abs(top[1].contribution)


# --- never flip an unweighted component (this task's own rule on R-C) ---------


def test_an_unweighted_component_never_gets_the_sign_flip() -> None:
    # dii_1d is below_noise_floor (weight 0) but has sign -1 and a real
    # percentile that day -- if the flip were applied anyway, `adjusted`
    # would read 1 - 0.9 = 0.1, not None.
    def _dii_or_blank(key: str) -> ComponentWeight:
        if key == "dii_1d":
            return ComponentWeight(
                key, Decimal("-0.1"), 300, Decimal("0.3"), -1, Decimal(0), "below_noise_floor"
            )
        return ComponentWeight(key, None, 0, None, 0, Decimal(0), "insufficient_history")

    components = tuple(_dii_or_blank(c.key) for c in COMPONENTS)
    fold = FoldWeights(_DAY, None, "ic_negvol21_v1", components, None)
    result = compose(_DAY, {"dii_1d": Decimal(1)}, {"dii_1d": Decimal("0.9")}, fold)
    dii = _by_key(result)["dii_1d"]
    assert dii.status == "unweighted"
    assert dii.adjusted is None
    assert dii.contribution is None
    assert dii.percentile == Decimal("0.9")  # the raw percentile is still reported


# --- component statuses, all four --------------------------------------------


def test_every_component_status_is_reachable_and_distinct() -> None:
    fold = _fold(_DAY, {"vix_level": ("0.5", 1), "pcr": ("0.5", 1)})
    result = compose(
        _DAY,
        values={"vix_level": Decimal(1), "fii_1d": Decimal(1)},  # pcr missing a value
        percentiles={"vix_level": Decimal("0.6")},  # fii_1d present but not warmed up
        weights=fold,
    )
    by_key = _by_key(result)
    assert by_key["vix_level"].status == "scored"
    assert by_key["pcr"].status == "missing"  # weighted, no value at all
    assert by_key["fii_1d"].status == "unweighted"  # insufficient_history -> weight 0
    # Build a case for "warming_up": weighted, value present, percentile not.
    warm_fold = _fold(_DAY, {"fii_1d": ("1", 1)})
    warm = compose(_DAY, {"fii_1d": Decimal(1)}, {}, warm_fold)
    assert _by_key(warm)["fii_1d"].status == "warming_up"
    assert _by_key(warm)["fii_1d"].adjusted is None


# --- no fold in force yet: "warming_up" vs "no_weights" ------------------------


def test_warming_up_before_any_percentile_exists() -> None:
    result = compose(_DAY, values={}, percentiles={}, weights=None)
    assert (result.score, result.regime, result.null_reason) == (None, None, "warming_up")
    assert all(c.status == "unweighted" for c in result.components)


def test_no_weights_once_percentiles_exist_but_no_fold_is_fitted_yet() -> None:
    result = compose(
        _DAY,
        values={"vix_level": Decimal(1)},
        percentiles={"vix_level": Decimal("0.5")},
        weights=None,
    )
    assert (result.score, result.regime, result.null_reason) == (None, None, "no_weights")
    assert _by_key(result)["vix_level"].status == "unweighted"
    assert _by_key(result)["vix_level"].adjusted is None


# --- the required anti-drift witness (T5-R2 override) -------------------------


def test_the_stored_score_equals_100_times_fits_composite_every_day_null_included() -> None:
    """Over a small history with every shape (fully present, a missing

    component, below the coverage floor, all-unweighted), `compose`'s score
    must equal `100 * fit.composite(fold, day_percentiles)`, quantized --
    on every day, including the NULL ones. This is the override's required
    test: it exists to catch `compose` acquiring a *second* composition
    definition, not to re-verify `compose_fold`'s own arithmetic (that is
    `test_fit.py`'s job, with literals of its own).
    """
    days = [_DAY + timedelta(days=i) for i in range(5)]
    scored_fold = _fold(days[0], {"vix_level": ("0.6", -1), "pcr": ("0.4", 1)})
    thin_fold = _fold(days[0], {"vix_level": ("0.49", 1), "pcr": ("0.51", 1)})
    unweighted_fold = _fold(days[0], {})

    cases: list[tuple[FoldWeights | None, dict[str, Decimal | None]]] = [
        (scored_fold, {"vix_level": Decimal("0.8"), "pcr": Decimal("0.3")}),
        (scored_fold, {"vix_level": Decimal("0.8"), "pcr": None}),  # a missing component
        (thin_fold, {"vix_level": Decimal("0.8")}),  # insufficient_coverage
        (unweighted_fold, {"vix_level": Decimal("0.8")}),  # all_unweighted
        (None, {}),  # no fold in force at all
    ]
    for day, (fold, percentiles) in zip(days, cases, strict=True):
        values = {k: Decimal(1) if v is not None else None for k, v in percentiles.items()}
        result = compose(day, values, percentiles, fold)
        expected = None if fold is None else composite(fold, percentiles)
        if expected is None:
            assert result.score is None
        else:
            assert result.score == (Decimal(100) * expected).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
