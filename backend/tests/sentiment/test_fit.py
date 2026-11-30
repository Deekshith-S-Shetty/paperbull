"""The walk-forward fit (Ruling R-A as amended, Task 5). Pure: no database.

Expected values are hand-computed literals, never read back from `fit.py`
(test-discipline.md). The horizon 21, the minimum 252 and the floor's 2 are
restated as literals, never imported (catalogue B).

**Why so many fixtures are binary.** With a two-level input x and a
two-level target y, the average ranks are an affine function of each
variable, so Spearman equals the phi coefficient of the 2x2 table:

    phi = (a*d - b*c) / sqrt((a+b)(c+d)(a+c)(b+d))

where a = (x high, y high), d = (x low, y low), b = (x high, y low),
c = (x low, y high). For a balanced table (a = d = P, b = c = Q) that is
exactly (P - Q)/(P + Q). That makes the IC of a 336-label fixture a
hand-computable literal, and with n = 336 the floor 2*sqrt(21/336) is
exactly 1/2, so the floor can be straddled to the last reported digit.
"""

import random
from collections.abc import Sequence
from dataclasses import replace
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from paperbull.sentiment.mood.components import COMPONENTS
from paperbull.sentiment.mood.fit import (
    ComponentWeight,
    Composition,
    FoldWeights,
    compose_fold,
    composite,
    fit_fold,
    fold_in_force,
    fold_starts,
    noise_floor,
    spearman,
    target,
    walk_forward,
)

X_HI, X_LO = Decimal("0.75"), Decimal("0.25")
#: Targets are -sum(r**2), so the calmer label is the *higher* (less negative).
Y_CALM, Y_ROUGH = Decimal("-0.001"), Decimal("-0.009")
Q12 = Decimal("0.000000000001")


def _days(n: int, start: date = date(2010, 1, 1)) -> list[date]:
    return [start + timedelta(days=i) for i in range(n)]


def _table(agree: int, disagree: int) -> list[tuple[Decimal, Decimal]]:
    """A balanced 2x2 block of 2*(agree+disagree) labels: `agree` of each

    y level paired with the x level that moves *with* it, `disagree` with
    the one that moves against it. Its phi is (agree-disagree)/(agree+disagree).
    """
    rows: list[tuple[Decimal, Decimal]] = []
    rows += [(X_HI, Y_CALM)] * agree + [(X_LO, Y_ROUGH)] * agree
    rows += [(X_LO, Y_CALM)] * disagree + [(X_HI, Y_ROUGH)] * disagree
    return rows


def _pad(values: Sequence[Decimal | None], n: int) -> list[Decimal | None]:
    return list(values) + [None] * (n - len(values))


def _weights(fold: FoldWeights) -> dict[str, ComponentWeight]:
    return {c.key: c for c in fold.components}


# --- the target --------------------------------------------------------------


def test_target_is_the_next_21_returns_and_never_the_sessions_own() -> None:
    # closes: 50, then 100, 110, 100, 110, ... (23 closes, indices 0..22).
    # r_1 = ln(100/50) = ln 2, the return INTO session 1. r_2 .. r_22 are
    # each +-ln(1.1).
    # target[1] = -(r_2^2 + ... + r_22^2) = -21 * ln(1.1)^2
    #           = -21 * 0.0090840303... = -0.190764637861 (12 dp).
    # A window that included session 1's own return would read ln 2:
    # -(ln2^2 + 20*ln1.1^2) = -0.662133621405, which is target[0] here.
    closes = [Decimal(50)] + [Decimal(100) if k % 2 else Decimal(110) for k in range(1, 23)]
    out = target(closes)
    assert len(out) == 23
    assert out[1] is not None
    assert out[1].quantize(Q12, rounding=ROUND_HALF_UP) == Decimal("-0.190764637861")
    assert out[0] is not None
    assert out[0].quantize(Q12, rounding=ROUND_HALF_UP) == Decimal("-0.662133621405")
    # The last 21 sessions have no complete window.
    assert out[2:] == [None] * 21


def test_a_steadily_trending_window_is_not_calm() -> None:
    # closes 2^0 .. 2^21: every one of the 21 returns is ln 2, so a demeaned
    # standard deviation is exactly 0 ("perfectly calm"). Not demeaned:
    # -21 * ln(2)^2 = -21 * 0.480453013918... = -10.089513292282.
    closes = [Decimal(2) ** k for k in range(22)]
    out = target(closes)
    assert out[0] is not None
    assert out[0].quantize(Q12, rounding=ROUND_HALF_UP) == Decimal("-10.089513292282")
    assert out[1:] == [None] * 21


def test_target_refuses_a_non_positive_close() -> None:
    with pytest.raises(ValueError):
        target([Decimal(100), Decimal(0)] + [Decimal(100)] * 21)


@given(
    closes=st.lists(
        st.decimals(min_value=Decimal("1"), max_value=Decimal("1000"), places=2),
        min_size=23,
        max_size=40,
    ),
    data=st.data(),
)
@settings(max_examples=100, deadline=None)
def test_the_target_at_s_reads_only_closes_s_to_s_plus_21(
    closes: list[Decimal], data: st.DataObject
) -> None:
    s = data.draw(st.integers(min_value=0, max_value=len(closes) - 22))
    replacement = data.draw(
        st.decimals(min_value=Decimal("1"), max_value=Decimal("1000"), places=2)
    )
    original = target(closes)[s]
    outside = [i for i in range(len(closes)) if i < s or i > s + 21]
    for i in outside:
        moved = list(closes)
        moved[i] = replacement
        assert target(moved)[s] == original


# --- Spearman ----------------------------------------------------------------


def test_spearman_averages_tied_ranks() -> None:
    # xs = [.5, .5, .5, .25, .75, .75] -> average ranks [3, 3, 3, 1, 5.5, 5.5]
    # ys = [3, 1, 2, 1, 2, 3]          -> average ranks [5.5, 1.5, 3.5, 1.5, 3.5, 5.5]
    # Mean rank 3.5. dx = [-.5, -.5, -.5, -2.5, 2, 2], dy = [2, -2, 0, -2, 0, 2].
    # cov = -1 + 1 + 0 + 5 + 0 + 4 = 9; vx = .75 + 6.25 + 8 = 15; vy = 16.
    # rho = 9 / sqrt(240) = 0.580948 (6 dp). First-occurrence ranks give
    # 0.542857 instead.
    xs = [Decimal(v) for v in ("0.5", "0.5", "0.5", "0.25", "0.75", "0.75")]
    ys = [Decimal(v) for v in (3, 1, 2, 1, 2, 3)]
    assert spearman(xs, ys) == Decimal("0.580948")


def test_spearman_with_a_tie_on_one_side_only() -> None:
    # xs ranks [1, 2.5, 2.5, 4], ys ranks [1, 3, 2, 4]. dx = [-1.5, 0, 0, 1.5],
    # dy = [-1.5, .5, -.5, 1.5]: cov 4.5, vx 4.5, vy 5. rho = 4.5/sqrt(22.5)
    # = 0.948683. Ordinal ranks would give 1 - 6*2/60 = 0.8.
    xs = [Decimal(v) for v in (1, 2, 2, 3)]
    ys = [Decimal(v) for v in (1, 3, 2, 4)]
    assert spearman(xs, ys) == Decimal("0.948683")


def test_spearman_rounds_half_up() -> None:
    # A balanced 2x2 table, P=129, Q=127 (n=512): phi = 2/256 = 0.0078125
    # exactly, a tie at the sixth place. ROUND_HALF_UP gives 0.007813;
    # Python's default ROUND_HALF_EVEN would give 0.007812.
    rows = _table(129, 127)
    assert spearman([x for x, _ in rows], [y for _, y in rows]) == Decimal("0.007813")


def test_spearman_is_rank_based_and_undefined_when_constant() -> None:
    xs = [Decimal(v) for v in (1, 2, 3, 4)]
    cubes = [Decimal(v) for v in (1, 8, 27, 64)]
    assert spearman(xs, cubes) == Decimal("1.000000")
    assert spearman(xs, list(reversed(cubes))) == Decimal("-1.000000")
    assert spearman(xs, [Decimal(5)] * 4) is None
    assert spearman([Decimal(1)], [Decimal(2)]) is None
    with pytest.raises(ValueError):
        spearman(xs, cubes[:3])


# --- the noise floor ----------------------------------------------------------


def test_the_noise_floor_deflates_n_by_the_21_session_overlap() -> None:
    # 2/sqrt(n/21): n=336 -> 2/sqrt(16) = 0.5; n=525 -> 2/5 = 0.4;
    # n=84 -> 2/2 = 1; n=252 -> 2/sqrt(12) = 0.577350. 2/sqrt(n) would give
    # 0.109109 at 336.
    assert noise_floor(336) == Decimal("0.500000")
    assert noise_floor(525) == Decimal("0.400000")
    assert noise_floor(84) == Decimal("1.000000")
    assert noise_floor(252) == Decimal("0.577350")


def _floor_fixture(
    tables: dict[str, tuple[int, int]],
) -> tuple[dict[str, list[Decimal | None]], list[Decimal | None], list[date], int]:
    """336 admissible labels at s = 0..335 for a fold at e = 357 (s + 21 < 357).

    Every component shares one y; each is a balanced table against it.
    Nothing is labelled from s = 336 on.
    """
    e, n_sessions = 357, 380
    ys: list[Decimal | None] = [Y_CALM] * 168 + [Y_ROUGH] * 168
    pct: dict[str, list[Decimal | None]] = {}
    for key, (agree, disagree) in tables.items():
        assert agree + disagree == 168
        # Against the calm half: `agree` high then `disagree` low; against
        # the rough half: `agree` low then `disagree` high.
        xs = [X_HI] * agree + [X_LO] * disagree + [X_LO] * agree + [X_HI] * disagree
        pct[key] = _pad(xs, n_sessions)
    return pct, _pad(ys, n_sessions), _days(n_sessions), e


def test_the_floor_is_strict_and_straddled_to_the_reported_digit() -> None:
    # n = 336, floor = 0.500000 exactly.
    #   vix_level: P=126, Q=42 -> phi = 84/168 = 0.500000 -> NOT above the floor.
    #   fii_1d:    P=127, Q=41 -> phi = 86/168 = 0.511905 -> weighted.
    #   dii_1d:    P=125, Q=43 -> phi = 82/168 = 0.488095 -> below. This one
    #     lies between 2/sqrt(336) = 0.109109 and 2/sqrt(336/21) = 0.5: a
    #     floor computed on n instead of n/21 would weight it.
    pct, tgt, sessions, e = _floor_fixture(
        {"vix_level": (126, 42), "fii_1d": (127, 41), "dii_1d": (125, 43)}
    )
    w = _weights(fit_fold(pct, tgt, e, sessions))
    assert w["vix_level"] == ComponentWeight(
        "vix_level",
        Decimal("0.500000"),
        336,
        Decimal("0.500000"),
        1,
        Decimal(0),
        "below_noise_floor",
    )
    assert w["fii_1d"] == ComponentWeight(
        "fii_1d",
        Decimal("0.511905"),
        336,
        Decimal("0.500000"),
        1,
        Decimal("1.000000"),
        "weighted",
    )
    assert w["dii_1d"] == ComponentWeight(
        "dii_1d",
        Decimal("0.488095"),
        336,
        Decimal("0.500000"),
        1,
        Decimal(0),
        "below_noise_floor",
    )


def test_a_noise_component_is_unweighted_and_the_strong_ones_split_by_ic() -> None:
    # n = 336, floor 0.5.
    #   vix_level: P=21,  Q=147 -> phi = -126/168 = -0.750000 (sign -1)
    #   fii_5d:    P=140, Q=28  -> phi = 112/168 = 0.666667
    #   dii_5d:    P=85,  Q=83  -> phi = 2/168 = 0.011905 (noise)
    # weights over |IC|: 0.75/1.416667 = 0.529412, 0.666667/1.416667 = 0.470588.
    pct, tgt, sessions, e = _floor_fixture(
        {"vix_level": (21, 147), "fii_5d": (140, 28), "dii_5d": (85, 83)}
    )
    w = _weights(fit_fold(pct, tgt, e, sessions))
    assert w["dii_5d"] == ComponentWeight(
        "dii_5d",
        Decimal("0.011905"),
        336,
        Decimal("0.500000"),
        1,
        Decimal(0),
        "below_noise_floor",
    )
    assert (w["vix_level"].ic, w["vix_level"].sign) == (Decimal("-0.750000"), -1)
    assert w["vix_level"].weight == Decimal("0.529412")
    assert (w["fii_5d"].ic, w["fii_5d"].sign) == (Decimal("0.666667"), 1)
    assert w["fii_5d"].weight == Decimal("0.470588")
    total = sum((c.weight for c in w.values()), Decimal(0))
    assert abs(total - 1) <= Decimal("0.000001")


def test_when_nothing_clears_the_floor_every_weight_is_zero_with_no_fallback() -> None:
    pct, tgt, sessions, e = _floor_fixture({"vix_level": (85, 83), "pcr": (83, 85)})
    fold = fit_fold(pct, tgt, e, sessions)
    assert all(c.weight == 0 for c in fold.components)
    w = _weights(fold)
    assert (w["vix_level"].reason, w["pcr"].reason) == ("below_noise_floor", "below_noise_floor")
    # No equal-weight fallback: the composite is undefined, not a mean.
    assert composite(fold, {"vix_level": Decimal("0.9"), "pcr": Decimal("0.9")}) is None


def test_a_constant_input_has_no_ic_and_is_unweighted() -> None:
    pct, tgt, sessions, e = _floor_fixture({"vix_level": (126, 42)})
    pct["pcr"] = _pad([Decimal("0.5")] * 336, len(sessions))
    w = _weights(fit_fold(pct, tgt, e, sessions))
    assert w["pcr"] == ComponentWeight(
        "pcr", None, 336, Decimal("0.500000"), 0, Decimal(0), "below_noise_floor"
    )


# --- the embargo --------------------------------------------------------------


def test_a_label_ending_on_the_effective_session_is_embargoed() -> None:
    # Fold at e = 357. The label at s = 335 ends at 335 + 21 = 356 = e - 1:
    # admissible. The label at s = 336 ends at 357 = e: it reads the close
    # of e itself, and is NOT admissible.
    # Admissible labels 0..335 hold a phi = 0.5 table: exactly on the floor
    # 0.500000, so below it. The leaked label at 336 is (x high, y calm).
    # Admitting it gives a = 127, d = 126, b = c = 42 over n = 337:
    #   phi = (127*126 - 42*42) / (169*168) = 14238/28392 = 0.501479,
    #   floor(337) = 2*sqrt(21/337) = 0.499258
    # so the leak would turn an unweighted component into the only weighted one.
    pct, tgt, sessions, e = _floor_fixture({"vix_level": (126, 42)})
    pct["vix_level"][336] = X_HI
    tgt[336] = Y_CALM
    fold = fit_fold(pct, tgt, e, sessions)
    vix = _weights(fold)["vix_level"]
    assert (vix.n, vix.ic, vix.reason, vix.weight) == (
        336,
        Decimal("0.500000"),
        "below_noise_floor",
        Decimal(0),
    )
    assert fold.trained_through == sessions[335]


def test_min_train_straddle_251_is_insufficient_252_is_considered() -> None:
    # A perfectly informative component (x moves with y), labelled at every
    # s. Fold at e = 272 admits s = 0..250 (251 labels); e = 273 admits 252.
    n_sessions = 300
    rows = [(X_HI, Y_CALM) if s % 2 else (X_LO, Y_ROUGH) for s in range(n_sessions)]
    pct = {"vix_level": [x for x, _ in rows]}
    tgt: list[Decimal | None] = [y for _, y in rows]
    sessions = _days(n_sessions)
    short = _weights(fit_fold(pct, tgt, 272, sessions))["vix_level"]
    assert short == ComponentWeight(
        "vix_level", None, 251, None, 0, Decimal(0), "insufficient_history"
    )
    enough = _weights(fit_fold(pct, tgt, 273, sessions))["vix_level"]
    assert enough == ComponentWeight(
        "vix_level",
        Decimal("1.000000"),
        252,
        Decimal("0.577350"),
        1,
        Decimal("1.000000"),
        "weighted",
    )


_BASE_N, _BASE_E = 300, 290
_rng = random.Random(20261130)
_BASE_PCT: dict[str, list[Decimal | None]] = {
    "vix_level": [Decimal(_rng.randint(0, 1000)) / 1000 for _ in range(_BASE_N)],
    "pcr": [Decimal(_rng.randint(0, 1000)) / 1000 for _ in range(_BASE_N)],
}
_BASE_TGT: list[Decimal | None] = [-Decimal(_rng.randint(1, 1000)) / 100000 for _ in range(_BASE_N)]
_maybe_value = st.one_of(
    st.none(), st.decimals(min_value=Decimal("-1"), max_value=Decimal("1"), places=4)
)


@given(
    tgt_tail=st.lists(_maybe_value, min_size=31, max_size=31),
    pct_tail=st.lists(_maybe_value, min_size=31, max_size=31),
)
@settings(max_examples=60, deadline=None)
def test_no_label_that_reads_a_close_at_or_after_e_moves_the_fold(
    tgt_tail: list[Decimal | None], pct_tail: list[Decimal | None]
) -> None:
    """Every label at s >= e - 21 = 269 reads the close of e or later. Any

    values there -- target or percentile -- must leave the fold unchanged.
    """
    sessions = _days(_BASE_N)
    base = fit_fold(_BASE_PCT, _BASE_TGT, _BASE_E, sessions)
    cut = _BASE_E - 21
    tgt = list(_BASE_TGT[:cut]) + tgt_tail
    pct = {k: (list(v[:cut]) + pct_tail if k == "vix_level" else v) for k, v in _BASE_PCT.items()}
    assert fit_fold(pct, tgt, _BASE_E, sessions) == base


# --- orientation (R-C, layer one) --------------------------------------------


def test_a_component_that_rises_before_volatility_learns_a_negative_sign() -> None:
    # 400 sessions in blocks of 50, odd blocks turbulent (returns +-3%), even
    # blocks calm (+-0.2%). "VIX" turns high 10 sessions before each turbulent
    # block and stays high through it; its mirror falls at the same moments.
    # The target is built from closes, so it is the real -sum(r^2).
    n_sessions = 400
    closes = [Decimal(10000)]
    for k in range(1, n_sessions):
        step = Decimal("0.03") if (k // 50) % 2 else Decimal("0.002")
        closes.append(closes[-1] * (1 + step if k % 2 else 1 - step))
    vix: list[Decimal | None] = [
        Decimal("0.9") if ((s + 10) // 50) % 2 else Decimal("0.1") for s in range(n_sessions)
    ]
    mirror: list[Decimal | None] = [None if v is None else 1 - v for v in vix]
    sessions = _days(n_sessions)
    fold = fit_fold({"vix_level": vix, "pcr": mirror}, target(closes), 380, sessions)
    w = _weights(fold)
    assert (w["vix_level"].sign, w["vix_level"].reason) == (-1, "weighted")
    assert (w["pcr"].sign, w["pcr"].reason) == (1, "weighted")
    # Exact mirrors have exactly opposite ICs, so they split the weight.
    assert w["pcr"].ic is not None
    assert w["vix_level"].ic == -w["pcr"].ic
    assert (w["vix_level"].weight, w["pcr"].weight) == (Decimal("0.500000"), Decimal("0.500000"))
    # High VIX lowers the composite: it enters as 1 - pct.
    calm = composite(fold, {"vix_level": Decimal("0.1"), "pcr": Decimal("0.9")})
    fear = composite(fold, {"vix_level": Decimal("0.9"), "pcr": Decimal("0.1")})
    assert (calm, fear) == (Decimal("0.9"), Decimal("0.1"))


# --- expanding, not rolling ---------------------------------------------------


def test_the_window_expands_so_early_labels_still_vote() -> None:
    # 1,000 early labels where x moves with y (P=500, Q=0), then 756 recent
    # labels where it moves against (P=0, Q=378). Over all 1,756 the table is
    # a = d = 500, b = c = 378: phi = 122/878 = 0.138952, sign +1. A rolling
    # 756-label window would see only the recent block: phi = -1, sign -1.
    # floor(1756) = 2*sqrt(21/1756) = 0.218714, so it is below the floor
    # either way; the sign and the IC are what the window decides.
    rows = _table(500, 0) + _table(0, 378)
    n_sessions = 1756 + 21 + 5
    pct = {"vix_level": _pad([x for x, _ in rows], n_sessions)}
    tgt = _pad([y for _, y in rows], n_sessions)
    vix = _weights(fit_fold(pct, tgt, 1777, _days(n_sessions)))["vix_level"]
    assert vix == ComponentWeight(
        "vix_level",
        Decimal("0.138952"),
        1756,
        Decimal("0.218714"),
        1,
        Decimal(0),
        "below_noise_floor",
    )


# --- folds --------------------------------------------------------------------


def test_fold_starts_are_half_yearly_and_follow_the_sessions_not_the_calendar() -> None:
    sessions = [
        date(2021, 12, 30),
        date(2021, 12, 31),
        date(2022, 1, 3),  # 1 and 2 January are not sessions
        date(2022, 1, 4),
        date(2022, 6, 30),
        date(2022, 7, 4),  # 1 July (a Friday) is a holiday here
        date(2022, 7, 5),
        date(2022, 12, 30),
        date(2023, 1, 2),
    ]
    assert fold_starts(sessions) == [2, 5, 8]
    assert fold_starts([date(2022, 3, 1), date(2022, 6, 30)]) == []
    assert fold_starts([date(2022, 8, 1), date(2022, 12, 30)]) == []


def _oos_fixture() -> tuple[dict[str, list[Decimal | None]], list[Decimal | None], list[date]]:
    """Calendar days from 2017-01-01 as sessions, 600 of them. Fold starts:

    181 (2017-07-01, 160 labels: dropped), 365 (2018-01-01), 546 (2018-07-01).
      s   0..343  344 labels, x against y (P=0, Q=172), in blocks
      s 344..364   21 decoys before the 2018-01 period: x with y
      s 365..524  160 labels of the 2018-01 period, paired SESSION BY SESSION:
                  j = s - 365. The 2018-01 fold learns sign -1, so its
                  composite is c = 1 - x. c is high on even j and low on odd
                  j, and y follows c except where j % 8 is 0 or 1 (40 flips).
      s 525..545   21 embargoed decoys (s + 21 >= 546): x with y
      s 546..      unlabelled
    Because c alternates every session, pairing c at s with x or y one
    session away flips nearly every pair.
    """
    with_y = [(X_HI, Y_CALM) if i % 2 == 0 else (X_LO, Y_ROUGH) for i in range(21)]
    period: list[tuple[Decimal, Decimal]] = []
    for j in range(160):
        c_high = j % 2 == 0
        calm = c_high != (j % 8 in (0, 1))
        period.append((X_LO if c_high else X_HI, Y_CALM if calm else Y_ROUGH))
    rows = _table(0, 172) + with_y + period + with_y
    sessions = _days(600, date(2017, 1, 1))
    pct = {"vix_level": _pad([x for x, _ in rows], len(sessions))}
    return pct, _pad([y for _, y in rows], len(sessions)), sessions


def test_walk_forward_emits_a_fold_per_half_year_with_its_prior_oos_ic() -> None:
    pct, tgt, sessions = _oos_fixture()
    folds = walk_forward(pct, tgt, sessions)
    assert [f.effective_from for f in folds] == [date(2018, 1, 1), date(2018, 7, 1)]
    # trained_through is the latest admissible label: s = 365-22 = 343 and 546-22 = 524.
    assert [f.trained_through for f in folds] == [date(2017, 12, 10), date(2018, 6, 9)]
    assert {f.method for f in folds} == {"ic_negvol21_v1"}
    assert [c.key for c in folds[0].components] == [c.key for c in COMPONENTS]
    first, second = _weights(folds[0])["vix_level"], _weights(folds[1])["vix_level"]
    # 2018-01: 344 labels, all against: IC -1, floor 2*sqrt(21/344) = 0.494152.
    assert first == ComponentWeight(
        "vix_level",
        Decimal("-1.000000"),
        344,
        Decimal("0.494152"),
        -1,
        Decimal("1.000000"),
        "weighted",
    )
    # 2018-07: s 0..524, 525 labels. In x terms the period is (x lo, calm) 60,
    # (x lo, rough) 20, (x hi, rough) 60, (x hi, calm) 20. Totals:
    # (hi, calm) a = 20+11 = 31, (lo, rough) d = 20+10 = 30,
    # (hi, rough) b = 60+172 = 232, (lo, calm) c = 60+172 = 232.
    # Margins 263/262 each: phi = (31*30 - 232^2)/(263*262) = -52894/68906
    # = -0.767625. floor 2*sqrt(21/525) = 0.400000.
    assert second == ComponentWeight(
        "vix_level",
        Decimal("-0.767625"),
        525,
        Decimal("0.400000"),
        -1,
        Decimal("1.000000"),
        "weighted",
    )
    # The 2018-01 fold scored out of sample on s = 365..524 (its own period,
    # complete before 546). Composite c = 1 - x against y: (c hi, calm) 60,
    # (c lo, rough) 60, (c hi, rough) 20, (c lo, calm) 20, so
    # phi = 40/80 = 0.500000. The decoys at 344..364 (before the period) and
    # 525..545 (embargoed) have c against y and would pull it down if
    # admitted. Ignoring the sign gives -0.5. Pairing c at s with tomorrow's
    # percentile, or y at s with yesterday's, flips the alternating pairs to
    # about -0.5.
    assert folds[0].prior_oos_ic is None
    assert folds[1].prior_oos_ic == Decimal("0.500000")


def test_walk_forward_drops_folds_with_too_little_history() -> None:
    # Sessions from 2017-07-01: the 2018-01 fold (index 184) has 163 labels,
    # under 252, and is dropped. The 2018-07 fold (index 365) has 344, and
    # the 2019-01 fold (index 549) has 528.
    sessions = _days(600, date(2017, 7, 1))
    rows = [(X_HI, Y_CALM) if s % 2 else (X_LO, Y_ROUGH) for s in range(600)]
    pct = {"vix_level": [x for x, _ in rows]}
    folds = walk_forward(pct, [y for _, y in rows], sessions)
    assert [f.effective_from for f in folds] == [date(2018, 7, 1), date(2019, 1, 1)]
    assert [_weights(f)["vix_level"].n for f in folds] == [344, 528]
    assert folds[0].prior_oos_ic is None


def test_an_all_unweighted_previous_fold_has_no_oos_ic() -> None:
    pct, tgt, sessions = _oos_fixture()
    folds = walk_forward(pct, tgt, sessions)
    empty = replace(
        folds[0],
        components=tuple(
            replace(c, weight=Decimal(0), reason="below_noise_floor") for c in folds[0].components
        ),
    )
    again = fit_fold(pct, tgt, 546, sessions, previous=empty)
    assert again.prior_oos_ic is None


# --- point in time ------------------------------------------------------------


def _fold(effective_from: date, weights: dict[str, tuple[str, int]]) -> FoldWeights:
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


def test_the_fold_in_force_is_the_latest_effective_on_or_before_the_day() -> None:
    a = _fold(date(2022, 1, 3), {"vix_level": ("1", -1)})
    b = _fold(date(2023, 1, 2), {"vix_level": ("1", -1)})
    folds = [a, b]
    assert fold_in_force(folds, date(2022, 1, 2)) is None
    assert fold_in_force(folds, date(2022, 1, 3)) is a
    assert fold_in_force(folds, date(2023, 1, 1)) is a
    assert fold_in_force(folds, date(2023, 1, 2)) is b
    assert fold_in_force(folds, date(2030, 1, 1)) is b


def test_the_composite_renormalises_over_present_weight_and_has_a_coverage_floor() -> None:
    fold = _fold(date(2022, 1, 3), {"vix_level": ("0.6", -1), "pcr": ("0.4", 1)})
    # Both present: (0.6*(1-0.8) + 0.4*0.3) / 1 = (0.12 + 0.12) = 0.24.
    both = composite(fold, {"vix_level": Decimal("0.8"), "pcr": Decimal("0.3")})
    assert both == Decimal("0.24")
    # pcr missing: renormalised over vix alone, 1 - 0.8 = 0.2. Not 0.6*0.2
    # (missing as 0) and not 0.12 + 0.4*0.5 (missing as neutral).
    assert composite(fold, {"vix_level": Decimal("0.8"), "pcr": None}) == Decimal("0.2")
    # Coverage straddle: 0.49 present is NULL, 0.50 present scores.
    thin = _fold(date(2022, 1, 3), {"vix_level": ("0.49", 1), "pcr": ("0.51", 1)})
    assert composite(thin, {"vix_level": Decimal("0.8")}) is None
    half = _fold(date(2022, 1, 3), {"vix_level": ("0.50", 1), "pcr": ("0.50", 1)})
    assert composite(half, {"vix_level": Decimal("0.8")}) == Decimal("0.8")


def test_compose_fold_names_all_unweighted_and_reports_no_present_weight() -> None:
    fold = _fold(date(2022, 1, 3), {})
    assert compose_fold(fold, {"vix_level": Decimal("0.8")}) == Composition(
        None, "all_unweighted", Decimal(0)
    )


def test_compose_fold_names_insufficient_coverage_with_its_present_weight() -> None:
    thin = _fold(date(2022, 1, 3), {"vix_level": ("0.49", 1), "pcr": ("0.51", 1)})
    assert compose_fold(thin, {"vix_level": Decimal("0.8"), "pcr": None}) == Composition(
        None, "insufficient_coverage", Decimal("0.49")
    )


def test_compose_fold_returns_the_value_with_its_denominator() -> None:
    # vix 0.6 (sign -1) at 0.8 and pcr 0.4 at 0.3 present; dii_1d 0.2 missing.
    # present weight 1.0 of 1.2 (0.83 >= 0.5).
    # value = (0.6*0.2 + 0.4*0.3) / 1.0 = 0.24.
    fold = _fold(
        date(2022, 1, 3), {"vix_level": ("0.6", -1), "pcr": ("0.4", 1), "dii_1d": ("0.2", 1)}
    )
    out = compose_fold(fold, {"vix_level": Decimal("0.8"), "pcr": Decimal("0.3")})
    assert out == Composition(Decimal("0.24"), None, Decimal("1.0"))
    assert composite(fold, {"vix_level": Decimal("0.8"), "pcr": Decimal("0.3")}) == out.value


# --- shapes -------------------------------------------------------------------


def test_fit_fold_refuses_an_unknown_component_or_a_misaligned_series() -> None:
    sessions = _days(30)
    tgt: list[Decimal | None] = [None] * 30
    with pytest.raises(ValueError):
        fit_fold({"macro_news": [None] * 30}, tgt, 25, sessions)
    with pytest.raises(ValueError):
        fit_fold({"vix_level": [None] * 29}, tgt, 25, sessions)
    with pytest.raises(ValueError):
        fit_fold({}, tgt[:29], 25, sessions)
    with pytest.raises(ValueError):
        fit_fold({}, tgt, 30, sessions)
    unobserved = fit_fold({}, tgt, 25, sessions)
    assert {c.reason for c in unobserved.components} == {"insufficient_history"}
    assert unobserved.trained_through is None


def test_the_floor_needs_a_label_and_the_previous_fold_must_precede_e() -> None:
    with pytest.raises(ValueError):
        noise_floor(0)
    pct, tgt, sessions = _oos_fixture()
    folds = walk_forward(pct, tgt, sessions)
    with pytest.raises(ValueError):
        fit_fold(pct, tgt, 365, sessions, previous=folds[1])  # 2018-07 is not before 2018-01
    stray = replace(folds[0], effective_from=date(2016, 6, 1))  # not a session
    with pytest.raises(ValueError):
        fit_fold(pct, tgt, 546, sessions, previous=stray)
