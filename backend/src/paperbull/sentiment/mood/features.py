"""Spine and feature assembly for the 17 components (Ruling R-G).

**The spine** is the trade dates of `index:nifty_50` -- every feature is a
value per spine session, or missing. It is *not* a calendar: a "5 sessions
back" lookup is `sessions[i - 5]`, an index into this list, never
`t - timedelta(days=5)`. The two agree only when there is no holiday or
weekend gap in the window, which is why `vix_5d`'s gap test exists (a
calendar-day reading gives a different answer whenever a gap falls inside
the 5-session span).

**Missing is missing, never zero.** `fii_5d`/`dii_5d` need all five session
values present; one missing day inside the window makes the whole sum
`None`. There is no partial sum.

**The global alignment rule (Ruling R-G, "The global timing rule") is
applied here by calling `market_data.global_history.bar_closed_before`
directly** -- this module does not re-derive "bar's exchange-local date
< t" for the three US-hours tickers, even though that is what the rule
*reduces to* for them. `bar_closed_before` already encodes that reduction
(via `GLOBAL_BAR_CLOSE`'s close-hour table) for every ticker uniformly,
including `INR=X`/`BZ=F`'s conservative weekend-rolls-forward case, which
cannot be reduced to a bare date comparison (pre-flight 3, Ruling T2-R1). A
single call site means a Task 2 regression here is caught by Task 4's own
tests too, rather than silently reproduced.

For session t, the cutoff instant is 09:15 IST on t (R-G: "A global bar is
usable for IST session t only if it closed before 09:15 IST on t"). Walking
the cutoff forward as t advances and the bar dates forward in lock-step
(both monotonic) is what keeps `_latest_usable_bar_index` at O(sessions +
bars) instead of O(sessions * bars).
"""

from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime, time
from decimal import Decimal

from paperbull.market_data.global_history import bar_closed_before
from paperbull.market_data.series import keys
from paperbull.market_data.series.models import MarketSeriesPoint
from paperbull.platform.clock import IST

#: `market_series` key -> the yfinance ticker `bar_closed_before` expects.
#: The inverse of `keys.GLOBAL_TICKERS`, so the ticker string is spelled
#: once (there, by Task 2) rather than duplicated here where it could drift.
_GLOBAL_TICKER_BY_KEY: dict[str, str] = {v: k for k, v in keys.GLOBAL_TICKERS.items()}

_BarBuilder = Callable[[Sequence[MarketSeriesPoint], Sequence["int | None"]], list[Decimal | None]]

_CUTOFF_HOUR = 9
_CUTOFF_MINUTE = 15
_FII_DII_WINDOW = 5
_VIX_LAG = 5
_GLOBAL_5D_LAG = 5
_DMA_200_WINDOW = 200


def spine(series: Mapping[str, Sequence[MarketSeriesPoint]]) -> list[date]:
    """The trade dates of `index:nifty_50`, in whatever order its rows arrive.

    `load_series` returns rows ordered by `trade_date`, so this is ordered
    too when fed real `load_series` output; this function itself imposes no
    ordering (pure, no session, no clock).
    """
    return [p.trade_date for p in series.get(keys.NIFTY_50, ())]


def _by_date(series: Mapping[str, Sequence[MarketSeriesPoint]], key: str) -> dict[date, Decimal]:
    return {p.trade_date: p.value for p in series.get(key, ())}


def _ln_ratio(numerator: Decimal, denominator: Decimal) -> Decimal | None:
    if numerator <= 0 or denominator <= 0:
        return None
    return (numerator / denominator).ln()


def _latest_usable_bar_index(
    rows: Sequence[MarketSeriesPoint], ticker: str, sessions: Sequence[date]
) -> list[int | None]:
    """For each session t, the index into `rows` of the latest bar whose

    close instant is before 09:15 IST on t -- or `None` if no bar has
    closed by then. `rows` must be ordered by `trade_date` ascending (as
    `load_series` returns them); `sessions` must be ordered ascending too.
    Both the cutoff instant and each bar's close instant are monotone
    non-decreasing as their respective index advances, so a single forward
    pointer `j` never needs to re-examine a bar once it has been accepted.
    """
    result: list[int | None] = []
    j = 0
    best: int | None = None
    n_rows = len(rows)
    for t in sessions:
        cutoff = datetime.combine(t, time(_CUTOFF_HOUR, _CUTOFF_MINUTE, tzinfo=IST))
        while j < n_rows and bar_closed_before(ticker, rows[j].trade_date, cutoff):
            best = j
            j += 1
        result.append(best)
    return result


def _window_values(
    by_date: Mapping[date, Decimal], window_dates: Sequence[date]
) -> list[Decimal] | None:
    """`by_date[d]` for every `d` in `window_dates`, or `None` the moment one

    is missing -- never a shorter list. This is what makes a missing day
    "missing", not a four-day sum silently standing in for five.
    """
    out: list[Decimal] = []
    for d in window_dates:
        value = by_date.get(d)
        if value is None:
            return None
        out.append(value)
    return out


def _one_bar_change(
    rows: Sequence[MarketSeriesPoint], best: Sequence[int | None]
) -> list[Decimal | None]:
    """`ln(close_b / close_{b-1})`, where `b` is the usable-bar index at each

    session and `b - 1` is the row immediately before it *in the series* --
    not the bar 1 session back on the spine (R-G: "the bar before it in
    that series").
    """
    out: list[Decimal | None] = [None] * len(best)
    for i, b in enumerate(best):
        if b is not None and b >= 1:
            out[i] = _ln_ratio(rows[b].value, rows[b - 1].value)
    return out


def _five_session_ln_change(
    rows: Sequence[MarketSeriesPoint], best: Sequence[int | None]
) -> list[Decimal | None]:
    out: list[Decimal | None] = [None] * len(best)
    for i in range(_GLOBAL_5D_LAG, len(best)):
        bi, bj = best[i], best[i - _GLOBAL_5D_LAG]
        if bi is not None and bj is not None:
            out[i] = _ln_ratio(rows[bi].value, rows[bj].value)
    return out


def _five_session_diff(
    rows: Sequence[MarketSeriesPoint], best: Sequence[int | None]
) -> list[Decimal | None]:
    out: list[Decimal | None] = [None] * len(best)
    for i in range(_GLOBAL_5D_LAG, len(best)):
        bi, bj = best[i], best[i - _GLOBAL_5D_LAG]
        if bi is not None and bj is not None:
            out[i] = rows[bi].value - rows[bj].value
    return out


#: (component key, `market_series` key, builder) for the five globally
#: aligned components. The ticker each one needs comes from
#: `_GLOBAL_TICKER_BY_KEY`, not spelled again here.
_GLOBAL_COMPONENTS: tuple[tuple[str, str, _BarBuilder], ...] = (
    ("sp500_1d", keys.SP500, _one_bar_change),
    ("nasdaq_1d", keys.NASDAQ, _one_bar_change),
    ("usdinr_5d", keys.USDINR, _five_session_ln_change),
    ("brent_5d", keys.BRENT, _five_session_ln_change),
    ("ust10y_5d", keys.UST10Y, _five_session_diff),
)


def assemble(
    series: Mapping[str, Sequence[MarketSeriesPoint]], sessions: Sequence[date]
) -> dict[str, list[Decimal | None]]:
    """One aligned list per component key, `None` where missing. Pure: no

    session, no clock. `sessions` is normally `spine(series)`, but this
    function does not call it itself, so a caller can hand in a truncated
    prefix for a point-in-time check without touching `series`.
    """
    n = len(sessions)
    vix = _by_date(series, keys.INDIA_VIX)
    fii = _by_date(series, keys.FII_NET)
    dii = _by_date(series, keys.DII_NET)
    ad_fraction = _by_date(series, keys.BREADTH_ADV_FRAC)
    above_50 = _by_date(series, keys.BREADTH_ABOVE_50)
    above_200 = _by_date(series, keys.BREADTH_ABOVE_200)
    nh_nl = _by_date(series, keys.BREADTH_NH_NL)
    pcr = _by_date(series, keys.PCR_NIFTY)
    nifty = _by_date(series, keys.NIFTY_50)

    out: dict[str, list[Decimal | None]] = {
        "vix_level": [vix.get(t) for t in sessions],
        "fii_1d": [fii.get(t) for t in sessions],
        "dii_1d": [dii.get(t) for t in sessions],
        "ad_fraction": [ad_fraction.get(t) for t in sessions],
        "above_50dma": [above_50.get(t) for t in sessions],
        "above_200dma": [above_200.get(t) for t in sessions],
        "nh_nl": [nh_nl.get(t) for t in sessions],
        "pcr": [pcr.get(t) for t in sessions],
    }

    vix_5d: list[Decimal | None] = [None] * n
    for i in range(_VIX_LAG, n):
        current, prior = vix.get(sessions[i]), vix.get(sessions[i - _VIX_LAG])
        if current is not None and prior is not None:
            vix_5d[i] = _ln_ratio(current, prior)
    out["vix_5d"] = vix_5d

    fii_5d: list[Decimal | None] = [None] * n
    dii_5d: list[Decimal | None] = [None] * n
    for i in range(_FII_DII_WINDOW - 1, n):
        window_dates = sessions[i - (_FII_DII_WINDOW - 1) : i + 1]
        fii_window = _window_values(fii, window_dates)
        if fii_window is not None:
            fii_5d[i] = sum(fii_window, Decimal(0))
        dii_window = _window_values(dii, window_dates)
        if dii_window is not None:
            dii_5d[i] = sum(dii_window, Decimal(0))
    out["fii_5d"] = fii_5d
    out["dii_5d"] = dii_5d

    nifty_vs_200dma: list[Decimal | None] = [None] * n
    for i in range(_DMA_200_WINDOW - 1, n):
        window_dates = sessions[i - (_DMA_200_WINDOW - 1) : i + 1]
        closes = _window_values(nifty, window_dates)
        if closes is not None:
            mean_close = sum(closes, Decimal(0)) / _DMA_200_WINDOW
            nifty_vs_200dma[i] = closes[-1] / mean_close - 1
    out["nifty_vs_200dma"] = nifty_vs_200dma

    for component_key, series_key, builder in _GLOBAL_COMPONENTS:
        rows = series.get(series_key, ())
        ticker = _GLOBAL_TICKER_BY_KEY[series_key]
        best = _latest_usable_bar_index(rows, ticker, sessions)
        out[component_key] = builder(rows, best)

    return out
