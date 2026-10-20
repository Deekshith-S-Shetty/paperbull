"""The Nifty 50 benchmark, indexed against a portfolio's own curve (spec §4.5, §8).

`GET /portfolios/{id}/snapshots` draws two series on the same chart: the
portfolio's own equity curve, in rupees, and the Nifty 50 beside it. The two
live on utterly different scales -- a four-figure index level against a
six-figure portfolio value -- so what the chart actually needs from the
index is not its level but its *shape*: each day's close as a fraction of
the series' own first close in the window, scaled so both series start at
100. That arithmetic is money-shaped and it gets sent to the client, so it
is computed here, in `Decimal` with explicit `ROUND_HALF_UP`, never left for
TypeScript to do (Global Constraints forbid money arithmetic -- including
benchmark normalisation -- on that side).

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
class BenchmarkPoint:
    date: date
    close: Decimal
    indexed: Decimal


def _indexed(value: Decimal, first: Decimal) -> Decimal:
    """`value` as a fraction of `first`, scaled to start at 100.

    The one formula both series on the chart share: `benchmark_series`'s own
    close prices below, and -- via `index_portfolio_series` -- a portfolio's
    `total_value` history (`trading/routes.py`). Factored out rather than
    written twice so the two curves can never round a tie two different
    ways; a caller owns deciding what `first` means and whether it is safe
    to divide by, this only does the arithmetic once that is settled.
    """
    return (value / first * 100).quantize(_LEVEL, rounding=ROUND_HALF_UP)


def index_portfolio_series(values: Sequence[Decimal]) -> list[Decimal | None]:
    """Index a portfolio's own money series to its own first point, base 100.

    Task 10 found two series on the chart that could not be compared: the
    portfolio's raw rupee figures and the benchmark's base-100 `indexed`.
    This gives the portfolio the same treatment, with the same formula,
    `Decimal` arithmetic, rounding and scale as `benchmark_series` (see
    `_indexed`) -- deliberately, since the two are about to sit on one axis
    and a reader comparing them must never be shown a difference that is
    really just two rounding conventions disagreeing.

    `values` is whatever window the caller already has in hand -- the
    snapshot route passes the portfolio's `total_value` figures for its
    `[from, to]` window, in date order -- so the first element here is that
    *window's* first point, not necessarily the portfolio's lifetime-first
    snapshot. This is deliberately symmetric with how `benchmark_series`
    indexes to the first index level found inside its own window rather
    than to any fixed calendar date: Task 7 established that the two series
    may legitimately start on different dates, with no alignment imposed
    between them, and each series indexing to its *own* first point here --
    rather than, say, the earlier of the two series' start dates -- keeps
    that same independence. The chart is then free to show two lines that
    both start at 100 on different days; that is not a bug in the picture,
    it is the picture of two histories that began at different times.

    A first point of zero would make every ratio undefined -- including the
    first one, since 0/0 is not 1 either -- so every point comes back `None`
    rather than raising `ZeroDivisionError` or, worse, reporting a 0.0000
    that would read as a real collapse. Unreachable today: a portfolio is
    always created or reset to the ₹10L starting figure, never to zero. But
    nothing upstream enforces that as an invariant of `total_value`, so this
    guards it anyway rather than leaving a division nobody checked.
    """
    if not values:
        return []
    first = values[0]
    if first == 0:
        return [None for _ in values]
    return [_indexed(value, first) for value in values]


async def benchmark_series(
    session: AsyncSession, *, start: date, end: date
) -> list[BenchmarkPoint]:
    """The Nifty 50's own daily closes over `[start, end]`, each indexed to
    the first close actually found in that window so the chart's two series
    both start at 100.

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
    if not rows:
        return []

    first_close = rows[0].close
    return [
        BenchmarkPoint(date=trade_date, close=close, indexed=_indexed(close, first_close))
        for trade_date, close in rows
    ]
