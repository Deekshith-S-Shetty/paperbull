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
`ex_date <= as_of`. So reading candle `d` from an accessor dated `d` can
never apply anything to it: every visible factor has `ex_date <= d`, and none
of those touch a candle dated `d`. The factor is visible exactly when it is
inapplicable. Measured: the two sabotages "read raw candles" and "stitch one
accessor per date" produce **the same** equity curve, to the paisa. So the
single-`as_of` read is not an optimisation of a nearly-correct alternative;
it is the only thing that applies the adjustment at all.

----------------------------------------------------------------------------
At most one order per instrument per day -- `costs.py` depends on it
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

The same rule is why a position entered at today's open is not exit-evaluated
until tomorrow: a same-day entry and exit would be two orders for one
instrument on one date. It is also the honest reading of a daily bar, which
records no intraday sequence.

**One thing `_execute` does deliberately: `positions.pop(instrument_id)` has
no default.** A second sell of an already-closed position raises `KeyError`
rather than selling shares the book does not hold, so if the netting above is
ever removed the result is a crash and not a silent double charge. That is
the better failure, and it is the reason to leave the bare `pop` alone --
"hardening" it to `pop(..., None)` would convert exactly the hazard
`costs.py` warns about from loud to silent. (Measured: with the netting
removed and the `pop` made tolerant, one 9,755-share position sells twice on
one date and the ₹15.34 depository charge is collected twice, ₹30.68.)

----------------------------------------------------------------------------
Rulings this module makes, and why
----------------------------------------------------------------------------

**1. A rebalance does not resize a position it re-selects.** §5.7 states one
rebalance mechanic -- "rebalance strategies exit on removal at next
rebalance" -- and §5.6 sizes a position when it is *bought*. Nothing in the
spec asks for drift correction, and inventing it would add turnover, and
therefore cost drag, to every entrant that the spec never asked for. So an
entry happens only into a flat position; a re-selection of something already
held is not an order. (An equal-weight book therefore drifts between
rebalances. If the spec owner wants drift corrected, that is a change to this
ruling, and it changes every entrant's turnover.)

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

**`numeric.py` is the only `Decimal`/`float` boundary and this module is its
only production caller.** `to_float` is applied to the equity curve, once,
on the way into `vectorbt`. `from_float` has no call site here and must not
acquire one for symmetry: nothing downstream of `vectorbt` becomes money
again.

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
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_FLOOR, ROUND_HALF_UP, Decimal

import pandas as pd
import vectorbt  # noqa: F401  -- the import is what registers the `.vbt` accessor
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.candles.queries import Candle, average_daily_traded
from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.sessions import AssetClass
from paperbull.research.costs import slipped_price, trade_cost
from paperbull.research.numeric import to_float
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
_PAISE = Decimal("0.01")
_PRICE = Decimal("0.0001")


@dataclass(frozen=True)
class BacktestResult:
    """Every metric §5.4 names, as ratios.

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
class BacktestRun:
    """`BacktestResult` plus the two series §5.4's metrics are computed from.

    `run_backtest` returns only the result, because that is the interface
    §5.4 specifies. This richer sibling exists for two reasons, both of them
    concrete: the equity curve is what §5.7's Arena leaderboard overlays
    against Nifty 50 and what `strategy_backtests.equity_curve_ref` stores,
    and the fill list is what makes the cost model and the one-order-per-day
    rule assertable from a test. Recovering either by re-running the
    simulation would be a second code path that could disagree with this one.
    """

    result: BacktestResult
    equity_curve: tuple[tuple[date, Decimal], ...]
    fills: tuple[Fill, ...]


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


def _rebalance_bucket(day: date, schedule: RebalanceSchedule) -> tuple[int, int]:
    """The period `day` belongs to under `schedule`.

    A day is a rebalance day when it is the first trading day of its bucket
    *inside the window*, which makes the window's own first day a rebalance
    day too -- a monthly entrant starting mid-month must not sit out until
    the next month. Buckets, rather than a day count, are why a semiannual
    entrant rebalances twice in a calendar year however many trading days
    that year happens to hold.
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
    return (day.year, (day.month - 1) // 6)  # SEMIANNUAL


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


def _net_day_orders(queued: Mapping[int, _Order], triggered: Mapping[int, _Order]) -> list[_Order]:
    """At most **one** order per instrument per day.

    **`research/costs.py`'s `dp_applies = (side == SELL)` depends on this
    function.** That ruling is exact only while no instrument sells twice in
    a day; `candles_daily`'s composite primary key guarantees one *bar* per
    instrument per day and says nothing about orders. A queued rebalance
    removal and a stop firing on the same bar are two same-day sells, and the
    depository charge would be collected twice where the engine collects it
    once.

    A queued order wins, and keeps the open's price: it executes at the
    session open, before anything inside the bar (Ruling 2). Sells are
    returned before buys so that the day's proceeds can fund the day's
    purchases, which is both what a real rebalance does and what the engine's
    own open sweep does.
    """
    merged = dict(triggered)
    merged.update(queued)
    return sorted(
        merged.values(), key=lambda order: (order.side != OrderSide.SELL, order.instrument_id)
    )


@dataclass
class _Position:
    """A held position. Entered whole and exited whole, so there are no lots.

    That is a consequence of Ruling 1 (a rebalance never resizes what it
    re-selects) plus the affordability rule (an unaffordable entry is not
    taken rather than part-filled): every position is one clean round trip,
    which is why `trades`, `hit_rate` and the two averages need no pro-rata
    apportionment of an entry charge across partial exits.
    """

    qty: Decimal
    entry_date: date
    paid: Decimal  # cash out at entry, charges included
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
        self._bars: dict[int, dict[date, Candle]] = {}
        self._instruments: dict[int, Instrument | None] = {}
        self._adtv: dict[tuple[int, date], Decimal | None] = {}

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
            orders = _net_day_orders(queued, triggered)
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
            bucket = _rebalance_bucket(day, self._strategy.rebalance)
            if bucket not in seen:
                seen.add(bucket)
                queued = await self._rebalance(day, positions, equity)

        gross = self._gross_curve(fills, references)
        return BacktestRun(
            result=self._metrics(equity_curve, gross, returns, fills),
            equity_curve=tuple(equity_curve),
            fills=tuple(fills),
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
        """
        data = PointInTimeData(self._session, day)
        targets = await self._strategy.select(data.as_of, data)
        wanted: dict[int, TargetPosition] = {}
        for target in targets:
            _check_exit_shape(target)
            await self._refuse_if_index(target.instrument_id)
            wanted[target.instrument_id] = target

        orders: dict[int, _Order] = {}
        for instrument_id in positions:
            if instrument_id in wanted:
                continue  # still selected: left alone, never resized (Ruling 1)
            orders[instrument_id] = _Order(
                instrument_id=instrument_id,
                side=OrderSide.SELL,
                qty=positions[instrument_id].qty,
                reference=None,  # fills at tomorrow's open
                limit=None,  # the don't-chase cap is a buyer's rule
                slips=True,
                reason=FillReason.REMOVAL,
            )
        for instrument_id, target in wanted.items():
            if instrument_id in positions:
                continue  # already held (Ruling 1)
            bar = await self._bar(instrument_id, day)
            if bar is None:
                continue  # no price on the signal day: nothing to size against
            qty = _entry_qty(equity, target.weight, bar.close)
            if qty <= 0:
                continue
            orders[instrument_id] = _Order(
                instrument_id=instrument_id,
                side=OrderSide.BUY,
                qty=qty,
                reference=None,  # fills at tomorrow's open
                # §5.5: the limit is +2% over the *reference close of t*, and
                # `bar.close` is that close read from the single-`as_of` path.
                limit=_dont_chase_limit(bar.close),
                slips=True,
                reason=FillReason.ENTRY,
                target=target.target,
                stop=target.stop,
                exit_date=target.exit_date,
            )
        return orders

    async def _triggers(self, positions: Mapping[int, _Position], day: date) -> dict[int, _Order]:
        """Target / stop / time exits that fire on `day`'s bar.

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
            if decision is None and position.exit_date is not None and day >= position.exit_date:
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
            )
        return orders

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
        """
        bar = await self._bar(order.instrument_id, day)
        if bar is None:
            return None
        reference = order.reference
        if reference is None:
            if order.limit is not None and bar.open > order.limit:
                # §5.5/§5.6: not within the don't-chase limit, so not taken.
                return None
            reference = bar.open
        instrument = await self._instrument(order.instrument_id)
        tick = instrument.tick_size_rupees if instrument is not None else None
        if order.slips:
            price = slipped_price(
                side=order.side,
                reference=reference,
                qty=order.qty,
                adtv=await self._adtv_for(order.instrument_id, day),
                tick=tick,
            )
        else:
            # The engine honours `applies_slippage=False` exactly: a target
            # fills at its own level, with no slippage and no tick alignment
            # (`triggers.fire_trigger`). Not this module's asymmetry to fix.
            price = reference.quantize(_PRICE, rounding=ROUND_HALF_UP)
        charge = trade_cost(side=order.side, price=price, qty=order.qty, rates=self._rates)
        turnover = (order.qty * price.quantize(_PRICE, rounding=ROUND_HALF_UP)).quantize(
            _PAISE, rounding=ROUND_HALF_UP
        )

        closed: Decimal | None = None
        if order.side == OrderSide.BUY:
            if turnover + charge > cash:
                return None  # §5.6: "otherwise logged `not_taken`"
            cash -= turnover + charge
            positions[order.instrument_id] = _Position(
                qty=order.qty,
                entry_date=day,
                paid=turnover + charge,
                exit_date=order.exit_date,
                # A **transient** `ExitPlan`, never added to a session and
                # never persisted: it exists only so `evaluate_candle` can be
                # reused rather than §4.3's gap rule and stop-before-target
                # ordering reimplemented here. M3a writes nothing.
                plan=ExitPlan(stop_loss=order.stop, target=order.target),
            )
        else:
            position = positions.pop(order.instrument_id)
            cash += turnover - charge
            closed = (turnover - charge - position.paid) / position.paid
        fill = Fill(
            trade_date=day,
            instrument_id=order.instrument_id,
            side=order.side,
            qty=order.qty,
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
        """
        if instrument_id not in self._bars:
            candles = await self._prices.candles_since(instrument_id, self._since)
            self._bars[instrument_id] = {candle.trade_date: candle for candle in candles}
        return self._bars[instrument_id].get(day)

    async def _instrument(self, instrument_id: int) -> Instrument | None:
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
        """
        key = (instrument_id, day)
        if key not in self._adtv:
            traded = await average_daily_traded(self._session, instrument_id, day)
            self._adtv[key] = traded.turnover if traded is not None else None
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
        return total.quantize(_PAISE, rounding=ROUND_HALF_UP)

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
        """
        cash = self._initial_cash
        held: dict[int, Decimal] = {}
        by_day: dict[date, list[tuple[Fill, Decimal]]] = {}
        for fill, reference in zip(fills, references, strict=True):
            by_day.setdefault(fill.trade_date, []).append((fill, reference))
        curve: list[Decimal] = []
        for day in self._days:
            for fill, reference in by_day.get(day, []):
                price = reference.quantize(_PRICE, rounding=ROUND_HALF_UP)
                value = (fill.qty * price).quantize(_PAISE, rounding=ROUND_HALF_UP)
                if fill.side == OrderSide.BUY:
                    cash -= value
                    held[fill.instrument_id] = fill.qty
                else:
                    cash += value
                    held.pop(fill.instrument_id, None)
            total = cash
            for instrument_id, qty in held.items():
                close = self._last_close(instrument_id, day)
                if close is not None:
                    total += qty * close
            curve.append(total.quantize(_PAISE, rounding=ROUND_HALF_UP))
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
        cagr, drawdown, sharpe = _statistics(index, net)
        cagr_before, _, _ = _statistics(index, gross)

        wins = [float(r) for r in returns if r > 0]
        losses = [float(r) for r in returns if r <= 0]
        traded = sum((fill.qty * fill.price for fill in fills), Decimal(0))
        mean_equity = sum(net, Decimal(0)) / len(net)
        periods = len(net) - 1
        turnover = 0.0
        if mean_equity > 0:
            turnover = to_float(traded / mean_equity) * (TRADING_DAYS_PER_YEAR / periods)
        return BacktestResult(
            cagr_after_costs=cagr,
            max_drawdown=drawdown,
            sharpe=sharpe,
            hit_rate=len(wins) / len(returns) if returns else 0.0,
            avg_win=sum(wins) / len(wins) if wins else 0.0,
            avg_loss=sum(losses) / len(losses) if losses else 0.0,
            turnover=turnover,
            cost_drag=cagr_before - cagr,
            trades=len(returns),
        )


def _statistics(index: Sequence[date], equity: Sequence[Decimal]) -> tuple[float, float, float]:
    """CAGR, max drawdown and Sharpe from an equity curve, via `vectorbt`.

    **This is `numeric.py`'s boundary and the only one.** The curve crosses
    into `float64` here, once, and nothing comes back as money.

    The leading period is dropped rather than carried as a zero return: `n`
    daily closes span `n - 1` return periods, and `annualized()` raises total
    return to the power `ann_factor / len(returns)`. Keeping a spurious first
    zero would make the exponent `252 / n`, understating every CAGR by one
    day's worth of compounding, and would also dilute the Sharpe denominator
    with a period that never happened.
    """
    values = [to_float(value) for value in equity]
    series = pd.Series(
        [values[i] / values[i - 1] - 1.0 for i in range(1, len(values))],
        index=pd.DatetimeIndex(index[1:]),
    )
    accessor = series.vbt.returns(freq=_FREQ, year_freq=_YEAR_FREQ)
    return (
        _finite(float(accessor.annualized())),
        abs(_finite(float(accessor.max_drawdown()))),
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
    return (reference * (Decimal(1) + DONT_CHASE_HEADROOM)).quantize(_PAISE, rounding=ROUND_FLOOR)


def _entry_qty(equity: Decimal, weight: Decimal, reference: Decimal) -> Decimal:
    """Whole shares an entry buys: §5.6's weighted allocation of portfolio
    value, divided by the worst price the order can fill at.

    The denominator is the don't-chase limit grown by the engine's own
    `CASH_BUFFER` (§4.1's 0.5% slippage allowance, `trading/validation.py`),
    which is the same reservation the live engine makes for a market buy.
    Sizing against the bare reference close would systematically overshoot:
    the order fills at the *next* open, which the limit allows to be 2%
    higher, and then pays slippage and charges on top. 0.5% covers the ~0.12%
    buy-side charge at the seeded rates with room to spare, and the exact
    affordability check still happens at the fill.
    """
    limit = _dont_chase_limit(reference)
    if limit <= 0:
        return Decimal(0)
    return (equity * weight / (limit * (Decimal(1) + CASH_BUFFER))).to_integral_value(
        rounding=ROUND_FLOOR
    )
