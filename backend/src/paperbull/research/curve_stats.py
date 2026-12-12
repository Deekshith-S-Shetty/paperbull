"""R-K: curve statistics kept beside `BacktestResult`, not inside it.

`research/champion.py`'s rule reads only CAGR and max drawdown, and
`BacktestResult` (`research/backtest.py`) is §5.4's eight metrics plus
`trades`, constructed positionally across the whole test suite -- M3c
Ruling 59 wanted a tenth field there for recovery time, and M3e departs
from it (R-K, `2026-12-03-m3e-model-portfolios-leaderboard.md`): a
positional field nobody but the leaderboard reads would ripple through
every other construction site for nothing `choose_champion` ever looks at.
So recovery time, volatility and calendar-year returns live in this
sibling type, `CurveStats`, computed by `curve_statistics` from the same
`(date, Decimal)` curve shape `BacktestRun.equity_curve` and `score_curve`'s
own input already share -- an entrant's portfolio curve and an index level
series are the same argument to both functions.

**Recovery is defined for the maximum drawdown only, never every
drawdown.** It is the calendar days from the peak that preceded the single
deepest trough to the first close at or above that peak. If the peak is
never regained by the window's last point, `recovered=False` and the days
are still counted, to that last point -- R-K is explicit that an
unrecovered drawdown has a number, not a NULL. `recovery_days` is `None`
only when there is no drawdown at all to measure (a curve whose running
peak is never broken downward -- i.e. non-decreasing throughout).

**Volatility is the annualised standard deviation of daily returns**, at
`TRADING_DAYS_PER_YEAR` -- plain (not log) returns, `value[t]/value[t-1] -
1`, the same return definition `_statistics` (`research/backtest.py`) uses
for CAGR and Sharpe, not the log returns `research/factors.py`'s momentum
features use for a different job (ranking candidates, not scoring a
finished curve). Population standard deviation (`ddof=0`): with one curve
and no second sample to estimate a population from, there is nothing a
Bessel correction would be correcting for.

**Calendar returns chain from the prior year's last session's close, never
from a year's own first point and never from 1 January.** A year that
cannot chain -- the curve's first year, or a year with a gap before it, so
there is no previous year's last session inside this curve -- is flagged
`partial`: its return is measured from whatever the curve's own first
point in that year happens to be, which is not a full year's return and
must not be read as one. On the M3e ranking window (2022-01-03 ->), 2022 is
always `partial` under this rule, deliberately: the curve carries no
2021-12-31 close to chain from, so there is nothing else honest to do.

**Neither function here performs the point-in-time fencing, the cost
model, or the `Decimal`<->`float` conversion at any boundary but one.**
`to_float` (`research/numeric.py`) is used once, on the way in; nothing
here ever produces money, and the caller (`recommendations/arena/
backtests.py`) is the one place a `float` statistic crosses back into a
`Decimal` for storage, via `from_float`.

**M3e Task 8 adds `cagr`, `max_drawdown` and `sharpe` -- the three figures
this module's own opening paragraph used to say belonged to `BacktestResult`
alone, computed through `vectorbt` (`research/backtest.py`'s `_statistics`).
That is still the authoritative implementation for every stored
`strategy_backtests` row.** This module gains a second, hand-rolled
computation of the same three figures for exactly one reason: the Arena
API's container ships with no `vectorbt`, and `_statistics` imports it
unconditionally, so nothing on a request path may import `backtest.py` --
see `recommendations/arena/routes.py`'s own docstring. The live-mode
leaderboard needs these figures for curves `score_curve` can never be asked
to score at request time, and the choice was "store it, or factor it into a
module without the heavy import" (M3e Task 8's hard constraint); storing a
daily live backtest would need a new table and a worker job this task does
not add, so this module -- already the vectorbt-free, hand-rolled sibling
of `_statistics` -- is where the second implementation lives.

**Measured equivalent, not argued.** `_cagr`'s formula is the exact
telescoping identity `_statistics`'s own `annualized()` computes (both
raise the curve's total compounded return to `TRADING_DAYS_PER_YEAR /
(periods)`), `max_drawdown` is the same running-peak forward pass
`_recovery` already walks for R-K's recovery figure (merely returned
instead of discarded), and `_sharpe` is `mean(returns) / std(returns, ddof=1)
* sqrt(TRADING_DAYS_PER_YEAR)` -- `ddof=1`, matched empirically against
`vectorbt`'s own `sharpe_ratio()` (not `_volatility`'s `ddof=0`, a
*different* statistic with its own reasoning above). `test_curve_stats.py`'s
`test_cagr_max_drawdown_and_sharpe_match_score_curve_exactly` runs both
implementations on the same random curves and asserts agreement to float
precision -- that test, not this docstring, is what a change to either
formula must keep green. *Cost if wrong:* a future change to
`_statistics`'s formula (a different annualisation convention, a different
Sharpe `ddof`) that is not mirrored here would make live-mode figures
disagree with backtest-mode figures on the leaderboard, silently, unless
the equivalence test is kept and extended alongside it.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from paperbull.research.numeric import TRADING_DAYS_PER_YEAR, to_float


def _finite(value: float) -> float:
    """`0.0` for a non-finite statistic (matches `backtest.py`'s `_finite`,

    duplicated rather than imported for the same vectorbt-free reason the
    module docstring states for `_cagr`/`_sharpe`)."""
    return value if math.isfinite(value) else 0.0


@dataclass(frozen=True)
class CalendarReturn:
    """One calendar year's return. `partial=True` when there was no prior
    year's last session inside the curve to chain from -- see the module
    docstring."""

    year: int
    return_pct: float
    partial: bool


@dataclass(frozen=True)
class CurveStats:
    """R-K's three figures, computed alongside `BacktestResult` rather than
    inside it, plus (M3e Task 8, T8-R2) `cagr`, `max_drawdown` and `sharpe`
    -- a second, vectorbt-free computation of the figures `BacktestResult`
    itself carries, for the one caller (the Arena API's live mode) that
    cannot import `research.backtest` at all. Every field here is a ratio,
    the same `float` type `BacktestResult`'s own ratio fields use; the
    caller converts to `Decimal` at the storage/wire boundary exactly as it
    already does for those.
    """

    volatility: float
    recovery_days: int | None
    recovered: bool
    calendar_returns: tuple[CalendarReturn, ...]
    cagr: float
    max_drawdown: float
    sharpe: float


def curve_statistics(curve: Sequence[tuple[date, Decimal]]) -> CurveStats:
    """R-K's figures for one equity (or index) curve.

    `curve` is the shape `score_curve` and `BacktestRun.equity_curve`
    already share: one `(date, value)` per trading day, chronological,
    every value positive. Raises `ValueError` below two points or on a
    non-positive value, matching `score_curve`'s own guard -- the two
    functions are always called on the same curve in this package's own
    cycle (`recommendations/arena/backtests.py`), so neither should accept
    a curve the other would refuse.
    """
    if len(curve) < 2:
        raise ValueError(f"curve statistics need at least two points; got {len(curve)}")
    dates = [day for day, _value in curve]
    values = [to_float(value) for _day, value in curve]
    for day, value in zip(dates, values, strict=True):
        if value <= 0:
            raise ValueError(f"curve statistics need every value positive; got {value} on {day}")

    recovery_days, recovered, max_drawdown = _recovery(dates, values)
    return CurveStats(
        volatility=_volatility(values),
        recovery_days=recovery_days,
        recovered=recovered,
        calendar_returns=_calendar_returns(dates, values),
        cagr=_cagr(values),
        max_drawdown=max_drawdown,
        sharpe=_sharpe(values),
    )


def _cagr(values: Sequence[float]) -> float:
    """CAGR from the curve's total compounded return (T8-R2).

    `values[-1] / values[0]` is the exact product of every daily
    `(1 + return)` factor (telescoping), so raising it to
    `TRADING_DAYS_PER_YEAR / periods` is `_statistics`'s `annualized()` on
    the identical return series, not an approximation of it -- confirmed to
    float precision by `test_curve_stats.py`'s equivalence test.
    """
    periods = len(values) - 1
    total_return = values[-1] / values[0]
    return _finite(total_return ** (TRADING_DAYS_PER_YEAR / periods) - 1.0)


def _sharpe(values: Sequence[float]) -> float:
    """Annualised Sharpe at `ddof=1` (sample standard deviation).

    Deliberately **not** `_volatility`'s `ddof=0`: Sharpe and volatility are
    different statistics on the same return series, and `ddof=1` is the one
    that was measured to match `vectorbt`'s `sharpe_ratio()` (M3e Task 8's
    probe, and `test_curve_stats.py`'s committed equivalence test). A zero
    denominator (a curve with no variance) reads `0.0`, matching
    `backtest.py`'s own `_finite` convention for the same case.
    """
    returns = [values[i] / values[i - 1] - 1.0 for i in range(1, len(values))]
    n = len(returns)
    mean = sum(returns) / n
    if n < 2:
        return 0.0
    variance = sum((r - mean) ** 2 for r in returns) / (n - 1)
    std = variance**0.5
    if std == 0.0:
        return 0.0
    return _finite((mean / std) * (TRADING_DAYS_PER_YEAR**0.5))


def _volatility(values: Sequence[float]) -> float:
    """Annualised population standard deviation of daily simple returns."""
    returns = [values[i] / values[i - 1] - 1.0 for i in range(1, len(values))]
    mean = sum(returns) / len(returns)
    variance = sum((r - mean) ** 2 for r in returns) / len(returns)
    return float(variance**0.5) * float(TRADING_DAYS_PER_YEAR**0.5)


def _recovery(dates: Sequence[date], values: Sequence[float]) -> tuple[int | None, bool, float]:
    """The maximum drawdown's recovery, in calendar days from its peak, and

    (T8-R2) the maximum drawdown itself -- the same running-peak magnitude
    `_statistics`'s `vbt.drawdown().min()` computes from the level curve,
    now returned instead of discarded, so a second forward pass is not
    needed to get it independently.

    A single forward pass tracks the running peak (value and index) and,
    at each point, the drawdown from that peak. Whichever point reaches the
    largest drawdown is the maximum trough, and the peak recorded at that
    same point is "the peak before its trough" (R-K) -- the running peak as
    it stood exactly when the deepest decline was measured, which is the
    standard definition and the one a reader can audit from the curve
    itself.
    """
    peak_value = values[0]
    peak_idx = 0
    max_drawdown = 0.0
    trough_idx = 0
    drawdown_peak_idx = 0
    for i, value in enumerate(values):
        if value > peak_value:
            peak_value = value
            peak_idx = i
        drawdown = (peak_value - value) / peak_value
        if drawdown > max_drawdown:
            max_drawdown = drawdown
            trough_idx = i
            drawdown_peak_idx = peak_idx

    if max_drawdown <= 0.0:
        return None, True, 0.0  # no drawdown in this window at all (F4)

    peak_at_max = values[drawdown_peak_idx]
    for i in range(trough_idx + 1, len(values)):
        if values[i] >= peak_at_max:
            return (dates[i] - dates[drawdown_peak_idx]).days, True, max_drawdown
    return (dates[-1] - dates[drawdown_peak_idx]).days, False, max_drawdown


def _calendar_returns(dates: Sequence[date], values: Sequence[float]) -> tuple[CalendarReturn, ...]:
    """Per-calendar-year returns, chained from the prior year's last
    session -- see the module docstring.

    **The final year is also flagged `partial` whenever the curve's own
    last point is not 31 December of that year** (fix round F2). A year
    other than the last one is never partial on this account: the curve
    keeps going past it by construction, so its own last point already is
    that year's final close. But the curve's overall last point can land
    anywhere in its year -- most often it is simply "today", mid-year --
    and reading that year's return as a full year's (as the chaining rule
    alone would, since there is nothing to stop a mid-year point also
    being the year's *latest* close) overstates annualisation at every
    cycle that is not itself run on 31 December or 1 January. This has no
    calendar to consult (`curve_statistics` takes no DB session), so it is
    a literal date comparison, not a trading-calendar one: if 31 December
    is itself a holiday, the true last session is a day or two earlier and
    this flags one extra, genuinely-complete year as `partial` -- the
    conservative direction, and never the reverse (a partial year is never
    read as a full one).
    """
    by_year: dict[int, list[float]] = {}
    for day, value in zip(dates, values, strict=True):
        by_year.setdefault(day.year, []).append(value)

    final_year = dates[-1].year
    final_date = dates[-1]
    results: list[CalendarReturn] = []
    prev_year: int | None = None
    prev_last_value: float | None = None
    for year in sorted(by_year):
        year_values = by_year[year]
        last_value = year_values[-1]
        if prev_year == year - 1 and prev_last_value is not None:
            start_value = prev_last_value
            partial = False
        else:
            start_value = year_values[0]
            partial = True
        if year == final_year and final_date != date(year, 12, 31):
            partial = True
        results.append(
            CalendarReturn(year=year, return_pct=(last_value / start_value) - 1.0, partial=partial)
        )
        prev_year, prev_last_value = year, last_value
    return tuple(results)
