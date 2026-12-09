"""§5.7's champion rule: which entrant leads each horizon slot.

§5.7, verbatim, **per horizon slot, re-evaluated after each walk-forward
cycle and monthly on live results**:

- *"Default view: champion = highest out-of-sample CAGR after costs among
  entrants with max drawdown <= 25 %."*
- *"'Max return' toggle: champion = highest CAGR after costs with no drawdown
  limit, shown with its worst drawdown and recovery time prominently."*
- *"A challenger replaces the champion only if it leads by >= 1 % CAGR over
  the full out-of-sample window (hysteresis to avoid flip-flopping)."*
- *"Once >= 12 months of live results exist, live CAGR is weighted equally
  with backtest CAGR in the rule."*

**Pure functions over results, with no database and no I/O.** This module
reads `BacktestResult`s, never a `Strategy`, so it never runs an entrant.
Ruling 31 (the stateful `clenow_momentum` singleton, made stateless by M3e
Task 1) therefore could not reach it: the caller that produced the results
owns any such hazard.

Rulings the spec leaves open, each stated where it bites:

- "≥ 1 %" is one percentage point of CAGR, not a 1 % relative improvement.
  (Task 8 brief, decision 1.)
- In the default view, no entrant inside the limit gives `None`, never a
  fall back to the max-return ranking. (Decision 2.)
- `Champion.constraint_met` describes the entrant, in both views. (Decision
  3; M3c Ruling 4.)
- The benchmark is never champion. It is excluded by code, not by any
  figure. See `BENCHMARK_CODES`. **That exclusion is now load-bearing**:
  before the owner's reversal below, a benchmark scored with turnover 0
  was also kept out by the activity filter, incidentally. With the filter
  gone, `BENCHMARK_CODES` is the only thing keeping it out, in both views
  and as an incumbent.
- **REVERSED by the owner, 2026-12-05 (M3e Task 3, T3-R1 in
  `2026-12-09-m3e-rulings.md`): an entrant need not have traded to be
  champion.** M3c's Rulings 38/51/53 made `has_traded` an eligibility
  filter: a backtest with `turnover == 0.0` could never win a slot, even
  against a traded entrant with a negative CAGR. The owner read §5.7
  literally instead -- the rule names only CAGR and drawdown, nothing
  about activity -- so a cash-sitter is now eligible and can win on a CAGR
  of 0.0. `has_traded` stays as a **reported fact**, `Champion.traded`,
  never a filter. **Cost:** in a bear window a strategy that rightly sat
  out the whole window beats one that lost money; the owner has accepted
  that as the honest reading of a falling market. M3c's ruling log
  (Rulings 38, 51, 53) carries a superseded-by note pointing here, per
  this project's convention of never deleting a superseded ruling.
- Thresholds are compared at `_PLACES` decimal places. See `_at_places`.
- Once live counts, the drawdown gate reads the worse of the two views. See
  `effective_drawdown`.
- Hysteresis applies in both views, each with its own incumbent. See
  `choose_champion`.
"""

from collections.abc import Sequence
from dataclasses import dataclass

from paperbull.research.backtest import BacktestResult
from paperbull.research.entrants.nifty50_bh import NIFTY50_BH
from paperbull.research.strategy import Horizon

BENCHMARK_CODES: frozenset[str] = frozenset({NIFTY50_BH.code})
"""Entrants that are references, never contenders for a slot.

§5.7's entrant table gives `nifty50_bh` the horizon slot **"benchmark"**,
not swing, positional or long-term. It is what every slot is compared
against, and it has no picks for the Recommendations page to show (*"The
Recommendations page for a horizon shows the champion's current picks"*).
So it is removed from every slot before eligibility is considered, in both
views, and it cannot defend as an incumbent.

**The code and the spec disagree about its horizon, and this is where that
is absorbed.** `Nifty50BuyAndHold.horizon` is `Horizon.LONG_TERM`
(`nifty50_bh.py`), because `Horizon` has no benchmark member, so the
benchmark *is* in the long-term slot as far as the type is concerned.
Changing that is out of Task 8's scope. Until it changes, exclusion by code
is what keeps the benchmark out. It used to be kept out only incidentally,
because every path that scores it reports `turnover == 0.0`. That would stop
holding the day it is scored through a tradeable replica such as
NIFTYBEES, which is the move Ruling 32 made for `dual_momentum`.

The code is taken from `nifty50_bh.py` rather than restated, so a rename
there cannot silently re-admit it."""

DRAWDOWN_LIMIT = 0.25
"""§5.7's default-view constraint: max drawdown <= 25 %, inclusive.
`BacktestResult.max_drawdown` is a positive magnitude, so this is too."""

HYSTERESIS_CAGR = 0.01
"""§5.7's "leads by >= 1 % CAGR", read as one percentage point of CAGR.

A relative reading makes the hysteresis vanish exactly where it matters
least to lose it: against a 2 % incumbent, a 1 % relative lead is 0.02
points, which is noise. §5.7 writes every CAGR threshold as a percentage."""

LIVE_WEIGHTING_MONTHS = 12
"""§5.7's "once >= 12 months of live results exist"."""

_PLACES = 10
"""Decimal places at which a threshold comparison is made.

**Why at all.** CAGR and drawdown are binary floats, and ordinary decimal
figures miss the thresholds by float noise: `0.18 - 0.17` is
`0.009999999999999981`, so a challenger exactly one point ahead would fail a
bare `>= 0.01`. And a book falling from ₹12,00,000.12 to ₹9,00,000.09 is down
exactly 25 %, but `score_curve` reports `0.2500000000000001`, so a bare
`<= 0.25` excludes an entrant sitting on §5.7's inclusive limit. Both are
pinned in the tests.

**Why rounding, not a tolerance.** `x <= limit + eps` makes `<=` and `<`
the same comparison at the limit, so the inclusivity §5.7 states could not
be witnessed by any test. After rounding, `<=` and `<` still differ at
exactly 0.25, so the boundary tests can see the operator.

**Why 10.** Ten places is 1e-10 as a fraction, which is 1e-8 of a
percentage point: a hundred-millionth of a point, so no real difference is
erased. A one-paisa excess on a ₹10 lakh book is 1e-8 as a fraction, two
orders above the rounding window. The float noise above is 1e-17 to 1e-16,
so 10 places absorb it with room to spare. **Cost if wrong:** two entrants
whose CAGRs differ by less than 5e-11 are treated as tied and decided by
`code`. The value is pinned exactly: a drawdown 3e-10 over the limit must be
excluded (fails at 9 places) and a CAGR gap of 4e-11 must tie (fails at 11
or more)."""


@dataclass(frozen=True)
class Entrant:
    """One entrant's standing in one horizon slot: its out-of-sample backtest
    and, once it has run live, its since-launch paper-trading result.

    `live_months` counts the months of live results behind `live`. A
    positive count with `live=None` is refused at construction. At 12 or
    more it would otherwise silently fall back to the backtest alone and
    skip §5.7's weighting. Below 12 it is the same caller bug, caught
    before it can bite. `live` with `live_months=0` is allowed: a live
    record younger than a month exists but does not count yet.
    """

    code: str
    horizon: Horizon
    backtest: BacktestResult
    live: BacktestResult | None = None
    live_months: int = 0

    def __post_init__(self) -> None:
        if self.live_months < 0:
            raise ValueError(f"{self.code}: live_months must be >= 0, got {self.live_months}")
        if self.live_months > 0 and self.live is None:
            raise ValueError(
                f"{self.code}: {self.live_months} months of live results claimed "
                f"but no live result given"
            )


@dataclass(frozen=True)
class Champion:
    """A slot's champion under one view.

    **`cagr_after_costs` and `max_drawdown` are the figures the rule read,
    not the entrant's raw backtest figures.** Before 12 live months they are
    the backtest's own. From 12 months `cagr_after_costs` is the mean of
    backtest and live CAGR (`effective_cagr`), and `max_drawdown` is the
    worse of the two (`effective_drawdown`). A leaderboard that shows these
    next to an entrant's raw backtest column will show different numbers
    for a live-weighted champion, and that difference is the weighting.

    `constraint_met` is `max_drawdown <= DRAWDOWN_LIMIT`, on the figure
    above, **in both views** (M3c Ruling 4). It describes the entrant, not
    the view that chose it. In the default view it is True by construction.
    In the max-return view it is the warning §5.7 asks for when it says the
    champion is *"shown with its worst drawdown ... prominently"*.

    `incumbent_retained` is True only when hysteresis **changed the
    outcome**: the incumbent is champion although another entrant ranked
    higher. An incumbent that leads outright is champion on its figures,
    and the field is False.

    `traded` is `has_traded` on the **winner's** backtest -- never the
    leader's, when hysteresis retains a different entrant. It is reported
    so a cash-sitting champion can be shown as one (R-F: "the champion
    holds cash"), never used to decide eligibility. Before 2026-12-05 this
    field did not exist and `has_traded` was a filter instead (M3c Rulings
    38/51/53); the owner reversed that (see the module docstring).
    """

    code: str
    horizon: Horizon
    cagr_after_costs: float
    max_drawdown: float
    constraint_met: bool
    incumbent_retained: bool
    traded: bool


def _live_counts(entrant: Entrant) -> BacktestResult | None:
    """The live result, if §5.7's 12-month threshold admits it to the rule."""
    if entrant.live_months >= LIVE_WEIGHTING_MONTHS:
        return entrant.live
    return None


def effective_cagr(entrant: Entrant) -> float:
    """The CAGR §5.7's rule ranks on.

    *"Once >= 12 months of live results exist, live CAGR is weighted equally
    with backtest CAGR in the rule."* So it is the mean of the two from 12
    months, and the backtest figure alone before that."""
    live = _live_counts(entrant)
    if live is None:
        return entrant.backtest.cagr_after_costs
    return (entrant.backtest.cagr_after_costs + live.cagr_after_costs) / 2


def effective_drawdown(entrant: Entrant) -> float:
    """The drawdown the default view's constraint reads.

    **Ruled: the worse of backtest and live, once live counts.** §5.7
    weights only CAGR, but a drawdown is a worst case, not an estimate, and
    averaging two worst cases understates both. A strategy that has fallen
    35 % live must not keep passing a 25 % gate on its backtest. The same
    12-month threshold is used, so live data enters the rule at one point.

    **The consequence, in so many words: a live max drawdown since launch
    never decreases.** Unlike the weighted CAGR, which can recover, one bad
    live stretch after month 12 removes the entrant from the default view
    **permanently**. Hysteresis cannot hold it, because it is no longer
    eligible. With decision 2 (no fallback), **live data alone can empty a
    slot**. For example, backtest drawdown 12 % but live 27 % at 12 months,
    as the slot's only entrant, gives `None`.

    **Cost if wrong:** if §5.7 meant the gate to read the backtest alone,
    this is stricter than the spec, and a slot can lose its default-view
    champion, or show `None`, on a live drawdown. Before 12 months a live
    drawdown past the limit does not gate at all. §5.6 shows live and
    backtested results separately, so it stays visible there."""
    live = _live_counts(entrant)
    if live is None:
        return entrant.backtest.max_drawdown
    return max(entrant.backtest.max_drawdown, live.max_drawdown)


def has_traded(entrant: Entrant) -> bool:
    """Whether the entrant's backtest book ever traded: `turnover > 0`.

    **REVERSED by the owner, 2026-12-05: this is no longer an eligibility
    filter.** `choose_champion` reports it on the winner as `Champion.traded`
    and does not read it to decide who wins. The reasoning below is kept
    because it is the cost the owner accepted, not because the function
    still enforces it -- see the module docstring and
    `2026-12-09-m3e-rulings.md` (T3-R1).

    **Not `trades > 0`.** `BacktestResult.trades` counts **closed** round
    trips, and the backtester never forces an open position shut at the
    window's end. An entrant that bought once and held throughout reports
    `trades == 0` although it traded. `dual_momentum` does exactly that
    through a long uptrend, and Ruling 32 moved it onto `run_backtest` so it
    could be champion.

    `turnover` is the traded value of every fill (buys included) over mean
    equity, annualised. So it is above zero once any order filled, and it is
    exactly `0.0` for a book with no fill. Any positive figure counts, however
    small: one buy held for twenty years annualises to about 0.05, and that
    is a book that traded.

    **This is not the benchmark's guard.** `nifty50_bh` also reports
    `turnover == 0.0`, but it is excluded by code (`BENCHMARK_CODES`), so
    that it stays excluded however it is scored.

    **Why this used to disqualify an entrant, and why the owner overruled
    it.** A full out-of-sample window with zero fills is the absence of a
    test, not a result: the strategy's selection rule was never exercised
    against a price. And a champion drives the product (*"The
    Recommendations page for a horizon shows the champion's current
    picks"*), but a book that never filled has no picks to show. That
    argument is still true -- it is why M3d must show "the champion holds
    cash" rather than an empty picks list (R-F) -- but the owner decided
    §5.7's literal text wins anyway: the rule names only CAGR and
    drawdown.

    **What flipping the filter off costs, restated as it now actually
    happens.** In a bear window, an entrant that *rightly* stayed in cash
    throughout now beats an entrant that lost money. Examples are
    `clenow_momentum` with its Nifty > 200-DMA gate shut, `mom_regime` in
    Risk-off, and `dual_momentum` with every leg negative. Such an entrant
    reports a CAGR of 0.0 and a drawdown of 0.0, so it now wins the slot
    over, say, a -8 % `nifty200_mom30` -- exactly the §5.7-literal outcome
    the filter used to prevent. That is most likely in a short (6-month)
    walk-forward window. The owner chose this with that cost stated.

    **Still read from the backtest only, for `Champion.traded`'s sake.** A
    live result scored from a portfolio curve through `score_curve` has
    `turnover == 0.0` structurally, so reading it there would report every
    live entrant as untraded regardless of its backtest."""
    return entrant.backtest.turnover > 0


def _at_places(value: float) -> float:
    return round(value, _PLACES)


def within_drawdown_limit(drawdown: float) -> bool:
    """§5.7's *"max drawdown <= 25 %"*, inclusive, at `_PLACES`."""
    return _at_places(drawdown) <= DRAWDOWN_LIMIT


def _displaces(challenger: float, incumbent: float) -> bool:
    """§5.7's *"leads by >= 1 % CAGR"*: one point or more, inclusive, at
    `_PLACES`."""
    return _at_places(challenger - incumbent) >= HYSTERESIS_CAGR


def choose_champion(
    entrants: Sequence[Entrant],
    *,
    horizon: Horizon,
    max_return: bool = False,
    incumbent: str | None = None,
) -> Champion | None:
    """§5.7's champion for `horizon` under one view, or `None`.

    1. **The slot.** Only entrants whose `horizon` is `horizon` compete, and
       never one in `BENCHMARK_CODES`. **That exclusion is the only thing
       keeping the benchmark out now** (see below).
    2. **Eligibility.** In the default view the entrant's `effective_drawdown`
       must be within `DRAWDOWN_LIMIT`. The max-return view has *"no
       drawdown limit"*. **A cash-sitter is eligible** (owner, 2026-12-05,
       R-F): `has_traded` is no longer read here, only reported on the
       winner (`Champion.traded`). M3c Rulings 38/51/53 made it a filter;
       `2026-11-22-m3c-rulings.md` carries a superseded-by note at those
       rulings pointing to this module's docstring and
       `2026-12-09-m3e-rulings.md` (T3-R1).
    3. **No eligible entrant gives `None`.** In the default view that is
       the constraint speaking, and it is not followed by a fall back to the
       max-return ranking: that would present a 40 %-drawdown entrant as
       though it had passed the gate (decision 2).
    4. **The leader** is the highest `effective_cagr`, compared at
       `_PLACES`. **A tie goes to the lower `code`**, so the result does not
       depend on the order the caller listed entrants in.
    5. **Hysteresis.** `incumbent` is the code of this view's current
       champion. It defends the title only if it is in this slot and
       eligible in this view. An incumbent that has retired, belongs to
       another slot, or has failed the constraint defends nothing, and the
       leader wins outright. An eligible incumbent stays champion unless the
       leader's `effective_cagr` leads its own by `HYSTERESIS_CAGR` or more.
       That is the figure the rule ranks on, so live weighting reaches the
       defence too.

    **Hysteresis applies in both views, each with its own incumbent.**
    §5.7's clause is not scoped to a view, and `strategy_champions` is keyed
    on `(horizon, ranking)`, so each ranking has its own champion with its
    own `since`. The caller passes the incumbent of the view it asks for.
    **Cost if wrong:** if hysteresis was meant for the default view only,
    the max-return champion changes hands less often than intended, by up
    to one point of CAGR.

    Raises `ValueError` if two entrants share a `code`: the tie-break and
    the incumbent lookup both assume a code names one entrant.
    """
    codes = [entrant.code for entrant in entrants]
    duplicates = sorted({code for code in codes if codes.count(code) > 1})
    if duplicates:
        raise ValueError(f"entrant codes must be unique; repeated: {duplicates}")

    slot = [
        entrant
        for entrant in entrants
        if entrant.horizon == horizon and entrant.code not in BENCHMARK_CODES
    ]
    eligible = [
        entrant
        for entrant in slot
        if max_return or within_drawdown_limit(effective_drawdown(entrant))
    ]
    if not eligible:
        return None

    leader = min(eligible, key=lambda entrant: (-_at_places(effective_cagr(entrant)), entrant.code))
    held = next((entrant for entrant in eligible if entrant.code == incumbent), None)
    retained = (
        held is not None
        and held is not leader
        and not _displaces(effective_cagr(leader), effective_cagr(held))
    )
    winner = held if retained and held is not None else leader
    drawdown = effective_drawdown(winner)
    return Champion(
        code=winner.code,
        horizon=winner.horizon,
        cagr_after_costs=effective_cagr(winner),
        max_drawdown=drawdown,
        constraint_met=within_drawdown_limit(drawdown),
        incumbent_retained=retained,
        traded=has_traded(winner),
    )
