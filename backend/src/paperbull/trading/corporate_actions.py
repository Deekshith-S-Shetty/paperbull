"""Pure arithmetic: what one corporate action does to one holding and its

exit plan. No session, no I/O -- this module owns the numbers and nothing
else; the plumbing (reading a holding, locking it, writing the result,
cancelling pending orders, crediting a dividend) is a later task's job.

**The one fact that makes this module worth writing on its own.** Spec
§3.4's table describes the effect in terms of a ratio `r`: "Holding qty x r;
avg cost, stop-loss, target / r". The column this module is actually handed,
`corporate_actions.price_factor`, is **not** `r` -- it is the factor the
*price* is multiplied by, which is exactly why
`market_data/candles/queries.py::apply_price_factors` uses it directly on a
candle's close. `market_data/corporate_actions/parser.py` stores, for a
bonus of `new:held` shares, `price_factor = held / (new + held)`: a 1:1
bonus (one new share for every one already held) stores **0.5**, and a
`Bonus 2:1` (two new for every one held) stores **1/3**, not 2 or 3 --
confirmed against this repo's own parametrized parser test,
`tests/market_data/test_corporate_actions.py::test_parse_subject`. So in
terms of the stored column, the spec's table inverts to:

    holdings.qty           -> qty          / price_factor
    holdings.avg_cost      -> avg_cost     * price_factor
    exit_plans.stop_loss   -> stop_loss    * price_factor
    exit_plans.target      -> target       * price_factor

A `Bonus 2:1` (stored factor 1/3) **triples** a position -- two new shares
for every one held, `qty / (1/3) == qty * 3` -- not the halving or thirding
you would get by implementing the spec's wording directly against this
column. Reading the wording literally while holding `price_factor` inverts
all four of the fields above; a 1:1 bonus would halve the position instead
of doubling it. Settling this once, here, tested, is the whole reason this
module is a separate task from the four call sites that will use it.

**Scales**, checked against the migrations that create these columns (not
assumed from the spec):

    holdings.qty                     NUMERIC(18, 8)  alembic 0014_orders_fills_holdings.py
    holdings.avg_cost                NUMERIC(14, 4)  alembic 0014_orders_fills_holdings.py
    exit_plans.stop_loss             NUMERIC(14, 4)  alembic 0016_exit_plans.py
    exit_plans.target                NUMERIC(14, 4)  alembic 0016_exit_plans.py
    corporate_actions.price_factor   NUMERIC(20, 10) alembic 0006_corporate_actions.py

Every returned figure is quantized to its *own* stored scale with explicit
`ROUND_HALF_UP` -- never `float`, and never Python's `ROUND_HALF_EVEN`
context default -- matching the rounding convention used everywhere else
money or quantity is computed in this codebase (`pricing.py`, `charges.py`,
`candles/queries.py::apply_price_factors`).

**Non-terminating division is not hypothetical.** `Bonus 2:1`'s stored
factor is 1/3, and `price_factor` itself is a NUMERIC(20,10) column, so by
the time this module ever sees it in production it is already rounded to
ten decimal places (e.g. `Decimal("0.3333333333")`), not an infinite-
precision fraction. Dividing `qty` by that is still a repeating decimal at
`holdings.qty`'s 8-place scale, and quantizing it with explicit
`ROUND_HALF_UP` is the only thing this module does about it -- there is no
attempt to detect or special-case a non-terminating quotient, because
`Decimal.quantize` already does the right, auditable thing with an explicit
rounding mode.

**A split or bonus is not a gain or a loss.** In exact arithmetic,
`(qty / f) * (avg_cost * f) == qty * avg_cost` for any nonzero `f` -- the
factor cancels, so the position is worth exactly what it was, in a different
number of shares. But `holdings.qty` and `holdings.avg_cost` are stored at
*different* scales (8dp vs 4dp), and most factors (anything that is not a
clean decimal like 0.5 or 0.2) make at least one side a repeating decimal
that cannot be represented exactly at its own scale. Each figure here is
rounded independently to its own column's scale -- never by deriving one
field from the other to force an exact match, which would couple two
otherwise-independent stored columns for no reason a reader of either one
would expect.

**The resulting deviation is bounded by `adjusted.qty * Decimal("0.00005")`
-- it is NOT sub-paisa, and must not be described as such.** `0.00005` is
half of `avg_cost`'s own `0.0001` quantum: `avg_cost`'s rounding error is
at most that much per share, carried across every share of the *adjusted*
position, which is where almost all of the deviation comes from (`qty`'s
own rounding contributes a second term bounded by
`avg_cost * Decimal("0.000000005")` -- half of qty's last place -- many
orders of magnitude smaller for any realistic price, so it is not what
this bound is built from). For the repo's own `Bonus 2:1` fixture (300
shares at ₹100.0000, factor `1/3`) this is a measured **3-paise drift**,
observable at `invested`'s own 4dp scale, not an unobservable rounding
artefact -- see
`test_the_position_is_worth_the_same_within_the_scale_limit_on_the_worst_case`.
A 20,000-sample sweep across 11 ordinary bonus/split ratios and realistic
(qty, avg_cost) pairs found roughly a third showing 4dp-observable drift
and no sample exceeding this bound; the worst observed was ~₹41 on a
position with over a million shares of a sub-₹10 stock.

This is a **relative** precision limit, of order `0.00005 / avg_cost` per
share -- around 1e-9 for a large-cap trading near ₹50,000, much larger
(but still a small fraction of a rupee per share) for a stock trading near
₹1. The *absolute* currency drift is that per-share figure multiplied by
the number of shares in the adjusted position, which is why the identical
bound reads as negligible on a small, high-priced holding and as tens of
rupees on a large, low-priced one -- a function of share count and price,
not of the corporate action itself or of the total value held.

**No arithmetic at these scales improves on this -- it is a schema scale
limit, not a rounding-placement choice.** Checking the fixture above against
its two neighbouring `avg_cost` quantizations confirms `33.3333` (what
`ROUND_HALF_UP` produces) is already the *closest* representable value:
`33.3332` is off by 12 paise on that position's own share count, `33.3334`
by 6, `33.3333` by 3. Reaching for exact invariance here would mean
storing the preserved cost basis directly, or widening `avg_cost`'s own
stored scale -- schema changes outside this task, not a change to how this
module rounds. The deviation is accepted, not eliminated, because at the
*current* schema it cannot be.
"""

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

_QTY_SCALE = Decimal("0.00000001")  # holdings.qty NUMERIC(18, 8)
_MONEY_SCALE = Decimal("0.0001")  # avg_cost / stop_loss / target NUMERIC(14, 4)


def _quantize(value: Decimal, scale: Decimal) -> Decimal:
    return value.quantize(scale, rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class AdjustedPosition:
    """A holding's `qty`/`avg_cost` and its exit plan's `stop_loss`/`target`,

    each already rounded to its own column's stored scale. `stop_loss` and
    `target` are `None` exactly when the corresponding input was `None` -- a
    holding with no exit plan has nothing here to adjust.
    """

    qty: Decimal
    avg_cost: Decimal
    stop_loss: Decimal | None
    target: Decimal | None


def adjust(
    *,
    qty: Decimal,
    avg_cost: Decimal,
    factor: Decimal,
    stop_loss: Decimal | None = None,
    target: Decimal | None = None,
) -> AdjustedPosition:
    """Apply one corporate action's stored `price_factor` to one holding.

    `factor` is `corporate_actions.price_factor` exactly as parsed and
    stored -- see the module docstring for why this is the reciprocal of
    the ratio the spec's own wording describes. `qty` divides by it; every
    money figure (`avg_cost`, `stop_loss`, `target`) multiplies by it.

    `factor` must be strictly positive: `parser.py` only ever divides two
    positive share counts (a bonus) or two positive face values (a split),
    so a stored `price_factor` is always > 0. A non-positive factor reaching
    this function means the caller passed something that was never a real
    corporate action's stored factor, so this raises rather than silently
    producing a zero or negative position.
    """
    if factor <= 0:
        raise ValueError(f"adjust: price_factor must be positive, got {factor!r}")

    return AdjustedPosition(
        qty=_quantize(qty / factor, _QTY_SCALE),
        avg_cost=_quantize(avg_cost * factor, _MONEY_SCALE),
        stop_loss=_quantize(stop_loss * factor, _MONEY_SCALE) if stop_loss is not None else None,
        target=_quantize(target * factor, _MONEY_SCALE) if target is not None else None,
    )
