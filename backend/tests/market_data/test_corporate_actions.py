import json
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.config import Settings
from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.corporate_actions.models import CorporateAction
from paperbull.market_data.corporate_actions.parser import ActionKind, ParsedAction, parse_subject
from paperbull.market_data.corporate_actions.service import CorporateActionsService, plan_link
from paperbull.market_data.instruments.models import (
    Instrument,
    InstrumentSuccession,
    InstrumentSymbolChange,
)
from paperbull.platform.clock import FakeClock

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "nse" / "corporate_actions.json"


def _live(monkeypatch: pytest.MonkeyPatch) -> None:
    """M-4, controller RULING: pass 2 runs only once `successions_live` is on.

    `plan_link` is never gated (it is a preview, not a write), but
    `link_instruments` is -- the same gate `jobs.py` puts on detection. Every
    test exercising pass 2 through the real `link_instruments` must turn
    this on explicitly; the default (off) is covered by its own tests.
    """
    monkeypatch.setattr(
        "paperbull.market_data.corporate_actions.service.get_settings",
        lambda: Settings(successions_live=True),
    )


CLOCK = FakeClock(datetime(2026, 9, 15, 3, 0, tzinfo=UTC))


@pytest.mark.parametrize(
    ("subject", "expected"),
    [
        ("Bonus 2:1", ParsedAction(ActionKind.BONUS, Decimal(1) / Decimal(3), None)),
        ("Bonus 1:1", ParsedAction(ActionKind.BONUS, Decimal("0.5"), None)),
        (
            "Face Value Split (Sub-Division) - From Rs 10/- Per Share To Rs 2/- Per Share",
            ParsedAction(ActionKind.SPLIT, Decimal("0.2"), None),
        ),
        (
            "Face Value Split (Sub-Division) - From Rs 10/- Per Share To Re 1/- Per Share",
            ParsedAction(ActionKind.SPLIT, Decimal("0.1"), None),
        ),
        (
            "Sub-Division of Equity Shares From Rs 10/- Per Share To Rs 2/- Per Share",
            ParsedAction(ActionKind.SPLIT, Decimal("0.2"), None),
        ),
        (
            "Consolidation Of Equity Shares From Re 1/- Per Share To Rs 10/- Per Share",
            ParsedAction(ActionKind.SPLIT, Decimal("10"), None),
        ),
        ("Dividend - Rs 12 Per Share", ParsedAction(ActionKind.DIVIDEND, None, Decimal("12"))),
        (
            "Interim Dividend - Rs  3 Per Share",
            ParsedAction(ActionKind.DIVIDEND, None, Decimal("3")),
        ),
        ("Dividend - Re 0.50 Per Share", ParsedAction(ActionKind.DIVIDEND, None, Decimal("0.50"))),
        (
            "Annual General Meeting/ Final Dividend - Rs 7/- + Special Dividend -Rs 3/- Per Share",
            ParsedAction(ActionKind.DIVIDEND, None, Decimal("10")),
        ),
        (
            "Final Dividend Rs 6/- Plus Special Dividend Rs 4/- Per Share",
            ParsedAction(ActionKind.DIVIDEND, None, Decimal("10")),
        ),
        ("Scheme Of Arrangement - Bonus Ncrps 4:1", ParsedAction(ActionKind.OTHER, None, None)),
        ("Annual General Meeting", ParsedAction(ActionKind.OTHER, None, None)),
        ("Rights 1:5 @ Premium Rs 100/-", ParsedAction(ActionKind.OTHER, None, None)),
        (
            "Bonus 1:2 - Purpose Revised",
            ParsedAction(ActionKind.BONUS, Decimal(2) / Decimal(3), None),
        ),
        # "Bonus" is not immediately followed by whitespace + digits here ("Issue" intervenes),
        # so the bonus pattern does not match and this falls through to OTHER.
        ("Bonus Issue 1:1", ParsedAction(ActionKind.OTHER, None, None)),
        ("Scheme Of Arrangement - Bonus Ncrps 3:1", ParsedAction(ActionKind.OTHER, None, None)),
        (
            "Reduction Of Capital From Rs 10/- Per Share To Rs 5/- Per Share",
            ParsedAction(ActionKind.OTHER, None, None),
        ),
        (
            "Capital Reduction From Rs 10/- Per Share To Re 1/- Per Share",
            ParsedAction(ActionKind.OTHER, None, None),
        ),
        # Task 3b: NSE's ETF feed (`index=mf`) and SME feed, verbatim after
        # whitespace normalisation. NIFTYBEES and GOLDBEES, ex 2019-12-19:
        (
            "Face Value Split (Sub-Division) - From Rs 10/- To Rs 1/-",
            ParsedAction(ActionKind.SPLIT, Decimal("0.1"), None),
        ),
        (
            "Face Value Split (Sub-Division) - From Rs 100/- To Rs 1/-",
            ParsedAction(ActionKind.SPLIT, Decimal("0.01"), None),
        ),
        (
            "Face Value Split (Sub-Division) - From Rs 10/- Per Unit To Re 1/- Per Unit",
            ParsedAction(ActionKind.SPLIT, Decimal("0.1"), None),
        ),
        # PSRAJ (SME), ex 2026-07-24: no space between "RS" and the amount.
        (
            "FACE VALUE SPLIT (SUB-DIVISION) - FROM RS10/- PER SHARE TO RS 2/- PER SHARE",
            ParsedAction(ActionKind.SPLIT, Decimal("0.2"), None),
        ),
        # GOLDSTAR (SME), ex 2023-01-20.
        ("BONUS 4:5", ParsedAction(ActionKind.BONUS, Decimal(5) / Decimal(9), None)),
        ("RIGHTS 1:1", ParsedAction(ActionKind.OTHER, None, None)),
    ],
)
def test_parse_subject(subject: str, expected: ParsedAction) -> None:
    assert parse_subject(subject) == expected


def records() -> list[dict[str, Any]]:
    data: list[dict[str, Any]] = json.loads(FIXTURE.read_text())
    return data


async def test_upsert_is_idempotent(db_session: AsyncSession) -> None:
    svc = CorporateActionsService(db_session, CLOCK)
    assert await svc.upsert_from_nse(records()) == 5
    assert await svc.upsert_from_nse(records()) == 5
    await db_session.commit()
    total = await db_session.scalar(select(func.count()).select_from(CorporateAction))
    assert total == 5
    tcc = await db_session.scalar(select(CorporateAction).where(CorporateAction.symbol == "TCC"))
    assert tcc is not None
    assert (tcc.kind, tcc.price_factor, tcc.ex_date) == ("split", Decimal("0.2"), date(2026, 9, 4))


async def test_skips_records_without_isin_or_ex_date(db_session: AsyncSession) -> None:
    svc = CorporateActionsService(db_session, CLOCK)
    bad = [{**records()[0], "isin": ""}, {**records()[1], "exDate": "-"}]
    assert await svc.upsert_from_nse(bad) == 0


async def test_links_instruments_and_returns_price_factors(db_session: AsyncSession) -> None:
    svc = CorporateActionsService(db_session, CLOCK)
    await svc.upsert_from_nse(records())
    inst = Instrument(
        isin="INE127I01024",
        symbol="GOODLUCK",
        name="Goodluck India Limited",
        series="EQ",
        symbol_as_of=date(2026, 9, 15),
        created_at=CLOCK.now(),
        updated_at=CLOCK.now(),
    )
    db_session.add(inst)
    await db_session.flush()
    report = await svc.link_instruments()
    assert (report.exact, report.relinked, report.still_unlinked) == (1, 0, 4)
    await db_session.commit()
    factors = await svc.price_factors(inst.id)
    assert len(factors) == 1
    assert factors[0][0] == date(2026, 8, 21)
    assert factors[0][1].quantize(Decimal("0.0000000001")) == Decimal("0.3333333333")


async def test_duplicate_series_records_collapse_to_one_row(db_session: AsyncSession) -> None:
    # NSE returns one corporate-action record per (symbol, series). A company
    # listed in both EQ and BE yields two records with the same isin/exDate and
    # a subject that differs only in incidental whitespace -- both must collapse
    # to a single stored row instead of tripping Postgres's cardinality_violation
    # for a multi-row ON CONFLICT hitting the same target twice.
    base = records()[3]  # TRANSRAILL, subject "Interim Dividend - Rs  3 Per Share"
    dupe = [
        {**base, "series": "EQ"},
        {**base, "series": "BE", "subject": "Interim Dividend - Rs 3 Per Share"},
    ]
    svc = CorporateActionsService(db_session, CLOCK)
    assert await svc.upsert_from_nse(dupe) == 1
    await db_session.commit()
    total = await db_session.scalar(select(func.count()).select_from(CorporateAction))
    assert total == 1


async def test_a_new_corporate_action_has_not_been_applied_yet(db_session: AsyncSession) -> None:
    # §3.4: "Corporate actions (applied once, tracked by `applied_at`)" --
    # this is the idempotency column the rest of M2e relies on. A freshly
    # stored action, built directly rather than through the NSE parse path
    # (irrelevant to a column default), must start unapplied.
    action = CorporateAction(
        isin="INE000A01999",
        symbol="TCC",
        ex_date=date(2026, 9, 4),
        kind="split",
        price_factor=Decimal("0.2"),
        subject="Face Value Split (Sub-Division) - From Rs 10/- Per Share To Rs 2/- Per Share",
        created_at=CLOCK.now(),
    )
    db_session.add(action)
    await db_session.flush()
    assert action.applied_at is None


async def test_upsert_links_known_instruments_immediately(db_session: AsyncSession) -> None:
    db_session.add(
        Instrument(
            isin="INE090A01013",
            symbol="ICICIBANK",
            name="ICICI Bank Limited",
            series="EQ",
            symbol_as_of=date(2026, 9, 15),
            created_at=CLOCK.now(),
            updated_at=CLOCK.now(),
        )
    )
    await db_session.flush()
    svc = CorporateActionsService(db_session, CLOCK)
    await svc.upsert_from_nse(records())
    icici = await db_session.scalar(
        select(CorporateAction).where(CorporateAction.symbol == "ICICIBANK")
    )
    assert icici is not None and icici.instrument_id is not None
    assert icici.dividend_amount == Decimal("12")


# --- Task 2: the linker follows successions (S-C) -----------------------------
#
# A chain: `OLD` ("HDFCBANK") trades 6-8 Jan 2025; its successor `NEW`, same
# symbol, 9-17 Jan. An accepted (`status='active'`) succession row -- exactly
# what Task 1's `store` would have written -- is seeded directly, because
# pass 2 reads only `instrument_successions`, never a fresh symbol match
# (the Task 2 trap). The real corporate action is filed under `THIRD`, an
# ISIN matching no instrument: `action_matches_chain` must find it by symbol
# (and, for an `INE` chain, by the shared 9-character prefix) alone.

OLD_ISIN = "INE040A01026"
NEW_ISIN = "INE040A01034"
THIRD_ISIN = "INE040A01018"  # the real filing: matches no instrument's own ISIN

D = {n: date(2025, 1, n) for n in (6, 7, 8, 9, 10, 13, 14, 15, 16, 17)}


async def _inst(db: AsyncSession, isin: str, symbol: str) -> int:
    row = Instrument(
        isin=isin,
        symbol=symbol,
        name=f"{symbol} Ltd",
        series="EQ",
        symbol_as_of=date(2025, 1, 1),
        created_at=CLOCK.now(),
        updated_at=CLOCK.now(),
    )
    db.add(row)
    await db.flush()
    return row.id


async def _bar(db: AsyncSession, instrument_id: int, day: date) -> None:
    db.add(
        CandleDaily(
            instrument_id=instrument_id,
            trade_date=day,
            open=Decimal("100"),
            high=Decimal("100"),
            low=Decimal("100"),
            close=Decimal("100"),
            prev_close=Decimal("100"),
            volume=1000,
            turnover=Decimal("100000.00"),
            source="test",
        )
    )


async def _succession(
    db: AsyncSession, predecessor_id: int, successor_id: int, effective_date: date
) -> None:
    db.add(
        InstrumentSuccession(
            predecessor_id=predecessor_id,
            successor_id=successor_id,
            effective_date=effective_date,
            rule="auto",
            status="active",
            price_factor=None,
            evidence="test: accepted succession",
            detected_at=CLOCK.now(),
        )
    )
    await db.flush()


async def _chain(db: AsyncSession) -> tuple[int, int]:
    old = await _inst(db, OLD_ISIN, "HDFCBANK")
    for day in (D[6], D[7], D[8]):
        await _bar(db, old, day)
    new = await _inst(db, NEW_ISIN, "HDFCBANK")
    for day in (D[9], D[10], D[13], D[14], D[15], D[16], D[17]):
        await _bar(db, new, day)
    await _succession(db, old, new, D[9])
    return old, new


async def _ca(
    db: AsyncSession,
    *,
    isin: str,
    symbol: str,
    ex_date: date,
    kind: str = "split",
    instrument_id: int | None = None,
    applied_at: datetime | None = None,
) -> int:
    row = CorporateAction(
        isin=isin,
        symbol=symbol,
        ex_date=ex_date,
        kind=kind,
        price_factor=Decimal("0.5"),
        subject="Face Value Split (Sub-Division) - From Rs 10/- Per Share To Rs 5/- Per Share",
        created_at=CLOCK.now(),
        instrument_id=instrument_id,
        applied_at=applied_at,
    )
    db.add(row)
    await db.flush()
    return row.id


async def test_hdfcbank_shape_the_switch_day_split_links_to_the_predecessor(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`ex_date` is the predecessor's last bar (the real HDFCBANK 2019 split's

    shape): the session before it is the predecessor's own second-to-last
    bar, which only the predecessor has.
    """
    _live(monkeypatch)
    old, _new = await _chain(db_session)
    action_id = await _ca(db_session, isin=THIRD_ISIN, symbol="HDFCBANK", ex_date=D[8])
    report = await CorporateActionsService(db_session, CLOCK).link_instruments()
    assert (report.exact, report.relinked) == (0, 1)
    action = await db_session.get(CorporateAction, action_id)
    assert action is not None
    assert action.instrument_id == old


async def test_hdfcbank_shape_a_later_action_links_to_the_successor(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same filed-under-a-third-ISIN shape, well after the switch (the

    real HDFCBANK 2025 bonus): the successor is now the one with a bar on
    the session before `ex_date`.
    """
    _live(monkeypatch)
    _old, new = await _chain(db_session)
    action_id = await _ca(
        db_session, isin=THIRD_ISIN, symbol="HDFCBANK", ex_date=D[16], kind="bonus"
    )
    report = await CorporateActionsService(db_session, CLOCK).link_instruments()
    assert (report.exact, report.relinked) == (0, 1)
    action = await db_session.get(CorporateAction, action_id)
    assert action is not None
    assert action.instrument_id == new


async def test_mcx_shape_ex_date_on_the_successors_first_day_still_links_to_the_predecessor(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MCX shape: `ex_date` equals the successor's *first* bar, not the

    predecessor's last. The session immediately before it is still the
    predecessor's last bar -- the successor has no bar there yet.
    """
    _live(monkeypatch)
    old, _new = await _chain(db_session)
    action_id = await _ca(db_session, isin=THIRD_ISIN, symbol="HDFCBANK", ex_date=D[9])
    report = await CorporateActionsService(db_session, CLOCK).link_instruments()
    assert report.relinked == 1
    action = await db_session.get(CorporateAction, action_id)
    assert action is not None
    assert action.instrument_id == old


async def test_a_dead_linked_action_is_repointed_to_the_live_member(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """NESTLEIND shape: already (exactly) linked to the predecessor, which an

    accepted succession makes permanently stale -- it never trades again.
    Re-pointed to the live member; `applied_at`, already set (the real
    §3.4 case: the split was applied before the switch was even known),
    is never touched either way.
    """
    _live(monkeypatch)
    old, new = await _chain(db_session)
    applied_at = datetime(2025, 1, 9, 3, 0, tzinfo=UTC)
    action_id = await _ca(
        db_session,
        isin=OLD_ISIN,
        symbol="HDFCBANK",
        ex_date=D[16],
        kind="bonus",
        instrument_id=old,
        applied_at=applied_at,
    )
    report = await CorporateActionsService(db_session, CLOCK).link_instruments()
    assert report.relinked == 1
    action = await db_session.get(CorporateAction, action_id)
    assert action is not None
    assert action.instrument_id == new
    assert action.applied_at == applied_at


async def test_pass_1_exact_match_to_a_live_instrument_is_never_repointed(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An action whose own ISIN exactly matches the successor is pass 1's

    catch, and the successor is never a predecessor in this chain -- pass 2
    does not even reconsider it.
    """
    _live(monkeypatch)
    _old, new = await _chain(db_session)
    action_id = await _ca(db_session, isin=NEW_ISIN, symbol="HDFCBANK", ex_date=D[16], kind="bonus")
    report = await CorporateActionsService(db_session, CLOCK).link_instruments()
    assert (report.exact, report.relinked) == (1, 0)
    action = await db_session.get(CorporateAction, action_id)
    assert action is not None
    assert action.instrument_id == new


async def test_an_action_ex_dated_before_every_chain_member_existed_is_left_alone(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No session anywhere in this fixture precedes 6 Jan, so "the session

    before `ex_date`" does not exist, and no member can qualify. The row
    stays unlinked -- never pointed at some arbitrary member regardless.
    """
    _live(monkeypatch)
    await _chain(db_session)
    action_id = await _ca(db_session, isin=THIRD_ISIN, symbol="HDFCBANK", ex_date=date(2025, 1, 3))
    report = await CorporateActionsService(db_session, CLOCK).link_instruments()
    assert (report.relinked, report.still_unlinked) == (0, 1)
    action = await db_session.get(CorporateAction, action_id)
    assert action is not None
    assert action.instrument_id is None


async def test_a_reused_symbol_outside_the_accepted_table_is_never_relinked(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The plan's trap, given a real target (M-1).

    `unrelated` is dead (no bars at all) and outside every chain, so after
    I-1's widening it *is* a pass-2 candidate -- and its symbol ("HDFCBANK")
    matches the chain, so `action_matches_chain` alone would admit it. Only
    the issuer-prefix guard keeps it out: `unrelated`'s ISIN is `INE999Z01…`,
    a different issuer from the chain's `INE040A01…` -- a reused symbol
    after a gap, by an unrelated company. Sabotaging that guard away
    relinks it to the successor (the live member with a bar the day before
    `ex_date`) wrongly.
    """
    _live(monkeypatch)
    old, _new = await _chain(db_session)
    unrelated = await _inst(db_session, "INE999Z01019", "HDFCBANK")  # reused symbol, no bars
    action_id = await _ca(
        db_session, isin="INE999Z01019", symbol="HDFCBANK", ex_date=D[16], instrument_id=unrelated
    )
    report = await CorporateActionsService(db_session, CLOCK).link_instruments()
    assert report.relinked == 0
    action = await db_session.get(CorporateAction, action_id)
    assert action is not None
    assert action.instrument_id == unrelated
    assert old


async def test_link_report_surfaces_a_post_go_live_relink(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S-C: a relink whose action's `ex_date` is on or after 2026-09-30 -- the

    first user portfolio's creation -- is surfaced, so the owner sees what a
    live holder could have missed.
    """
    _live(monkeypatch)
    old = await _inst(db_session, "INE500X01011", "LIVEBANK")
    for day in (date(2026, 9, 28), date(2026, 9, 29)):
        await _bar(db_session, old, day)
    new = await _inst(db_session, "INE500X01029", "LIVEBANK")
    for day in (date(2026, 9, 30), date(2026, 10, 1)):
        await _bar(db_session, new, day)
    await _succession(db_session, old, new, date(2026, 9, 30))
    action_id = await _ca(
        db_session,
        isin="INE500X01037",
        symbol="LIVEBANK",
        ex_date=date(2026, 9, 30),
        kind="bonus",
    )
    report = await CorporateActionsService(db_session, CLOCK).link_instruments()
    assert [(r.action_id, r.new_instrument_id) for r in report.post_go_live] == [(action_id, old)]


async def test_plan_link_matches_link_instruments_without_writing(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`successions.run_successions`'s dry run previews this: a read-only

    count-for-count match to what `link_instruments` would actually do,
    confirmed inside `SET TRANSACTION READ ONLY` so a stray write would be
    refused by Postgres, not merely skipped by this process.
    """
    _live(monkeypatch)
    old, _new = await _chain(db_session)
    await _ca(db_session, isin=THIRD_ISIN, symbol="HDFCBANK", ex_date=D[8])
    await db_session.commit()
    await db_session.execute(text("SET TRANSACTION READ ONLY"))
    plan = await plan_link(db_session)
    assert (plan.exact, plan.relinked, plan.still_unlinked) == (0, 1, 0)
    await db_session.rollback()
    report = await CorporateActionsService(db_session, CLOCK).link_instruments()
    assert (report.exact, report.relinked, report.still_unlinked) == (
        plan.exact,
        plan.relinked,
        plan.still_unlinked,
    )
    action = await db_session.scalar(
        select(CorporateAction).where(CorporateAction.isin == THIRD_ISIN)
    )
    assert action is not None and action.instrument_id == old


async def test_plan_link_matches_link_instruments_when_the_isin_is_a_stale_predecessor(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The edge `plan_link` must not miscount: an action's own ISIN is the

    *predecessor's* -- pass 1 would exact-match it there, but the
    predecessor can never trade again (S-C), so the real sequential run's
    pass 2 reconsiders it against what pass 1 just wrote, and improves it to
    the live member. A naive preview that freezes every exact match, or that
    compares against `NULL` instead of pass 1's hypothetical write, would
    either miss this improvement or double-count the row (once as `exact`,
    again as a spurious no-op `relink`). `plan_link` must predict exactly
    what `link_instruments` does.
    """
    _live(monkeypatch)
    old, new = await _chain(db_session)
    action_id = await _ca(db_session, isin=OLD_ISIN, symbol="HDFCBANK", ex_date=D[16], kind="bonus")
    await db_session.commit()
    await db_session.execute(text("SET TRANSACTION READ ONLY"))
    plan = await plan_link(db_session)
    assert (plan.exact, plan.relinked, plan.still_unlinked) == (1, 1, 0)
    await db_session.rollback()
    report = await CorporateActionsService(db_session, CLOCK).link_instruments()
    assert (report.exact, report.relinked, report.still_unlinked) == (
        plan.exact,
        plan.relinked,
        plan.still_unlinked,
    )
    action = await db_session.get(CorporateAction, action_id)
    assert action is not None and action.instrument_id == new
    assert old


async def test_the_linker_follows_a_symbol_change_in_the_chain(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The chain's symbol set includes `instrument_symbol_changes` history

    (Task 1's own T1-R2 issuer clause), so an action filed under a symbol
    the successor only used to carry still matches -- never a fresh,
    unaccepted symbol match, only this chain's own recorded history.
    """
    _live(monkeypatch)
    old, new = await _chain(db_session)
    db_session.add(
        InstrumentSymbolChange(
            instrument_id=new, old_symbol="HDFCBANKOLD", new_symbol="HDFCBANK", changed_on=D[9]
        )
    )
    await db_session.flush()
    action_id = await _ca(
        db_session, isin=THIRD_ISIN, symbol="HDFCBANKOLD", ex_date=D[16], kind="bonus"
    )
    report = await CorporateActionsService(db_session, CLOCK).link_instruments()
    assert report.relinked == 1
    action = await db_session.get(CorporateAction, action_id)
    assert action is not None and action.instrument_id == new
    assert old


async def test_plan_link_freezes_an_exact_match_to_a_live_instrument(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The exclusion pass 2's preview needs: an exact match to the

    *successor* (never a predecessor) is frozen, so `plan_link` never even
    asks whether a "better" chain member exists for it -- matching pass 1's
    own "never re-pointed" guarantee.
    """
    _live(monkeypatch)
    _old, new = await _chain(db_session)
    action_id = await _ca(db_session, isin=NEW_ISIN, symbol="HDFCBANK", ex_date=D[16], kind="bonus")
    await db_session.commit()
    await db_session.execute(text("SET TRANSACTION READ ONLY"))
    plan = await plan_link(db_session)
    assert (plan.exact, plan.relinked, plan.still_unlinked) == (1, 0, 0)
    await db_session.rollback()
    report = await CorporateActionsService(db_session, CLOCK).link_instruments()
    assert (report.exact, report.relinked) == (1, 0)
    action = await db_session.get(CorporateAction, action_id)
    assert action is not None and action.instrument_id == new


async def test_an_unrelated_unlinked_action_matching_no_chain_is_left_alone(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Most unlinked actions have nothing to do with any succession at all --

    `action_matches_chain` must return false for every chain it is tried
    against, not merely the "right" one, or an unrelated dividend could be
    mis-pointed at a chain it shares nothing with.
    """
    _live(monkeypatch)
    await _chain(db_session)
    action_id = await _ca(db_session, isin="INE999Z01019", symbol="UNRELATEDCO", ex_date=D[16])
    report = await CorporateActionsService(db_session, CLOCK).link_instruments()
    assert (report.relinked, report.still_unlinked) == (0, 1)
    action = await db_session.get(CorporateAction, action_id)
    assert action is not None and action.instrument_id is None


async def test_no_qualifying_member_on_the_session_before_ex_date_is_left_alone(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The chain matches uniquely, and a session before `ex_date` exists --

    but neither member traded on it (a gap after the chain's own last bar).
    Zero qualifying members is treated the same as two: no confident target,
    so the row is left exactly as it was.
    """
    _live(monkeypatch)
    await _chain(db_session)
    filler = await _inst(db_session, "INE999Z01019", "FILLER")
    await _bar(db_session, filler, date(2025, 1, 20))
    action_id = await _ca(db_session, isin=THIRD_ISIN, symbol="HDFCBANK", ex_date=date(2025, 1, 21))
    report = await CorporateActionsService(db_session, CLOCK).link_instruments()
    assert report.relinked == 0
    action = await db_session.get(CorporateAction, action_id)
    assert action is not None and action.instrument_id is None


# --- M-4, controller RULING: pass 2 gated by `successions_live` --------------


async def test_link_instruments_skips_pass_2_when_successions_live_is_off(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Explicit off (the default): pass 1 still runs, pass 2 does not.

    `instrument_successions` can be populated (after `WRITE=1`) while the
    nightly jobs are still off, and the next tick must not re-point actions
    regardless (M-4) -- only `detect_successions` was gated before this fix,
    and pass 2 does not care about the flag on its own.
    """
    monkeypatch.setattr(
        "paperbull.market_data.corporate_actions.service.get_settings",
        lambda: Settings(successions_live=False),
    )
    old, _new = await _chain(db_session)
    action_id = await _ca(db_session, isin=THIRD_ISIN, symbol="HDFCBANK", ex_date=D[8])
    report = await CorporateActionsService(db_session, CLOCK).link_instruments()
    assert (report.exact, report.relinked) == (0, 0)
    action = await db_session.get(CorporateAction, action_id)
    assert action is not None and action.instrument_id is None
    assert old


async def test_link_instruments_runs_pass_2_when_successions_live_is_on(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same fixture, flag on: pass 2 runs exactly as before this fix."""
    _live(monkeypatch)
    old, _new = await _chain(db_session)
    action_id = await _ca(db_session, isin=THIRD_ISIN, symbol="HDFCBANK", ex_date=D[8])
    report = await CorporateActionsService(db_session, CLOCK).link_instruments()
    assert (report.exact, report.relinked) == (0, 1)
    action = await db_session.get(CorporateAction, action_id)
    assert action is not None and action.instrument_id == old


async def test_an_action_on_a_dead_listing_of_the_same_issuer_moves_into_the_chain(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review R-1, the SUMEETINDS shape (action #31514 on real data). The
    split is linked to an *older* listing of the same issuer that stopped
    trading before the ex-date and is not a chain member. Without the third
    candidate arm it stays there, and the switch it covers is scaled zero
    times (RULING 1 has already cleared the reviewed factor)."""
    _live(monkeypatch)
    _old, new = await _chain(db_session)
    dead_sibling = await _inst(db_session, "INE040A01018", "HDFCBANK")  # same issuer, no bars
    action_id = await _ca(
        db_session,
        isin="INE040A01018",
        symbol="HDFCBANK",
        ex_date=D[16],
        instrument_id=dead_sibling,
    )
    report = await CorporateActionsService(db_session, CLOCK).link_instruments()
    assert report.relinked == 1
    action = await db_session.get(CorporateAction, action_id)
    assert action is not None
    assert action.instrument_id == new


async def test_an_action_on_a_live_listing_of_the_same_issuer_stays_put(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review R-3, the aliveness guard. The same shape, but the sibling
    listing traded on the session before the ex-date, so the action is
    correctly where it is (a second live line of the same issuer) and must
    not be pulled into the chain."""
    _live(monkeypatch)
    _old, _new = await _chain(db_session)
    live_sibling = await _inst(db_session, "INE040A01018", "HDFCBANK")
    await _bar(db_session, live_sibling, D[15])
    action_id = await _ca(
        db_session,
        isin="INE040A01018",
        symbol="HDFCBANK",
        ex_date=D[16],
        instrument_id=live_sibling,
    )
    report = await CorporateActionsService(db_session, CLOCK).link_instruments()
    assert report.relinked == 0
    action = await db_session.get(CorporateAction, action_id)
    assert action is not None
    assert action.instrument_id == live_sibling


# --- fix wave W-R1: a re-send does not undo pass 2 ----------------------------
#
# The whole-branch review's I-1. NSE re-sends every row in its window daily.
# A row filed under a superseded predecessor's ISIN is exactly matched to that
# predecessor on every re-send; before W-R1 the upsert's `COALESCE` let that
# exact match overwrite pass 2's link each morning at 07:30.


def _nse_record(isin: str, ex_date: date, subject: str, symbol: str = "HDFCBANK") -> dict[str, Any]:
    return {
        "symbol": symbol,
        "series": "EQ",
        "isin": isin,
        "subject": subject,
        "exDate": ex_date.strftime("%d-%b-%Y"),
        "recDate": ex_date.strftime("%d-%b-%Y"),
    }


async def _stored_link(db: AsyncSession, isin: str) -> int | None:
    """The row's link as Postgres holds it, never the ORM object."""
    link: int | None = await db.scalar(
        select(CorporateAction.instrument_id).where(CorporateAction.isin == isin)
    )
    return link


async def test_a_resend_under_the_predecessors_isin_keeps_pass_2s_link(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ₹5 dividend filed under `OLD`'s ISIN, ex 16 Jan, after the 9 Jan
    switch. The first upsert links it exactly to `OLD`; pass 2 moves it to
    `NEW`, which traded on the 15th. The next morning's re-send matches `OLD`
    exactly again, and the row must stay on `NEW`. Before W-R1 it went back
    to `OLD` until the next pass 2.
    """
    _live(monkeypatch)
    old, new = await _chain(db_session)
    service = CorporateActionsService(db_session, CLOCK)
    record = _nse_record(OLD_ISIN, D[16], "Dividend - Rs 5 Per Share")
    await service.upsert_from_nse([record])
    assert await _stored_link(db_session, OLD_ISIN) == old
    assert (await service.link_instruments()).relinked == 1
    assert await _stored_link(db_session, OLD_ISIN) == new

    await service.upsert_from_nse([record])

    assert await _stored_link(db_session, OLD_ISIN) == new


async def test_a_resend_with_an_exact_match_to_a_live_member_still_wins(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The exception is narrow. A row filed under `NEW`'s own ISIN but
    stored on `OLD` (as when `NEW` was not yet an instrument at the first
    ingest) is moved to `NEW` by the re-send: `NEW` is no predecessor, so an
    exact match to it is pass 1's domain, which pass 2 never contests.
    """
    _live(monkeypatch)
    old, new = await _chain(db_session)
    await _ca(db_session, isin=NEW_ISIN, symbol="HDFCBANK", ex_date=D[16], instrument_id=old)
    record = _nse_record(
        NEW_ISIN,
        D[16],
        "Face Value Split (Sub-Division) - From Rs 10/- Per Share To Rs 5/- Per Share",
    )

    await CorporateActionsService(db_session, CLOCK).upsert_from_nse([record])

    assert await _stored_link(db_session, NEW_ISIN) == new


async def test_a_resend_with_an_exact_match_outside_every_chain_still_wins(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T3b-R4's rule, unchanged by W-R1: a row stored on a chain member whose
    ISIN now names a listing outside every chain moves to that listing. Only
    an exact match to a *predecessor* defers to the chain link."""
    _live(monkeypatch)
    _old, new = await _chain(db_session)
    outside = await _inst(db_session, "INE999Z01011", "HDFCBANK")
    await _ca(db_session, isin="INE999Z01011", symbol="HDFCBANK", ex_date=D[16], instrument_id=new)
    record = _nse_record(
        "INE999Z01011",
        D[16],
        "Face Value Split (Sub-Division) - From Rs 10/- Per Share To Rs 5/- Per Share",
    )

    await CorporateActionsService(db_session, CLOCK).upsert_from_nse([record])

    assert await _stored_link(db_session, "INE999Z01011") == outside
