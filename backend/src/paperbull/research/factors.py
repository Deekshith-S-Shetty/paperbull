"""§5.7's shared scoring primitives -- one definition of each factor, not four.

Five Strategy Arena entrants (`nifty200_mom30`, `midcap150_mom50`,
`clenow_momentum`, `lowvol50`, and `dual_momentum` by extension) each read
§5.7's entrant table and compute "6-month return", "volatility" or a
"regression slope" over their own universe. If each entrant's module wrote
its own lookback arithmetic, a momentum replica whose lookback is wrong by a
week would still produce a plausible-looking CAGR -- there is no obviously
wrong number to catch it, only a wrong window nobody can see from outside.
This module exists so there is exactly one implementation of each primitive,
and every entrant that imports it is wrong in the same way at the same time
if it is wrong at all, which makes the error visible in a single place.

Every function here is pure: no database session, no I/O, no clock. Every
one returns `None` when `candles` is too short for the requested lookback,
rather than raising -- a caller ranking a universe of a few hundred
instruments should not need a `try`/`except` around a newly listed stock
with eight days of history, and `None` sorts naturally out of a ranking that
filters it.

**Decision 1 -- "6-month" and "12-month" mean session counts, not calendar
months.** This module uses **126** and **252** trading sessions, never a
`timedelta` or calendar offset. A calendar offset lands on holidays (NSE's
own, which do not fall on a fixed weekday) and makes the lookback's actual
session count depend on which weekday the rebalance lands on -- two
rebalances six calendar months apart do not span the same number of trading
sessions. `research/backtest.py` already fixes `TRADING_DAYS_PER_YEAR = 252`
as this project's convention; this module reuses the *value*, not an import
of it, to keep a pure leaf module free of `backtest.py`'s heavier
dependencies (pandas, vectorbt, SQLAlchemy types). A reader comparing this
module's output against a published index methodology that defines "6
months" as a calendar offset will see a different number here and should
not read that as a bug -- it is this documented choice.

**Decision 2 -- volatility is annualised from daily log returns, scaled by
`sqrt(252)`.** `realised_volatility` takes the standard deviation of
`ln(close[t] / close[t-1])` over the window and multiplies by
`sqrt(SESSIONS_PER_YEAR)`, the standard square-root-of-time scaling for a
process whose daily log returns are i.i.d. This is `realised_volatility`'s
whole contract, and `risk_adjusted_momentum` and the ATR-sizing entrants
that will consume it depend on that scaling being stated once, here, rather
than re-derived per caller.

**Decision 3 -- §5.7's "normalised momentum score from 6 & 12-month returns
÷ volatility" is ambiguous, and this module picks a reading.** The spec
names three ingredients and one operator but not how the two returns
combine with each other before the division. Two readings are both
defensible:

  (a) average the 6- and 12-month returns, then divide once by 12-month
      volatility: `((r6 + r12) / 2) / vol12`
  (b) divide each return by its own horizon's volatility, then average:
      `(r6 / vol6 + r12 / vol12) / 2`

**These rank differently** -- (b) lets a volatile short horizon drag down a
calmer long one independently, while (a) only ever sees one volatility
figure. `risk_adjusted_momentum` implements **(a)**: average the two
horizon returns, then divide once by the 12-month annualised volatility.
The spec does not say which was intended. A later task comparing this
replica's output against the published Nifty200 Momentum 30 methodology
needs to know this was a choice, not a derivation -- that comparison is the
test that would actually settle it, and it is out of this task's scope.

Zero volatility makes the momentum ratio undefined (division by zero), and
`risk_adjusted_momentum` returns `None` rather than `float("inf")` or
raising. A constant-price series (a newly listed, halted, or circuit-frozen
instrument) is the realistic case this guards: `inf` cannot be stored in the
JSON-backed ranking rows this score eventually lands in (the same
non-finite-statistic problem `research/backtest.py`'s `_finite` solves for
Sharpe), and a ranking function that has to special-case `inf` alongside
`None` is a second code path for the same underlying fact -- "this
instrument cannot be scored."

**The float boundary.** `research/numeric.py` is this codebase's one
`Decimal`-to-`float` crossing point, and this module does not add a second.
`total_return` and `average_true_range` are pure `Decimal` arithmetic end to
end -- a return is a ratio of two prices and an ATR is itself a price-like
quantity, so neither needs `numpy`. `realised_volatility` and
`regression_slope_r2` cross into `float` through `to_float` to use `numpy`
for the standard deviation and the regression, and convert back through
`from_float` before returning. `risk_adjusted_momentum` then combines
already-`Decimal` results from `total_return` and `realised_volatility`
with plain `Decimal` arithmetic -- it never touches `float` itself. The
scale passed to `from_float` here, `_RATIO_SCALE`, is this module's own: a
ratio or a regression score is not a quantity stored in any priced column,
so none of `numeric.py`'s `PRICE_SCALE`/`MONEY_SCALE`/`QTY_SCALE` -- each
tied to a specific `NUMERIC` column -- is the right scale for it; six
decimal places is far finer than any of this module's inputs can resolve
and exists only so ranking ties are a deliberate decision elsewhere, not an
artefact of this module's own rounding.
"""

from collections.abc import Sequence
from decimal import Decimal

import numpy as np

from paperbull.market_data.candles.queries import Candle
from paperbull.research.numeric import from_float, to_float

#: Trading sessions per year, this project's convention
#: (`research/backtest.py`'s `TRADING_DAYS_PER_YEAR`). Used both to
#: annualise volatility and a regression slope, and to mark the 12-month
#: lookback horizon.
SESSIONS_PER_YEAR = 252

#: §5.7's "6-month" horizon, in trading sessions -- see Decision 1 above.
SIX_MONTH_SESSIONS = 126

#: §5.7's "12-month" horizon, in trading sessions -- see Decision 1 above.
#: Equal to `SESSIONS_PER_YEAR` by construction (twelve months of sessions
#: *is* a year of them), kept as a separate name because the two constants
#: mean different things where they are used: one is "one year of lookback",
#: the other is "the annualisation factor for a statistic computed over any
#: window".
TWELVE_MONTH_SESSIONS = 252

#: This module's own scale for `from_float`, used for every ratio/score it
#: returns (volatility, momentum score, regression score). None of
#: `research/numeric.py`'s scales apply -- see the module docstring's "float
#: boundary" section.
_RATIO_SCALE = Decimal("0.000001")


def total_return(candles: Sequence[Candle], sessions: int) -> Decimal | None:
    """The fractional change in `close` over the last `sessions` sessions.

    `(close[-1] - close[-1 - sessions]) / close[-1 - sessions]`. Needs
    `sessions + 1` candles -- the session *count* is the number of steps
    between the start and end close, not the number of closes read, so a
    10-session return needs 11 closes. Returns `None` when `candles` is
    shorter than that, or when `sessions` is not positive, rather than
    raising.

    The arithmetic lives in `level_return`, which this delegates to with the
    closes -- see that function for why there are two names and one body.
    """
    return level_return([candle.close for candle in candles], sessions)


def level_return(levels: Sequence[Decimal], sessions: int) -> Decimal | None:
    """`total_return`'s arithmetic over a bare chronological level series.

    **This exists because an index series has no `close`.**
    `PointInTimeData.index_series` returns `SeriesPoint`s, whose level is
    `.value`, and `dual_momentum` ranks Nifty 50 against Nifty Midcap 150 by
    exactly the 12-month return `total_return` computes for a stock. Writing
    that return a second time in the entrant would be the per-entrant
    lookback arithmetic this module exists to prevent, and wrapping index
    levels in fake `Candle`s would invent an open, a high, a low and a volume
    nobody observed. So the one body lives here, over plain levels, and
    `total_return` is the candle-shaped spelling of it: both are wrong
    together or right together.

    Same contract as `total_return`: `(levels[-1] - levels[-1 - sessions]) /
    levels[-1 - sessions]`, needing `sessions + 1` levels, and `None` -- never
    a raise, never a zero -- when there are too few, when `sessions` is not
    positive, or when the starting level is zero.
    """
    if sessions < 1 or len(levels) < sessions + 1:
        return None
    start = levels[-(sessions + 1)]
    end = levels[-1]
    if start == 0:
        return None
    return (end - start) / start


def realised_volatility(candles: Sequence[Candle], sessions: int) -> Decimal | None:
    """Annualised standard deviation of daily log returns over `sessions`.

    See the module docstring's Decision 2: the standard deviation is taken
    over `ln(close[t] / close[t-1])` across the window and scaled by
    `sqrt(SESSIONS_PER_YEAR)`. Needs `sessions + 1` closes to form `sessions`
    log returns. Returns `None` when `candles` is shorter than that, when
    `sessions` is not positive, or when a close in the window is not
    positive (a log return is undefined there) -- never raises.

    Crosses into `float` through `to_float` to use `numpy` for the standard
    deviation, per the module docstring's float-boundary section, and
    returns through `from_float` at `_RATIO_SCALE`.
    """
    if sessions < 1 or len(candles) < sessions + 1:
        return None
    window = candles[-(sessions + 1) :]
    closes = [to_float(c.close) for c in window]
    if any(close <= 0 for close in closes):
        return None
    log_returns = np.diff(np.log(np.array(closes, dtype=np.float64)))
    daily_sigma = float(np.std(log_returns))
    annualised = daily_sigma * float(np.sqrt(SESSIONS_PER_YEAR))
    return from_float(annualised, _RATIO_SCALE)


def risk_adjusted_momentum(candles: Sequence[Candle]) -> Decimal | None:
    """§5.7's "normalised momentum score from 6 & 12-month returns ÷ volatility".

    Implements the module docstring's Decision 3, reading (a): average the
    `SIX_MONTH_SESSIONS` and `TWELVE_MONTH_SESSIONS` total returns, then
    divide once by the `TWELVE_MONTH_SESSIONS` annualised volatility.

        ((total_return(126) + total_return(252)) / 2) / realised_volatility(252)

    Returns `None` when either return or the volatility is `None` (too few
    candles -- needs `TWELVE_MONTH_SESSIONS + 1` candles at minimum, since
    that is what the 12-month leg requires), or when the volatility is
    exactly zero, which makes the ratio undefined -- see the module
    docstring's "zero volatility" paragraph for why that is `None` rather
    than `inf`.

    Combines three already-`Decimal` results (two from `total_return`, one
    from `realised_volatility`) with plain `Decimal` arithmetic; it does not
    itself touch `float`.
    """
    r6 = total_return(candles, SIX_MONTH_SESSIONS)
    r12 = total_return(candles, TWELVE_MONTH_SESSIONS)
    vol12 = realised_volatility(candles, TWELVE_MONTH_SESSIONS)
    if r6 is None or r12 is None or vol12 is None or vol12 == 0:
        return None
    average_return = (r6 + r12) / 2
    return average_return / vol12


def regression_slope_r2(candles: Sequence[Candle], sessions: int = 90) -> Decimal | None:
    """Clenow's "annualised `sessions`-day regression slope x R-squared".

    Fits `ln(close)` against a session index (`0, 1, ..., sessions - 1`)
    over the last `sessions` closes with `numpy.polyfit`, annualises the
    slope by `SESSIONS_PER_YEAR` (the same convention as `realised_
    volatility`'s annualisation, so the two stay comparable), and multiplies
    by R² -- the squared Pearson correlation coefficient of the fit. R² is
    what makes this `clenow_momentum`'s sizing input rather than a bare
    trend: two instruments can move the same total distance, but the one
    that got there along a straight line (R² near 1) is the one Clenow's
    method ranks higher than the one that got there by lurching (R² well
    below 1), because the straight line is more likely to continue.

    Needs `sessions` closes (not `sessions + 1` -- this is a fit over
    `sessions` points, not a return over `sessions` steps). Returns `None`
    when `candles` is shorter than that, when `sessions` is not positive, or
    when a close in the window is not positive. If every close in the
    window is identical, the fit has no variance to explain; R² is defined
    as `0.0` in that case (no linear relationship, not a division by zero)
    rather than raising or propagating `nan`.

    Crosses into `float` through `to_float` for the `numpy` regression, per
    the module docstring's float-boundary section, and returns through
    `from_float` at `_RATIO_SCALE`.
    """
    if sessions < 2 or len(candles) < sessions:
        return None
    window = candles[-sessions:]
    closes = [to_float(c.close) for c in window]
    if any(close <= 0 for close in closes):
        return None
    x = np.arange(sessions, dtype=np.float64)
    y = np.log(np.array(closes, dtype=np.float64))
    if float(np.std(y)) == 0.0:
        return from_float(0.0, _RATIO_SCALE)
    slope, _intercept = np.polyfit(x, y, 1)
    correlation = float(np.corrcoef(x, y)[0, 1])
    r_squared = correlation**2
    annualised_slope = float(slope) * SESSIONS_PER_YEAR
    return from_float(annualised_slope * r_squared, _RATIO_SCALE)


def average_true_range(candles: Sequence[Candle], sessions: int = 20) -> Decimal | None:
    """Mean true range over the last `sessions` sessions.

    True range for session `i` is `max(high[i] - low[i], abs(high[i] -
    close[i-1]), abs(low[i] - close[i-1]))` -- the high-low span widened to
    include a gap from the prior close, so a gap-open day is not
    undercounted. Needs `sessions + 1` closes to form `sessions` true
    ranges (the first true range needs a prior close). Returns `None` when
    `candles` is shorter than that or when `sessions` is not positive.

    Stays in `Decimal` throughout -- an ATR is itself a price-like
    quantity, not a ratio, so it never crosses into `float` (see the module
    docstring's float-boundary section). Unrounded: the caller decides what
    precision an ATR-based sizing figure needs.
    """
    if sessions < 1 or len(candles) < sessions + 1:
        return None
    window = candles[-(sessions + 1) :]
    true_ranges = []
    for i in range(1, len(window)):
        prev_close = window[i - 1].close
        high = window[i].high
        low = window[i].low
        true_ranges.append(max(high - low, abs(high - prev_close), abs(low - prev_close)))
    return sum(true_ranges, Decimal(0)) / Decimal(len(true_ranges))
