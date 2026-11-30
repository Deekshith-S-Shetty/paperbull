"""The rolling 756-observation mid-rank percentile (Ruling R-B).

**Window.** A component's last `PERCENTILE_WINDOW` *non-missing*
observations, ending at and including t -- never the session count (a flow
series with ~31 missing days takes slightly more than 756 sessions to warm
up; that is honest, R-B Addition 2) and never a point after t. There is no
shorter warm-up: a component with fewer than `PERCENTILE_WINDOW` observations
seen so far is `None` (`warming_up`), not partially ranked.

**Mid-rank.** `pct = (count(x < xt) + 1/2 * count(x == xt)) / n`, where the
equal count includes `xt` itself and `n` is the window size. This is what
makes the rank symmetric -- `pct(-x)t == 1 - pct(x)t` -- which is exactly
what lets the sign flip (`adjusted = 1 - pct`) mirror a component exactly
(Ruling R-C). A simple `count(x <= xt) / n` is *not* symmetric (it double-
counts ties on one side), which is why that is the sabotage for this file's
defining property.

**Causal by construction, not by a fence.** The buffer below is built by a
single forward pass that only ever appends the value at the current index
and drops the oldest when the buffer exceeds the window -- it never looks at
an index greater than the one being ranked. That is what makes
`rolling_percentiles(values[:k+1])[k] == rolling_percentiles(values)[k]`
hold for every `k` without a truncation argument anywhere in this file.

**Arithmetic.** Decimal throughout (ties come from real tick sizes -- flows
rounded to 0.1 Cr, VIX to 2dp -- so the mid-rank's 1/2 term matters), only
the final output is quantized to 6dp `ROUND_HALF_UP`. `research/numeric.py`
is not used here: nothing in this module ever becomes a `float`.
"""

from collections import deque
from collections.abc import Sequence
from decimal import ROUND_HALF_UP, Decimal

#: Three years of sessions (§6.2). Restate this as a literal `756` in any
#: test that must witness a change to it -- an assertion that imports this
#: name cannot see the window shrink (test-discipline.md, catalogue B).
PERCENTILE_WINDOW = 756

_OUTPUT_SCALE = Decimal("0.000001")
_HALF = Decimal("0.5")


def rolling_percentiles(
    values: Sequence[Decimal | None], *, window: int = PERCENTILE_WINDOW
) -> list[Decimal | None]:
    """The point-in-time mid-rank of each non-missing value in `values`.

    `None` at index i means either the value itself is missing, or fewer
    than `window` non-missing observations have been seen up to and
    including i (`warming_up`). A missing value is skipped -- it enters
    neither the window nor the output -- rather than treated as a zero or a
    gap that still consumes a window slot.
    """
    out: list[Decimal | None] = [None] * len(values)
    window_buf: deque[Decimal] = deque()
    for i, value in enumerate(values):
        if value is None:
            continue
        window_buf.append(value)
        if len(window_buf) > window:
            window_buf.popleft()
        if len(window_buf) < window:
            continue
        less = sum(1 for x in window_buf if x < value)
        equal = sum(1 for x in window_buf if x == value)
        pct = (Decimal(less) + _HALF * Decimal(equal)) / Decimal(window)
        out[i] = pct.quantize(_OUTPUT_SCALE, rounding=ROUND_HALF_UP)
    return out
