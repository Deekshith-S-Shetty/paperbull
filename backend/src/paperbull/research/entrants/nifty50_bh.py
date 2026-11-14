"""§5.7's benchmark entrant: Nifty 50 buy & hold.

§5.7's entrant table names this row exactly: *"Nifty 50 buy & hold --
benchmark -- Index series."* It is the simplest `Strategy` that exists, and
M3a's plan chose it deliberately as the final build task because it
exercises the whole chain -- the `Strategy` contract, a point-in-time read,
the cost model, the backtester -- while having an answer a human can verify
by looking at two index levels.

**`select` always returns `[]`, and that is not a placeholder -- it is the
entrant's entire mechanic.** An index is not tradeable. That constraint is
enforced today at five call sites -- `trading/validation.py:87`,
`trading/fills.py:138`, `trading/watchlist.py:33`,
`market_data/instruments/service.py:233` and `research/backtest.py`'s
`_refuse_if_index` -- and this entrant adds no sixth guard of its own,
because it never emits anything a guard would need to catch. (The fifth is
the one an entrant author needs: it is what refuses a `TargetPosition`
naming an index, and it already existed when this file was written. This
docstring said "four" anyway, which is the kind of drift that makes a count
worth stating as a list.) A "buy & hold Nifty 50" benchmark cannot be expressed as a
`TargetPosition` naming the index: there is no tradeable instrument to name,
and sizing a basket of the index's 50 constituents to replicate it is a
different (and far more complicated) entrant that §5.7 does not ask for here.
So this entrant is a returns series, not a portfolio (Ruling 4 of
`research/backtest.py`'s plan).

**A consequence worth stating plainly: `run_backtest(session, NIFTY50_BH,
...)` is not how this entrant is scored.** Because `select` returns `[]`,
the simulated portfolio never trades, and `run_backtest` correctly reports
`cagr_after_costs=0.0` and `trades=0` -- correct for a book that never
traded, and useless as the benchmark column every other entrant is compared
against. The informative figure is read from the Nifty 50 *series* itself
(`PointInTimeData.index_series`, keyed by `SERIES_KEY` below) and scored
through `research.backtest.score_curve` -- the same function `_metrics`
routes every entrant's portfolio curve through, so the benchmark and the
entrants are measured by identical arithmetic rather than merely comparable
ones. That scoring call lives in the caller that builds the leaderboard (and,
for now, in this task's own tests) -- not in this module, which produces
only the `Strategy` itself.

**`horizon = Horizon.LONG_TERM`.** §5.7's entrant table does not give the
benchmark a horizon, and buy-and-hold over the full backtest window is the
long-term slot by any reading; §5.1's table pairs `long_term` with a
400-session time barrier, the longest of the three, which is also the right
shape for a benchmark meant to span an entire backtest.

**`rebalance = RebalanceSchedule.SEMIANNUAL`, and this is a judgement call,
not a derived fact.** `RebalanceSchedule` has no `"never"` member -- its five
values (`daily`, `weekly`, `monthly`, `quarterly`, `semiannual`) are all real
cadences -- so some real cadence has to be named here, and the choice is
purely cosmetic: **the cadence is completely unobservable for this entrant.**
`_rebalance_bucket` (`research/backtest.py`) decides which days are
rebalance days for a given schedule; a rebalance day calls `_rebalance`,
which calls `strategy.select`; `select` above always returns `[]`; so
whatever `_rebalance` does with an empty selection, it does identically on
every schedule. No value of `rebalance` changes a single order, fill, or
metric this backtester can produce for this entrant -- there is nothing to
observe. `SEMIANNUAL` is named anyway because it is the longest cadence the
enum has, the spelling that reads most honestly to a human as "as close to
never as this enum can say" without inventing a sixth member, which would be
a `Protocol`-shape change outside this task's remit and which §5.7's own
enum does not have.
"""

from datetime import date

from paperbull.market_data.series.keys import NIFTY_50
from paperbull.research.pit import PointInTimeData
from paperbull.research.strategy import Horizon, RebalanceSchedule, Strategy, TargetPosition

SERIES_KEY = NIFTY_50
"""The Nifty 50 series (`market_data/series/keys.py`) this entrant benchmarks.

`select` below never reads this -- an index is not tradeable, so there is no
price to size a position against -- but it is exported so a caller that wants
to score this entrant from its series (build
`[(point.trade_date, point.value) for point in series]` from
`PointInTimeData.index_series(SERIES_KEY, lookback)` and hand it to
`research.backtest.score_curve`) names the right key without hardcoding the
string `series/keys.py` already owns a second time.
"""


class Nifty50BuyAndHold:
    """§5.7's benchmark entrant. See the module docstring for the full case;
    this class is deliberately the only thing it produces."""

    code = "nifty50_bh"
    horizon = Horizon.LONG_TERM
    rebalance = RebalanceSchedule.SEMIANNUAL

    async def select(self, as_of: date, data: PointInTimeData) -> list[TargetPosition]:
        """Always `[]`. An index is not tradeable, so there is no position
        for this entrant to hold -- see the module docstring. `as_of` and
        `data` are accepted to satisfy `Strategy` and never read: no price,
        no universe membership and no history changes this answer.
        """
        return []


NIFTY50_BH: Strategy = Nifty50BuyAndHold()
"""The singleton entrant. Construct it once here rather than calling
`Nifty50BuyAndHold()` again at each call site -- there is no per-call state
to keep separate, and the `Strategy`-typed annotation is a standing
`mypy --strict` check that this class still satisfies the `Protocol`."""
