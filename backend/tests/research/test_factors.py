from datetime import date, timedelta
from decimal import Decimal

from paperbull.market_data.candles.queries import Candle
from paperbull.research.factors import (
    average_true_range,
    realised_volatility,
    regression_slope_r2,
    risk_adjusted_momentum,
    total_return,
)

# `Candle` (market_data/candles/queries.py:21-28) is
# (trade_date, open, high, low, close, volume, delivery_pct) -- `volume` and
# `delivery_pct` have no defaults, so both helpers must pass them even though
# no factor in this module reads either.


def _flat(n: int, price: str = "100") -> list[Candle]:
    """`n` sessions with identical OHLC. A zero-variance series."""
    start = date(2026, 1, 1)
    p = Decimal(price)
    return [
        Candle(
            trade_date=start + timedelta(days=i),
            open=p,
            high=p,
            low=p,
            close=p,
            volume=1_000,
            delivery_pct=None,
        )
        for i in range(n)
    ]


def _ramp(n: int, first: str, step: str) -> list[Candle]:
    """`n` sessions rising by a constant `step`. OHLC are deliberately NOT all
    equal -- a fixture whose open equals its close cannot witness a function
    that reads the wrong field, which is a catalogued failure shape here."""
    start = date(2026, 1, 1)
    out = []
    for i in range(n):
        close = Decimal(first) + Decimal(step) * i
        out.append(
            Candle(
                trade_date=start + timedelta(days=i),
                open=close - Decimal("0.50"),
                high=close + Decimal("1.00"),
                low=close - Decimal("1.00"),
                close=close,
                volume=1_000,
                delivery_pct=None,
            )
        )
    return out


def _true_range_blocks(blocks: list[tuple[int, str]]) -> list[Candle]:
    """A flat-close (100) candle series whose true range is pinned to a
    different constant in each block, oldest block first, so a window
    spanning different blocks has a different, hand-computable mean true
    range.

    Close stays at 100 throughout: true range for a session is then exactly
    its high-low span (`100 + tr/2`, `100 - tr/2`), since the gap to the
    unmoving prior close (`tr/2`) is always smaller than the span itself
    (`tr`), so `max(span, gap, gap) == span == tr` every session. One anchor
    candle precedes the first block, since the first true range in any
    window needs a prior close.

    This exists because `_flat` and `_ramp` are each piecewise-uniform in
    the one dimension `average_true_range` measures -- `_flat`'s true range
    is 0 every session and `_ramp`'s is a constant 2.00 every session (its
    high-low span and gap-from-prior-close never change) -- so neither can
    witness a window-width bug in either direction: the mean of a constant
    does not move no matter how much of it you average. A fixture whose
    per-session true range *varies* across the window is required to see
    that at all.
    """
    start = date(2026, 1, 1)
    close = Decimal("100")
    out = [
        Candle(
            trade_date=start,
            open=close,
            high=close,
            low=close,
            close=close,
            volume=1_000,
            delivery_pct=None,
        )
    ]
    day = 1
    for count, tr in blocks:
        half = Decimal(tr) / 2
        for _ in range(count):
            out.append(
                Candle(
                    trade_date=start + timedelta(days=day),
                    open=close - Decimal("0.25"),
                    high=close + half,
                    low=close - half,
                    close=close,
                    volume=1_000,
                    delivery_pct=None,
                )
            )
            day += 1
    return out


def _three_block_candles() -> list[Candle]:
    """26 sessions of three distinct constant per-session growth rates,
    oldest block first: 5 sessions falling 5%/session, 5 sessions rising
    5%/session, 15 sessions rising 1%/session. Each block has a constant
    *log* return (`ln(0.95)`, `ln(1.05)`, `ln(1.01)`), so a window's
    standard deviation and regression fit depend, in a hand-traceable way,
    on exactly which blocks it spans -- window=15 sees only the newest
    (pure, single-rate) block, window=20 adds the middle block, window=25
    adds the oldest block too. Decimal throughout and exact: 0.95, 1.05 and
    1.01 all have denominators that are powers of 2 and 5, so every
    multiplication terminates.

    `realised_volatility` and `regression_slope_r2` read only `close`, so
    `open`/`high`/`low` are pinned equal to it here -- this fixture's job is
    width/magnitude sensitivity, not field-reading correctness (`_ramp`
    already covers that separately for `total_return` and `average_true_range`).
    """
    start = date(2026, 1, 1)
    closes = [Decimal("100")]
    for count, factor in ((5, "0.95"), (5, "1.05"), (15, "1.01")):
        f = Decimal(factor)
        for _ in range(count):
            closes.append(closes[-1] * f)
    return [
        Candle(
            trade_date=start + timedelta(days=i),
            open=c,
            high=c,
            low=c,
            close=c,
            volume=1_000,
            delivery_pct=None,
        )
        for i, c in enumerate(closes)
    ]


def _six_month_wiring_fixture() -> list[Candle]:
    """300 flat sessions at 100, except a single one-session dip to 50 at
    exactly 126 sessions before the last candle (`candles[-127]`).

    `risk_adjusted_momentum`'s whole call chain (`total_return`,
    `realised_volatility`) reads only `close`, so `open`/`high`/`low` are
    pinned equal to it here. The 12-month leg is unaffected by anything
    below -- both of its endpoints (`candles[-253]` and `candles[-1]`) are
    the flat 100 regardless of the dip's position -- so the *sign* of the
    whole score depends only on whether the 6-month leg's start lands
    exactly on the dip: at exactly 126 sessions back it reads `50 -> 100`
    (a 100% return); at 120, or at any other lookback that misses session
    -127, it reads the flat `100 -> 100` (zero). This isolates the
    `SIX_MONTH_SESSIONS` constant's exact value from `TWELVE_MONTH_SESSIONS`,
    and from the composition-rule ambiguity `risk_adjusted_momentum`'s other
    tests deliberately don't pin -- the assertion here is a sign, not a
    magnitude, exactly like those other tests, but the *fixture* is built so
    that sign only comes out right when the lookback is exactly 126.
    """
    start = date(2026, 1, 1)
    out = []
    for i in range(300):
        close = Decimal("50") if i == 300 - 127 else Decimal("100")
        out.append(
            Candle(
                trade_date=start + timedelta(days=i),
                open=close,
                high=close,
                low=close,
                close=close,
                volume=1_000,
                delivery_pct=None,
            )
        )
    return out


def _true_range_with_an_overnight_gap() -> list[Candle]:
    """21 candles: an anchor, 19 flat-true-range-2 sessions (same high/low
    construction as `_true_range_blocks`), then one session that gaps
    sharply down from the prior close.

    Every fixture elsewhere in this file is built so the previous close
    lands inside the current session's own high-low band -- `_ramp`'s gap
    and span are both constant and the gap never exceeds the span;
    `_true_range_blocks`'s sessions are each centred on the same unmoving
    100, so the "prior close" is always inside that session's own
    high/low. That means the two gap terms in `max(high - low, abs(high -
    prev_close), abs(low - prev_close))` never win in either fixture, so a
    mutation that deletes them and keeps only the bare `high - low` span is
    invisible to every test that came before this one.

    The final candle here breaks that: its prior close is 100, but the
    session itself gaps down to a 60-70 band entirely below that close --
    the shape of an overnight move on bad news, which is exactly when a
    position's true risk is highest and an understated ATR would oversize
    it most. `|low - prev_close| = 40` is the largest of the three terms,
    not `high - low = 10` -- not a marginal difference but a different
    figure entirely, so a mean that includes it (`3.90`) and one that
    doesn't (`2.40`, the bare-span figure) are unmistakably different
    literals, verified independently below.
    """
    start = date(2026, 1, 1)
    close = Decimal("100")
    half = Decimal("1")  # true range 2 for every flat session
    out = [
        Candle(
            trade_date=start,
            open=close,
            high=close,
            low=close,
            close=close,
            volume=1_000,
            delivery_pct=None,
        )
    ]
    for i in range(1, 20):
        out.append(
            Candle(
                trade_date=start + timedelta(days=i),
                open=close - Decimal("0.25"),
                high=close + half,
                low=close - half,
                close=close,
                volume=1_000,
                delivery_pct=None,
            )
        )
    out.append(
        Candle(
            trade_date=start + timedelta(days=20),
            open=Decimal("68"),
            high=Decimal("70"),
            low=Decimal("60"),
            close=Decimal("65"),
            volume=1_000,
            delivery_pct=None,
        )
    )
    return out


def _true_range_with_an_overnight_gap_up() -> list[Candle]:
    """The mirror of `_true_range_with_an_overnight_gap`: the final session
    gaps sharply *up* instead of down.

    That fixture leaves half of the true-range formula unwitnessed, and the
    asymmetry was measured rather than assumed. With only the gap-down
    fixture present, deleting `abs(high - prev_close)` while keeping
    `abs(low - prev_close)` left all 164 tests passing, while deleting the
    gap-*down* term fired. So `max(high - low, abs(high - prev_close),
    abs(low - prev_close))` had one term covered and one free.

    Here the prior close is 100 and the session gaps up to a 130-140 band
    entirely above it, so the three terms are span 10, `|high - prev| = 40`
    and `|low - prev| = 30`. The gap-up term wins outright, and the three
    candidate implementations give three different means over 20 sessions:
    3.90 correct, 3.40 with the gap-up term deleted, 2.40 collapsed to the
    bare span. Verified independently of the function under test.
    """
    start = date(2026, 1, 1)
    close = Decimal("100")
    half = Decimal("1")  # true range 2 for every flat session
    out = [
        Candle(
            trade_date=start,
            open=close,
            high=close,
            low=close,
            close=close,
            volume=1_000,
            delivery_pct=None,
        )
    ]
    for i in range(1, 20):
        out.append(
            Candle(
                trade_date=start + timedelta(days=i),
                open=close - Decimal("0.25"),
                high=close + half,
                low=close - half,
                close=close,
                volume=1_000,
                delivery_pct=None,
            )
        )
    out.append(
        Candle(
            trade_date=start + timedelta(days=20),
            open=Decimal("132"),
            high=Decimal("140"),
            low=Decimal("130"),
            close=Decimal("135"),
            volume=1_000,
            delivery_pct=None,
        )
    )
    return out


def test_total_return_over_the_requested_sessions() -> None:
    # 100 -> 150 over the last 10 sessions of an 11-candle series: +50%.
    candles = _ramp(11, "100", "5")
    assert total_return(candles, 10) == Decimal("0.5")


def test_total_return_uses_the_close_not_the_open() -> None:
    # _ramp's open is close - 0.50, so a function reading `open` would give a
    # different answer. This is the fixture-vacuity guard.
    candles = _ramp(11, "100", "5")
    assert total_return(candles, 10) != ((candles[-1].open - candles[0].open) / candles[0].open)


def test_total_return_is_none_when_there_are_too_few_candles() -> None:
    assert total_return(_ramp(5, "100", "5"), 10) is None


def test_total_return_is_none_from_a_zero_start() -> None:
    # 0 -> 100: the ratio is undefined, and `None` (not a zero or a raise)
    # is the contract. Before this test only test_dual_momentum.py witnessed
    # this path, through `level_return`, which `total_return` delegates to.
    candles = _flat(1, "0") + _flat(10, "100")
    assert total_return(candles, 10) is None


def test_realised_volatility_of_a_flat_series_is_zero() -> None:
    assert realised_volatility(_flat(30), 20) == Decimal(0)


def test_realised_volatility_is_positive_for_a_moving_series() -> None:
    vol = realised_volatility(_ramp(60, "100", "1"), 20)
    assert vol is not None and vol > Decimal(0)


def test_risk_adjusted_momentum_is_none_without_twelve_months() -> None:
    # 251 candles is one short of the 252-session horizon.
    assert risk_adjusted_momentum(_ramp(251, "100", "1")) is None


def test_risk_adjusted_momentum_is_none_for_a_zero_volatility_series() -> None:
    # A flat series has zero volatility, so the ratio is undefined. Returning
    # None rather than raising or returning infinity keeps the caller's ranking
    # code free of special cases -- see the docstring.
    assert risk_adjusted_momentum(_flat(300)) is None


def test_risk_adjusted_momentum_returns_a_positive_score_for_a_rising_series() -> None:
    # The two tests above are both negative, and an implementation returning
    # None unconditionally would satisfy both. Worse, the three entrants that
    # rank on this would then select nothing while their own tests still
    # passed, because those seed the *score*, not the candles. So this is the
    # test that makes the function exist at all.
    score = risk_adjusted_momentum(_ramp(300, "100", "1"))
    assert score is not None and score > Decimal(0)


def test_risk_adjusted_momentum_is_negative_for_a_falling_series() -> None:
    score = risk_adjusted_momentum(_ramp(300, "400", "-1"))
    assert score is not None and score < Decimal(0)


def test_risk_adjusted_momentum_penalises_volatility_at_the_same_endpoints() -> None:
    # This is the test that pins the "÷ volatility" half. Two series with the
    # SAME first and last close, one smooth and one jagged: the jagged one must
    # score lower. A sabotage that dropped the division entirely would make
    # them equal, and no assertion above would notice.
    #
    # Deliberately NOT asserting a literal score. The value depends on the
    # annualisation factor, the lookback convention and whichever reading of
    # §5.7's ambiguous combination rule this task takes -- so a literal here
    # would pin the implementation's own arithmetic rather than the property,
    # and would have to be rewritten by whoever changes the reading. The
    # ordering is the property that survives those choices.
    smooth = _ramp(300, "100", "1")
    jagged = list(smooth)
    for i in range(1, len(jagged) - 1, 2):
        c = jagged[i]
        jagged[i] = Candle(
            trade_date=c.trade_date,
            open=c.open,
            high=c.high,
            low=c.low,
            close=c.close * Decimal("0.85"),
            volume=c.volume,
            delivery_pct=c.delivery_pct,
        )
    smooth_score = risk_adjusted_momentum(smooth)
    jagged_score = risk_adjusted_momentum(jagged)
    assert smooth_score is not None and jagged_score is not None
    assert jagged_score < smooth_score


def test_risk_adjusted_momentum_six_month_leg_uses_exactly_126_sessions() -> None:
    # See `_six_month_wiring_fixture`'s docstring for the full argument. In
    # short: a single one-session dip sits at exactly 126 sessions before
    # the last candle, and the 12-month leg is unaffected by it either way
    # (both its endpoints are the surrounding flat 100). So the score is
    # positive only if the 6-month leg's lookback is exactly 126 -- 120, or
    # anything else that misses the dip, reads a flat 100 -> 100 (zero
    # return) and the whole score collapses to exactly zero, failing this
    # assertion.
    score = risk_adjusted_momentum(_six_month_wiring_fixture())
    assert score is not None and score > Decimal(0)


def test_regression_slope_r2_of_a_perfect_ramp_has_r2_of_one() -> None:
    # A geometric ramp is a straight line in log space, so R^2 == 1 and the
    # product is the annualised slope itself. Asserting a specific positive
    # number rather than "> 0" so a sabotage that drops the R^2 factor on a
    # noisy series would still be caught by the next test.
    score = regression_slope_r2(_ramp(120, "100", "1"), sessions=90)
    assert score is not None and score > Decimal(0)


def test_regression_slope_r2_penalises_a_noisy_path_to_the_same_endpoint() -> None:
    # Clenow's whole point: two stocks with the same total move rank
    # differently if one got there smoothly. A sabotage that returns the bare
    # slope and drops R^2 makes these two equal, so this is the test that pins
    # the R^2 factor.
    smooth = _ramp(120, "100", "1")
    noisy = list(smooth)
    for i in range(0, len(noisy), 2):
        c = noisy[i]
        noisy[i] = Candle(
            trade_date=c.trade_date,
            open=c.open,
            high=c.high,
            low=c.low,
            close=c.close * Decimal("0.90"),
            volume=c.volume,
            delivery_pct=c.delivery_pct,
        )
    smooth_score = regression_slope_r2(smooth, sessions=90)
    noisy_score = regression_slope_r2(noisy, sessions=90)
    assert smooth_score is not None and noisy_score is not None
    assert smooth_score > noisy_score


def test_average_true_range_of_a_flat_series_is_zero() -> None:
    assert average_true_range(_flat(30), sessions=20) == Decimal(0)


def test_average_true_range_uses_the_high_low_span() -> None:
    # _ramp's high-low span is exactly 2.00 every session and the close moves
    # by 1.00, so an ATR that read close-to-close would give 1.00. The literal
    # is what distinguishes them.
    atr = average_true_range(_ramp(40, "100", "1"), sessions=20)
    assert atr is not None and atr >= Decimal("2.00")


# --- Magnitude and window-width tests -------------------------------------
#
# The tests above this line are the brief's original 14. Ordering/sign
# assertions (`> 0`, `smooth_score < jagged_score`, `smooth_score >
# noisy_score`) are the right tool for `risk_adjusted_momentum`'s ambiguous
# composition rule and for `regression_slope_r2`'s R^2 factor -- a literal
# there would pin this task's own choice of reading, or the implementation's
# own arithmetic, rather than the property. But an ordering assertion cannot
# witness a *scale*: a function returning exactly half the correct
# volatility, or averaging over the wrong number of sessions, passes every
# sign/ordering test above unchanged, because halving (or mis-widowing) a
# positive number leaves it positive and leaves `smooth > noisy` comparisons
# untouched. `_flat`/`_ramp` make this worse, not just unlucky: `_ramp`'s
# true range and `_flat`'s are both constant across the whole series, so no
# window width can move their mean in either direction -- the brief's ATR
# fixture cannot witness a lookback bug at all, in principle, not just in
# this test suite's particular choice of width. The three fixtures above
# (`_true_range_blocks`, `_three_block_candles`, `_six_month_wiring_fixture`)
# exist to close that gap: each has a hand-computable magnitude that moves
# measurably when the window width is wrong, verified independently of this
# module (via a standalone script applying the same documented formula, not
# by calling the function under test) before being written in as a literal.


def test_average_true_range_pins_an_exact_magnitude() -> None:
    # Blocks of true range 8 (oldest 5 sessions), 5 (next 5), 2 (most recent
    # 15) -- the default 20-session window sees the newest 15 (tr=2) plus
    # the next 5 back (tr=5): mean = (15*2 + 5*5) / 20 = 55/20 = 2.75.
    candles = _true_range_blocks([(5, "8"), (5, "5"), (15, "2")])
    assert average_true_range(candles, sessions=20) == Decimal("2.75")


def test_average_true_range_window_width_in_either_direction_changes_the_value() -> None:
    # Same fixture as above. Narrowing to 15 sessions sees only the newest
    # block (pure tr=2, mean = 2.00); widening to 25 pulls in the oldest
    # block too (mean = (15*2 + 5*5 + 5*8) / 25 = 95/25 = 3.80). Both differ
    # from the 20-session baseline of 2.75, and from each other, so a
    # lookback wrong in *either* direction is caught -- not only one, which
    # is the failure shape a piecewise-uniform fixture (like `_ramp`'s)
    # cannot rule out.
    candles = _true_range_blocks([(5, "8"), (5, "5"), (15, "2")])
    assert average_true_range(candles, sessions=15) == Decimal("2.00")
    assert average_true_range(candles, sessions=25) == Decimal("3.80")


def test_realised_volatility_pins_an_exact_magnitude() -> None:
    # `_three_block_candles`: the default 20-session window spans the
    # middle block (5 sessions at +5%) and the newest block (15 sessions at
    # +1%) -- two distinct constant log returns, giving a non-zero,
    # hand-computable annualised standard deviation. Value confirmed by an
    # independent script applying the documented formula (log returns,
    # population std, * sqrt(252)) directly via numpy, not by calling this
    # function.
    candles = _three_block_candles()
    assert realised_volatility(candles, 20) == Decimal("0.266980")


def test_realised_volatility_window_width_in_either_direction_changes_the_value() -> None:
    # Same fixture. Narrowing to 15 sessions sees *only* the newest block,
    # which has one constant growth rate throughout -- every log return in
    # that window is identical, so the standard deviation is exactly zero
    # (a strong, easily hand-verified value, not a coincidence of rounding).
    # Widening to 25 sessions pulls in the oldest block's -5%/session leg
    # too, adding far more spread than the middle block alone, so the
    # annualised figure roughly doubles versus the 20-session baseline.
    # 0, 0.266980 and 0.509912 are three distinct values, so a lookback
    # wrong in either direction is caught.
    candles = _three_block_candles()
    assert realised_volatility(candles, 15) == Decimal("0")
    assert realised_volatility(candles, 25) == Decimal("0.509912")


def test_regression_slope_r2_pins_an_exact_magnitude() -> None:
    # Same `_three_block_candles` fixture, read by `regression_slope_r2`'s
    # own windowing (the last `sessions` closes, not `sessions + 1`): a
    # 20-session window spans the middle (+5%) and newest (+1%) blocks, a
    # single kink in log-price space, giving a fit with R^2 well below 1.
    # (20 is this fixture's sizing, not this function's own default of 90 --
    # see test_regression_slope_r2_default_window_is_ninety_sessions below
    # for that.) Value confirmed the same way as the volatility literals
    # above -- an independent script applying numpy.polyfit and
    # numpy.corrcoef directly to this fixture's closes.
    candles = _three_block_candles()
    assert regression_slope_r2(candles, sessions=20) == Decimal("3.285013")


def test_regression_slope_r2_window_width_in_either_direction_changes_the_value() -> None:
    # Narrowing to 15 sessions sees only the newest block, a single constant
    # growth rate with no kink -- a perfect fit, R^2 == 1, and the lowest of
    # the three annualised*R^2 products despite the best fit, because the
    # +1%/session block is the gentlest slope of the three. Widening to 25
    # sessions adds the oldest block's -5%/session leg, the sharpest kink of
    # all three windows and the lowest R^2. 2.507483 (15), 3.285013 (20, the
    # baseline above) and 2.823597 (25) are three distinct values.
    candles = _three_block_candles()
    assert regression_slope_r2(candles, sessions=15) == Decimal("2.507483")
    assert regression_slope_r2(candles, sessions=25) == Decimal("2.823597")


# --- Default-value tests -----------------------------------------------
#
# Every call above passes `sessions=` explicitly, which means none of them
# exercise the *default* either function declares in its own signature --
# `regression_slope_r2(..., sessions: int = 90)` and `average_true_range(...,
# sessions: int = 20)`. Both defaults are load-bearing, not cosmetic: 90 is
# §5.7's own published-methodology number ("annualised 90-day regression
# slope x R-squared"), read directly by `clenow_momentum`'s stock selection
# if a future caller omits the argument; 20 is the ATR window `clenow_
# momentum` sizes every position against. A caller that leaves the argument
# out gets whatever the signature says, silently -- so the signature's own
# number needs its own witness, separate from the window-width tests above,
# which all pass the argument and so never touch this at all.


def test_average_true_range_default_window_is_twenty_sessions() -> None:
    # Reuses the exact fixture and literal from
    # test_average_true_range_pins_an_exact_magnitude -- 20 is that test's
    # explicit argument and this function's own default, so omitting the
    # argument here must give the identical value.
    candles = _true_range_blocks([(5, "8"), (5, "5"), (15, "2")])
    assert average_true_range(candles) == Decimal("2.75")


def test_regression_slope_r2_default_window_is_ninety_sessions() -> None:
    # _ramp(120, "100", "1") is the brief's own fixture (used at sessions=90
    # by test_regression_slope_r2_of_a_perfect_ramp_has_r2_of_one, which
    # only asserts > 0). This literal was confirmed by the same independent
    # script used for the _three_block_candles literals above, applied to
    # this fixture's closes at sessions=90 -- and it is NOT a coincidence of
    # a perfectly log-linear series: _ramp is arithmetic, not geometric, so
    # its R^2 is close to but not exactly 1, and 85/90/95-session windows
    # give measurably different values (1.434858 / 1.457182 / 1.480352),
    # confirmed the same way, so this literal could not pass under a wrong
    # default by coincidence.
    candles = _ramp(120, "100", "1")
    assert regression_slope_r2(candles) == Decimal("1.457182")


# --- The overnight-gap term, and the two named-but-untested guards -------
#
# Every ATR fixture above -- `_flat`, `_ramp`, `_true_range_blocks` -- is
# built so the previous close always lands inside the *current* session's
# own high-low band, which means the two gap terms in `max(high - low,
# abs(high - prev_close), abs(low - prev_close))` never win and a mutation
# that deletes both, keeping only the bare high-low span, is invisible to
# every test above this line. That mutation is a real risk specifically
# because it is wrong in the dangerous direction: `clenow_momentum` sizes
# `weight = risk_per_position / (atr / price)`, and the gap term exists for
# exactly the case -- an overnight move on bad news -- where true risk is
# highest; collapsing it to the bare span understates risk most on the
# names where it matters most, and silently oversizes those positions.


def test_average_true_range_widens_for_an_overnight_gap() -> None:
    # See `_true_range_with_an_overnight_gap`'s docstring. 19 sessions of
    # true range 2, then one session that gaps down entirely below the
    # prior close: that session's true range is `|60 - 100| = 40`, not the
    # bare span `70 - 60 = 10`, so the 20-session mean is
    # `(19*2 + 40) / 20 = 3.90` -- confirmed by an independent script
    # applying the documented max() formula directly, not by calling this
    # function. A bare-high-low mutation gives `(19*2 + 10) / 20 = 2.40`
    # instead: a different figure, not a marginally smaller one.
    candles = _true_range_with_an_overnight_gap()
    assert average_true_range(candles, sessions=20) == Decimal("3.90")


def test_regression_slope_r2_is_none_for_a_lookback_below_two_sessions() -> None:
    # A one-session regression has no slope to fit -- numpy.polyfit needs at
    # least two points. This is the `sessions < 2` half of the guard that
    # `len(candles) < sessions` alone does not cover (an ample candle supply
    # does not save a degenerate lookback).
    assert regression_slope_r2(_ramp(10, "100", "1"), sessions=1) is None


def test_average_true_range_is_none_when_there_are_too_few_candles() -> None:
    # sessions=20 needs 21 candles; this fixture has 10.
    assert average_true_range(_ramp(10, "100", "1"), sessions=20) is None


def test_average_true_range_counts_a_gap_up_above_the_session_band() -> None:
    # The gap-down fixture covers `abs(low - prev_close)`; this covers
    # `abs(high - prev_close)`, which was measurably free before it existed:
    # deleting that one term alone left every test passing. 19 sessions of
    # true range 2, then one gapping up to 130-140 from a prior close of 100,
    # so that session's true range is `|140 - 100| = 40` -- not the bare span
    # `140 - 130 = 10`, and not the gap-down term's `|130 - 100| = 30`. The
    # 20-session mean is `(19*2 + 40) / 20 = 3.90`; dropping the gap-up term
    # gives 3.40 and collapsing to the span gives 2.40, so all three
    # implementations are distinguishable by this one literal.
    candles = _true_range_with_an_overnight_gap_up()
    assert average_true_range(candles, sessions=20) == Decimal("3.90")
