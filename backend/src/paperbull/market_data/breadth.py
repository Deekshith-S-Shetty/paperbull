"""Market breadth: advance/decline, DMA breadth and new-highs-minus-lows (Ruling R-H).

**Why this module exists, and why it is not three lines of `close > prev_close`.**
Pre-flight 4 measured that `candles_daily.prev_close` is the *raw* previous
close on 264 of 268 split/bonus ex-dates -- NSE never adjusts it. A naive
advance/decline count built on it would score **every split and bonus as a
decline**, and a naive new-low count would score it as a new low too. This
module never reads `prev_close` at all: every comparison -- advance/decline,
above/below a moving average, new high/low -- compares the instrument's own
**point-in-time-normalised** close (`_price()` below) against another close
from the same normalisation, never the stored column.

**The normalisation, and why it needs no "as of today" argument.** For
instrument `i` and date `d`, `y_d = close_d / C(d)`, where `C(d)` is the
product of every linked split/bonus `price_factor` with `ex_date <= d`. `C`
is non-decreasing in no particular direction (a factor can be `<1` or `>1`),
but it is *fixed by `d` alone* -- it reads no action dated after `d`, so it
is point-in-time by construction, not by a fence checked at query time (the
way `research/pit.py`'s `as_of` fence is). Crucially, **every comparison
breadth makes is between two or more `y` values for the same instrument**
(a close against its own moving average, a close against its own prior
close, a close against its own trailing extremes) -- never between two
different instruments' `y`s, and never against an absolute price level. So
the "frame-`t`" rescaling R-H describes algebraically (`y_d * C(t)`, with
`C(t)` common to every close in a window ending at `t`) cancels out of every
comparison this module makes and is never computed: `y_a > y_b` iff
`y_a * C(t) > y_b * C(t)` for any fixed positive `C(t)`, since every
`price_factor` is positive. **This is why `apply_price_factors`
(`candles/queries.py`) and `research/pit.py`'s `_price_factors` are not
reused here**, beyond the second reason R-H already gives (the former
quantizes to 4dp and depends on the wall-clock date it runs on; the latter
is one query *per instrument*, `CorporateActionsService.price_factors`,
which this module's one-bulk-query design (`_load_actions`) replaces for
every instrument in a single round trip rather than one per name).

**Missing days need no special-casing.** Two backfill days (2020-07-13,
2022-08-08) have no candle for any instrument at all. Every comparison this
module makes is against *the previous stored candle row for that instrument*
-- never against "yesterday" as a calendar date -- so a missing day simply
produces no row in `candles_daily` for anyone, the instrument's rolling state
skips over it exactly as it would skip a weekend, and the day after it
compares correctly against the last real candle before the gap, not a
fabricated zero. The missing day itself is simply absent from the output: no
`BreadthDay` is ever `None`-padded or zero-filled for a date nothing was
observed on. `compute_breadth`'s caller sees an *absent* date exactly as
`BreadthDay.points()` represents a zero-denominator fraction -- omitted, not
zero.

**The universe is current-state, not point-in-time** (R-H). `Instrument`
carries no history table for `series`/`isin`/`asset_class`, and
`candles_daily` carries no series column to join against -- so unlike
`research/universe.py`'s deliberately-historical membership, this filter is
necessarily today's `instruments` row applied to every date that instrument
has a candle. R-H accepts the cost (an SME graduate counts as main-board for
its SME years) because the alternative -- restricting to `series == "EQ"`
today -- would retroactively delete 746 instruments' entire history from
breadth, concentrated in the names that deteriorated most.

**Query shape.** One streamed, set-based pass, ordered by
`(instrument_id, trade_date)`: a lookback CTE supplies each instrument's last
`_LOOKBACK` candles strictly before `start` (ranked by `row_number()`, so the
database does the trimming, not Python), unioned with every candle in
`[start, end]`, then globally resorted so each instrument's rows arrive in
chronological order. Nothing beyond `_LOOKBACK` rows per instrument before
`start` is ever materialised, and the full `(instrument x date)` panel never
exists as a single Python object -- only the O(1)-amortised per-instrument
rolling state (two running sums, one sliding-extrema tracker, a cumulative
corporate-action factor) and a per-date accumulator dict sized by the number
of trading days in `[start, end]`, not by rows.
"""

from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import Select, func, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.corporate_actions.models import CorporateAction
from paperbull.market_data.corporate_actions.parser import ActionKind
from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.nse.parsers import SME_SERIES
from paperbull.market_data.series.keys import (
    BREADTH_ABOVE_50,
    BREADTH_ABOVE_200,
    BREADTH_ADV_FRAC,
    BREADTH_NH_NL,
)
from paperbull.market_data.series.repository import SeriesPoint, upsert_points
from paperbull.market_data.sessions import AssetClass
from paperbull.platform.clock import Clock

#: The widest window any breadth metric needs (the 252-candle new-high/new-low
#: eligibility floor: 251 prior candles plus the current one). The lookback
#: CTE fetches this many candles strictly before `start` per instrument, which
#: covers the 50- and 200-DMA windows too since both are narrower.
_LOOKBACK = 252
_NH_NL_PRIOR = _LOOKBACK - 1
_FRACTION = Decimal("0.000001")


@dataclass(frozen=True)
class BreadthDay:
    """One date's breadth counters over the R-H universe. All ints.

    `eligible_50`, `eligible_200` and `eligible_252` are each the count of
    universe instruments that *could* be judged by that metric on this date
    (enough trailing candles), which is why `points()` omits a fraction
    rather than reporting a zero when a floor's eligible count is itself
    zero -- early in the universe's history, before any instrument has 50
    candles, that is every date, and "0 of 0 above their 50-DMA" is not the
    same claim as "0% of the universe is above its 50-DMA".
    """

    trade_date: date
    advances: int
    declines: int
    above_50: int
    eligible_50: int
    above_200: int
    eligible_200: int
    new_highs: int
    new_lows: int
    eligible_252: int

    def points(self) -> list[SeriesPoint]:
        out: list[SeriesPoint] = []
        ad_total = self.advances + self.declines
        if ad_total > 0:
            out.append(
                SeriesPoint(BREADTH_ADV_FRAC, self.trade_date, _fraction(self.advances, ad_total))
            )
        if self.eligible_50 > 0:
            out.append(
                SeriesPoint(
                    BREADTH_ABOVE_50, self.trade_date, _fraction(self.above_50, self.eligible_50)
                )
            )
        if self.eligible_200 > 0:
            out.append(
                SeriesPoint(
                    BREADTH_ABOVE_200, self.trade_date, _fraction(self.above_200, self.eligible_200)
                )
            )
        if self.eligible_252 > 0:
            out.append(
                SeriesPoint(
                    BREADTH_NH_NL,
                    self.trade_date,
                    _fraction(self.new_highs - self.new_lows, self.eligible_252),
                )
            )
        return out


def _fraction(numerator: int, denominator: int) -> Decimal:
    return (Decimal(numerator) / Decimal(denominator)).quantize(_FRACTION, rounding=ROUND_HALF_UP)


@dataclass
class _DayCounters:
    advances: int = 0
    declines: int = 0
    above_50: int = 0
    eligible_50: int = 0
    above_200: int = 0
    eligible_200: int = 0
    new_highs: int = 0
    new_lows: int = 0
    eligible_252: int = 0


class _RollingMean:
    """A running mean over the last `size` pushed values, including the one

    just pushed. `push` returns `None` until `size` values have been seen,
    matching "eligible only with >= N candles" -- never silently averaging
    over fewer than requested, and never raising on a short history either.
    The running sum (not a fresh `sum()` per call) is what keeps a
    `_LOOKBACK`-deep backfill at O(1) per candle instead of O(window).
    """

    __slots__ = ("_size", "_total", "_window")

    def __init__(self, size: int) -> None:
        self._size = size
        self._window: deque[Decimal] = deque()
        self._total = Decimal(0)

    def push(self, value: Decimal) -> Decimal | None:
        self._window.append(value)
        self._total += value
        if len(self._window) > self._size:
            self._total -= self._window.popleft()
        if len(self._window) < self._size:
            return None
        return self._total / self._size


class _SlidingExtrema:
    """Max and min over the last `size` pushed values, queryable *before* the

    current value is pushed -- which is exactly "the prior `size` candles,
    excluding today" that new-high/new-low needs. Each of `current_max`/
    `current_min` is O(1); `push` is O(1) amortised, via the classic
    monotonic-deque sliding-window-extrema construction (store `(position,
    value)`, drop dominated entries from the back, drop expired entries from
    the front). A naive `max()`/`min()` over a 251-element window, called for
    every one of ~5M candles, is the thing this class exists to avoid.
    """

    __slots__ = ("_count", "_max_dq", "_min_dq", "_size")

    def __init__(self, size: int) -> None:
        self._size = size
        self._count = 0
        self._max_dq: deque[tuple[int, Decimal]] = deque()
        self._min_dq: deque[tuple[int, Decimal]] = deque()

    def is_full(self) -> bool:
        return self._count >= self._size

    def current_max(self) -> Decimal:
        return self._max_dq[0][1]

    def current_min(self) -> Decimal:
        return self._min_dq[0][1]

    def push(self, value: Decimal) -> None:
        idx = self._count
        while self._max_dq and self._max_dq[-1][1] <= value:
            self._max_dq.pop()
        self._max_dq.append((idx, value))
        while self._min_dq and self._min_dq[-1][1] >= value:
            self._min_dq.pop()
        self._min_dq.append((idx, value))
        self._count += 1
        boundary = self._count - self._size
        while self._max_dq and self._max_dq[0][0] < boundary:
            self._max_dq.popleft()
        while self._min_dq and self._min_dq[0][0] < boundary:
            self._min_dq.popleft()


@dataclass
class _InstrumentState:
    """Per-instrument rolling state, carried across the whole streamed pass

    (including the pre-`start` lookback), so a single-day `compute_breadth`
    call and the same day inside a ten-year call build identical state up to
    that point.
    """

    actions: Sequence[tuple[date, Decimal]]
    action_idx: int = 0
    factor: Decimal = Decimal(1)
    prev_y: Decimal | None = None
    mean50: _RollingMean = field(default_factory=lambda: _RollingMean(50))
    mean200: _RollingMean = field(default_factory=lambda: _RollingMean(200))
    extrema: _SlidingExtrema = field(default_factory=lambda: _SlidingExtrema(_NH_NL_PRIOR))

    def price(self, close: Decimal, trade_date: date) -> Decimal:
        actions, idx = self.actions, self.action_idx
        while idx < len(actions) and actions[idx][0] <= trade_date:
            self.factor *= actions[idx][1]
            idx += 1
        self.action_idx = idx
        return close / self.factor


async def _load_actions(session: AsyncSession) -> dict[int, list[tuple[date, Decimal]]]:
    """Every linked split/bonus factor, for every instrument, in one query.

    Not `CorporateActionsService.price_factors` per instrument (the
    Interfaces line this task's plan names explicitly): that is one round
    trip per name, and breadth's universe is thousands of them. Split/bonus
    actions across the whole market are a few hundred rows, so one bulk
    query costs nothing a per-instrument loop would save and avoids
    thousands of round trips.
    """
    rows = await session.execute(
        select(CorporateAction.instrument_id, CorporateAction.ex_date, CorporateAction.price_factor)
        .where(
            CorporateAction.instrument_id.is_not(None),
            CorporateAction.kind.in_([ActionKind.SPLIT.value, ActionKind.BONUS.value]),
            CorporateAction.price_factor.is_not(None),
        )
        .order_by(CorporateAction.instrument_id, CorporateAction.ex_date)
    )
    by_instrument: dict[int, list[tuple[date, Decimal]]] = {}
    for instrument_id, ex_date, price_factor in rows:
        by_instrument.setdefault(instrument_id, []).append((ex_date, price_factor))
    return by_instrument


_CANDLE_FILTER = (
    Instrument.asset_class == AssetClass.NSE_EQUITY,
    Instrument.isin.like("INE%"),
    Instrument.series.not_in(SME_SERIES),
)


def _candle_stream_statement(start: date, end: date) -> "Select[tuple[int, date, Decimal]]":
    """The lookback-plus-window union, globally ordered by `(instrument_id,

    trade_date)`. Kept as a plain function (not inlined into
    `compute_breadth`) so its shape -- a ranked CTE for the pre-`start`
    lookback, unioned with the `[start, end]` range, both under the same
    universe filter -- is visible on its own and testable independently of
    the Python accumulation loop around it.
    """
    ranked = (
        select(
            CandleDaily.instrument_id.label("instrument_id"),
            CandleDaily.trade_date.label("trade_date"),
            CandleDaily.close.label("close"),
            func.row_number()
            .over(partition_by=CandleDaily.instrument_id, order_by=CandleDaily.trade_date.desc())
            .label("rn"),
        )
        .join(Instrument, Instrument.id == CandleDaily.instrument_id)
        .where(*_CANDLE_FILTER, CandleDaily.trade_date < start)
        .cte("breadth_lookback")
    )
    lookback = select(ranked.c.instrument_id, ranked.c.trade_date, ranked.c.close).where(
        ranked.c.rn <= _LOOKBACK
    )
    window = (
        select(CandleDaily.instrument_id, CandleDaily.trade_date, CandleDaily.close)
        .join(Instrument, Instrument.id == CandleDaily.instrument_id)
        .where(*_CANDLE_FILTER, CandleDaily.trade_date >= start, CandleDaily.trade_date <= end)
    )
    combined = union_all(lookback, window).subquery("breadth_rows")
    return select(combined.c.instrument_id, combined.c.trade_date, combined.c.close).order_by(
        combined.c.instrument_id, combined.c.trade_date
    )


async def compute_breadth(session: AsyncSession, start: date, end: date) -> list[BreadthDay]:
    """Breadth over `[start, end]`, inclusive, streamed in one pass.

    `compute_breadth(t, t)` builds exactly the same per-instrument rolling
    state up to `t` as a call spanning years that happens to pass through
    `t` -- both read the same lookback shape from the same table -- so the
    nightly job and a history recompute never disagree about a date they
    both touch. A date with no candle for any universe instrument (a holiday,
    or one of the two missing backfill days) produces no `BreadthDay` at
    all: the caller sees an absent date, never a zero-filled one.
    """
    actions = await _load_actions(session)
    counters: dict[date, _DayCounters] = {}
    states: dict[int, _InstrumentState] = {}

    stream = await session.stream(_candle_stream_statement(start, end))
    async for instrument_id, trade_date, close in stream:
        state = states.get(instrument_id)
        if state is None:
            state = _InstrumentState(actions=actions.get(instrument_id, ()))
            states[instrument_id] = state

        y = state.price(close, trade_date)
        in_range = start <= trade_date <= end
        day = None
        if in_range:
            day = counters.setdefault(trade_date, _DayCounters())

        if state.extrema.is_full() and in_range:
            assert day is not None
            day.eligible_252 += 1
            if y > state.extrema.current_max():
                day.new_highs += 1
            elif y < state.extrema.current_min():
                day.new_lows += 1

        if state.prev_y is not None and in_range:
            assert day is not None
            if y > state.prev_y:
                day.advances += 1
            elif y < state.prev_y:
                day.declines += 1

        mean50 = state.mean50.push(y)
        if in_range and mean50 is not None:
            assert day is not None
            day.eligible_50 += 1
            if y > mean50:
                day.above_50 += 1

        mean200 = state.mean200.push(y)
        if in_range and mean200 is not None:
            assert day is not None
            day.eligible_200 += 1
            if y > mean200:
                day.above_200 += 1

        state.extrema.push(y)
        state.prev_y = y

    return [
        BreadthDay(
            trade_date=d,
            advances=c.advances,
            declines=c.declines,
            above_50=c.above_50,
            eligible_50=c.eligible_50,
            above_200=c.above_200,
            eligible_200=c.eligible_200,
            new_highs=c.new_highs,
            new_lows=c.new_lows,
            eligible_252=c.eligible_252,
        )
        for d, c in sorted(counters.items())
    ]


async def store_breadth(session: AsyncSession, days: Sequence[BreadthDay], *, clock: Clock) -> int:
    """Store every `BreadthDay`'s fractions in `market_series`, `source="computed"`.

    A recompute is authoritative (R-J): `upsert_points`, not an insert-only
    guard, because a corrected breadth run must be able to replace a stale
    figure.
    """
    points: list[SeriesPoint] = []
    for day in days:
        points.extend(day.points())
    return await upsert_points(session, points, source="computed", clock=clock)
