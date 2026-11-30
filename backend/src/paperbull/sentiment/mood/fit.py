"""The walk-forward fit of the mood score's weights (Ruling R-A, as amended).

**The target is the risk regime, not the return** (owner's decision,
2026-11-30). For session t it is the *negated* forward 21-session realised
volatility of `index:nifty_50`: `-sum(r**2)` over the log returns of
sessions t+1 ... t+21, not demeaned. R-A states it as `-sqrt(mean(r**2))`;
Spearman is rank-based and both are strictly decreasing in `sum(r**2)`, so
the square root and the `/21` change no rank and are left out. Higher means
calmer, which means greed (Ruling R-C). Measured on real data, a
forward-*return* target made a VIX spike read as greed, because high-fear
periods were followed by higher returns, and no component cleared the noise
floor (plan, pre-flight 6).

**Not demeaned, deliberately.** A demeaned standard deviation ranks a
steadily trending window (every return equal) as perfectly calm. A 21-day
fall of 2% a day is not calm.

**The window is t+1 ... t+21, never t.** r_{t+1} = ln(C_{t+1}/C_t) reads the
close of t, but the return *into* t (r_t) is already history at t and is not
part of what lies ahead. So the label at s reads closes s ... s+21, and that
is the whole of the look-ahead the embargo has to fence.

**The embargo.** A fold takes effect at session index e and is fitted on the
labels at s with `s + HORIZON < e` -- the label's last close, s+21, is
strictly before e. A label with s+21 == e reads the close of e, which no
score computed at e could have known before the session. That is §5.4's
embargo equal to the label horizon. `_admissible` is the one definition,
used by the fit and by the out-of-sample metric alike.

**Weights.** Per component, per fold: IC = Spearman(raw percentile, target)
over the admissible labels, n = their count. sign = sign(IC), learned. The
weight is |IC| if |IC| > 2/sqrt(n/21), else 0: a floor that deflates n for
the 21-session overlap of consecutive labels only. Do not "correct" it to n:
overlapping labels are not independent. **It is not a 95% test for a
persistent input.** Volatility clusters beyond 21 sessions, and a rolling
percentile of a slow series (VIX, the DMAs, breadth) stays autocorrelated
for months, so the true deflation is larger. Measured on the 2024 fold (VIX
rank vs target rank, Bartlett inflation), it is ~47 rather than 21, which puts
a true 95% floor near 0.44 against this floor's 0.29. **Cost:** the floor is
lenient by about 1.5x in |IC| for persistent inputs. A component newly
admitted near its floor is weak evidence. The constant is R-A's convention
and is kept. Weights are
normalised to sum to 1 over the components that clear the floor. **There is
no equal-weight fallback**: if nothing clears, every weight is 0, and the
composite (and so the score, Task 6) is NULL. Sixteen components of noise at
|IC| ~0.1 would otherwise together outweigh VIX at 0.6 (R-A).

**Folds** take effect every six months, on the first session on or after
1 January and 1 July *in the data*, never on those dates as calendar dates
(controller's RULING 12: §5.4's "expanding training window, 6-month test
windows"). The window expands from the first labelled session. A component
needs `MIN_TRAIN` labels to be considered at all.

**Arithmetic.** Everything is `Decimal`, including the Spearman correlation
(average ranks are multiples of 1/2, so the sums are exact and only the final
square root and division round). Nothing becomes a `float`, so
`research/numeric.py`, the one Decimal<->float boundary, is not needed here.
Reported figures (IC, floor, weight) are quantized to 6 dp `ROUND_HALF_UP`,
and **the floor decision and the normalisation are made on those reported
figures**, so a reader can reproduce every weight from the report alone.
"""

from bisect import bisect_right
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from paperbull.sentiment.mood.components import COMPONENTS

#: The label horizon in sessions, and so the embargo. Restate `21` as a
#: literal in any test that must witness a change to it (catalogue B).
HORIZON = 21
#: Admissible labels a component needs before a fold considers it.
MIN_TRAIN = 252
METHOD = "ic_negvol21_v1"
#: The share of a fold's total weight that must be present for a day to
#: score (Ruling R-B, Addition 1). Defined here because the out-of-sample
#: metric composes with it; Task 6's `compose` must use this, not a copy.
COVERAGE_FLOOR = Decimal("0.5")

WEIGHTED = "weighted"
BELOW_NOISE_FLOOR = "below_noise_floor"
INSUFFICIENT_HISTORY = "insufficient_history"
#: The composition's two null reasons (Task 6 stores them as `null_reason`).
ALL_UNWEIGHTED = "all_unweighted"
INSUFFICIENT_COVERAGE = "insufficient_coverage"

_SCALE = Decimal("0.000001")
_ZERO = Decimal("0").quantize(_SCALE)
_FLOOR_Z = Decimal(2)
_JULY = 7
_COMPONENT_KEYS = frozenset(c.key for c in COMPONENTS)


@dataclass(frozen=True)
class ComponentWeight:
    """One component's fit in one fold.

    `ic` is the *raw* (signed) Spearman IC, `None` when not computed
    (`insufficient_history`) or undefined (a constant input or target).
    `floor` is 2/sqrt(n/21), `None` for `insufficient_history`. `sign` is
    sign(ic), reported even below the floor, 0 when `ic` is `None` or 0.
    `weight` is 0 unless `reason == "weighted"`.
    """

    key: str
    ic: Decimal | None
    n: int
    floor: Decimal | None
    sign: int
    weight: Decimal
    reason: str


@dataclass(frozen=True)
class FoldWeights:
    """The weights in force from `effective_from` until the next fold.

    `components` is all 17, in registry order. `trained_through` is the
    session of the latest admissible label (its window read closes through
    21 sessions later, still before `effective_from`), `None` if there was
    none. `prior_oos_ic` is the out-of-sample record of the *previous* fold:
    reported, never used to choose anything.
    """

    effective_from: date
    trained_through: date | None
    method: str
    components: tuple[ComponentWeight, ...]
    prior_oos_ic: Decimal | None


def target(closes: Sequence[Decimal]) -> list[Decimal | None]:
    """-sum(r**2) over the log returns of sessions t+1 ... t+21, per t.

    `None` for the last 21 sessions, whose window is not yet complete.
    """
    for close in closes:
        if close <= 0:
            raise ValueError(f"a close must be positive, got {close}")
    n = len(closes)
    squared: list[Decimal] = [Decimal(0)] * n
    for k in range(1, n):
        r = (closes[k] / closes[k - 1]).ln()
        squared[k] = r * r
    out: list[Decimal | None] = [None] * n
    for t in range(n - HORIZON):
        out[t] = -sum(squared[t + 1 : t + 1 + HORIZON], Decimal(0))
    return out


def fold_starts(sessions: Sequence[date]) -> list[int]:
    """The index of the first session of each half-year (January, July).

    A half-year starts where the session's (year, half) differs from the
    previous session's, so a 1 January or 1 July holiday moves the fold to
    the first session after it. Index 0 is never a fold start: a fold
    effective on the first session of the data has no label before it by
    construction.
    """
    return [i for i in range(1, len(sessions)) if _half(sessions[i]) != _half(sessions[i - 1])]


def _half(day: date) -> tuple[int, int]:
    return day.year, 0 if day.month < _JULY else 1


def _average_ranks(values: Sequence[Decimal]) -> list[Decimal]:
    """1-based ranks, ties given the mean of the positions they span."""
    order = sorted(range(len(values)), key=lambda i: values[i])
    ranks = [Decimal(0)] * len(values)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
            j += 1
        mean_rank = Decimal(i + j + 2) / 2
        for k in range(i, j + 1):
            ranks[order[k]] = mean_rank
        i = j + 1
    return ranks


def spearman(xs: Sequence[Decimal], ys: Sequence[Decimal]) -> Decimal | None:
    """The Pearson correlation of average ranks, 6 dp `ROUND_HALF_UP`.

    `None` for fewer than two pairs or when either side is constant (the
    correlation is undefined, not zero).
    """
    if len(xs) != len(ys):
        raise ValueError(f"length mismatch: {len(xs)} vs {len(ys)}")
    n = len(xs)
    if n < 2:
        return None
    rx, ry = _average_ranks(xs), _average_ranks(ys)
    mean = Decimal(n + 1) / 2
    cov = sum(((a - mean) * (b - mean) for a, b in zip(rx, ry, strict=True)), Decimal(0))
    vx = sum(((a - mean) * (a - mean) for a in rx), Decimal(0))
    vy = sum(((b - mean) * (b - mean) for b in ry), Decimal(0))
    if vx == 0 or vy == 0:
        return None
    rho = cov / (vx * vy).sqrt()
    return rho.quantize(_SCALE, rounding=ROUND_HALF_UP)


def noise_floor(n: int) -> Decimal:
    """2/sqrt(n/21) = 2*sqrt(21/n), 6 dp: the |IC| a component must exceed."""
    if n <= 0:
        raise ValueError(f"the floor needs at least one label, got {n}")
    return (_FLOOR_Z * (Decimal(HORIZON) / Decimal(n)).sqrt()).quantize(
        _SCALE, rounding=ROUND_HALF_UP
    )


def _admissible(s: int, e: int) -> bool:
    """A label at s may train (or score) a fold effective at e: its last

    close, s+21, is strictly before e. The one definition of the embargo.
    """
    return s + HORIZON < e


def adjusted_percentile(pct: Decimal, sign: int) -> Decimal:
    """The sign-adjusted percentile (Ruling R-C): `pct` as-is for `sign > 0`,

    `1 - pct` otherwise. Public (not `_adjusted`) because Task 6's `compose`
    needs this exact formula for its per-component breakdown (`adjusted` on
    `ComponentScore`) and must not re-derive it -- the same concern T5-R2
    raised about `compose_fold`/`composite`: a second definition drifts.
    """
    return pct if sign > 0 else 1 - pct


@dataclass(frozen=True)
class Composition:
    """One day's composition under one fold: the one definition.

    `value` is the renormalised weighted mean of adjusted percentiles, in
    [0, 1] and unquantized, or `None` with `null_reason` set. `present_weight`
    is the summed weight of the weighted components present on the day: the
    denominator of `value`, and of Task 6's contributions. It is 0 when the
    fold weights nothing.
    """

    value: Decimal | None
    null_reason: str | None
    present_weight: Decimal


def compose_fold(fold: FoldWeights, pct_at: Mapping[str, Decimal | None]) -> Composition:
    """Compose one day. Task 6's `compose` calls this; it never re-derives it.

    NULL with `all_unweighted` when the fold weights nothing (there is no
    equal-weight fallback), or with `insufficient_coverage` when the present
    components carry less than `COVERAGE_FLOOR` of the fold's total weight.
    """
    weighted = [c for c in fold.components if c.weight > 0]
    if not weighted:
        return Composition(None, ALL_UNWEIGHTED, _ZERO)
    total = sum((c.weight for c in weighted), Decimal(0))
    present = [(c, p) for c in weighted if (p := pct_at.get(c.key)) is not None]
    present_weight = sum((c.weight for c, _ in present), Decimal(0))
    if present_weight / total < COVERAGE_FLOOR:
        return Composition(None, INSUFFICIENT_COVERAGE, present_weight)
    acc = sum((c.weight * adjusted_percentile(p, c.sign) for c, p in present), Decimal(0))
    return Composition(acc / present_weight, None, present_weight)


def composite(fold: FoldWeights, pct_at: Mapping[str, Decimal | None]) -> Decimal | None:
    """`compose_fold(...).value`: the composite alone, `None` when NULL."""
    return compose_fold(fold, pct_at).value


def _fit_component(
    key: str,
    pct: Sequence[Decimal | None] | None,
    tgt: Sequence[Decimal | None],
    e: int,
) -> ComponentWeight:
    xs: list[Decimal] = []
    ys: list[Decimal] = []
    if pct is not None:
        for s in range(e):
            x, y = pct[s], tgt[s]
            if x is not None and y is not None and _admissible(s, e):
                xs.append(x)
                ys.append(y)
    n = len(xs)
    if n < MIN_TRAIN:
        return ComponentWeight(key, None, n, None, 0, _ZERO, INSUFFICIENT_HISTORY)
    ic = spearman(xs, ys)
    floor = noise_floor(n)
    sign = 0 if ic is None or ic == 0 else (1 if ic > 0 else -1)
    reason = WEIGHTED if ic is not None and abs(ic) > floor else BELOW_NOISE_FLOOR
    weight = abs(ic) if ic is not None and reason == WEIGHTED else _ZERO
    return ComponentWeight(key, ic, n, floor, sign, weight, reason)


def _normalise(raw: Sequence[ComponentWeight]) -> tuple[ComponentWeight, ...]:
    total = sum((c.weight for c in raw if c.reason == WEIGHTED), Decimal(0))
    if total == 0:
        return tuple(raw)
    return tuple(
        ComponentWeight(
            c.key,
            c.ic,
            c.n,
            c.floor,
            c.sign,
            (c.weight / total).quantize(_SCALE, rounding=ROUND_HALF_UP),
            c.reason,
        )
        if c.reason == WEIGHTED
        else c
        for c in raw
    )


def _check_shapes(
    percentiles: Mapping[str, Sequence[Decimal | None]],
    tgt: Sequence[Decimal | None],
    sessions: Sequence[date],
) -> None:
    unknown = set(percentiles) - _COMPONENT_KEYS
    if unknown:
        raise ValueError(f"not in the component registry: {sorted(unknown)}")
    if len(tgt) != len(sessions):
        raise ValueError(f"target has {len(tgt)} values for {len(sessions)} sessions")
    for key, values in percentiles.items():
        if len(values) != len(sessions):
            raise ValueError(f"{key} has {len(values)} values for {len(sessions)} sessions")


def _prior_oos_ic(
    previous: FoldWeights,
    percentiles: Mapping[str, Sequence[Decimal | None]],
    tgt: Sequence[Decimal | None],
    e: int,
    sessions: Sequence[date],
) -> Decimal | None:
    """Spearman(previous fold's composite, target) over the labels in the

    previous fold's own period, [its effective session, e), that completed
    before e -- the same embargo as the fit.
    """
    p = bisect_right(sessions, previous.effective_from) - 1
    if p < 0 or sessions[p] != previous.effective_from or p >= e:
        raise ValueError(f"previous fold {previous.effective_from} is not a session before e")
    xs: list[Decimal] = []
    ys: list[Decimal] = []
    for s in range(p, e):
        y = tgt[s]
        if y is None or not _admissible(s, e):
            continue
        c = composite(previous, {k: v[s] for k, v in percentiles.items()})
        if c is not None:
            xs.append(c)
            ys.append(y)
    return spearman(xs, ys)


def fit_fold(
    percentiles: Mapping[str, Sequence[Decimal | None]],
    tgt: Sequence[Decimal | None],
    effective_index: int,
    sessions: Sequence[date],
    *,
    previous: FoldWeights | None = None,
) -> FoldWeights:
    """The weights in force from `sessions[effective_index]`.

    `percentiles` maps component keys to raw rolling percentiles aligned with
    `sessions`; a registry key absent from it is treated as never observed.
    `previous` is the fold before this one, for `prior_oos_ic` only.
    """
    _check_shapes(percentiles, tgt, sessions)
    e = effective_index
    if not 0 <= e < len(sessions):
        raise ValueError(f"effective index {e} outside {len(sessions)} sessions")
    raw = [_fit_component(c.key, percentiles.get(c.key), tgt, e) for c in COMPONENTS]
    labelled = [s for s in range(e) if tgt[s] is not None and _admissible(s, e)]
    return FoldWeights(
        effective_from=sessions[e],
        trained_through=sessions[labelled[-1]] if labelled else None,
        method=METHOD,
        components=_normalise(raw),
        prior_oos_ic=(
            None if previous is None else _prior_oos_ic(previous, percentiles, tgt, e, sessions)
        ),
    )


def walk_forward(
    percentiles: Mapping[str, Sequence[Decimal | None]],
    tgt: Sequence[Decimal | None],
    sessions: Sequence[date],
) -> list[FoldWeights]:
    """One fold per half-year start at which some component has `MIN_TRAIN` labels.

    Training windows only grow, so the folds dropped are a prefix. Each
    emitted fold's `prior_oos_ic` scores the fold emitted before it.
    """
    folds: list[FoldWeights] = []
    for e in fold_starts(sessions):
        previous = folds[-1] if folds else None
        fold = fit_fold(percentiles, tgt, e, sessions, previous=previous)
        if any(c.reason != INSUFFICIENT_HISTORY for c in fold.components):
            folds.append(fold)
    return folds


def fold_in_force(folds: Sequence[FoldWeights], day: date) -> FoldWeights | None:
    """The fold with the greatest `effective_from <= day`, or `None` before

    the first. Point-in-time: a fold never applies before it takes effect.
    """
    best: FoldWeights | None = None
    for fold in folds:
        if fold.effective_from <= day and (
            best is None or fold.effective_from > best.effective_from
        ):
            best = fold
    return best
