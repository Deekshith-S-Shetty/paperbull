"""The Nifty 50 benchmark, indexed against a portfolio's own curve (spec §4.5, §8).

`GET /portfolios/{id}/snapshots` draws two series on the same chart: the
portfolio's own equity curve, in rupees, and the Nifty 50 beside it. The two
live on utterly different scales -- a four-figure index level against a
six-figure portfolio value -- so what the chart actually needs from the
index is not its level but its *shape*: each day's value as a fraction of
the value on one agreed base date, scaled so both series read 100 there.
That arithmetic is money-shaped and it gets sent to the client, so it is
computed here, in `Decimal` with explicit `ROUND_HALF_UP`, never left for
TypeScript to do (Global Constraints forbid money arithmetic -- including
benchmark normalisation -- on that side).

**One base date, shared.** `index_on_shared_base` is the only thing in this
module that decides what 100 means, and it decides it once for both series:
the earliest date for which the portfolio and the index *both* have a
figure. Until the M2d fix wave each series indexed to its own first point,
which on the default path -- a fresh portfolio against a backfilled index --
put the two lines on one axis with different meanings for 100. Measured on
that code: over the shared window Nifty was +1.0% and the portfolio flat,
and the response sent portfolio `100.0000 -> 100.0000` against benchmark
`120.0000 -> 121.2000` on those same dates. A twenty-point gap drawn for a
one-point truth, on a chart that looks authoritative. Task 7's
"no alignment" ruling, which that choice claimed symmetry with, is about
**omitting days with no data** and says nothing about base points.

**Nothing is trimmed to the shared window.** The index's history before the
portfolio's first snapshot is real, and a reader comparing their three
weeks against the market wants to see where the market was before they
started. Indexing to a base date inside a series is ordinary rebasing: a
point before the base simply reads below or above 100, which is exactly
what happened. Trimming would throw that away, and -- when the *index* is
the series that starts late -- would throw away the user's own earlier
equity curve to satisfy the benchmark, which is the wrong way round.

A day with no stored index level is omitted outright, never a zero and
never the previous day's level carried forward and presented as that day's
-- see `benchmark_series`.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.indices import NIFTY50_SYMBOL
from paperbull.market_data.instruments.models import Instrument

# candles_daily.close is NUMERIC(14, 4); the indexed figure gets the same
# scale rather than inventing its own, since both are sent to the client as
# plain decimal strings.
_LEVEL = Decimal("0.0001")


@dataclass(frozen=True)
class BenchmarkLevel:
    """One day's stored index level, before anything has indexed it.

    `benchmark_series` returns these rather than finished `BenchmarkPoint`s
    because the indexed figure is a property of the *pair* of series, not of
    the index alone: it depends on a base date the portfolio has a say in.
    A function that could index the benchmark by itself is precisely how the
    two series came to disagree about what 100 meant.
    """

    date: date
    close: Decimal


@dataclass(frozen=True)
class BenchmarkPoint:
    date: date
    close: Decimal
    indexed: Decimal


@dataclass(frozen=True)
class IndexedChart:
    """Both series of one chart, on one base.

    `base_date` is the date both series read exactly 100 -- the thing the
    client needs in order to label the axis honestly rather than imply that
    100 is a universal figure. `None` only when there are no snapshots at
    all, in which case there is nothing to index and nothing to label.

    `portfolio` is parallel to the portfolio rows the caller passed in, in
    the same order. `benchmark` is empty whenever no honest comparison can
    be drawn (see `index_on_shared_base`).
    """

    base_date: date | None
    portfolio: list[Decimal | None]
    benchmark: list[BenchmarkPoint]


def _indexed(value: Decimal, base: Decimal) -> Decimal:
    """`value` as a fraction of `base`, scaled to read 100 at the base.

    The one formula both series on the chart share -- factored out rather
    than written twice so the two curves can never round a tie two
    different ways. `_on_base` below owns deciding whether `base` is safe to
    divide by; this only does the arithmetic once that is settled.
    """
    return (value / base * 100).quantize(_LEVEL, rounding=ROUND_HALF_UP)


def _on_base(values: Sequence[Decimal], base: Decimal) -> list[Decimal] | None:
    """Every value indexed to `base`, or `None` for the whole series.

    The one zero guard, for the same reason `_indexed` is the one formula:
    until the M2d fix wave the portfolio path guarded a zero base and the
    benchmark path did not, so a stored index close of zero -- which the
    index's own ingestion would happily write, before that wave taught it
    §3.5 validation -- divided straight into an `InvalidOperation` and a
    500 on the snapshots route.

    A base of zero makes *every* ratio in the series undefined, not just
    the first: 0/0 is not 1 either. So the answer is the whole series or
    none of it, and `None` says that rather than a 0.0000 that would read
    as a real collapse. What an unusable base *means* is the caller's to
    decide, because it differs by series: an absent figure for the
    portfolio, no comparison at all for the benchmark.
    """
    if base == 0:
        return None
    return [_indexed(value, base) for value in values]


def index_on_shared_base(
    *,
    portfolio: Sequence[tuple[date, Decimal]],
    benchmark: Sequence[BenchmarkLevel],
) -> IndexedChart:
    """Index both series to the earliest date they both have a figure for.

    `portfolio` is `(date, total_value)` in date order -- whatever window
    the caller already has in hand; the snapshot route passes its `[from,
    to]` window's rows. `benchmark` is `benchmark_series`'s own output for
    the same window.

    The base is the earliest date present in both. Both series are then
    expressed relative to their own value on *that* date, so 100 means the
    same instant on both lines -- which is the only way a shared axis says
    anything. Neither series is trimmed (see the module docstring).

    **When no shared base exists** -- a brand-new portfolio whose only
    snapshot predates the first ingested index level, or an index whose
    levels all predate the portfolio, or a portfolio with no snapshots at
    all -- there is no comparison to draw, and the benchmark comes back
    **empty**. One line with a stated base is honest; two lines whose 100s
    mean different days is the defect this function exists to remove, and
    drawing a comparison out of nothing is worse than drawing none. The
    portfolio keeps its curve either way, indexed to its own first point,
    because it is the subject of this chart and stands on its own without a
    benchmark; `base_date` then names that point. The same fallback covers
    a base date where either figure is zero, which no honest data reaches
    but which must not crash.
    """
    levels = {level.date: level.close for level in benchmark}
    values = [value for _, value in portfolio]

    shared = next(((day, value) for day, value in portfolio if day in levels), None)
    if shared is not None:
        base_date, portfolio_base = shared
        indexed_portfolio = _on_base(values, portfolio_base)
        indexed_benchmark = _on_base([level.close for level in benchmark], levels[base_date])
        if indexed_portfolio is not None and indexed_benchmark is not None:
            return IndexedChart(
                base_date=base_date,
                portfolio=list(indexed_portfolio),
                benchmark=[
                    BenchmarkPoint(date=level.date, close=level.close, indexed=figure)
                    for level, figure in zip(benchmark, indexed_benchmark, strict=True)
                ],
            )

    if not portfolio:
        return IndexedChart(base_date=None, portfolio=[], benchmark=[])
    own = _on_base(values, values[0])
    return IndexedChart(
        base_date=portfolio[0][0],
        portfolio=list(own) if own is not None else [None for _ in values],
        benchmark=[],
    )


async def benchmark_series(
    session: AsyncSession, *, start: date, end: date
) -> list[BenchmarkLevel]:
    """The Nifty 50's own daily closes over `[start, end]`, unindexed.

    The index instrument is located through `NIFTY50_SYMBOL`
    (`market_data/indices.py`), never a symbol literal of this module's own
    -- two spellings of the same instrument is how a benchmark would read an
    empty series off the one nobody ingested into and draw a flat line
    nobody questions. This is a plain lookup, not `ensure_index_instrument`:
    that helper creates the row when it is missing, which is correct for the
    ingestion job that owns writing it (Task 4) but wrong for a GET request,
    which must not create rows as a side effect of being read. An index that
    has not been ingested yet simply has no benchmark series -- an empty
    list, same as a window with no candles at all.

    A day inside `[start, end]` with no stored close for the index -- a
    Yahoo gap, a day not yet ingested -- has no row in `candles_daily` for
    it, and therefore no point in the result: never a zero, never the
    previous day's close presented as that day's. The chart this feeds
    (Task 10) draws that absence as a gap in the line, which is the honest
    picture; a crash to zero would read as a real loss that never happened.
    """
    index = await session.scalar(select(Instrument).where(Instrument.symbol == NIFTY50_SYMBOL))
    if index is None:
        return []

    rows = (
        await session.execute(
            select(CandleDaily.trade_date, CandleDaily.close)
            .where(
                CandleDaily.instrument_id == index.id,
                CandleDaily.trade_date >= start,
                CandleDaily.trade_date <= end,
            )
            .order_by(CandleDaily.trade_date)
        )
    ).all()
    return [BenchmarkLevel(date=trade_date, close=close) for trade_date, close in rows]
