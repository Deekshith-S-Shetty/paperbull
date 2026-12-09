"""§5.7's champion rule, per horizon slot.

§5.7, verbatim, four clauses:

- *"Default view: champion = highest out-of-sample CAGR after costs among
  entrants with max drawdown <= 25 %."*
- *"'Max return' toggle: champion = highest CAGR after costs with no drawdown
  limit, shown with its worst drawdown and recovery time prominently."*
- *"A challenger replaces the champion only if it leads by >= 1 % CAGR over
  the full out-of-sample window (hysteresis to avoid flip-flopping)."*
- *"Once >= 12 months of live results exist, live CAGR is weighted equally
  with backtest CAGR in the rule."*

**The three thresholds are restated as literals here, never imported**
(catalogue B): 0.25, 0.01 and 12. A test that imported `DRAWDOWN_LIMIT` would
move its expectation along with a mutated constant.

Every test except the last is pure: `BacktestResult`s are built by hand. The
last runs `dual_momentum` and `nifty50_bh` through the real backtester,
because the activity criterion is a claim about what `run_backtest` reports,
and a hand-built `BacktestResult` can only restate that claim.

**M3e Task 3 (owner, 2026-12-05): `has_traded` is no longer an eligibility
filter.** M3c Ruling 51's `test_an_entrant_that_never_traded_is_not_a_champion`
is retired -- its own fixture now proves the opposite -- and replaced by
`test_a_cash_sitter_wins_on_cagr` below. `has_traded` is still computed the
same way (`turnover > 0`, read from the backtest only) and is now reported
on the winner as `Champion.traded`, which several tests below pin.
"""

from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.research.backtest import BacktestResult, run_backtest, run_simulation, score_curve
from paperbull.research.champion import Champion, Entrant, choose_champion
from paperbull.research.entrants.dual_momentum import DUAL_MOMENTUM
from paperbull.research.entrants.nifty50_bh import NIFTY50_BH
from paperbull.research.strategy import Horizon
from tests.research.test_dual_momentum import (
    DAYS,
    MIDCAP,
    NIFTY,
    RATES,
    bars,
    levels,
    make_proxies,
    seed_series,
)

POSITIONAL = Horizon.POSITIONAL
LONG_TERM = Horizon.LONG_TERM


def scored(
    cagr: float, drawdown: float, *, turnover: float = 1.0, trades: int = 4
) -> BacktestResult:
    """A `BacktestResult` carrying only what the rule reads. The default is an
    entrant that traded (`turnover > 0`, closed trades) so a fixture is
    eligible unless it says otherwise."""
    return BacktestResult(
        cagr_after_costs=cagr,
        max_drawdown=drawdown,
        sharpe=0.0,
        hit_rate=0.0,
        avg_win=0.0,
        avg_loss=0.0,
        turnover=turnover,
        cost_drag=0.01 if turnover > 0 else 0.0,
        trades=trades,
    )


def entrant(
    code: str,
    cagr: float,
    drawdown: float = 0.10,
    *,
    horizon: Horizon = POSITIONAL,
    live: tuple[float, float] | None = None,
    live_months: int = 0,
    turnover: float = 1.0,
    trades: int = 4,
) -> Entrant:
    return Entrant(
        code=code,
        horizon=horizon,
        backtest=scored(cagr, drawdown, turnover=turnover, trades=trades),
        live=None if live is None else scored(*live),
        live_months=live_months,
    )


def champion_of(
    entrants: list[Entrant],
    *,
    horizon: Horizon = POSITIONAL,
    max_return: bool = False,
    incumbent: str | None = None,
) -> Champion:
    """`choose_champion` for a slot that must have one."""
    result = choose_champion(entrants, horizon=horizon, max_return=max_return, incumbent=incumbent)
    assert result is not None
    return result


# ------------------------------------------------------- the default view --


def test_the_default_view_excludes_an_entrant_over_the_drawdown_limit() -> None:
    """The highest CAGR has a 30% drawdown and must lose to a lower-CAGR
    entrant inside the limit. Asserting the winner's code, not just that the
    high-drawdown one did not win."""
    entrants = [entrant("deep", 0.30, 0.30), entrant("safe", 0.20, 0.20)]

    assert champion_of(entrants).code == "safe"


def test_exactly_at_the_drawdown_limit_is_included() -> None:
    """'<= 25 %' is inclusive. A fixture at exactly 0.25 pins the boundary;
    an off-by-one here silently drops a qualifying entrant."""
    entrants = [entrant("edge", 0.30, 0.25), entrant("safe", 0.20, 0.10)]

    assert champion_of(entrants).code == "edge"


def test_an_exact_quarter_drawdown_scored_from_a_real_curve_is_included() -> None:
    """**The same boundary, reached through arithmetic rather than typed as
    a literal.** A book of ₹12,00,000.12 falling to ₹9,00,000.09 is down
    exactly 25.000%: `900000.09 / 1200000.12 = 0.75` in decimal. The real
    scorer reports it a hair over 0.25, because neither figure is exact in
    binary. A bare `max_drawdown <= 0.25` therefore excludes an entrant
    sitting exactly on §5.7's inclusive limit.

    The first assertion pins the premise. If `score_curve` ever returns a
    clean 0.25 here, this test no longer exercises the float path and says
    so, instead of passing for a different reason."""
    curve = [
        (date(2026, 1, 5), Decimal("1200000.12")),
        (date(2026, 1, 6), Decimal("900000.09")),
        (date(2026, 1, 7), Decimal("900000.09")),
    ]
    real = score_curve(curve)
    assert real.max_drawdown > 0.25  # the premise: 0.2500000000000001
    assert real.max_drawdown == pytest.approx(0.25, abs=1e-12)

    edge = Entrant(code="edge", horizon=POSITIONAL, backtest=scored(0.30, real.max_drawdown))
    entrants = [edge, entrant("safe", 0.20, 0.10)]

    chosen = champion_of(entrants)
    assert chosen.code == "edge"
    assert chosen.constraint_met is True


def test_a_drawdown_just_over_the_limit_is_excluded() -> None:
    """**The limit pinned from above** (catalogue A: the fixtures at 0.25 and
    0.26 straddled no value in between). 0.250000001 is one paisa over on a
    ₹1 crore book. It must be excluded. That pins the limit's value to within
    1e-9 of 0.25, and pins the comparison to at least 9 decimal places: any
    rounding coarse enough to call this 0.25 admits it. The max-return view
    still selects it, with `constraint_met=False`."""
    entrants = [entrant("over", 0.30, 0.250000001), entrant("safe", 0.20, 0.10)]

    assert champion_of(entrants).code == "safe"
    chosen = champion_of(entrants, max_return=True)
    assert (chosen.code, chosen.constraint_met) == ("over", False)


def test_a_drawdown_three_ten_billionths_over_is_excluded() -> None:
    """**`_PLACES` pinned from below.** 0.2500000003 is 3e-10 over the
    limit: real at 10 places, erased at 9 (it rounds to 0.250000000). So
    this fails if the comparison rounds to 9 places or fewer. Its pair,
    `test_a_cagr_gap_under_the_rounding_window_is_a_tie`, pins the other
    side. Together they pin exactly 10, which the previous fixture (1e-9
    over) cannot do alone."""
    entrants = [entrant("over", 0.30, 0.2500000003), entrant("safe", 0.20, 0.10)]

    assert champion_of(entrants).code == "safe"


def test_the_max_return_toggle_ignores_the_drawdown_limit() -> None:
    """Same fixture as the first test, max_return=True, opposite winner."""
    entrants = [entrant("deep", 0.30, 0.30), entrant("safe", 0.20, 0.20)]

    assert champion_of(entrants, max_return=True).code == "deep"


def test_constraint_met_is_false_for_a_max_return_champion_over_the_limit() -> None:
    """Decision 3. The max-return view has no limit, but constraint_met still
    reports the entrant's own drawdown against it -- so the badge can warn.
    A champion selected at 30% drawdown under max_return must come back with
    constraint_met=False, not True-because-nothing-to-fail."""
    entrants = [entrant("deep", 0.30, 0.30), entrant("safe", 0.20, 0.20)]

    chosen = champion_of(entrants, max_return=True)

    assert (chosen.code, chosen.max_drawdown, chosen.constraint_met) == ("deep", 0.30, False)


def test_constraint_met_is_true_for_a_default_view_champion() -> None:
    """The pair to the test above: in the default view a selected champion is
    inside the limit by construction, so this would pass even if the field
    were hardcoded True. It is here only so the two together pin the field --
    alone, neither does."""
    entrants = [entrant("deep", 0.30, 0.30), entrant("safe", 0.20, 0.20)]

    chosen = champion_of(entrants)

    assert (chosen.code, chosen.constraint_met) == ("safe", True)


def test_no_entrant_inside_the_constraint_returns_none_not_a_fallback() -> None:
    """Every entrant over 25%: None, never a silent slide into the
    max-return ranking."""
    entrants = [entrant("deep", 0.30, 0.30), entrant("deeper", 0.40, 0.26)]

    assert choose_champion(entrants, horizon=POSITIONAL) is None
    # The same slot does have a max-return champion, so None above is the
    # constraint speaking, not an empty slot.
    assert champion_of(entrants, max_return=True).code == "deeper"


def test_an_empty_slot_has_no_champion_in_either_view() -> None:
    assert choose_champion([], horizon=POSITIONAL) is None
    assert choose_champion([], horizon=POSITIONAL, max_return=True) is None


def test_entrants_in_other_horizon_slots_are_ignored() -> None:
    """The rule is per horizon slot. A long-term entrant with a huge CAGR
    must not win the positional slot."""
    entrants = [
        entrant("longterm", 0.90, 0.10, horizon=LONG_TERM),
        entrant("positional", 0.20, 0.10, horizon=POSITIONAL),
    ]

    chosen = champion_of(entrants, horizon=POSITIONAL)

    assert (chosen.code, chosen.horizon) == ("positional", POSITIONAL)


# --------------------------------------------------------- the benchmark --


def test_the_benchmark_is_never_champion_whatever_its_figures() -> None:
    """§5.7's entrant table gives `nifty50_bh` the horizon "benchmark", not a
    slot. The code has it in Long-term (`nifty50_bh.py`), so it must be kept
    out **by its code**. Here it has every figure that would otherwise win:
    real turnover (as if scored through a tradeable replica), the highest
    CAGR, and a drawdown inside the limit. It loses in both views, and it
    cannot defend as an incumbent either."""
    entrants = [
        entrant("nifty50_bh", 0.30, 0.10, horizon=LONG_TERM, turnover=0.2),
        entrant("lowvol50", 0.12, 0.12, horizon=LONG_TERM),
    ]

    assert champion_of(entrants, horizon=LONG_TERM).code == "lowvol50"
    assert champion_of(entrants, horizon=LONG_TERM, max_return=True).code == "lowvol50"
    defended = champion_of(entrants, horizon=LONG_TERM, incumbent="nifty50_bh")
    assert (defended.code, defended.incumbent_retained) == ("lowvol50", False)


def test_a_slot_holding_only_the_benchmark_has_no_champion() -> None:
    entrants = [entrant("nifty50_bh", 0.30, 0.10, horizon=LONG_TERM, turnover=0.2)]

    assert choose_champion(entrants, horizon=LONG_TERM) is None
    assert choose_champion(entrants, horizon=LONG_TERM, max_return=True) is None


def test_the_benchmark_is_excluded_by_code_alone_even_with_zero_turnover() -> None:
    """**Ruling 50's `BENCHMARK_CODES` was, until M3e Task 3, shadowed by
    `has_traded` for the benchmark's real shape.** `nifty50_bh` reports
    `turnover == 0.0` through every scoring path. While `has_traded` was
    still an eligibility filter, deleting `BENCHMARK_CODES` from
    `choose_champion` would *still* have kept this exact fixture out, for
    the wrong reason -- the activity filter would have caught it -- so that
    sabotage could not have fired before this task (confirmed against the
    pre-Task-3 code: both filters removed is the only way this fixture's
    champion changes).

    Now that `has_traded` no longer filters, `BENCHMARK_CODES` is the only
    thing standing between this entrant and the title: it has the slot's
    highest CAGR, a drawdown inside the limit, and zero turnover -- and it
    still loses in both views and cannot defend as an incumbent."""
    entrants = [
        entrant("nifty50_bh", 0.30, 0.10, horizon=LONG_TERM, turnover=0.0, trades=0),
        entrant("lowvol50", 0.12, 0.12, horizon=LONG_TERM),
    ]

    assert champion_of(entrants, horizon=LONG_TERM).code == "lowvol50"
    assert champion_of(entrants, horizon=LONG_TERM, max_return=True).code == "lowvol50"
    defended = champion_of(entrants, horizon=LONG_TERM, incumbent="nifty50_bh")
    assert (defended.code, defended.incumbent_retained) == ("lowvol50", False)


# ------------------------------------------------- has the entrant traded --


def test_a_cash_sitter_wins_on_cagr() -> None:
    """**The owner's reversal (2026-12-05, R-F), and the inverse of M3c
    Ruling 51's test** (then named
    `test_an_entrant_that_never_traded_is_not_a_champion`; that name and
    its assertion are retired, not kept alongside this one). `has_traded`
    is no longer read by `choose_champion` -- only reported on the winner.
    A cash-sitter (`turnover == 0.0`, CAGR 0.0, drawdown 0.0) now beats a
    traded entrant that lost money, in both views, and `Champion.traded`
    says so rather than hiding the fact behind an exclusion."""
    entrants = [
        entrant("cash_sitter", 0.0, 0.0, turnover=0.0, trades=0),
        entrant("lost_money", -0.05, 0.10),
    ]

    chosen = champion_of(entrants)
    assert (chosen.code, chosen.traded) == ("cash_sitter", False)

    chosen_mr = champion_of(entrants, max_return=True)
    assert (chosen_mr.code, chosen_mr.traded) == ("cash_sitter", False)


def test_a_held_book_with_no_closed_trade_is_eligible() -> None:
    """**`trades` counts closed round trips only**, and the backtester never
    forces an open position shut at the window's end. An entrant that bought
    once and held throughout -- `dual_momentum` through a long uptrend
    holding one ETF -- reports `trades == 0` with real turnover. It traded,
    and Ruling 32 moved `dual_momentum` onto `run_backtest` precisely so it
    could be champion. This test predates the owner's reversal and still
    holds unchanged: a traded holder beats a traded entrant with a lower
    CAGR regardless of whether `has_traded` filters anything."""
    entrants = [
        entrant("holder", 0.25, 0.10, turnover=0.98, trades=0),
        entrant("trader", 0.12, 0.10),
    ]

    chosen = champion_of(entrants)
    assert (chosen.code, chosen.traded) == ("holder", True)


def test_any_positive_turnover_counts_as_traded() -> None:
    """Turnover is annualised, so one buy held over a long window is small:
    about 0.05 over twenty years. That book traded, and `Champion.traded`
    reports it, though -- since the owner's reversal -- nothing would have
    changed here even at `turnover=0.0`."""
    entrants = [
        entrant("holder", 0.25, 0.10, turnover=0.05, trades=0),
        entrant("trader", 0.12, 0.10),
    ]

    chosen = champion_of(entrants)
    assert (chosen.code, chosen.traded) == ("holder", True)


def test_two_cash_sitters_tie_at_zero_and_the_lower_code_wins() -> None:
    """Ruling 48's tie-break reaches untraded entrants too, now that two of
    them can both be champion-eligible at once."""
    entrants = [
        entrant("zulu_cash", 0.0, 0.0, turnover=0.0, trades=0),
        entrant("alpha_cash", 0.0, 0.0, turnover=0.0, trades=0),
    ]

    chosen = champion_of(entrants)
    assert (chosen.code, chosen.traded) == ("alpha_cash", False)


def test_a_cash_sitting_incumbent_is_retained_and_traded_reads_the_winner() -> None:
    """A cash-sitter is eligible as an incumbent too (drawdown 0.0, inside
    the limit), and hysteresis can hold it against a traded challenger that
    leads by less than a point. `Champion.traded` must then read the
    **winner** -- the retained incumbent -- not the higher-ranked leader:
    a sabotage that read the leader's `has_traded` instead would report
    `True` here."""
    entrants = [
        entrant("incumbent_cash", 0.0, 0.0, turnover=0.0, trades=0),
        entrant("leader", 0.006, 0.10),
    ]

    chosen = champion_of(entrants, incumbent="incumbent_cash")
    assert (chosen.code, chosen.incumbent_retained, chosen.traded) == (
        "incumbent_cash",
        True,
        False,
    )


def test_activity_is_read_from_the_backtest_not_from_live() -> None:
    """A live result scored from a portfolio curve through `score_curve` has
    `turnover == 0.0` structurally. That is the shape built here, at 12
    months so live counts. `Champion.traded` reads the entrant's
    **backtest** turnover, which is positive, not its live one, which is
    0.0 -- reading activity from live would report every live-weighted
    champion as untraded."""
    live_from_curve = scored(0.25, 0.10, turnover=0.0, trades=0)
    weighted = Entrant(
        code="weighted",
        horizon=POSITIONAL,
        backtest=scored(0.25, 0.10),
        live=live_from_curve,
        live_months=12,
    )
    entrants = [weighted, entrant("flat", 0.12)]

    chosen = champion_of(entrants)
    assert (chosen.code, chosen.traded) == ("weighted", True)


# ------------------------------------------------------------ hysteresis --


def test_a_challenger_leading_by_less_than_one_point_does_not_replace() -> None:
    """Incumbent at 18.0%, challenger at 18.6%: incumbent retained, and
    incumbent_retained is True so the caller can explain why."""
    entrants = [entrant("incumbent", 0.18), entrant("challenger", 0.186)]

    chosen = champion_of(entrants, incumbent="incumbent")

    assert (chosen.code, chosen.incumbent_retained) == ("incumbent", True)
    # The figure reported is the incumbent's own, not the leader's.
    assert chosen.cagr_after_costs == 0.18


def test_a_challenger_leading_by_just_under_one_point_does_not_replace() -> None:
    """**The threshold's value pinned from below.** The 0.6-point lead above
    pins only that some threshold above 0.006 exists. A lead of 0.99 points
    must also be held off, which pins the threshold to (0.0099, 0.01]."""
    assert round(0.1899 - 0.18, 10) < 0.01  # the premise
    entrants = [entrant("incumbent", 0.18), entrant("challenger", 0.1899)]

    chosen = champion_of(entrants, incumbent="incumbent")

    assert (chosen.code, chosen.incumbent_retained) == ("incumbent", True)


def test_a_challenger_leading_by_more_than_one_point_replaces() -> None:
    """Incumbent at 18.0%, challenger at 19.5%: challenger wins."""
    entrants = [entrant("incumbent", 0.18), entrant("challenger", 0.195)]

    chosen = champion_of(entrants, incumbent="incumbent")

    assert (chosen.code, chosen.incumbent_retained) == ("challenger", False)


@pytest.mark.parametrize("held,lead", [(0.17, 0.18), (0.20, 0.21), (0.23, 0.24)])
def test_a_challenger_leading_by_exactly_one_point_replaces(held: float, lead: float) -> None:
    """'>= 1 %' is inclusive, and these ordinary decimals reach it only if
    the comparison survives float subtraction. In binary `0.18 - 0.17` is
    `0.009999999999999981`, so a bare `lead - held >= 0.01` keeps the
    incumbent against a challenger exactly one point ahead.

    The first assertion pins the premise. (`0.19 - 0.18` is *not* short --
    it is `0.010000000000000009` -- which is why it is not a fixture here.)"""
    assert lead - held < 0.01  # the premise: float subtraction falls short
    entrants = [entrant("incumbent", held), entrant("challenger", lead)]

    chosen = champion_of(entrants, incumbent="incumbent")

    assert (chosen.code, chosen.incumbent_retained) == ("challenger", False)


def test_an_incumbent_that_leads_outright_is_not_retained_by_hysteresis() -> None:
    """`incumbent_retained` says hysteresis *changed* the outcome. An
    incumbent that is simply the highest is champion on its figures, and
    the field is False. With the less-than-one-point test above, this pins
    both sides, so a hardcoded True fails here and a hardcoded False there."""
    entrants = [entrant("incumbent", 0.20), entrant("challenger", 0.18)]

    chosen = champion_of(entrants, incumbent="incumbent")

    assert (chosen.code, chosen.incumbent_retained) == ("incumbent", False)


def test_hysteresis_does_not_protect_an_incumbent_that_fails_the_constraint() -> None:
    """An incumbent whose drawdown has drifted past 25% is not eligible at
    all in the default view, so hysteresis never gets to defend it. Without
    this the rule would freeze a champion that no longer qualifies."""
    entrants = [entrant("incumbent", 0.18, 0.30), entrant("challenger", 0.186, 0.10)]

    chosen = champion_of(entrants, incumbent="incumbent")

    assert (chosen.code, chosen.incumbent_retained) == ("challenger", False)


@pytest.mark.parametrize(
    "absent",
    [
        pytest.param([], id="retired"),
        pytest.param([entrant("incumbent", 0.18, horizon=LONG_TERM)], id="other-slot"),
    ],
)
def test_an_incumbent_not_in_this_slot_is_no_incumbent(absent: list[Entrant]) -> None:
    """An incumbent that is no longer an entrant, or whose code belongs to
    another horizon, defends nothing here: the leader wins outright. The
    other-slot case gives the stray code a CAGR the challenger leads by less
    than a point, so a lookup that ignored the horizon would retain it -- in
    the wrong slot."""
    entrants = [*absent, entrant("challenger", 0.186), entrant("third", 0.15)]

    chosen = champion_of(entrants, incumbent="incumbent")

    assert (chosen.code, chosen.horizon, chosen.incumbent_retained) == (
        "challenger",
        POSITIONAL,
        False,
    )


def test_hysteresis_applies_in_the_max_return_view_too() -> None:
    """§5.7's hysteresis clause is not scoped to a view, and
    `strategy_champions` keys on `(horizon, ranking)`, so each ranking has
    its own incumbent and its own defence. Both entrants here are over the
    limit, so only the max-return view has a champion at all."""
    entrants = [entrant("incumbent", 0.18, 0.40), entrant("challenger", 0.186, 0.40)]

    chosen = champion_of(entrants, max_return=True, incumbent="incumbent")

    assert (chosen.code, chosen.incumbent_retained) == ("incumbent", True)


def test_hysteresis_compares_the_live_weighted_cagr() -> None:
    """The defence uses the figure that ranks. The incumbent's backtest is
    30% but its live year is 6%, so its weighted CAGR is 18%; the challenger
    at 19.5% leads that by 1.5 points and replaces it. Compared on raw
    backtest figures, the incumbent would lead outright and stay."""
    entrants = [
        entrant("incumbent", 0.30, live=(0.06, 0.10), live_months=12),
        entrant("challenger", 0.195),
    ]

    chosen = champion_of(entrants, incumbent="incumbent")

    assert (chosen.code, chosen.incumbent_retained) == ("challenger", False)


# ----------------------------------------------------------- live weighting --


def test_live_cagr_is_weighted_equally_once_twelve_months_exist() -> None:
    """At live_months=12 the effective CAGR is the mean of backtest and live.
    Fixture: backtest 20%, live 10% -> 15%, which must lose to a flat 16%
    entrant that wins only because the weighting applied."""
    entrants = [
        entrant("weighted", 0.20, live=(0.10, 0.10), live_months=12),
        entrant("flat", 0.16),
    ]

    assert champion_of(entrants).code == "flat"


def test_live_cagr_is_ignored_before_twelve_months() -> None:
    """Same fixture at live_months=11: the 20% backtest figure stands and the
    16% entrant loses. This is the pair that pins the threshold -- the
    previous test alone would pass with the weighting always on."""
    entrants = [
        entrant("weighted", 0.20, live=(0.10, 0.10), live_months=11),
        entrant("flat", 0.16),
    ]

    assert champion_of(entrants).code == "weighted"


def test_the_weighted_cagr_is_the_mean_and_is_what_the_champion_reports() -> None:
    """**The magnitude, not only the ordering** (catalogue B). Backtest 20%,
    live 10%, weighted 15%, against a flat 12%: the mean wins, where the live
    figure alone would lose. The champion reports 0.15, the figure the rule
    ranked on, where the backtest figure alone would report 0.20. Its
    drawdown is the worse of the two views, 0.20."""
    entrants = [
        entrant("weighted", 0.20, 0.10, live=(0.10, 0.20), live_months=12),
        entrant("flat", 0.12),
    ]

    chosen = champion_of(entrants)

    assert chosen.code == "weighted"
    assert chosen.cagr_after_costs == pytest.approx(0.15, abs=1e-12)
    assert chosen.max_drawdown == 0.20


@pytest.mark.parametrize(
    "backtest_drawdown,live_drawdown",
    [pytest.param(0.20, 0.30, id="live-worse"), pytest.param(0.30, 0.20, id="backtest-worse")],
)
def test_the_drawdown_gate_reads_the_worse_view_once_live_counts(
    backtest_drawdown: float, live_drawdown: float
) -> None:
    """Once live counts, a 30% drawdown in **either** view fails the gate.
    The two parametrisations together pin "worse of", against both "backtest
    only" (fails live-worse) and "live only" (fails backtest-worse)."""
    entrants = [
        entrant(
            "weighted",
            0.30,
            backtest_drawdown,
            live=(0.30, live_drawdown),
            live_months=12,
        ),
        entrant("flat", 0.12),
    ]

    assert champion_of(entrants).code == "flat"
    weighted = champion_of(entrants, max_return=True)
    assert (weighted.code, weighted.max_drawdown, weighted.constraint_met) == (
        "weighted",
        0.30,
        False,
    )


def test_a_live_drawdown_is_ignored_before_twelve_months() -> None:
    """The pair to the test above, at 11 months: live is not yet in the rule
    at all, so its 30% drawdown does not gate and is not reported."""
    entrants = [
        entrant("weighted", 0.30, 0.20, live=(0.30, 0.30), live_months=11),
        entrant("flat", 0.12),
    ]

    chosen = champion_of(entrants)

    assert (chosen.code, chosen.max_drawdown, chosen.constraint_met) == ("weighted", 0.20, True)


@pytest.mark.parametrize("months", [1, 12])
def test_live_months_without_live_results_is_refused(months: int) -> None:
    """A count of live months with no live record is a contradiction. At 12
    it would otherwise fall back to the backtest alone, silently skipping
    §5.7's weighting; at 1 it is the same caller bug, caught earlier."""
    with pytest.raises(ValueError, match="live"):
        Entrant(code="x", horizon=POSITIONAL, backtest=scored(0.2, 0.1), live_months=months)


def test_negative_live_months_is_refused() -> None:
    with pytest.raises(ValueError, match="live_months"):
        Entrant(
            code="x",
            horizon=POSITIONAL,
            backtest=scored(0.2, 0.1),
            live=scored(0.2, 0.1),
            live_months=-1,
        )


# ------------------------------------------------------------------- ties --


@pytest.mark.parametrize("order", ["winner-second", "winner-first"])
def test_a_tie_goes_to_the_lower_code_whatever_the_input_order(order: str) -> None:
    """Equal effective CAGRs are broken by `code`, ascending, so the result
    does not depend on the order a caller happened to list entrants in
    (catalogue C). The input order is controlled directly, both ways: with
    the would-be winner second, a rule that kept the first maximum fails."""
    alpha, beta = entrant("alpha", 0.18), entrant("beta", 0.18)
    entrants = [beta, alpha] if order == "winner-second" else [alpha, beta]

    assert champion_of(entrants).code == "alpha"


def test_a_weighted_tie_is_still_a_tie() -> None:
    """`(0.20 + 0.10) / 2` is `0.15000000000000002` in binary. Against a flat
    15% it is a tie, not a lead, so the code decides, not the float noise."""
    entrants = [
        entrant("zeta", 0.20, live=(0.10, 0.10), live_months=12),
        entrant("alpha", 0.15),
    ]
    assert (0.20 + 0.10) / 2 > 0.15  # the premise

    assert champion_of(entrants).code == "alpha"


def test_a_cagr_gap_under_the_rounding_window_is_a_tie() -> None:
    """**`_PLACES` pinned from above**, and the docstring's own "cost if
    wrong" made concrete. CAGRs 4e-11 apart are equal at 10 places, so the
    lower code wins the tie. At 11 places or more the gap survives and
    `zeta` wins, so this fails."""
    entrants = [entrant("zeta", 0.18000000004), entrant("alpha", 0.18)]
    assert 0.18000000004 > 0.18  # the premise

    assert champion_of(entrants).code == "alpha"


def test_duplicate_codes_are_refused() -> None:
    """The tie-break and the incumbent lookup both assume a code names one
    entrant."""
    with pytest.raises(ValueError, match="dup"):
        choose_champion([entrant("dup", 0.2), entrant("dup", 0.1)], horizon=POSITIONAL)


# ------------------------------------------------ through the real backtester --


async def test_the_activity_criterion_holds_for_real_backtests(db_session: AsyncSession) -> None:
    """**The measurement behind the activity criterion, through
    `run_backtest`, re-pointed at the owner's reversal (M3e Task 3).**
    `dual_momentum` buys NIFTYBEES on Jan 2 and holds it to the window's
    end (the next monthly rebalance, Feb 2, is outside it), so it reports
    `trades == 0` with real turnover. `nifty50_bh` never places an order,
    so it reports `turnover == 0.0`.

    `nifty50_bh` is excluded by code whatever it reports. So its result is
    also entered under a second code, `stayed_in_cash`: it is exactly what
    `run_backtest` reports for **any** book that never filled, such as an
    entrant that sat in cash all window. That entrant's CAGR is 0.0, and
    the holder's is negative (it paid costs on a flat price). **Before
    2026-12-05 the holder won anyway**, because `has_traded` excluded the
    cash-sitter. **Since the reversal it does not, and the cash-sitter
    wins on figures alone** -- the real-backtest instance of
    `test_a_cash_sitter_wins_on_cagr` above, and the bear-window cost the
    owner accepted, measured through the real backtester rather than a
    hand-built fixture."""
    nifty = levels(272, at={i: "110" for i in range(261, 272)})  # +10% from Jan 1
    midcap = levels(272, at={i: "90" for i in range(261, 272)})  # -10%
    await seed_series(db_session, NIFTY, nifty)
    await seed_series(db_session, MIDCAP, midcap)
    ids = await make_proxies(db_session)
    window = range(261, 272)
    await bars(db_session, ids["nifty_50"], window, "250")
    await bars(db_session, ids["midcap_150"], window, "200")
    await bars(db_session, ids["gold"], window, "100")  # 11 candles: ineligible
    assert (DAYS[261], DAYS[271]) == (date(2026, 1, 1), date(2026, 1, 15))

    held = await run_simulation(
        db_session, DUAL_MOMENTUM, start=DAYS[261], end=DAYS[271], rates=RATES
    )
    benchmark = await run_backtest(
        db_session, NIFTY50_BH, start=DAYS[261], end=DAYS[271], rates=RATES
    )

    # The premises, measured.
    assert [(fill.trade_date, fill.instrument_id) for fill in held.fills] == [
        (date(2026, 1, 2), ids["nifty_50"])
    ]
    assert held.result.trades == 0
    assert held.result.turnover > 0.0
    assert (benchmark.trades, benchmark.turnover, benchmark.cagr_after_costs) == (0, 0.0, 0.0)
    assert held.result.cagr_after_costs < benchmark.cagr_after_costs

    entrants = [
        Entrant(code=NIFTY50_BH.code, horizon=NIFTY50_BH.horizon, backtest=benchmark),
        Entrant(code="stayed_in_cash", horizon=LONG_TERM, backtest=benchmark),
        Entrant(code=DUAL_MOMENTUM.code, horizon=DUAL_MOMENTUM.horizon, backtest=held.result),
    ]

    chosen = champion_of(entrants, horizon=LONG_TERM)
    assert (chosen.code, chosen.traded) == ("stayed_in_cash", False)
    chosen_mr = champion_of(entrants, horizon=LONG_TERM, max_return=True)
    assert (chosen_mr.code, chosen_mr.traded) == ("stayed_in_cash", False)
