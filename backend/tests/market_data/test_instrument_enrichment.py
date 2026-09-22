import gzip
import json
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
import respx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.instruments.service import InstrumentsService
from paperbull.market_data.nse.parsers import parse_equity_list
from paperbull.market_data.surveillance import ASM_URL, GSM_URL, parse_asm, parse_gsm
from paperbull.market_data.upstox.instruments import (
    UPSTOX_NSE_INSTRUMENTS_URL,
    parse_instruments,
)
from paperbull.platform.clock import FakeClock

BACKEND = Path(__file__).resolve().parents[2]
DEMO = BACKEND / "data" / "demo"
FIX = BACKEND / "tests" / "fixtures"
CLOCK = FakeClock(datetime(2026, 9, 19, 3, 0, tzinfo=UTC))
TODAY = date(2026, 9, 19)


def universe_bytes() -> bytes:
    return gzip.compress((FIX / "upstox" / "nse_instruments.json").read_bytes())


def test_parse_instruments_splits_equities_and_indices() -> None:
    universe = parse_instruments(universe_bytes())
    assert set(universe.equities) == {"INE002A01018", "INE009A01021", "INE748C01038"}
    reliance = universe.equities["INE002A01018"]
    assert reliance.instrument_key == "NSE_EQ|INE002A01018"
    assert reliance.trading_symbol == "RELIANCE"
    assert reliance.tick_size_paise == 10
    assert reliance.lot_size == 1
    assert reliance.exchange_token == "2885"
    assert reliance.short_name == "Reliance Industries"
    assert universe.equities["INE748C01038"].short_name is None
    assert universe.indices["NIFTY 50"] == "NSE_INDEX|Nifty 50"
    assert universe.indices["INDIA VIX"] == "NSE_INDEX|India VIX"


def test_parse_instruments_skips_malformed_rows() -> None:
    rows = json.loads((FIX / "upstox" / "nse_instruments.json").read_text())
    # A row missing a required field (here: trading_symbol) must not abort
    # parsing the rest of the file -- the same "one bad row kills the batch"
    # failure mode M1a's review flagged in the bhavcopy parser.
    rows.append(
        {
            "segment": "NSE_EQ",
            "name": "MALFORMED ROW LTD",
            "exchange": "NSE",
            "isin": "INE999Z99999",
            "instrument_type": "EQ",
            "instrument_key": "NSE_EQ|INE999Z99999",
            "tick_size": 5.0,
        }
    )
    universe = parse_instruments(gzip.compress(json.dumps(rows).encode()))
    assert set(universe.equities) == {"INE002A01018", "INE009A01021", "INE748C01038"}
    assert "INE999Z99999" not in universe.equities


def test_parse_surveillance_payloads() -> None:
    asm = parse_asm(json.loads((FIX / "nse" / "report_asm.json").read_text()))
    assert {(f.isin, f.stage) for f in asm} == {
        ("INE748C01038", "ASM Stage I"),
        ("INE1GYP01013", "ASM Stage II"),
    }
    gsm = parse_gsm(json.loads((FIX / "nse" / "report_gsm.json").read_text()))
    assert gsm == [
        __import__(
            "paperbull.market_data.surveillance", fromlist=["SurveillanceFlag"]
        ).SurveillanceFlag("INE583L01014", "AGSTRA", "GSM LXII")
    ]


@pytest.fixture
async def seeded(db_session: AsyncSession) -> InstrumentsService:
    svc = InstrumentsService(db_session, CLOCK)
    await svc.sync_equity_master(parse_equity_list((DEMO / "EQUITY_L.csv").read_text()), TODAY)
    await db_session.flush()
    return svc


async def test_apply_upstox_fills_trading_fields(
    seeded: InstrumentsService, db_session: AsyncSession
) -> None:
    matched = await seeded.apply_upstox(parse_instruments(universe_bytes()))
    await db_session.commit()
    assert matched == 3
    reliance = (await seeded.by_isins(["INE002A01018"]))["INE002A01018"]
    assert reliance.upstox_key == "NSE_EQ|INE002A01018"
    assert reliance.tick_size_paise == 10
    assert reliance.tick_size_rupees == Decimal("0.10")
    assert reliance.exchange_token == "2885"
    assert reliance.short_name == "Reliance Industries"


async def test_apply_surveillance_sets_and_clears(
    seeded: InstrumentsService, db_session: AsyncSession
) -> None:
    asm = parse_asm(json.loads((FIX / "nse" / "report_asm.json").read_text()))
    flagged, cleared = await seeded.apply_surveillance(asm, TODAY)
    await db_session.commit()
    assert (flagged, cleared) == (1, 0)  # only 3IINFOLTD exists in the demo master
    three_i = (await seeded.by_isins(["INE748C01038"]))["INE748C01038"]
    assert three_i.surveillance == "ASM Stage I" and three_i.surveillance_as_of == TODAY

    flagged, cleared = await seeded.apply_surveillance([], date(2026, 9, 20))
    await db_session.commit()
    assert (flagged, cleared) == (0, 1)
    three_i = (await seeded.by_isins(["INE748C01038"]))["INE748C01038"]
    assert three_i.surveillance is None


@respx.mock
async def test_sync_instrument_details_job(db_session: AsyncSession, deps_with_assets) -> None:  # type: ignore[no-untyped-def]
    from paperbull.market_data.jobs import sync_instrument_details

    svc = InstrumentsService(db_session, CLOCK)
    await svc.sync_equity_master(parse_equity_list((DEMO / "EQUITY_L.csv").read_text()), TODAY)
    await db_session.flush()

    respx.get(UPSTOX_NSE_INSTRUMENTS_URL).mock(
        return_value=httpx.Response(200, content=universe_bytes())
    )
    respx.get(ASM_URL).mock(
        return_value=httpx.Response(
            200, json=json.loads((FIX / "nse" / "report_asm.json").read_text())
        )
    )
    respx.get(GSM_URL).mock(
        return_value=httpx.Response(
            200, json=json.loads((FIX / "nse" / "report_gsm.json").read_text())
        )
    )

    detail = await sync_instrument_details(db_session, deps_with_assets, TODAY)
    assert detail == "upstox_matched=3 flagged=1 cleared=0"
    stored = await db_session.scalar(select(Instrument).where(Instrument.symbol == "INFY"))
    assert stored is not None and stored.upstox_key == "NSE_EQ|INE009A01021"


@respx.mock
async def test_unrecognised_surveillance_payload_fails_instead_of_clearing(
    db_session: AsyncSession,
    deps_with_assets,  # type: ignore[no-untyped-def]
) -> None:
    """A changed ASM/GSM response must not read as "nothing is under surveillance".

    Both parsers return [] for any unexpected shape, and `apply_surveillance`
    clears everything absent from its input -- so one renamed key used to wipe
    every flag on the book and report `flagged=0 cleared=2600` as a success.
    NSE always has names under ASM/GSM, so zero from both is a broken payload.
    """
    from paperbull.market_data.jobs import sync_instrument_details

    svc = InstrumentsService(db_session, CLOCK)
    await svc.sync_equity_master(parse_equity_list((DEMO / "EQUITY_L.csv").read_text()), TODAY)
    asm = parse_asm(json.loads((FIX / "nse" / "report_asm.json").read_text()))
    await svc.apply_surveillance(asm, TODAY)
    await db_session.flush()

    respx.get(UPSTOX_NSE_INSTRUMENTS_URL).mock(
        return_value=httpx.Response(200, content=universe_bytes())
    )
    # Both reports come back in a shape the parsers do not recognise.
    respx.get(ASM_URL).mock(return_value=httpx.Response(200, json={"renamed": {"data": []}}))
    respx.get(GSM_URL).mock(return_value=httpx.Response(200, json={"renamed": []}))

    with pytest.raises(RuntimeError, match="refusing to clear surveillance"):
        await sync_instrument_details(db_session, deps_with_assets, TODAY)

    # The existing flag is untouched: the job failed, it did not clear.
    three_i = (await svc.by_isins(["INE748C01038"]))["INE748C01038"]
    assert three_i.surveillance == "ASM Stage I"
