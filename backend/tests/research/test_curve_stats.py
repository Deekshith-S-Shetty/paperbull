"""R-K's curve statistics: recovery time, volatility, calendar returns.

Every expected figure below is computed by hand from the fixture's own
levels, never read back from `curve_stats.py` -- the project's own rule
(`test-discipline.md`), and the reason M3a/M3c's twenty silent misses
happened: a test that asks the code under test what the answer should be
witnesses nothing.
"""

from datetime import date, timedelta
from decimal import Decimal

import pytest

from paperbull.research.curve_stats import CurveStats, curve_statistics

D = date


def curve(*pairs: tuple[date, str]) -> list[tuple[date, Decimal]]:
    return [(d, Decimal(v)) for d, v in pairs]


# --------------------------------------------------------------- recovery --


def test_a_v_shaped_drawdown_recovers_in_the_calendar_days_between_the_two_peaks() -> None:
    """100 -> 80 -> 100, one calendar day apart each: recovers in exactly the
    2 calendar days between the first 100 and the second one (R-K: "calendar
    days from the peak before its trough to the first close at or above that
    peak")."""
    c = curve(
        (D(2024, 1, 1), "100"),
        (D(2024, 1, 2), "80"),
        (D(2024, 1, 3), "100"),
    )
    stats = curve_statistics(c)
    assert stats.recovery_days == 2
    assert stats.recovered is True


def test_a_drawdown_never_regained_counts_days_to_the_windows_end() -> None:
    """100 -> 80, with no recovery inside the window: `recovered=False`, and
    the days still count, to the window's last point (R-K; corrects the
    column comment F4 flags -- NULL is not "never recovered")."""
    c = curve(
        (D(2024, 1, 1), "100"),
        (D(2024, 1, 2), "90"),
        (D(2024, 1, 11), "80"),  # 10 calendar days after the peak
    )
    stats = curve_statistics(c)
    assert stats.recovered is False
    assert stats.recovery_days == 10


def test_a_flat_curve_has_no_drawdown_to_measure_and_recovery_days_is_none() -> None:
    """A monotonically non-decreasing curve has no drawdown at all --
    `recovery_days` is `None` only in this case (F4), never a stand-in for
    "never recovered"."""
    c = curve(
        (D(2024, 1, 1), "100"),
        (D(2024, 1, 2), "100"),
        (D(2024, 1, 3), "110"),
    )
    stats = curve_statistics(c)
    assert stats.recovery_days is None
    assert stats.recovered is True


def test_with_two_drawdowns_recovery_follows_the_deeper_one() -> None:
    """Peak 100 -> trough 90 (10% drawdown, recovered same day the curve
    tops 100 again) is the *shallower* of two drawdowns; peak 110 -> trough
    95 (13.636% drawdown) is deeper and never recovers inside the window.
    Recovery must read the second, not the first (and not merely the most
    recent -- the two happen to coincide here on purpose, see the sibling
    test below for that distinction)."""
    c = curve(
        (D(2024, 1, 1), "100"),
        (D(2024, 1, 2), "90"),
        (D(2024, 1, 3), "110"),
        (D(2024, 1, 4), "95"),
        (D(2024, 1, 5), "100"),
    )
    stats = curve_statistics(c)
    # peak 110 (01-03) -> trough 95 (01-04): never regains 110 by 01-05.
    assert stats.recovered is False
    assert stats.recovery_days == 2  # 01-03 -> 01-05


def test_recovery_follows_the_deepest_drawdown_even_when_it_is_not_the_last() -> None:
    """The deepest drawdown (peak 100 -> trough 50, 50%) occurs before a
    shallower, later one (peak 90 -> trough 85, ~5.6%) that recovers first.
    Recovery must still be read off the deep one, not the most recent."""
    c = curve(
        (D(2024, 1, 1), "100"),
        (D(2024, 1, 2), "50"),  # deep trough, peak is 01-01's 100
        (D(2024, 1, 3), "90"),
        (D(2024, 1, 4), "85"),  # shallow trough off the 01-03 peak
        (D(2024, 1, 5), "90"),  # shallow one recovers to its own peak (90)
        (D(2024, 1, 20), "100"),  # the deep one finally regains 100
    )
    stats = curve_statistics(c)
    assert stats.recovered is True
    assert stats.recovery_days == 19  # 01-01 -> 01-20


def test_two_drawdowns_off_two_different_peaks_recovery_reads_the_deeper_not_the_latest() -> None:
    """Peak 100 (01-01) -> trough 40 (01-02), a 60% drawdown -- the window's
    deepest. A new peak 200 (01-03) then dips to 190 (01-04..05), a shallow
    5% drawdown that happens *last*. A reader of "the latest drawdown"
    instead of "the deepest" would anchor recovery at the 200 peak (01-03)
    and find no recovery by the window's end (190 never regains 200):
    `recovered=False`. The deepest drawdown's own target (100) is regained
    immediately when the curve reaches 200 on 01-03 -- 2 calendar days after
    its 01-01 peak -- so the correct reading is `recovered=True`,
    `recovery_days=2`. The two readings disagree on `recovered` itself, not
    just on the day count, which is what makes this fixture discriminate
    (the plan's own sabotage, "recovery from the latest drawdown", passed
    every earlier two-drawdown fixture in this file because each one's two
    troughs shared a single peak -- see the Task 5 report)."""
    c = curve(
        (D(2024, 1, 1), "100"),
        (D(2024, 1, 2), "40"),
        (D(2024, 1, 3), "200"),
        (D(2024, 1, 4), "190"),
        (D(2024, 1, 5), "190"),
    )
    stats = curve_statistics(c)
    assert stats.recovered is True
    assert stats.recovery_days == 2  # 01-01 -> 01-03


# ------------------------------------------------------------- volatility --


def test_a_constant_daily_return_has_zero_volatility() -> None:
    """Every day up exactly 10%: the return series has zero variance, so
    volatility is exactly 0.0 regardless of the annualisation factor."""
    c = curve(
        (D(2024, 1, 1), "100"),
        (D(2024, 1, 2), "110"),
        (D(2024, 1, 3), "121"),
    )
    stats = curve_statistics(c)
    assert stats.volatility == pytest.approx(0.0, abs=1e-9)


def test_volatility_is_the_annualised_population_stdev_of_two_returns() -> None:
    """100 -> 110 -> 99: returns are +10% and -10%, mean 0, population
    variance (0.01 + 0.01) / 2 = 0.01, daily sigma 0.1, annualised by
    sqrt(252) -- every figure here is arithmetic on the fixture, not a
    read-back from the module under test."""
    c = curve(
        (D(2024, 1, 1), "100"),
        (D(2024, 1, 2), "110"),
        (D(2024, 1, 3), "99"),
    )
    stats = curve_statistics(c)
    expected = 0.1 * (252**0.5)
    assert stats.volatility == pytest.approx(expected, rel=1e-9)


# --------------------------------------------------------- calendar returns --


def test_the_first_year_in_a_curve_is_always_flagged_partial() -> None:
    """A window starting mid-year (or even on 1 January) carries no prior
    year's close to chain from, so its first calendar year is always
    `partial` -- a 50% return over three sessions is not a year's return,
    and the flag says so."""
    c = curve(
        (D(2024, 3, 1), "100"),
        (D(2024, 6, 1), "150"),
    )
    stats = curve_statistics(c)
    assert len(stats.calendar_returns) == 1
    only = stats.calendar_returns[0]
    assert only.year == 2024
    assert only.partial is True
    assert only.return_pct == pytest.approx(0.5, rel=1e-9)


def test_a_later_year_chains_from_the_prior_years_last_session_not_its_own_first() -> None:
    """2024 ends at 120 (its last session); 2025 opens at 150 but its return
    is measured from 2024's *close* (120), not from its own first point
    (150) -- chaining means 2025 isn't flagged partial, and the return is
    (200/120) - 1, not (200/150) - 1."""
    c = curve(
        (D(2024, 1, 1), "100"),
        (D(2024, 12, 31), "120"),
        (D(2025, 1, 2), "150"),
        (D(2025, 12, 31), "200"),
    )
    stats = curve_statistics(c)
    assert [r.year for r in stats.calendar_returns] == [2024, 2025]
    year_2024, year_2025 = stats.calendar_returns
    assert year_2024.partial is True  # the curve's first year
    assert year_2024.return_pct == pytest.approx(0.2, rel=1e-9)  # 120/100 - 1
    assert year_2025.partial is False
    assert year_2025.return_pct == pytest.approx((200 / 120) - 1, rel=1e-9)


def test_the_final_year_is_flagged_partial_when_the_curve_ends_mid_year() -> None:
    """Fix round F2. 2023 is a full year (chained from nothing -- it is
    the curve's own first year, always partial on that account); 2024
    chains correctly from 2023's last close (110), so the *chaining* rule
    alone would call it a full year -- but the curve stops on 06-16, not
    12-31, so 2024 must still be flagged `partial`. The return itself is
    unaffected: it is still measured from 2023's close, not from 2024's
    own first point."""
    c = curve(
        (D(2023, 1, 2), "100"),
        (D(2023, 12, 29), "110"),
        (D(2024, 1, 2), "112"),
        (D(2024, 6, 16), "120"),
    )
    stats = curve_statistics(c)
    assert [r.year for r in stats.calendar_returns] == [2023, 2024]
    year_2023, year_2024 = stats.calendar_returns
    assert year_2023.partial is True  # the curve's first year
    assert year_2024.partial is True  # chains correctly, but the year isn't over
    assert year_2024.return_pct == pytest.approx((120 / 110) - 1, rel=1e-9)


def test_the_final_year_is_not_flagged_partial_when_the_curve_ends_on_31_december() -> None:
    """A second year that both chains correctly *and* ends on 31 December
    stays `partial=False` -- the F2 fix only adds a flag for a mid-year
    ending, it never removes the one the chaining rule already clears.
    (The curve's own *first* year, 2023, is partial regardless, as
    always.)"""
    c = curve(
        (D(2023, 1, 2), "100"),
        (D(2023, 12, 29), "110"),
        (D(2024, 1, 2), "112"),
        (D(2024, 12, 31), "150"),
    )
    stats = curve_statistics(c)
    year_2023, year_2024 = stats.calendar_returns
    assert year_2023.partial is True
    assert year_2024.partial is False


def test_a_gap_year_with_no_data_before_it_is_also_flagged_partial() -> None:
    """2024 has no points at all (the curve skips straight from 2023 to
    2025 would be the pathological case); here the curve starts in 2025
    directly after a `2023` single point with a gap -- there is no *2024*
    close to chain 2025 from, so 2025 is partial even though 2023 exists."""
    c = curve(
        (D(2023, 12, 29), "100"),
        (D(2025, 1, 2), "150"),
        (D(2025, 12, 31), "200"),
    )
    stats = curve_statistics(c)
    years = {r.year: r for r in stats.calendar_returns}
    assert years[2025].partial is True
    assert years[2025].return_pct == pytest.approx((200 / 150) - 1, rel=1e-9)


# ------------------------------------------------------------------- guards --


def test_curve_statistics_refuses_a_single_point_curve() -> None:
    with pytest.raises(ValueError, match="at least two points"):
        curve_statistics(curve((D(2024, 1, 1), "100")))


def test_curve_statistics_refuses_a_non_positive_value() -> None:
    with pytest.raises(ValueError, match="positive"):
        curve_statistics(curve((D(2024, 1, 1), "100"), (D(2024, 1, 2), "0")))


def test_curve_stats_is_a_frozen_dataclass_with_the_four_named_fields() -> None:
    stats = curve_statistics(curve((D(2024, 1, 1), "100"), (D(2024, 1, 2), "110")))
    assert isinstance(stats, CurveStats)
    with pytest.raises(AttributeError):
        stats.volatility = 0.5  # type: ignore[misc]


# ------------------------------------------------------- cagr / drawdown / sharpe (T8-R2) --
#
# `TRADING_DAYS_PER_YEAR` is restated as the literal `252` throughout this
# section, never imported from the module under test: test-discipline.md's
# catalogue B ("an assertion that imports the constant under test") is
# exactly the shape a `252 -> 365` mutation would hide behind otherwise.


def test_cagr_is_the_annualised_total_return_hand_computed() -> None:
    """253 points span exactly 252 return periods, so the exponent is 1:

    CAGR is the bare total return, 200/100 - 1 = 1.0 (100%). The 251
    interior points are irrelevant to CAGR by construction (it reads only
    the first and last value and the period count) and are set to a value
    with no drawdown, so this fixture also pins `max_drawdown == 0.0`,
    `recovered is True` and `recovery_days is None` for free.
    """
    start = D(2024, 1, 1)
    pairs: list[tuple[date, str]] = [(start, "100")]
    for i in range(1, 252):
        pairs.append((start + timedelta(days=i), "150"))
    pairs.append((start + timedelta(days=252), "200"))
    stats = curve_statistics(curve(*pairs))
    assert len(pairs) == 253
    assert stats.cagr == pytest.approx(1.0, rel=1e-12)
    assert stats.max_drawdown == 0.0
    assert stats.recovered is True
    assert stats.recovery_days is None


def test_cagr_on_a_losing_curve_is_negative_hand_computed() -> None:
    """253 points, 100 -> 50: CAGR is 50/100 - 1 = -0.5 (the exponent is 1
    again, same reasoning as above)."""
    start = D(2024, 1, 1)
    pairs = [(start + timedelta(days=i), "75") for i in range(253)]
    pairs[0] = (start, "100")
    pairs[-1] = (start + timedelta(days=252), "50")
    stats = curve_statistics(curve(*pairs))
    assert stats.cagr == pytest.approx(-0.5, rel=1e-12)


def test_max_drawdown_is_the_running_peak_magnitude_hand_computed() -> None:
    """100 -> 80 -> 100: the running peak is 100 throughout, so the drawdown
    at the trough is (100-80)/100 = 0.2 exactly -- the same fixture
    `test_a_v_shaped_drawdown_recovers_in_the_calendar_days_between_the_two_peaks`
    uses for recovery, now also checked for its magnitude."""
    c = curve(
        (D(2024, 1, 1), "100"),
        (D(2024, 1, 2), "80"),
        (D(2024, 1, 3), "100"),
    )
    stats = curve_statistics(c)
    assert stats.max_drawdown == pytest.approx(0.2, rel=1e-12)


def test_max_drawdown_is_from_the_running_peak_not_the_starting_value() -> None:
    """100 -> 200 -> 150: the peak is 200 (a mid-series high), so the
    drawdown is (200-150)/200 = 0.25, not (200-150)/100 and not 0 (the
    curve is above its *starting* value throughout)."""
    c = curve(
        (D(2024, 1, 1), "100"),
        (D(2024, 1, 2), "200"),
        (D(2024, 1, 3), "150"),
    )
    stats = curve_statistics(c)
    assert stats.max_drawdown == pytest.approx(0.25, rel=1e-12)


def test_sharpe_is_zero_on_a_flat_curve_hand_computed() -> None:
    """Every return is 0.0, so the variance is 0.0 and `_sharpe` reads the
    explicit zero-denominator branch, matching `backtest.py`'s `_finite`
    convention for the same case (never `nan`/`inf`)."""
    c = curve(*[(D(2024, 1, 1) + timedelta(days=i), "100") for i in range(5)])
    stats = curve_statistics(c)
    assert stats.sharpe == 0.0


def test_sharpe_matches_a_hand_rolled_ddof1_formula() -> None:
    """100 -> 120 -> 100: returns are 0.2 and 100/120 - 1 = -1/6 exactly.

    The expected Sharpe is computed here by an independent formula (sample
    stdev, `ddof=1`, annualised by `sqrt(252)`), restating the arithmetic
    rather than calling anything in `curve_stats.py` -- the point of this
    test is that `_sharpe`'s own formula agrees with this one, not that it
    agrees with itself.
    """
    returns = [0.2, 100 / 120 - 1]
    mean = sum(returns) / 2
    variance = sum((r - mean) ** 2 for r in returns) / (2 - 1)
    expected = (mean / variance**0.5) * (252**0.5)
    c = curve((D(2024, 1, 1), "100"), (D(2024, 1, 2), "120"), (D(2024, 1, 3), "100"))
    stats = curve_statistics(c)
    assert stats.sharpe == pytest.approx(expected, rel=1e-12)


def test_cagr_max_drawdown_and_sharpe_match_score_curve_exactly() -> None:
    """The equivalence property T8-R2's ruling and `curve_stats.py`'s own

    docstring both name: this hand-rolled, vectorbt-free computation and
    `research.backtest.score_curve`'s `vectorbt`-backed one must agree on
    the same curves to float precision. This is deliberately *not* "reading
    back the code under test" (test-discipline.md's own anti-pattern): the
    reference value comes from a wholly independent implementation
    (`vectorbt`, imported only here, never by `curve_stats.py`), not from
    `curve_statistics` asking itself what the answer should be. If this
    test ever goes red, the two implementations have diverged and the
    Arena API's live-mode figures no longer match its backtest-mode ones.
    """
    import random

    from paperbull.research.backtest import score_curve

    random.seed(20261212)
    for trial in range(8):
        n = random.choice([10, 60, 130, 253, 400])
        values = [1_000_000.0]
        for _ in range(n - 1):
            values.append(values[-1] * (1 + random.uniform(-0.04, 0.045)))
        start = D(2022, 1, 3)
        c = curve(*[(start + timedelta(days=i), str(v)) for i, v in enumerate(values)])
        stats = curve_statistics(c)
        result = score_curve(c)
        assert stats.cagr == pytest.approx(result.cagr_after_costs, rel=1e-9, abs=1e-12), trial
        assert stats.max_drawdown == pytest.approx(result.max_drawdown, rel=1e-9, abs=1e-12), trial
        assert stats.sharpe == pytest.approx(result.sharpe, rel=1e-9, abs=1e-12), trial
