"""Point-in-time data access: the accessor that cannot look ahead (§5.2, §5.7).

A lookahead bug found after three subsystems are built on top invalidates
every backtest figure above it, **and there is no way to tell from the figures
that it happened** -- a strategy that peeked produces a smooth, plausible
equity curve, not an error. So this module does not *filter* the future out;
it makes the future **inexpressible**.

**The whole guarantee, in one sentence: no method of this class takes an
upper bound.** Every query's far end is `self._as_of`, fixed at construction.

That is the precise form, and it is deliberately *not* the broader-sounding
"no method takes a date" -- which is both weaker than it reads (a bound can
arrive as a `str`, or be omitted entirely) and stronger than is useful (a
**lower** bound is harmless: it can only shrink a window whose far end is
already `as_of`, never extend it past `as_of`). `candles_since` takes a date
for exactly that reason and does not weaken anything; see `Since` below.

Concretely:

- `as_of` is set in `__init__` and exposed through a getter with no setter,
  so the supported name cannot be reassigned, and `__slots__` stops a
  look-alike attribute being attached beside it. **It is not tamper-proof and
  is not claimed to be:** `__slots__` prevents *new* attributes, not
  reassignment of a declared one, so `obj._as_of = ...` succeeds, exactly as
  `obj._session` is reachable. Both are private by convention only. The
  guarantee is that the *supported* path cannot express lookahead, so a leak
  needs a line a reviewer reads as obviously wrong -- not that a determined
  caller is prevented.
- **No accessor takes an upper bound**, in any spelling: not an `end`, not an
  `until`, not an optional override, and not an unbounded query either. Two
  tests hold this down and they catch different things.
  `test_no_accessor_can_be_handed_a_date` is a *signature* tripwire -- cheap,
  and blind to a bound that arrives as a `str` or is simply absent.
  `test_every_time_series_query_is_fenced_at_as_of` is the one that actually
  enforces it: it parses this module and requires every `select` of a model
  to carry `<model>.<date column> <= self._as_of` in the same function --
  **in either spelling** (`select(Model)` and `select(Model.column)` are the
  same read), and for **any** model, not only the two this module selects
  today. Both of those widenings are review finding F3: the matcher used to
  see only `select(Model)` on a hard-coded pair of models, so an unfenced
  single-column accessor -- the house idiom -- and an unfenced
  `select(CandleMinute)` were each invisible to the test documented right
  here as the enforcement.
- A `lookback` is a **count of bars**, not a date. An `int` cannot encode a
  future date, so the one parameter a strategy does control cannot move the
  window's far end.
- The clock is `as_of` too -- see `_AsOfClock`. There is no wall-clock read
  anywhere in this module, including in a default argument, and
  `test_the_corporate_actions_service_is_built_with_an_as_of_clock` pins the
  wiring rather than the class in isolation.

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
`as_of`, so one historical candle has more than one correct value.** With a
1:1 bonus going ex on 2026-09-25, the candle of 2026-09-24 reads
`close=1279.3333, volume=1000` at `as_of = 2026-09-24` and
`close=639.6667, volume=2000` at `as_of = 2026-10-01`. Both are right -- on
the earlier date the bonus had not happened -- and the two tests named in
those numbers pin both halves.

**This is the whole candle, not only the price.** `apply_price_factors`
multiplies OHLC by the factor and *divides* volume by it, so the two move in
opposite directions across the same ex-date. Turnover-, ADV- and
liquidity-ranked screens are therefore exposed to this exactly as returns
are, with the sign reversed, which is easy to miss when thinking of it as a
"price adjustment".

So **a candle *path* must be read from a single `PointInTimeData`, never
stitched together from one per date.** A backtester that builds its equity
curve out of what each rebalance's accessor returned puts a discontinuity at
every ex-date inside the window, and a returns engine reads a discontinuity
as a return: a 1:1 bonus becomes a 50% single-day loss, a `Bonus 2:1` a 67%
one, and the reported CAGR is wrong by the product of every split and bonus
in the range. A volume screen on the same stitched path sees the mirror
image -- an apparent doubling of liquidity on the ex-date. Nothing in the
figures says so. The division of labour that avoids it: **the strategy's view
is read per rebalance date; the simulation's own path is read once, at a
single `as_of`** -- the end of the backtest window, which the harness is
entitled to know and the strategy is not. `candles_since` exists so that the
correct read is also the easiest one to write.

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

**Listings and companies (S-D).** An `instrument_id` is a listing, not a
company: a face-value split usually gives the company a new ISIN, and so a new
`instruments` row whose history starts on the switch day. Read alone, the new
listing has no 12-month history for a year, and the old one stops dead. So
`candles` and `candles_since` read a **chain**: the bars of every predecessor
whose succession is effective by `as_of`, then the instrument's own, adjusted
by the factors of every member (`_price_factors`). A succession that takes
effect after `as_of` is invisible, the same fence as an `ex_date`: on the day
before a switch the old listing reads exactly as it did before this milestone,
and the new one reads empty. `research/chains.py` holds the chain logic. Its
fence sits outside this file, where the AST test below cannot read it, and is
covered behaviourally (`chain_at`'s docstring names the test).

**The market mood (M3e Task 2, R-C).** `mood()` reads `market_mood_daily`
for **exactly** `as_of`, scored, or answers `None`. It never falls back to an
earlier row: the nightly runner signals at 23:50 IST, after the 23:15 job has
scored the day, so "the row for `as_of`" is what a live signal reads, and a
fallback would let a backtest and a live night disagree about which day's
regime applied. It delegates, so the AST fence below cannot see it; its
cover is behavioural (`test_mood_never_falls_back_to_yesterday`).

**`rewind()` (M3e Task 2, T2-R1)** hands an entrant an accessor dated at an
*earlier* session, for `mom_regime`, whose holdings are the
`nifty200_mom30` selection of the half-year's first session. It takes a
`Since`, and the session it lands on is read through a query fenced at
`as_of`, so the new accessor's own `as_of` can never pass this one's.
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import NewType

from sqlalchemy import ColumnElement, and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.candles.queries import Candle, apply_price_factors
from paperbull.market_data.corporate_actions.service import CorporateActionsService
from paperbull.market_data.instruments.successions import (
    ActiveSuccession,
    ChainLink,
    active_successions,
    last_session,
)
from paperbull.market_data.series.models import MarketSeriesPoint
from paperbull.market_data.series.repository import SeriesPoint
from paperbull.platform.clock import IST
from paperbull.research.chains import chain_at, listing_at, member_on, stitch_windows
from paperbull.research.index_universe import index_universe_at
from paperbull.research.universe import UniverseMember, universe_at
from paperbull.sentiment.mood.repository import mood_on_or_before
from paperbull.sentiment.mood.score import Regime

Since = NewType("Since", date)
"""A **lower** bound on a window whose far end is already `as_of`.

The distinct type is the point. A bare `date` parameter on this class would
be indistinguishable, at a call site and in a diff, from the `end` or `until`
that must never exist -- and a convention of *naming* lower bounds `since`
would be a second string-matching rule anyone could satisfy by calling an
upper bound `since`. `NewType` puts the compiler behind the distinction
instead: `mypy --strict` rejects a plain `date` here, so every call site must
write `Since(start)` and say what it means. The signature tripwire allows
`Since` by identity and still rejects a bare `date`, a bare `datetime`, and
any *other* date-based `NewType` -- a hypothetical `Until = NewType("Until",
date)` is caught, not waved through.

Passing a `since` later than `as_of` is legal and yields `[]`. It cannot do
anything else: the upper bound is applied regardless, so the result is always
a subset of what the unbounded read at `as_of` would return.
"""


@dataclass(frozen=True)
class MoodReading:
    """One scored `market_mood_daily` row, as an entrant sees it (M3e R-C).

    `score` is the stored `NUMERIC(5,2)` (0-100) and `regime` the label M3b
    derived from that stored, rounded score (`sentiment.mood.score.regime_of`).
    A NULL-score row never becomes a reading: `mood()` answers `None`.
    """

    trade_date: date
    score: Decimal
    regime: Regime


class MoodUnavailable(LookupError):
    """There is no scored mood for the day an entrant needed one (M3e R-C).

    Raised by an entrant that needs the regime (`mom_regime`), never by
    `mood()` itself, which answers `None`. **There is no stub and no
    fallback**: a fabricated or borrowed regime would flow into a published
    figure (the M3b deferred note). A backtest stops; the live runner stops
    that one portfolio, retryably, until the 23:15/23:45 job has scored the
    day (R-I).
    """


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


def _stitched(chain: Sequence[ChainLink], instrument_id: int) -> ColumnElement[bool]:
    """The rows a stitched read of `instrument_id` takes: each listing in its window.

    `stitch_windows` says which listings and which dates. For an instrument in
    no chain this is `instrument_id == :id` and nothing else. **It carries no
    upper bound on purpose**: each caller states `<= self._as_of` in its own
    `select`, where `test_every_time_series_query_is_fenced_at_as_of` reads it.
    """
    windows = []
    for member, start, before in stitch_windows(chain, instrument_id):
        terms = [CandleDaily.instrument_id == member]
        if start is not None:
            terms.append(CandleDaily.trade_date >= start)
        if before is not None:
            terms.append(CandleDaily.trade_date < before)
        windows.append(and_(*terms))
    return or_(*windows)


class PointInTimeData:
    """Every answer comes from data at or before `as_of`. See the module docstring.

    The `as_of` getter-without-setter and `__slots__` are load-bearing, not
    style: together they stop the supported name being reassigned and stop a
    look-alike attribute being attached beside it, so a caller cannot walk the
    date forward between two queries and get two different worlds out of one
    accessor. Neither is a defence against `obj._as_of = ...`, which works --
    see the module docstring; private here means private by convention, the
    same as `_session`.

    `_successions` is a cache, not a third input: the active rows of
    `instrument_successions`, loaded on first use and reused by every chain
    read of this accessor (review finding 5). They are unfenced rows; every
    function they are handed to applies `as_of` itself. A backtest builds a
    fresh accessor per rebalance, so the table is read once per rebalance
    rather than once per candle read.

    `held` **is** a third input, and the only piece of caller state this class
    carries (M3e R-B): the instrument ids the entrant's own book holds after
    `as_of`'s fills. See the `held` property.
    """

    __slots__ = ("_as_of", "_held", "_session", "_successions")

    def __init__(
        self, session: AsyncSession, as_of: date, *, held: frozenset[int] | None = None
    ) -> None:
        self._session = session
        self._as_of = as_of
        self._held = held
        self._successions: list[ActiveSuccession] | None = None

    async def _links(self) -> list[ActiveSuccession]:
        """The active successions, read once per accessor. See the class docstring."""
        if self._successions is None:
            self._successions = await active_successions(self._session)
        return self._successions

    @property
    def as_of(self) -> date:
        return self._as_of

    @property
    def held(self) -> frozenset[int] | None:
        """The ids the entrant's own book holds after `as_of`'s fills, or `None`.

        **M3e R-B: `select` sees the book here, keeping §5.7's two-argument
        signature.** `clenow_momentum`'s regime gate must block *entries*
        without liquidating what is held, and before this it remembered its
        own last answer (`self._held`, M3c Ruling 31), which was what it had
        *asked for* rather than what had *filled* (Ruling 57). The caller
        knows the book; the entrant now reads it.

        - **`None` means "no book was given", never "nothing held".** An
          entrant that needs the book raises on `None`; one that does not
          (every other shipped entrant) ignores the attribute. A
          `frozenset()` default would let a caller that forgot the book be
          read as one holding nothing, and `clenow_momentum` with its gate
          shut would then sell everything.
        - **What the backtester passes**: the positions that *filled*, read
          after the day's fills and before the day's rebalance, each named
          by **the listing that trades on `as_of`** -- never the chain head
          as of the window's `end` that the simulation keys positions by,
          which before a switch is a listing that has not started trading
          (`backtest.py`, Ruling 7). So every id here is one the universe on
          `as_of` could have shown the entrant.
        - **What the live runner passes** (M3e Task 6): open holdings, which
          the engine migrates across a succession on its effective date.

        **Not a lookahead channel.** It reports the entrant's own past fills,
        all at or before `as_of`, and no price. The AST fence below cannot
        see it because it is not a query; the backtester's hand-off is pinned
        behaviourally (`test_select_sees_the_book_after_the_day_s_fills_not_
        what_it_asked_for` and `test_the_book_names_the_listing_trading_on_
        the_rebalance_day_never_a_later_one`, `test_backtest.py`).
        """
        return self._held

    async def candles(self, instrument_id: int, lookback: int) -> list[Candle]:
        """The most recent `lookback` daily candles at or before `as_of`,
        chronological, corporate-action adjusted as of `as_of`.

        A short history yields a short list rather than padded or repeated
        bars: a newly listed instrument is reported honestly, the way
        `average_daily_traded` reports the days it actually found, and a
        strategy that needs a full window can check `len`.

        **Across an ISIN change this is one company's history** (S-D): the
        bars of every predecessor effective by `as_of`, then the instrument's
        own, and `lookback` counts bars across all of them. See "Listings and
        companies" in the module docstring.
        """
        chain = await chain_at(
            self._session, instrument_id, self._as_of, successions=await self._links()
        )
        rows = (
            await self._session.scalars(
                select(CandleDaily)
                .where(
                    _stitched(chain, instrument_id),
                    CandleDaily.trade_date <= self._as_of,
                )
                .order_by(CandleDaily.trade_date.desc())
                .limit(_bars(lookback))
            )
        ).all()
        return await self._adjusted(chain, reversed(rows))

    async def candles_since(self, instrument_id: int, since: Since) -> list[Candle]:
        """Every daily candle from `since` to `as_of` inclusive, chronological,
        corporate-action adjusted as of `as_of`.

        **This is the read a backtester's own simulation should use**, and the
        reason it exists is in the module docstring: a candle path assembled
        from one accessor per rebalance date carries a discontinuity at every
        ex-date in the window, which a returns engine scores as a return. One
        accessor, one call, one adjustment basis, no discontinuity.

        `since` is a **lower** bound and cannot extend the window past
        `as_of` -- the upper bound below is applied whatever `since` says, so
        the result is always a subset of the unbounded read at `as_of`, and a
        `since` after `as_of` simply yields `[]`. The `Since` type is what
        keeps that visible at the call site; see its docstring.

        Unlike `candles`, there is no `lookback`: the window is stated by its
        start, because the caller that needs this knows a date range and not a
        bar count. That is also why it does not supersede `candles` -- a
        strategy's 20-day SMA needs 20 *bars*, which a date range cannot name
        without a trading calendar.

        Stitched across an ISIN change exactly as `candles` is.
        """
        chain = await chain_at(
            self._session, instrument_id, self._as_of, successions=await self._links()
        )
        rows = (
            await self._session.scalars(
                select(CandleDaily)
                .where(
                    _stitched(chain, instrument_id),
                    CandleDaily.trade_date >= since,
                    CandleDaily.trade_date <= self._as_of,
                )
                .order_by(CandleDaily.trade_date)
            )
        ).all()
        return await self._adjusted(chain, rows)

    async def _adjusted(
        self, chain: Sequence[ChainLink], rows: Iterable[CandleDaily]
    ) -> list[Candle]:
        """Chronological `CandleDaily` rows as adjusted `Candle`s.

        Shared by both candle reads so there is one adjustment path, not two
        that could drift: whichever way the window was chosen, the factors and
        the fence that selects them are identical.
        """
        candles = [
            Candle(
                row.trade_date, row.open, row.high, row.low, row.close, row.volume, row.delivery_pct
            )
            for row in rows
        ]
        if not candles:
            return []
        return apply_price_factors(candles, await self._price_factors(chain))

    async def mood(self) -> MoodReading | None:
        """The market mood scored for **exactly** `as_of`, or `None` (M3e R-C).

        `None` when no `market_mood_daily` row exists for `as_of`, and when
        the row exists with a NULL score (`warming_up`, `all_unweighted`).
        **Never an earlier row.** `mood_on_or_before`, which this delegates
        to, is the Dashboard's read: it shows the last row that exists. Here
        that would be wrong, for a reason of timing:

        - the mood for day t is scored at 23:15 IST on t (retry 23:45), from
          t's close;
        - a rebalance's signal is t's close: the backtester signals on t and
          fills at t+1's open, and the live runner (R-I) signals at 23:50 on
          t, after the mood job;
        - so the regime a signal on t should read is t's row. A fallback
          would read t-1's row whenever t's was late, and a live night would
          then disagree with the backtest of the same night, silently.

        It issues no `select` of its own, so the AST fence cannot see it. Its
        cover is behavioural: `test_mood_is_the_row_for_exactly_as_of_and_
        later_rows_change_nothing` and `test_mood_never_falls_back_to_
        yesterday`.
        """
        row = await mood_on_or_before(self._session, self._as_of)
        if row is None or row.trade_date != self._as_of or row.score is None:
            return None
        if row.regime is None:  # the schema ties the two; refused rather than guessed
            raise ValueError(f"market_mood_daily {row.trade_date} has a score and no regime")
        return MoodReading(trade_date=row.trade_date, score=row.score, regime=Regime(row.regime))

    async def rewind(self, since: Since) -> "PointInTimeData | None":
        """An accessor dated at the first market session in `[since, as_of]`,
        or `None` if there is none (M3e Task 2, T2-R1).

        A market session is a date with a daily candle, the same calendar the
        backtester walks (`backtest._trading_days`), so a `since` on a
        weekend or a holiday moves forward to the next session. The session
        is read through the fenced query below, so the new accessor's `as_of`
        is never after this one's: a rewind cannot look ahead, it can only
        look back.

        **The rewound accessor carries no book (`held is None`).** `held` is
        what the entrant holds after `as_of`'s fills, which the earlier date
        has not seen. An entrant that needs a book at the earlier date cannot
        be served by this and raises, as `clenow_momentum` does on `None`.
        """
        session_day = await self._session.scalar(
            select(CandleDaily.trade_date)
            .where(CandleDaily.trade_date >= since, CandleDaily.trade_date <= self._as_of)
            .order_by(CandleDaily.trade_date)
            .limit(1)
        )
        if session_day is None:
            return None
        return PointInTimeData(self._session, session_day)

    async def universe(self) -> list[UniverseMember]:
        """The survivorship-free tradeable universe on `as_of` (Task 2)."""
        return await universe_at(self._session, self._as_of, successions=await self._links())

    async def index_universe(
        self, *, size: int, lookback_days: int = 20, min_sessions: int = 15
    ) -> list[UniverseMember]:
        """The `size` most-traded members of the universe on `as_of` (M3c
        Task 1's `index_universe_at`), ranked by mean turnover over the
        market's last `lookback_days` sessions, excluding any instrument with
        fewer than `min_sessions` candles in that window.

        Added for M3c's momentum replicas (`entrants/momentum.py` and, by the
        same dependency shape, `lowvol50` and `clenow_momentum`), which need
        the turnover-ranked top N rather than `universe()`'s full, unranked
        membership and had no accessor for it until this one -- the same gap
        `universe()` itself closes for the plain `universe_at`, one line
        above. Like `universe()`, this issues no `select` of its own: the
        AST fence below does not cover it, because the delegation hands
        `self._session`/`self._as_of` straight to `index_universe_at`,
        whose own queries live in `research/index_universe.py` (and
        `research/universe.py` beneath it) -- files this module's AST walk
        never parses. The hand-off's point-in-time-ness is therefore proven
        the same way `universe()`'s is: by a behavioural test
        (`test_the_index_universe_is_the_one_at_as_of`), not a structural
        one.
        """
        return await index_universe_at(
            self._session,
            self._as_of,
            size=size,
            lookback_days=lookback_days,
            min_sessions=min_sessions,
            successions=await self._links(),
        )

    async def current_listing(self, instrument_id: int) -> int:
        """The listing that trades on `as_of` as the company `instrument_id`
        is a listing of (M3e Task 2, T2-R9).

        `instrument_id` itself, unless a succession effective on or before
        `as_of` continues it, in which case the successor (followed to the
        last member effective by `as_of`). A succession effective after
        `as_of` is not followed: the chain is `chain_at`'s, fenced at
        `as_of`, so the answer is always a listing already trading on
        `as_of`, never one the company will move to.

        For an entrant that holds an id chosen on an earlier date:
        `mom_regime` keeps the half-year's first-session selection all
        half-year, and a basket company can change ISIN in between. Without
        this the entrant would name a listing that no longer trades, which
        the live runner (Task 6) would decline while selling the holding the
        engine migrated to the successor.

        It issues no `select` of its own, so the AST fence cannot see it. Its
        cover is behavioural: `test_the_current_listing_follows_successions_
        effective_by_as_of_and_no_later`.
        """
        chain = await chain_at(
            self._session, instrument_id, self._as_of, successions=await self._links()
        )
        return member_on(chain, self._as_of)

    async def listing(self, isin: str) -> int | None:
        """The instrument that trades, on `as_of`, as the company `isin` names today.

        For an entrant that names what it trades by a fixed ISIN
        (`dual_momentum`'s ETFs): before an ISIN change, the old listing;
        after it, the new one. `None` when no instrument carries `isin`. A
        caller still checks the answer against `universe()`, as before.

        Like `universe()`, this issues no `select` of its own, so the AST fence
        cannot see it. It delegates to `chains.listing_at`, whose docstring
        says why reading a later succession to resolve a name is identity and
        not lookahead. The behavioural cover is
        `test_the_listing_is_the_one_trading_at_as_of`.
        """
        return await listing_at(self._session, isin, self._as_of, successions=await self._links())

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

    async def _not_filed_twice(
        self,
        chain: Sequence[ChainLink],
        link: ChainLink,
        actions: dict[int, list[tuple[date, str, Decimal]]],
    ) -> list[tuple[date, str, Decimal]]:
        """`link`'s own actions, less copies of one its predecessor carries in the switch window.

        **Fix wave W-R4, the engine's `_not_filed_twice` read the same way.**
        One split can be filed under both ISINs of a switch. Inside the window
        `(last session of the predecessor, link.effective_date]` one action
        counts per (kind, factor, ex-date): a successor row whose key the
        predecessor carries there is dropped, and so is a second successor
        row of one key. Outside the window both rows stay, as the engine
        applies both (T4-R20). The predecessor's last session is at most
        `effective_date`, which `chain_at` has fenced at `as_of`.
        """
        own = actions[link.instrument_id]
        position = next(i for i, member in enumerate(chain) if member is link)
        if position == 0 or link.effective_date is None:
            return own
        predecessor = chain[position - 1].instrument_id
        last = await last_session(self._session, predecessor)

        def in_window(ex_date: date) -> bool:
            assert link.effective_date is not None
            return (last is None or ex_date > last) and ex_date <= link.effective_date

        seen = {(k, f, d) for d, k, f in actions[predecessor] if in_window(d)}
        kept: list[tuple[date, str, Decimal]] = []
        for ex_date, kind, factor in own:
            if in_window(ex_date):
                if (kind, factor, ex_date) in seen:
                    continue
                seen.add((kind, factor, ex_date))
            kept.append((ex_date, kind, factor))
        return kept

    async def _price_factors(self, chain: Sequence[ChainLink]) -> list[tuple[date, Decimal]]:
        """Split, bonus and succession factors in force by `as_of`, oldest first.

        The `ex_date <= self._as_of` fence is the point-in-time half of the
        adjustment and the one most likely to be dropped as redundant. It is
        not: `price_factors` returns every factor the table knows, including
        ones dated years after `as_of`, and `apply_price_factors` applies any
        factor whose ex-date is after the *candle's* date -- which every
        future factor trivially is. Without this fence, every backtest price
        would be restated by every corporate action that had not happened
        yet.

        **Every member of the chain contributes, not only the instrument
        asked about.** A split at an ISIN change is filed under either
        listing (MCX's is linked to the old one, a later dividend to the new
        one), and it scales the whole history before its ex-date wherever it
        is filed. Filed under **both**, it scales it once
        (`_not_filed_twice`, fix wave W-R4). A reviewed succession factor (S-B) is a split dated the
        switch: `price_factor` at `effective_date`. It is non-NULL only when
        no linked action covers the switch (Task 1's RULING 1), so the two
        never scale one switch twice. A succession factor carries its own
        `effective_date <= self._as_of` fence here, the same fence as an
        ex-date, although `chain_at` already admits only links effective by
        `as_of`: the fence is local to this file, like the `ex_date` one, and
        does not rest on a function the AST test cannot read
        (`test_a_succession_factor_is_fenced_in_pit_itself`).
        """
        service = CorporateActionsService(self._session, _AsOfClock(self._as_of))
        actions = {
            link.instrument_id: [
                (ex_date, kind, factor)
                for ex_date, kind, factor in await service.price_factor_actions(link.instrument_id)
                if ex_date <= self._as_of
            ]
            for link in chain
        }
        factors = [
            (ex_date, factor)
            for link in chain
            for ex_date, _, factor in await self._not_filed_twice(chain, link, actions)
        ]
        factors.extend(
            (link.effective_date, link.price_factor)
            for link in chain
            if link.effective_date is not None
            and link.effective_date <= self._as_of
            and link.price_factor is not None
        )
        return sorted(factors)
