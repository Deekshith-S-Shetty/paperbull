"""The backtester's cost/slippage model -- which has to be the engine's own.

§5.7 requires every Arena entrant to run through "the same cost/slippage
model" as the paper-trading engine, and §5.4 makes **CAGR after costs** the
primary deciding metric, compared directly against the live paper-trading
record. If this module's costs disagreed from the engine's by even a paisa on
some inputs, the resulting CAGR could not be compared against the thing it
exists to be compared against -- the comparison would not fail loudly, it
would just stop meaning anything. So "same" means identical here, not
"close," and the way this module keeps that promise is by calling the
engine's own functions (`trading.charges.charge_breakdown`,
`trading.pricing.slippage_fraction`, `trading.pricing.apply_slippage`) rather
than reimplementing any of what they compute. If this file ever grows a rate,
a rounding rule, or a side-dependent special case of its own, that is a sign
one of those functions should have been called instead.

**The quantization order is load-bearing, and reproducing it is this module's
main job.** `trading/fills.py:143-149` (`execute_fill`) does, in order:

    price    = price.quantize(_PRICE, rounding=ROUND_HALF_UP)              # 4dp FIRST
    turnover = (order.qty * price).quantize(_PAISE, rounding=ROUND_HALF_UP)  # then 2dp

(That excerpt keeps `fills.py`'s own names for the two scales. This module
spells them `PRICE_SCALE` and `MONEY_SCALE`, imported from
`research/numeric.py`, which already declares both with the schema they come
from -- `candles_daily` OHLC `NUMERIC(14,4)` and `cash_ledger.amount`
`NUMERIC(18,2)`. It does **not** import `fills.py`'s copies: `research`
depends on `trading` and never the reverse, and the two-line duplication
there is the price of that one-way edge.)

A caller that instead multiplies the raw, unquantized price by `qty` and
quantizes once at the end can get a different turnover -- and therefore a
different STT, GST and total -- on inputs where the dropped sub-paisa digits
of the price would have rounded the 4dp figure differently. `charge_breakdown`
itself quantizes every component to paise before summing, so a cost that
disagrees with the engine by a paisa means this module's inputs to it
disagreed, not its arithmetic.

**`dp_applies` is stateful in the engine, and a backtest cannot reproduce that
state -- this is the one place this module's answer is not a call-through.**
`trading/fills.py`'s `dp_charge_applies` is a database query: "the depository
charge is once per scrip per day on which a sell fills," answered by checking
whether an earlier sell `Fill` already exists for that `(portfolio,
instrument, day)`. A backtest has no `portfolio_id` and writes no `Fill`
rows, so it cannot call that query.

**This module's ruling: on daily bars, `dp_applies = (side == SELL)` is not
an approximation of `dp_charge_applies` -- it is exactly equivalent to it.**
`research/pit.py` hands every strategy and every call into this module
exactly one bar per instrument per trading day (`candles_daily`), so a
backtest can place at most one sell fill per `(instrument, day)` by
construction -- there is no second same-day sell for `dp_charge_applies` to
need to suppress. The two predicates can only disagree on a second same-day
sell, and a daily-bar backtest never produces one.

**This equivalence is a property of the bar size, not of this module, and it
silently stops holding the day intraday bars arrive.** Two or more bars for
the same instrument on the same day would let a backtest place two same-day
sells, and `(side == SELL)` would then charge the depository fee twice where
the live engine (and `dp_charge_applies`) would charge it once -- a real,
silent cost overstatement, not a crash. Anyone adding intraday data to this
research path must either keep a per-day sell count of their own (the
`dp_charge_applies` query's actual job, done without a database) or accept
that `trade_cost` overstates sell-side costs on any day with more than one
sell. Nothing downstream of this module will say so on its own.

**Slippage is part of "the same model," not an optional extra -- §5.4 lists
it among what the deciding backtest must model, and §5.7's "same ... model"
covers it as much as charges.** `slipped_price` composes the exact two calls
`trading/triggers.py`, `trading/quoting.py` and `trading/sweeps.py` each make
for a live market fill: `slippage_fraction(order_value, adtv)` turns this
order's size against its instrument's average daily traded *value* into a
fraction (§4.2: 0.05% base + 10% of the order's share of a 20-day average,
capped at 3%) and `apply_slippage` pushes the reference price against the
trader by that fraction, then aligns to the tick. **The fraction is a
parameter computed by `slippage_fraction`, not a constant invented for this
module** -- `adtv` and `tick` are the caller's (Task 6's) point-in-time
reads (a 20-day average of `candles_daily.turnover` and the instrument's
`tick_size_rupees`), exactly as `average_daily_traded` and
`instrument.tick_size_rupees` are the live engine's. M3a's entrants (§5.7's
rule-based replicas and the ML models) place no limit orders, so there is no
"no slippage" branch to express here the way `quoting.py`'s `is_market` flag
does for a human's limit order -- every backtest fill is a market fill, and
`slipped_price` always applies the fraction `slippage_fraction` computes
(which is `SLIPPAGE_BASE` itself, never zero, when `adtv` is unknown).

**A zero-quantity trade costs nothing -- not a minimum brokerage, not a
depository charge.** The live engine never calls `charge_breakdown` with a
zero-qty order (`validation.py` refuses one before a `Fill` is ever
attempted), so `charge_breakdown` itself has no need to special-case
`turnover == 0`: a flat-brokerage rate table would otherwise still charge its
flat fee, and this module's own `dp_applies = (side == SELL)` would still be
`True` for a zero-share "sell," adding a depository charge for moving no
shares. A backtest, unlike the engine, can legitimately ask for the cost of a
no-op rebalance (an instrument whose target weight did not change), so
`trade_cost` guards `qty == 0` itself before `charge_breakdown` ever sees it
-- the one place this module adds a rule the engine does not carry, because
the engine never faces the input that needs it.

**Decimal end to end, on purpose.** This module never produces a `float`:
costs are money, and money stays `Decimal` with explicit `ROUND_HALF_UP` all
the way through this research path. It imports `research/numeric.py` for the
two **scale constants** above and for nothing else -- `to_float` and
`from_float` have no call site here, and `grep to_float src/paperbull/research`
still finds every conversion in the package inside `backtest.py`'s
`_metrics`/`_statistics`. Only Task 6, at that single documented boundary,
converts a `vectorbt` statistic back from `float64`.
"""

from decimal import ROUND_HALF_UP, Decimal

from paperbull.research.numeric import MONEY_SCALE, PRICE_SCALE
from paperbull.trading.charges import ChargeRates, charge_breakdown
from paperbull.trading.enums import OrderSide
from paperbull.trading.pricing import apply_slippage, slippage_fraction


def trade_cost(*, side: str, price: Decimal, qty: Decimal, rates: ChargeRates) -> Decimal:
    """The total charge on one fill, computed exactly as the live engine
    computes it for the same inputs -- see the module docstring for why that
    has to mean identical, and for the quantization order and `dp_applies`
    rulings this function carries out.
    """
    if side not in (OrderSide.BUY, OrderSide.SELL):
        raise ValueError(f"trade_cost: unknown side {side!r}")
    if qty == 0:
        # See the module docstring: the engine never calls `charge_breakdown`
        # with a zero-qty order, so it has no corresponding guard -- this one
        # is this module's own, for a no-op rebalance a backtest can ask for.
        return Decimal("0.00")
    quantized_price = price.quantize(PRICE_SCALE, rounding=ROUND_HALF_UP)
    turnover = (qty * quantized_price).quantize(MONEY_SCALE, rounding=ROUND_HALF_UP)
    # `dp_charge_applies` (fills.py) is a database query a backtest cannot
    # make -- see the module docstring's ruling. On daily bars this is exact,
    # not approximate; it stops being exact under intraday bars.
    dp_applies = side == OrderSide.SELL
    return charge_breakdown(side=side, turnover=turnover, rates=rates, dp_applies=dp_applies).total


def slipped_price(
    *, side: str, reference: Decimal, qty: Decimal, adtv: Decimal | None, tick: Decimal | None
) -> Decimal:
    """The price one backtest fill executes at, after the engine's own §4.2
    slippage model -- see the module docstring for why slippage is part of
    "the same model" and where its fraction comes from. Every backtest fill
    is treated as a market fill (§5.7's entrants place no limit orders), so
    the fraction `slippage_fraction` computes is always applied; it is
    `SLIPPAGE_BASE`, not zero, when `adtv` is unknown.
    """
    fraction = slippage_fraction(qty * reference, adtv)
    return apply_slippage(side=side, reference=reference, fraction=fraction, tick=tick)
