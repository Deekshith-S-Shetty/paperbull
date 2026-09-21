from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.candles.ingest import ingest_day
from paperbull.market_data.candles.models import CandleDaily, QuarantinedRow
from paperbull.market_data.candles.validation import flag_reason, rejection_reason
from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.nse.parsers import (
    BhavRow,
    DeliveryRow,
    MalformedRow,
    ParsedBhavcopy,
    parse_delivery,
    parse_udiff,
)
from paperbull.platform.clock import FakeClock

BACKEND = Path(__file__).resolve().parents[2]
DAY = date(2026, 9, 11)
CLOCK = FakeClock(datetime(2026, 9, 11, 13, 0, tzinfo=UTC))


def parsed() -> ParsedBhavcopy:
    return parse_udiff(
        (BACKEND / "data/demo/BhavCopy_NSE_CM_0_0_0_20260911_F_0000.csv").read_text()
    )


def delivery() -> dict[tuple[str, str], DeliveryRow]:
    return parse_delivery(
        (BACKEND / "tests/fixtures/nse/sec_bhavdata_full_11092026.csv").read_text()
    )


def reliance(p: ParsedBhavcopy) -> BhavRow:
    return next(r for r in p.rows if r.symbol == "RELIANCE")


def with_reliance(p: ParsedBhavcopy, row: BhavRow) -> ParsedBhavcopy:
    return ParsedBhavcopy([row if r.symbol == "RELIANCE" else r for r in p.rows], p.malformed)


def padded_with_extra_valid_row(modified: ParsedBhavcopy) -> ParsedBhavcopy:
    # The demo bhavcopy only has 4 rows, so a single legitimate rejection is
    # 25% of the file -- above MALFORMED_ALARM_RATIO on its own. Pad with one
    # extra synthetic valid row (cloned from the untouched original RELIANCE
    # row, not the modified one) so these rejection tests exercise "one bad
    # row among several" without tripping the format-drift alarm meant for
    # files that are mostly unusable.
    extra = replace(reliance(parsed()), isin="INE000PAD001", symbol="PADROW")
    return ParsedBhavcopy([*modified.rows, extra], modified.malformed)


async def candle_for(session: AsyncSession, symbol: str) -> CandleDaily:
    row = await session.scalar(
        select(CandleDaily)
        .join(Instrument, Instrument.id == CandleDaily.instrument_id)
        .where(Instrument.symbol == symbol)
    )
    assert row is not None
    return row


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"low": Decimal("0")}, "low must be positive"),
        ({"high": Decimal("1200")}, "high below low"),
        ({"open": Decimal("1300")}, "open outside day range"),
        ({"close": Decimal("1250")}, "close outside day range"),
        ({"volume": -1}, "negative volume"),
        ({"close": Decimal("NaN")}, "close is not a finite number"),
        ({"prev_close": Decimal("NaN")}, "prev_close is not a finite number"),
    ],
)
def test_rejection_rules(changes: dict[str, object], reason: str) -> None:
    # A NaN price (e.g. from Decimal("NaN") sneaking past parsing) must be
    # rejected like any other bad row rather than raising decimal.InvalidOperation
    # out of the <=/< comparisons below.
    assert rejection_reason(replace(reliance(parsed()), **changes)) == reason  # type: ignore[arg-type]


def test_valid_row_and_flag_rule() -> None:
    row = reliance(parsed())
    assert rejection_reason(row) is None and flag_reason(row) is None
    spike = replace(row, high=Decimal("1600"), close=Decimal("1600"))
    assert flag_reason(spike) == "close moved 25.6% from previous close"


async def test_ingests_day_with_delivery(db_session: AsyncSession) -> None:
    result = await ingest_day(db_session, CLOCK, DAY, parsed(), delivery(), "nse_bhavcopy")
    await db_session.commit()
    assert result.summary() == "written=4 rejected=0 flagged=0 new_instruments=4"
    rel = await candle_for(db_session, "RELIANCE")
    assert (rel.close, rel.prev_close, rel.volume) == (
        Decimal("1257.50"),
        Decimal("1274.00"),
        8777736,
    )
    assert (rel.delivery_qty, rel.delivery_pct, rel.source) == (
        4061266,
        Decimal("54.50"),
        "nse_bhavcopy",
    )
    three_i = await candle_for(db_session, "3IINFOLTD")
    assert three_i.delivery_qty is None and three_i.delivery_pct is None
    inst = await db_session.scalar(select(Instrument).where(Instrument.symbol == "RELIANCE"))
    assert inst is not None and inst.last_traded_on == DAY


async def test_reingest_without_delivery_preserves_existing_delivery_data(
    db_session: AsyncSession,
) -> None:
    # The delivery file can 404 (or the 18:30 EOD run can beat its publication).
    # Re-ingesting a day we already have delivery data for must not null it out
    # -- per spec, good data is never overwritten by failed/missing data.
    await ingest_day(db_session, CLOCK, DAY, parsed(), delivery(), "nse_bhavcopy")
    await db_session.commit()
    db_session.expire_all()
    before = await candle_for(db_session, "RELIANCE")
    assert (before.delivery_qty, before.delivery_pct) == (4061266, Decimal("54.50"))

    bumped = replace(reliance(parsed()), close=Decimal("1260.00"))
    result = await ingest_day(
        db_session, CLOCK, DAY, with_reliance(parsed(), bumped), {}, "nse_bhavcopy"
    )
    await db_session.commit()
    db_session.expire_all()

    assert result.written == 4
    after = await candle_for(db_session, "RELIANCE")
    assert (after.delivery_qty, after.delivery_pct) == (4061266, Decimal("54.50"))
    assert after.close == Decimal("1260.00")


async def test_reingest_is_idempotent(db_session: AsyncSession) -> None:
    bad = ParsedBhavcopy(
        parsed().rows, [MalformedRow({"ISIN": "X"}, "OpnPric: invalid number 'abc'")]
    )
    await ingest_day(db_session, CLOCK, DAY, bad, delivery(), "nse_bhavcopy")
    second = await ingest_day(db_session, CLOCK, DAY, bad, delivery(), "nse_bhavcopy")
    await db_session.commit()
    assert (second.written, second.rejected, second.new_instruments) == (4, 1, 0)
    assert await db_session.scalar(select(func.count()).select_from(CandleDaily)) == 4
    assert await db_session.scalar(select(func.count()).select_from(QuarantinedRow)) == 1


async def test_rejected_row_never_overwrites_good_candle(db_session: AsyncSession) -> None:
    await ingest_day(db_session, CLOCK, DAY, parsed(), delivery(), "nse_bhavcopy")
    broken = replace(reliance(parsed()), high=Decimal("1"), low=Decimal("2"))
    padded = padded_with_extra_valid_row(with_reliance(parsed(), broken))
    result = await ingest_day(db_session, CLOCK, DAY, padded, {}, "nse_bhavcopy")
    await db_session.commit()
    assert (result.written, result.rejected) == (4, 1)
    assert (await candle_for(db_session, "RELIANCE")).high == Decimal("1267.40")
    q = await db_session.scalar(select(QuarantinedRow))
    assert q is not None and q.kind == "rejected" and q.reason == "high below low"
    assert q.isin == "INE002A01018" and q.payload["high"] == "1"


async def test_wrong_trade_date_is_rejected(db_session: AsyncSession) -> None:
    moved = replace(reliance(parsed()), trade_date=date(2026, 9, 10))
    padded = padded_with_extra_valid_row(with_reliance(parsed(), moved))
    result = await ingest_day(db_session, CLOCK, DAY, padded, {}, "nse_bhavcopy")
    assert result.rejected == 1
    q = await db_session.scalar(select(QuarantinedRow))
    assert q is not None and q.reason == "trade date does not match file date"


async def test_flagged_row_is_written_and_recorded(db_session: AsyncSession) -> None:
    spike = replace(reliance(parsed()), high=Decimal("1600"), close=Decimal("1600"))
    result = await ingest_day(
        db_session, CLOCK, DAY, with_reliance(parsed(), spike), {}, "nse_bhavcopy"
    )
    await db_session.commit()
    assert (result.written, result.flagged, result.rejected) == (4, 1, 0)
    assert (await candle_for(db_session, "RELIANCE")).close == Decimal("1600")
    q = await db_session.scalar(select(QuarantinedRow))
    assert q is not None and q.kind == "flagged"


async def test_mostly_malformed_file_raises_format_drift(db_session: AsyncSession) -> None:
    from paperbull.market_data.candles.ingest import FormatDrift

    good = parsed().rows[:1]
    junk = [MalformedRow({"ISIN": f"X{i}"}, "missing column: TckrSymb") for i in range(9)]
    with pytest.raises(FormatDrift, match="90"):
        await ingest_day(db_session, CLOCK, DAY, ParsedBhavcopy(good, junk), {}, "nse_bhavcopy")


async def test_many_flagged_rows_do_not_trigger_format_drift(db_session: AsyncSession) -> None:
    # A crash day or budget day can legitimately move most symbols >20% --
    # that must not be confused with a malformed/rejected file. Only
    # malformed + rejected rows count toward the drift ratio; flagged rows
    # are good data that is written and merely recorded for review.
    p = parsed()

    def spiked(row: BhavRow) -> BhavRow:
        bumped = row.prev_close * Decimal("1.3")
        return replace(row, high=bumped, close=bumped)

    rows = [spiked(r) if r.symbol in {"INFY", "3IINFOLTD"} else r for r in p.rows]
    result = await ingest_day(
        db_session, CLOCK, DAY, ParsedBhavcopy(rows, p.malformed), {}, "nse_bhavcopy"
    )
    assert (result.written, result.rejected, result.flagged) == (4, 0, 2)


def _synthetic_row(i: int) -> BhavRow:
    template = reliance(parsed())
    return replace(
        template,
        isin=f"INE{i:04d}A0101",
        symbol=f"SYM{i:04d}",
    )


async def test_ingest_writes_more_rows_than_one_chunk(db_session: AsyncSession) -> None:
    """The real bhavcopy is ~2,600 rows; the chunked INSERT path must be exercised."""
    rows = [_synthetic_row(i) for i in range(2_500)]
    result = await ingest_day(db_session, CLOCK, DAY, ParsedBhavcopy(rows, []), {}, "nse_bhavcopy")
    await db_session.commit()
    assert result.written == 2_500
    stored = await db_session.scalar(
        select(func.count()).select_from(CandleDaily).where(CandleDaily.trade_date == DAY)
    )
    assert stored == 2_500


async def test_format_drift_rolls_back_cleanly(db_session: AsyncSession) -> None:
    # run_job (the real caller) rolls back its session on any exception, so
    # a FormatDrift raised before any candle/quarantine write must leave
    # nothing behind once that rollback happens -- including the instrument
    # rows flushed (but not committed) while resolving ISINs.
    from paperbull.market_data.candles.ingest import FormatDrift

    good = parsed().rows[:1]
    junk = [MalformedRow({"ISIN": f"X{i}"}, "missing column: TckrSymb") for i in range(9)]
    with pytest.raises(FormatDrift):
        await ingest_day(db_session, CLOCK, DAY, ParsedBhavcopy(good, junk), {}, "nse_bhavcopy")
    await db_session.rollback()
    assert await db_session.scalar(select(func.count()).select_from(CandleDaily)) == 0
    assert await db_session.scalar(select(func.count()).select_from(QuarantinedRow)) == 0
    assert await db_session.scalar(select(func.count()).select_from(Instrument)) == 0
