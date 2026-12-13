"""Spec §4.7: the four invariants the paper-trading engine must never break.

The brief for this task only generated market buy/sell orders, which fill
immediately under a fixed open-market clock and so never touch
`reserved_amount` at all -- the reservation half of the engine (`ledger.reserve`,
`ledger.release`, and the outstanding-reservation term in the reconciliation
below) would go completely unexercised. This version widens the action
strategy to four kinds so a pending limit buy reserves cash and a cancel
releases it, which is exactly where this milestone's cash races have lived.

It also trades two instruments per example, not one: a big one at a fixed
₹1,250 and a low-priced one at a fixed ₹2.00. A single fixed price made the
flat ₹15.34 DP charge irrelevant to every generated sequence -- a one-share
sell always cleared its own charges by roughly eighty times over, so no
sequence this strategy could generate ever reached a sale whose charges
exceed its proceeds (the Critical this suite failed to catch).

A second instrument alone is not enough, though. Each action used to draw an
*absolute* share count (1-50): with a ten-lakh portfolio and a ₹1,250
instrument, no sequence of a dozen such orders can dent the balance enough to
make a flat ₹15.34 charge relevant, no matter which instrument it trades --
the reviewer's own reproduction only got there by *computing* each buy's
quantity from the cash actually left, greedily, in a loop. So each action now
draws a *percentage* (1-100) of the relevant live capacity -- available cash
for a buy, current holding for a sell -- and the concrete share count is
derived at the moment the action runs, against real state, the same way that
reproduction sized its own orders. A sequence heavy on high percentages
drives cash down geometrically (each such buy leaves roughly the slippage
buffer's worth behind, regardless of instrument), and once cash is down to
the low-priced instrument's own price range, further high-percentage buys on
*it* converge the remainder to a handful of rupees in one or two more steps.
A generated sell then only ever asks for "some percentage of what I hold",
which is always at least one share when anything is held -- so a small sale
of the low-priced instrument, into a portfolio funnelled down like this, is a
sequence this strategy can and does reach.

A fifth action kind, added for M2b: SESSION_OPEN, which runs
`fill_at_session_open` itself, interleaved with the other four by Hypothesis
rather than hand-sequenced. Invariant 4 ("no order filled twice") was only
ever a schema guarantee before this milestone -- no sequence of
`place_order`/`cancel_order` alone could construct a second attempt at a
fill, so nothing could stress the sweep's own `status == PENDING` predicate.
The sweep is the first caller that can attempt one, which is the entire
reason this action exists: a cancel racing a sweep, a sweep run twice over
the same order, or a sweep landing between two placements are all states
this interleaving can reach that a hand-written sequence would not think to
try. Each instrument gets a second `CandleDaily` row, dated the example's
single fixed "today" -- without it the sweep would have nothing to fill,
since a pending limit buy's whole point is a limit the *current* price can
never cross, and `opening_price`'s fallback would otherwise answer with that
same current price.

M2d Task 15: the three actions that make invariant 1 load-bearing
-----------------------------------------------------------------

Everything above asserts invariant 1 ("cash is never negative") after every
action and could not break it. M2b's whole-branch review measured that
directly: **delete either call to `fills._refuse_if_it_overdraws` -- the only
code enforcing invariant 1 -- and this file stayed green**, buy side and sell
side alike, each pinned by exactly one unit test in `test_fills.py`. The
reason was structural rather than a weight-tuning problem. Every action above
reaches `execute_fill` through `place_order`, and `place_order` asks
`validate()` first, which refuses an unaffordable buy (and, since M2b, an
unaffordable *small sell*) before the fill is ever attempted -- and this file
suppresses that `OrderRejected` as the legitimate no-op it is. So the guard
inside `execute_fill` is a backstop that nothing above could ever reach while
it mattered: of the five code paths that can fill an order, these actions
reached one.

The three actions below are the ones that reach it, one per guard:

* SET_PLAN and FIRE_TRIGGER together reach the **sell** guard, via
  `fire_trigger` -- the path that builds its own `Order` and never calls
  `validate()` at all, so `execute_fill`'s own check is the only thing
  standing between it and a negative balance. A fire sells `holding.qty` in
  full, so a one-share 2.00 position raises 1.95 against a flat 15.34
  depository charge: the sale's net effect on cash is about -13.40. That
  asymmetry (a *sell* that overdraws) is why the guard covers sells at all,
  and it is the half a strategy generating only comfortable positions can
  never produce.

  What makes it reachable is LIMIT_BUY_PENDING, which was already here for
  another reason: a pending buy's reservation is a *negative* ledger entry,
  so it drives derived cash towards zero **without** building up a holding.
  That matters because a trigger fire sells the whole position: draining cash
  by buying the 2.00 instrument outright, which is what the buy-heavy
  geometry above does, necessarily leaves a holding worth roughly all the
  cash it drained, and selling that raises far more than 15.34. Two
  high-percentage pending limit buys take a ten-lakh balance to about 15.50
  with nothing held at all; a single market buy with what is left then buys a
  handful of shares, and a stop on those shares is the position the DP charge
  dwarfs. Cash in [2.06, 15.44) with a freshly-bought cheap position is the
  whole target, and those are not magic numbers: 2.06 is what one share costs
  including the reservation buffer, and 15.44 is the DP charge plus the paise
  the round trip itself loses.

* QUEUE_MARKET_BUY reaches the **buy** guard, with SESSION_OPEN. A buy can
  only overdraw if its reservation turns out to be too small, and a
  reservation carries §4.1's 0.5% buffer, so no limit order can do it (a
  limit fill is capped at the limit the reservation was computed from). A
  *market* order queued while the market is shut is the one case that can:
  it reserves against the price at placement, and `fill_at_session_open`
  fills it at whatever the next session opened at. So this action places its
  market buy on a second clock pinned before the opening bell -- the order
  queues and reserves instead of filling -- and each instrument's "today"
  candle now opens either gapped *down* to its pending limit price (the
  shipped behaviour, which lets a pending limit buy fill at the open) or
  gapped *up* by GAP_UP_FACTOR, drawn per instrument per example. A gap up
  past the buffer is what makes the reservation insufficient and the
  difference come out of cash.

Each route is also pinned as an `@example`, and that is what makes this a
regression test rather than a lottery: deleting either guard produces a
falsifying example on *every* run. Generation reaches the same two states on
its own, but only sometimes -- the sell-side basin is bimodal, and with the
pinned examples neutered, generation alone reached it on three of five fixed
seeds (the measurements are above the decorators). So the pinned examples carry
the guarantee and generation carries the breadth.

Refusals are tallied twice over: `ACTION_COUNTS` for a run's volume, and
`GUARD_REACH` split into `pinned_*` and `generated_*`, which is the split that
matters. `test_the_two_pinned_routes_still_reach_both_cash_guards` asserts the
`pinned_*` half only, and says in its own docstring what that does and does not
guarantee. It deliberately does not assert the generated half: a single
combined counter is what let the first version of this file claim the search
still reached both guards on runs where it had reached neither.

The setup below commits rather than flushes, which it did not before. It has
to: `fire_trigger`'s own callers absorb a refused fill by rolling back
(`sweeps.py`), and a rollback over an uncommitted setup would destroy the
example's portfolio and instruments mid-sequence rather than the one refused
order.

M2e Task 3: invariant 2 is a replay, not a quotient
---------------------------------------------------

§4.7 reads *"Holding qty = Sum(buy fill qty) - Sum(sell fill qty) (adjusted for
corporate actions)"*. Until M2e the parenthetical described behaviour that
did not exist -- nothing in `src/` ever wrote `holdings.qty` except
`fills.py` -- so the **unadjusted** sum was asserted here and was right by
accident. Two measurements, both reproduced before anything was changed:

* A `Bonus 1:1` (stored `price_factor` 0.5) on a 100-share position leaves
  `holdings.qty` at 200 while the fill sum is still 100. The old assertion
  fails by exactly the 100 shares the bonus created.
* **`(Sum(buys) - Sum(sells)) / Prod(factors)` is false too**, which is why this file does
  not carry a cumulative factor. Buy 100, apply the 1:1 bonus (qty 200), buy
  50 more: the net fill sum is 150, the factor product is 0.5, the quotient is
  **300**, and the holding is **250**. The 50 shares bought *after* the action
  were never multiplied by it. A product of factors is order-blind and the
  quantity is not: `buy 100 then split` is 200 shares, `split then buy 100` is
  100. No aggregate of two sums can distinguish them.

So invariant 2 is asserted as a **time-ordered replay** of the only two logs
that move a quantity -- `fills` (via its order's side) and the corporate
actions that have been applied *to this portfolio*
(`corporate_action_applications` joined to `corporate_actions` for a
`price_factor`) -- folded in timestamp order:
`_qty_rebuilt_from_fills_and_actions`. Properties that made this the choice:

* **It needs no new table of its own, and it does read `0019`'s.** No column
  on `holdings`, no cumulative factor to keep in step with the holding it
  describes: `fills.filled_at`, `price_factor` and the per-portfolio
  application record all already exist, the last two being `0006`'s column
  and `0019`'s table. **An earlier version of this line read "It needs no new
  schema. No column, no `0019`", and that was the load-bearing argument for
  choosing this invariant shape at the time it was written** -- the fold then
  read the global `corporate_actions.applied_at` stamp and genuinely touched
  nothing new. It stopped being true when Task 6's sweep made that stamp
  measurably false for one portfolio mid-sweep and the fold moved to
  `corporate_action_applications` (see `_qty_rebuilt_from_fills_and_actions`
  for that measurement). What survives of the argument is the half that
  mattered: the replay adds no schema *of its own* and denormalises nothing,
  which is what the two rejected shapes below both failed at.
* **It stays exact, with no tolerance.** The replay quantises to
  `holdings.qty`'s own 8dp with explicit `ROUND_HALF_UP` at the same points
  the engine does, so it reproduces the engine's rounding by construction
  rather than approximating it. (Unlike `qty * avg_cost`, which Task 2 showed
  cannot be exactly invariant at the stored scales -- that is a product of two
  differently-scaled columns, and this is one column.)
* **It is still independent of the code it checks.** The division and the
  quantisation are written out here rather than delegated to
  `trading/corporate_actions.adjust`, exactly as `_cash_rebuilt_from_fills`
  writes out `fills.py`'s turnover rounding instead of importing it. Inverting
  the engine's factor would not invert this file's.
* **It degenerates to the old assertion.** With no applied action the fold is
  pure addition over the same rows the previous version summed, so nothing
  that was checked before is checked less now.

What the two rejected shapes would have cost:

* **A cumulative factor per holding** (a new column on `holdings`): wrong, per
  the 300-vs-250 measurement above, unless the column were really a *per-fill*
  factor product -- which is the replay again, precomputed, denormalised, and
  needing every fill revisited on every action.
* **A fill-like row per adjustment**: the row's quantity would have to be
  `qty * (1/factor - 1)`, i.e. a function of the position at that instant, so
  it is not independent evidence -- it is the applier's own arithmetic written
  into the table the assertion then reads back. Summing it checks that the
  applier agrees with itself. It would also put non-fills into `fills`, which
  the charges path, the snapshot path and the track record all read.
* **Asserting only between actions**: the cheapest, and it stops checking
  precisely the window M2e introduces. Worse here than elsewhere, because the
  engine's only write to `holdings.qty` outside `fills.py` is the adjustment
  itself.

**What this file deliberately does not model.** A CORPORATE_ACTION action
adjusts the holding and its exit plan and -- since Task 4 landed and this
file's stand-in applier was deleted in favour of the engine's own -- cancels
this portfolio's pending limit orders on the instrument too, which
`_cash_rebuilt_from_fills` already handles because a cancelled order is no
longer `PENDING` and its reservation is no longer outstanding (see
`_apply_corporate_action`, whose `redis` argument exists for exactly that).
What it does **not** model is the other half: an action here does not move the
instrument's **price**. Prices are fixed per instrument per example and every
other action's arithmetic is calibrated against them -- the two cash-guard
windows above are measured in rupees of those prices -- so a split that also
divided the price would move every figure in this docstring. The consequence
to know is that a split here multiplies a position's market value instead of
preserving it -- and that consequence is **not** free. It is why the generated
CORPORATE_ACTION draws are restricted to the 1,250 instrument; the measurement
that forced that restriction, and what it cost when they were not, is written
above the strategy's own CORPORATE_ACTION branches. The candle-side half of the
adjustment is `market_data/candles/queries.py::apply_price_factors`, already
tested against real factors in `tests/market_data/test_corporate_actions.py`.

**The stand-in applier is gone; this file drives the engine's own.**
`_apply_corporate_action` once contained an applier of its own -- it wrote
what Task 2's `adjust()` returned, took no portfolio lock and cancelled
nothing -- and while it existed this file validated *that* code's arithmetic
rather than the engine's, with the two free to diverge silently forever and
the suite still green. Task 4 deleted it: this module imports
`apply_to_portfolio` (below) and `_apply_corporate_action` is now only the
driver around it -- the selection, the `applied_at` stamp the applier
deliberately leaves to its caller, the clock advances either side of it, and
the counters. What is unchanged is the thing that made the swap safe: the
assertion is written against `fills` and the application record, never
against the applier, so the fold is a specification the engine has to
satisfy rather than a second copy of it.
"""

import contextlib
import logging
from collections import Counter
from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_FLOOR, ROUND_HALF_UP, Decimal
from uuid import uuid4

import pytest
from hypothesis import HealthCheck, example, given, settings, target
from hypothesis import strategies as st
from sqlalchemy import func, select

from paperbull.market_data.calendar.domain import TradingCalendar
from paperbull.market_data.candles.models import CandleDaily, CandleMinute
from paperbull.market_data.corporate_actions.models import CorporateAction
from paperbull.market_data.corporate_actions.parser import ActionKind
from paperbull.market_data.live.store import Quote, TickStore
from paperbull.market_data.sessions import NseSessions
from paperbull.platform.clock import IST, FakeClock
from paperbull.trading import exit_plans, ledger
from paperbull.trading.corporate_actions import adjust, apply_to_portfolio
from paperbull.trading.enums import (
    DataQuality,
    OrderSide,
    OrderStatus,
    OrderType,
    PortfolioStatus,
    Validity,
)
from paperbull.trading.errors import (
    ExitPlanInvalid,
    OrderNotCancellable,
    OrderNotFillable,
    OrderRejected,
)
from paperbull.trading.holdings import holding_for, holding_qty
from paperbull.trading.models import CorporateActionApplication, Fill, Holding, Order
from paperbull.trading.orders import cancel_order, place_order
from paperbull.trading.portfolios import STARTING_CAPITAL
from paperbull.trading.sweeps import fill_at_session_open
from paperbull.trading.triggers import evaluate_tick, fire_trigger
from paperbull.trading.validation import OrderRequest

from .test_ledger import make_portfolio
from .test_schema import make_instrument

OPEN = datetime(2026, 9, 28, 5, 0, tzinfo=UTC)  # Monday 10:30 IST
# The same calendar day, before the 09:15 IST bell. QUEUE_MARKET_BUY places
# its order on a clock pinned here so that `quote_order` sees a shut market
# and the order queues with a reservation instead of filling immediately --
# the only way a *market* buy can still be pending when a later session's
# open prices it, which is the one case a reservation can turn out too small.
PRE_OPEN = datetime(2026, 9, 28, 3, 0, tzinfo=UTC)  # Monday 08:30 IST
TODAY = date(2026, 9, 28)  # OPEN's own IST calendar date
_PAISE = Decimal("0.01")
# `holdings.qty` NUMERIC(18, 8), per alembic/versions/0014_orders_fills_holdings.py.
# The replay in `_qty_rebuilt_from_fills_and_actions` quantizes to this at the
# same points the engine does, which is what keeps invariant 2 an exact
# equality rather than one needing a tolerance.
_QTY_SCALE = Decimal("0.00000001")

BIG = "big"
PENNY = "penny"
PRICES = {BIG: Decimal("1250.00"), PENNY: Decimal("2.00")}
# Far enough below each instrument's own price that a buy at this limit can
# never cross -- this is what keeps the order pending so it reserves cash
# instead of filling.
PENDING_LIMIT_PRICES = {BIG: Decimal("1000.00"), PENNY: Decimal("1.00")}
# How far a gapped-up "today" candle opens above the previous close. A
# reservation carries §4.1's 0.5% buffer on top of the price at placement, so
# a queued market buy can only overdraw if the open clears that buffer by
# more than the cash left behind -- 20% is NSE's own standard circuit band,
# which keeps the generated market a legal one while leaving the gap large
# enough to matter at any percentage the buy strategy draws.
GAP_UP_FACTOR = Decimal("1.20")

# Four kinds of action, not just buy/sell: a pending limit buy makes
# `ledger.reserve` and the reconstruction's outstanding-reservation term
# load-bearing, and cancelling the oldest pending order exercises
# `ledger.release`. Keeping prices fixed per instrument per example (per the
# brief) means the limit above can never cross regardless of how the actions
# are sequenced.
MARKET_BUY = "market_buy"
MARKET_SELL = "market_sell"
LIMIT_BUY_PENDING = "limit_buy_pending"
CANCEL_OLDEST = "cancel_oldest"
# A fifth kind: run the session-open sweep itself, interleaved with the other
# four. Before M2b's fill/trigger work this had nothing to attempt a second
# fill against (see the module-level ruling this test extends); now it does,
# and this is how a cancel racing a sweep, or two sweeps either side of a
# fresh placement, gets generated instead of hand-written.
SESSION_OPEN = "session_open"
# The three kinds M2d Task 15 adds, so §4.7's first invariant is tested
# against the code that enforces it rather than only against the validation
# that fronts it. See the module docstring for which guard each one reaches
# and why no combination of the five above could.
QUEUE_MARKET_BUY = "queue_market_buy"
SET_PLAN = "set_plan"
FIRE_TRIGGER = "fire_trigger"
# M2e Task 3: apply the drawn instrument's corporate action. Without this kind
# the suite would never reach an applied action at all, and invariant 2 would
# pass under any restatement of it -- including the wrong ones the module
# docstring measures. `pct` is unused; the factor comes from `factors` below,
# one per instrument per example, because a real instrument has at most one
# action per ex-date and the schema says so (`uq_corporate_actions_isin_ex_subject`).
CORPORATE_ACTION = "corporate_action"

# What a whole run generated, for the two tallies
# below -- a module-level tally because reaching a guard is a property of the
# run, not of any one example. Hypothesis reports the sequence that failed; it
# cannot report that nothing interesting was ever attempted, which is exactly
# the failure mode M2b's measurement found and this tally closes.
ACTION_COUNTS: Counter[str] = Counter()

# The same reach figures, split by where they came from -- `pinned_*` for the
# two `@example` routes below, `generated_*` for everything Hypothesis drew
# itself. The split is the whole point, and `ACTION_COUNTS` not having it was a
# real defect in the first version of this file: one counter fed by both meant
# the pinned examples guaranteed at least one refusal per side forever, so
# the pinned-route assertion could report "reached both" on a
# run where the search reached neither. Review measured exactly that -- at 200
# examples, generation alone reached zero sell-side refusals on two of five
# fixed seeds and zero *buy*-side on a third, and those runs reported a count
# of 1, which is the pinned example and nothing else.
GUARD_REACH: Counter[str] = Counter()

# The flat depository charge, duplicated here from the `charge_rates` seed
# (alembic/versions/0013_charge_rates.py) for one purpose only: steering
# Hypothesis's search towards the positions it dwarfs (`_sell_headroom`).
# Nothing asserted on reads it, so this copy drifting from the seeded rate
# costs search quality and not correctness -- and
# `test_the_two_pinned_routes_still_reach_both_cash_guards` is what notices if
# it ever drifts far enough to matter, because the pinned sell route lands one
# paisa inside the window this charge defines.
_DP_CHARGE = Decimal("15.34")

# The tail of `_refuse_if_it_overdraws`'s own message (fills.py). Matched
# rather than catching `OrderNotFillable` alone, because `execute_fill` raises
# the same class for an oversell, a suspended instrument and an archived
# portfolio, and counting one of those as an overdraw attempt would make the
# evidence this file reports worthless.
_BELOW_ZERO = "below zero."

# A percentage of live capacity, not an absolute share count -- see the
# module docstring for why an absolute count can never reach the bug this
# test exists to catch. Buys and sells are weighted in opposite directions,
# on top of each still covering the full 1-100 range uniformly:
#
# * A buy's percentage is weighted towards 90-100 because reaching a
#   near-zero balance needs a *run* of several successive "spend nearly all
#   of it" buys -- at a uniform 1-100 draw, that specific run is too rare to
#   show up reliably in only 25 examples.
# * A sell's percentage is weighted towards 1-15 because it is specifically a
#   *small* sale that a low-priced instrument's flat DP charge can dwarf: a
#   sell of a large chunk of a holding raises proceeds large enough to cover
#   the charge easily even from a near-zero cash balance.
_high_pct = st.one_of(
    st.integers(min_value=90, max_value=100),
    st.integers(min_value=90, max_value=100),
    st.integers(min_value=1, max_value=100),
)
_low_pct = st.one_of(
    st.integers(min_value=1, max_value=15),
    st.integers(min_value=1, max_value=15),
    st.integers(min_value=1, max_value=100),
)
_either = st.sampled_from([BIG, PENNY])
# A plan's stop-loss as a percentage of the live price, offset so the drawn
# 1-100 maps onto 0.91x-1.90x: a stop at or above the live price is one
# `evaluate_tick` fires immediately (§4.3's gap case -- the market has already
# passed the level), one below it is a plan that stays armed and does nothing.
# Both outcomes are wanted, weighted 9:1 towards firing because it is the fire
# that reaches `execute_fill`, and `test_triggers.py` already covers the
# decision itself exhaustively as a pure function -- including every way it
# declines to fire, which is why this file does not need an even split.
_plan_pct = st.integers(min_value=1, max_value=100)
# The reservation squeeze's own band, narrower than `_high_pct` and chosen by
# arithmetic rather than by feel. A pending limit buy reserves
# `qty * limit * 1.005 + charges`, so 100 asks for more than the balance and is
# refused outright: 99 is the deepest percentage that is actually accepted, and
# it leaves about half a percent of the balance behind. Two of those span the
# five decades from ten lakh to the [2.06, 15.44) window the sell guard lives
# in -- 1,000,000 to 3,874.47 to 15.74 -- while 95 to 98 leave one to five
# percent and need three or four steps.
#
# Weighted two-thirds onto 99 for a reason the measurements made plain, not for
# depth's own sake: the small position has to be bought *between* the squeeze
# converging and the next squeeze taking the balance below the 2.06 one share
# costs, so a two-step squeeze has far fewer chances to be interrupted than a
# four-step one. `_high_pct` reaches the window only by drawing 99 twice, which
# it does about once in 250 pairs -- which is why a 200-example run using it
# reached the sell guard zero times.
_squeeze_pct = st.one_of(
    st.just(99),
    st.just(99),
    st.integers(min_value=95, max_value=99),
)
# A sell's instrument is weighted towards the low-priced one for the same
# reason its percentage is weighted low: a sell of the ₹1,250 instrument has
# large proceeds almost by construction and can never be the small sale this
# test needs, no matter how small a slice of the holding it asks for.
_mostly_penny = st.one_of(st.just(PENNY), st.just(PENNY), st.just(PENNY), _either)

# Every kind still occurs, but the mix is heavily skewed, and the reason is the
# same one it always was here: every state worth reaching in this file is at
# the end of a *run* of related actions, and each unrelated action in the run's
# way makes it geometrically less likely. Driving cash down to where the flat
# DP charge matters takes a run of buys; the sell guard's route needs a squeeze
# that converges and then three specific actions in order; the buy guard's
# needs a queued buy still pending when a sweep arrives. At an even chance per
# kind none of those is a common event, so the weights below buy frequency for
# the steps that are hardest to land and leave the rest present but thin -- a
# sell can still oversell, a cancel can still release a reservation, and the
# shipped reservation coverage the two `_either` limit buys provide is
# untouched.
#
# Every number below was set against a measurement rather than by feel, and the
# ones that moved the needle are recorded where they apply. The summary: SET_PLAN
# and FIRE_TRIGGER are the two weights the sell guard is most sensitive to, the
# squeeze band is the next, and SESSION_OPEN and QUEUE_MARKET_BUY are both
# deliberately thin because the buy guard was being reached fifty-odd times per
# 400 examples when they were thicker -- far more than evidence needs, at the
# cost of the squeeze they kept dismantling.
action = st.one_of(
    st.tuples(st.just(MARKET_BUY), _high_pct, _either),
    st.tuples(st.just(MARKET_BUY), _high_pct, _either),
    # Two of the four weighted onto the cheap scrip. This is the step that
    # turns a squeezed balance into the small position the DP charge dwarfs,
    # and it has to land *after* the squeeze has converged and before the next
    # squeeze takes the balance below what one share costs -- a narrow slot, so
    # the draw that fills it is made twice as likely rather than left to the
    # even split the other two branches keep.
    st.tuples(st.just(MARKET_BUY), _high_pct, _mostly_penny),
    st.tuples(st.just(MARKET_BUY), _high_pct, _mostly_penny),
    st.tuples(st.just(LIMIT_BUY_PENDING), _high_pct, _either),
    st.tuples(st.just(LIMIT_BUY_PENDING), _high_pct, _either),
    # Four more pending limit buys, on the low-priced instrument and in the
    # squeeze band. This is the cash-squeeze half of the sell guard's route
    # (see the module docstring): a reservation drives derived cash down
    # without building a holding, and the 1.00 limit is the only one whose
    # granularity can land the balance inside the handful of rupees where a
    # flat 15.34 charge outweighs a whole position -- the 1,000.00 limit stalls
    # around 850, because a limit buy's quantity is floored and one share of it
    # already costs more than that. Weighted to four because the squeeze needs
    # a *run* of three or four, and a run is geometrically unlikely in the
    # number of actions a sequence has.
    st.tuples(st.just(LIMIT_BUY_PENDING), _squeeze_pct, st.just(PENNY)),
    st.tuples(st.just(LIMIT_BUY_PENDING), _squeeze_pct, st.just(PENNY)),
    st.tuples(st.just(LIMIT_BUY_PENDING), _squeeze_pct, st.just(PENNY)),
    st.tuples(st.just(LIMIT_BUY_PENDING), _squeeze_pct, st.just(PENNY)),
    st.tuples(st.just(MARKET_SELL), _low_pct, _mostly_penny),
    st.tuples(st.just(MARKET_SELL), _low_pct, _mostly_penny),
    st.tuples(st.just(CANCEL_OLDEST), _low_pct, _either),
    # `pct`/`which` are unused for this kind -- fixed placeholders so the
    # tuple shape every action shares still unpacks the same way. Weighted
    # the same as CANCEL_OLDEST: frequent enough that most sequences call the
    # sweep at least once, including more than once in a row, without
    # swamping the buy-heavy cash-draining geometry the other weights are
    # tuned around -- and both of these are the actions that *undo* a
    # reservation (a cancel releases it, a sweep spends it), so weighting
    # either one higher would keep tearing down the squeeze the sell guard's
    # route is built out of.
    st.tuples(st.just(SESSION_OPEN), st.just(0), st.just(BIG)),
    st.tuples(st.just(SESSION_OPEN), st.just(0), st.just(BIG)),
    # Weighted low for the same reason as SESSION_OPEN, which it depends on:
    # one queued market buy and one sweep is the whole buy-guard route, so
    # frequency buys nothing here, while every extra reservation competes for
    # the same cash the squeeze needs.
    st.tuples(st.just(QUEUE_MARKET_BUY), _high_pct, _either),
    st.tuples(st.just(QUEUE_MARKET_BUY), _high_pct, _either),
    # Weighted high: these two are the last two steps of the sell guard's route
    # and are no-ops whenever the state is not there for them (nothing held, no
    # plan, a stop the price has not reached), so the cost of drawing one at the
    # wrong moment is a skipped action rather than a wasted example.
    # `which` is unused for both -- each acts on the whole book, for the
    # reasons in `_arm_the_book` -- so it is a fixed placeholder, like
    # SESSION_OPEN's.
    st.tuples(st.just(SET_PLAN), _plan_pct, st.just(BIG)),
    st.tuples(st.just(SET_PLAN), _plan_pct, st.just(BIG)),
    st.tuples(st.just(SET_PLAN), _plan_pct, st.just(BIG)),
    st.tuples(st.just(SET_PLAN), _plan_pct, st.just(BIG)),
    st.tuples(st.just(SET_PLAN), _plan_pct, st.just(BIG)),
    st.tuples(st.just(SET_PLAN), _plan_pct, st.just(BIG)),
    st.tuples(st.just(FIRE_TRIGGER), st.just(0), st.just(BIG)),
    st.tuples(st.just(FIRE_TRIGGER), st.just(0), st.just(BIG)),
    st.tuples(st.just(FIRE_TRIGGER), st.just(0), st.just(BIG)),
    st.tuples(st.just(FIRE_TRIGGER), st.just(0), st.just(BIG)),
    st.tuples(st.just(FIRE_TRIGGER), st.just(0), st.just(BIG)),
    st.tuples(st.just(FIRE_TRIGGER), st.just(0), st.just(BIG)),
    # M2e: apply a corporate action. Two branches, **on BIG only**, and
    # `which` is a fixed placeholder for exactly that reason rather than for
    # the "acts on the whole book" reason SET_PLAN's is.
    #
    # Measured, not chosen by feel. An application multiplies a held position's
    # share count while this file holds its price fixed (see the module
    # docstring), so a position that was worth a handful of rupees becomes
    # worth three to five times that -- and a handful of rupees is precisely
    # the window both cash guards are calibrated in, on the PENNY instrument.
    # The controlled measurement: `st.just(BIG)` against `st.just(PENNY)` in
    # these two branches and nothing else changed, so the draw count is
    # identical and there is no stream shift to confound it. Five fixed seeds,
    # 200 examples, the **generated** half only:
    #
    #     seed  BIG buy  BIG sell  BIG adj   PENNY buy  PENNY sell  PENNY adj
    #     1        32       29       81          2          3          35
    #     2        17      132       28          1        144          30
    #     3        36        4        4         21          0          62
    #     4         0       74        2          0          0          62
    #     5        17      177       15        136          0          27
    #     total   102      416      130        160        147         216
    #
    # Read it as a shape, not a ratio. On PENNY the **sell** guard reaches zero
    # at three of five seeds against none of five on BIG, and the **buy** guard
    # degrades more consistently still (2, 1, 21, 0, 136 against 32, 17, 36, 0,
    # 17). That is the reason for the restriction. An earlier version of this
    # comment put a "60x" on it from the seeds 1-3 subset; that figure is not
    # supported and is withdrawn -- seed 2 gives PENNY *more* sell refusals
    # than BIG, which is what a distribution this file documents as bimodal
    # does at n=3.
    #
    # The trade is real and goes the other way too: BIG-only **costs**
    # generated application reach, 130 against 216 over the same five seeds,
    # because a drawn BIG action is less often held at that moment. That is
    # accepted -- an unreached cash guard is a guard nothing tests, while fewer
    # applications is a thinner but still non-empty sample of a property the
    # pinned route guarantees outright.
    #
    # The mechanism is `target`'s own hill-climb as much as the arithmetic:
    # `_sell_headroom` is a min over positions, an application raises the term
    # PENNY contributes, and so every mutation of a promising sequence that
    # inserted one scored worse and the search stopped working that basin.
    #
    # BIG is immune to that for the reason `_mostly_penny` exists: "a sell of
    # the 1,250 instrument has large proceeds almost by construction and can
    # never be the small sale this test needs". A BIG position is never the
    # minimum of `_sell_headroom` while any PENNY position exists, and is
    # already far outside the window when it is the only one held. The
    # generated side therefore exercises an applied action on BIG, and
    # `_SPLIT_ROUTE` pins one on PENNY where the arithmetic is controlled.
    st.tuples(st.just(CORPORATE_ACTION), st.just(0), st.just(BIG)),
    st.tuples(st.just(CORPORATE_ACTION), st.just(0), st.just(BIG)),
)

# `min_size` is 8, not 1, and that is the single change with the largest effect
# on what this file tests. Hypothesis draws short lists by preference, and a
# `min_size=1` list averaged about three actions per example -- measured, not
# assumed: a 200-example run drew 94 SET_PLANs where twelve-action sequences
# would have drawn around 360. The sell guard's route is five actions long and
# the buy guard's is two, so at three actions per example neither was reachable
# at any number of examples. Eight is the shortest floor that leaves room for
# the longer route plus the no-ops a generated sequence is bound to contain;
# `max_size` is raised with it so the band is not a single length.
actions = st.lists(action, min_size=12, max_size=24)

# Each instrument's overnight gap, drawn per example. `False` is the shipped
# behaviour -- "today" opens exactly at the instrument's own pending limit
# price, so a pending limit buy fills at the open and SESSION_OPEN has
# something to attempt invariant 4 against. `True` opens GAP_UP_FACTOR above
# the previous close instead, which is what makes a queued market buy's
# reservation insufficient (the buy guard) and, incidentally, leaves the
# pending limit buys unfilled so their reservations survive for the squeeze
# (the sell guard). Weighted 2:1 towards the gap up for those two reasons;
# `False` stays common because the limit-buy-fills-at-the-open interleaving
# is the coverage M2b added SESSION_OPEN for in the first place. A queued
# market buy fills at the open either way, so neither direction costs
# invariant 4 its reachability.
gaps = st.fixed_dictionaries(
    {
        BIG: st.sampled_from([True, True, False]),
        PENNY: st.sampled_from([True, True, False]),
    }
)

# Each instrument's corporate action, drawn per example: the stored
# `price_factor` and the NSE subject line it was parsed from. Every triple here
# is one `market_data/corporate_actions/parser.py` really produces -- a bonus
# of `new:held` stores `held / (new + held)`, a split stores `new / old` face
# value -- and that claim is **checked by running the parser**, not asserted
# from the regexes. It was wrong once: review found the split subject here read
# "Face value split From Rs 10/- to Rs 2/-", which `parse_subject` resolves to
# `kind=OTHER, price_factor=None`, because `_SPLIT` requires "Per Share" on
# both sides of the ratio. The factor was right and the subject was fiction.
# The string below is the one the repo's own fixture and parser test pin
# (`tests/fixtures/nse/corporate_actions.json`,
# `tests/market_data/test_corporate_actions.py::test_parse_subject`), verified
# to give `kind=SPLIT, price_factor=Decimal("0.2")`.
#
# `price_factor` is the reciprocal of §3.4's ratio, so every factor here
# *increases* the share count: 0.5 doubles, 1/3 triples, 0.2 quintuples,
# 0.75 multiplies by four thirds.
#
# Two of the four do not divide a share count evenly, which is the half that
# matters: 1/3 arrives already rounded to `price_factor`'s own NUMERIC(20,10)
# scale, so `qty / factor` is a repeating decimal at `holdings.qty`'s 8dp and
# the replay has to reproduce the engine's `ROUND_HALF_UP` to agree with it at
# all. A suite drawing only 0.5 and 0.2 would pass with the rounding mode
# unpinned -- the same gap Task 2 found in its own prescribed figures.
#
# Nothing larger than 0.2 is offered on purpose. `holdings.qty` is
# NUMERIC(18, 8), so its integer part holds ten digits; a ten-lakh portfolio
# can hold about 500,000 shares of the 2.00 instrument, and one application
# capped at 5x leaves four digits of headroom. Two factors below 0.2, or an
# uncapped number of factor-bearing applications, would overflow the column.
ACTION_FACTORS = [
    (Decimal("0.5"), ActionKind.BONUS, "Bonus 1:1"),
    (Decimal("0.3333333333"), ActionKind.BONUS, "Bonus 2:1"),
    (Decimal("0.75"), ActionKind.BONUS, "Bonus 1:3"),
    (
        Decimal("0.2"),
        ActionKind.SPLIT,
        "Face Value Split (Sub-Division) - From Rs 10/- Per Share To Rs 2/- Per Share",
    ),
]
factors = st.fixed_dictionaries(
    {BIG: st.sampled_from(ACTION_FACTORS), PENNY: st.sampled_from(ACTION_FACTORS)}
)
# How many **factor-bearing** `corporate_actions` rows one instrument gets per
# example. See `_seed_corporate_actions` for the measurement that chose 2 and
# for the NUMERIC(18, 8) ceiling that stops it being higher. Each instrument
# also gets one dividend row, which is deliberately *not* counted here: a
# dividend carries no `price_factor`, so it multiplies nothing and spends none
# of that ceiling's budget.
_ACTIONS_PER_INSTRUMENT = 2
# The dividend row seeded alongside them, and the reason it exists: without a
# row carrying no `price_factor`, the `price_factor IS NOT NULL` filter in
# `_qty_rebuilt_from_fills_and_actions` is dead code -- review caught that the
# mutation removing it could not fire. It takes a `corporate_action_applications`
# row as well as the action row to reach that filter at all, because the fold
# joins the two; `_seed_corporate_actions` writes both, and says why the second
# one is written rather than earned. A dividend applied against a portfolio
# that holds the stock is the ordinary state of these two tables, not an edge
# case. The subject is the repo's own fixture line, verified to parse to
# `kind=DIVIDEND, price_factor=None`.
_DIVIDEND_SUBJECT = "Dividend - Rs 12 Per Share"
_DIVIDEND_AMOUNT = Decimal("12.0000")


def _buy_qty(pct: int, available_cash: Decimal, price: Decimal) -> Decimal:
    """Whole shares of `price` that `pct`% of `available_cash` affords.

    Deliberately ignores the cash buffer and charges that `cash_required`
    would add on top -- so a high `pct` routinely overshoots by a hair and
    gets rejected (a legitimate no-op), while anything that fits leaves
    roughly that buffer's share of `available_cash` behind. That leftover is
    what a following high-`pct` action converges towards zero, the same
    geometry as the reviewer's own greedy reproduction.
    """
    return ((Decimal(pct) * available_cash) / (Decimal(100) * price)).to_integral_value(
        rounding=ROUND_FLOOR
    )


def _sell_qty(pct: int, held_qty: Decimal) -> Decimal:
    """Linearly interpolate from "sell 1 share" (`pct=1`) to "sell everything
    held" (`pct=100`), rather than a straight percentage of `held_qty`.

    A straight percentage would make even the smallest `pct` sell a large
    absolute quantity once the holding itself is large -- and converging cash
    down to a few rupees by repeatedly buying the ₹2 instrument necessarily
    builds a holding in the hundreds. It is specifically a *small absolute*
    sale (a handful of shares, proceeds of a few rupees) that lets the flat DP
    charge dominate, so `pct` has to control the share count directly,
    independent of how large the holding has grown.
    """
    if held_qty <= 1:
        return Decimal("1") if held_qty >= 1 else Decimal("0")
    steps = ((Decimal(pct - 1) * (held_qty - 1)) / Decimal(99)).to_integral_value(
        rounding=ROUND_FLOOR
    )
    return Decimal("1") + steps


async def _request_for(
    db_session, kind: str, which: str, pct: int, instrument_id: int, portfolio_id: int
) -> OrderRequest:
    """Build the order request for a generated (kind, pct, which) action.

    The share count is derived here, against live state, from the generated
    percentage -- `CANCEL_OLDEST` never reaches here at all, it has no
    request of its own and acts on an existing order instead.
    """
    if kind == MARKET_SELL:
        held = await holding_qty(db_session, portfolio_id=portfolio_id, instrument_id=instrument_id)
        return OrderRequest(
            instrument_id=instrument_id,
            side=OrderSide.SELL,
            type=OrderType.MARKET,
            qty=_sell_qty(pct, held),
            limit_price=None,
            validity=Validity.DAY,
        )
    available = await ledger.balance(db_session, portfolio_id)
    if kind in (MARKET_BUY, QUEUE_MARKET_BUY):
        # One request shape for both: the difference between them is not the
        # order, it is which clock places it. QUEUE_MARKET_BUY passes a clock
        # pinned before the opening bell, so `quote_order` reports the market
        # shut and `place_order` reserves instead of filling.
        return OrderRequest(
            instrument_id=instrument_id,
            side=OrderSide.BUY,
            type=OrderType.MARKET,
            qty=_buy_qty(pct, available, PRICES[which]),
            limit_price=None,
            validity=Validity.DAY,
        )
    assert kind == LIMIT_BUY_PENDING
    limit_price = PENDING_LIMIT_PRICES[which]
    return OrderRequest(
        instrument_id=instrument_id,
        side=OrderSide.BUY,
        type=OrderType.LIMIT,
        qty=_buy_qty(pct, available, limit_price),
        limit_price=limit_price,
        validity=Validity.DAY,
    )


async def _cancel_oldest_pending(
    db_session, clock: FakeClock, portfolio_id: int, redis_client
) -> None:
    """Cancel the oldest still-pending order in this portfolio, or do nothing.

    Every order in one example shares a single `FakeClock` instant, so
    `placed_at` cannot distinguish "oldest" -- `Order.id`, an Identity column,
    reflects insertion order instead. This is instrument-agnostic: the oldest
    pending order is cancelled regardless of which of the two instruments it
    trades.
    """
    oldest = await db_session.scalar(
        select(Order)
        .where(Order.portfolio_id == portfolio_id, Order.status == OrderStatus.PENDING)
        .order_by(Order.id.asc())
        .limit(1)
    )
    if oldest is None:
        return
    # A no-op outcome (nothing pending to cancel any more) is legitimate, not
    # a bug -- same treatment as OrderRejected below.
    with contextlib.suppress(OrderNotCancellable):
        await cancel_order(db_session, clock, order=oldest, redis=redis_client)


async def _live_positions(db_session, *, portfolio_id: int, prices: dict[int, Decimal]):
    """This portfolio's open positions, as (Holding, live price) pairs.

    One query for both instruments, because the two actions below act on the
    whole book rather than on a drawn instrument -- see `_arm_the_book`.
    """
    holdings = (
        await db_session.scalars(
            select(Holding).where(Holding.portfolio_id == portfolio_id, Holding.qty > 0)
        )
    ).all()
    positions = [(holding, prices[holding.instrument_id]) for holding in holdings]
    # Smallest position by market value first. Production's order is whatever
    # Postgres returns (`evaluate_triggers_for` iterates its own result set
    # unordered), so every order is a real possibility and this picks the
    # adverse one -- the same choice §4.3 already makes for a candle whose
    # range holds both a stop and a target, where the pessimistic order is
    # assumed rather than guessed at. It matters here because firing a large
    # position first floods the balance with its proceeds, which is exactly
    # what stops the small position behind it from overdrawing.
    positions.sort(key=lambda pair: pair[0].qty * pair[1])
    return positions


async def _arm_the_book(
    db_session,
    clock: FakeClock,
    redis_client,
    *,
    portfolio_id: int,
    prices: dict[int, Decimal],
    pct: int,
) -> None:
    """Put a stop-loss on every position this portfolio holds, or do nothing.

    Every position rather than a drawn one, and the same reasoning applies to
    `_fire_live_triggers` below. Drawing an instrument meant most of these
    actions landed on the one instrument that happened not to be held -- 85 of
    94 draws in a 200-example run were no-ops for that reason alone -- and the
    sell guard needs a plan and a fire to land on the *same* position as a
    small buy, which that coin flip made three times rarer again. Arming the
    whole book is also the truer model: §4.3's plans are per holding, a trader
    setting stops sets them on what they hold, and no generality is lost
    because a position with no plan is still generated by every sequence that
    draws no SET_PLAN at all.

    The level is `(90 + pct)%` of each position's live price, so nine in ten of
    the plans this generates sit at or above it -- §4.3's gap case, which
    `evaluate_tick` fires on the next FIRE_TRIGGER -- and one in ten sits below
    it and stays armed without firing. Both are wanted; see `_plan_pct`.

    Nothing held is a legitimate no-op, and so is `ExitPlanInvalid`: a holding
    the engine has already driven to zero has no position to attach a plan to,
    which is that guard working rather than a bug to surface.
    """
    ACTION_COUNTS["set_plan_draws"] += 1
    positions = await _live_positions(db_session, portfolio_id=portfolio_id, prices=prices)
    if not positions:
        ACTION_COUNTS["set_plan_skipped_nothing_held"] += 1
        return
    for holding, price in positions:
        stop_loss = (price * Decimal(90 + pct)) / Decimal(100)
        with contextlib.suppress(ExitPlanInvalid):
            await exit_plans.set_plan(
                db_session,
                clock,
                redis_client,
                holding=holding,
                stop_loss=stop_loss,
                target=None,
                exit_date=None,
            )
            ACTION_COUNTS["plan_set"] += 1


async def _fire_live_triggers(
    db_session,
    clock: FakeClock,
    redis_client,
    *,
    portfolio,
    prices: dict[int, Decimal],
) -> None:
    """A tick batch arrives: evaluate every live plan and fire what it crosses.

    This is `evaluate_triggers_for`'s own shape (triggers.py) -- one batch of
    quotes, every watched plan evaluated against it, `fire_trigger` called for
    each decision -- reproduced per portfolio so the assertions around it stay
    about the example's own books. Calling `fire_trigger` is the entire reason
    the action exists: it builds its own `Order` and never calls `validate()`,
    so `execute_fill`'s own cash guard is the only thing between it and a
    negative balance, and it is the one path on which that guard is
    load-bearing (see the module docstring). The decision comes from
    `evaluate_tick`, the production evaluator, rather than being asserted here,
    so a plan the price has not reached is a generated no-op.

    `OrderNotFillable` carrying the guard's own wording is counted as the
    overdraw attempt it is and then rolled back, which is exactly what
    `fire_trigger`'s real callers do with it (`sweeps.py` catches `DomainError`
    and rolls back per plan). Anything else escapes: an oversell is impossible
    here by construction -- `fire_trigger` sells `holding.qty` under the
    holding's own lock -- and a suspended instrument, an archived portfolio or
    an index would each be a genuine bug in a portfolio this file never builds
    one of.

    Returns after the first refusal rather than carrying on down the book: the
    rollback below discards the whole transaction, so the remaining positions
    this call read are expired objects and the next action re-reads them
    anyway.
    """
    ACTION_COUNTS["fire_draws"] += 1
    positions = await _live_positions(db_session, portfolio_id=portfolio.id, prices=prices)
    if not positions:
        ACTION_COUNTS["fire_skipped_nothing_held"] += 1
        return
    for holding, price in positions:
        plan = await exit_plans.get_plan(db_session, holding_id=holding.id)
        if plan is None:
            ACTION_COUNTS["fire_skipped_no_plan"] += 1
            continue
        decision = evaluate_tick(plan, ltp=price)
        if decision is None:
            # The stop sits below the live price: a live plan that correctly
            # does nothing. Counted rather than silently skipped because the
            # balance between this and `trigger_fired` is what says whether the
            # fire half of the strategy is working at all.
            ACTION_COUNTS["fire_skipped_not_reached"] += 1
            continue
        if not await _fire_one(
            db_session, clock, redis_client, portfolio=portfolio, plan=plan, decision=decision
        ):
            return


async def _fire_one(
    db_session, clock: FakeClock, redis_client, *, portfolio, plan, decision
) -> bool:
    """Fire one decision. False when the cash guard refused it (and rolled back)."""
    try:
        order = await fire_trigger(
            db_session,
            clock,
            plan=plan,
            decision=decision,
            data_quality=DataQuality.LIVE,
            redis=redis_client,
        )
    except OrderNotFillable as exc:
        if _BELOW_ZERO not in str(exc):
            raise
        ACTION_COUNTS["overdraw_refused_sell"] += 1
        # Rolled back exactly as `fire_trigger`'s real callers do: the refused
        # fill itself left no partial work (every raise in `execute_fill`
        # precedes its first write), but `fire_trigger` had already inserted
        # the sell order it was about to fill, and production never keeps that
        # -- sweeps.py discards it with this same rollback.
        await db_session.rollback()
        # `rollback` expires every object in the identity map, not just the
        # ones this call touched, and `portfolio` is read by the very next
        # action (`place_order` reads `portfolio.id` before its first await,
        # where a lazy load cannot be awaited and raises `MissingGreenlet`).
        # Reloading it here is what keeps the sequence runnable past a refusal;
        # every other object the loop needs is held as a plain int instead.
        await db_session.refresh(portfolio)
        return False
    if order is not None:
        ACTION_COUNTS["trigger_fired"] += 1
    return True


async def _seed_corporate_actions(
    db_session,
    clock: FakeClock,
    *,
    portfolio_id: int,
    instrument: tuple[int, str, str],
    factor: tuple[Decimal, ActionKind, str],
) -> None:
    """Put this instrument's corporate actions in the table, **unapplied**.

    Seeded at setup rather than created by the action that applies them, and
    that ordering is deliberate: it is what `corporate_actions` really looks
    like between the 07:30 NSE ingest and the applier that comes after it, and
    it is the only way `_qty_rebuilt_from_fills_and_actions`'s join against
    `corporate_action_applications` carries any weight. Created on demand,
    every row would be applied the instant it existed, so a fold that ignored
    the application record entirely would agree with the engine on every
    example and the join would be untested. Seeded here, an example that draws
    no CORPORATE_ACTION at all still has rows in `corporate_actions` with no
    application behind them, which must not be folded in -- which is most
    examples.

    `_ACTIONS_PER_INSTRUMENT` rows, one ex-date apart, sharing the drawn
    factor. Two rather than one is a measurement rather than a preference:
    with one, a draw landing early -- before the sequence had bought anything
    -- spent the instrument's only action on a position that did not exist
    yet, and every later draw on it was a skip. At 200 examples that was 319
    draws yielding 169 applications against nothing, 131 skips and **19**
    against a real position; a second row doubled the last figure. It is also
    the truer model: a bonus and then another one is an ordinary year for an
    Indian listed company, and Task 6's sweep applies every unapplied action
    with `ex_date <= today` in one pass.

    Two is the ceiling, and `holdings.qty` NUMERIC(18, 8) is why. About
    500,000 shares of the 2.00 instrument, compounded twice at the deepest
    factor offered (0.2, so 25x), is 1.25e7 against the ten digits that
    column's integer part holds.

    **Plus one dividend row, which is what makes the fold's
    `price_factor IS NOT NULL` filter mean anything, and the row alone is not
    enough to do it.** Review's reading was that without a factorless row the
    mutation removing that filter cannot fire, and it was right: a table
    containing only factor-bearing rows cannot tell a fold that reads every
    row from one that reads only the rows that scale a quantity. The dividend
    row carries no factor, so it compounds nothing and spends none of the
    ceiling above -- which is why `_ACTIONS_PER_INSTRUMENT` counts only the
    factor-bearing rows.

    **It needs a `corporate_action_applications` row of its own, and this is
    the fix wave's F3.** The dividend used to be seeded `applied_at`-stamped
    and nothing else, which was exactly right while the fold's source was
    `corporate_actions.applied_at IS NOT NULL` (commit `992215d`: left
    unapplied instead, the stamp filter threw it out before the factor filter
    was reached, and the mutation removing the factor filter still passed
    seven green tests). Commit `63c5757` then changed the fold's source to a
    join against `corporate_action_applications` -- and this row had no
    application row, so the **join** discarded it and the factor filter was
    dead again. Measured the second time around exactly as the first:
    deleting that line left 8 passed. So the application row below is
    inserted directly, which is what the fold actually reads.

    What this file deliberately does **not** do is credit the cash, and the
    direct insert is how both facts hold at once. Crediting would mean
    teaching `_cash_rebuilt_from_fills` about `cash_ledger` entries that have
    no fill behind them -- i.e. reopening invariant 3 -- for no gain to the
    quantity invariant this file owns. The fold needs only the join to hit, so
    the row is written rather than earned: it says "this dividend was applied
    to this portfolio and it moved no shares", which is exactly the fact the
    replay has to respect, and the only fact about it the replay reads.
    """
    price_factor, kind, subject = factor
    instrument_id, isin, symbol = instrument
    for index in range(_ACTIONS_PER_INSTRUMENT):
        db_session.add(
            CorporateAction(
                instrument_id=instrument_id,
                isin=isin,
                symbol=symbol,
                # One day apart, so the row applied first also has the earlier
                # ex-date, and so `uq_corporate_actions_isin_ex_subject` is
                # satisfied without inventing a subject line the parser would
                # never produce. **After TODAY, since T12-R4**: the applier now
                # scales only what was held at the ex-date, dated by `fills`
                # against midnight IST, and every fill this file books is on
                # TODAY. Dated TODAY or earlier, each one would be a
                # post-ex-date purchase the action must not scale, and every
                # generated application would adjust nothing. Dated after it,
                # each application is the on-time path -- the whole holding
                # held, scaled -- which is what this file's fold and counters
                # are about. The late path has its own witness,
                # `test_the_replay_folds_a_late_factor_at_its_ex_date_boundary`.
                ex_date=TODAY + timedelta(days=1 + index),
                record_date=None,
                kind=kind.value,
                price_factor=price_factor,
                dividend_amount=None,
                subject=subject,
                created_at=clock.now(),
                applied_at=None,
            )
        )
    settled = OPEN - timedelta(days=1)
    dividend = CorporateAction(
        instrument_id=instrument_id,
        isin=isin,
        symbol=symbol,
        # Earlier than every factor-bearing row above, deliberately: if the
        # driver's `order_by` ever stopped filtering it out, it would be
        # the *first* row selected and would trip that function's own
        # `price_factor is not None` assertion immediately, rather than
        # lurking until some later example happened to reach it.
        ex_date=TODAY - timedelta(days=_ACTIONS_PER_INSTRUMENT),
        record_date=None,
        kind=ActionKind.DIVIDEND.value,
        price_factor=None,
        dividend_amount=_DIVIDEND_AMOUNT,
        subject=_DIVIDEND_SUBJECT,
        created_at=clock.now(),
        # **Seeded already applied**, unlike the rows above. This is no longer
        # what the fold reads -- the application row below is -- but it is
        # still what keeps `_apply_corporate_action`'s own `applied_at IS
        # NULL` selection from ever handing this row to the applier, which
        # would credit cash (see that function, and this docstring, on why
        # that is not wanted here).
        applied_at=settled,
    )
    db_session.add(dividend)
    # Flushed for the id, which the application row needs. **This row is the
    # only reason the fold's `price_factor IS NOT NULL` filter guards
    # anything**: the fold joins `corporate_action_applications`, so an action
    # with no application row for this portfolio never reaches that filter at
    # all. Written directly rather than by applying the dividend, because
    # applying it would credit cash and reopen invariant 3 -- see this
    # function's own docstring. A dividend settled the day before this
    # session, recorded against this portfolio, is the ordinary way the two
    # tables hold one.
    await db_session.flush()
    db_session.add(
        CorporateActionApplication(
            corporate_action_id=dividend.id, portfolio_id=portfolio_id, applied_at=settled
        )
    )


async def _apply_corporate_action(
    db_session, clock: FakeClock, redis, *, portfolio_id: int, instrument_id: int
) -> None:
    """Select this instrument's oldest unapplied corporate action and hand it
    to the engine's own applier.

    **This used to contain a stand-in applier of its own, and deleting that
    was Task 4's closing step.** While it existed, this file validated the
    stand-in's arithmetic and ordering rather than the engine's, and the two
    were free to diverge silently forever with the suite still green. What is
    left here is the *driver* -- the shape Task 6's sweep will have, minus the
    sweep -- and `trading/corporate_actions.apply_to_portfolio` is what
    actually moves the numbers.

    Four things survived the swap because they are this file's, not the
    applier's:

    1. **The selection.** `applied_at IS NULL`, oldest `ex_date` first,
       because that is what §3.4 says an action is. An instrument has
       `_ACTIONS_PER_INSTRUMENT` factor-bearing rows (seeded by
       `_seed_corporate_actions`), so a draw past that is a generated no-op --
       a small preview of what Task 5 has to guarantee under concurrency.
    2. **`ACTION_COUNTS["corporate_action_adjusted_a_position"]`**, read from
       the quantity held *before* the application, because the applier has
       overwritten it by the time it returns. That counter is the entire
       subject of
       `test_the_pinned_corporate_action_route_still_adjusts_a_held_position`,
       and it is counted only when there was really a position to multiply:
       an application against a closed or never-opened holding is arithmetic
       on zero and proves nothing about the replay, so folding it into the
       same tally would report reach the run did not have -- the same defect
       the pinned/generated split exists to prevent.
    3. **The `applied_at` stamp**, which the applier deliberately does not
       write: `corporate_actions` has no `portfolio_id`, so `applied_at` is
       one *global* stamp, and a function scoped to one portfolio that set it
       would claim coverage the other portfolios' holdings do not have.
       Stamping it is the sweep's job, and here this driver stands in for the
       sweep.
    4. **The commit**, for the same reason -- `apply_to_portfolio` leaves it
       to its caller (except through `cancel_order`, which commits
       internally; that only means the work lands a moment earlier).

    **The clock advances by a second either side of the stamp, and the two
    advances are not equally load-bearing -- only the one after the stamp is.**
    The replay below orders fills against applications by timestamp, and `buy
    then split` (200 shares) is a different position from `split then buy`
    (100), so an ambiguous order is a wrong answer rather than an awkward one.
    Every other action in this file shares one frozen instant, so without these
    the stamp ties with the fills either side of it -- and the fold's `kind`
    tie-break resolves a tie by putting fills *first*:

    * a fill that truly **preceded** the action and ties with it is still
      folded first, which is the right answer. So removing the **pre**-stamp
      advance changes no result, and review proved that by running exactly that
      mutation: it passed as a clean six-test run. An earlier version of this
      docstring claimed both advances were load-bearing, inferred from a
      mutation that removed *both* -- which conflated them.
    * a fill that truly **followed** the action and ties with it is folded
      first too, which is wrong by the whole factor. So removing the
      **post**-stamp advance fails loudly: `77 == 154`, and `300 == 250` on the
      deterministic pair. That one is the guarantee.

    Both are kept anyway, and on purpose: with both, "an application never
    shares an instant with a fill" is literally true, which leaves the
    tie-break as belt-and-braces instead of the thing holding the fold up. A
    reader changing either should know which one they are spending.

    Advancing here and nowhere else means an example that draws no application
    keeps exactly the timings -- and therefore the arithmetic -- every figure
    measured in this file was measured against. A second is arbitrary but safe:
    the whole sequence stays inside OPEN's own trading session and its own IST
    calendar date, which is what `sessions`, DAY validity and the TODAY candle
    are all read against.

    **`price_factor IS NOT NULL` is in the selection, not just the fold --
    and it is currently redundant, deliberately.** The instrument's dividend
    row is seeded *already applied* (see `_seed_corporate_actions`), so
    `applied_at IS NULL` above already excludes it and this predicate guards
    nothing today: removing it leaves the suite green. It is kept as
    defence-in-depth, because **production's normal state is the opposite** --
    dividend rows sit in that table unapplied between the ingest and whatever
    settles them -- and the moment one is seeded unapplied here, this
    predicate is what stops a dividend being credited to this file's
    portfolio. The real applier would credit it (§3.4 settles a dividend in
    cash), and that would mean teaching `_cash_rebuilt_from_fills` about
    `cash_ledger` entries with no fill behind them, i.e. reopening invariant 3
    for no gain to the quantity invariant this file owns.

    An earlier version of this paragraph claimed the dividend was seeded
    unapplied and that this predicate was what excluded it. That was false in
    both halves, and was caught by the re-review of the very fix round that
    introduced it -- which is worth leaving on the record, because a redundant
    guard described as a live one is how a later reader comes to believe a
    filter is load-bearing when the data has quietly stopped reaching it.

    **`redis` is new on this signature and is the applier's, not this
    driver's.** §3.4 cancels a split's pending limit orders, the applier does
    that through `cancel_order`, and `cancel_order` needs Redis to settle the
    watch set and publish the `order_update` event. So an application drawn
    on an instrument this example also has a pending limit order on now
    cancels it and releases its reservation -- a real behaviour change in this
    file, and one `_cash_rebuilt_from_fills` already handles, because a
    cancelled order is no longer `PENDING` and its reservation is no longer
    outstanding.
    """
    ACTION_COUNTS["corporate_action_draws"] += 1
    action = await db_session.scalar(
        select(CorporateAction)
        .where(
            CorporateAction.instrument_id == instrument_id,
            CorporateAction.applied_at.is_(None),
            CorporateAction.price_factor.is_not(None),
        )
        .order_by(CorporateAction.ex_date.asc(), CorporateAction.id.asc())
        .limit(1)
    )
    if action is None:
        ACTION_COUNTS["corporate_action_skipped_already_applied"] += 1
        return

    clock.advance(timedelta(seconds=1))
    held_before = await holding_qty(
        db_session, portfolio_id=portfolio_id, instrument_id=instrument_id
    )
    applied = await apply_to_portfolio(
        db_session, clock, action=action, portfolio_id=portfolio_id, redis=redis
    )
    if held_before > 0:
        ACTION_COUNTS["corporate_action_adjusted_a_position"] += 1
    else:
        ACTION_COUNTS["corporate_action_nothing_to_adjust"] += 1
    if applied.plan_adjusted:
        ACTION_COUNTS["corporate_action_adjusted_a_plan"] += 1
    ACTION_COUNTS["corporate_action_cancelled_orders"] += len(applied.cancelled_order_ids)
    action.applied_at = clock.now()
    await db_session.commit()
    clock.advance(timedelta(seconds=1))


async def _sell_headroom(
    db_session, *, portfolio_id: int, balance: Decimal, prices: dict[int, Decimal]
) -> Decimal | None:
    """How much room the smallest live position has before a sale overdraws.

    `execute_fill`'s sell guard refuses when `balance + proceeds - charges` is
    negative, and on a cheap position the charges are the flat DP charge and
    nothing else that survives rounding to paise. So this is that same figure,
    for the whole of each position (a trigger fire sells `holding.qty` in full),
    taking the worst one -- and `None` when nothing at all is held, which is
    not a small number but the absence of one.

    Used only to steer Hypothesis (`target` in the test below), never asserted
    on: it is deliberately an approximation of the engine's arithmetic rather
    than a second copy of it, and nothing about whether the invariants hold
    depends on it being exact. Positions are read in one query rather than per
    instrument because this runs after every generated action.
    """
    rows = (
        await db_session.execute(
            select(Holding.instrument_id, Holding.qty).where(
                Holding.portfolio_id == portfolio_id, Holding.qty > 0
            )
        )
    ).all()
    headrooms = [
        balance + Decimal(qty) * prices[instrument_id] - _DP_CHARGE
        for instrument_id, qty in rows
        if instrument_id in prices
    ]
    return min(headrooms) if headrooms else None


class _GuardRefusals(logging.Handler):
    """Collects the §4.7 cash-guard refusals `fill_at_session_open` swallows.

    The sweep absorbs `OrderNotFillable` per order and logs it (sweeps.py),
    which is right for production -- one refused order must not abort every
    other portfolio's fills -- and invisible to a test that only watches
    exceptions. Since the *buy* guard is reachable only through that sweep,
    this handler is the only place its refusals can be observed at all.

    Matched on the log call site as well as the guard's wording: the
    queued-order loop and the trigger pass log different messages and carry
    different first arguments (an order id, a plan id), and only the former
    can be either side of the book. A trigger pass refusal is always a sell,
    because `fire_trigger` only ever builds one.
    """

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self.refused_order_ids: list[int] = []
        self.refused_triggers = 0

    def emit(self, record: logging.LogRecord) -> None:
        exc = record.exc_info[1] if record.exc_info else None
        if not isinstance(exc, OrderNotFillable) or _BELOW_ZERO not in str(exc):
            return
        message = str(record.msg)
        if "the fill was refused" in message and record.args:
            self.refused_order_ids.append(int(record.args[0]))  # type: ignore[arg-type,index]
        elif "trigger evaluation failed" in message:
            self.refused_triggers += 1

    async def drain(self, db_session, *, portfolio_id: int) -> None:
        """Fold what the sweep refused into `ACTION_COUNTS`, by side.

        Resolved by querying the order rather than parsed out of the log line,
        because the side is the one thing the message does not carry and the
        only thing that says which guard was reached.

        Counted for `portfolio_id` only, which is not a detail. This sweep is
        market-wide and the examples before this one left their own portfolios
        committed, so every call re-attempts (and re-refuses) their leftover
        pending orders too -- an unfiltered tally reported the same handful of
        refusals once per later example and read as two thousand attempts
        instead of the dozen that were really generated.
        """
        ACTION_COUNTS["overdraw_refused_sell"] += self.refused_triggers
        self.refused_triggers = 0
        if not self.refused_order_ids:
            return
        sides = (
            await db_session.scalars(
                select(Order.side).where(
                    Order.id.in_(self.refused_order_ids), Order.portfolio_id == portfolio_id
                )
            )
        ).all()
        for side in sides:
            key = "overdraw_refused_buy" if side == OrderSide.BUY else "overdraw_refused_sell"
            ACTION_COUNTS[key] += 1
        self.refused_order_ids.clear()


async def _cash_rebuilt_from_fills(db_session, portfolio_id: int) -> Decimal:
    """Independent reconstruction of cash: never reads cash_ledger.

    Starting capital, minus every buy's turnover, plus every sell's turnover,
    minus every fill's own charges, minus whatever is still reserved against
    a pending order. Agreeing with `ledger.balance` despite being computed
    from a disjoint set of tables (`orders`/`fills` here, `cash_ledger` there)
    is what makes invariant 3 a real check. This sums across both
    instruments at once -- cash is portfolio-wide, not per-instrument.
    """
    rows = (
        await db_session.execute(
            select(Order.side, Fill.qty, Fill.price, Fill.charges_total)
            .join(Fill, Fill.order_id == Order.id)
            .where(Order.portfolio_id == portfolio_id)
        )
    ).all()
    cash = STARTING_CAPITAL
    for side, qty, price, charges_total in rows:
        # ROUND_HALF_UP to agree with fills.py's own turnover rounding by
        # construction, not by accident -- and unlike the old fixed-price
        # version of this test, the ₹2.00 instrument's turnover really can
        # land on a rounding boundary, so this is no longer a formality.
        turnover = (Decimal(qty) * Decimal(price)).quantize(_PAISE, rounding=ROUND_HALF_UP)
        cash += turnover if side == OrderSide.SELL else -turnover
        cash -= Decimal(charges_total)
    outstanding = (
        await db_session.scalars(
            select(Order.reserved_amount).where(
                Order.portfolio_id == portfolio_id,
                Order.status == OrderStatus.PENDING,
                Order.reserved_amount.is_not(None),
            )
        )
    ).all()
    for reserved in outstanding:
        cash -= Decimal(reserved)
    return cash.quantize(_PAISE)


async def _qty_rebuilt_from_fills_and_actions(
    db_session, *, portfolio_id: int, instrument_id: int
) -> Decimal:
    """§4.7's invariant 2, recomputed: *"Sum(buy fill qty) - Sum(sell fill qty)

    (adjusted for corporate actions)"*, as a replay of the two logs that move
    a quantity rather than a quotient of two aggregates. See the module
    docstring for the measurements that rule the quotient out.

    Reads `fills` (through its order's side) and the applied rows of
    `corporate_actions`, and nothing else -- never `holdings`, which is the
    table it exists to check. The division and the 8dp `ROUND_HALF_UP` are
    written out here rather than delegated to
    `trading/corporate_actions.adjust`, for the same reason
    `_cash_rebuilt_from_fills` writes out `fills.py`'s turnover rounding: an
    inverted factor in the engine must not invert in the check as well.

    Only actions carrying a `price_factor` take part. A dividend's row has
    none, and a dividend moves cash rather than shares -- and that predicate is
    not theoretical here: `_seed_corporate_actions` puts a dividend **and its
    application row** on every instrument of every example, so removing it
    folds a `None` factor into a division. The application row is the half
    that matters, and it had to be added for this to be true (fix wave F3):
    the join below is what reaches this filter, so a dividend with no
    application row is discarded one clause earlier and the filter guards
    nothing. Measured both before and after that fixture change by deleting
    this line: 8 passed before, red after.

    **Ordering.** Fills commute with each other -- they are signed addition --
    so ties among them are harmless, and for those the tie-break below only
    fixes a deterministic order rather than a meaningful one. An application
    never shares an instant with a fill, because `_apply_corporate_action`
    advances the clock either side of its stamp.

    **What the `kind` tie-break does if that ever breaks is asymmetric, and an
    earlier version of this docstring had it backwards.** It sorts fills
    *before* adjustments, so on a tie:

    * a fill that truly preceded the action is folded first, which is the
      **right** answer, reached **silently**. So a tie on that side hides
      itself -- which is why removing `_apply_corporate_action`'s *pre*-stamp
      advance passes as a clean run.
    * a fill that truly followed the action is also folded first, which is the
      **wrong** answer, and wrong by the whole factor, so it fails loudly. That
      is the side the *post*-stamp advance protects, and the side the mutation
      evidence comes from.

    So the tie-break is not a safety net for both directions. It is a
    deterministic order for the harmless case and a loud failure for one of the
    two harmful ones; the post-stamp advance is what keeps either from arising.

    **Scope: this reads `corporate_action_applications`, per portfolio, and
    not `corporate_actions.applied_at`.** An earlier version read the global
    stamp as "applied to every holding of this instrument". That was never
    quite the same question this fold asks -- it rebuilds **one** portfolio's
    quantity -- and once Task 6's sweep existed it became measurably false.

    The sweep stamps the global `applied_at` only once **every** candidate
    portfolio has succeeded, which is what makes it safe to re-run. So a NULL
    stamp means "unapplied **somewhere**", not "unapplied everywhere", and for
    a portfolio on the applied side of that boundary the global stamp gives
    the wrong answer by the whole factor. It needs no exception to reach: the
    sweep is a Celery job, so a worker restart between two portfolios' commits
    leaves exactly that state with nothing having failed. See
    `test_the_replay_is_true_for_a_portfolio_applied_before_the_sweep_stamped`,
    which fails with `100.00000000 != 200.00000000` against the old source.

    Reading the per-portfolio row also makes this check **stronger** rather
    than merely correct: the global stamp cannot distinguish a sweep that
    stamped from one that actually applied, and this can. Deleting the gate's
    `INSERT` in `_record_application` now falsifies this fold's ordinary
    examples; against the global stamp it did not, because the fixture set
    that stamp regardless.

    **Deliberately not a union of the two sources.** A global stamp with no
    row for this portfolio means the portfolio was *excluded* -- archived with
    a dividend, a non-holder, or (once §5 exists) a model portfolio -- and an
    excluded holding must not be folded. Accepting "stamp OR row" would
    reintroduce the same falsity in the opposite direction.

    `price_factor` still comes from `corporate_actions` and is still required
    non-NULL: a dividend has an application row too -- in production because
    the sweep records every pair it visits, and in this file because
    `_seed_corporate_actions` writes one -- and it moves cash rather than
    quantity, so it has no business in a quantity fold.
    """
    fills = (
        await db_session.execute(
            select(Fill.filled_at, Order.side, Fill.qty)
            .select_from(Order)
            .join(Fill, Fill.order_id == Order.id)
            .where(Order.portfolio_id == portfolio_id, Order.instrument_id == instrument_id)
        )
    ).all()
    adjustments = (
        await db_session.execute(
            select(
                CorporateActionApplication.applied_at,
                CorporateAction.ex_date,
                CorporateAction.price_factor,
            )
            .select_from(CorporateActionApplication)
            .join(
                CorporateAction,
                CorporateAction.id == CorporateActionApplication.corporate_action_id,
            )
            .where(
                CorporateActionApplication.portfolio_id == portfolio_id,
                CorporateAction.instrument_id == instrument_id,
                CorporateAction.price_factor.is_not(None),
            )
        )
    ).all()
    # (when, 0 for a fill / 1 for an adjustment, the signed qty or the factor)
    events: list[tuple[datetime, int, Decimal]] = [
        (at, 0, Decimal(qty) if side == OrderSide.BUY else -Decimal(qty)) for at, side, qty in fills
    ]
    # **A factor takes effect at the earlier of its claim and its ex-date
    # boundary, midnight IST** (T12-R4). An on-time claim is made at 08:45,
    # before any fill of the ex-date can exist, so the two agree; a late one
    # must not reach the fills made since the ex-date began, which were already
    # in the exchange's adjusted shares. Written out here, not imported from
    # the engine's `_ex_date_boundary`, for the reason the division is.
    events += [
        (min(at, datetime.combine(ex_date, time.min, tzinfo=IST).astimezone(UTC)), 1, Decimal(f))
        for at, ex_date, f in adjustments
    ]
    events.sort(key=lambda event: (event[0], event[1]))

    qty = Decimal("0")
    for _, kind, value in events:
        if kind == 0:
            qty += value
        else:
            qty = (qty / value).quantize(_QTY_SCALE, rounding=ROUND_HALF_UP)
    return qty


# Both guards' routes, pinned, and held as constants rather than written into
# the decorators directly so that the test body can recognise them and keep
# their refusals out of the generated tally (see `GUARD_REACH`).
#
# Hypothesis runs explicit examples before it generates anything, so these two
# make reaching `_refuse_if_it_overdraws` deterministic: delete either call and
# this test produces a falsifying example on *every* run. That is not a
# convenience, it is the only thing making this file a regression test.
#
# Generation alone is bimodal -- it either finds the sell-side basin or it never
# does. Review measured that over five fixed seeds with these examples neutered:
#
#     max_examples=200, generation only            max_examples=400 (review)
#     seed  buy  sell  states a sale would         seed  buy  sell
#                      have overdrawn
#     1       9   127   1283                       2      45     0
#     2      29     0    123                       4      48   146
#     3      71   152   1084                       5       3   650
#     4      21     0      0
#     5       0   120    916
#
# Three of five seeds reach zero on one side at 200 -- and it is not always the
# sell side, seed 5 reaches zero buys -- while seed 2 is still zero sell-side at
# 400, so raising the budget doubles the cost and buys no reliability. The third
# column is why not even a weaker assertion will do: on seed 4 the search never
# so much as *reaches* a position a sale would overdraw, so there is no
# precondition to assert either. Generated reach is therefore reported and never
# asserted; see `test_the_two_pinned_routes_still_reach_both_cash_guards`.
#
# **M2e: those figures are no longer reproducible seed-for-seed, and the
# previous version of this comment claiming they were is now false.** The table
# above is kept because its *conclusion* -- the basin is bimodal, so generated
# reach may not be asserted -- is what it was recorded for, and that still
# holds. What changed is the draw stream: `@given` now takes a third argument
# (`factors`) and `action` has two more branches, so seed N no longer names the
# same 200 examples it named in M2d. Re-measured at 200 examples on the file as
# it now stands, with these examples still pinned:
#
#     seed  buy  sell  adjustments against a real position (generated)
#     1      32    29   81
#     2      17   132   28
#     3      36     4    4
#
# Both sides are still reached on all three, and the bimodality is still
# visible (seed 3's four sell-side refusals against seed 2's 132). The figure
# that moved the most is the third column, and the measurement that put the
# generated CORPORATE_ACTION draws on BIG only is written above `action`'s own
# branches -- on PENNY, the same three seeds gave 0, 2 and 0 sell-side.
#
# Every figure above is generation only. The counts this file prints are split
# into `pinned_*` and `generated_*` so that the two can never again be added up
# and read as one number, which is exactly how the first version of this file
# came to claim coverage it did not have.
#
# Both routes are padded to `min_size` with leading actions that are no-ops on
# an untouched portfolio (nothing held to sell or plan, nothing pending to
# cancel), so the route itself reads as the tail of each list.
_SELL_GUARD_ROUTE = {
    # Two pending limit buys at the 1.00 limit reserve 996,125.53 and then
    # 3,858.73, taking derived cash from ten lakh to 15.74 with nothing held; a
    # market buy of what is left takes seven shares at 2.05 for 14.35, leaving
    # 1.38; a stop at or above 2.00 then fires, and selling those seven shares
    # raises 13.65 against charges of 15.35. The engine is asked to settle at
    # -0.32 and refuses.
    "sequence": [
        (MARKET_SELL, 5, PENNY),
        (CANCEL_OLDEST, 1, BIG),
        (SET_PLAN, 50, BIG),
        (FIRE_TRIGGER, 0, BIG),
        (MARKET_SELL, 5, BIG),
        (CANCEL_OLDEST, 1, PENNY),
        (FIRE_TRIGGER, 0, BIG),
        (LIMIT_BUY_PENDING, 99, PENNY),
        (LIMIT_BUY_PENDING, 99, PENNY),
        (MARKET_BUY, 95, PENNY),
        (SET_PLAN, 50, BIG),
        (FIRE_TRIGGER, 0, BIG),
    ],
    # Irrelevant to this route -- it never runs the sweep -- so it takes the
    # shipped direction rather than inventing a gap this example does not use.
    "gap_up": {BIG: False, PENNY: False},
    # Equally irrelevant: this route draws no CORPORATE_ACTION, so no action
    # row is ever created and nothing reads these. Supplied because `@example`
    # must name every argument `@given` draws.
    "factors": {BIG: ACTION_FACTORS[0], PENNY: ACTION_FACTORS[0]},
}
_BUY_GUARD_ROUTE = {
    # A market buy queued before the bell reserves 950,847.49 against a 2.10
    # worst case, a pending limit buy squeezes what is left, and the session
    # opens 20% higher: the sweep prices the queued order at 2.50 and needs
    # 1,126,336 for an order that reserved 950,847. The difference has to come
    # out of cash that is no longer there, and the engine refuses.
    "sequence": [
        (MARKET_SELL, 5, PENNY),
        (CANCEL_OLDEST, 1, BIG),
        (SET_PLAN, 50, BIG),
        (FIRE_TRIGGER, 0, BIG),
        (MARKET_SELL, 5, BIG),
        (CANCEL_OLDEST, 1, PENNY),
        (FIRE_TRIGGER, 0, BIG),
        (SET_PLAN, 50, BIG),
        (MARKET_SELL, 5, PENNY),
        (QUEUE_MARKET_BUY, 90, PENNY),
        (LIMIT_BUY_PENDING, 95, PENNY),
        (SESSION_OPEN, 0, BIG),
    ],
    "gap_up": {BIG: True, PENNY: True},
    "factors": {BIG: ACTION_FACTORS[0], PENNY: ACTION_FACTORS[0]},
}
# The third pinned route, and the one M2e adds. Generation reaches an applied
# action on its own -- the measured counts are in the report and in
# `test_the_pinned_corporate_action_route_still_adjusts_a_held_position`'s
# printout -- but this file's own history is the argument for pinning it
# anyway: M2b measured that a guard reached "only sometimes" is a guard that
# some runs do not test at all, and the generated basin here is no more
# guaranteed than the cash guards' was. With this example, deleting the
# adjustment term from `_qty_rebuilt_from_fills_and_actions` -- i.e. reverting
# invariant 2 to the unadjusted sum -- produces a falsifying example on
# *every* run rather than on some.
#
# It is built to break all three wrong shapes at once:
#
# * a fill lands before PENNY's first action and more after it, so a
#   cumulative factor over aggregates is off (the docstring's 300-vs-250);
# * PENNY's two actions are applied either side of a buy and a sell follows
#   both, so a replay that ignored ordering, or only tracked buys, is off;
# * PENNY is drawn a third time, past `_ACTIONS_PER_INSTRUMENT`, and must be a
#   no-op -- an applier that ignored `applied_at` would cube the factor;
# * BIG's action is applied while nothing is held and *then* BIG is bought,
#   so a fold that multiplied every fill by every factor regardless of when
#   it happened would be off there too.
#
# PENNY's pinned factor is 1/3, because it is the case whose quotient does not
# terminate at `holdings.qty`'s 8dp: it is what makes the replay's own
# `ROUND_HALF_UP` load-bearing rather than decorative. It is also the only
# place in this file where an application lands on PENNY at all -- the
# generated kind is restricted to BIG, for the measured reason above `action`'s
# own CORPORATE_ACTION branches -- so the pinned route is what keeps the cheap
# instrument covered without letting generation near the cash-guard windows.
_SPLIT_ROUTE = {
    "sequence": [
        (MARKET_SELL, 5, PENNY),
        (CANCEL_OLDEST, 1, BIG),
        (MARKET_BUY, 10, PENNY),
        (SET_PLAN, 50, BIG),
        (CORPORATE_ACTION, 0, PENNY),
        (MARKET_BUY, 10, PENNY),
        (CORPORATE_ACTION, 0, PENNY),
        (MARKET_SELL, 20, PENNY),
        (CORPORATE_ACTION, 0, PENNY),
        (CORPORATE_ACTION, 0, BIG),
        (MARKET_BUY, 10, BIG),
        (MARKET_SELL, 5, BIG),
    ],
    "gap_up": {BIG: False, PENNY: False},
    "factors": {BIG: ACTION_FACTORS[0], PENNY: ACTION_FACTORS[1]},
}
_PINNED_ROUTES = (_SELL_GUARD_ROUTE, _BUY_GUARD_ROUTE, _SPLIT_ROUTE)


@pytest.mark.timeout(300)
@settings(
    deadline=None,
    max_examples=200,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(sequence=actions, gap_up=gaps, factors=factors)
@example(**_SELL_GUARD_ROUTE)
@example(**_BUY_GUARD_ROUTE)
@example(**_SPLIT_ROUTE)
async def test_invariants_hold_for_any_sequence_of_orders(
    db_session,
    redis_client,
    sequence: list[tuple[str, int, str]],
    gap_up: dict[str, bool],
    factors: dict[str, tuple[Decimal, ActionKind, str]],
) -> None:
    clock = FakeClock(OPEN)
    # A second clock, pinned before the opening bell and never advanced, used
    # only by QUEUE_MARKET_BUY. Two clocks rather than moving one: `place_order`
    # takes the clock as a parameter, so a queued order is expressed by handing
    # that one call a pre-open instant, and nothing else in the example has to
    # cope with a clock that went backwards. Order *age* is read from
    # `Order.id` rather than `placed_at` (see `_cancel_oldest_pending`), so a
    # queued order's earlier `placed_at` changes nothing about "oldest".
    pre_open_clock = FakeClock(PRE_OPEN)

    # Which tally this example's refusals belong to. Recognised by value rather
    # than by asking Hypothesis, which exposes no "is this an explicit example"
    # hook: the two routes are module constants used both here and by the
    # `@example` decorators, so there is one definition and no copy to drift. A
    # generated sequence that happened to equal a pinned one would be
    # misattributed, which needs twelve exact action tuples and both gap
    # directions to coincide -- and would cost one example's attribution, not a
    # wrong assertion.
    bucket = (
        "pinned"
        if any(
            sequence == route["sequence"]
            and gap_up == route["gap_up"]
            and factors == route["factors"]
            for route in _PINNED_ROUTES
        )
        else "generated"
    )
    refusals_before = (
        ACTION_COUNTS["overdraw_refused_buy"],
        ACTION_COUNTS["overdraw_refused_sell"],
        ACTION_COUNTS["states_a_sale_would_overdraw"],
        ACTION_COUNTS["corporate_action_adjusted_a_position"],
    )

    # A fresh portfolio and two fresh instruments per example, with genuinely
    # unique keys: hashing the action sequence would collide across examples
    # and trip the unique constraints on users.email and instruments.isin.
    unique = uuid4().hex[:8]
    user_portfolio = await make_portfolio(db_session, f"prop-{unique}@example.com")
    big = await make_instrument(
        db_session,
        symbol=f"SYM{unique}",
        isin=f"INE{unique}A",  # exactly 12 characters, matching the isin column width
    )
    penny = await make_instrument(
        db_session,
        symbol=f"PEN{unique}",
        isin=f"INE{unique}B",
    )
    # Held as plain ints, not read off the ORM objects inside the loop below: a
    # refused trigger fire rolls back (see `_fire_live_triggers`), a rollback
    # expires every object in the identity map, and an expired attribute read
    # outside an await cannot lazy-load -- it raises `MissingGreenlet`. The one
    # ORM object the loop still needs is `user_portfolio`, which that rollback
    # path reloads for exactly this reason.
    instrument_ids = {BIG: big.id, PENNY: penny.id}
    # This example's corporate actions, in the table and unapplied -- the state
    # `corporate_actions` is really in between the 07:30 ingest and whatever
    # applies them. Seeded for *both* instruments in every example, including
    # the ones that never draw a CORPORATE_ACTION, which is what gives
    # `_qty_rebuilt_from_fills_and_actions`'s join against
    # `corporate_action_applications` something to be wrong about -- plus one
    # already-applied dividend per instrument, which is what gives its
    # `price_factor IS NOT NULL` filter the same.
    for which in (BIG, PENNY):
        await _seed_corporate_actions(
            db_session,
            clock,
            portfolio_id=user_portfolio.id,
            instrument=(
                instrument_ids[which],
                big.isin if which == BIG else penny.isin,
                big.symbol if which == BIG else penny.symbol,
            ),
            factor=factors[which],
        )
    store = TickStore(redis_client, clock)
    await store.publish(
        [
            Quote(
                instrument_id=instrument_ids[which],
                last_price=PRICES[which],
                close_price=PRICES[which],
                volume=None,
                ts=OPEN,
                source="upstox_ws",
                mode="live",
            )
            for which in (BIG, PENNY)
        ]
    )
    for which in (BIG, PENNY):
        db_session.add(
            CandleDaily(
                instrument_id=instrument_ids[which],
                trade_date=date(2026, 9, 25),
                open=PRICES[which],
                high=PRICES[which],
                low=PRICES[which],
                close=PRICES[which],
                prev_close=PRICES[which],
                volume=1_000_000,
                turnover=PRICES[which] * 1_000_000,
                source="nse_bhavcopy",
            )
        )
        # A second row, dated TODAY (no CandleMinute exists for it, so
        # `opening_price`'s daily fallback is what `fill_at_session_open`
        # resolves): without this, SESSION_OPEN is a pure no-op in every
        # example -- a pending LIMIT_BUY_PENDING's whole point is a limit
        # that can never cross the *current* price (see the module
        # docstring), and `opening_price` would otherwise answer with that
        # same current price, so the sweep could never find anything to
        # fill. Gapping this row's own `open` down to the pending limit
        # (never below it, so the fill price itself stays a legitimate
        # "crossed at the open") is what gives the sweep a real pending
        # order to attempt a fill against -- which is the entire reason
        # this action exists. `close`/`turnover`/`volume` stay identical to
        # the row above on purpose: `average_daily_traded` averages both rows
        # together, and an identical turnover on each leaves that average --
        # and therefore every slippage fraction this file's other actions
        # depend on -- completely unchanged.
        #
        # M2d: which way this row gaps is now generated (`gaps`). Gapped up,
        # it is a queued market buy's reservation that the open outruns,
        # which is the only way a *buy* can overdraw; gapped down, it is the
        # shipped case above. `high`/`low` follow the open either way so the
        # candle stays a possible one rather than an open outside its own
        # range.
        today_open = PRICES[which] * GAP_UP_FACTOR if gap_up[which] else PENDING_LIMIT_PRICES[which]
        db_session.add(
            CandleDaily(
                instrument_id=instrument_ids[which],
                trade_date=TODAY,
                open=today_open,
                high=max(PRICES[which], today_open),
                low=min(PRICES[which], today_open),
                close=PRICES[which],
                prev_close=PRICES[which],
                volume=1_000_000,
                turnover=PRICES[which] * 1_000_000,
                source="nse_bhavcopy",
            )
        )
    # Committed, not flushed: a refused fill is rolled back by every one of
    # `fire_trigger`'s real callers, and this file now reaches a refusal, so an
    # uncommitted setup would be thrown away along with the order that caused
    # it. See the module docstring.
    await db_session.commit()
    sessions = NseSessions(TradingCalendar([]))

    # Installed per example and removed below: the buy guard's refusals are
    # swallowed by `fill_at_session_open` and exist nowhere else (see
    # `_GuardRefusals`).
    refusals = _GuardRefusals()
    sweep_log = logging.getLogger("paperbull.trading.sweeps")
    sweep_log.addHandler(refusals)
    prices_by_instrument = {instrument_ids[which]: PRICES[which] for which in (BIG, PENNY)}
    lowest_headroom = STARTING_CAPITAL

    try:
        for kind, pct, which in sequence:
            if kind == CANCEL_OLDEST:
                await _cancel_oldest_pending(db_session, clock, user_portfolio.id, redis_client)
            elif kind == SESSION_OPEN:
                # Invariant 4, now reachable: a pending limit buy gapped
                # through by the TODAY candle above fills here, and a second
                # SESSION_OPEN later in the same sequence -- or one racing a
                # CANCEL_OLDEST that is about to touch the very same order --
                # must not fill it again. The sweep's own `status == PENDING`
                # predicate is what this is testing; nothing here suppresses an
                # exception the way the `else` branch suppresses
                # `OrderRejected`, because nothing about calling this sweep is
                # ever a legitimate rejection.
                #
                # M2d: this is also where a QUEUE_MARKET_BUY's reservation is
                # spent, and where the buy guard is reached when today's open
                # gapped past it. The sweep absorbs that refusal itself, so
                # `drain` is what turns it into evidence.
                ACTION_COUNTS["session_open_sweeps"] += 1
                ACTION_COUNTS["sweep_fills"] += await fill_at_session_open(
                    db_session, clock, sessions=sessions, redis=redis_client
                )
                await refusals.drain(db_session, portfolio_id=user_portfolio.id)
            elif kind == SET_PLAN:
                await _arm_the_book(
                    db_session,
                    clock,
                    redis_client,
                    portfolio_id=user_portfolio.id,
                    prices=prices_by_instrument,
                    pct=pct,
                )
            elif kind == CORPORATE_ACTION:
                await _apply_corporate_action(
                    db_session,
                    clock,
                    redis_client,
                    portfolio_id=user_portfolio.id,
                    instrument_id=instrument_ids[which],
                )
            elif kind == FIRE_TRIGGER:
                await _fire_live_triggers(
                    db_session,
                    clock,
                    redis_client,
                    portfolio=user_portfolio,
                    prices=prices_by_instrument,
                )
            else:
                request = await _request_for(
                    db_session, kind, which, pct, instrument_ids[which], user_portfolio.id
                )
                # A rejection is a correct outcome (no cash, nothing held); the
                # invariants must hold just the same. Anything else escaping
                # here (e.g. OrderNotFillable) is a genuine bug, not a case to
                # swallow.
                with contextlib.suppress(OrderRejected):
                    placed = await place_order(
                        db_session,
                        # The one place the pre-open clock is used: on it,
                        # `quote_order` reports a shut market, so a *market*
                        # buy queues with a reservation instead of filling.
                        pre_open_clock if kind == QUEUE_MARKET_BUY else clock,
                        store,
                        portfolio=user_portfolio,
                        request=request,
                        sessions=sessions,
                    )
                    ACTION_COUNTS[f"{kind}_placed"] += 1
                    if placed.fill is not None:
                        ACTION_COUNTS["immediate_fills"] += 1

            # Invariant 1: cash is never negative, checked after every action.
            balance = await ledger.balance(db_session, user_portfolio.id)
            assert balance >= 0
            headroom = await _sell_headroom(
                db_session,
                portfolio_id=user_portfolio.id,
                balance=balance,
                prices=prices_by_instrument,
            )
            if headroom is not None:
                lowest_headroom = min(lowest_headroom, headroom)
            if balance < _DP_CHARGE:
                ACTION_COUNTS["states_cash_below_dp_charge"] += 1
            if headroom is not None and headroom < 0:
                ACTION_COUNTS["states_a_sale_would_overdraw"] += 1
    finally:
        sweep_log.removeHandler(refusals)

    # Attribute this example's refusals to the tally it belongs to, as the delta
    # against what the totals held before it ran. A delta rather than separate
    # counters threaded through `_fire_one` and `_GuardRefusals.drain`: those
    # two are the only places a refusal is observed, and neither needs to know
    # which kind of example it is inside.
    GUARD_REACH[f"{bucket}_examples"] += 1
    for key, before in zip(
        ("buy_refusals", "sell_refusals", "sale_would_overdraw_states", "adjustments"),
        refusals_before,
        strict=True,
    ):
        total_key = {
            "buy_refusals": "overdraw_refused_buy",
            "sell_refusals": "overdraw_refused_sell",
            "sale_would_overdraw_states": "states_a_sale_would_overdraw",
            # M2e: applications that really multiplied a position, split the
            # same way and for the same reason. One tally fed by both the
            # pinned route and generation would be held above zero forever by
            # the pinned one, so it could never say whether the search reaches
            # an applied action on its own.
            "adjustments": "corporate_action_adjusted_a_position",
        }[key]
        GUARD_REACH[f"{bucket}_{key}"] += ACTION_COUNTS[total_key] - before

    # Hypothesis's own hill-climbing, pointed at the state both guards live in,
    # rather than a generation or minimisation loop of our own.
    #
    # The metric is `_sell_headroom`, not the cash balance, and the difference
    # is the whole thing: aimed at the balance alone, `target` converged on
    # sequences that were almost entirely pending limit buys -- reserving cash
    # drives the balance to nearly nothing and is the cheapest way to score
    # well -- and those sequences hold no position at all, so SET_PLAN and
    # FIRE_TRIGGER were no-ops in every one of them and the sell guard went
    # unreached across 200 examples (one trigger fired in the whole run).
    # Headroom scores a *held* position against the charge that would be levied
    # on selling it, and reports nothing at all when nothing is held, so the
    # degenerate optimum is no longer an optimum.
    #
    # Negated because `target` maximises, and float because that is what it
    # takes; nothing asserted on derives from either, and the engine's own
    # Decimal arithmetic is untouched by this.
    target(-float(lowest_headroom), label="smallest margin before a sale overdraws (negated)")

    # Invariant 2: each instrument's holding equals the fills that made it,
    # adjusted for the corporate actions applied to it -- §4.7's parenthetical,
    # which M2e is the first milestone to make mean anything. Replayed in
    # timestamp order rather than summed, because a factor product over
    # aggregates is order-blind and the quantity is not; see
    # `_qty_rebuilt_from_fills_and_actions` and the module docstring for the
    # measurements. With no applied action this is the same sum the previous
    # version asserted, row for row.
    held_by_instrument: dict[int, Decimal] = {}
    for instrument_id in (instrument_ids[BIG], instrument_ids[PENNY]):
        expected = await _qty_rebuilt_from_fills_and_actions(
            db_session, portfolio_id=user_portfolio.id, instrument_id=instrument_id
        )
        holding = await holding_for(
            db_session, portfolio_id=user_portfolio.id, instrument_id=instrument_id
        )
        held = holding.qty if holding is not None else Decimal("0")
        assert held == expected
        held_by_instrument[instrument_id] = held

    # Invariant 3: the ledger agrees with a reconstruction that never read it.
    assert await ledger.balance(db_session, user_portfolio.id) == await _cash_rebuilt_from_fills(
        db_session, user_portfolio.id
    )

    # Invariant 4: one fill per order at most, and nothing went negative.
    order_ids = (
        await db_session.scalars(select(Order.id).where(Order.portfolio_id == user_portfolio.id))
    ).all()
    fill_order_ids = (
        await db_session.scalars(select(Fill.order_id).where(Fill.order_id.in_(order_ids)))
    ).all()
    assert len(fill_order_ids) == len(set(fill_order_ids))
    assert all(qty >= 0 for qty in held_by_instrument.values())

    # Retire this example's portfolio now that its invariants have been
    # checked. Hypothesis runs every example against one `db_session`, which
    # truncates per *test*, so each example's committed rows outlive it -- and
    # SESSION_OPEN's sweep is market-wide, so without this every sweep
    # re-attempts (and re-refuses) every earlier example's leftover pending
    # orders. The cost is quadratic and not marginal: 18.88s archived against
    # 318.94s not, measured at 200 examples, and un-archived the test does not
    # merely crawl -- it fails outright on `MissingGreenlet`, because a refused
    # fill in an earlier example's portfolio rolls back a transaction this one
    # is holding ORM objects from.
    #
    # It is **not** needed for reproducibility, which is what an earlier
    # version of this comment claimed. Review checked that claim and it does
    # not hold: every example already builds its own portfolio and its own two
    # instruments under a fresh uuid, and every assertion below is scoped to
    # `user_portfolio.id`, so no example's outcome depends on what the ones
    # before it left behind. (What looked like a leakage failure was the 300s
    # timeout firing mid-shrink.)
    #
    # §4.5 already defines an archived portfolio as one nothing may fill into,
    # and every sweep filters on `status == ACTIVE`, so this uses the engine's
    # own notion of "done with" rather than inventing a test-only one.
    user_portfolio.status = PortfolioStatus.ARCHIVED
    await db_session.commit()


def test_the_two_pinned_routes_still_reach_both_cash_guards() -> None:
    """The pinned routes still land on `_refuse_if_it_overdraws`, both sides.

    **What this guarantees, exactly.** The two `@example` routes above each
    reached the guard they were written for in this run. Nothing more. It says
    that the window each route aims at is still where the route thinks it is --
    cash in [2.06, 15.44) holding a few shares of a 2.00 scrip for the sell
    side, a reservation the open outruns for the buy side -- so a change to the
    charge rates, the slippage model, the 0.5% reservation buffer or the tick
    size that moved either window would fail here, naming the side, rather than
    leaving the file green and inert. That is the same failure M2b measured, and
    closing it is what this test is for.

    **What it does not guarantee, and cannot.** It says nothing about whether
    *generated* sequences reach the guards. An earlier version claimed to, by
    asserting on a single counter that explicit and generated examples both fed
    -- which the pinned examples hold above zero forever, so the assertion was
    true by construction and the message ("the generated sequences never
    attempted...") was false. Review measured the reality: with the pinned
    examples neutered, generation alone reached zero sell-side refusals on two
    of five fixed seeds at 200 examples and zero *buy*-side on a third, and seed
    2 was still zero sell-side at 400. The basin is bimodal -- the search either
    finds it or it never does -- so asserting generated reach would make this
    suite flake on roughly half of all seeds, and raising `max_examples` buys
    cost rather than reliability.

    So the generated tallies are **printed, not asserted**, and the figures
    above the decorators record what they were measured to be. A reader who
    wants to know whether the search still finds the basin on their seed can
    read the printout; a reader who wants to know whether the guards are tested
    at all has this assertion.

    Reads what `test_invariants_hold_for_any_sequence_of_orders` tallied, so it
    is skipped rather than failed when that test did not run in this session
    (`-k`, a single-test rerun, `--lf`): the counters are a property of a whole
    run, and an empty tally means "not measured", not "not reached".
    """
    if not GUARD_REACH:
        pytest.skip("the §4.7 property test did not run in this session")
    # Printed unconditionally: when this passes, these are the figures the run
    # is reporting, and when it fails they are the diagnosis. Split by origin,
    # because one combined number is what made the previous version of this
    # assertion unable to see what it claimed to check.
    print(f"\n§4.7 guard reach, by origin: {dict(sorted(GUARD_REACH.items()))}")
    print(f"§4.7 run volume: {dict(sorted(ACTION_COUNTS.items()))}")
    unreached = [
        side
        for side, key in (("buy", "pinned_buy_refusals"), ("sell", "pinned_sell_refusals"))
        if not GUARD_REACH[key]
    ]
    assert not unreached, (
        f"the pinned {' and '.join(unreached)}-guard route(s) no longer reach "
        f"`_refuse_if_it_overdraws`, so nothing in this file tests that guard any more. "
        f"The route's arithmetic is written out above its `@example`; a charge rate, the "
        f"slippage model, the reservation buffer or the tick size has most likely moved the "
        f"window out from under it. Reach by origin: {dict(sorted(GUARD_REACH.items()))}"
    )


def test_the_pinned_corporate_action_route_still_adjusts_a_held_position() -> None:
    """At least one *pinned* example applied an action to a real position.

    Same guarantee and same limits as the test above, for the same reasons.
    What it buys: a property suite that never applies a corporate action would
    pass under every restatement of §4.7's invariant 2, including the two the
    module docstring measures as wrong -- so "the suite reaches an applied
    action" has to be a checked fact rather than a hope, and `_SPLIT_ROUTE` is
    what makes it one on every run.

    Only `pinned_adjustments` is asserted. The generated half is printed by
    the test above and reported per run, never asserted: generation here is
    the same bimodal search the cash guards face, and an application only
    counts when it lands on a position that is actually held at that moment,
    which is a conjunction of the same kind. Counting both in one number is
    exactly the defect M2d found -- the pinned route holds the total above
    zero forever, so a combined counter could never report that generation had
    reached nothing.

    `corporate_action_adjusted_a_position` counts applications where
    `holding.qty` was greater than zero, not draws: an application against a
    closed or never-opened holding divides zero by the factor and would be
    evidence of nothing.

    **The generated half has no floor, and "never zero" would be the wrong
    thing to read into the figures.** Three 400-example runs gave 38, 29 and
    15, but review measured **2** at seed 4 and **9** on an unseeded run at
    200. That is not a defect and nothing here treats it as one -- the
    generated tally is reported and never asserted, and `_SPLIT_ROUTE`'s two
    pinned applications are the whole of the guarantee. Treat 15 as one sample
    rather than a bound.
    """
    if not GUARD_REACH:
        pytest.skip("the §4.7 property test did not run in this session")
    print(f"\n§4.7 corporate-action reach, by origin: {dict(sorted(GUARD_REACH.items()))}")
    assert GUARD_REACH["pinned_adjustments"], (
        "the pinned corporate-action route no longer applies an action to a held position, "
        "so nothing in this file exercises §4.7's `(adjusted for corporate actions)` clause "
        "and invariant 2 would pass under any restatement of it. The route's own steps are "
        f"written out above its `@example`. Reach by origin: {dict(sorted(GUARD_REACH.items()))}"
    )


# Closed-market clock, then the next session's open -- the same two-instant
# shape `test_sweeps.py` uses, kept local here rather than imported so this
# file's own fixtures (`make_portfolio`/`make_instrument` above) are the only
# ones a reader needs to track.
_CLOSED_PREVIOUS_EVENING = datetime(2026, 9, 10, 13, 0, tzinfo=UTC)  # Thursday 18:30 IST
_NEXT_OPEN = datetime(2026, 9, 11, 3, 45, tzinfo=UTC)  # Friday 09:15 IST


async def test_running_the_session_open_sweep_twice_fills_nothing_the_second_time(
    db_session, redis_client
) -> None:
    """Invariant 4 ("no order filled twice"), now reachable for the first
    time by a real caller rather than only the schema's own UNIQUE
    constraint on `fills.order_id`. A Beat retry, an overlapping worker, or a
    manual re-run all call this sweep the same way a second time would --
    none of them may fill the order again.
    """
    clock = FakeClock(_CLOSED_PREVIOUS_EVENING)
    portfolio = await make_portfolio(db_session, "sweep-twice@example.com")
    instrument = await make_instrument(db_session, symbol="SWEEP2X", isin="INESWEEP2XAB")
    store = TickStore(redis_client, clock)
    sessions = NseSessions(TradingCalendar([]))

    # A reference close so `place_order` has something to quote and reserve
    # against while the market is shut -- the sweep's own fill price comes
    # from the opening minute bar seeded below, not from this.
    db_session.add(
        CandleDaily(
            instrument_id=instrument.id,
            trade_date=date(2026, 9, 10),
            open=Decimal("1250.00"),
            high=Decimal("1255.00"),
            low=Decimal("1245.00"),
            close=Decimal("1250.00"),
            prev_close=Decimal("1250.00"),
            volume=1_000_000,
            turnover=Decimal("1250000000"),
            source="nse_bhavcopy",
        )
    )
    await db_session.flush()

    placed = await place_order(
        db_session,
        clock,
        store,
        portfolio=portfolio,
        request=OrderRequest(
            instrument_id=instrument.id,
            side=OrderSide.BUY,
            type=OrderType.MARKET,
            qty=Decimal("10"),
            limit_price=None,
            validity=Validity.GTC,
        ),
        sessions=sessions,
    )
    order = placed.order
    assert order.status == OrderStatus.PENDING

    # The next session's opening minute bar -- what the sweep actually fills
    # against.
    db_session.add(
        CandleMinute(
            instrument_id=instrument.id,
            ts=_NEXT_OPEN,
            open=Decimal("1250.00"),
            high=Decimal("1255.00"),
            low=Decimal("1249.00"),
            close=Decimal("1252.00"),
            volume=500,
            source="upstox_ws",
        )
    )
    await db_session.commit()
    clock.set(_NEXT_OPEN + timedelta(minutes=2))

    assert await fill_at_session_open(db_session, clock, sessions=sessions, redis=redis_client) == 1
    await db_session.refresh(order)
    assert order.status == OrderStatus.FILLED

    # The retry: the order is no longer PENDING, so the second run must find
    # nothing to do at all -- not re-fill it, not raise.
    assert await fill_at_session_open(db_session, clock, sessions=sessions, redis=redis_client) == 0

    fills = (await db_session.scalars(select(Fill).where(Fill.order_id == order.id))).all()
    assert len(fills) == 1


# The two measurements that chose invariant 2's shape, pinned deterministically
# rather than left to the property suite. Both are reproductions of a *wrong*
# formula, which is the point: the property test says the right formula holds
# for every sequence, and these two say the obvious alternatives do not hold
# even for one. Without them, a later reader with the module docstring's
# argument in front of them has only prose; with them, reverting invariant 2
# to either rejected shape fails a named test carrying the figures.
async def _bought_position(db_session, redis_client, *, email: str, symbol: str, isin: str):
    """A portfolio holding nothing yet, one instrument quoted at ₹1,250, its
    `Bonus 1:1` rows seeded and unapplied, and the machinery to buy it.
    Returns everything the two tests below need.
    """
    clock = FakeClock(OPEN)
    portfolio = await make_portfolio(db_session, email)
    instrument = await make_instrument(db_session, symbol=symbol, isin=isin)
    await _seed_corporate_actions(
        db_session,
        clock,
        portfolio_id=portfolio.id,
        instrument=(instrument.id, instrument.isin, instrument.symbol),
        factor=ACTION_FACTORS[0],
    )
    store = TickStore(redis_client, clock)
    await store.publish(
        [
            Quote(
                instrument_id=instrument.id,
                last_price=PRICES[BIG],
                close_price=PRICES[BIG],
                volume=None,
                ts=OPEN,
                source="upstox_ws",
                mode="live",
            )
        ]
    )
    db_session.add(
        CandleDaily(
            instrument_id=instrument.id,
            trade_date=date(2026, 9, 25),
            open=PRICES[BIG],
            high=PRICES[BIG],
            low=PRICES[BIG],
            close=PRICES[BIG],
            prev_close=PRICES[BIG],
            volume=1_000_000,
            turnover=PRICES[BIG] * 1_000_000,
            source="nse_bhavcopy",
        )
    )
    await db_session.commit()
    sessions = NseSessions(TradingCalendar([]))

    async def buy(qty: str) -> None:
        await place_order(
            db_session,
            clock,
            store,
            portfolio=portfolio,
            request=OrderRequest(
                instrument_id=instrument.id,
                side=OrderSide.BUY,
                type=OrderType.MARKET,
                qty=Decimal(qty),
                limit_price=None,
                validity=Validity.DAY,
            ),
            sessions=sessions,
        )

    return clock, portfolio, instrument, buy


async def _net_fill_qty(db_session, *, portfolio_id: int) -> Decimal:
    """Sum(buy fill qty) - Sum(sell fill qty): §4.7's invariant 2 *without* its
    parenthetical, which is the form this file asserted before M2e.
    """
    rows = (
        await db_session.execute(
            select(Order.side, Fill.qty)
            .select_from(Order)
            .join(Fill, Fill.order_id == Order.id)
            .where(Order.portfolio_id == portfolio_id)
        )
    ).all()
    net = Decimal("0")
    for side, filled_qty in rows:
        net += Decimal(filled_qty) if side == OrderSide.BUY else -Decimal(filled_qty)
    return net


async def test_a_bonus_makes_the_unadjusted_fill_sum_false(db_session, redis_client) -> None:
    """The reproduction that opened M2e Task 3: a `Bonus 1:1` leaves the
    holding at 200 shares while the fill sum is still 100.

    This is the assertion this file used to make, and it was true only because
    nothing in `src/` ever wrote `holdings.qty` except `fills.py`. The replay
    absorbs the difference exactly.
    """
    clock, portfolio, instrument, buy = await _bought_position(
        db_session, redis_client, email="bonus@example.com", symbol="BONUS1", isin="INEBONUS1AB"
    )
    await buy("100")
    await _apply_corporate_action(
        db_session, clock, redis_client, portfolio_id=portfolio.id, instrument_id=instrument.id
    )

    holding = await holding_for(db_session, portfolio_id=portfolio.id, instrument_id=instrument.id)
    assert holding is not None
    assert holding.qty == Decimal("200.00000000")
    # The old form, now false by exactly the hundred shares the bonus created.
    assert await _net_fill_qty(db_session, portfolio_id=portfolio.id) == Decimal("100.00000000")
    # The form this file asserts now.
    assert await _qty_rebuilt_from_fills_and_actions(
        db_session, portfolio_id=portfolio.id, instrument_id=instrument.id
    ) == Decimal("200.00000000")


async def test_a_fill_after_an_action_makes_the_factor_quotient_false(
    db_session, redis_client
) -> None:
    """Why this file carries no cumulative factor: 100 bought, a 1:1 bonus,
    then 50 more. Net fills 150, factor product 0.5, quotient **300**, actual
    holding **250** -- the 50 shares bought after the action were never
    multiplied by it.

    A product of factors cannot distinguish `buy then split` from `split then
    buy`, and those are 200 shares and 100. The replay can, because it reads
    `fills.filled_at` against `corporate_actions.applied_at` instead of
    collapsing both logs into two totals.
    """
    clock, portfolio, instrument, buy = await _bought_position(
        db_session, redis_client, email="quotient@example.com", symbol="QUOT1", isin="INEQUOT1ABC"
    )
    await buy("100")
    await _apply_corporate_action(
        db_session, clock, redis_client, portfolio_id=portfolio.id, instrument_id=instrument.id
    )
    await buy("50")

    holding = await holding_for(db_session, portfolio_id=portfolio.id, instrument_id=instrument.id)
    assert holding is not None
    assert holding.qty == Decimal("250.00000000")
    net = await _net_fill_qty(db_session, portfolio_id=portfolio.id)
    assert net == Decimal("150.00000000")
    assert net / ACTION_FACTORS[0][0] == Decimal("300")
    assert await _qty_rebuilt_from_fills_and_actions(
        db_session, portfolio_id=portfolio.id, instrument_id=instrument.id
    ) == Decimal("250.00000000")


async def test_the_replay_is_true_for_a_portfolio_applied_before_the_sweep_stamped(
    db_session, redis_client
) -> None:
    """A partial sweep: this portfolio **was** applied and the action's global
    `applied_at` is still NULL. Invariant 2 must hold for it anyway.

    This is the state Task 6's sweep deliberately makes survivable. It stamps
    `corporate_actions.applied_at` only once **every** candidate portfolio has
    succeeded, which is what lets the sweep be re-run -- and the consequence
    is that a NULL stamp means "unapplied **somewhere**", not "unapplied
    everywhere". For a portfolio on the applied side of that boundary the
    global stamp is simply the wrong question.

    **It takes no exception to reach.** The sweep runs as a Celery job, so a
    worker restart after one portfolio's commit leaves exactly this state with
    nothing having failed. A sibling portfolio failing does the same; the
    sibling is only the *reason* the stamp is NULL, never part of the
    mechanism, which is why this test needs one portfolio rather than two.

    Before the replay read `corporate_action_applications`, this failed with
    `100.00000000 != 200.00000000` -- the engine's quantity was right and the
    invariant that states what it must equal was wrong by the whole factor.
    """
    clock, portfolio, instrument, buy = await _bought_position(
        db_session, redis_client, email="partial@example.com", symbol="PART1", isin="INEPART1ABC"
    )
    await buy("100")

    action = await db_session.scalar(
        select(CorporateAction)
        .where(
            CorporateAction.instrument_id == instrument.id,
            CorporateAction.applied_at.is_(None),
            CorporateAction.price_factor.is_not(None),
        )
        .order_by(CorporateAction.ex_date.asc(), CorporateAction.id.asc())
        .limit(1)
    )
    assert action is not None
    clock.advance(timedelta(seconds=1))
    await apply_to_portfolio(
        db_session, clock, action=action, portfolio_id=portfolio.id, redis=redis_client
    )
    await db_session.commit()
    clock.advance(timedelta(seconds=1))

    # The sweep's own stamp is deliberately NOT written: that is the whole
    # premise. Asserted rather than assumed, so the test cannot quietly stop
    # testing a partial sweep if a future applier starts stamping.
    await db_session.refresh(action)
    assert action.applied_at is None

    holding = await holding_for(db_session, portfolio_id=portfolio.id, instrument_id=instrument.id)
    assert holding is not None
    assert holding.qty == Decimal("200.00000000")
    assert await _qty_rebuilt_from_fills_and_actions(
        db_session, portfolio_id=portfolio.id, instrument_id=instrument.id
    ) == Decimal("200.00000000")


async def test_the_replay_rounds_half_up_at_an_exact_tie(db_session, redis_client) -> None:
    """The replay's rounding **mode** is pinned, not just the fact that it
    rounds, and this test exists because the property suite could not pin it.

    Switching `_qty_rebuilt_from_fills_and_actions` from `ROUND_HALF_UP` to
    `ROUND_HALF_EVEN` was a mutation the 200-example property run did not
    catch: the two modes differ only on an exact tie at `holdings.qty`'s
    eighth decimal, and none of the four factors that suite draws produces one
    from the quantities it reaches. That is the same gap Task 2 found in its
    own prescribed figures, and the same remedy -- construct the tie.

    `Bonus 1:4` stores `price_factor = held / (new + held) = 4/5 = 0.8`, so
    `qty / 0.8 == qty * 1.25`, which lands exactly two decimal places past
    `qty`'s own eight. A holding of `100.00000002` -- the kind of fractional
    remainder an earlier non-terminating bonus really does leave, see
    `trading/corporate_actions.py`'s `Bonus 2:1` figures -- gives
    `125.000000025`: dead on the tie, with an **even** digit in the eighth
    place, so `ROUND_HALF_EVEN` would keep `125.00000002` and `ROUND_HALF_UP`
    gives `125.00000003`.

    Asserted three ways, against `adjust()`, against the literal, **and
    against the column the engine's own applier writes**, because the thing
    that actually has to hold is that all three round identically. The first
    two alone were not enough, and review caught why: this test creates no
    `holdings` row and called no applier, so it would still have passed with
    an applier that bypassed `adjust()` altogether -- say an
    `UPDATE holdings SET qty = qty / :f`, where Postgres's own division
    precision followed by the cast to NUMERIC(18,8) is a *different*
    double-rounding path from Python's 28-significant-digit division. Driving
    `apply_to_portfolio` against a seeded holding and reading `holdings.qty`
    back closes fold <-> applier <-> column end to end.

    The fill is written directly rather than placed, because a tie needs a
    fractional share count and `place_order` is not the way positions in this
    file acquire one -- an earlier adjustment is. What is under test is the
    replay's arithmetic, and `fills` is its input.
    """
    portfolio = await make_portfolio(db_session, "tie@example.com")
    instrument = await make_instrument(db_session, symbol="TIE1", isin="INETIE1ABCD")
    qty = Decimal("100.00000002")
    factor = Decimal("0.8")

    order = Order(
        portfolio_id=portfolio.id,
        instrument_id=instrument.id,
        side=OrderSide.BUY,
        type=OrderType.MARKET,
        qty=qty,
        limit_price=None,
        validity=Validity.DAY,
        status=OrderStatus.FILLED,
        reserved_amount=None,
        # The previous Friday's session, before the ex-date: since T12-R4 a
        # fill on the ex-date itself is a post-ex-date purchase the action
        # does not scale, and this test is about rounding a holding it does.
        placed_at=_FRIDAY_OPEN,
    )
    db_session.add(order)
    await db_session.flush()
    db_session.add(
        Fill(
            order_id=order.id,
            qty=qty,
            price=PRICES[BIG],
            charges={},
            charges_total=Decimal("0.00"),
            data_quality=DataQuality.LIVE,
            filled_at=_FRIDAY_OPEN,
        )
    )
    action = CorporateAction(
        instrument_id=instrument.id,
        isin=instrument.isin,
        symbol=instrument.symbol,
        ex_date=TODAY,
        record_date=None,
        kind=ActionKind.BONUS.value,
        price_factor=factor,
        dividend_amount=None,
        subject="Bonus 1:4",
        created_at=OPEN,
        # Left NULL: the applier below establishes the application, and the
        # replay now reads `corporate_action_applications` rather than this
        # column. An earlier version set this by hand to `OPEN + 1s` to put
        # the adjustment strictly after the fill; that ordering is now carried
        # by the clock the applier is given, which is the same instant and is
        # the real mechanism rather than a simulation of it.
        applied_at=None,
    )
    db_session.add(action)
    # The position the fill above would have left behind, written directly for
    # the same reason the fill is: `place_order` cannot buy a fraction of a
    # share. This is what `apply_to_portfolio` is driven against below.
    holding = Holding(
        portfolio_id=portfolio.id,
        instrument_id=instrument.id,
        qty=qty,
        avg_cost=PRICES[BIG],
        realised_pnl=Decimal("0.00"),
        opened_at=OPEN,
        updated_at=OPEN,
    )
    db_session.add(holding)
    await db_session.commit()

    # The tie is real: the exact quotient sits dead between the two
    # representable neighbours, so this test cannot quietly stop testing the
    # rounding mode the way an off-tie figure would. Asserted on the
    # pre-adjustment quantity, before the applier runs.
    assert qty / factor == Decimal("125.000000025")

    # The engine's own applier establishes the application -- the scaled
    # holding *and* the `corporate_action_applications` row the replay reads,
    # stamped one second after the fill so the fold orders the two correctly.
    await apply_to_portfolio(
        db_session,
        FakeClock(OPEN + timedelta(seconds=1)),
        action=action,
        portfolio_id=portfolio.id,
        redis=redis_client,
    )
    await db_session.commit()

    replayed = await _qty_rebuilt_from_fills_and_actions(
        db_session, portfolio_id=portfolio.id, instrument_id=instrument.id
    )
    assert replayed == Decimal("125.00000003")
    assert replayed == adjust(qty=qty, avg_cost=PRICES[BIG], factor=factor).qty

    # And against `holdings.qty` as Postgres holds it -- read back as a scalar
    # column rather than off the ORM object, so an in-memory Decimal the
    # column would have rounded differently on its way in cannot pass for the
    # stored one. All three must round identically; that is the real property.
    stored = await db_session.scalar(select(Holding.qty).where(Holding.id == holding.id))
    assert stored == Decimal("125.00000003")


@pytest.mark.parametrize(
    ("side", "window_qty", "price", "late_book", "expected"),
    [
        ("buy", "50", "260.00", ("150", "920.0000"), "550.00000000"),
        ("sell", "40", "260.00", ("60", "1250.0000"), "460.00000000"),
    ],
    ids=["topped_up", "trimmed"],
)
async def test_the_replay_folds_a_late_factor_at_its_ex_date_boundary(
    db_session, redis_client, side, window_qty, price, late_book, expected
) -> None:
    """T12-R4 from §4.7's side. 100 bought on Friday; a 1:5 split goes ex
    Monday (TODAY); on Monday at 10:30 the portfolio traded `window_qty` at
    the adjusted price; the split is applied on Tuesday. The engine scales
    only the 100 held at the ex-date: 500 + 50 = **550**, or 500 - 40 =
    **460**. The replay folds the factor at the earlier of its claim and
    the ex-date's midnight-IST boundary, so it meets the same 100 and agrees
    exactly. Folded at the claim (the fold before T12-R4) it would divide
    the window's fills too: 750 and 300.
    """
    portfolio = await make_portfolio(db_session, f"late-{side}@example.com")
    instrument = await make_instrument(
        db_session, symbol=f"LATE{side}", isin=f"INELATE{side[0]}0001"
    )
    for at, fill_side, qty, fill_price in (
        (_FRIDAY_OPEN, OrderSide.BUY, "100", "1250.00"),
        (OPEN, side, window_qty, price),
    ):
        order = Order(
            portfolio_id=portfolio.id,
            instrument_id=instrument.id,
            side=fill_side,
            type=OrderType.MARKET,
            qty=Decimal(qty),
            limit_price=None,
            validity=Validity.DAY,
            status=OrderStatus.FILLED,
            reserved_amount=None,
            placed_at=at,
        )
        db_session.add(order)
        await db_session.flush()
        db_session.add(
            Fill(
                order_id=order.id,
                qty=Decimal(qty),
                price=Decimal(fill_price),
                charges={},
                charges_total=Decimal("0.00"),
                data_quality=DataQuality.LIVE,
                filled_at=at,
            )
        )
    qty, avg_cost = late_book
    db_session.add(
        Holding(
            portfolio_id=portfolio.id,
            instrument_id=instrument.id,
            qty=Decimal(qty),
            avg_cost=Decimal(avg_cost),
            realised_pnl=Decimal("0.00"),
            opened_at=_FRIDAY_OPEN,
            updated_at=OPEN,
        )
    )
    action = CorporateAction(
        instrument_id=instrument.id,
        isin=instrument.isin,
        symbol=instrument.symbol,
        ex_date=TODAY,
        record_date=None,
        kind=ActionKind.SPLIT.value,
        price_factor=Decimal("0.2"),
        dividend_amount=None,
        subject="From Rs 10/- Per Share To Rs 2/- Per Share",
        created_at=OPEN,
        applied_at=None,
    )
    db_session.add(action)
    await db_session.commit()

    await apply_to_portfolio(
        db_session,
        FakeClock(OPEN + timedelta(days=1)),
        action=action,
        portfolio_id=portfolio.id,
        redis=redis_client,
    )
    await db_session.commit()

    held = await holding_qty(db_session, portfolio_id=portfolio.id, instrument_id=instrument.id)
    assert held == Decimal(expected)
    assert await _qty_rebuilt_from_fills_and_actions(
        db_session, portfolio_id=portfolio.id, instrument_id=instrument.id
    ) == Decimal(expected)


# --- ISIN-successions Task 4: §4.7 through a succession ----------------------
#
# A separate property rather than a new action kind in the sequence above, and
# that is deliberate: every weight in `action` was set against a measurement of
# how often the two cash guards are reached, and a new branch shifts the whole
# draw stream (M2e's own note above `_PINNED_ROUTES` records what that cost
# last time). A succession is also not something that happens *between* two
# orders on one day: it is a listing that stops trading on one session and
# continues on the next. So this property has the shape of the real event --
# trade the old listing on Friday, run Monday's 08:45 job (sweep, migrate,
# sweep), trade on Monday -- and draws what can vary inside it: the trades,
# how the switch's factor arrives (S-F), and the factor.
#
# Invariant 2 needs one change to say anything here: the holding's fills are
# split across two instrument ids. `_qty_through_a_succession` folds both
# listings' fills, the portfolio's applied actions on either, and the
# migration, in time order. The migration's factors are the spec's, stated
# here from the drawn arrival (S-F), not read from the engine's record:
# a reviewed factor or a successor-filed action is applied by the migration;
# a predecessor-filed action was applied before it, and a continuous switch
# has none.

_FRIDAY_OPEN = datetime(2026, 9, 25, 5, 0, tzinfo=UTC)  # 10:30 IST, the old listing's last session
_MONDAY_0845 = datetime(2026, 9, 28, 3, 15, tzinfo=UTC)  # the 08:45 job on the first new session
_OLD_PRICE = Decimal("1250.00")
_NEW_PRICE = Decimal("250.00")
_ARRIVALS = ("reviewed", "predecessor_action", "successor_action", "continuous")
_SUCCESSION_FACTORS = [factor for factor, _, _ in ACTION_FACTORS]
# Examples whose migration actually carried a position, per arrival: the
# property is vacuous for an example that sold out on Friday.
SUCCESSION_REACH: Counter[str] = Counter()

_friday = st.lists(
    st.tuples(st.sampled_from(["buy", "buy", "sell", "limit"]), st.integers(1, 100)),
    min_size=1,
    max_size=6,
)
_monday = st.lists(
    st.tuples(st.sampled_from(["buy_old", "sell_old", "buy_new", "sell_new"]), st.integers(1, 100)),
    max_size=6,
)


async def _qty_through_a_succession(
    db_session,
    *,
    portfolio_id: int,
    old_id: int,
    new_id: int,
    migration_factors: tuple[Decimal, ...],
) -> tuple[Decimal, Decimal]:
    """Invariant 2 across two listings: (old qty, new qty), rebuilt from the logs.

    Never reads `holdings`. Folds, in time order: every fill on either
    listing (through its order's side), every factor-bearing action applied
    to this portfolio on either listing, and the migration recorded for this
    portfolio, which carries the old quantity over through
    `migration_factors` with `holdings.qty`'s 8dp `ROUND_HALF_UP` per step.
    """
    from paperbull.trading.models import InstrumentSuccessionApplication

    events: list[tuple[datetime, int, int, Decimal]] = []
    for at, instrument_id, side, qty in (
        await db_session.execute(
            select(Fill.filled_at, Order.instrument_id, Order.side, Fill.qty)
            .join(Fill, Fill.order_id == Order.id)
            .where(Order.portfolio_id == portfolio_id, Order.instrument_id.in_([old_id, new_id]))
        )
    ).all():
        events.append((at, 0, instrument_id, qty if side == OrderSide.BUY else -qty))
    for at, instrument_id, factor in (
        await db_session.execute(
            select(
                CorporateActionApplication.applied_at,
                CorporateAction.instrument_id,
                CorporateAction.price_factor,
            )
            .join(
                CorporateAction,
                CorporateAction.id == CorporateActionApplication.corporate_action_id,
            )
            .where(
                CorporateActionApplication.portfolio_id == portfolio_id,
                CorporateAction.instrument_id.in_([old_id, new_id]),
                CorporateAction.price_factor.is_not(None),
            )
        )
    ).all():
        events.append((at, 1, instrument_id, factor))
    for (at,) in (
        await db_session.execute(
            select(InstrumentSuccessionApplication.applied_at).where(
                InstrumentSuccessionApplication.predecessor_id == old_id,
                InstrumentSuccessionApplication.portfolio_id == portfolio_id,
            )
        )
    ).all():
        events.append((at, 2, old_id, Decimal(0)))
    events.sort(key=lambda event: (event[0], event[1]))

    held = {old_id: Decimal(0), new_id: Decimal(0)}
    for _, kind, instrument_id, value in events:
        if kind == 0:
            held[instrument_id] += value
        elif kind == 1:
            held[instrument_id] = (held[instrument_id] / value).quantize(
                _QTY_SCALE, rounding=ROUND_HALF_UP
            )
        else:
            carried = held[old_id]
            for factor in migration_factors:
                carried = (carried / factor).quantize(_QTY_SCALE, rounding=ROUND_HALF_UP)
            held[new_id] += carried
            held[old_id] = Decimal(0)
    return held[old_id], held[new_id]


@pytest.mark.timeout(300)
@settings(
    deadline=None,
    max_examples=40,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(
    friday=_friday,
    arrival=st.sampled_from(_ARRIVALS),
    factor=st.sampled_from(_SUCCESSION_FACTORS),
    monday=_monday,
)
# Each arrival pinned once with a position held through the switch, so every
# branch of S-F is reached on every run, not only when generation finds it.
# 1/3 is the factor whose quotient does not terminate at 8dp.
@example(
    friday=[("buy", 50), ("sell", 30), ("limit", 20)],
    arrival="reviewed",
    factor=Decimal("0.3333333333"),
    monday=[("buy_new", 10), ("sell_old", 50), ("sell_new", 50)],
)
@example(
    friday=[("buy", 40)],
    arrival="predecessor_action",
    factor=Decimal("0.2"),
    monday=[("buy_new", 10), ("sell_new", 30)],
)
@example(
    friday=[("buy", 40), ("limit", 30)],
    arrival="successor_action",
    factor=Decimal("0.75"),
    monday=[("buy_old", 10), ("buy_new", 10), ("sell_new", 60)],
)
@example(friday=[("buy", 40)], arrival="continuous", factor=Decimal("0.5"), monday=[])
async def test_invariants_hold_through_a_succession(
    db_session,
    redis_client,
    friday: list[tuple[str, int]],
    arrival: str,
    factor: Decimal,
    monday: list[tuple[str, int]],
) -> None:
    from paperbull.market_data.instruments.models import InstrumentSuccession
    from paperbull.trading.corporate_actions import (
        apply_due_corporate_actions,
        apply_due_successions,
    )

    unique = uuid4().hex[:8]
    portfolio = await make_portfolio(db_session, f"succ-{unique}@example.com")
    old = await make_instrument(db_session, symbol=f"SUC{unique}", isin=f"INE{unique}P")
    new = await make_instrument(db_session, symbol=f"SUC{unique}", isin=f"INE{unique}S")
    ids = {"old": old.id, "new": new.id}
    portfolio_id = portfolio.id
    for instrument_id, day, price in (
        (ids["old"], date(2026, 9, 25), _OLD_PRICE),
        (
            ids["new"],
            TODAY,
            _NEW_PRICE,
        ),
    ):
        db_session.add(
            CandleDaily(
                instrument_id=instrument_id,
                trade_date=day,
                open=price,
                high=price,
                low=price,
                close=price,
                prev_close=price,
                volume=1_000_000,
                turnover=price * 1_000_000,
                source="nse_bhavcopy",
            )
        )
    # How the switch's factor arrives (S-F). Every action is dated the switch
    # day, inside the window `(09-25, 09-28]`, and unapplied.
    if arrival in ("predecessor_action", "successor_action"):
        linked = old if arrival == "predecessor_action" else new
        db_session.add(
            CorporateAction(
                instrument_id=linked.id,
                isin=linked.isin,
                symbol=linked.symbol,
                ex_date=TODAY,
                record_date=None,
                kind=ActionKind.SPLIT.value,
                price_factor=factor,
                dividend_amount=None,
                subject=f"Split {unique}",
                created_at=_FRIDAY_OPEN,
                applied_at=None,
            )
        )
    await db_session.commit()
    sessions = NseSessions(TradingCalendar([]))

    async def trade(clock: FakeClock, store: TickStore, kind: str, pct: int, which: str) -> None:
        instrument_id = ids[which]
        price = _OLD_PRICE if which == "old" else _NEW_PRICE
        available = await ledger.balance(db_session, portfolio_id)
        if kind == "sell":
            held = await holding_qty(
                db_session, portfolio_id=portfolio_id, instrument_id=instrument_id
            )
            request = OrderRequest(
                instrument_id=instrument_id,
                side=OrderSide.SELL,
                type=OrderType.MARKET,
                qty=_sell_qty(pct, held),
                limit_price=None,
                validity=Validity.DAY,
            )
        elif kind == "limit":
            request = OrderRequest(
                instrument_id=instrument_id,
                side=OrderSide.BUY,
                type=OrderType.LIMIT,
                qty=_buy_qty(pct, available, Decimal("1000.00")),
                limit_price=Decimal("1000.00"),
                validity=Validity.GTC,
            )
        else:
            request = OrderRequest(
                instrument_id=instrument_id,
                side=OrderSide.BUY,
                type=OrderType.MARKET,
                qty=_buy_qty(pct, available, price),
                limit_price=None,
                validity=Validity.DAY,
            )
        with contextlib.suppress(OrderRejected):
            await place_order(
                db_session,
                clock,
                store,
                portfolio=portfolio,
                request=request,
                sessions=sessions,
            )
        # Invariant 1, after every action.
        assert await ledger.balance(db_session, portfolio_id) >= 0

    # Friday: the old listing's last session.
    friday_clock = FakeClock(_FRIDAY_OPEN)
    friday_store = TickStore(redis_client, friday_clock)
    await friday_store.publish(
        [
            Quote(
                instrument_id=ids["old"],
                last_price=_OLD_PRICE,
                close_price=_OLD_PRICE,
                volume=None,
                ts=_FRIDAY_OPEN,
                source="upstox_ws",
                mode="live",
            )
        ]
    )
    for kind, pct in friday:
        await trade(friday_clock, friday_store, kind, pct, "old")

    # The switch is detected, and Monday's 08:45 job runs: sweep, migrate,
    # sweep (worker/tasks.py), a second apart so the fold can order them.
    db_session.add(
        InstrumentSuccession(
            predecessor_id=ids["old"],
            successor_id=ids["new"],
            effective_date=TODAY,
            rule="manual" if arrival == "reviewed" else "auto",
            status="active",
            price_factor=factor if arrival == "reviewed" else None,
            evidence="property fixture",
            detected_at=_MONDAY_0845,
        )
    )
    await db_session.commit()
    job_clock = FakeClock(_MONDAY_0845)
    await apply_due_corporate_actions(
        db_session, job_clock, redis=redis_client, successions_live=True
    )
    job_clock.advance(timedelta(seconds=1))
    await apply_due_successions(db_session, job_clock, redis=redis_client)
    job_clock.advance(timedelta(seconds=1))
    await apply_due_corporate_actions(
        db_session, job_clock, redis=redis_client, successions_live=True
    )

    # Monday: the new listing trades; the old one is refused.
    monday_clock = FakeClock(OPEN)
    monday_store = TickStore(redis_client, monday_clock)
    await monday_store.publish(
        [
            Quote(
                instrument_id=ids["new"],
                last_price=_NEW_PRICE,
                close_price=_NEW_PRICE,
                volume=None,
                ts=OPEN,
                source="upstox_ws",
                mode="live",
            )
        ]
    )
    for kind, pct in monday:
        verb, which = kind.split("_")
        before = await db_session.scalar(
            select(func.count()).select_from(Order).where(Order.instrument_id == ids["old"])
        )
        await trade(monday_clock, monday_store, verb, pct, which)
        if which == "old":
            # Refused before any write: no order row on the superseded listing.
            after = await db_session.scalar(
                select(func.count()).select_from(Order).where(Order.instrument_id == ids["old"])
            )
            assert after == before

    from paperbull.trading.models import InstrumentSuccessionApplication

    detail = await db_session.scalar(
        select(InstrumentSuccessionApplication.detail).where(
            InstrumentSuccessionApplication.predecessor_id == ids["old"],
            InstrumentSuccessionApplication.portfolio_id == portfolio_id,
        )
    )
    if detail is not None and detail["mode"] in ("moved", "merged"):
        SUCCESSION_REACH[arrival] += 1

    # Invariant 2, through the succession.
    migration_factors = (factor,) if arrival in ("reviewed", "successor_action") else ()
    expected_old, expected_new = await _qty_through_a_succession(
        db_session,
        portfolio_id=portfolio_id,
        old_id=ids["old"],
        new_id=ids["new"],
        migration_factors=migration_factors,
    )
    held_old = await holding_qty(db_session, portfolio_id=portfolio_id, instrument_id=ids["old"])
    held_new = await holding_qty(db_session, portfolio_id=portfolio_id, instrument_id=ids["new"])
    assert (held_old, held_new) == (expected_old, expected_new)
    assert held_old == 0
    # Invariant 3: a migration moves no cash, and its cancellations release
    # exactly what was reserved.
    assert await ledger.balance(db_session, portfolio_id) == await _cash_rebuilt_from_fills(
        db_session, portfolio_id
    )
    # Invariant 4, and nothing pending is left on the dead listing.
    fill_order_ids = (
        await db_session.scalars(
            select(Fill.order_id)
            .join(Order, Order.id == Fill.order_id)
            .where(Order.portfolio_id == portfolio_id)
        )
    ).all()
    assert len(fill_order_ids) == len(set(fill_order_ids))
    assert (
        await db_session.scalar(
            select(func.count())
            .select_from(Order)
            .where(Order.instrument_id == ids["old"], Order.status == OrderStatus.PENDING)
        )
        == 0
    )

    portfolio.status = PortfolioStatus.ARCHIVED
    await db_session.commit()


def test_every_arrival_of_a_switch_factor_carried_a_held_position() -> None:
    """Each of S-F's four arrivals migrated a real position at least once.

    The four `@example`s each hold a position through the switch, so this is
    guaranteed by the pinned half; generation adds breadth. Without it,
    invariant 2 through a succession would pass for an example that sold out
    on Friday under any statement of the migration's factor.
    """
    if not SUCCESSION_REACH:
        pytest.skip("the succession property test did not run in this session")
    print(f"\nsuccession reach by arrival: {dict(sorted(SUCCESSION_REACH.items()))}")
    assert set(SUCCESSION_REACH) == set(_ARRIVALS)
