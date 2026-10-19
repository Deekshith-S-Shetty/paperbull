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
        BenchmarkPoint(
            date=trade_date,
            close=close,
            indexed=(close / first_close * 100).quantize(_LEVEL, rounding=ROUND_HALF_UP),
        )
        for trade_date, close in rows
    ]
