from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.series.models import MarketSeriesPoint
from paperbull.platform.clock import Clock


@dataclass(frozen=True)
class SeriesPoint:
    series_key: str
    trade_date: date
    value: Decimal
    open: Decimal | None = None
    high: Decimal | None = None
    low: Decimal | None = None


async def upsert_points(
    session: AsyncSession, points: Sequence[SeriesPoint], *, source: str, clock: Clock
) -> int:
    if not points:
        return 0
    now = clock.now()
    stmt = insert(MarketSeriesPoint).values(
        [
            {
                "series_key": p.series_key,
                "trade_date": p.trade_date,
                "value": p.value,
                "open": p.open,
                "high": p.high,
                "low": p.low,
                "source": source,
                "updated_at": now,
            }
            for p in points
        ]
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=[MarketSeriesPoint.series_key, MarketSeriesPoint.trade_date],
        set_={
            "value": stmt.excluded.value,
            "open": stmt.excluded.open,
            "high": stmt.excluded.high,
            "low": stmt.excluded.low,
            "source": stmt.excluded.source,
            "updated_at": stmt.excluded.updated_at,
        },
    )
    await session.execute(stmt)
    await session.commit()
    return len(points)


async def insert_missing_points(
    session: AsyncSession, points: Sequence[SeriesPoint], *, source: str, clock: Clock
) -> int:
    """Insert only the `(series_key, trade_date)` rows that do not exist yet.

    The other half of `upsert_points`: a lower-authority source fills gaps
    and never replaces a row that is already stored, whoever wrote it.
    Returns how many rows were actually inserted, not how many were offered.
    """
    if not points:
        return 0
    now = clock.now()
    stmt = (
        insert(MarketSeriesPoint)
        .values(
            [
                {
                    "series_key": p.series_key,
                    "trade_date": p.trade_date,
                    "value": p.value,
                    "open": p.open,
                    "high": p.high,
                    "low": p.low,
                    "source": source,
                    "updated_at": now,
                }
                for p in points
            ]
        )
        .on_conflict_do_nothing(
            index_elements=[MarketSeriesPoint.series_key, MarketSeriesPoint.trade_date]
        )
        .returning(MarketSeriesPoint.series_key)
    )
    inserted = len((await session.execute(stmt)).all())
    await session.commit()
    return inserted


async def load_series(
    session: AsyncSession, series_keys: Sequence[str], start: date, end: date
) -> dict[str, list[MarketSeriesPoint]]:
    rows = await session.scalars(
        select(MarketSeriesPoint)
        .where(
            MarketSeriesPoint.series_key.in_(series_keys),
            MarketSeriesPoint.trade_date >= start,
            MarketSeriesPoint.trade_date <= end,
        )
        .order_by(MarketSeriesPoint.series_key, MarketSeriesPoint.trade_date)
    )
    grouped: dict[str, list[MarketSeriesPoint]] = {}
    for row in rows:
        grouped.setdefault(row.series_key, []).append(row)
    return grouped


async def latest_points(
    session: AsyncSession, series_keys: Sequence[str]
) -> dict[str, MarketSeriesPoint]:
    if not series_keys:
        return {}
    newest = (
        select(
            MarketSeriesPoint.series_key,
            func.max(MarketSeriesPoint.trade_date).label("trade_date"),
        )
        .where(MarketSeriesPoint.series_key.in_(series_keys))
        .group_by(MarketSeriesPoint.series_key)
        .subquery()
    )
    rows = await session.scalars(
        select(MarketSeriesPoint).join(
            newest,
            (MarketSeriesPoint.series_key == newest.c.series_key)
            & (MarketSeriesPoint.trade_date == newest.c.trade_date),
        )
    )
    return {row.series_key: row for row in rows}
