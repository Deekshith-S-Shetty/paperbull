from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.candles.ingest import ingest_day
from paperbull.market_data.candles.models import CandleDaily, QuarantinedRow
from paperbull.market_data.candles.queries import (
    Candle,
    apply_price_factors,
    average_daily_traded,
    load_candles,
)
from paperbull.market_data.corporate_actions.service import CorporateActionsService
from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.nse.parsers import parse_udiff
from paperbull.market_data.status import data_freshness
from paperbull.platform.clock import FakeClock

DEMO = Path(__file__).resolve().parents[2] / "data" / "demo"
CLOCK = FakeClock(datetime(2026, 9, 15, 13, 0, tzinfo=UTC))


# No shared instrument/candle factory exists in this test package (there is no
# tests/market_data/factories.py) -- these are minimal local stand-ins for the
# brief's `make_instrument`/`make_candle` helpers, scoped to this module.
async def make_instrument(db_session: AsyncSession, *, symbol: str, isin: str) -> Instrument:
    instrument = Instrument(
        isin=isin,
        symbol=symbol,
        name=symbol,
        series="EQ",
        symbol_as_of=date(2026, 9, 10),
        created_at=CLOCK.now(),
        updated_at=CLOCK.now(),
    )
    db_session.add(instrument)
    await db_session.flush()
    return instrument


async def make_candle(
    db_session: AsyncSession,
    instrument_id: int,
    trade_date: date,
    *,
    close: str,
    volume: int = 0,
    turnover: str = "0",
) -> CandleDaily:
    price = Decimal(close)
    candle = CandleDaily(
        instrument_id=instrument_id,
        trade_date=trade_date,
        open=price,
        high=price,
        low=price,
        close=price,
        prev_close=price,
        volume=volume,
        turnover=Decimal(turnover),
        source="test",
    )
    db_session.add(candle)
    await db_session.flush()
    return candle


def c(day: int, close: str, volume: int = 1000) -> Candle:
    price = Decimal(close)
    return Candle(date(2026, 9, day), price, price, price, price, volume, None)


def test_apply_price_factors_before_ex_date_only() -> None:
    out = apply_price_factors(
        [c(9, "1279.00"), c(11, "1257.50")], [(date(2026, 9, 11), Decimal("0.5"))]
    )
    assert out[0].close == Decimal("639.5000") and out[0].volume == 2000
    assert out[1] == c(11, "1257.50")


def test_apply_price_factors_multiplies_actions() -> None:
    factors = [(date(2026, 9, 11), Decimal("0.5")), (date(2026, 9, 10), Decimal("0.2"))]
    out = apply_price_factors([c(9, "100"), c(10, "100")], factors)
    assert out[0].close == Decimal("10.0000") and out[0].volume == 10000
    assert out[1].close == Decimal("50.0000") and out[1].volume == 2000


def test_apply_price_factors_rounds_half_up_on_ties() -> None:
    # 2469.1357 * 0.5 = 1234.56785 exactly -- a genuine tie at the 5th decimal
    # (quantized to 4dp). Python's Decimal default is ROUND_HALF_EVEN, which
    # would round the trailing 8 down to 1234.5678; this must round up
    # instead, matching the volume quantisation's ROUND_HALF_UP.
    out = apply_price_factors([c(9, "2469.1357")], [(date(2026, 9, 11), Decimal("0.5"))])
    assert out[0].close == Decimal("1234.5679")


async def _seed(session: AsyncSession) -> int:
    for day in ("20260909", "20260910", "20260911"):
        parsed = parse_udiff((DEMO / f"BhavCopy_NSE_CM_0_0_0_{day}_F_0000.csv").read_text())
        await ingest_day(session, CLOCK, parsed.rows[0].trade_date, parsed, {}, "nse_bhavcopy")
    inst = await session.scalar(select(Instrument).where(Instrument.symbol == "RELIANCE"))
    assert inst is not None
    return inst.id


def _bonus(ex: str) -> dict[str, str]:
    return {
        "symbol": "RELIANCE",
        "isin": "INE002A01018",
        "subject": "Bonus 1:1",
        "exDate": ex,
        "recDate": ex,
    }


async def test_load_candles_raw_and_adjusted(db_session: AsyncSession) -> None:
    reliance = await _seed(db_session)
    await CorporateActionsService(db_session, CLOCK).upsert_from_nse([_bonus("11-Sep-2026")])
    await db_session.commit()
    raw = await load_candles(
        db_session, CLOCK, reliance, date(2026, 9, 1), date(2026, 9, 30), adjusted=False
    )
    adj = await load_candles(
        db_session, CLOCK, reliance, date(2026, 9, 1), date(2026, 9, 30), adjusted=True
    )
    assert [x.close for x in raw] == [
        Decimal("1279.0000"),
        Decimal("1274.0000"),
        Decimal("1257.5000"),
    ]
    assert [x.close for x in adj] == [
        Decimal("639.5000"),
        Decimal("637.0000"),
        Decimal("1257.5000"),
    ]
    assert adj[0].volume == 12152819 * 2


async def test_future_actions_are_not_applied_and_range_filters(db_session: AsyncSession) -> None:
    reliance = await _seed(db_session)
    await CorporateActionsService(db_session, CLOCK).upsert_from_nse([_bonus("20-Oct-2026")])
    await db_session.commit()
    adj = await load_candles(
        db_session, CLOCK, reliance, date(2026, 9, 10), date(2026, 9, 10), adjusted=True
    )
    assert [(x.trade_date, x.close) for x in adj] == [(date(2026, 9, 10), Decimal("1274.0000"))]


async def test_data_freshness(db_session: AsyncSession) -> None:
    empty = await data_freshness(db_session, CLOCK)
    assert empty.latest_candle_date is None and empty.instruments == 0
    await _seed(db_session)
    await db_session.commit()
    fresh = await data_freshness(db_session, CLOCK)
    assert fresh.latest_candle_date == date(2026, 9, 11)
    assert (fresh.candles_on_latest_date, fresh.instruments) == (4, 4)
    assert (fresh.rejected_last_7d, fresh.flagged_last_7d) == (0, 0)


async def _quarantine(session: AsyncSession, *, kind: str, count: int) -> None:
    session.add_all(
        [
            QuarantinedRow(
                source="nse_bhavcopy",
                trade_date=date(2026, 9, 11),
                isin=f"INE{i:03d}A01011",
                kind=kind,
                reason="test row",
                payload={},
                created_at=CLOCK.now(),
            )
            for i in range(count)
        ]
    )
    await session.commit()


async def test_data_freshness_counts_quarantined_rows(db_session: AsyncSession) -> None:
    await _quarantine(db_session, kind="rejected", count=3)
    await _quarantine(db_session, kind="flagged", count=2)
    fresh = await data_freshness(db_session, CLOCK)
    assert (fresh.rejected_last_7d, fresh.flagged_last_7d) == (3, 2)


async def test_average_daily_traded_over_the_last_twenty_candles(db_session: AsyncSession) -> None:
    inst = await make_instrument(db_session, symbol="RELIANCE", isin="INE002A01018")
    # 25 candles: the newest 20 average to a known number, the oldest 5 must be ignored.
    for offset in range(25):
        await make_candle(
            db_session,
            inst.id,
            date(2026, 9, 28) - timedelta(days=offset),
            close="1250",
            volume=1_000_000 if offset < 20 else 9_999_999,
            turnover="1250000000",
        )
    stats = await average_daily_traded(db_session, inst.id, date(2026, 9, 28))
    assert stats is not None
    assert stats.days == 20
    assert stats.volume == 1_000_000
    assert stats.turnover == Decimal("1250000000.00")


async def test_average_daily_traded_reports_a_short_window_honestly(
    db_session: AsyncSession,
) -> None:
    inst = await make_instrument(db_session, symbol="NEWCO", isin="INE999Z01011")
    await make_candle(
        db_session, inst.id, date(2026, 9, 28), close="100", volume=500, turnover="50000"
    )
    stats = await average_daily_traded(db_session, inst.id, date(2026, 9, 28))
    assert stats is not None and stats.days == 1


async def test_average_daily_traded_is_none_without_candles(db_session: AsyncSession) -> None:
    inst = await make_instrument(db_session, symbol="EMPTY", isin="INE888Z01011")
    assert await average_daily_traded(db_session, inst.id, date(2026, 9, 28)) is None
