"""§5.7's `dual_momentum`: Antonacci-style dual momentum over Indian indices.

§5.7's row, verbatim: `dual_momentum | Dual momentum (Antonacci-style) |
Long-term | Monthly: Nifty 50 vs Midcap 150 vs liquid/gold proxy by 12-month
return; hold the winner, cash if absolute momentum negative`. Two momentum
tests, applied once a month: **relative** (which leg has the highest
12-month return) and **absolute** (is that winner's return negative -- if
so, hold cash instead).

**This entrant ships two legs, not three, and the omission is named here
rather than filled with a proxy.** M3c Task 7 resolved the third leg
empirically (`task-7-report.md`, Step 1). The instruments exist --
`GOLDBEES` (Nippon India ETF Gold BeES, ISIN `INF204KB17I5`) and
`LIQUIDBEES` are both in `instruments` -- but neither can be a leg of this
entrant as it is built:

- **A liquid ETF's price is not its return.** `LIQUIDBEES` pays its yield as
  daily dividend units, so its close sits at ~1000 forever (measured:
  999.99 to 1000.00 across every stored session). A 12-month *price*
  return on it is ~0 by construction; as a leg it would be indistinguishable
  from cash at a 0% rate, which this entrant already has, and it would hide
  the real ~6-7% the fund earns. The liquid half of "liquid/gold" is
  therefore represented, approximately and with that understatement, by the
  cash rule itself.
- **A gold leg is an instrument, and this entrant's other legs are index
  series.** A gold leg needs `GOLDBEES`'s *candles*, reached by
  `instrument_id`, and `PointInTimeData` has no point-in-time symbol or ISIN
  lookup: the entrant would have to hardcode a database identity column, or
  reach past the proxy through a raw session -- the thing
  `entrants/momentum.py`'s docstring explains `pit.py`'s AST fence cannot
  see. Adding that lookup to `pit.py` is outside this task. It is the
  change that would let a gold leg be added here, and the `code` below is
  deliberately unchanged so that adding it later changes the entrant's
  behaviour, not its name.

**What the omission costs:** in a period where both equity legs fall and
gold rises, the spec's entrant would rotate into gold; this one sits in
cash at 0%. Its Arena figure understates dual momentum's defensive return
in exactly the regimes the third leg exists for. A gold leg backed by the
wrong instrument would be worse -- it would change which asset the entrant
rotates into without changing its name -- which is why there is no silent
proxy here.

**Scored from a stitched rotation series, not a simulated portfolio.** Both
legs are indices, and an index is not tradeable (five guard sites; the one an
entrant meets is `research/backtest.py`'s `_refuse_if_index`). So, like
`nifty50_bh` (M3a Rulings 13/15/20), **`select` always returns `[]`** and
this entrant's figure comes from a curve handed to
`research.backtest.score_curve`. The alternative -- rotating between
tradeable ETF proxies for the indices (`NIFTYBEES`, `MID150BEES`) -- would
pay real costs through `run_backtest`, but it scores a fund's tracking
error and expense ratio under the index's name, and it would make this the
one entrant whose benchmark-shaped legs are read differently from the
benchmark itself. The stitched series is the reading most consistent with
how M3a scores `nifty50_bh`. **Its cost:** the stitched curve pays no
charges or slippage on its twelve-a-year possible switches, so its CAGR is
before costs while every portfolio entrant's is after them -- a flattering
direction, by at most the cost of one round trip per switch.

**Because `select` is `[]`, it is not where the mechanic lives.** A `select`
returning `[]` is indistinguishable from `nifty50_bh`'s, so every test of
"the winner" written against it would be vacuous. The decision is
therefore public and directly testable in three pieces:

- `pick_winner(returns, priority)` -- the pure rule over bare returns;
- `DualMomentum.winner(data)` -- that rule over the legs' 12-month returns
  as of `data.as_of`, `None` meaning cash;
- `DualMomentum.stitched_curve(session, end, sessions)` -- the curve each
  month's choice earns.

**The rule's four edges, each a ruling:**

1. **Zero is held, not cash.** The spec says "cash if absolute momentum
   *negative*", and zero is not negative, so the test is `best < 0`.
   Antonacci's own absolute-momentum test compares against a T-bill rate,
   under which a zero return would lose to cash; here cash earns 0, so at
   exactly zero the two are tied and the spec's literal wording decides.
   An exact-zero 12-month return on a four-decimal index level is a
   near-measure-zero event, so the choice is cheap either way -- it is
   pinned so it is a decision, not an accident.
2. **A tie goes to the earlier leg in `LEGS`** -- Nifty 50, the larger and
   less volatile index and the Arena's own benchmark. `pick_winner` sorts
   on `(-return, priority index)` explicitly; it does not rely on the
   mapping's iteration order, which would coincide with `LEGS` by
   construction in `winner` and so could not be told apart from it there.
3. **Insufficient history is ineligible, never zero.** A leg with fewer than
   253 points has no 252-session return (`level_return` returns `None`),
   and it is dropped before ranking. A zero would compete: it would beat a
   negative leg and be held.
4. **One ineligible leg does not disqualify the other.** The eligible leg
   is ranked alone and held if it is not negative -- the house idiom every
   sibling entrant applies to a `None` score. Nifty Midcap 150's history is
   shorter than Nifty 50's, so early in a long backtest this entrant is
   Nifty 50 absolute momentum alone. The alternative, cash until every leg
   is eligible, would make the curve flat over that stretch and present a
   data gap as a decision to hold cash; this one presents it as a
   one-leg strategy. Both misdescribe the stretch; this one at least
   invests.

**The 12-month return is `research/factors.py`'s `level_return`, the body
`total_return` itself now delegates to.** An index series is `SeriesPoint`s
with a `.value`, not candles with a `.close`, so `total_return` cannot read
it; rather than restate the arithmetic here, or wrap index levels in
`Candle`s that would invent an open, a high and a volume nobody observed,
the one body was lifted to work over bare levels. `_RETURN_LOOKBACK` is
`TWELVE_MONTH_SESSIONS + 1` -- 253 points for a 252-session return, the
off-by-one every sibling entrant's docstring records.

**The stitch, and the alignment that keeps it honest.** The calendar is
Nifty 50's own dates in the window (the last `sessions` points at or
before `end`). The window's first day and the first trading day of each
later month are rebalance days -- computed by `backtest.py`'s
`_rebalance_bucket` with `self.rebalance`, so this entrant's cadence is the
one definition the backtester uses, and the `rebalance` attribute is
genuinely what drives it rather than a label (a private import, taken
deliberately over a second copy of the bucket rule). **The decision at a
rebalance day is made with data through that day's close, and earns from
that close onward:** each step `d-1 -> d` earns the return of the leg
chosen at the latest rebalance day *strictly before* `d`. Applying a
month's choice to the step into the day it was chosen on would let the
choice see the return it then earns -- a look-ahead the tests pin by a
fixture where the two alignments give different curves. A held leg missing
a level on a calendar date raises rather than earning a flat step, which
would silently be cash. Cash earns exactly 0: no interest is credited, the
understatement the liquid-leg paragraph above already names.

**`backtest.py`'s simulation is not reached by this shape.** `run_backtest`
would call `select` on every monthly bucket day and receive `[]` each time;
the cadence is unobservable there, exactly as `nifty50_bh`'s is. The
cadence this entrant *has* is the stitch's, and that is where it is tested.

`horizon = Horizon.LONG_TERM` and `rebalance = RebalanceSchedule.MONTHLY`,
both as the spec row states.
"""

from collections.abc import Mapping, Sequence
from datetime import date
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.series.keys import NIFTY_50, NIFTY_MIDCAP_150
from paperbull.research.backtest import _rebalance_bucket
from paperbull.research.factors import TWELVE_MONTH_SESSIONS, level_return
from paperbull.research.pit import PointInTimeData
from paperbull.research.strategy import Horizon, RebalanceSchedule, Strategy, TargetPosition

LEGS: tuple[str, ...] = (NIFTY_50, NIFTY_MIDCAP_150)
"""The legs, **in tie-break priority order** -- see the module docstring's
ruling 2. Nifty 50 also supplies the stitch's calendar (`CALENDAR_KEY`)."""

CALENDAR_KEY = NIFTY_50
"""The series whose dates are the stitched curve's trading days. Named
separately from `LEGS[0]` so reordering the tie-break cannot silently move
the calendar."""

_RETURN_LOOKBACK = TWELVE_MONTH_SESSIONS + 1
"""Points requested per leg: a 252-session return needs 253 levels."""

_CURVE_BASE = Decimal("1")
"""The stitched curve's first value. `score_curve` reads only ratios, so any
positive base scores identically; 1 makes every value a growth multiple."""


def pick_winner(returns: Mapping[str, Decimal | None], priority: Sequence[str]) -> str | None:
    """The leg to hold, or `None` for cash.

    `None` returns are ineligible and dropped. Among the rest, the highest
    return wins; an exact tie goes to the leg earlier in `priority`. If the
    winner's return is negative -- strictly; zero is held -- the answer is
    cash. No eligible leg is cash. A key missing from `priority` raises
    `ValueError`: a leg with no place in the tie-break has no defined rank.
    """
    eligible = [(leg, value) for leg, value in returns.items() if value is not None]
    if not eligible:
        return None
    leg, best = min(eligible, key=lambda item: (-item[1], priority.index(item[0])))
    if best < 0:
        return None
    return leg


class DualMomentum:
    """§5.7's `dual_momentum`. See the module docstring for the two-leg
    decision, the scoring shape and the four rulings on the rule's edges."""

    code = "dual_momentum"
    horizon = Horizon.LONG_TERM
    rebalance = RebalanceSchedule.MONTHLY

    legs: tuple[str, ...] = LEGS

    async def select(self, as_of: date, data: PointInTimeData) -> list[TargetPosition]:
        """Always `[]`: both legs are indices, and an index is not tradeable.
        The decision is `winner`; the score is `stitched_curve`."""
        return []

    async def winner(self, data: PointInTimeData) -> str | None:
        """The series key to hold from `data.as_of`'s close, or `None` for
        cash, by each leg's 252-session return at or before `data.as_of`."""
        returns: dict[str, Decimal | None] = {}
        for leg in self.legs:
            points = await data.index_series(leg, lookback=_RETURN_LOOKBACK)
            returns[leg] = level_return([point.value for point in points], TWELVE_MONTH_SESSIONS)
        return pick_winner(returns, self.legs)

    def rebalance_days(self, calendar: Sequence[date]) -> list[date]:
        """The days of `calendar` (chronological) on which a decision is
        made: the first, and the first of each later `self.rebalance`
        bucket -- `backtest.py`'s own rule, by its own function."""
        days: list[date] = []
        previous: tuple[int, int] | None = None
        for day in calendar:
            bucket = _rebalance_bucket(day, self.rebalance)
            if bucket != previous:
                days.append(day)
                previous = bucket
        return days

    async def stitched_curve(
        self, session: AsyncSession, end: date, sessions: int
    ) -> list[tuple[date, Decimal]]:
        """The rotation's growth curve over the last `sessions` trading days
        of `CALENDAR_KEY` at or before `end`, starting at 1.

        Every read goes through a `PointInTimeData`: the levels are read as
        of `end` (a level at `d` only ever prices the step ending at `d`),
        and each decision is read as of its own rebalance day, so no
        decision can see a level after the day it was made. The shape
        `score_curve` takes, directly.
        """
        at_end = PointInTimeData(session, end)
        calendar = [point.trade_date for point in await at_end.index_series(CALENDAR_KEY, sessions)]
        levels: dict[str, dict[date, Decimal]] = {}
        for leg in self.legs:
            points = await at_end.index_series(leg, sessions)
            levels[leg] = {point.trade_date: point.value for point in points}

        rebalance_days = set(self.rebalance_days(calendar))
        curve: list[tuple[date, Decimal]] = []
        value = _CURVE_BASE
        holding: str | None = None
        previous: date | None = None
        for day in calendar:
            # The step into `day` is earned by what was held at the previous
            # close; only then is `day`'s own decision made. Reversing these
            # two lines is the look-ahead the tests exist to catch.
            if previous is not None:
                value *= _step(levels, holding, previous, day)
            curve.append((day, value))
            if day in rebalance_days:
                holding = await self.winner(PointInTimeData(session, day))
            previous = day
        return curve


def _step(
    levels: Mapping[str, Mapping[date, Decimal]], holding: str | None, start: date, end: date
) -> Decimal:
    """The growth factor of `holding` from `start` to `end`; 1 for cash."""
    if holding is None:
        return Decimal(1)
    series = levels[holding]
    for day in (start, end):
        if day not in series:
            raise ValueError(
                f"{holding} has no level on {day.isoformat()}, a day it is held "
                f"through; a missing step would silently earn nothing"
            )
    return series[end] / series[start]


DUAL_MOMENTUM: Strategy = DualMomentum()
"""The singleton entrant. See `entrants/momentum.py`'s identical pattern."""
