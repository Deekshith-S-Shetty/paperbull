import json
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.corporate_actions.models import CorporateAction
from paperbull.market_data.corporate_actions.parser import ActionKind, ParsedAction, parse_subject
from paperbull.market_data.corporate_actions.service import CorporateActionsService
from paperbull.market_data.instruments.models import Instrument
from paperbull.platform.clock import FakeClock

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "nse" / "corporate_actions.json"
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
    assert await svc.link_instruments() == 1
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
