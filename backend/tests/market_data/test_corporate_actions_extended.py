"""ISIN-successions Task 3b: NSE's ETF and SME corporate actions, and orphans by issuer.

Every fixture is built by hand. The session calendar is whatever `nse_equity`
candles exist, so each fixture adds an `MKT` filler trading on every session
it means to be one. Dates (2026):

    Nov  Mon 23, Tue 24, Wed 25, Thu 26, Fri 27, Mon 30;  Dec  Tue 1

TECHM's real bonus went ex on Mon 2026-11-30 under `INE669C01028`, while its
one listing is `INE669C01036`. The boundary tests use a mid-week ex-date (Wed
25), so the session before it is one calendar day earlier, never across a
weekend.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.config import Settings
from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.corporate_actions import history
from paperbull.market_data.corporate_actions.models import CorporateAction
from paperbull.market_data.corporate_actions.service import (
    CorporateActionsService,
    LoneLink,
    PendingAction,
    lone_links,
    normalise_records,
    plan_link,
)
from paperbull.market_data.instruments import successions as sx
from paperbull.market_data.instruments.models import Instrument, InstrumentSymbolChange
from paperbull.market_data.jobs import JobDeps, sync_corporate_actions
from paperbull.market_data.nse.http import NseHttp
from paperbull.market_data.nse.urls import corporate_actions_url
from paperbull.platform.clock import FakeClock
from paperbull.research.pit import PointInTimeData

CLOCK = FakeClock(datetime(2026, 12, 2, 3, 0, tzinfo=UTC))
NOV = {d: date(2026, 11, d) for d in (23, 24, 25, 26, 27, 30)}
DEC1 = date(2026, 12, 1)
SESSIONS = [*NOV.values(), DEC1]

TECHM_LISTING = "INE669C01036"
TECHM_FILED = "INE669C01028"  # the real filing: matches no instrument


def _settings(monkeypatch: pytest.MonkeyPatch, **flags: bool) -> None:
    monkeypatch.setattr(
        "paperbull.market_data.corporate_actions.service.get_settings",
        lambda: Settings(**flags),
    )


async def _inst(db: AsyncSession, isin: str, symbol: str) -> int:
    row = Instrument(
        isin=isin,
        symbol=symbol,
        name=f"{symbol} Ltd",
        series="EQ",
        symbol_as_of=date(2026, 1, 1),
        created_at=CLOCK.now(),
        updated_at=CLOCK.now(),
    )
    db.add(row)
    await db.flush()
    return row.id


async def _bars(
    db: AsyncSession, instrument_id: int, days: list[date], close: Decimal = Decimal("100")
) -> None:
    for day in days:
        db.add(
            CandleDaily(
                instrument_id=instrument_id,
                trade_date=day,
                open=close,
                high=close,
                low=close,
                close=close,
                prev_close=close,
                volume=1000,
                turnover=Decimal("100000.00"),
                source="test",
            )
        )
    await db.flush()


async def _market(db: AsyncSession, days: list[date] = SESSIONS) -> None:
    await _bars(db, await _inst(db, "INE999Z01019", "MKT"), days)


async def _action(
    db: AsyncSession,
    *,
    isin: str,
    symbol: str,
    ex_date: date,
    kind: str = "bonus",
    factor: Decimal | None = Decimal("0.5"),
    subject: str = "Bonus 1:1",
    instrument_id: int | None = None,
) -> int:
    row = CorporateAction(
        isin=isin,
        symbol=symbol,
        ex_date=ex_date,
        kind=kind,
        price_factor=factor,
        subject=subject,
        created_at=CLOCK.now(),
        instrument_id=instrument_id,
    )
    db.add(row)
    await db.flush()
    return row.id


async def _linked_to(db: AsyncSession, action_id: int) -> int | None:
    db.expire_all()
    row = await db.get(CorporateAction, action_id)
    assert row is not None
    return row.instrument_id


async def _techm(db: AsyncSession) -> tuple[int, int]:
    """TECHM's one listing trading every session, and its bonus filed under an older ISIN."""
    await _market(db)
    techm = await _inst(db, TECHM_LISTING, "TECHM")
    await _bars(db, techm, SESSIONS)
    action = await _action(db, isin=TECHM_FILED, symbol="TECHM", ex_date=NOV[30])
    return techm, action


# --- pass 3: the rule -----------------------------------------------------------


async def test_techm_shape_a_bonus_under_an_older_isin_links_to_the_one_listing(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    _settings(monkeypatch)
    techm, action = await _techm(db_session)

    report = await CorporateActionsService(db_session, CLOCK).link_instruments(lone=True)

    assert report.lone == [
        LoneLink(action, TECHM_FILED, "TECHM", NOV[30], "bonus", techm, TECHM_LISTING)
    ]
    assert (report.exact, report.relinked, report.still_unlinked) == (0, 0, 0)
    assert await _linked_to(db_session, action) == techm


async def test_pass_3_waits_for_extended_actions_live(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    techm, action = await _techm(db_session)
    service = CorporateActionsService(db_session, CLOCK)

    _settings(monkeypatch, extended_actions_live=False)
    off = await service.link_instruments()
    assert (off.lone, off.still_unlinked) == ([], 1)
    assert await _linked_to(db_session, action) is None

    _settings(monkeypatch, extended_actions_live=True)
    on = await service.link_instruments()
    assert [link.action_id for link in on.lone] == [action]
    assert await _linked_to(db_session, action) == techm


def test_extended_actions_live_defaults_to_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """The default is the guard: the worker reloads this tree, and the first
    mf/sme fetch and pass-3 link must wait for the reviewed `WRITE=1`."""
    monkeypatch.delenv("PAPERBULL_EXTENDED_ACTIONS_LIVE", raising=False)
    assert Settings(_env_file=None).extended_actions_live is False


async def test_an_etf_action_never_links_by_its_fund_house_prefix(
    db_session: AsyncSession,
) -> None:
    """`INF732E01` names Nippon's fund house, which runs NIFTYBEES and GOLDBEES
    alike. Same prefix, same symbol, trading: still not pass 3's (exact ISIN or
    an accepted chain only)."""
    await _market(db_session)
    niftybees = await _inst(db_session, "INF732E01011", "NIFTYBEES")
    await _bars(db_session, niftybees, SESSIONS)

    found = await lone_links(
        db_session, [PendingAction(1, "INF732E01999", "NIFTYBEES", NOV[30], "split")]
    )
    assert found == []


async def test_an_sme_record_number_links_by_symbol(db_session: AsyncSession) -> None:
    """NSE's SME feed puts a record number in `isin` (GOLDSTAR's 2023 split is
    386040). It has no issuer prefix, so the symbol and the session decide."""
    await _market(db_session)
    goldstar = await _inst(db_session, "INE405Y01013", "GOLDSTAR")
    await _bars(db_session, goldstar, SESSIONS)

    found = await lone_links(
        db_session, [PendingAction(None, "386040", "GOLDSTAR", NOV[30], "split")]
    )
    assert found == [
        LoneLink(None, "386040", "GOLDSTAR", NOV[30], "split", goldstar, "INE405Y01013")
    ]


async def test_the_same_symbol_under_another_issuer_is_never_linked(
    db_session: AsyncSession,
) -> None:
    await _market(db_session)
    other = await _inst(db_session, "INE999X01011", "TECHM")
    await _bars(db_session, other, SESSIONS)

    found = await lone_links(db_session, [PendingAction(1, TECHM_FILED, "TECHM", NOV[30], "bonus")])
    assert found == []


async def test_the_issuer_prefix_without_the_symbol_is_never_linked(
    db_session: AsyncSession,
) -> None:
    """A different security of the same issuer (another symbol) is not the listing."""
    await _market(db_session)
    sibling = await _inst(db_session, TECHM_LISTING, "TECHMPP")
    await _bars(db_session, sibling, SESSIONS)

    found = await lone_links(db_session, [PendingAction(1, TECHM_FILED, "TECHM", NOV[30], "bonus")])
    assert found == []


async def test_another_security_type_of_the_same_issuer_is_never_linked(
    db_session: AsyncSession,
) -> None:
    """The prefix is nine characters: issuer `INE669C` *and* security type
    `01`. A listing of the same issuer under security type `20` (a rights
    entitlement's shape) carrying the same symbol is another security."""
    await _market(db_session)
    await _bars(db_session, await _inst(db_session, "INE669C20019", "TECHM"), SESSIONS)

    found = await lone_links(db_session, [PendingAction(1, TECHM_FILED, "TECHM", NOV[30], "bonus")])
    assert found == []


async def test_two_listings_trading_on_the_session_before_are_ambiguous(
    db_session: AsyncSession,
) -> None:
    await _market(db_session)
    for isin in (TECHM_LISTING, "INE669C01044"):
        await _bars(db_session, await _inst(db_session, isin, "TECHM"), SESSIONS)

    found = await lone_links(db_session, [PendingAction(1, TECHM_FILED, "TECHM", NOV[30], "bonus")])
    assert found == []


@pytest.mark.parametrize(
    ("last_bar", "linked"),
    [(NOV[24], True), (NOV[23], False)],
    ids=["last bar on the session before", "last bar a session earlier"],
)
async def test_the_listing_must_trade_on_the_session_before_the_ex_date(
    db_session: AsyncSession, last_bar: date, linked: bool
) -> None:
    """Ex Wed 25: the session before is Tue 24, one calendar day earlier."""
    await _market(db_session)
    techm = await _inst(db_session, TECHM_LISTING, "TECHM")
    await _bars(db_session, techm, [day for day in SESSIONS if day <= last_bar])

    found = await lone_links(db_session, [PendingAction(1, TECHM_FILED, "TECHM", NOV[25], "bonus")])
    assert [link.instrument_id for link in found] == ([techm] if linked else [])


async def test_a_placeholder_isin_is_left_to_the_chains(db_session: AsyncSession) -> None:
    """KSHITIJPOL's 2022 split is filed under `IN0000000000`, which names no issuer."""
    await _market(db_session)
    await _bars(db_session, await _inst(db_session, "INE013801025", "KSHITIJPOL"), SESSIONS)

    found = await lone_links(
        db_session, [PendingAction(1, "IN0000000000", "KSHITIJPOL", NOV[30], "split")]
    )
    assert found == []


async def test_an_action_under_a_known_isin_is_pass_1s(db_session: AsyncSession) -> None:
    """An action whose ISIN is a listing's own is linked exactly, never moved by
    prefix and symbol, even to a live listing of the same issuer."""
    await _market(db_session)
    await _bars(db_session, await _inst(db_session, TECHM_FILED, "TECHM"), [NOV[23]])
    await _bars(db_session, await _inst(db_session, TECHM_LISTING, "TECHM"), SESSIONS)

    found = await lone_links(db_session, [PendingAction(1, TECHM_FILED, "TECHM", NOV[30], "bonus")])
    assert found == []


async def test_the_symbol_matches_through_a_symbol_change(db_session: AsyncSession) -> None:
    await _market(db_session)
    renamed = await _inst(db_session, TECHM_LISTING, "TECHMNEW")
    await _bars(db_session, renamed, SESSIONS)
    db_session.add(
        InstrumentSymbolChange(
            instrument_id=renamed, old_symbol="TECHM", new_symbol="TECHMNEW", changed_on=NOV[23]
        )
    )
    await db_session.flush()

    found = await lone_links(db_session, [PendingAction(1, TECHM_FILED, "TECHM", NOV[30], "bonus")])
    assert [link.instrument_id for link in found] == [renamed]


async def test_plan_link_previews_pass_3_exactly_without_writing(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    _settings(monkeypatch)
    techm, action = await _techm(db_session)
    await _action(db_session, isin="INE000A01999", symbol="NOBODY", ex_date=NOV[30])

    planned = await plan_link(db_session)
    assert [(link.action_id, link.instrument_id) for link in planned.lone] == [(action, techm)]
    assert planned.still_unlinked == 1
    assert await _linked_to(db_session, action) is None

    done = await CorporateActionsService(db_session, CLOCK).link_instruments(lone=True)
    assert done.lone == planned.lone
    assert done.still_unlinked == planned.still_unlinked


# --- the upsert keeps a link that NSE's re-send cannot see -------------------


def _nse(isin: str, symbol: str, ex: str, subject: str = "Bonus 1:1") -> dict[str, Any]:
    return {"isin": isin, "symbol": symbol, "exDate": ex, "recDate": ex, "subject": subject}


async def test_a_resent_record_keeps_its_lone_link(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """NSE re-sends every row for about a month. Before Task 3b the re-send set
    `instrument_id` back to NULL every 07:30, so with pass 3 off a link made by
    the reviewed first write was lost the next morning."""
    _settings(monkeypatch)
    await _market(db_session)
    techm = await _inst(db_session, TECHM_LISTING, "TECHM")
    await _bars(db_session, techm, SESSIONS)
    service = CorporateActionsService(db_session, CLOCK)
    await service.upsert_from_nse([_nse(TECHM_FILED, "TECHM", "30-Nov-2026")])
    await service.link_instruments(lone=True)

    await service.upsert_from_nse([_nse(TECHM_FILED, "TECHM", "30-Nov-2026")])

    linked = await db_session.scalar(
        select(CorporateAction.instrument_id).where(CorporateAction.isin == TECHM_FILED)
    )
    assert linked == techm


async def test_a_resent_record_still_takes_an_exact_match(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    _settings(monkeypatch)
    await _market(db_session)
    techm = await _inst(db_session, TECHM_LISTING, "TECHM")
    await _bars(db_session, techm, SESSIONS)
    service = CorporateActionsService(db_session, CLOCK)
    await service.upsert_from_nse([_nse(TECHM_FILED, "TECHM", "30-Nov-2026")])
    await service.link_instruments(lone=True)
    exact = await _inst(db_session, TECHM_FILED, "TECHM")

    await service.upsert_from_nse([_nse(TECHM_FILED, "TECHM", "30-Nov-2026")])

    linked = await db_session.scalar(
        select(CorporateAction.instrument_id).where(CorporateAction.isin == TECHM_FILED)
    )
    assert linked == exact


async def test_an_sme_record_resent_under_a_new_number_updates_the_stored_row(
    db_session: AsyncSession,
) -> None:
    """Renumbered, the re-send would otherwise be a second row: the split twice."""
    service = CorporateActionsService(db_session, CLOCK)
    subject = "FACE VALUE SPLIT (SUB-DIVISION) - FROM RS 10/- PER SHARE TO RE 1/- PER SHARE"
    await service.upsert_from_nse([_nse("386040", "GOLDSTAR", "20-Jan-2023", subject)])

    await service.upsert_from_nse([_nse("999999", "GOLDSTAR", "20-Jan-2023", subject)])

    rows = (await db_session.execute(select(CorporateAction.isin, CorporateAction.symbol))).all()
    assert [tuple(row) for row in rows] == [("386040", "GOLDSTAR")]


HECPROJECT_AGM = "ANNUAL GENERAL MEETING/DIVIDEND RE 1 PER SHARE"
HECPROJECT_SPLIT = "FACE VALUE SPLIT (SUB-DIVISION) - FROM RS 10/- PER SHARE TO RS 2/- PER SHARE"


async def test_an_sme_record_sent_twice_in_one_batch_is_one_row(db_session: AsyncSession) -> None:
    """HECPROJECT, ex 2018-09-19: one `sme` response carried the same record as
    287057 and 287122. Neither is stored yet, so only the batch can collapse it."""
    service = CorporateActionsService(db_session, CLOCK)
    stored = await service.upsert_from_nse(
        [
            _nse("287122", "HECPROJECT", "19-Sep-2018", HECPROJECT_AGM),
            _nse("287057", "HECPROJECT", "19-Sep-2018", HECPROJECT_AGM),
        ]
    )

    assert stored == 1
    rows = (await db_session.execute(select(CorporateAction.isin, CorporateAction.kind))).all()
    assert [tuple(row) for row in rows] == [("287057", "dividend")]


async def test_a_split_sent_twice_in_one_batch_is_applied_once(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same shape with a split subject: two rows would be two 0.2 factors
    on one ex-date, a 0.04 scaling."""
    _settings(monkeypatch)
    await _market(db_session)
    hec = await _inst(db_session, "INE00RV01015", "HECPROJECT")
    await _bars(db_session, hec, SESSIONS)
    service = CorporateActionsService(db_session, CLOCK)
    records = [
        _nse("287122", "HECPROJECT", "25-Nov-2026", HECPROJECT_SPLIT),
        _nse("287057", "HECPROJECT", "25-Nov-2026", HECPROJECT_SPLIT),
    ]

    await service.upsert_from_nse(records)
    await service.link_instruments(lone=True)

    assert await service.price_factors(hec) == [(NOV[25], Decimal("0.2000000000"))]
    # The dry run reads the same normalisation, so it counts one row too.
    assert len(normalise_records(records, CLOCK.now())) == 1


async def test_another_sme_record_of_the_same_symbol_is_its_own_row(
    db_session: AsyncSession,
) -> None:
    """GOLDSTAR's bonus and split share a symbol and an ex-date, not a subject."""
    service = CorporateActionsService(db_session, CLOCK)
    await service.upsert_from_nse(
        [
            _nse("386040", "GOLDSTAR", "20-Jan-2023", "FACE VALUE SPLIT FROM RS 10/- TO RE 1/-"),
            _nse("386046", "GOLDSTAR", "20-Jan-2023", "BONUS 4:5"),
        ]
    )
    await service.upsert_from_nse([_nse("386046", "GOLDSTAR", "20-Jan-2023", "BONUS 4:5")])

    isins = await db_session.scalars(select(CorporateAction.isin).order_by(CorporateAction.isin))
    assert list(isins) == ["386040", "386046"]


# --- RULING 1: a newly ingested action covers a reviewed switch factor --------
#
# An ETF unit split ex on the switch day (NIFTYBETA's shape, ex 2023-09-25):
# the old listing trades 23-25 Nov at 100, the new one 26 Nov onwards at 10.
# Same symbol, different fund-house prefix, so only the reviewed file pairs
# them, with factor 0.1. Then the ETF feed's own record arrives.

ETF_OLD = "INF732E01011"
ETF_NEW = "INF204KB14I2"


async def _etf_switch(db: AsyncSession) -> tuple[int, int]:
    await _market(db)
    old = await _inst(db, ETF_OLD, "NIFTYBEES")
    await _bars(db, old, [NOV[23], NOV[24], NOV[25]])
    new = await _inst(db, ETF_NEW, "NIFTYBEES")
    await _bars(db, new, [NOV[26], NOV[27], NOV[30]], close=Decimal("10"))
    return old, new


_REVIEWED = """\
successions:
  - predecessor_isin: {old}
    successor_isin: {new}
    effective_date: {effective}
    factor: "0.1"
    evidence: "NSE index=mf: unit split From Rs 10/- To Rs 1/-"
{extra}"""


def _reviewed_file(tmp_path: Path, old: str, new: str, effective: date, extra: str = "") -> Path:
    path = tmp_path / "reviewed.yaml"
    path.write_text(_REVIEWED.format(old=old, new=new, effective=effective, extra=extra))
    return path


async def _closes(db: AsyncSession, instrument_id: int, as_of: date) -> list[Decimal]:
    return [bar.close for bar in await PointInTimeData(db, as_of).candles(instrument_id, 6)]


async def test_an_ingested_etf_split_clears_the_reviewed_factor_and_scales_once(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    old, new = await _etf_switch(db_session)
    path = _reviewed_file(tmp_path, ETF_OLD, ETF_NEW, NOV[26])
    reviewed = sx.load_reviewed(path)
    await sx.store(db_session, await sx.scan(db_session, reviewed), clock=CLOCK)
    await db_session.commit()
    # Before: the reviewed factor alone scales the old listing's 100s to 10s.
    before = await _closes(db_session, new, NOV[30])
    assert before == [Decimal("10.0000")] * 6

    stored = await CorporateActionsService(db_session, CLOCK).upsert_from_nse(
        [
            _nse(
                ETF_OLD,
                "NIFTYBEES",
                "26-Nov-2026",
                " Face Value Split (Sub-Division) - From Rs 10/- To Rs 1/-",
            )
        ]
    )
    assert stored == 1
    await db_session.commit()

    # The dry run lists the clash and plans the clear; it writes nothing.
    dry = await sx.run_successions(db_session, clock=CLOCK, write=False, reviewed_path=path)
    assert len(dry.scan.conflicts) == 1
    assert "reviewed factor 0.1 refused" in dry.scan.conflicts[0]
    assert dry.plan is not None
    assert [(c.kind, c.predecessor_id, c.successor_id) for c in dry.plan] == [("clear", old, new)]
    assert any("reviewed factor 0.1 refused" in line for line in sx.render(dry))

    report = await sx.store(db_session, await sx.scan(db_session, reviewed), clock=CLOCK)
    await db_session.commit()
    assert report.cleared == 1

    # After: the action alone scales them. Twice would read 1.0000.
    assert await _closes(db_session, new, NOV[30]) == [Decimal("10.0000")] * 6


async def test_an_ingested_sme_split_in_a_reviewed_gap_links_by_symbol_and_scales_once(
    db_session: AsyncSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SECL's shape: an SME split ex on a session neither listing traded (Wed
    25), its record number in `isin`. Pass 3 links it to the listing trading
    on Tue 24; the scan finds it by symbol and clears the reviewed factor."""
    _settings(monkeypatch)
    await _market(db_session)
    old = await _inst(db_session, "INE00Y701018", "SECL")
    await _bars(db_session, old, [NOV[23], NOV[24]])
    new = await _inst(db_session, "INE00Y701026", "SECL")
    await _bars(db_session, new, [NOV[26], NOV[27], NOV[30]], close=Decimal("10"))
    path = _reviewed_file(
        tmp_path,
        "INE00Y701018",
        "INE00Y701026",
        NOV[26],
        extra='    gap_reason: "the ex-date, Nov 25, had no trade"\n',
    )
    reviewed = sx.load_reviewed(path)
    await sx.store(db_session, await sx.scan(db_session, reviewed), clock=CLOCK)

    service = CorporateActionsService(db_session, CLOCK)
    await service.upsert_from_nse(
        [
            _nse(
                "389678",
                "SECL",
                "25-Nov-2026",
                "FACE VALUE SPLIT (SUB-DIVISION) - FROM RS 10/- PER SHARE TO Re 1/- PER SHARE",
            )
        ]
    )
    linked = await service.link_instruments(lone=True)
    assert [(link.isin, link.instrument_id) for link in linked.lone] == [("389678", old)]

    report = await sx.store(db_session, await sx.scan(db_session, reviewed), clock=CLOCK)
    await db_session.commit()
    assert report.cleared == 1
    assert await _closes(db_session, new, NOV[30]) == [Decimal("10.0000")] * 5


# --- the nightly job ---------------------------------------------------------


@pytest.fixture
async def deps(tmp_path: Path) -> Any:
    async with (
        NseHttp(tmp_path / "nse", min_interval=0.0) as http,
        NseHttp(tmp_path / "assets", min_interval=0.0) as assets,
    ):
        yield JobDeps(http=http, clock=CLOCK, assets=assets)


JOB_DAY = date(2026, 12, 2)
WINDOW = (date(2026, 11, 2), date(2027, 3, 2))


def _job_settings(monkeypatch: pytest.MonkeyPatch, live: bool) -> None:
    monkeypatch.setattr(
        "paperbull.market_data.jobs.get_settings",
        lambda: Settings(extended_actions_live=live),
    )


@respx.mock
async def test_the_nightly_sync_fetches_etf_and_sme_once_live(
    db_session: AsyncSession, deps: JobDeps, monkeypatch: pytest.MonkeyPatch
) -> None:
    _job_settings(monkeypatch, True)
    calls: list[str] = []

    def answer(payload: list[dict[str, Any]]) -> Any:
        def respond(request: httpx.Request) -> httpx.Response:
            calls.append(request.url.params["index"])
            return httpx.Response(200, json=payload)

        return respond

    respx.get(corporate_actions_url(*WINDOW)).mock(side_effect=answer([]))
    respx.get(corporate_actions_url(*WINDOW, "mf")).mock(
        side_effect=answer([_nse(ETF_OLD, "NIFTYBEES", "26-Nov-2026", "From Rs 10/- To Rs 1/-")])
    )
    respx.get(corporate_actions_url(*WINDOW, "sme")).mock(
        side_effect=answer([_nse("389678", "SECL", "25-Nov-2026", "BONUS 1:1")])
    )

    detail = await sync_corporate_actions(db_session, deps, JOB_DAY)

    assert detail == "actions=0 mf=1 sme=1 relinked=0"
    assert calls == ["equities", "mf", "sme"]
    assert await db_session.scalar(select(func.count()).select_from(CorporateAction)) == 2


@respx.mock
async def test_a_failed_etf_feed_keeps_the_equities(
    db_session: AsyncSession, deps: JobDeps, monkeypatch: pytest.MonkeyPatch
) -> None:
    _job_settings(monkeypatch, True)
    respx.get(corporate_actions_url(*WINDOW)).mock(
        return_value=httpx.Response(200, json=[_nse(TECHM_LISTING, "TECHM", "30-Nov-2026")])
    )
    respx.get(corporate_actions_url(*WINDOW, "mf")).mock(
        return_value=httpx.Response(200, json={"error": "maintenance"})
    )
    respx.get(corporate_actions_url(*WINDOW, "sme")).mock(return_value=httpx.Response(200, json=[]))

    detail = await sync_corporate_actions(db_session, deps, JOB_DAY)

    assert detail == "actions=1 mf=failed sme=0 relinked=0"
    assert await db_session.scalar(select(func.count()).select_from(CorporateAction)) == 1


@respx.mock
async def test_the_nightly_sync_asks_only_for_equities_until_live(
    db_session: AsyncSession, deps: JobDeps, monkeypatch: pytest.MonkeyPatch
) -> None:
    _job_settings(monkeypatch, False)
    equities = respx.get(corporate_actions_url(*WINDOW)).mock(
        return_value=httpx.Response(200, json=[])
    )
    # Registered so that a request would be counted rather than raised.
    extended = respx.get(url__regex=r".*index=(mf|sme).*").mock(
        return_value=httpx.Response(200, json=[])
    )

    assert await sync_corporate_actions(db_session, deps, JOB_DAY) == (
        "actions=0 mf=off sme=off relinked=0"
    )
    assert (equities.call_count, extended.call_count) == (1, 0)


# --- the history command -------------------------------------------------------


def test_yearly_windows_are_the_backfills() -> None:
    assert history.yearly_windows(date(2016, 11, 1), date(2018, 3, 15)) == [
        (date(2016, 11, 1), date(2016, 12, 31)),
        (date(2017, 1, 1), date(2017, 12, 31)),
        (date(2018, 1, 1), date(2018, 3, 15)),
    ]


@respx.mock
async def test_fetch_walks_each_feed_window_by_window(tmp_path: Path) -> None:
    seen: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(f"{request.url.params['index']} {request.url.params['from_date']}")
        return httpx.Response(200, json=[{"n": len(seen)}])

    respx.get(url__regex=r".*corporates-corporateActions.*").mock(side_effect=respond)
    async with NseHttp(tmp_path, min_interval=0.0) as http:
        fetched = await history.fetch(http, date(2016, 11, 1), date(2017, 2, 28), ("mf", "sme"))

    assert seen == ["mf 01-11-2016", "mf 01-01-2017", "sme 01-11-2016", "sme 01-01-2017"]
    assert fetched == {"mf": [{"n": 1}, {"n": 2}], "sme": [{"n": 3}, {"n": 4}]}


@respx.mock
async def test_fetch_refuses_a_payload_that_is_not_a_list(tmp_path: Path) -> None:
    respx.get(url__regex=r".*corporates-corporateActions.*").mock(
        return_value=httpx.Response(200, json={"error": "blocked"})
    )
    async with NseHttp(tmp_path, min_interval=0.0) as http:
        with pytest.raises(ValueError, match="unexpected mf corporate actions payload"):
            await history.fetch(http, date(2019, 12, 1), date(2019, 12, 31), ("mf",))


def _fetched() -> dict[str, list[dict[str, Any]]]:
    """One ETF unit split under a known ISIN, one SME split under a record number."""
    return {
        "mf": [
            _nse(ETF_OLD, "NIFTYBEES", "25-Nov-2026", "From Rs 10/- To Rs 1/-"),
            _nse(ETF_OLD, "NIFTYBEES", "25-Nov-2026", " From Rs 10/-  To Rs 1/-"),  # BL series
        ],
        "sme": [
            _nse("386040", "GOLDSTAR", "27-Nov-2026", "FACE VALUE SPLIT FROM RS 10/- TO RE 1/-")
        ],
    }


async def _history_fixture(db: AsyncSession) -> tuple[int, int, int, int]:
    techm, action = await _techm(db)
    niftybees = await _inst(db, ETF_OLD, "NIFTYBEES")
    await _bars(db, niftybees, SESSIONS)
    goldstar = await _inst(db, "INE405Y01013", "GOLDSTAR")
    await _bars(db, goldstar, SESSIONS)
    return techm, action, niftybees, goldstar


async def test_the_history_dry_run_previews_every_pass_and_writes_nothing(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    from tests.trading.test_ledger import make_portfolio
    from tests.trading.test_schema import make_holding

    techm, action, _niftybees, goldstar = await _history_fixture(db_session)
    owner = (await make_portfolio(db_session, "techm-holder@example.com")).id
    # No fill behind it, so the fills log cannot date it: the late sweep visits it.
    await make_holding(db_session, owner, techm)
    await db_session.commit()
    empty = tmp_path / "reviewed.yaml"
    empty.write_text("successions: []\n")

    report = await history.preview(db_session, _fetched(), clock=CLOCK, reviewed_path=empty)

    assert report.fetched == {"mf": 2, "sme": 1}
    assert (report.new, report.existing, report.exact) == (2, 0, 1)
    assert [(link.action_id, link.symbol, link.instrument_id) for link in report.lone] == [
        (None, "GOLDSTAR", goldstar),
        (action, "TECHM", techm),
    ]
    assert report.conflicts == []
    assert [(e.symbol, e.visited, e.latecomers) for e in report.exposure] == [
        ("TECHM", (owner,), ())
    ]
    assert await db_session.scalar(select(func.count()).select_from(CorporateAction)) == 1
    assert await _linked_to(db_session, action) is None
    lines = history.render(report)
    assert "mf: 2 records, 1 stored after de-duplication (0 without an ex-date; split 1)" in lines
    assert "would insert 2 new rows; 0 already stored" in lines
    assert "would link to a lone listing (pass 3): 2" in lines
    assert "-- due actions the next 08:45 sweep would apply to a portfolio: 1" in lines


async def test_the_history_dry_run_lists_the_reviewed_factor_a_new_action_would_refuse(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    await _etf_switch(db_session)
    await db_session.commit()
    path = _reviewed_file(tmp_path, ETF_OLD, ETF_NEW, NOV[26])
    fetched = {"mf": [_nse(ETF_OLD, "NIFTYBEES", "26-Nov-2026", "From Rs 10/- To Rs 1/-")]}

    report = await history.preview(db_session, fetched, clock=CLOCK, reviewed_path=path)

    assert report.conflicts == [
        f"{ETF_OLD} -> {ETF_NEW}: reviewed factor 0.1 refused: split NIFTYBEES {ETF_OLD} "
        "ex 2026-11-26 already covers the switch (S-F)"
    ]


async def test_the_history_write_stores_and_links_with_the_flags_off(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    _settings(monkeypatch, extended_actions_live=False, successions_live=False)
    techm, _action, niftybees, goldstar = await _history_fixture(db_session)
    await db_session.commit()

    report = await history.write(db_session, _fetched(), clock=CLOCK)

    assert report.stored == 2
    assert report.linked is not None
    assert (report.linked.exact, len(report.linked.lone), report.linked.still_unlinked) == (
        0,
        2,
        0,
    )
    rows = (
        await db_session.execute(
            select(
                CorporateAction.symbol, CorporateAction.instrument_id, CorporateAction.price_factor
            ).order_by(CorporateAction.symbol)
        )
    ).all()
    assert [tuple(row) for row in rows] == [
        ("GOLDSTAR", goldstar, Decimal("0.1000000000")),
        ("NIFTYBEES", niftybees, Decimal("0.1000000000")),
        ("TECHM", techm, Decimal("0.5000000000")),
    ]
    assert any(line.startswith("linked: exact 0, relinked 0") for line in history.render(report))


async def test_the_history_dry_run_sends_an_exactly_linked_due_action_to_the_sweep(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    """An ETF split under the held listing's own ISIN is linked at insert, so
    it is due at the next 08:45 the moment it is stored; one dated after
    today is not yet."""
    from tests.trading.test_ledger import make_portfolio
    from tests.trading.test_schema import make_holding

    await _market(db_session)
    niftybees = await _inst(db_session, ETF_OLD, "NIFTYBEES")
    await _bars(db_session, niftybees, SESSIONS)
    owner = (await make_portfolio(db_session, "etf-holder@example.com")).id
    await make_holding(db_session, owner, niftybees)
    await db_session.commit()
    empty = tmp_path / "reviewed.yaml"
    empty.write_text("successions: []\n")
    fetched = {
        "mf": [
            _nse(ETF_OLD, "NIFTYBEES", "25-Nov-2026", "From Rs 10/- To Rs 1/-"),
            _nse(ETF_OLD, "NIFTYBEES", "10-Dec-2026", "Dividend - Rs 2 Per Unit"),
        ]
    }

    report = await history.preview(db_session, fetched, clock=CLOCK, reviewed_path=empty)

    assert report.exact == 2
    assert [(e.kind, e.ex_date, e.visited) for e in report.exposure] == [
        ("split", NOV[25], (owner,))
    ]
