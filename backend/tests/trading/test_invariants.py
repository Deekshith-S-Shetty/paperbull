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
"""

import contextlib
import logging
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_FLOOR, ROUND_HALF_UP, Decimal
from uuid import uuid4

import pytest
from hypothesis import HealthCheck, example, given, settings, target
from hypothesis import strategies as st
from sqlalchemy import select

from paperbull.market_data.calendar.domain import TradingCalendar
from paperbull.market_data.candles.models import CandleDaily, CandleMinute
from paperbull.market_data.live.store import Quote, TickStore
from paperbull.market_data.sessions import NseSessions
from paperbull.platform.clock import FakeClock
from paperbull.trading import exit_plans, ledger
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
from paperbull.trading.models import Fill, Holding, Order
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
# does. Review measured that over five fixed seeds with these examples neutered,
# and the `generated_*` tallies this file now keeps reproduce those figures
# exactly at `--hypothesis-seed=1..5`, which is as close to a cross-check as the
# two measurements can get:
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
}
_PINNED_ROUTES = (_SELL_GUARD_ROUTE, _BUY_GUARD_ROUTE)


@pytest.mark.timeout(300)
@settings(
    deadline=None,
    max_examples=200,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(sequence=actions, gap_up=gaps)
@example(**_SELL_GUARD_ROUTE)
@example(**_BUY_GUARD_ROUTE)
async def test_invariants_hold_for_any_sequence_of_orders(
    db_session,
    redis_client,
    sequence: list[tuple[str, int, str]],
    gap_up: dict[str, bool],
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
            sequence == route["sequence"] and gap_up == route["gap_up"] for route in _PINNED_ROUTES
        )
        else "generated"
    )
    refusals_before = (
        ACTION_COUNTS["overdraw_refused_buy"],
        ACTION_COUNTS["overdraw_refused_sell"],
        ACTION_COUNTS["states_a_sale_would_overdraw"],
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
        ("buy_refusals", "sell_refusals", "sale_would_overdraw_states"),
        refusals_before,
        strict=True,
    ):
        total_key = {
            "buy_refusals": "overdraw_refused_buy",
            "sell_refusals": "overdraw_refused_sell",
            "sale_would_overdraw_states": "states_a_sale_would_overdraw",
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

    # Invariant 2: each instrument's holding equals the fills that made it.
    rows = (
        await db_session.execute(
            select(Order.instrument_id, Order.side, Fill.qty)
            .join(Fill, Fill.order_id == Order.id)
            .where(Order.portfolio_id == user_portfolio.id)
        )
    ).all()
    net_qty: dict[int, Decimal] = {
        instrument_ids[BIG]: Decimal("0"),
        instrument_ids[PENNY]: Decimal("0"),
    }
    for instrument_id, side, filled_qty in rows:
        delta = Decimal(filled_qty) if side == OrderSide.BUY else -Decimal(filled_qty)
        net_qty[instrument_id] += delta
    held_by_instrument: dict[int, Decimal] = {}
    for instrument_id, expected in net_qty.items():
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
