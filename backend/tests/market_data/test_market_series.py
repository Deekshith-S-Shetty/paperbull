import io
import json
import zipfile
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.nse.parsers import parse_fii_dii, parse_fo_pcr, parse_index_close
from paperbull.market_data.series import keys
from paperbull.market_data.series.models import MarketSeriesPoint
from paperbull.market_data.series.repository import (
    SeriesPoint,
    insert_missing_points,
    latest_points,
    load_series,
    upsert_points,
)
from paperbull.platform.clock import FakeClock

FIXTURES = Path(__file__).parent / "fixtures"
CLOCK = FakeClock(datetime(2026, 9, 11, 13, 30, tzinfo=UTC))


def test_index_key_slugs_names() -> None:
    assert keys.index_key("Nifty 50") == "index:nifty_50"
    assert keys.index_key("Nifty Midcap 150") == "index:nifty_midcap_150"


def test_parse_index_close_reads_indices_and_vix() -> None:
    rows = parse_index_close((FIXTURES / "ind_close_all_11092026.csv").read_text())
    by_name = {row.name: row for row in rows}
    assert by_name["Nifty 50"].close == Decimal("23358.90")
    assert by_name["Nifty 50"].day == date(2026, 9, 11)
    vix = by_name["India VIX"]
    assert vix.close == Decimal("12.2900") and vix.high == Decimal("12.5650")


def test_parse_fo_pcr_divides_put_oi_by_call_oi() -> None:
    # Synthetic rows, UDiFF's own instrument-type codes: IDO for index
    # options, STO for stock options, IDF for index futures. The RELIANCE/STO
    # and NIFTY/IDF rows must not move the result -- they exercise the symbol
    # filter and the instrument-type filter respectively.
    header = "TradDt,TckrSymb,FinInstrmTp,OptnTp,OpnIntrst\n"
    body = (
        "2026-09-11,NIFTY,IDO,CE,328505295\n"
        "2026-09-11,NIFTY,IDO,PE,330545225\n"
        "2026-09-11,RELIANCE,STO,PE,999999\n"
        "2026-09-11,NIFTY,IDF,,120000\n"
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("BhavCopy_NSE_FO_0_0_0_20260911_F_0000.csv", header + body)
    assert parse_fo_pcr(buffer.getvalue()) == Decimal("1.0062")


def test_parse_fo_pcr_returns_none_without_call_oi() -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("x.csv", "TradDt,TckrSymb,FinInstrmTp,OptnTp,OpnIntrst\n")
    assert parse_fo_pcr(buffer.getvalue()) is None


def test_parse_fo_pcr_returns_none_against_the_legacy_instrument_code() -> None:
    # `OPTIDX` is the legacy bhavcopy's instrument code for index options,
    # under entirely different column names (SYMBOL/INSTRUMENT/OPTION_TYP)
    # this function never reads. It must keep failing closed against UDiFF
    # columns rather than being accepted as a second spelling of IDO -- that
    # ambiguity (a legacy token alongside UDiFF columns) is exactly what left
    # this parser matching neither real format for two months.
    header = "TradDt,TckrSymb,FinInstrmTp,OptnTp,OpnIntrst\n"
    body = "2026-09-11,NIFTY,OPTIDX,CE,328505295\n2026-09-11,NIFTY,OPTIDX,PE,330545225\n"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("BhavCopy_NSE_FO_0_0_0_20260911_F_0000.csv", header + body)
    assert parse_fo_pcr(buffer.getvalue()) is None


def test_parse_fo_pcr_reads_a_real_udiff_bhavcopy() -> None:
    """Trimmed from a real 2026-11-16 F&O bhavcopy (UDiFF), not hand-written.

    Four NIFTY/IDO rows carry the PCR: call_oi=26585+3315=29900,
    put_oi=9425+3250=12675, so PCR=12675/29900=0.4239 (ROUND_HALF_UP). The
    other three rows are real NSE data too, each excluded for a different
    reason -- a NIFTY/IDF future, a BANKNIFTY/IDO option (right
    instrument-type, wrong symbol), and an ABCAPITAL/STO stock option (wrong
    symbol and wrong instrument-type).

    **Only the BANKNIFTY row is provably load-bearing, and the other two are
    kept as schema witnesses rather than as guards.** Measured against the
    real 43,718-row file: widening the symbol filter to admit `BANKNIFTY`
    fails this assertion (`4.0319 != 0.4239`), but widening the
    instrument-type filter to admit `IDF` does **not** fail it, because every
    one of the file's 667 future rows carries a blank `OptnTp` and so never
    reaches the CE/PE accumulators whatever the type filter says. The
    ABCAPITAL row is doubly excluded -- the symbol filter already rejects it,
    so widening the type filter alone cannot reach it either.

    An earlier version of this docstring claimed all three rows would each
    break the assertion. They do not, and the distinction matters: a row kept
    because it *documents the schema* is a different thing from a row kept
    because it *fails if a filter slips*, and only the second kind is a test.
    """
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(
            "BhavCopy_NSE_FO_0_0_0_20261116_F_0000.csv",
            (FIXTURES / "fo_bhavcopy_20261116.csv").read_text(),
        )
    assert parse_fo_pcr(buffer.getvalue()) == Decimal("0.4239")


def test_parse_fii_dii_reads_net_values() -> None:
    payload = json.loads((FIXTURES / "fiidii_20260918.json").read_text())
    rows = {row.category: row for row in parse_fii_dii(payload)}
    assert rows["fii"].net_value == Decimal("-1468.58")
    assert rows["dii"].net_value == Decimal("1019.69")
    assert rows["fii"].day == date(2026, 9, 18)


async def test_upsert_is_idempotent_and_updates(db_session: AsyncSession) -> None:
    point = SeriesPoint(
        keys.NIFTY_50,
        date(2026, 9, 11),
        Decimal("23358.90"),
        Decimal("23270.30"),
        Decimal("23392.65"),
        Decimal("23205.40"),
    )
    assert await upsert_points(db_session, [point], source="nse", clock=CLOCK) == 1
    revised = SeriesPoint(keys.NIFTY_50, date(2026, 9, 11), Decimal("23360.00"))
    assert await upsert_points(db_session, [revised], source="nse", clock=CLOCK) == 1

    stored = await load_series(db_session, [keys.NIFTY_50], date(2026, 9, 1), date(2026, 9, 30))
    assert len(stored[keys.NIFTY_50]) == 1
    assert stored[keys.NIFTY_50][0].value == Decimal("23360.000000")


async def test_upsert_points_chunks_past_the_bind_parameter_limit(
    db_session: AsyncSession,
) -> None:
    """Task 7 review, finding 1 (CRITICAL): asyncpg refuses a statement with

    more than 32,767 bind parameters. At 8 params per row, one unchunked
    `insert(...).values([...])` over all of `compute_breadth`'s output for
    ten years (about 9,900 rows) raised `InterfaceError` and `O5` never
    wrote anything. 4,096 rows (32,768 params) is the measured breaking
    point; this writes past it (4,200, well into the second chunk at
    `_BATCH = 1000`) and confirms every row lands, not just that no
    exception escapes.
    """
    base = date(2000, 1, 1)
    n = 4200
    points = [
        SeriesPoint(keys.INDIA_VIX, base + timedelta(days=i), Decimal("12.3400")) for i in range(n)
    ]
    written = await upsert_points(db_session, points, source="test", clock=CLOCK)
    assert written == n
    count = await db_session.scalar(
        select(func.count())
        .select_from(MarketSeriesPoint)
        .where(MarketSeriesPoint.series_key == keys.INDIA_VIX)
    )
    assert count == n


async def test_insert_missing_points_chunks_past_the_bind_parameter_limit(
    db_session: AsyncSession,
) -> None:
    """The insert-only half of the same fix (Task 7 review, finding 1):

    `insert_missing_points` is what `flow_history.py`/`pcr_history.py`
    pre-chunk at their own call sites, but nothing stopped a caller that
    does not from hitting the same 32,767-parameter ceiling. This calls it
    unchunked from the test's side, past the 4,095-row breaking point.
    """
    base = date(2010, 1, 1)
    n = 4200
    points = [
        SeriesPoint(keys.PCR_NIFTY, base + timedelta(days=i), Decimal("0.95")) for i in range(n)
    ]
    inserted = await insert_missing_points(db_session, points, source="test", clock=CLOCK)
    assert inserted == n
    count = await db_session.scalar(
        select(func.count())
        .select_from(MarketSeriesPoint)
        .where(MarketSeriesPoint.series_key == keys.PCR_NIFTY)
    )
    assert count == n


async def test_latest_points_returns_the_newest_row_per_key(db_session: AsyncSession) -> None:
    await upsert_points(
        db_session,
        [
            SeriesPoint(keys.INDIA_VIX, date(2026, 9, 10), Decimal("11.80")),
            SeriesPoint(keys.INDIA_VIX, date(2026, 9, 11), Decimal("12.29")),
            SeriesPoint(keys.FII_NET, date(2026, 9, 11), Decimal("-1468.58")),
        ],
        source="nse",
        clock=CLOCK,
    )
    latest = await latest_points(db_session, [keys.INDIA_VIX, keys.FII_NET, keys.PCR_NIFTY])
    assert latest[keys.INDIA_VIX].trade_date == date(2026, 9, 11)
    assert latest[keys.FII_NET].value == Decimal("-1468.580000")
    assert keys.PCR_NIFTY not in latest
