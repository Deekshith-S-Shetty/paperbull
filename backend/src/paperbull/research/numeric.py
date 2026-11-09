"""The one `Decimal` <-> `float` boundary in this codebase's research path.

§5.4 names `vectorbt` as the backtester. `vectorbt` computes in `float64`.
This project forbids `float` for money, everywhere, with explicit
`ROUND_HALF_UP` `Decimal` end to end. Both constraints are binding, and they
only *appear* to contradict:

- **Money that is stored or sent stays `Decimal`.** Prices read from
  `candles_daily`, charges from `charge_breakdown`, and any figure persisted
  or returned by an API are `Decimal` throughout, never routed through this
  module on the way out.
- **`vectorbt` is handed `float64` arrays and returns performance
  statistics** -- CAGR, max drawdown, Sharpe, hit rate, turnover. Those are
  **ratios, not money**: nobody is owed a CAGR, and `float` is the correct
  type for a ratio computed over a long series.
- **The conversion happens here, at the array boundary, once**, and nothing
  downstream of `vectorbt` is ever converted back into a stored money figure.
  If a later task wants `from_float` to produce a rupee amount that gets
  persisted, that is the signal the design has been broken -- not that this
  helper needs widening to accommodate it.

Rounding is `ROUND_HALF_UP` throughout, never Python's default
`ROUND_HALF_EVEN`: a backtester that disagreed with the paper-trading engine
on a tie would produce figures that cannot be compared against the live
record, which is §5.4's primary deciding metric.

The round trip through `float` is lossy in general (0.1 is not exactly
representable in binary) and this module does not claim otherwise -- it
quantizes back to the caller's scale rather than promising bit-identical
recovery. At realistic trading magnitudes -- prices up to a few lakh rupees,
quantities up to a few crore shares -- the value fits inside `float64`'s
~15-17 significant decimal digits, so the loss sits below the scale's own
last digit. This is checked (`tests/research/test_numeric.py`), not merely
asserted, and it does NOT hold at `QTY_SCALE`'s (18,8) own column maximum:
a quantity with 10 integer digits (e.g. `9999999999.99999999`, 18
significant digits) exceeds `float64`'s precision and round-trips wrong.
No position in this system is ever within orders of magnitude of 10 billion
shares, so this is a schema ceiling, not a live risk -- but it is a real
edge of this boundary and a future caller feeding `to_float` a quantity
anywhere near that size should not trust the round trip.
"""

from decimal import ROUND_HALF_UP, Decimal

PRICE_SCALE = Decimal("0.0001")  # candles_daily OHLC, NUMERIC(18,4)
MONEY_SCALE = Decimal("0.01")  # cash_ledger.amount, NUMERIC(18,2)
QTY_SCALE = Decimal("0.00000001")  # holdings.qty, NUMERIC(18,8)


def to_float(value: Decimal) -> float:
    """Convert a `Decimal` into the `float64` `vectorbt` expects.

    Raises `TypeError` on anything that is not already a `Decimal` -- this
    module exists so conversions are deliberate, and accepting a `float`
    input here would make it a silent no-op callers trigger by accident.
    """
    if not isinstance(value, Decimal):
        raise TypeError(f"to_float expects Decimal, got {type(value).__name__}")
    return float(value)


def from_float(value: float, scale: Decimal) -> Decimal:
    """Quantize a `float64` statistic back to a `Decimal` at `scale`.

    Rounds `ROUND_HALF_UP`, this project's rule everywhere, never Python's
    default `ROUND_HALF_EVEN`. This is for converting `vectorbt`'s own
    outputs back to a known scale when a caller needs to compare them
    against a `Decimal` figure -- it does not turn a `float` into money that
    gets stored or sent; see the module docstring.
    """
    return Decimal(str(value)).quantize(scale, rounding=ROUND_HALF_UP)
