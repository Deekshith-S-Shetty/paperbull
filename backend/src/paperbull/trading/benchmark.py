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

A day with no usable stored index level is omitted outright -- never a
zero, never the previous day's level carried forward and presented as that
day's, and (since the follow-up wave) never a published zero or negative
served as though it were a level. See `benchmark_series`.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.series import keys
from paperbull.market_data.series.repository import load_series

# The scale both figures this module serves are expressed at, matching the
# 4-decimal price scale every other money figure on the snapshots route
# carries (`routes._PRICE`). `market_series.value` is the wider
# NUMERIC(20, 6) -- one column serving index levels, India VIX and the
# put-call ratio alike -- so narrowing happens here rather than at the
# route, which keeps `indexed` derived from *the same figure* the client is
# sent as `close`. A client that divides one served close by another must
# arrive at the served `indexed`; it cannot if the division happens on a
# precision the client never sees. NSE's own index close file publishes at
# most four decimals, so in practice this discards nothing.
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
    benchmark path did not, so a stored index close of zero divided
    straight into an `InvalidOperation` and a 500 on the snapshots route.

    Still load-bearing, and now for the portfolio's own base above all:
    a portfolio can genuinely be worth zero, and `index_on_shared_base` is
    a pure function any caller may hand a zero `BenchmarkLevel`. The
    benchmark's own path no longer arrives here with one -- since the
    follow-up wave `benchmark_series` omits a non-positive stored level and
    `sync_market_series` refuses to write one -- but this is the guard that
    turns an unusable base into a stated absence rather than an
    `InvalidOperation` and a 500, which is what it did before M2d's fix
    wave.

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

    Read from `market_series` under `keys.NIFTY_50`, which is the **official
    NSE index close file** (`ind_close_all_DDMMYYYY.csv`) as ingested by
    `sync_market_series` (`market_data/jobs.py`) with `source="nse"` on the
    `market-series-1900` schedule and its `market-series-retry-2130` retry.
    So the benchmark is authoritative exchange data, not a third-party
    mirror of it -- and it is the *same* figure the Dashboard's Market Mood
    tile reads for its "Nifty 50" percentage (`live_routes.py`), which sits
    directly above this chart. Until this follow-up the tile read NSE and
    the chart read a second, Yahoo-sourced copy in `candles_daily`
    (`market_data/indices.py`, `^NSEI`, 18:35), so a reader comparing the
    two was comparing two vendors on two schedules and would eventually
    find them disagreeing about the same day. One source for one index is
    the whole point; see the M2d deferred note's item 28.

    Reached through `series/repository.load_series`, the project's existing
    reader for this table, rather than a query of this module's own -- the
    standing preference for one mechanism over a second one, and the reason
    a `series_key` spelling cannot drift between writer and reader here the
    way two spellings of an instrument symbol could.

    `market_series` carries **no `instrument_id`**: it is keyed on
    `(series_key, trade_date)`. There is deliberately no instrument lookup
    here any more, so nothing creates a synthetic index instrument row as a
    side effect of a GET -- the hazard the previous implementation had to
    guard against explicitly.

    A day inside `[start, end]` the index has no stored level for -- a day
    NSE has not published yet, an evening the job is still retrying -- has
    no row and therefore no point in the result: never a zero, never the
    previous day's close presented as that day's. The chart draws that
    absence as a gap in the line, which is the honest picture; a crash to
    zero would read as a real loss that never happened. Today's own level
    is one such gap between 18:45, when the snapshot job writes the
    portfolio's point, and 19:00, when this series is ingested; a benchmark
    one day shorter than the portfolio curve is correct, and it cannot
    disturb the shared base, which is the *earliest* date both series have.

    **A stored level of zero or below is read as no level at all** -- the
    same gap, for the same reason. No index NSE publishes can reach either
    figure, so such a row is not a level that happens to be low; it is an
    unusable row, and serving it draws the crash to zero (or, for a
    negative, a sign flip: `-24000.000000` was measured reaching the wire
    as `indexed=-100.0000`) that the paragraph above forbids. The test is
    applied to the **quantized** figure, because that is the figure the
    client is sent and divides: a stored `0.000040` is positive and still
    reaches the wire as `0.0000`.

    This is the second half of a guard whose first half is at the door --
    `sync_market_series` refuses to write such a row at all -- and the two
    are **not the same rule twice**. That one keeps new rows out of a table
    three jobs write (index levels, market flows, global cues) and, because
    `upsert_points` overwrites, stops a corrupt re-run replacing a level
    already stored correctly; this one covers the rows written
    by every run that predates it, which no ingest guard can reach, and is
    the only guard this module owns over a table it does not write. It also
    means `benchmark.py` keeps the promise its own docstring makes without
    depending on a distant module continuing to behave.
    """
    points = (await load_series(session, [keys.NIFTY_50], start, end)).get(keys.NIFTY_50, [])
    levels: list[BenchmarkLevel] = []
    for point in points:
        close = point.value.quantize(_LEVEL, rounding=ROUND_HALF_UP)
        if close <= 0:
            continue
        levels.append(BenchmarkLevel(date=point.trade_date, close=close))
    return levels
