"""§5.4's deciding metric: a backtest of the actual rules, after costs.

This is not a diagnostic. §5.7's champion rule ranks every Arena entrant by
**CAGR after costs** and the winner's picks are what users are shown, so the
number this module returns selects what the product recommends. Everything
below is written for that: the cost model is the engine's own, the price path
cannot carry a corporate-action discontinuity, and every figure is proved on
fixtures whose answer can be computed by hand (`tests/research/test_backtest.py`).

**What is simulated** (§5.4, §5.5, §5.6): a rebalance or model signal on day
`t` is an order for the **open of the next trading day**, refused if that
open is above the **don't-chase limit** of `+2%` over the reference close of
`t`; positions carry either §5.7's rebalance exit ("exit on removal at next
rebalance") or §5.1's full triple barrier (target, stop, exit date), filled
through the engine's own trigger evaluation; every fill pays §4.2 slippage
and the §3.x charge table; sizing is `TargetPosition.weight` of portfolio
value in whole shares.

----------------------------------------------------------------------------
The price path is read ONCE, at a single `as_of`
----------------------------------------------------------------------------

The adjustment basis moves with `as_of`, so one historical candle has more
than one correct value. With a 1:1 bonus going ex on 2026-09-30, the candle
of 2026-09-24 reads `close=1279.3333, volume=1000` at an `as_of` before the
ex-date and `close=639.6667, volume=2000` at an `as_of` after it. **Both are
right for their `as_of`** -- which is what makes a stitched path so
dangerous: there is no wrong value to find, only a wrong way to assemble
values. A path built from one accessor per rebalance date hands the returns
engine a **-50% one-day return** for an action that cost the holder nothing,
and an apparent doubling of liquidity on the same day, since the factor
divides volume. The reported CAGR is then wrong by the product of every
split and bonus in the window, and nothing in the figures says so.

So the division of labour is strict, and it is the single most important
line in this file:

    the strategy's view is read per rebalance date, from a fresh
    `PointInTimeData(session, day)`; the simulation's own price path is read
    **once**, from `PointInTimeData(session, end)`, via `candles_since`.

`end` is the right single `as_of`: it is inside the window the caller asked
about, so it is not lookahead with respect to the answer. Every price this
module computes with -- the reference close, the fill open, the trigger
levels, the mark-to-market -- comes from that one path, never from the
accessor a strategy was handed. `test_a_bonus_inside_the_window_moves_the_
equity_curve_by_no_more_than_costs` is the enforcement, not this paragraph.

(`price_factor` is the **reciprocal** of §3.4's ratio -- a `Bonus 1:1`
stores `0.5` -- and `apply_price_factors` applies a factor to candles
*before* its ex-date. This module never does that arithmetic itself; it
reuses `pit.py`, which reuses M2e's own function.)

**A stitched path is not "slightly wrong near ex-dates" -- it is identically
the *unadjusted* path**, and that is worth stating because it is stronger
than it first looks. `apply_price_factors` applies a factor only to candles
**before** its ex-date, and `pit.py` only knows factors whose
`ex_date <= as_of`. So **a bar read from an accessor dated on that bar's own
date** can never be adjusted: every visible factor has `ex_date <= d`, and
none of those touch a candle dated `d`. The factor is visible exactly when it
is inapplicable. Measured: the two sabotages "read raw candles" and "read
each bar at its own date" produce **byte-identical** equity curves. So the
single-`as_of` read is not an optimisation of a nearly-correct alternative;
it is the only thing that applies the adjustment at all.

**The precision in "on that bar's own date" is load-bearing**, because the
weaker stitch behaves differently. A path stitched **per rebalance date** --
one accessor per rebalance, used for every bar until the next one -- *is*
partially adjusted: at an `as_of` of 2026-01-13 the bar of 2026-01-12 does
read ₹1000, so only the bars at the seams are unadjusted and the symptom is
the discontinuity-at-each-ex-date this section opens with. Both regimes are
wrong and the same rule fixes both, but only the per-bar-date regime is
*identically* the unadjusted path.

----------------------------------------------------------------------------
At most one SELL per instrument per day -- `costs.py` depends on it
----------------------------------------------------------------------------

`research/costs.py` rules that `dp_applies = (side == SELL)` is **exactly
equivalent** to the engine's stateful `dp_charge_applies`, because
`candles_daily` has `(instrument_id, trade_date)` as a composite primary key
and so hands this module one bar per instrument per day.

**That constrains bars, not orders.** A queued rebalance removal and a
stop firing on the same bar are two same-day sells of one instrument, and
the ₹15.34 depository charge would then be collected twice where the engine
collects it once. The primary key cannot prevent that; `_net_day_orders`
does, and it is a separate, pure function precisely so that the rule is
visible rather than emergent. Its tests are
`test_a_trigger_and_a_queued_removal_on_one_day_net_into_a_single_sell` and
`test_no_instrument_is_ever_ordered_twice_on_one_date`.

**This section used to be titled "at most one *order*", and the precision
matters now that one case breaks the wider claim.** What `dp_applies` needs
is at most one **sell**; §4.3 puts an exit-date sell at 15:20 and a queued
buy at the open, so a top-up and a same-day exit-date exit are **two fills
of one instrument on one date** -- one buy, one sell, which is one sell.
`_net_day_orders` allows exactly that pair and nothing else, orders the buy
first, and resolves the sell's quantity at execution time
(`_Order.whole_position`). Every other collision still resolves to a single
order.

**A position entered at today's open is still not exit-evaluated until
tomorrow, and that rule does not rest on this one.** It would once have been
explained as "a same-day entry and exit are two orders for one instrument",
which the pair above now permits in one narrow case. The reason it stands is
the stronger one, stated where it lives (`_triggers`): a daily bar records no
intraday sequence, so an entry at the open and an exit priced from the *same*
bar would be inventing one. An exit **date** is the single exit whose clock
§4.3 states explicitly, in IST, which is exactly why it is the only one
allowed to share a day with a queued order.

**One thing `_execute` does deliberately: it looks a sell's position up with
a bare `positions[instrument_id]`, with no default and no `.get`.** A second
sell of an already-closed position raises `KeyError` rather than selling
shares the book does not hold, so if the netting above is ever removed the
result is a crash and not a silent double charge. That is the better failure,
and it is the reason to leave the bare subscript alone -- "hardening" it to
`.get(..., None)` would convert exactly the hazard `costs.py` warns about
from loud to silent. (Measured: with the netting removed and the lookup made
tolerant, one 9,755-share position sells twice on one date and the ₹15.34
depository charge is collected twice, ₹30.68.) Since Ruling 1 was reversed a
sell may be *partial*, so the `pop` is now conditional on the quantity -- and
a sell for **more** than is held is refused outright rather than allowed to
close the position and overdraw the book.

----------------------------------------------------------------------------
Every refused instruction is recorded, with which rule refused it
----------------------------------------------------------------------------

§5.6's clause is *"bought at next open if within the don't-chase limit and
cash is available; otherwise logged `not_taken` **with reason**"*. **Six**
distinct rules here can refuse what an entrant asked for, and until M3c all
of them produced the same observable: a position that silently was not
there. (Five when the record was built; the sixth,
`SUPERSEDED_BY_TRIGGER`, arrived with the precedence fix above.)
`BacktestRun.declines` is the record, and `DeclineReason` is the
distinction -- **collapsing the reasons is the defect, not the absence of a
list.**

M3a's whole-branch review raised this and filed it as a documentation gap.
M3c's R1 measurement showed it was the mechanism by which a wrong book goes
unreported: `nifty200_mom30` ran as a **25-name** replica of a top-30 index
by its last rebalance, and the only field that moved was a CAGR that still
looked entirely plausible. Measured on that fixture with the re-weight
disabled, the record would have shown **nine `CASH` declines, 1 then 3 then
5** -- the count grows because the shortfall *compounds*: the entrant keeps
re-selecting the names it could not afford and keeps failing to buy them, so
each rebalance wants five replacements plus everything it still owes. Every
one of the nine carries `held == 0`. Task 6's `clenow_momentum` resizes more
often and therefore declines more often, so the record is in place before it
ships rather than after.

----------------------------------------------------------------------------
Rulings this module makes, and why
----------------------------------------------------------------------------

**1. A rebalance re-weights every position it re-selects, to the same target
quantity a fresh entry would have taken.** M3a ruled the opposite -- an entry
only into a flat position, a re-selection left untouched, and
`_refuse_reweight` raising on a changed weight -- and recorded in the same
breath why that was probably wrong: a real semi-annual momentum index *does*
re-weight at rebalance, so not re-weighting **understates turnover and
therefore cost drag**, two of §5.4's deciding metrics, for every rebalance
entrant. M3a could not settle it because it had no entrant to measure.
`docs/superpowers/notes/2026-11-19-r1-measurement.md` is the measurement that
settled it, on `nifty200_mom30` over four semi-annual rebalances; the figures
and the reasoning live there and are not restated here.

The rule now has one sentence: **a selected name's quantity is
`_target_qty(equity, weight, close)`, whatever it was yesterday.** That makes
the book's composition a function of (equity, weight, price) alone and not of
the path of previous rebalances, which is what "re-weight to target" means.
A held name's target is computed by **the same function, with the same
buffered denominator, as a fresh entry** -- deliberately, because any other
denominator would make `held == target` false even when nothing had drifted
and every rebalance would then trade for no reason. The difference is ordered
as a delta: a top-up is a buy of `target - held` (checked against §5.5's
don't-chase limit and §5.6's affordability like any other buy), a trim is a
sell of `held - target`, and a zero delta is not an order at all.

**Two consequences, both deliberate.** A position is no longer "entered whole
and exited whole", so a cost basis has to survive a partial fill -- it is an
**average** basis, pro-rata on a trim, never a FIFO lot queue (see
`_Position`). And a **partial** resize closes no round trip: `trades`,
`hit_rate`, `avg_win` and `avg_loss` stay per-position, entry to exit, which
is the unit §5.7's own "exit on removal at next rebalance" describes.

**The word "partial" is load-bearing, and an earlier draft of this paragraph
left it out.** A resize whose target is **zero shares** sells the whole
holding, so it closes the position and does count as a trade -- which is
correct accounting, not an exception to it. It happens whenever
`equity x weight` no longer buys one whole share, which a small portfolio
hits constantly: seven of the ten trades in the R1 note's ₹30,000 run are
resizes of exactly this kind, and `hit_rate` is computed over them. The
`FillReason` stays `RESIZE` rather than becoming `REMOVAL`: the entrant did
not drop the name, and `REMOVAL` means "dropped from the selection" in §5.7's
own words. Giving it two meanings is the defect `DeclineReason` exists to
avoid, one layer up.

This is what `clenow_momentum`'s ATR risk parity and `mom_regime`'s risk-off
scaling needed; both recompute a weight per rebalance for names they keep
holding, and `_refuse_reweight` raised on exactly that. It is gone, and
`test_a_rebalance_resizes_a_position_it_reselects` is M3a's
`test_a_rebalance_does_not_resize_a_position_it_reselects` inverted in place,
so the reversal is a visible test change rather than a silently changed
number.

**What a re-selection still does not carry is its exit triple.** A held
position keeps the `target`/`stop`/`exit_date` it was entered with, and a
re-selection naming different ones is discarded without a word. That
pre-dates this ruling -- M3a's `_refuse_reweight` compared weights only, so a
changed triple at an equal weight was already dropped -- and it is unreachable
from any entrant shipped so far, since every rebalance replica emits the
all-`None` shape. It is recorded in the measurement note as the one residual
silent discard, for whoever first ships an entrant that is both
triple-barriered and rebalanced.

**2. A queued order wins over a trigger on the same day, and takes the
open's price.** The queued order executes at the open, which is the first
price of the session -- nothing inside the bar can have happened before it --
and the engine agrees: `fill_at_session_open` fills queued orders at the
open, while `fire_trigger` fires on later ticks, and a sell that takes a
holding to zero deletes its exit plan (`fills.py`), so the trigger has
nothing left to fire. A gap-at-open stop or target fills at the open anyway
(`triggers.evaluate_open`), so this ordering changes the recorded *reason*
much more often than it changes the price.

**3. Open positions are not liquidated at `end`.** A forced exit at the last
bar would invent a trade the strategy never made and charge the portfolio
for it, understating CAGR for exactly the long-horizon entrants §5.7 cares
about. Open positions are marked to market in the equity curve and do not
count toward `trades`, `hit_rate`, `avg_win` or `avg_loss`.

**4. The trading calendar is the dates that have bars.** `TradingCalendar`
(`market_data/calendar/`) is loaded from a YAML ingest, not seeded by
migrations, so it is empty in a fresh database and would fall back to
"every weekday" -- which would put equity points on days with no prices. A
backtest can only transact on a day it has a bar for, so the calendar here
is the distinct `candles_daily.trade_date` values inside the window. The
window is refused below two of them: a single bar spans no return period.

**5. Cost drag holds the order sequence fixed.** `cost_drag` is (CAGR before
costs) - (CAGR after), and the "before" figure is a replay of the *same*
fills -- same dates, same instruments, same quantities -- priced at each
order's pre-slippage reference with zero charges. Letting the gross run
re-decide its own orders would mix the cost of frictions with the path
dependence of a different trade history, and cost drag exists to isolate the
first. **A backtest reporting zero cost drag with a non-zero trade count is
reporting that it forgot to apply costs.**

**6. An index is not tradeable, and that is a refusal, not a filter.** A
strategy may *read* an index series (`PointInTimeData.index_series`) -- §5.7's
`nifty50_bh` benchmark does exactly that -- but a `TargetPosition` naming one
is a bug in the entrant, and dropping it silently would leave the entrant's
remaining weights quietly wrong rather than wrong and visible. This is the
fifth guard site, alongside `trading/validation.py:87`, `trading/fills.py:138`,
`trading/watchlist.py:33` and `market_data/instruments/service.py:233`.

**7. A position is named by its company's listing on `end` (S-D).** When NSE
moves a company to a new ISIN, the old `instrument_id` stops printing bars
and the company trades on under a new one. Keyed by the id a strategy
emitted, a held position would then have no bar to sell on, ever: every
removal declines `NO_FILL_BAR` and the holding is carried at its pre-switch
close for the rest of the run. Measured before this ruling (2018-01-01 to
2026-12-04, at the book's own adjusted mark), such frozen holdings were
18.4 % of `nifty200_mom30`'s final equity and 20.2 % of `clenow_momentum`'s.
The 58.6 % and 75.3 % quoted in the ISIN-successions plan value the same
holdings at their raw last close, which overstates each by the inverse of
its split factor; the final-equity change is the truer size of the damage
(`nifty200_mom30`: 2.66 M before, 3.52 M after).

So `_rebalance` maps every emitted id to its chain's head **as of `end`**
(`chains.canonical_ids`), and positions, orders, fills and declines all carry
that head. Its one price read (`_bar`) is then the company's whole stitched
path, at the single `as_of` this module already reads at, and a re-selection
of the successor after a switch is a resize of the same position, not a
second one. **A fill or a decline is therefore reported under the head's id,
not the id the strategy emitted.** This uses a fact known only at `end`, which
is legitimate for the same reason the price path's `as_of` is: it is the
simulation's own bookkeeping, inside the window it was asked about, and it
never reaches a strategy, which sees only its own `PointInTimeData`. A
strategy that names two listings of one company on one day is refused, the
way an index is: the two would collide on one position.

----------------------------------------------------------------------------
Where `vectorbt` is, and where it cannot be
----------------------------------------------------------------------------

§5.4 names `vectorbt`, and it computes the three return-series statistics
here: `annualized()` (CAGR), `max_drawdown()` and `sharpe_ratio()`, over the
equity curve converted to `float64` at `numeric.py`'s boundary.

**It cannot own the fill simulation, and that is a composition fact rather
than a preference.** Three of this module's requirements close the door
together: §5.6 sizes a position as a fraction of *running* portfolio value,
so quantity is not known until the simulation has been run; the §3.x charge
on a fill depends on that quantity, so the cost is not known before it
either (`Portfolio.from_orders` would have to be handed `fixed_fees` it
cannot yet compute, or asked to size with `targetpercent` and then charged a
fee nobody computed); and money in this project is `Decimal` with explicit
`ROUND_HALF_UP`, which `float64` order accounting is not. §5.7's requirement
that an entrant run through "the same cost/slippage model" as the
paper-trading engine is the binding one, and it is satisfiable only by
calling the engine's own `Decimal` functions through `research/costs.py`. So
the ledger is `Decimal` and exact; `vectorbt` reads the curve it produces.

**`numeric.py` is the only `Decimal`/`float` boundary and this module is the
only caller of the *conversion* half of it.** (`costs.py` imports the same
module for `PRICE_SCALE` and `MONEY_SCALE`, which are schema scales rather
than a boundary crossing -- the two modules used to declare those literals
privately, three and four copies deep, and `numeric.py` already names the
column each comes from.) There are exactly **four** `to_float` call sites,
all in `_metrics`/`_statistics`, and they are the complete set of
`Decimal`-to-`float` conversions in this module: the equity curve (net and
gross, both through `_statistics`), the turnover ratio, and the per-trade
returns behind `hit_rate`/`avg_win`/`avg_loss`. A bare `float()` on a
`Decimal` anywhere else in this file is a bug, even though it would compute
the same number -- `to_float`'s `isinstance` check is the boundary's whole
value, and `grep to_float` has to find every conversion or the boundary is a
claim rather than a property. (The `float()` calls inside `_statistics` are
not conversions: they narrow `numpy.float64` statistics that are already
`float`s.) `from_float` has no call site here and must not acquire one for
symmetry: nothing downstream of `vectorbt` becomes money again.

**Cash here is a simulation variable, not a balance.** The project's rule
that cash is derived by summing `cash_ledger` and never stored is a rule
about portfolios; this module writes nothing -- no `cash_ledger` row, no
`Fill`, no lock, no migration -- and its `cash` is local arithmetic over a
hypothetical ₹10L (§5.7's per-entrant model portfolio). The only ORM objects
it constructs are transient `ExitPlan` instances, never added to a session,
built solely so that `triggers.evaluate_candle` can be reused instead of
reimplementing §4.3's gap rule and its stop-before-target ordering.

The clock is `end`/`start` as given; there is no wall-clock read anywhere in
this module, including in a default argument.
"""

import math
from bisect import bisect_right
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date
from decimal import ROUND_FLOOR, ROUND_HALF_UP, Decimal

import pandas as pd
import vectorbt  # noqa: F401  -- the import is what registers the `.vbt` accessor
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.candles.queries import Candle
from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.instruments.successions import (
    ActiveSuccession,
    ChainLink,
    active_successions,
)
from paperbull.market_data.sessions import AssetClass
from paperbull.research.chains import average_turnover, canonical_ids, chain_at, member_on
from paperbull.research.costs import slipped_price, trade_cost
from paperbull.research.numeric import MONEY_SCALE, PRICE_SCALE, to_float
from paperbull.research.pit import PointInTimeData, Since
from paperbull.research.strategy import RebalanceSchedule, Strategy, TargetPosition
from paperbull.trading.charges import ChargeRates
from paperbull.trading.enums import OrderSide, TriggerReason
from paperbull.trading.models import ExitPlan
from paperbull.trading.triggers import TriggerDecision, evaluate_candle
from paperbull.trading.validation import CASH_BUFFER

INITIAL_CASH = Decimal("1000000")
"""§5.7: "Every entrant runs its own live model portfolio (₹10L)."."""

DONT_CHASE_HEADROOM = Decimal("0.02")
"""§5.5: the don't-chase limit is "+2 % over reference"."""

TRADING_DAYS_PER_YEAR = 252
"""Annualisation is in **trading** days, not calendar days.

The equity curve has one point per trading day, so a year is ~252 points.
Annualising the same curve over 365 would inflate every CAGR by the ratio of
the exponents -- a 253-day backtest would report `total^(365/252)` instead of
`total` -- and `strategy_backtests.cagr` is compared directly against live
paper-trading results, which are measured the same way.
"""

_YEAR_FREQ = f"{TRADING_DAYS_PER_YEAR} days"
_FREQ = "1D"


@dataclass(frozen=True)
class BacktestResult:
    """§5.4's eight metrics, as ratios, plus the trade count that makes them
    readable.

    **The count is eight, not nine, and the ninth field is this type's own
    addition.** §5.4 names CAGR after costs (primary), max drawdown, Sharpe,
    hit rate, avg win, avg loss, turnover and cost drag. `trades` is not on
    that list and is not a ratio -- it is an `int` -- and it is here because
    `hit_rate=0.0` means two different things depending on it (see
    `score_curve`, which leans on exactly that). Attributing it to §5.4 would
    over-claim the spec in the one docstring a reader checks the spec against.

    **`avg_win` and `avg_loss` are return *fractions*, not rupee amounts**
    (Ruling 3 of this plan). §5.4 says only "avg win/loss"; as rupees they
    would be money, which this project forbids as `float`, and reporting them
    as money would drag this whole type into `Decimal` and defeat
    `numeric.py`'s single boundary. As mean per-trade returns they are ratios
    like every other field here, and more useful: comparable across position
    sizes and across entrants with different capital. `avg_loss` keeps its
    sign and is therefore negative; both are `0.0` when no trade of that kind
    closed.

    `max_drawdown` is a positive magnitude (`0.25` is §5.7's -25% champion
    constraint). `sharpe` is `0.0` rather than `inf` or `nan` for a curve
    with no variance, so the record stays serialisable into
    `strategy_backtests`. `cost_drag` is (CAGR before costs) - (CAGR after)
    and is the field that makes the cost model auditable from outside: zero
    drag alongside a non-zero `trades` means costs were not applied.
    `trades` counts **closed** round trips; open positions at `end` are
    marked to market but never forced shut (see the module docstring).
    """

    cagr_after_costs: float
    max_drawdown: float
    sharpe: float
    hit_rate: float
    avg_win: float
    avg_loss: float
    turnover: float
    cost_drag: float
    trades: int


class FillReason:
    """Why the backtester placed an order.

    Exit reasons reuse `TriggerReason`'s own values so a backtest fill and an
    engine fill describe the same event with the same word.
    """

    ENTRY = "entry"
    REMOVAL = "removal"
    RESIZE = "resize"
    """A re-weight of a name the rebalance **kept in its selection**: a
    top-up, a trim, or a sale of the whole holding when the target no longer
    reaches one share.

    Distinct from `ENTRY` and `REMOVAL` so the turnover Ruling 1's reversal
    added is identifiable in `BacktestRun.fills` rather than mixed into the
    basket's own churn -- which is the whole quantity
    `docs/superpowers/notes/2026-11-19-r1-measurement.md` measures.

    **It is not a synonym for "partial", and a reader must not use it as
    one.** A `RESIZE` whose target is zero shares is a full exit and closes a
    round trip; `_Position` says why that is correct accounting. `REMOVAL`
    was rejected for that case because §5.7 defines removal as being dropped
    from the selection, and this name was not -- a label that meant both
    would be the same defect `DeclineReason` exists to avoid. To separate
    them in a query, pair the reason with the quantity: a `RESIZE` that
    equals the whole holding is the liquidating kind, and
    `DeclineReason.BELOW_ONE_SHARE` is recorded alongside it.
    """


class DeclineReason:
    """Why the simulation did **not** take an order the entrant asked for.

    §5.6's clause is *"bought at next open if within the don't-chase limit
    and cash is available; otherwise logged `not_taken` **with reason**"*.
    The three words after `not_taken` are the whole point of this class:
    **six** distinct rules can refuse an entrant's instruction, and until M3c
    they all produced the identical observable -- a position that silently
    was not there. **Collapsing them is the defect, not the absence of a
    list**, and `test_every_decline_reason_is_a_distinct_value` is the only
    thing that can see a collapse: every other test in the suite compares
    against these constants *by name*, so two of them sharing a value moves
    the expectation along with the value. That test asserts the whole
    name-to-string mapping, so it also fails when a **seventh** reason is
    added without being listed there -- which is how this class grew from
    five to six with the suite green.

    This is not a tidiness concern. M3c's R1 measurement
    (`docs/superpowers/notes/2026-11-19-r1-measurement.md`) found
    `nifty200_mom30` running as a **25-name** replica of a top-30 index by
    its last rebalance: five names left at each rebalance and only four,
    three and three of their replacements were affordable, because a book
    that could not trim its winners had no cash to buy with. Every one of
    those shortfalls was a `CASH` decline, and the only field that moved was
    a CAGR that still looked entirely plausible. An operator reading that
    figure had nothing to read it against.

    The six reasons, and where each is decided:

    - `NO_SIGNAL_BAR` -- `plan_rebalance`: the instrument has no bar on the
      rebalance day, so there is no price to size a target against. A new
      name is not entered; a held one keeps the quantity it has.
    - `BELOW_ONE_SHARE` -- `plan_rebalance`: the target weight buys **zero whole
      shares** at that price. One share costs more than the weight allows,
      which is a real outcome for a small portfolio and is indistinguishable,
      in every other field, from an entrant that selected nothing.
    - `NO_FILL_BAR` -- `_execute`: the order was queued for the next open and
      the instrument printed no bar that day.
    - `DONT_CHASE` -- `_execute`: §5.5's +2% cap. The open was above the
      limit, so the buy is not taken at all.
    - `CASH` -- `_execute`: §5.6's affordability rule. An unaffordable buy is
      declined whole, never part-filled.
    - `SUPERSEDED_BY_TRIGGER` -- `_net_day_orders`: a queued **resize** lost
      to a target, stop or exit-date trigger on the same bar, which closed
      the whole position instead. See below.

    **Netting is a decline only in the one case where something the entrant
    asked for did not happen, and that case did not exist until M3c.** M3a's
    Ruling 2 ("a queued order wins") could not discard an instruction: a
    queued removal and a trigger exit the position in the same direction, and
    a queued entry implies a flat position with no trigger to collide with.
    Reversing Ruling 1 created the first queued order that can *oppose* a
    trigger, and the precedence had to change with it -- `_net_day_orders`
    now lets the trigger win, because adding to a position whose stop has
    fired is the opposite of what the entrant asked for.

    So the earlier blanket claim that "netting is not a decline" is retained
    only for entries and removals. A **top-up or a partial trim** that loses
    to a trigger is recorded: the book ends flat where the entrant wanted it
    held at a size. A **resize to zero shares** is not: it wanted the
    position closed and the trigger closed it.
    """

    NO_SIGNAL_BAR = "no_signal_bar"
    BELOW_ONE_SHARE = "below_one_share"
    NO_FILL_BAR = "no_fill_bar"
    DONT_CHASE = "dont_chase"
    CASH = "cash"
    SUPERSEDED_BY_TRIGGER = "superseded_by_trigger"


@dataclass(frozen=True)
class Fill:
    """One simulated fill. Money is `Decimal`, as everywhere else."""

    trade_date: date
    instrument_id: int
    side: str
    qty: Decimal
    price: Decimal
    charge: Decimal
    reason: str


@dataclass(frozen=True)
class Decline:
    """One instruction the simulation did not carry out, and which rule
    refused it. See `DeclineReason`.

    `qty` is the shares the order wanted, and it is **`None` exactly when
    there was no price to size it against** -- the `NO_SIGNAL_BAR` case,
    where the quantity is not merely zero but unknowable. A `Decimal(0)`
    there would be a different claim from the one the simulation can make.

    `held` is the holding **at the moment of the refusal**, and nothing
    more. It is here because it makes a decline readable without replaying
    the run: `held == 0` is a name the entrant selected and the book does not
    have, which is the basket-decay signal.

    **`held > 0` does NOT mean "the book holds the right name in the wrong
    size", and this docstring said that it did.** `held` records the holding
    *before* the refusal, not the state afterwards, and the two come apart
    for two of the six reasons:

    - `BELOW_ONE_SHARE` with `held > 0` -- the target is zero shares, so the
      holding is **sold** in the same rebalance. The book ends **flat**.
      (Measured: all seven of these in the R1 note's ₹30,000 run end flat.)
    - `SUPERSEDED_BY_TRIGGER` -- the trigger that displaced the resize closed
      the whole position. The book ends **flat**.
    - `CASH`, `DONT_CHASE`, `NO_SIGNAL_BAR` with `held > 0` -- the re-weight
      did not happen and nothing else touched the position, so the book does
      keep the right name in a stale size.

    So **`held` must be read with the reason, never alone.** A query for
    "names this entrant could not hold" is `held == 0`; a query for "names
    held in the wrong size" is `held > 0` **and** a reason in `CASH`,
    `DONT_CHASE`, `NO_SIGNAL_BAR`. `held` alone answers neither, and a bare
    count answers nothing.

    `trade_date` is the day the refusal happened, which is the **rebalance**
    day for the two reasons decided in `plan_rebalance` and the **fill** day for
    the three decided in `_execute` and the one in `_net_day_orders`. A
    declined entry therefore sits one trading day after the selection that
    wanted it, like the fill it did not become.
    """

    trade_date: date
    instrument_id: int
    qty: Decimal | None
    held: Decimal
    reason: str


@dataclass(frozen=True)
class BacktestRun:
    """`BacktestResult` plus the series and the records §5.4's metrics are
    computed from.

    `run_backtest` returns only the result, because that is the interface
    §5.4 specifies. This richer sibling exists for three reasons, all of them
    concrete: the equity curve is what §5.7's Arena leaderboard overlays
    against Nifty 50 and what `strategy_backtests.equity_curve_ref` stores,
    the fill list is what makes the cost model and the one-order-per-day rule
    assertable from a test, and `declines` is **the only place the simulated
    book can be compared against the book the entrant actually asked for**.
    Recovering any of them by re-running the simulation would be a second
    code path that could disagree with this one.

    **A non-empty `declines` is not an error, and an empty one is a real
    claim.** Every decline is a rule in §5.5 or §5.6 doing its job; what the
    list buys is that the resulting divergence is legible instead of
    invisible. Conversely `declines == ()` says every instruction the entrant
    issued was carried out, which is the statement M3c's reversal of Ruling 1
    turned from false into true for `nifty200_mom30` -- see `DeclineReason`.
    """

    result: BacktestResult
    equity_curve: tuple[tuple[date, Decimal], ...]
    fills: tuple[Fill, ...]
    declines: tuple[Decline, ...]


async def run_backtest(
    session: AsyncSession,
    strategy: Strategy,
    *,
    start: date,
    end: date,
    rates: ChargeRates,
    initial_cash: Decimal = INITIAL_CASH,
) -> BacktestResult:
    """§5.4's metrics for `strategy` over `[start, end]`, after costs.

    Read-only: no row is written, no lock taken. `end` is the single `as_of`
    the simulation's price path is read at; the strategy itself sees a fresh
    `PointInTimeData` per rebalance date. See the module docstring for why
    those are different reads and what goes wrong when they are not.
    """
    return (
        await run_simulation(
            session, strategy, start=start, end=end, rates=rates, initial_cash=initial_cash
        )
    ).result


async def run_simulation(
    session: AsyncSession,
    strategy: Strategy,
    *,
    start: date,
    end: date,
    rates: ChargeRates,
    initial_cash: Decimal = INITIAL_CASH,
) -> BacktestRun:
    """`run_backtest`, plus the equity curve and the fill list it was computed
    from. One simulation, two views -- see `BacktestRun`."""
    days = await _trading_days(session, start, end)
    if len(days) < 2:
        raise ValueError(
            f"a backtest needs at least two trading days of candles in "
            f"[{start}, {end}]; found {len(days)}"
        )
    simulation = _Simulation(session, strategy, days=days, rates=rates, initial_cash=initial_cash)
    return await simulation.run()


def score_curve(curve: Sequence[tuple[date, Decimal]]) -> BacktestResult:
    """§5.4's return-series metrics for a bare equity (or index) curve.

    **This exists so §5.7's benchmark is scored by the same arithmetic as the
    entrants rather than by a second implementation of CAGR.** `nifty50_bh`
    reads `index:nifty_50` as a return series and emits no `TargetPosition`
    -- an index is not tradeable -- so it has no portfolio to simulate and
    `run_backtest` would score it, correctly but uselessly, as a book that
    never traded. Scoring its *series* through this function puts the
    benchmark and every entrant in the same type, in the same column of
    §5.7's leaderboard, computed by the same code. `_metrics` calls this too,
    for exactly that reason: there is one scorer, not two that agree today.

    `curve` is the shape `BacktestRun.equity_curve` already has -- one
    `(date, value)` per trading day, chronological -- so an entrant's
    portfolio curve and an index level series are the same argument.

    **Six of the nine fields are structurally zero, not unmeasured.** A
    buy-and-hold index reference executes no trades, so it pays no charges
    and suffers no drag: `trades=0`, `cost_drag=0.0`, `turnover=0.0`,
    `hit_rate=0.0`, `avg_win=0.0` and `avg_loss=0.0` are the **correct
    readings** for it, not placeholders someone still has to fill in. They
    can never be non-zero from this function, and a caller must not read
    them as "we did not compute this".

    That is also why this returns the full `BacktestResult` rather than a
    narrow three-field type, which was the live question: the nine-field
    record is **self-disambiguating**, because `trades` is one of the nine.
    `hit_rate=0.0` with `trades=0` means "nothing closed"; `hit_rate=0.0`
    with `trades=5` means "five closed and all lost". A caller already has to
    read `trades` to interpret `hit_rate` for an *entrant* -- see
    `BacktestResult`'s own docstring -- so this function adds no ambiguity
    that was not already there, and it buys one type across the leaderboard
    and no special case in the renderer.

    Raises `ValueError` below two points, like `run_simulation`: one value
    spans no return period. It also raises on a **non-positive** value, and
    that guard is here rather than left to `_statistics` because this is the
    public entry point M3c is told to hand an arbitrary `market_series` curve
    -- i.e. rows parsed from an `ind_close_all_*.csv`. Unguarded, a `0`
    anywhere in the curve raises a bare `ZeroDivisionError: float division by
    zero` out of the return series with no indication of which series or
    which date, and a **negative** value is quieter and worse: it returns a
    `max_drawdown` of `1.5` for a 1000 -> -500 curve, outside the 0-1 range
    §5.7's champion gate reads as a percentage. Neither is reachable from
    `run_simulation` -- initial cash is positive and the affordability check
    forbids an overdraw -- which is exactly why the refusal belongs to the
    function that *is* reachable from a CSV.
    """
    if len(curve) < 2:
        raise ValueError(f"scoring a curve needs at least two trading days; got {len(curve)}")
    for day, value in curve:
        if value <= 0:
            raise ValueError(
                f"scoring a curve needs every value positive; got {value} on {day}: "
                f"a zero divides the return series and a negative one reports a "
                f"drawdown outside 0-1"
            )
    cagr, drawdown, sharpe = _statistics(
        [day for day, _value in curve], [value for _day, value in curve]
    )
    return BacktestResult(
        cagr_after_costs=cagr,
        max_drawdown=drawdown,
        sharpe=sharpe,
        hit_rate=0.0,
        avg_win=0.0,
        avg_loss=0.0,
        turnover=0.0,
        cost_drag=0.0,
        trades=0,
    )


async def _trading_days(session: AsyncSession, start: date, end: date) -> list[date]:
    """The window's trading days: the dates that have a daily bar.

    See Ruling 4 in the module docstring for why this is not
    `TradingCalendar`. `end` bounds it, so a bar after the window cannot
    reach the equity curve even before `candles_since` fences it again.
    """
    rows = await session.scalars(
        select(CandleDaily.trade_date)
        .where(CandleDaily.trade_date >= start, CandleDaily.trade_date <= end)
        .distinct()
        .order_by(CandleDaily.trade_date)
    )
    return list(rows)


def rebalance_bucket(day: date, schedule: RebalanceSchedule) -> tuple[int, int]:
    """The period `day` belongs to under `schedule`.

    A day is a rebalance day when it is the first trading day of its bucket
    *inside the window*, which makes the window's own first day a rebalance
    day too -- a monthly entrant starting mid-month must not sit out until
    the next month. Buckets, rather than a day count, are why a semiannual
    entrant rebalances twice in a calendar year however many trading days
    that year happens to hold.

    **An unrecognised schedule raises, and the final branch is explicit
    rather than a fall-through, because the comparisons are `is`.**
    `RebalanceSchedule` is a `StrEnum`, so a plain `"daily"` is `==` a member
    and `is` none of them: it used to match no branch and fall through to the
    semiannual return, which is the **least frequent** cadence and therefore
    the flattering direction -- fewer trades, less cost drag, a better figure
    for a strategy nobody wrote. M3c's Arena runner loading `rebalance` from a
    registry row or a config file is exactly how a raw string arrives. Every
    sibling refusal in this package raises on an unknown value (`trade_cost`
    and `apply_slippage` on `side`, `align_to_tick` on `direction`,
    `_check_exit_shape` on a partial triple, `_execute` on a sell larger than
    the holding); this is now consistent with them instead of being the one
    silent default.
    """
    if schedule is RebalanceSchedule.DAILY:
        return (day.toordinal(), 0)
    if schedule is RebalanceSchedule.WEEKLY:
        iso = day.isocalendar()
        return (iso.year, iso.week)
    if schedule is RebalanceSchedule.MONTHLY:
        return (day.year, day.month)
    if schedule is RebalanceSchedule.QUARTERLY:
        return (day.year, (day.month - 1) // 3)
    if schedule is RebalanceSchedule.SEMIANNUAL:
        return (day.year, (day.month - 1) // 6)
    raise ValueError(
        f"unknown rebalance schedule {schedule!r}: it must be a RebalanceSchedule "
        f"member, not an equal-valued string -- these comparisons are by identity"
    )


def _check_exit_shape(position: TargetPosition) -> None:
    """§5.7 defines two `TargetPosition` shapes: all three exits, or none.

    `TargetPosition` accepts a mixed shape and nothing in the type rejects it
    -- `TargetPosition(instrument_id=1, weight=Decimal("0.1"),
    target=Decimal("100"))` with `stop` and `exit_date` left `None` is
    neither a rebalance position (which "exits on removal at next rebalance")
    nor a triple-barrier one. It is refused here rather than coerced into
    either, because a partial set has no defined meaning: a target with no
    stop is an unbounded downside that §5.1's labelling never produces, and
    guessing which half the author meant would make a typo in an entrant
    invisible in a figure that selects what the product recommends.
    """
    present = {
        "target": position.target is not None,
        "stop": position.stop is not None,
        "exit_date": position.exit_date is not None,
    }
    if any(present.values()) and not all(present.values()):
        missing = sorted(name for name, is_set in present.items() if not is_set)
        given = sorted(name for name, is_set in present.items() if is_set)
        raise ValueError(
            f"TargetPosition for instrument {position.instrument_id} sets "
            f"{given} but not {missing}: §5.7 allows all three exits or none "
            f"(a rebalance position exits on removal at the next rebalance)"
        )


@dataclass(frozen=True)
class PlannedOrder:
    """One order a rebalance wants, before anything decides whether it fills.

    `plan_rebalance` produces these; the backtester turns each into its
    `_Order` for the next session's open, and the live model-portfolio runner
    (M3e Task 6) into a pending signal. Neither may re-derive a quantity,
    label or limit: that is the point of the one planner.

    - `limit` is §5.5's don't-chase cap on a buy, `None` on a sell.
    - `reference_close` is the signal-day close the order was sized against;
      `None` on a removal, which is sized against the holding, not a price.
    - `whole_position` is set on every sell that means to close the holding:
      a **removal**, and a RESIZE down to zero shares. It sells whatever is
      held when it fills. In the backtester nothing changes the holding
      between signal and fill (a removal wins over a trigger, and a
      liquidating resize that meets a trigger is dropped in its favour,
      `_net_day_orders`), so the quantity is the same either way; live, a
      bonus or split between signal and fill does change it, and a rescaled
      fixed quantity (5 shares through a 3:2 bonus is 7.5, against 7 held)
      would leave a share behind or oversell.
    - `liquidates` is set on a RESIZE sell whose target is zero shares (M3c
      Ruling 23: the entrant still selected the name, so it is not a
      REMOVAL). `_net_day_orders` reads it.
    - `target`/`stop`/`exit_date` ride only on an order that opens a
      position (an ENTRY); a top-up keeps the plan the holding was entered
      with. They are this type's addition to the plan's field list (M3e
      Task 1 ruling T1-R3), carried because the backtester needs them for a
      triple-barrier entrant. **They are not where the live runner refuses
      an exit triple** (plan R-H): the triple is dropped here on a top-up,
      a trim and every decline, so the runner checks `select`'s
      `TargetPosition`s before calling `plan_rebalance`, never these orders.
    """

    instrument_id: int
    side: str
    qty: Decimal
    reason: str
    limit: Decimal | None
    reference_close: Decimal | None
    whole_position: bool = False
    liquidates: bool = False
    target: Decimal | None = None
    stop: Decimal | None = None
    exit_date: date | None = None


@dataclass(frozen=True)
class RebalancePlan:
    """`plan_rebalance`'s answer: the orders, and the two refusals decided at
    signal time (`NO_SIGNAL_BAR`, `BELOW_ONE_SHARE`), each dated the rebalance
    day. The other four `DeclineReason`s are decided when an order meets a
    fill bar, which the planner never sees."""

    orders: tuple[PlannedOrder, ...]
    declines: tuple[Decline, ...]


def plan_rebalance(
    *,
    day: date,
    targets: Sequence[TargetPosition],
    held: Mapping[int, Decimal],
    closes: Mapping[int, Decimal | None],
    equity: Decimal,
) -> RebalancePlan:
    """Turn one rebalance's selection into orders and signal-time declines. Pure.

    **This is Ruling 1 after M3c reversed it, and the one place it lives**
    (M3e Task 1 extracted it from `_Simulation._rebalance` so the backtester
    and the live runner cannot drift):

    - a held name absent from `targets` is a **REMOVAL** of the whole
      holding, first, in `held`'s order;
    - every target, in `targets`' order, is sized to
      `_target_qty(equity, weight, close)` and the **difference** against
      what is held becomes the order: an ENTRY if nothing is held, a RESIZE
      buy (top-up) or sell (trim) otherwise, nothing at all if already at
      target;
    - no close (`closes[id] is None`) is `NO_SIGNAL_BAR` with `qty None`: a
      new name is not entered and a held one keeps its quantity;
    - a target of zero shares is `BELOW_ONE_SHARE` whether or not anything is
      held, and a holding is then sold as a RESIZE that `liquidates` (and is
      `whole_position`, like a removal), never a REMOVAL (M3c Ruling 23).

    The caller names everything in one key space -- the backtester's chain
    heads, the live book's instrument ids -- and owns the async checks this
    function cannot make (`_refuse_if_index`, the one-company collision).
    `closes` must carry every target, with `None` for "no bar"; `held` only
    positive quantities. `equity` is the book's value after the day's fills
    (sizing before them is the divergence M3e Task 6 names).
    """
    seen: set[int] = set()
    for target in targets:
        _check_exit_shape(target)
        if target.instrument_id in seen:
            raise ValueError(
                f"instrument {target.instrument_id} is selected more than once in one "
                f"rebalance: a selection names each position once"
            )
        seen.add(target.instrument_id)
        if target.instrument_id not in closes:
            raise ValueError(
                f"instrument {target.instrument_id} has no close entry: pass None for "
                f"'no bar on the signal day', never omit it"
            )
    for instrument_id, qty in held.items():
        if qty <= 0:
            raise ValueError(
                f"instrument {instrument_id} is held at {qty}: a long-only book holds "
                f"positive quantities only"
            )

    orders: list[PlannedOrder] = [
        PlannedOrder(
            instrument_id=instrument_id,
            side=OrderSide.SELL,
            qty=qty,
            reason=FillReason.REMOVAL,
            limit=None,  # the don't-chase cap is a buyer's rule
            reference_close=None,
            whole_position=True,
        )
        for instrument_id, qty in held.items()
        if instrument_id not in seen
    ]
    declines: list[Decline] = []
    for target in targets:
        instrument_id = target.instrument_id
        holding = held.get(instrument_id, Decimal(0))
        close = closes[instrument_id]
        if close is None:
            # No price on the signal day: nothing to size against, so a new
            # name is not entered and a held one keeps the quantity it has
            # rather than being re-weighted against a stale price. The
            # quantity wanted is not zero here, it is unknown.
            declines.append(
                Decline(
                    trade_date=day,
                    instrument_id=instrument_id,
                    qty=None,
                    held=holding,
                    reason=DeclineReason.NO_SIGNAL_BAR,
                )
            )
            continue
        wanted_qty = _target_qty(equity, target.weight, close)
        delta = wanted_qty - holding
        if wanted_qty == 0:
            # **The weight does not reach one whole share at this price, and
            # that is one condition with two outcomes.** Nothing is held:
            # nothing can be ordered. Something is held: it is sold below,
            # because a target of zero shares is a target. Both are recorded,
            # because in both the entrant asked for a position and the book
            # ends without one -- `held` is what tells a reader which
            # happened, and without the second the query "names this entrant
            # selected and could not hold" misses every name it had already
            # bought.
            declines.append(
                Decline(
                    trade_date=day,
                    instrument_id=instrument_id,
                    qty=Decimal(0),
                    held=holding,
                    reason=DeclineReason.BELOW_ONE_SHARE,
                )
            )
        if delta == 0:
            continue  # already at target: a rebalance that trades nothing
        if delta < 0:
            orders.append(
                PlannedOrder(
                    instrument_id=instrument_id,
                    side=OrderSide.SELL,
                    qty=-delta,
                    reason=FillReason.RESIZE,
                    limit=None,  # the don't-chase cap is a buyer's rule
                    reference_close=close,
                    liquidates=wanted_qty == 0,
                    # A resize to zero closes the holding, like a removal,
                    # so it sells whatever is held at the fill (M3e F2).
                    whole_position=wanted_qty == 0,
                )
            )
            continue
        opens = holding == 0
        orders.append(
            PlannedOrder(
                instrument_id=instrument_id,
                side=OrderSide.BUY,
                qty=delta,
                reason=FillReason.ENTRY if opens else FillReason.RESIZE,
                # §5.5: the limit is +2% over the *reference close of t*.
                limit=_dont_chase_limit(close),
                reference_close=close,
                # The exit triple rides only on an order that *opens* a
                # position; a top-up into a held one keeps the plan it was
                # entered with (see Ruling 1's last paragraph).
                target=target.target if opens else None,
                stop=target.stop if opens else None,
                exit_date=target.exit_date if opens else None,
            )
        )
    return RebalancePlan(orders=tuple(orders), declines=tuple(declines))


@dataclass(frozen=True)
class _Order:
    """One netted order, carrying its pre-slippage reference rather than a
    final price -- which is what lets the same order be priced twice, once
    with slippage and charges and once with neither, for `cost_drag`
    (Ruling 5).

    `reference is None` means **fill at the day's open**: the order was
    decided on the previous trading day and is §5.4's "entry at next open"
    (or the matching exit on removal). A trigger instead carries the price
    §4.3 says it fills at. `limit` is §5.5's don't-chase cap, checked against
    that open; it is `None` for a sell, which has no cap to exceed.

    The exit triple rides on the order because the position it opens does not
    exist yet, and `_execute` is where it comes into being.
    """

    instrument_id: int
    side: str
    qty: Decimal
    reference: Decimal | None
    limit: Decimal | None
    slips: bool
    reason: str
    target: Decimal | None = None
    stop: Decimal | None = None
    exit_date: date | None = None
    # Whether this order takes the holding to zero. Only a RESIZE sets it,
    # and only `_net_day_orders` reads it: a resize that liquidates wants
    # what a trigger would do anyway, so losing to one carries out its
    # instruction rather than refusing it.
    liquidates: bool = False
    # Whether `qty` is advisory and the order sells **whatever is held when
    # it executes**. Every trigger sets it, because §4.2 and §4.3 close the
    # whole position rather than a stated quantity -- `qty` is still carried
    # so a reader of the order (and `_net_day_orders`' pairing arithmetic)
    # sees the holding it was built against. A queued REMOVAL sets it too,
    # and so does a RESIZE down to zero shares (`PlannedOrder.whole_position`,
    # M3e Task 1), which changes no quantity here: a removal wins over a
    # same-day trigger and a liquidating resize loses to one outright, so
    # nothing alters the holding between its signal and its fill.
    #
    # **It changes nothing for a stop or a target and is required for an
    # exit date**, which is the whole reason it exists. Nothing can alter a
    # holding between `_triggers` and `_execute` *except* a queued buy for
    # the same instrument, and only an exit-date trigger is now allowed to
    # share a day with one (see `_net_day_orders`). Setting it on all three
    # rather than on that one case is deliberate: the invariant "a trigger
    # closes the whole position" is then true in the code and not only in
    # the ordering that currently protects it.
    whole_position: bool = False


def _net_day_orders(
    queued: Mapping[int, _Order], triggered: Mapping[int, _Order]
) -> tuple[list[_Order], list[_Order]]:
    """At most **one** order per instrument per day. Returns `(orders,
    suppressed_resizes)`.

    **`research/costs.py`'s `dp_applies = (side == SELL)` depends on this
    function.** That ruling is exact only while no instrument sells twice in
    a day; `candles_daily`'s composite primary key guarantees one *bar* per
    instrument per day and says nothing about orders. A queued rebalance
    removal and a stop firing on the same bar are two same-day sells, and the
    depository charge would be collected twice where the engine collects it
    once.

    A queued **entry or removal** wins, and keeps the open's price: it
    executes at the session open, before anything inside the bar (Ruling 2).
    Sells are returned before buys so that the day's proceeds can fund the
    day's purchases, which is both what a real rebalance does and what the
    engine's own open sweep does.

    **A queued RESIZE no longer wins automatically, and that is M3c's ruling
    rather than a change to M3a's.** Ruling 2 was decided when a queued order
    could only be an entry or a removal: a removal and a stop exit the
    position in the same direction, and an entry implies a flat position with
    no stop to breach, so "the queued order wins" could not contradict a risk
    control. Reversing Ruling 1 created the first queued order that *opposes*
    a trigger, and a plain merge let it win silently -- a stop breached on a
    top-up day was overwritten and the simulation bought **more** shares into
    the breach.

    **The three trigger kinds are NOT ruled together, and the reason is
    §4.3's clock rather than the end state.** An earlier version of this
    docstring argued that a target, a stop and an exit date each close the
    whole position, so a resize's premise is false in all three. True of the
    *end state*, and the end state is the only thing that matches:

        | Stop-loss | LTP <= stop ... if session opens below stop, at open |
        | Target    | LTP >= target ... if session opens above, at open    |
        | Exit date | 15:20 IST on last trading day <= exit date           |

    A stop or a target **can fire at the open**, so it contends with a queued
    order for the same instant and one of them has to lose. An exit date
    fires at **15:20** -- `_triggers` prices it at `bar.close` for exactly
    that reason -- so live, a queued buy fills at 09:15 and the exit-date
    sell fills at 15:20: **two fills, two charge sets, four hours apart.**
    Suppressing the buy there would record a refusal that never happened and
    understate turnover and cost drag, which are two of §5.4's deciding
    metrics and the pair this module reversed Ruling 1 to stop understating.

    So, by trigger kind and by direction:

    - **stop or target, any resize** -- the trigger wins, the resize is
      suppressed and returned for the caller to record.
    - **exit date + a resize BUY** -- **both execute**, buy first. The pair
      is the one exception to "one order per instrument per day", and it is
      safe for the reason that rule exists: `costs.py`'s
      `dp_applies = (side == SELL)` needs at most one **sell** per instrument
      per day, and one buy plus one sell is one sell.
    - **exit date + a resize SELL (a trim)** -- the trim is suppressed. Two
      sells of one instrument on one day *would* break `dp_applies`, so the
      ₹15.34 depository charge would be collected twice where the engine
      collects it once. **This is a known divergence from the live engine,
      not a faithful reading of it**: live, the trim fills at the open and
      pays DP, and the 15:20 exit pays everything except DP. Honouring that
      needs `costs.py`'s DP rule to become stateful, which is a change to a
      neighbouring module's own ruling and is not in this task; the
      divergence costs one trim's turnover on a day no entrant shipped so far
      can reach, and it is recorded rather than silent.

    **The pair is ordered buy-then-sell, and the exit-date sell resolves its
    quantity at execution time** (`_Order.whole_position`). Without the
    ordering the sell would close the position before the buy existed;
    without the resolution the sell would carry the pre-top-up holding and
    leave a residue that §4.3 says must be closed. Across *different*
    instruments sells still come before buys, so the day's proceeds fund the
    day's purchases.

    A resize to **zero shares** that loses to a trigger is not returned: it
    wanted the position closed and the trigger closed it, so nothing the
    entrant asked for went uncarried-out.
    """
    merged = dict(triggered)
    paired: dict[int, _Order] = {}
    suppressed: list[_Order] = []
    for instrument_id, order in queued.items():
        trigger = triggered.get(instrument_id)
        if trigger is None or order.reason != FillReason.RESIZE:
            merged[instrument_id] = order  # Ruling 2, for entries and removals
            continue
        if trigger.reason == TriggerReason.EXIT_DATE and order.side == OrderSide.BUY:
            paired[instrument_id] = order  # 09:15 buy, then the 15:20 sell
            continue
        if not order.liquidates:
            suppressed.append(order)
    ordered = sorted(
        (
            order
            for instrument_id, order in merged.items()
            if order.side == OrderSide.SELL and instrument_id not in paired
        ),
        key=lambda order: order.instrument_id,
    )
    for instrument_id in sorted(paired):
        ordered.append(paired[instrument_id])
        ordered.append(merged[instrument_id])
    ordered.extend(
        sorted(
            (
                order
                for instrument_id, order in merged.items()
                if order.side == OrderSide.BUY and instrument_id not in paired
            ),
            key=lambda order: order.instrument_id,
        )
    )
    return ordered, suppressed


@dataclass
class _Position:
    """A held position, carrying an **average** cost basis, not lots.

    Ruling 1's reversal means a position can be topped up and trimmed between
    its entry and its removal, so `paid` is no longer "cash out at entry": it
    is the cash the *currently held* `qty` cost, charges included, and
    `paid / qty` is the average rupee-per-share basis.

    **The alternative was a FIFO lot queue, and it was rejected rather than
    skipped.** Lots would let a trim realise the gain or loss of specific
    shares, which matters for tax reporting and matters not at all for §5.4's
    metrics: none of CAGR, drawdown, Sharpe, turnover or cost drag reads a
    per-share basis, and the four trade-shaped fields (`trades`, `hit_rate`,
    `avg_win`, `avg_loss`) are per *position* -- entry to removal -- which is
    the unit §5.7 defines when it says a rebalance strategy "exits on removal
    at next rebalance". A queue would add a data structure, a selection
    policy and a second definition of "a trade" to compute figures nothing
    reports.

    So the arithmetic is: a top-up adds its cash out to `paid` and its
    quantity to `qty`; a partial sell removes `paid x sold / qty`, which
    leaves `paid / qty` **unchanged** -- the shares sold cost what the held
    ones cost, because they are indistinguishable by construction -- and
    realises nothing; the sell that takes `qty` to zero reports its return
    against whatever `paid` is left. A position that is never resized has
    exactly M3a's accounting, so no existing figure moves for the entrants
    that do not re-weight.

    **`paid` includes charges and the engine's `holdings.avg_cost` excludes
    them. That is a deliberate divergence, and it is recorded here because
    §5.4 makes backtest-versus-live the deciding comparison.**
    `trading/fills.py` states its own rule in its first bullet: *"`avg_cost`
    is the weighted mean of fill prices. Charges are not folded into the cost
    basis; they live in the ledger"*, and its `realised_pnl` is
    `(price - avg_cost) x qty` minus that sell's own charges -- so the engine
    deliberately leaves **buy-side** charges out of realised P&L, having
    already taken them from cash on the day they were paid.

    This module needs a different quantity. `avg_win` and `avg_loss` are
    documented as per-trade *return fractions* and §5.4's primary metric is
    CAGR **after costs**, so a basis excluding the entry charge would report
    a return net of the exit charge and gross of the entry one -- neither the
    engine's P&L split nor an after-cost return. Including it makes the
    fraction a true round-trip return.

    **The divergence touches three fields and no money.** `trades` is
    unaffected, the cash path is identical (it is the ledger arithmetic, not
    this basis, that moves cash), and the equity curve, CAGR, drawdown,
    Sharpe, turnover and cost drag never read `paid`. Only `hit_rate`,
    `avg_win` and `avg_loss` do. The size is the buy-side charge rate, about
    **0.12% of the fill price** at the seeded rates: measured on
    `test_a_resized_position_reports_its_round_trip_on_an_average_basis`'s
    rising leg, the basis differs by **₹0.12 on a ₹101.06 share** and the
    reported round-trip return by **0.267 percentage points** (1.24980
    against the engine basis's 1.25247). At a ₹1,000 share it is ~₹1.2.
    A reader comparing this module's `avg_win` against a live `realised_pnl`
    per trade should expect that gap and not read it as a defect.
    """

    qty: Decimal
    entry_date: date
    paid: Decimal  # cash out for the held qty, charges included
    exit_date: date | None
    plan: ExitPlan  # transient, never added to a session


class _Simulation:
    """One walk of the window, day by day. Not reusable; `run` is called once."""

    def __init__(
        self,
        session: AsyncSession,
        strategy: Strategy,
        *,
        days: Sequence[date],
        rates: ChargeRates,
        initial_cash: Decimal,
    ) -> None:
        self._session = session
        self._strategy = strategy
        self._days = list(days)
        self._rates = rates
        self._initial_cash = initial_cash
        # The one `as_of` the simulation's own prices are read at.
        self._prices = PointInTimeData(session, self._days[-1])
        self._since = Since(self._days[0])
        self._listings: dict[int, tuple[int, ...]] = {}
        self._chains: dict[int, tuple[ChainLink, ...]] = {}
        # The active successions, read once per run (review finding 5).
        self._successions: list[ActiveSuccession] | None = None
        self._bars: dict[int, dict[date, Candle]] = {}
        self._instruments: dict[int, Instrument | None] = {}
        self._adtv: dict[tuple[int, date], Decimal | None] = {}
        self._declines: list[Decline] = []

    async def run(self) -> BacktestRun:
        cash = self._initial_cash
        positions: dict[int, _Position] = {}
        queued: dict[int, _Order] = {}
        fills: list[Fill] = []
        references: list[Decimal] = []  # parallel to `fills`; the gross replay's prices
        equity_curve: list[tuple[date, Decimal]] = []
        returns: list[Decimal] = []
        seen: set[tuple[int, int]] = set()

        for day in self._days:
            triggered = await self._triggers(positions, day)
            orders, superseded = _net_day_orders(queued, triggered)
            for dropped in superseded:
                # Recorded before the trigger executes, so `held` is the
                # holding the resize was computed against rather than the
                # zero the trigger is about to leave behind.
                self._decline(
                    day,
                    dropped.instrument_id,
                    qty=dropped.qty,
                    held=positions[dropped.instrument_id].qty,
                    reason=DeclineReason.SUPERSEDED_BY_TRIGGER,
                )
            queued = {}
            for order in orders:
                filled = await self._execute(order, day, cash, positions)
                if filled is None:
                    continue
                fill, reference, cash, closed = filled
                fills.append(fill)
                references.append(reference)
                if closed is not None:
                    returns.append(closed)
            equity = self._equity(cash, positions, day)
            equity_curve.append((day, equity))
            bucket = rebalance_bucket(day, self._strategy.rebalance)
            if bucket not in seen:
                seen.add(bucket)
                queued = await self._rebalance(day, positions, equity)

        gross = self._gross_curve(fills, references)
        return BacktestRun(
            result=self._metrics(equity_curve, gross, returns, fills),
            equity_curve=tuple(equity_curve),
            fills=tuple(fills),
            declines=tuple(self._declines),
        )

    def _decline(
        self,
        day: date,
        instrument_id: int,
        *,
        qty: Decimal | None,
        held: Decimal,
        reason: str,
    ) -> None:
        """Record one refused instruction. See `DeclineReason`.

        **The accumulator is instance state where `cash`, `positions` and
        `fills` are locals of `run`, and the asymmetry is deliberate.** Those
        three are threaded through `_execute` because it *changes* them and
        the caller needs the new values back; declines are append-only and
        three of the six are decided inside `_execute`, which would
        otherwise have to return a second value on every path -- including
        the ones that fill -- purely to carry a list it never reads. `run` is
        called once (`_Simulation` is documented as not reusable), so there
        is no accumulation across runs to get wrong.
        """
        self._declines.append(
            Decline(
                trade_date=day,
                instrument_id=instrument_id,
                qty=qty,
                held=held,
                reason=reason,
            )
        )

    # ----------------------------------------------------------- the clock --

    async def _rebalance(
        self, day: date, positions: Mapping[int, _Position], equity: Decimal
    ) -> dict[int, _Order]:
        """Call `select` for `day` and turn its answer into tomorrow's orders.

        The strategy gets its **own** `PointInTimeData`, dated `day` -- never
        the simulation's `end`-dated one. `select(data.as_of, data)` so the
        two sources of "now" in §5.7's signature cannot drift (see
        `strategy.py`).

        **It is told the book (M3e R-B): `held` is `positions` as they stand
        after `day`'s fills**, each named by the listing trading on `day`
        (`_listing_on`), never by what `select` returned last time. That is
        what closed M3c Ruling 57: an entry refused at the open never reaches
        `positions`, so an entrant gating entries on the book cannot mistake
        it for a holding.

        `plan_rebalance` turns the selection into orders -- Ruling 1 after
        M3c reversed it, in the one function the live runner shares: a name
        that was not held is an entry, one whose target rose is a top-up, one
        whose target fell is a trim, one that is already at target is not an
        order at all, and one that was dropped from the selection is a removal
        of its whole quantity. The orders come back as one dict keyed by
        `instrument_id`, so a name cannot be both removed and re-weighted on
        the same day. This method keeps what the planner cannot do: the
        async index refusal, Ruling 7's chain-head naming, and the bar read.

        **A resize NEVER suppresses a stop or a target on the same bar --
        `_net_day_orders` decides that, and it decides the other way.** This
        paragraph used to say the opposite, in detail, and every clause of it
        was false from the moment the precedence was fixed: it told a reader
        that the queued order wins, that the trigger is not ordered, and that
        the position survives with its plan armed. It is written out here as
        a warning rather than deleted, because the sentence that kept anyone
        from re-checking it was *"unreachable from any entrant shipped so
        far"* -- and the next entrant to ship, `clenow_momentum`, re-weights
        weekly with a trailing stop.

        What actually happens, with `_net_day_orders` as the single authority:

        - a **stop or target** due on the resize's fill day **wins**; the
          resize is dropped and recorded
          (`DeclineReason.SUPERSEDED_BY_TRIGGER`), and the position is closed
          by the trigger rather than left open;
        - an **exit date** due on the same day runs **alongside** a top-up --
          the buy at the open, the 15:20 sell after it -- because §4.3 puts
          them four hours apart;
        - an **exit date** due alongside a *trim* suppresses the trim, to
          keep one sell per instrument per day.

        Do not re-derive any of that from this method; it is
        `_net_day_orders`' docstring that states it, with the §4.3 table the
        split comes from.
        """
        book = frozenset([await self._listing_on(head, day) for head in positions])
        data = PointInTimeData(self._session, day, held=book)
        targets = await self._strategy.select(data.as_of, data)
        for target in targets:
            _check_exit_shape(target)
            await self._refuse_if_index(target.instrument_id)
        heads = await canonical_ids(
            self._session,
            {target.instrument_id for target in targets},
            end=self._days[-1],
            successions=await self._links(),
        )
        wanted: dict[int, TargetPosition] = {}
        named: dict[int, int] = {}
        for target in targets:
            # Ruling 7: a position is named by its chain's head as of `end`.
            head = heads[target.instrument_id]
            if named.setdefault(head, target.instrument_id) != target.instrument_id:
                raise ValueError(
                    f"instruments {named[head]} and {target.instrument_id} are listings of "
                    f"one company (both continue as {head}): a strategy must name it once"
                )
            wanted[head] = target

        # `bar.close` is the signal-day close, read from the single-`as_of`
        # path; §5.5's limit is +2% over it.
        closes: dict[int, Decimal | None] = {}
        for instrument_id in wanted:
            bar = await self._bar(instrument_id, day)
            closes[instrument_id] = bar.close if bar is not None else None
        plan = plan_rebalance(
            day=day,
            targets=[replace(target, instrument_id=head) for head, target in wanted.items()],
            held={instrument_id: position.qty for instrument_id, position in positions.items()},
            closes=closes,
            equity=equity,
        )
        self._declines.extend(plan.declines)
        return {
            order.instrument_id: _Order(
                instrument_id=order.instrument_id,
                side=order.side,
                qty=order.qty,
                reference=None,  # fills at tomorrow's open
                limit=order.limit,
                slips=True,
                reason=order.reason,
                target=order.target,
                stop=order.stop,
                exit_date=order.exit_date,
                liquidates=order.liquidates,
                whole_position=order.whole_position,
            )
            for order in plan.orders
        }

    async def _triggers(self, positions: Mapping[int, _Position], day: date) -> dict[int, _Order]:
        """Target / stop / time exits that fire on `day`'s bar.

        **`entry_date >= day` is an unreachable backstop, deliberately kept,
        and it is tested directly because of that.** `run` awaits this method
        to completion *before* the day's orders execute, so a position
        entered today is not yet in `positions` when this runs and the check
        can never be true through the supported path -- measured: deleting it
        leaves every test passing, including the fixture built to breach a
        stop on its own entry bar. It is here against a future reordering of
        `run`, which would otherwise silently produce a same-day entry and
        exit: two orders for one instrument on one date, breaking exactly
        what `_net_day_orders` exists to guarantee.
        `test_the_entry_day_backstop_suppresses_a_trigger_directly` is what
        keeps it from decaying into dead code nobody can justify.

        **The precedent is `trading/fills.py:138`, and the analogy is to its
        placement as much as to its unreachability.** That guard sits on the
        **fill** path specifically because `fire_trigger` builds its own
        `Order` and never calls `validate()` -- a backstop for one named
        caller that bypasses the gate. This module's own index guard is at
        the **selection** site (`_rebalance`'s `_refuse_if_index`) and
        `_execute` has no equivalent, because nothing here constructs an
        order outside `_rebalance` and `_triggers`: a sell is always of a
        position that was already refused if it named an index. So the two
        guards are the same *shape* -- an unreachable backstop kept against a
        future caller -- but they are not placed by the same reasoning, and
        citing `fills.py` as though this module followed its placement would
        be a precedent this module does not actually follow.

        Computed for every eligible position, including ones that already
        have a queued order -- `_net_day_orders` is what resolves that, and
        it can only do so if it is shown both. A position entered *today* is
        not evaluated today; see the module docstring.
        """
        orders: dict[int, _Order] = {}
        for instrument_id, position in positions.items():
            if position.entry_date >= day:
                continue
            bar = await self._bar(instrument_id, day)
            if bar is None:
                continue
            decision = evaluate_candle(
                position.plan, open_price=bar.open, high=bar.high, low=bar.low
            )
            if (
                decision is None
                and position.exit_date is not None
                and self._exit_date_is_due(position.exit_date, day)
            ):
                # §4.3's clock-driven exit, as `fire_due_exit_dates` fires it:
                # the last trading day at or before the exit date, at that
                # day's price, with slippage like any other market sell.
                decision = TriggerDecision(
                    reason=TriggerReason.EXIT_DATE, price=bar.close, applies_slippage=True
                )
            if decision is None:
                continue
            orders[instrument_id] = _Order(
                instrument_id=instrument_id,
                side=OrderSide.SELL,
                qty=position.qty,
                reference=decision.price,
                limit=None,
                slips=decision.applies_slippage,
                reason=decision.reason,
                whole_position=True,
            )
        return orders

    def _exit_date_is_due(self, exit_date: date, day: date) -> bool:
        """Whether §4.3's clock-driven exit for `exit_date` is due on `day`.

        **This is the spec's own rule, not merely the engine's convention.**
        §4.3's table (spec line 212) reads: *"Exit date | 15:20 IST on **last
        trading day <= exit date** | Market sell"*. So the stored date is
        resolved **down** to a session and only then asked whether it has
        arrived; `fire_due_exit_dates` (`trading/sweeps.py:860-864`) implements
        that row, and so does this. Reading `day >= exit_date` in the day loop
        instead fires on the first trading day at or *after* the date -- a
        Saturday exit date fires on the Monday, which exits **past** the
        deadline rather than by it, on the ~30% of exit dates that are not
        trading days. Citing §4.3 rather than the engine is deliberate: §5.4
        makes the comparison against the live paper-trading record the primary
        deciding metric, so the divergence was the metric being wrong -- but
        "the engine does it this way" is an argument a later reader can reopen,
        and a spec table row is not.

        `self._days` is this simulation's trading calendar (Ruling 4: the dates
        that have bars), which is why the resolution is a local lookup and not
        a `TradingCalendar` read.

        Two edges, both deliberate:

        - **Beyond the window's end: never due.** An `exit_date` after the last
          trading day has not arrived, and Ruling 3 does not force-close an
          open position at `end` -- it is marked to market. Resolving it to the
          window's last day would liquidate every long-horizon position on the
          final bar and charge the portfolio for a trade the strategy never
          made.
        - **Before the window's start: already overdue.** No trading day in the
          window is at or before the deadline, so the engine's `effective >
          today` is false from the first sweep and it fires at the first
          opportunity. `day >= self._days[0]` is always true, so this fires on
          the first day the position is exit-evaluated at all.

        One divergence survives, and it is narrower than it first looks. A
        position whose effective day has **no bar** slides to the next day it
        traded, because `_triggers` needs a bar to price the sell. That differs
        from the engine only on a **single-session** gap, where
        `_current_price` falls back to the previous session's close and fires on
        the due day: on a gap of two or more sessions the engine's own
        previous-session bound refuses the stale price, leaves the plan armed,
        and fires on the first session that prints a bar -- which is the same
        day this module picks. Recorded in the deferred note as M3c obligation
        5.
        """
        if exit_date > self._days[-1]:
            return False
        at_or_before = bisect_right(self._days, exit_date)
        effective = self._days[at_or_before - 1] if at_or_before else self._days[0]
        return day >= effective

    # ------------------------------------------------------------- the fill --

    async def _execute(
        self,
        order: _Order,
        day: date,
        cash: Decimal,
        positions: dict[int, _Position],
    ) -> tuple[Fill, Decimal, Decimal, Decimal | None] | None:
        """Fill `order` on `day`, or decline it. Returns `(fill, reference,
        cash, closed_return)`; `None` means not taken.

        `order.reference is None` is §5.4's "entry at next open": the order
        was decided on the previous trading day, so it fills at this day's
        open -- and a buy whose open is above §5.5's don't-chase limit is
        **not taken at all**, with no fill and no charge. A trigger arrives
        with the price §4.3 says it fills at.

        **Each of the three `None` returns records a `Decline` naming its own
        rule first**, so the `None` the caller sees is a summary rather than
        the whole record. §5.6 asks for "`not_taken` **with reason**" and
        these are three different reasons with three different remedies: a
        missing bar is a data gap, the don't-chase limit is the strategy
        chasing a gap it declared it would not, and cash is the book being
        too small for the basket. See `DeclineReason`.
        """
        held = (
            positions[order.instrument_id].qty if order.instrument_id in positions else Decimal(0)
        )
        # §4.2 and §4.3 close the **whole** position, so a trigger's quantity
        # is resolved here rather than taken from the order. It matters only
        # when a queued buy has grown the holding since `_triggers` ran,
        # which `_net_day_orders` allows for an exit date and nothing else --
        # without this the exit-date sell would leave the top-up's shares
        # behind and §4.3's deadline would pass with the position still open.
        qty = held if order.whole_position else order.qty
        bar = await self._bar(order.instrument_id, day)
        if bar is None:
            self._decline(
                day, order.instrument_id, qty=qty, held=held, reason=DeclineReason.NO_FILL_BAR
            )
            return None
        reference = order.reference
        if reference is None:
            if order.limit is not None and bar.open > order.limit:
                # §5.5/§5.6: not within the don't-chase limit, so not taken.
                self._decline(
                    day,
                    order.instrument_id,
                    qty=qty,
                    held=held,
                    reason=DeclineReason.DONT_CHASE,
                )
                return None
            reference = bar.open
        instrument = await self._instrument(order.instrument_id)
        tick = instrument.tick_size_rupees if instrument is not None else None
        if order.slips:
            price = slipped_price(
                side=order.side,
                reference=reference,
                qty=qty,
                adtv=await self._adtv_for(order.instrument_id, day),
                tick=tick,
            )
        else:
            # The engine honours `applies_slippage=False` exactly: a target
            # fills at its own level, with no slippage and no tick alignment
            # (`triggers.fire_trigger`). Not this module's asymmetry to fix.
            price = reference.quantize(PRICE_SCALE, rounding=ROUND_HALF_UP)
        charge = trade_cost(side=order.side, price=price, qty=qty, rates=self._rates)
        turnover = (qty * price.quantize(PRICE_SCALE, rounding=ROUND_HALF_UP)).quantize(
            MONEY_SCALE, rounding=ROUND_HALF_UP
        )

        closed: Decimal | None = None
        if order.side == OrderSide.BUY:
            if turnover + charge > cash:
                # §5.6: "otherwise logged `not_taken` with reason". Declined
                # whole, never part-filled -- which is also why `_Position`
                # needs no lot queue for an entry.
                self._decline(
                    day, order.instrument_id, qty=qty, held=held, reason=DeclineReason.CASH
                )
                return None
            cash -= turnover + charge
            open_position = positions.get(order.instrument_id)
            if open_position is None:
                positions[order.instrument_id] = _Position(
                    qty=qty,
                    entry_date=day,
                    paid=turnover + charge,
                    exit_date=order.exit_date,
                    # A **transient** `ExitPlan`, never added to a session and
                    # never persisted: it exists only so `evaluate_candle` can
                    # be reused rather than §4.3's gap rule and
                    # stop-before-target ordering reimplemented here. This
                    # module writes nothing.
                    plan=ExitPlan(stop_loss=order.stop, target=order.target),
                )
            else:
                # A top-up: the average basis absorbs it, and `entry_date`
                # stays the position's own inception so the one-order-per-day
                # backstop in `_triggers` keeps measuring from there.
                open_position.qty += qty
                open_position.paid += turnover + charge
        else:
            # Bare subscript, no `.get`: a sell of something not held must
            # raise rather than overdraw the book. See the module docstring.
            position = positions[order.instrument_id]
            if qty > position.qty:
                raise ValueError(
                    f"instrument {order.instrument_id} is held at {position.qty} and a"
                    f" {order.reason} sell asks for {qty}: this module never"
                    f" shorts, so a sell larger than the holding is a bug in whatever"
                    f" built the order, not a position to close"
                )
            cash += turnover - charge
            if qty == position.qty:
                del positions[order.instrument_id]
                closed = (turnover - charge - position.paid) / position.paid
            else:
                # A *partial* sell realises nothing and closes no round
                # trip: the basis goes out pro-rata, which leaves
                # `paid / qty` unchanged. A sell of the whole holding takes
                # the branch above and does close one, whatever its reason.
                position.paid -= (position.paid * qty / position.qty).quantize(
                    MONEY_SCALE, rounding=ROUND_HALF_UP
                )
                position.qty -= qty
        fill = Fill(
            trade_date=day,
            instrument_id=order.instrument_id,
            side=order.side,
            qty=qty,
            price=price,
            charge=charge,
            reason=order.reason,
        )
        return fill, reference, cash, closed

    # ----------------------------------------------------------- the reads --

    async def _bar(self, instrument_id: int, day: date) -> Candle | None:
        """`day`'s bar for one instrument, from the window's single read.

        **This is the only place the simulation reads prices, and it reads
        the whole window in one call, from one `PointInTimeData` dated
        `end`.** Loading per instrument rather than up front is a cache, not
        a second `as_of`: `self._prices` is constructed once, in `__init__`,
        so every bar of every instrument shares one adjustment basis however
        late in the walk it is first asked for. The module docstring says what
        a per-date read would cost instead.

        `instrument_id` is a chain head as of `end` (Ruling 7), so this one
        read is the company's whole stitched path, predecessors included.
        **Never resolve a chain member per date here**: a per-date lookup is a
        per-date `as_of`, which is the stitched-path defect above.
        """
        if instrument_id not in self._bars:
            candles = await self._prices.candles_since(instrument_id, self._since)
            self._bars[instrument_id] = {candle.trade_date: candle for candle in candles}
        return self._bars[instrument_id].get(day)

    async def _links(self) -> list[ActiveSuccession]:
        """The active successions, read once per run: the table cannot change
        inside one simulation, and `canonical_ids`/`chain_at` fence them."""
        if self._successions is None:
            self._successions = await active_successions(self._session)
        return self._successions

    async def _listing_on(self, head: int, day: date) -> int:
        """The listing of `head`'s company that trades on `day`: what `select`
        is told the book holds (M3e R-B).

        A position is keyed by its chain head as of `end` (Ruling 7), which
        before a switch is a listing that has not started trading. Handing
        that id to a strategy would tell it which ISIN the company will move
        to, so the book is named by the member whose window holds `day`
        (`chains.member_on`). The chain is read at `end`, like the position
        key, and cached per head.
        """
        if head not in self._chains:
            self._chains[head] = await chain_at(
                self._session, head, self._days[-1], successions=await self._links()
            )
        return member_on(self._chains[head], day)

    async def _instrument(self, instrument_id: int) -> Instrument | None:
        """The instrument row, for `asset_class` and `tick_size_rupees`.

        **This read carries no temporal bound, and the module's "every price
        comes from that one path" framing does not cover it.** `instruments`
        keeps no history for `asset_class` or for `tick_size_paise` (the
        column behind the derived `tick_size_rupees` property), so these are
        *current* values applied to a historical window: a tick size revised
        since, or an instrument reclassified since, is read as though it
        always held.
        There is nothing to fence against -- the history does not exist --
        and the live engine reads both the same way
        (`trading/pricing.py`, `trading/fills.py`), so a backtest using
        anything else would disagree with the engine it is compared to. It is
        a real limitation rather than a lookahead channel: neither column can
        encode a future *price*, which is what the fence exists to stop. Said
        here so it is a known gap and not an unexamined one.
        """
        if instrument_id not in self._instruments:
            self._instruments[instrument_id] = await self._session.get(Instrument, instrument_id)
        return self._instruments[instrument_id]

    async def _refuse_if_index(self, instrument_id: int) -> None:
        instrument = await self._instrument(instrument_id)
        if instrument is not None and instrument.asset_class == AssetClass.NSE_INDEX:
            raise ValueError(
                f"{instrument.symbol} cannot be held: it is an index. A strategy may read "
                f"an index series (PointInTimeData.index_series) but must not emit a "
                f"TargetPosition naming one."
            )

    async def _adtv_for(self, instrument_id: int, day: date) -> Decimal | None:
        """§4.2's 20-day average traded *value*, as the live engine reads it.

        Fenced at `day`, so it is point-in-time correct, and read from
        `candles_daily.turnover`, which `apply_price_factors` never touches --
        rupee turnover is invariant across a split, unlike the volume the
        factor divides.

        Over every listing of the position's chain (Ruling 7). This matters
        most **before** a switch: the position is keyed by the head as of
        `end`, which has no bars yet, so a read of the head alone gives no
        ADTV and every pre-switch fill would pay base slippage only. The
        members are read at `end`, but the bars are fenced at `day`, and a
        later listing has none before its switch, so the figure is the one
        `day` itself would give. Both halves are witnessed by
        `test_slippage_reads_the_chain_s_turnover_at_the_fill_day`, whose
        first fill price is a literal: an ADTV read at `end` fills it at
        101.09 and a head-only read at 101.06, against 101.30.
        """
        key = (instrument_id, day)
        if key not in self._adtv:
            if instrument_id not in self._listings:
                chain = await chain_at(
                    self._session, instrument_id, self._days[-1], successions=await self._links()
                )
                self._listings[instrument_id] = tuple(link.instrument_id for link in chain)
            self._adtv[key] = await average_turnover(
                self._session, self._listings[instrument_id], day
            )
        return self._adtv[key]

    # ---------------------------------------------------------- the curves --

    def _equity(self, cash: Decimal, positions: Mapping[int, _Position], day: date) -> Decimal:
        """Cash plus holdings marked at `day`'s close.

        An instrument with no bar on `day` is carried at its most recent
        close at or before `day` -- a suspended or untraded name keeps its
        last observed value rather than vanishing from the curve.
        """
        total = cash
        for instrument_id, position in positions.items():
            close = self._last_close(instrument_id, day)
            if close is not None:
                total += position.qty * close
        return total.quantize(MONEY_SCALE, rounding=ROUND_HALF_UP)

    def _last_close(self, instrument_id: int, day: date) -> Decimal | None:
        bars = self._bars.get(instrument_id, {})
        bar = bars.get(day)
        if bar is not None:
            return bar.close
        earlier = [d for d in bars if d <= day]
        return bars[max(earlier)].close if earlier else None

    def _gross_curve(self, fills: Sequence[Fill], references: Sequence[Decimal]) -> list[Decimal]:
        """The same fills with no slippage and no charges (Ruling 5).

        Quantities and dates are identical to the real run, so holdings are
        identical day by day and only the cash path differs.

        **The holdings are accumulated, not assigned**, and that is the half
        of Ruling 1's reversal that is easy to miss. While every fill either
        opened or closed a position, `held[id] = fill.qty` and
        `held.pop(id)` were correct; with top-ups and trims they are not --
        an assignment would throw away the shares a top-up added to, and a
        bare `pop` would drop a whole holding on a partial sell. Either one
        corrupts the *gross* curve only, so `cagr_after_costs` would stay
        right while `cost_drag` -- the one field that exists to make the cost
        model auditable -- silently moved.
        """
        cash = self._initial_cash
        held: dict[int, Decimal] = {}
        by_day: dict[date, list[tuple[Fill, Decimal]]] = {}
        for fill, reference in zip(fills, references, strict=True):
            by_day.setdefault(fill.trade_date, []).append((fill, reference))
        curve: list[Decimal] = []
        for day in self._days:
            for fill, reference in by_day.get(day, []):
                price = reference.quantize(PRICE_SCALE, rounding=ROUND_HALF_UP)
                value = (fill.qty * price).quantize(MONEY_SCALE, rounding=ROUND_HALF_UP)
                if fill.side == OrderSide.BUY:
                    cash -= value
                    held[fill.instrument_id] = held.get(fill.instrument_id, Decimal(0)) + fill.qty
                else:
                    cash += value
                    remaining = held.get(fill.instrument_id, Decimal(0)) - fill.qty
                    if remaining > 0:
                        held[fill.instrument_id] = remaining
                    else:
                        held.pop(fill.instrument_id, None)
            total = cash
            for instrument_id, qty in held.items():
                close = self._last_close(instrument_id, day)
                if close is not None:
                    total += qty * close
            curve.append(total.quantize(MONEY_SCALE, rounding=ROUND_HALF_UP))
        return curve

    def _metrics(
        self,
        equity_curve: Sequence[tuple[date, Decimal]],
        gross: Sequence[Decimal],
        returns: Sequence[Decimal],
        fills: Sequence[Fill],
    ) -> BacktestResult:
        net = [value for _day, value in equity_curve]
        index = [day for day, _value in equity_curve]
        # Both figures come from `score_curve`, the same public function
        # Task 7 scores the benchmark with, so the entrant path and the
        # benchmark path cannot drift apart: there is only one of them. That
        # also makes `cost_drag` literally the difference between two
        # identically-computed CAGRs rather than two similar-looking ones.
        scored = score_curve(equity_curve)
        # Only `.cagr_after_costs` is wanted from the gross curve; its
        # drawdown and Sharpe are computed and dropped. That is deliberate,
        # not an oversight to optimise away: splitting `score_curve` so the
        # gross path could skip two float operations would give the benchmark
        # and the entrants two scorers again, which is the whole thing this
        # indirection buys.
        cagr_before = score_curve(list(zip(index, gross, strict=True))).cagr_after_costs

        wins = [to_float(r) for r in returns if r > 0]
        losses = [to_float(r) for r in returns if r <= 0]
        traded = sum((fill.qty * fill.price for fill in fills), Decimal(0))
        mean_equity = sum(net, Decimal(0)) / len(net)
        periods = len(net) - 1
        turnover = 0.0
        if mean_equity > 0:
            turnover = to_float(traded / mean_equity) * (TRADING_DAYS_PER_YEAR / periods)
        return BacktestResult(
            cagr_after_costs=scored.cagr_after_costs,
            max_drawdown=scored.max_drawdown,
            sharpe=scored.sharpe,
            hit_rate=len(wins) / len(returns) if returns else 0.0,
            avg_win=sum(wins) / len(wins) if wins else 0.0,
            avg_loss=sum(losses) / len(losses) if losses else 0.0,
            turnover=turnover,
            cost_drag=cagr_before - scored.cagr_after_costs,
            trades=len(returns),
        )


def _statistics(index: Sequence[date], equity: Sequence[Decimal]) -> tuple[float, float, float]:
    """CAGR, max drawdown and Sharpe from an equity curve, via `vectorbt`.

    **This is `numeric.py`'s boundary and the only one.** The curve crosses
    into `float64` here, once, and nothing comes back as money.

    **CAGR and Sharpe come from the return series; max drawdown comes from
    the level curve. The two reads are deliberate and were measured.**

    For CAGR and Sharpe the leading period is dropped rather than carried as
    a zero return: `n` daily closes span `n - 1` return periods, and
    `annualized()` raises total return to the power `ann_factor /
    len(returns)`. A spurious first zero would make the exponent `252 / n`,
    understating every CAGR by one day's worth of compounding, and would
    dilute the Sharpe denominator with a period that never happened.

    **Max drawdown cannot be taken from that same series, and taking it from
    there is a real understatement rather than a rounding difference.** The
    returns accessor rebases its cumulative series at the *second* point, so
    the first point of the curve can never be the peak -- and any decline
    beginning on day one is therefore missed in full. Measured on a 253-point
    series falling ₹352 -> ₹100: the returns accessor reports **71.51%**
    (`1 - 100/351`) where the true figure is **71.59%** (`1 - 100/352`). On a
    flat-price fixture it is worse in kind than in size: the only drop is the
    entry's own cost, it happens on the first return period, and the returns
    accessor reports a max drawdown of exactly **0.0** for a curve that did
    fall from its peak.

    **That 0.08pp understates how bad the old read could be, and the worst
    case is a whole drawdown rather than a fraction of one.** On a curve that
    falls and then recovers past its old high -- ₹200 -> ₹100 -> ₹150 ->
    ₹200 -> ₹250 -- the returns accessor reports **0.0** against a true
    **0.5**, because rebasing at the second point puts the trough at the
    start of its own cumulative series. The size of the error is not bounded
    by one day's move; it is bounded by nothing.

    The peak is a **running maximum**, so a mid-series high counts: a curve
    that runs up and gives it back draws down from the high, not from where
    it opened. `vbt.drawdown()` does that, and
    `test_max_drawdown_measures_from_a_running_peak_not_from_the_start` pins
    it -- pinning the peak at point zero instead left all 106 research tests
    passing, so it was the one property here with no witness.

    That matters beyond tidiness because §5.7's champion rule is a **gate**:
    "champion = highest out-of-sample CAGR after costs among entrants with
    max drawdown <= 25%". An understated drawdown can admit an entrant that
    should have been excluded, and the error is largest for exactly the
    entrants that start by losing. So the drawdown is read from the level
    curve, where every point including the first is eligible to be the peak.
    """
    values = [to_float(value) for value in equity]
    stamps = pd.DatetimeIndex(index)
    returns = pd.Series(
        [values[i] / values[i - 1] - 1.0 for i in range(1, len(values))],
        index=stamps[1:],
    )
    accessor = returns.vbt.returns(freq=_FREQ, year_freq=_YEAR_FREQ)
    # The level curve, so the first point can be the peak. See above.
    drawdown = pd.Series(values, index=stamps).vbt.drawdown().min()
    return (
        _finite(float(accessor.annualized())),
        abs(_finite(float(drawdown))),
        _finite(float(accessor.sharpe_ratio())),
    )


def _finite(value: float) -> float:
    """`0.0` for a non-finite statistic.

    A curve with no variance gives `sharpe_ratio()` a zero denominator, and
    `inf`/`nan` would not survive the JSON column these metrics are stored
    in (`strategy_backtests`). Zero is the honest reading: a portfolio that
    never moved earned no risk-adjusted return.
    """
    return value if math.isfinite(value) else 0.0


def _dont_chase_limit(reference: Decimal) -> Decimal:
    """§5.5's "+2 % over reference", as a paise figure.

    Quantized **down**, so the cap is never loosened by rounding. It is
    compared against the open as a threshold rather than sent as an order
    price, which is why it is paise and not tick aligned.
    """
    return (reference * (Decimal(1) + DONT_CHASE_HEADROOM)).quantize(
        MONEY_SCALE, rounding=ROUND_FLOOR
    )


def _target_qty(equity: Decimal, weight: Decimal, reference: Decimal) -> Decimal:
    """Whole shares a selected name should hold: §5.6's weighted allocation of
    portfolio value, divided by the worst price the order can fill at.

    The denominator is the don't-chase limit grown by the engine's own
    `CASH_BUFFER` (§4.1's 0.5% slippage allowance, `trading/validation.py`),
    which is the same reservation the live engine makes for a market buy.
    Sizing against the bare reference close would systematically overshoot:
    the order fills at the *next* open, which the limit allows to be 2%
    higher, and then pays slippage and charges on top. 0.5% covers the ~0.12%
    buy-side charge at the seeded rates with room to spare, and the exact
    affordability check still happens at the fill.

    **It is called `_target_qty` and not `_entry_qty` because Ruling 1's
    reversal gave it a second caller with the first one's denominator, on
    purpose.** A re-weight of a held name is sized by this same function, so
    the buffered denominator applies to a trim -- where there is no
    affordability question to answer -- as much as to the entry it was
    designed for. A "truer" denominator for the sell side (`equity x weight /
    close`) was rejected: it would make the target differ from the quantity
    an entry had just taken, so the first rebalance after every entry would
    top up by ~2.5% for no reason the strategy asked for, and turnover --
    the figure Ruling 1 was reversed to stop *understating* -- would then be
    overstated instead. One function means `held == target` exactly when
    nothing has drifted, which is the property that keeps a rebalance from
    trading for free.
    """
    limit = _dont_chase_limit(reference)
    if limit <= 0:
        return Decimal(0)
    return (equity * weight / (limit * (Decimal(1) + CASH_BUFFER))).to_integral_value(
        rounding=ROUND_FLOOR
    )
