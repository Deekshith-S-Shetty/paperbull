from dataclasses import dataclass
from datetime import date, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.candles.models import CandleDaily, QuarantinedRow
from paperbull.market_data.instruments.service import InstrumentsService
from paperbull.platform.clock import Clock


@dataclass(frozen=True)
class DataFreshness:
    latest_candle_date: date | None
    candles_on_latest_date: int
    instruments: int
    rejected_last_7d: int
    flagged_last_7d: int


async def data_freshness(session: AsyncSession, clock: Clock) -> DataFreshness:
    latest = await session.scalar(select(func.max(CandleDaily.trade_date)))
    on_latest = 0
    if latest is not None:
        on_latest = int(
            await session.scalar(
                select(func.count())
                .select_from(CandleDaily)
                .where(CandleDaily.trade_date == latest)
            )
            or 0
        )
    since = clock.now() - timedelta(days=7)
    rows = await session.execute(
        select(QuarantinedRow.kind, func.count())
        .where(QuarantinedRow.created_at >= since)
        .group_by(QuarantinedRow.kind)
    )
    counts: dict[str, int] = {kind: count for kind, count in rows.all()}
    return DataFreshness(
        latest_candle_date=latest,
        candles_on_latest_date=on_latest,
        instruments=await InstrumentsService(session, clock).count(),
        rejected_last_7d=int(counts.get("rejected", 0)),
        flagged_last_7d=int(counts.get("flagged", 0)),
    )
