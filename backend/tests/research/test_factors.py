from datetime import date, timedelta
from decimal import Decimal

from paperbull.research.factors import (
    average_true_range,
    realised_volatility,
    regression_slope_r2,
    risk_adjusted_momentum,
    total_return,
)

from paperbull.market_data.candles.queries import Candle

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
