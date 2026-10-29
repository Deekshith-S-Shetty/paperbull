from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.indices import ensure_index_instrument
from paperbull.market_data.instruments.models import Instrument, InstrumentSymbolChange
from paperbull.market_data.instruments.service import InstrumentsService
from paperbull.market_data.nse.parsers import BhavRow, EquityListing, parse_equity_list, parse_udiff
from paperbull.platform.clock import FakeClock

DEMO = Path(__file__).resolve().parents[2] / "data" / "demo"
TODAY = date(2026, 9, 15)
# Every ISIN the demo fixtures carry: 3IINFOLTD (BE) and INFY/RELIANCE (EQ)
# from EQUITY_L.csv, plus AAKAAR (SM) which only the bhavcopy knows about.
ISINS = ("INE748C01038", "INE009A01021", "INE002A01018", "INE1GYP01013")


@pytest.fixture
def svc(db_session: AsyncSession) -> InstrumentsService:
    return InstrumentsService(db_session, FakeClock(datetime(2026, 9, 15, 3, 0, tzinfo=UTC)))


def listings() -> list[EquityListing]:
    return parse_equity_list((DEMO / "EQUITY_L.csv").read_text())


def udiff_rows(day: str) -> list[BhavRow]:
    return parse_udiff((DEMO / f"BhavCopy_NSE_CM_0_0_0_{day}_F_0000.csv").read_text()).rows


async def test_master_sync_creates_then_is_stable(
    svc: InstrumentsService, db_session: AsyncSession
) -> None:
    first = await svc.sync_equity_master(listings(), TODAY)
    await db_session.commit()
    assert (first.created, first.updated, first.symbol_changes) == (3, 0, 0)
    second = await svc.sync_equity_master(listings(), TODAY)
    assert (second.created, second.updated) == (0, 0)
    infy = (await svc.by_isins(["INE009A01021"]))["INE009A01021"]
    assert infy.name == "Infosys Limited" and infy.in_equity_master and not infy.is_t2t


async def test_master_sync_records_symbol_change_and_removal(
    svc: InstrumentsService, db_session: AsyncSession
) -> None:
    await svc.sync_equity_master(listings(), TODAY)
    renamed = [
        replace(item, symbol="INFOSYS") if item.symbol == "INFY" else item for item in listings()
    ]
    result = await svc.sync_equity_master(
        [x for x in renamed if x.symbol != "3IINFOLTD"], date(2026, 9, 16)
    )
    await db_session.commit()
    assert result.symbol_changes == 1 and result.removed_from_master == 1
    change = await db_session.scalar(select(InstrumentSymbolChange))
    assert change is not None and (change.old_symbol, change.new_symbol) == ("INFY", "INFOSYS")
    three_i = (await svc.by_isins(["INE748C01038"]))["INE748C01038"]
    assert three_i.in_equity_master is False and three_i.is_t2t


async def test_leaving_the_equity_master_is_what_freezes_an_instrument(
    svc: InstrumentsService, db_session: AsyncSession
) -> None:
    """§4.5's writer: the *transition* out of EQUITY_L sets `is_suspended`.

    AAKAAR is in this fixture for the false positive that matters, not for
    decoration: it is an SME listing (series SM), discovered from the
    bhavcopy, which trades every day and is never in EQUITY_L at all. Keying
    the flag on `in_equity_master` being false -- rather than on it changing
    -- would freeze it and every other bhavcopy-born instrument (476 SME
    lines and ~355 EQ-series ETFs in the real file). It is asserted unfrozen
    *after* a sync that really did freeze something, so the assertion cannot
    pass by nothing happening at all.
    """
    await svc.sync_equity_master(listings(), TODAY)
    await svc.ensure_from_bhavcopy(udiff_rows("20260911"), date(2026, 9, 11))
    await db_session.commit()
    assert not any(inst.is_suspended for inst in (await svc.by_isins(ISINS)).values())

    result = await svc.sync_equity_master(
        [x for x in listings() if x.symbol != "3IINFOLTD"], date(2026, 9, 16)
    )
    await db_session.commit()

    assert (result.removed_from_master, result.unsuspended) == (1, 0)
    by_isin = await svc.by_isins(ISINS)
    assert by_isin["INE748C01038"].is_suspended is True  # withdrawn from EQUITY_L
    assert by_isin["INE1GYP01013"].is_suspended is False  # SME: never in EQUITY_L
    assert by_isin["INE009A01021"].is_suspended is False  # still in EQUITY_L


async def test_returning_to_the_equity_master_lifts_the_freeze(
    svc: InstrumentsService, db_session: AsyncSession
) -> None:
    """A suspension that lifts must release the holding, or it is stranded.

    The same flagged-and-cleared pair `apply_surveillance` keeps for ASM/GSM.
    """
    await svc.sync_equity_master(listings(), TODAY)
    await svc.sync_equity_master(
        [x for x in listings() if x.symbol != "3IINFOLTD"], date(2026, 9, 16)
    )
    await db_session.commit()
    assert (await svc.by_isins(["INE748C01038"]))["INE748C01038"].is_suspended is True

    result = await svc.sync_equity_master(listings(), date(2026, 9, 17))
    await db_session.commit()

    assert result.unsuspended == 1
    back = (await svc.by_isins(["INE748C01038"]))["INE748C01038"]
    assert back.is_suspended is False and back.in_equity_master is True
    # A sync that changes nothing reports no clearing -- `unsuspended` counts
    # freezes actually lifted, not instruments that happen to be unfrozen.
    assert (await svc.sync_equity_master(listings(), date(2026, 9, 18))).unsuspended == 0


async def test_bhavcopy_discovers_sme_instrument(
    svc: InstrumentsService, db_session: AsyncSession
) -> None:
    ids, created = await svc.ensure_from_bhavcopy(udiff_rows("20260911"), date(2026, 9, 11))
    await db_session.commit()
    assert created == 4 and set(ids) == {
        "INE748C01038",
        "INE1GYP01013",
        "INE009A01021",
        "INE002A01018",
    }
    aakaar = await svc.get(ids["INE1GYP01013"])
    assert aakaar is not None and aakaar.is_sme and aakaar.name == "AAKAAR MEDICAL TECHNO LTD"


async def test_old_bhavcopy_never_reverts_symbol(
    svc: InstrumentsService, db_session: AsyncSession
) -> None:
    await svc.sync_equity_master(listings(), TODAY)
    old = [
        replace(r, symbol="OLDINFY") if r.symbol == "INFY" else r for r in udiff_rows("20260911")
    ]
    await svc.ensure_from_bhavcopy(old, date(2026, 9, 11))
    infy = (await svc.by_isins(["INE009A01021"]))["INE009A01021"]
    assert infy.symbol == "INFY" and infy.name == "Infosys Limited"


async def test_newer_bhavcopy_updates_series(
    svc: InstrumentsService, db_session: AsyncSession
) -> None:
    await svc.sync_equity_master(listings(), date(2026, 9, 10))
    newer = [replace(r, series="BE") if r.symbol == "INFY" else r for r in udiff_rows("20260911")]
    await svc.ensure_from_bhavcopy(newer, date(2026, 9, 11))
    infy = (await svc.by_isins(["INE009A01021"]))["INE009A01021"]
    assert infy.series == "BE" and infy.is_t2t


async def test_mark_traded_only_moves_forward(
    svc: InstrumentsService, db_session: AsyncSession
) -> None:
    ids, _ = await svc.ensure_from_bhavcopy(udiff_rows("20260911"), date(2026, 9, 11))
    reliance = ids["INE002A01018"]
    await svc.mark_traded([reliance], date(2026, 9, 11))
    await svc.mark_traded([reliance], date(2026, 9, 9))
    await db_session.commit()
    inst = await svc.get(reliance)
    assert inst is not None
    await db_session.refresh(inst)
    assert inst.last_traded_on == date(2026, 9, 11)


async def test_search_ranks_exact_then_prefix_then_name(
    svc: InstrumentsService, db_session: AsyncSession
) -> None:
    await svc.sync_equity_master(listings(), TODAY)
    await svc.ensure_from_bhavcopy(udiff_rows("20260911"), date(2026, 9, 11))
    await db_session.commit()
    assert [i.symbol for i in await svc.search("infy", 10)] == ["INFY"]
    assert [i.symbol for i in await svc.search("rel", 10)] == ["RELIANCE"]
    assert [i.symbol for i in await svc.search("limited", 10)] == ["3IINFOLTD", "INFY", "RELIANCE"]
    assert await svc.search("%", 10) == []
    assert await svc.count() == 4


async def test_search_excludes_the_index(svc: InstrumentsService, db_session: AsyncSession) -> None:
    # Global Constraint: an index must not appear in instrument search. The
    # index instrument below genuinely matches both queries exercised -- by
    # name and by its "NIFTY 50" symbol -- so removing the exclusion would
    # make this fail rather than pass by the fixture simply having no index
    # in it (the vacuity this milestone has already hit twice).
    await svc.sync_equity_master(listings(), TODAY)
    index = await ensure_index_instrument(db_session)
    await db_session.commit()

    assert index.symbol == "NIFTY 50"
    assert await svc.search("nifty", 10) == []
    assert await svc.search("50", 10) == []
    # The equity instruments it shares a connection with are unaffected.
    assert [i.symbol for i in await svc.search("infy", 10)] == ["INFY"]


def test_instrument_flags() -> None:
    assert Instrument(series="BZ").is_t2t and Instrument(series="ST").is_sme
