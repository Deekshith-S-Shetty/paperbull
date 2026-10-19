from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import date
from decimal import Decimal
from itertools import batched
from typing import Any, cast

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.candles.models import CandleDaily, QuarantinedRow
from paperbull.market_data.candles.validation import flag_reason, rejection_reason
from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.instruments.service import InstrumentsService
from paperbull.market_data.nse.parsers import BhavRow, DeliveryRow, ParsedBhavcopy, dedupe_by_isin
from paperbull.platform.clock import Clock

_BATCH = 1000
MALFORMED_ALARM_RATIO = Decimal("0.2")


class FormatDrift(Exception):
    pass


_UPDATABLE = (
    "open",
    "high",
    "low",
    "close",
    "prev_close",
    "volume",
    "turnover",
    "trades",
    "source",
)
# Delivery data is published in a separate file that can be missing (404) or
# not yet published when the EOD run fires. Coalesce so a re-ingest without
# delivery data never overwrites delivery data already stored (spec 3.5: good
# data is never overwritten by failed data).
_COALESCED = ("delivery_qty", "delivery_pct")


async def upsert_daily_candles(session: AsyncSession, rows: Sequence[Mapping[str, Any]]) -> None:
    """Insert or update `candles_daily` rows, keyed on (instrument_id, trade_date).

    The one upsert both the equity bhavcopy path (`ingest_day`, below) and
    the index-levels path (`market_data/indices.py`) write `candles_daily`
    through, so the two can never come to disagree on how a re-run updates
    a row rather than duplicating it (spec 9.1). Every row must carry the
    same keys as `_UPDATABLE` plus `_COALESCED` plus the two primary keys --
    a caller with nothing honest to put in a delivery field (an index has
    no delivery data at all) passes `None` for it explicitly rather than
    omitting the key.
    """
    for chunk in batched(rows, _BATCH):
        stmt = insert(CandleDaily).values(list(chunk))
        stmt = stmt.on_conflict_do_update(
            index_elements=["instrument_id", "trade_date"],
            set_={
                **{name: stmt.excluded[name] for name in _UPDATABLE},
                **{
                    name: func.coalesce(stmt.excluded[name], getattr(CandleDaily, name))
                    for name in _COALESCED
                },
            },
        )
        await session.execute(stmt)


@dataclass(frozen=True)
class IngestResult:
    trade_date: date
    written: int
    rejected: int
    flagged: int
    new_instruments: int

    def summary(self) -> str:
        return (
            f"written={self.written} rejected={self.rejected} "
            f"flagged={self.flagged} new_instruments={self.new_instruments}"
        )


def _payload(row: BhavRow) -> dict[str, Any]:
    return {
        key: str(value) if isinstance(value, Decimal | date) else value
        for key, value in asdict(row).items()
    }


async def ingest_day(
    session: AsyncSession,
    clock: Clock,
    day: date,
    parsed: ParsedBhavcopy,
    delivery: Mapping[tuple[str, str], DeliveryRow],
    source: str,
) -> IngestResult:
    now = clock.now()
    quarantine: list[dict[str, Any]] = [
        {
            "source": source,
            "trade_date": day,
            "isin": bad.raw.get("ISIN") or None,
            "kind": "rejected",
            "reason": bad.reason,
            "payload": bad.raw,
            "created_at": now,
        }
        for bad in parsed.malformed
    ]
    valid: list[BhavRow] = []
    for row in dedupe_by_isin(parsed.rows):
        reason = (
            "trade date does not match file date"
            if row.trade_date != day
            else rejection_reason(row)
        )
        if reason is not None:
            quarantine.append(
                {
                    "source": source,
                    "trade_date": day,
                    "isin": row.isin,
                    "kind": "rejected",
                    "reason": reason,
                    "payload": _payload(row),
                    "created_at": now,
                }
            )
        else:
            valid.append(row)

    # Rows that are structurally bad (malformed) or fail validation (rejected)
    # are the drift signal below -- capture the count before the loop over
    # `valid` below adds "flagged" entries to the same list. Flagged rows are
    # good data (written as candles) that merely moved a lot; they must not
    # count toward the format-drift ratio.
    unusable = len(quarantine)

    instruments = InstrumentsService(session, clock)
    ids, created = await instruments.ensure_from_bhavcopy(valid, day)

    flagged = 0
    candles: list[dict[str, Any]] = []
    for row in valid:
        if (flag := flag_reason(row)) is not None:
            flagged += 1
            quarantine.append(
                {
                    "source": source,
                    "trade_date": day,
                    "isin": row.isin,
                    "kind": "flagged",
                    "reason": flag,
                    "payload": _payload(row),
                    "created_at": now,
                }
            )
        deliv = delivery.get((row.symbol, row.series))
        candles.append(
            {
                "instrument_id": ids[row.isin],
                "trade_date": day,
                "open": row.open,
                "high": row.high,
                "low": row.low,
                "close": row.close,
                "prev_close": row.prev_close,
                "volume": row.volume,
                "turnover": row.turnover,
                "trades": row.trades,
                "delivery_qty": deliv.delivery_qty if deliv else None,
                "delivery_pct": deliv.delivery_pct if deliv else None,
                "source": source,
            }
        )

    # Nothing above this point has written to the database except the
    # instrument-master flush inside ensure_from_bhavcopy (needed to resolve
    # ISINs to instrument ids before candles can be built; restructuring that
    # is out of scope here). The caller runs ingest_day inside run_job, which
    # rolls back the whole session on any exception, so a FormatDrift raised
    # here still leaves the day's previously stored candles and quarantine
    # rows untouched.
    considered = len(candles) + unusable
    if considered and Decimal(unusable) / Decimal(considered) > MALFORMED_ALARM_RATIO:
        share = (Decimal(unusable) * 100 / Decimal(considered)).quantize(Decimal("1"))
        raise FormatDrift(
            f"{share}% of rows for {day} were unusable ({unusable}/{considered}) —"
            " the NSE file format may have changed"
        )

    await session.execute(
        delete(QuarantinedRow).where(
            QuarantinedRow.source == source, QuarantinedRow.trade_date == day
        )
    )
    await upsert_daily_candles(session, candles)
    for chunk in batched(quarantine, _BATCH):
        await session.execute(insert(QuarantinedRow).values(list(chunk)))
    await instruments.mark_traded([ids[row.isin] for row in valid], day)

    return IngestResult(day, len(candles), len(quarantine) - flagged, flagged, created)


async def update_delivery(
    session: AsyncSession, day: date, delivery: Mapping[tuple[str, str], DeliveryRow]
) -> int:
    rows = [row for row in delivery.values() if row.delivery_qty is not None]
    if not rows:
        return 0
    instruments = await session.execute(
        select(Instrument.id, Instrument.symbol, Instrument.series).where(
            Instrument.symbol.in_([row.symbol for row in rows])
        )
    )
    ids = {(symbol, series): instrument_id for instrument_id, symbol, series in instruments.all()}
    updated = 0
    for row in rows:
        instrument_id = ids.get((row.symbol, row.series))
        if instrument_id is None:
            continue
        result = cast(
            "CursorResult[Any]",
            await session.execute(
                update(CandleDaily)
                .where(CandleDaily.instrument_id == instrument_id, CandleDaily.trade_date == day)
                .values(delivery_qty=row.delivery_qty, delivery_pct=row.delivery_pct)
            ),
        )
        updated += result.rowcount or 0
    return updated
