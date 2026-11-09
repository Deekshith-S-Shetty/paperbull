"""Point-in-time data access: the accessor that cannot look ahead (§5.2, §5.7).

A lookahead bug found after three subsystems are built on top invalidates
every backtest figure above it, **and there is no way to tell from the figures
that it happened** -- a strategy that peeked produces a smooth, plausible
equity curve, not an error. So this module does not *filter* the future out;
it makes the future **inexpressible**.

**The whole guarantee, in one sentence: there is exactly one date in this
object, it arrives at construction, and no method accepts another one.**

Concretely:

- `as_of` is set in `__init__` and exposed through a getter with no setter,
  over `__slots__`, so it cannot be reassigned or shadowed mid-run. A caller
  that wants a different date must build a different `PointInTimeData`, which
  is the operation a backtester's own loop performs anyway.
- **No accessor takes a `date`.** Not an `end`, not an `until`, not an
  optional override. Every upper bound in this file is `self._as_of`, read
  directly off the instance at the point of the query. A reviewer does not
  have to check each query against a caller-supplied bound, because there is
  no caller-supplied bound to check -- and
  `test_no_accessor_can_be_handed_a_date` fails if that ever stops being
  true.
- A `lookback` is a **count of bars**, not a date. An `int` cannot encode a
  future date, so the one parameter a strategy does control cannot move the
  window's far end. It only decides how far *back* the window reaches, and a
  lower bound cannot leak the future.
- The clock is `as_of` too -- see `_AsOfClock`. There is no wall-clock read
  anywhere in this module, including in a default argument.

**Why not `candles/queries.py::load_candles`,** which already loads a date
range and adjusts it? Two reasons, and the second is the whole point of this
file:

1. Its contract is a date *range* (`start`, `end`). "The most recent N bars
   at or before `as_of`" is not expressible as a range without a trading
   calendar -- holidays make `as_of - 20 days` and "20 trading days" different
   windows -- and a strategy's lookback is a bar count (a 20-day SMA needs 20
   bars, not 20 calendar days). `average_daily_traded` in that same module
   already established the bar-count idiom for exactly this reason, and this
   module follows it rather than inventing a second convention.
2. **`load_candles(..., adjusted=True)` is unusable for a point-in-time
   read.** It fences its corporate-action factors at
   `ex_date <= clock.now()` -- the *wall* clock. Replaying 2024 under a
   system clock, it would apply every split and bonus up to today, which is
   lookahead of the most expensive kind: silently correct-looking prices. Its
   fence is right for a chart of current history and wrong here. So this
   module reads the factors itself and fences them at `as_of`.

**Prices are always adjusted; there is no `adjusted=False` option.** §5.7
says "adjusted prices", and a flag would be a code path a caller could get
wrong. The adjustment is M2e's `apply_price_factors`, reused rather than
reimplemented, because `corporate_actions.price_factor` is the **reciprocal**
of §3.4's ratio -- a `Bonus 1:1` stores `0.5` and a ₹10→₹2 split stores
`0.2`, so the price is *multiplied* by the stored column and the share count
*divided* by it. `trading/corporate_actions.py`'s module docstring settles
that convention at length; this file must never restate it in its own
arithmetic.

**The subtle half of point-in-time is the corporate actions, not the
candles.** On 2026-10-01 a split with an ex-date of 2026-10-15 had not
happened, so adjusting for it is lookahead wearing an accountant's hat: it
would restate the entire visible price history by a factor the market had not
yet applied, and every return computed from it would be wrong by exactly that
factor. The fence is `ex_date <= as_of`, matching `load_candles`'s own
`ex_date <= today`: an action going ex **on** `as_of` has happened by `as_of`,
because the market opened that morning already trading ex. (That is a
separate question from which *candles* the factor touches, which is
`apply_price_factors`' `ex_date > candle.trade_date` and stays there.)

**A consequence a caller must know about, because composing it naively
produces a wrong figure with no error: the adjustment basis moves with
`as_of`, so one historical close has more than one correct value.** With a
1:1 bonus going ex on 2026-09-25, the close of 2026-09-24 is `1279.3333`
read at `as_of = 2026-09-24` and `639.6667` read at `as_of = 2026-10-01`.
Both are right -- on the earlier date the bonus had not happened -- and the
two tests named in those numbers pin both halves.

So **a price *path* must be read from a single `PointInTimeData`, never
stitched together from one per date.** A backtester that builds its equity
curve out of the prices each rebalance's accessor returned puts a
discontinuity at every ex-date inside the window, and a returns engine reads
a discontinuity as a return: a 1:1 bonus becomes a 50% single-day loss, a
`Bonus 2:1` a 67% one, and the reported CAGR is wrong by the product of every
split and bonus in the range. Nothing in the figures says so. The division of
labour that avoids it: **the strategy's view is read per rebalance date; the
simulation's own price path is read once, at a single `as_of`** -- the end of
the backtest window, which the harness is entitled to know and the strategy
is not.

**Candles are deliberately not bounded by `listing_date`, even though Task 2
bounds the universe by it.** The two layers answer different questions. Task
2's bound is about *existence* -- a phantom name inflating an equal-weight
`1/N` denominator or a percentile rank with no price lookup happening at all.
This module's bound is about *prices*, and a candle row **is** the evidence
that the instrument traded that day. `listing_date` is the weaker signal of
the two: `ensure_from_bhavcopy` never writes it, which is why 26% of this
database's instruments have it NULL -- and those NULL rows are precisely the
bhavcopy-sourced ones that have candles. So a listing-date bound here would
be a guaranteed no-op for the instruments it would most need to govern, and
on the rest it could only ever *delete* real candles whenever the Upstox
master's `listing_date` disagreed with the bhavcopy record. Dropping observed
history to satisfy a 26%-NULL metadata column is a worse failure than the one
it would prevent, and it is not a lookahead failure at all: a candle dated
before its instrument's listing date is in the past, not the future.
"""

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.candles.queries import Candle, apply_price_factors
from paperbull.market_data.corporate_actions.service import CorporateActionsService
from paperbull.market_data.series.models import MarketSeriesPoint
from paperbull.market_data.series.repository import SeriesPoint
from paperbull.platform.clock import IST
from paperbull.research.universe import UniverseMember, universe_at


class _AsOfClock:
    """A `Clock` frozen at `as_of`'s closing bell, IST. Private, single-purpose.

    `CorporateActionsService.__init__` requires a `Clock`; `price_factors`,
    the only method this module calls, never reads it. Handing it a
    `SystemClock` would nonetheless put a wall-clock read inside a
    point-in-time accessor -- harmless today and a lookahead channel the
    moment that method starts consulting its clock, which is exactly how
    `load_candles`' `adjusted=True` path became unusable here. Pinning it to
    `as_of` instead means the sentence at the top of this module is total:
    every temporal input to every query below is `as_of`.

    15:30 IST is the NSE closing bell, the right instant for a read whose
    finest grain is a daily candle -- and it is 10:00 UTC on the *same*
    calendar date, so a consumer that forgets to convert to IST still cannot
    slip a day in either direction. Trading-day boundaries are judged in IST
    throughout this project; this is that convention, not an exception to it.
    """

    __slots__ = ("_at",)

    def __init__(self, as_of: date) -> None:
        self._at = datetime(as_of.year, as_of.month, as_of.day, 15, 30, tzinfo=IST)

    def now(self) -> datetime:
        return self._at


def _bars(lookback: int) -> int:
    """`lookback` as a validated bar count.

    A negative `LIMIT` is a database error from deep inside the driver, and a
    zero one is a silent empty list that a strategy reads as "no history" --
    both refused here, where the caller can still see what it asked for.
    """
    if lookback < 1:
        raise ValueError(f"lookback must be at least 1 bar, got {lookback}")
    return lookback


class PointInTimeData:
    """Every answer comes from data at or before `as_of`. See the module docstring.

    `__slots__` and the `as_of` getter-without-setter are load-bearing, not
    style: they are what makes the date immutable for the object's lifetime,
    so a caller cannot walk it forward between two queries and get two
    different worlds out of one accessor.
    """

    __slots__ = ("_as_of", "_session")

    def __init__(self, session: AsyncSession, as_of: date) -> None:
        self._session = session
        self._as_of = as_of

    @property
    def as_of(self) -> date:
        return self._as_of

    async def candles(self, instrument_id: int, lookback: int) -> list[Candle]:
        """The most recent `lookback` daily candles at or before `as_of`,
        chronological, corporate-action adjusted as of `as_of`.

        A short history yields a short list rather than padded or repeated
        bars: a newly listed instrument is reported honestly, the way
        `average_daily_traded` reports the days it actually found, and a
        strategy that needs a full window can check `len`.
        """
        rows = (
            await self._session.scalars(
                select(CandleDaily)
                .where(
                    CandleDaily.instrument_id == instrument_id,
                    CandleDaily.trade_date <= self._as_of,
                )
                .order_by(CandleDaily.trade_date.desc())
                .limit(_bars(lookback))
            )
        ).all()
        if not rows:
            return []
        candles = [
            Candle(
                row.trade_date, row.open, row.high, row.low, row.close, row.volume, row.delivery_pct
            )
            for row in reversed(rows)
        ]
        return apply_price_factors(candles, await self._price_factors(instrument_id))

    async def universe(self) -> list[UniverseMember]:
        """The survivorship-free tradeable universe on `as_of` (Task 2)."""
        return await universe_at(self._session, self._as_of)

    async def index_series(self, series_key: str, lookback: int) -> list[SeriesPoint]:
        """The most recent `lookback` points of `series_key` at or before `as_of`.

        This is the legitimate way to *read* an index: §5.7's benchmark
        entrant consumes `index:nifty_50` as a return series, never as a
        position. No corporate-action adjustment applies -- an index level is
        already a continuous series by construction.

        The key is not checked against a whitelist. `market_series` holds the
        tracked indices alongside `india_vix`, `pcr:nifty`, the FII/DII flows
        and the `global:` block, `series/keys.py` exposes no single canonical
        set of them, and a whitelist maintained here would silently refuse any
        series added there later. An unknown key is a series with no points.
        """
        rows = (
            await self._session.scalars(
                select(MarketSeriesPoint)
                .where(
                    MarketSeriesPoint.series_key == series_key,
                    MarketSeriesPoint.trade_date <= self._as_of,
                )
                .order_by(MarketSeriesPoint.trade_date.desc())
                .limit(_bars(lookback))
            )
        ).all()
        return [
            SeriesPoint(
                series_key=row.series_key,
                trade_date=row.trade_date,
                value=row.value,
                open=row.open,
                high=row.high,
                low=row.low,
            )
            for row in reversed(rows)
        ]

    async def _price_factors(self, instrument_id: int) -> list[tuple[date, Decimal]]:
        """Split and bonus factors that had gone ex by `as_of`, oldest first.

        The `ex_date <= self._as_of` fence is the point-in-time half of the
        adjustment and the one most likely to be dropped as redundant. It is
        not: `price_factors` returns every factor the table knows, including
        ones dated years after `as_of`, and `apply_price_factors` applies any
        factor whose ex-date is after the *candle's* date -- which every
        future factor trivially is. Without this fence, every backtest price
        would be restated by every corporate action that had not happened
        yet.
        """
        service = CorporateActionsService(self._session, _AsOfClock(self._as_of))
        return [
            (ex_date, factor)
            for ex_date, factor in await service.price_factors(instrument_id)
            if ex_date <= self._as_of
        ]
