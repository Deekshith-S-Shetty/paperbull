"""ISIN successions: the acceptance rule, the reviewed file, the store, the dry run.

Every fixture is built by hand. The calendar is whatever `nse_equity` candles
exist, so most fixtures add a `MKT` filler instrument that trades on every
session the fixture means to be a session, and on no other day. Dates:

    2025-01  Mon 6, Tue 7, Wed 8, Thu 9, Fri 10, Mon 13, Tue 14
    2025-02  Mon 24, Tue 25, (Wed 26 a holiday: no candles at all), Thu 27, Fri 28

**A price ratio is never the acceptance rule** (S-A): the clause tests below
change exactly one clause of an accepted pair and assert the pair moves to the
review list with that clause named. The ratio decides only whether a switch
needs a factor (S-B).
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.config import Settings
from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.corporate_actions.models import CorporateAction
from paperbull.market_data.corporate_actions.service import CorporateActionsService, plan_link
from paperbull.market_data.instruments import successions as sx
from paperbull.market_data.instruments.models import (
    Instrument,
    InstrumentSuccession,
    InstrumentSymbolChange,
)
from paperbull.platform.clock import FakeClock

CLOCK = FakeClock(datetime(2025, 3, 3, 2, 30, tzinfo=UTC))

JAN = {d: date(2025, 1, d) for d in (6, 7, 8, 9, 10, 13, 14)}
FEB = {d: date(2025, 2, d) for d in (24, 25, 27, 28)}

OLD = "INE001A01011"
NEW = "INE001A01029"
THIRD = "INE001A01037"


async def _instrument(
    db: AsyncSession, isin: str, symbol: str, *, asset_class: str = "nse_equity"
) -> int:
    inst = Instrument(
        isin=isin,
        symbol=symbol,
        name=f"{symbol} Ltd",
        series="EQ" if asset_class == "nse_equity" else "IDX",
        symbol_as_of=date(2025, 1, 1),
        created_at=CLOCK.now(),
        updated_at=CLOCK.now(),
        asset_class=asset_class,
    )
    db.add(inst)
    await db.flush()
    return inst.id


async def _bars(
    db: AsyncSession,
    instrument_id: int,
    days: list[date],
    *,
    close: Decimal = Decimal("100"),
    first_open: Decimal | None = None,
    first_prev: Decimal | None = None,
) -> None:
    """Flat bars at `close`. NSE's `prev_close` is the previous bar's close; on
    the first bar it is `first_prev` (a successor's is its predecessor's last
    close, as in 420 of 420 real switches), else `close`."""
    for i, day in enumerate(days):
        opening = first_open if (i == 0 and first_open is not None) else close
        prev = first_prev if (i == 0 and first_prev is not None) else close
        db.add(
            CandleDaily(
                instrument_id=instrument_id,
                trade_date=day,
                open=opening,
                high=max(opening, close),
                low=min(opening, close),
                close=close,
                prev_close=prev,
                volume=1000,
                turnover=Decimal("100000.00"),
                source="test",
            )
        )
    await db.flush()


async def _market(db: AsyncSession, days: list[date]) -> None:
    """The filler that makes `days` sessions. Unique symbol and prefix: never a pair."""
    await _bars(db, await _instrument(db, "INE999Z01019", "MKT"), days)


async def _action(
    db: AsyncSession,
    *,
    isin: str,
    symbol: str,
    ex_date: date,
    kind: str = "split",
    factor: Decimal | None = Decimal("0.2"),
    instrument_id: int | None = None,
) -> int:
    action = CorporateAction(
        isin=isin,
        symbol=symbol,
        ex_date=ex_date,
        kind=kind,
        price_factor=factor,
        subject="Face Value Split (Sub-Division) - From Rs 10/- Per Share To Rs 2/- Per Share",
        created_at=CLOCK.now(),
        instrument_id=instrument_id,
    )
    db.add(action)
    await db.flush()
    return action.id


async def _base_pair(
    db: AsyncSession,
    *,
    new_isin: str = NEW,
    new_symbol: str = "ACME",
    new_days: list[date] | None = None,
    new_asset_class: str = "nse_equity",
    old_asset_class: str = "nse_equity",
    first_open: Decimal | None = None,
    first_prev: Decimal = Decimal("100"),
    market: list[date] | None = None,
) -> tuple[int, int]:
    """ACME `OLD` trades 6-8 Jan at 100; its successor 9-10 Jan. Accepted as drawn.

    The successor opens and closes at `first_open` (100 if not given), and
    its first `prev_close` is `first_prev`: the old close, unless NSE adjusted it.
    """
    await _market(db, market or [JAN[6], JAN[7], JAN[8], JAN[9], JAN[10]])
    old = await _instrument(db, OLD, "ACME", asset_class=old_asset_class)
    await _bars(db, old, [JAN[6], JAN[7], JAN[8]])
    new = await _instrument(db, new_isin, new_symbol, asset_class=new_asset_class)
    level = first_open if first_open is not None else Decimal("100")
    await _bars(db, new, new_days or [JAN[9], JAN[10]], close=level, first_prev=first_prev)
    return old, new


def _pairs(items: list[sx.Succession]) -> list[tuple[int, int]]:
    return [(s.predecessor_id, s.successor_id) for s in items]


# --- S-A: the rule, clause by clause ------------------------------------------


async def test_an_adjacent_pair_with_the_same_symbol_and_prefix_is_accepted(
    db_session: AsyncSession,
) -> None:
    old, new = await _base_pair(db_session)
    scan = await sx.scan(db_session)
    assert len(scan.auto) == 1
    s = scan.auto[0]
    assert (s.predecessor_id, s.successor_id) == (old, new)
    assert s.effective_date == JAN[9]
    assert s.rule == "auto"
    assert s.status == "active"
    assert s.price_factor is None
    assert scan.review == []
    assert scan.needs_factor == []


@pytest.mark.parametrize(
    ("clause", "variant"),
    [
        ("symbol", {"new_symbol": "ACMEX"}),
        ("adjacency", {"new_days": [JAN[10]]}),
        ("prefix", {"new_isin": "INE002B01011"}),
        ("prefix", {"new_isin": "INE001A07012"}),  # same issuer, another security type
        ("asset_class", {"new_asset_class": "nse_index"}),
        ("asset_class", {"old_asset_class": "nse_index"}),
    ],
    ids=["symbol", "adjacency", "prefix", "security-type", "asset_class", "old-asset_class"],
)
async def test_each_auto_clause_alone_sends_the_pair_to_review(
    db_session: AsyncSession, clause: str, variant: dict[str, object]
) -> None:
    old, new = await _base_pair(db_session, **variant)  # type: ignore[arg-type]
    scan = await sx.scan(db_session)
    assert scan.auto == []
    assert [(c.predecessor_id, c.successor_id, c.failed) for c in scan.review] == [
        (old, new, (clause,))
    ]


async def test_the_same_issuer_through_a_symbol_change_is_accepted(
    db_session: AsyncSession,
) -> None:
    old, new = await _base_pair(db_session, new_symbol="ACMENEW")
    db_session.add(
        InstrumentSymbolChange(
            instrument_id=new, old_symbol="ACME", new_symbol="ACMENEW", changed_on=JAN[10]
        )
    )
    await db_session.flush()
    scan = await sx.scan(db_session)
    assert _pairs(scan.auto) == [(old, new)]
    assert scan.review == []


async def test_adjacency_spans_a_weekend(db_session: AsyncSession) -> None:
    await _market(db_session, [JAN[8], JAN[9], JAN[10], JAN[13], JAN[14]])
    old = await _instrument(db_session, OLD, "ACME")
    await _bars(db_session, old, [JAN[8], JAN[9], JAN[10]])  # ends Friday
    new = await _instrument(db_session, NEW, "ACME")
    await _bars(db_session, new, [JAN[13], JAN[14]])  # starts Monday
    scan = await sx.scan(db_session)
    assert _pairs(scan.auto) == [(old, new)]
    assert scan.auto[0].effective_date == JAN[13]


async def test_adjacency_spans_a_holiday(db_session: AsyncSession) -> None:
    await _market(db_session, [FEB[24], FEB[25], FEB[27], FEB[28]])
    old = await _instrument(db_session, OLD, "ACME")
    await _bars(db_session, old, [FEB[24], FEB[25]])  # ends Tuesday
    new = await _instrument(db_session, NEW, "ACME")
    await _bars(db_session, new, [FEB[27], FEB[28]])  # Wednesday is a holiday
    scan = await sx.scan(db_session)
    assert _pairs(scan.auto) == [(old, new)]
    assert scan.auto[0].effective_date == FEB[27]


async def test_a_one_session_gap_is_not_adjacent(db_session: AsyncSession) -> None:
    # 9 Jan is a session (MKT trades) on which neither listing traded.
    old, new = await _base_pair(db_session, new_days=[JAN[10], JAN[13]])
    scan = await sx.scan(db_session)
    assert scan.auto == []
    assert [(c.predecessor_id, c.successor_id, c.failed) for c in scan.review] == [
        (old, new, ("adjacency",))
    ]


async def test_a_day_with_only_an_index_candle_is_not_a_session(
    db_session: AsyncSession,
) -> None:
    await _market(db_session, [JAN[6], JAN[8], JAN[9]])
    index = await _instrument(db_session, "INDEXNIFTY50", "NIFTY 50", asset_class="nse_index")
    await _bars(db_session, index, [JAN[6], JAN[7], JAN[8], JAN[9]])  # 7 Jan: index only
    old = await _instrument(db_session, OLD, "ACME")
    await _bars(db_session, old, [JAN[6]])
    new = await _instrument(db_session, NEW, "ACME")
    await _bars(db_session, new, [JAN[8], JAN[9]])
    scan = await sx.scan(db_session)
    assert _pairs(scan.auto) == [(old, new)]
    assert scan.review == []


async def test_a_reused_symbol_that_is_not_adjacent_is_never_a_succession(
    db_session: AsyncSession,
) -> None:
    # An unrelated issuer (different prefix) takes the symbol after a gap: two
    # clauses fail, so it is neither stored nor even offered for review.
    await _base_pair(db_session, new_isin="INE777Q01015", new_days=[JAN[13], JAN[14]])
    scan = await sx.scan(db_session)
    assert scan.auto == []
    assert scan.review == []


async def test_a_chain_of_three_yields_two_rows(db_session: AsyncSession) -> None:
    await _market(db_session, [JAN[6], JAN[7], JAN[8], JAN[9], JAN[10], JAN[13]])
    a = await _instrument(db_session, OLD, "ACME")
    await _bars(db_session, a, [JAN[6], JAN[7]])
    b = await _instrument(db_session, NEW, "ACME")
    await _bars(db_session, b, [JAN[8], JAN[9]])
    c = await _instrument(db_session, THIRD, "ACME")
    await _bars(db_session, c, [JAN[10], JAN[13]])
    scan = await sx.scan(db_session)
    assert sorted((s.predecessor_id, s.successor_id, s.effective_date) for s in scan.auto) == [
        (a, b, JAN[8]),
        (b, c, JAN[10]),
    ]
    # A -> C shares symbol and prefix but is not adjacent; both ends are
    # already accounted for by the chain, so it is not review noise either.
    assert scan.review == []


async def test_two_successors_for_one_listing_are_ambiguous(db_session: AsyncSession) -> None:
    old, new = await _base_pair(db_session)
    rival = await _instrument(db_session, THIRD, "ACME")
    await _bars(db_session, rival, [JAN[9], JAN[10]])
    scan = await sx.scan(db_session)
    assert scan.auto == []
    assert sorted((c.predecessor_id, c.successor_id, c.failed) for c in scan.review) == [
        (old, new, ("ambiguous",)),
        (old, rival, ("ambiguous",)),
    ]


# --- S-B: does the switch need a factor? -------------------------------------


async def test_a_continuous_switch_needs_no_factor(db_session: AsyncSession) -> None:
    await _base_pair(db_session, first_open=Decimal("103"))
    scan = await sx.scan(db_session)
    assert [(s.status, s.price_factor) for s in scan.auto] == [("active", None)]


async def test_a_jump_covered_by_a_linked_split_is_active_without_a_factor(
    db_session: AsyncSession,
) -> None:
    old, _ = await _base_pair(db_session, first_open=Decimal("20"))
    await _action(db_session, isin=OLD, symbol="ACME", ex_date=JAN[9], instrument_id=old)
    scan = await sx.scan(db_session)
    assert [(s.status, s.price_factor) for s in scan.auto] == [("active", None)]
    assert scan.needs_factor == []


async def test_a_jump_covered_by_an_unlinked_action_on_the_issuers_prefix_is_active(
    db_session: AsyncSession,
) -> None:
    # HDFCBANK's shape: the split is filed under a third ISIN of the same
    # issuer that matches no instrument, so it is unlinked -- but Task 2's
    # rule (symbol and prefix) will link it to the predecessor.
    await _base_pair(db_session, first_open=Decimal("20"))
    await _action(db_session, isin=THIRD, symbol="ACME", ex_date=JAN[9])
    scan = await sx.scan(db_session)
    assert [(s.status, s.price_factor) for s in scan.auto] == [("active", None)]


async def test_an_uncovered_jump_needs_a_factor(db_session: AsyncSession) -> None:
    old, new = await _base_pair(db_session, first_open=Decimal("21"))
    scan = await sx.scan(db_session)
    assert [(s.status, s.price_factor) for s in scan.auto] == [("needs_factor", None)]
    [proposal] = scan.needs_factor
    assert (proposal.succession.predecessor_id, proposal.succession.successor_id) == (old, new)
    assert proposal.raw_ratio == Decimal("0.21")
    assert proposal.proposed == Decimal("0.2")


@pytest.mark.parametrize(
    "action",
    [
        {"isin": "IN0000000000"},  # KSHITIJPOL: the feed's placeholder ISIN
        {"isin": "INE247401016"},  # PREMIERPOL: another issuer's ISIN, same symbol
        {"symbol": "ACMELTD"},  # the issuer's prefix under another symbol
    ],
    ids=["placeholder-isin", "wrong-isin", "issuer-prefix"],
)
async def test_an_action_task_2_will_link_covers_the_switch(
    db_session: AsyncSession, action: dict[str, object]
) -> None:
    await _base_pair(db_session, first_open=Decimal("20"))
    fields: dict[str, object] = {"isin": THIRD, "symbol": "ACME", "ex_date": JAN[9]} | action
    await _action(db_session, **fields)  # type: ignore[arg-type]
    scan = await sx.scan(db_session)
    assert [(s.status, s.price_factor) for s in scan.auto] == [("active", None)]


@pytest.mark.parametrize(
    "action",
    [
        {"ex_date": JAN[8]},  # a day early
        {"kind": "dividend", "factor": None},  # not a price factor
        {"isin": "INE001B01011", "symbol": "OTHER"},  # another issuer, another symbol
    ],
    ids=["one-day-off", "dividend", "unrelated"],
)
async def test_an_action_that_is_not_on_the_switch_does_not_cover_it(
    db_session: AsyncSession, action: dict[str, object]
) -> None:
    await _base_pair(db_session, first_open=Decimal("20"))
    fields: dict[str, object] = {"isin": THIRD, "symbol": "ACME", "ex_date": JAN[9]} | action
    await _action(db_session, **fields)  # type: ignore[arg-type]
    scan = await sx.scan(db_session)
    assert [s.status for s in scan.auto] == ["needs_factor"]


def test_a_fund_house_prefix_alone_does_not_match_a_chain() -> None:
    # INF109KB1 is ICICI Prudential's, shared by every ETF it runs.
    assert not sx.action_matches_chain(
        "INF109KB1WY5", "NV20IETF", ["INF109KB10T8", "INF109KC19U5"], ["LOWVOLIETF"]
    )
    assert sx.action_matches_chain(
        "INE040A01018", "HDFCBK", ["INE040A01026", "INE040A01034"], ["HDFCBANK"]
    )


@pytest.mark.parametrize(
    ("first_open", "status"),
    [
        (Decimal("90"), "active"),
        (Decimal("110"), "active"),
        (Decimal("89.99"), "needs_factor"),
        (Decimal("110.01"), "needs_factor"),
    ],
)
async def test_the_continuity_band_is_inclusive(
    db_session: AsyncSession, first_open: Decimal, status: str
) -> None:
    await _base_pair(db_session, first_open=first_open)
    scan = await sx.scan(db_session)
    assert [s.status for s in scan.auto] == [status]


# --- the reviewed file -------------------------------------------------------


def _reviewed(
    *,
    predecessor: str = OLD,
    successor: str = NEW,
    effective: date = JAN[9],
    factor: Decimal | None = Decimal("0.2"),
    evidence: str = "NSE record: Face Value Split From Rs 10/- To Rs 2/-",
) -> sx.ReviewedSuccession:
    return sx.ReviewedSuccession(
        predecessor_isin=predecessor,
        successor_isin=successor,
        effective_date=effective,
        factor=factor,
        evidence=evidence,
        symbol=None,
    )


async def test_a_reviewed_factor_promotes_a_needs_factor_row(db_session: AsyncSession) -> None:
    old, new = await _base_pair(db_session, first_open=Decimal("21"))
    first = await sx.store(db_session, await sx.scan(db_session), clock=CLOCK)
    assert (first.inserted, first.promoted) == (1, 0)

    scan = await sx.scan(db_session, [_reviewed()])
    assert scan.needs_factor == []
    second = await sx.store(db_session, scan, clock=CLOCK)
    assert (second.inserted, second.promoted) == (0, 1)

    row = await db_session.get(InstrumentSuccession, old)
    assert row is not None
    await db_session.refresh(row)
    assert (row.successor_id, row.rule, row.status, row.price_factor) == (
        new,
        "auto",
        "active",
        Decimal("0.2000000000"),
    )


async def test_a_reviewed_entry_accepts_a_cross_prefix_pair_as_manual(
    db_session: AsyncSession,
) -> None:
    old, new = await _base_pair(db_session, new_isin="INE002B01011", first_open=Decimal("20"))
    scan = await sx.scan(db_session, [_reviewed(successor="INE002B01011")])
    assert scan.auto == []
    assert scan.review == []
    assert [
        (s.predecessor_id, s.successor_id, s.rule, s.status, s.price_factor) for s in scan.manual
    ] == [(old, new, "manual", "active", Decimal("0.2"))]


async def test_a_reviewed_factor_on_a_covered_switch_is_refused(
    db_session: AsyncSession,
) -> None:
    # S-F: a factor applies once. A linked action already scales this switch,
    # so a reviewed factor on top would scale it twice.
    old, _ = await _base_pair(db_session, first_open=Decimal("20"))
    await _action(db_session, isin=OLD, symbol="ACME", ex_date=JAN[9], instrument_id=old)
    scan = await sx.scan(db_session, [_reviewed()])
    assert [(s.status, s.price_factor) for s in scan.auto] == [("active", None)]
    assert len(scan.conflicts) == 1
    assert OLD in scan.conflicts[0]


async def test_a_reviewed_entry_without_a_factor_resolves_a_jump(
    db_session: AsyncSession,
) -> None:
    # APOLSINHOT's shape: the split went ex on the old ISIN's last session and
    # the switch's own move is the market's. The reviewer says "no factor".
    await _base_pair(db_session, first_open=Decimal("111"))
    scan = await sx.scan(db_session, [_reviewed(factor=None)])
    assert [(s.status, s.price_factor) for s in scan.auto] == [("active", None)]
    assert scan.needs_factor == []


def _write(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "reviewed.yaml"
    path.write_text(body)
    return path


_ENTRY = """\
successions:
  - predecessor_isin: INE001A01011
    successor_isin: INE001A01029
    effective_date: 2025-01-09
    factor: {factor}
    evidence: {evidence}
"""


@pytest.mark.parametrize("factor", ['"0"', '"-0.1"', '"1.5"', '"1.0000000001"'])
def test_the_reviewed_file_rejects_a_factor_out_of_range(tmp_path: Path, factor: str) -> None:
    path = _write(tmp_path, _ENTRY.format(factor=factor, evidence="NSE record"))
    with pytest.raises(sx.ReviewedFileError, match=r"must be > 0 and <= 1"):
        sx.load_reviewed(path)


def test_the_reviewed_file_allows_a_factor_of_exactly_one(tmp_path: Path) -> None:
    path = _write(tmp_path, _ENTRY.format(factor='"1"', evidence="NSE record"))
    [entry] = sx.load_reviewed(path)
    assert entry.factor == Decimal("1")
    assert entry.effective_date == JAN[9]


def test_the_reviewed_file_rejects_an_unquoted_factor(tmp_path: Path) -> None:
    path = _write(tmp_path, _ENTRY.format(factor="0.2", evidence="NSE record"))
    with pytest.raises(sx.ReviewedFileError, match=r"quoted decimal string"):
        sx.load_reviewed(path)


def test_the_reviewed_file_rejects_more_than_ten_decimal_places(tmp_path: Path) -> None:
    path = _write(tmp_path, _ENTRY.format(factor='"0.33333333333"', evidence="NSE record"))
    with pytest.raises(sx.ReviewedFileError, match=r"more than 10 decimal places"):
        sx.load_reviewed(path)


def test_the_reviewed_file_rejects_an_unreviewed_placeholder(tmp_path: Path) -> None:
    path = _write(
        tmp_path, _ENTRY.format(factor='"0.2"', evidence=f'"{sx.UNREVIEWED} ratio 0.2100"')
    )
    with pytest.raises(sx.ReviewedFileError, match=r"UNREVIEWED"):
        sx.load_reviewed(path)


async def test_the_reviewed_file_rejects_an_unknown_isin(db_session: AsyncSession) -> None:
    await _base_pair(db_session)
    with pytest.raises(sx.ReviewedFileError, match=r"unknown ISIN INE404X01019"):
        await sx.scan(db_session, [_reviewed(successor="INE404X01019")])


async def test_the_reviewed_file_rejects_a_non_adjacent_pair(db_session: AsyncSession) -> None:
    await _base_pair(db_session, new_days=[JAN[10]])
    with pytest.raises(sx.ReviewedFileError, match=r"not adjacent"):
        await sx.scan(db_session, [_reviewed(effective=JAN[10])])


async def test_the_reviewed_file_rejects_a_wrong_effective_date(
    db_session: AsyncSession,
) -> None:
    await _base_pair(db_session)
    with pytest.raises(sx.ReviewedFileError, match=r"is not the successor's first bar 2025-01-09"):
        await sx.scan(db_session, [_reviewed(effective=JAN[10])])


async def test_a_lenient_scan_skips_an_entry_it_cannot_resolve(db_session: AsyncSession) -> None:
    # The nightly hook runs lenient: an entry whose ISIN has not appeared yet
    # is reported and skipped, not allowed to stop detection.
    old, new = await _base_pair(db_session)
    scan = await sx.scan(db_session, [_reviewed(successor="INE404X01019")], strict=False)
    assert _pairs(scan.auto) == [(old, new)]
    assert len(scan.rejected_reviewed) == 1
    assert "unknown ISIN INE404X01019" in scan.rejected_reviewed[0]


def test_the_committed_reviewed_file_is_well_formed() -> None:
    entries = sx.load_reviewed(sx.REVIEWED_PATH)
    assert entries, "the committed file holds the reviewed pairs"
    for entry in entries:
        assert "nseindia.com" in entry.evidence, entry
        assert (
            entry.factor is None
            or Decimal(0) < entry.factor <= Decimal(1)
            or (
                entry.consolidation_record is not None
                and "nseindia.com" in entry.consolidation_record
            )
        )


# --- store: insert-only, idempotent ------------------------------------------


async def _rows(db: AsyncSession) -> list[tuple[object, ...]]:
    result = await db.execute(
        select(
            InstrumentSuccession.predecessor_id,
            InstrumentSuccession.successor_id,
            InstrumentSuccession.rule,
            InstrumentSuccession.status,
            InstrumentSuccession.price_factor,
            InstrumentSuccession.evidence,
        ).order_by(InstrumentSuccession.predecessor_id)
    )
    return [tuple(r) for r in result.all()]


async def test_store_is_insert_only_and_idempotent(db_session: AsyncSession) -> None:
    await _base_pair(db_session)
    first = await sx.store(db_session, await sx.scan(db_session), clock=CLOCK)
    assert (first.inserted, first.promoted, first.skipped) == (1, 0, 0)
    before = await _rows(db_session)
    second = await sx.store(db_session, await sx.scan(db_session), clock=CLOCK)
    assert (second.inserted, second.promoted, second.skipped) == (0, 0, 1)
    assert await _rows(db_session) == before


async def test_a_manual_row_survives_an_auto_redetection(db_session: AsyncSession) -> None:
    old, new = await _base_pair(db_session)
    db_session.add(
        InstrumentSuccession(
            predecessor_id=old,
            successor_id=new,
            effective_date=JAN[9],
            rule="manual",
            status="active",
            price_factor=Decimal("0.5"),
            evidence="owner's ruling",
            detected_at=CLOCK.now(),
        )
    )
    await db_session.flush()
    report = await sx.store(db_session, await sx.scan(db_session), clock=CLOCK)
    assert (report.inserted, report.promoted, report.skipped) == (0, 0, 1)
    db_session.expire_all()
    assert await _rows(db_session) == [
        (old, new, "manual", "active", Decimal("0.5000000000"), "owner's ruling")
    ]


async def test_detect_successions_stores_what_the_rule_accepts(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    old, new = await _base_pair(db_session)
    empty = _write(tmp_path, "successions: []\n")
    assert await sx.detect_successions(db_session, clock=CLOCK, reviewed_path=empty) == 1
    assert [r[:4] for r in await _rows(db_session)] == [(old, new, "auto", "active")]
    assert await sx.detect_successions(db_session, clock=CLOCK, reviewed_path=empty) == 0


# --- the service functions research and trading call -------------------------


async def _stored_chain(db: AsyncSession) -> tuple[int, int, int]:
    await _market(db, [JAN[6], JAN[7], JAN[8], JAN[9], JAN[10], JAN[13]])
    a = await _instrument(db, OLD, "ACME")
    await _bars(db, a, [JAN[6], JAN[7]])
    b = await _instrument(db, NEW, "ACME")
    await _bars(db, b, [JAN[8], JAN[9]], close=Decimal("20"), first_prev=Decimal("100"))
    c = await _instrument(db, THIRD, "ACME")
    await _bars(db, c, [JAN[10], JAN[13]], close=Decimal("20"))
    reviewed = [_reviewed(successor=NEW, effective=JAN[8], factor=Decimal("0.2"))]
    await sx.store(db, await sx.scan(db, reviewed), clock=CLOCK)
    return a, b, c


async def test_successor_of_is_none_before_the_effective_date(db_session: AsyncSession) -> None:
    a, b, _ = await _stored_chain(db_session)
    assert await sx.successor_of(db_session, a, on=date(2025, 1, 7)) is None
    assert await sx.successor_of(db_session, a, on=JAN[8]) == b
    assert await sx.successor_of(db_session, b, on=JAN[9]) is None


async def test_successor_of_ignores_a_needs_factor_succession(db_session: AsyncSession) -> None:
    old, _ = await _base_pair(db_session, first_open=Decimal("21"))
    await sx.store(db_session, await sx.scan(db_session), clock=CLOCK)
    assert await sx.successor_of(db_session, old, on=JAN[10]) is None


async def test_chain_members_walks_the_whole_chain_in_order(db_session: AsyncSession) -> None:
    a, b, c = await _stored_chain(db_session)
    expected = [
        sx.ChainLink(instrument_id=a, effective_date=None, price_factor=None),
        sx.ChainLink(instrument_id=b, effective_date=JAN[8], price_factor=Decimal("0.2000000000")),
        sx.ChainLink(instrument_id=c, effective_date=JAN[10], price_factor=None),
    ]
    for member in (a, b, c):
        assert await sx.chain_members(db_session, member) == expected


async def test_a_needs_factor_link_breaks_the_chain(db_session: AsyncSession) -> None:
    old, new = await _base_pair(db_session, first_open=Decimal("21"))
    await sx.store(db_session, await sx.scan(db_session), clock=CLOCK)
    assert await sx.chain_members(db_session, old) == [
        sx.ChainLink(instrument_id=old, effective_date=None, price_factor=None)
    ]
    assert await sx.chain_members(db_session, new) == [
        sx.ChainLink(instrument_id=new, effective_date=None, price_factor=None)
    ]


# --- migration 0022's CHECKs -------------------------------------------------


@pytest.mark.parametrize(
    ("column", "value", "constraint"),
    [
        ("rule", "'robot'", "ck_instrument_successions_rule"),
        ("status", "'pending'", "ck_instrument_successions_status"),
        ("successor_id", ":old", "ck_instrument_successions_distinct"),
        ("price_factor", "0", "ck_instrument_successions_price_factor_positive"),
        ("price_factor", "-0.5", "ck_instrument_successions_price_factor_positive"),
    ],
)
async def test_every_check_rejects_its_bad_row(
    db_session: AsyncSession, column: str, value: str, constraint: str
) -> None:
    old = await _instrument(db_session, OLD, "ACME")
    new = await _instrument(db_session, NEW, "ACME")
    await db_session.commit()
    values = {
        "predecessor_id": ":old",
        "successor_id": ":new",
        "effective_date": "'2025-01-09'",
        "rule": "'auto'",
        "status": "'active'",
        "price_factor": "NULL",
        "evidence": "'x'",
        "detected_at": "now()",
    } | {column: value}
    sql = (
        f"INSERT INTO instrument_successions ({', '.join(values)}) "
        f"VALUES ({', '.join(values.values())})"
    )
    with pytest.raises(IntegrityError, match=constraint):
        await db_session.execute(text(sql), {"old": old, "new": new})
    await db_session.rollback()


async def test_a_successor_cannot_have_two_predecessors(db_session: AsyncSession) -> None:
    a = await _instrument(db_session, OLD, "ACME")
    b = await _instrument(db_session, NEW, "ACME")
    c = await _instrument(db_session, THIRD, "ACME")
    for pred in (a, c):
        db_session.add(
            InstrumentSuccession(
                predecessor_id=pred,
                successor_id=b,
                effective_date=JAN[9],
                rule="auto",
                status="active",
                price_factor=None,
                evidence="x",
                detected_at=CLOCK.now(),
            )
        )
    with pytest.raises(IntegrityError, match="uq_instrument_successions_successor"):
        await db_session.flush()
    await db_session.rollback()


# --- the dry run --------------------------------------------------------------


async def test_a_dry_run_writes_nothing(db_session: AsyncSession, tmp_path: Path) -> None:
    await _base_pair(db_session, first_open=Decimal("21"))
    await db_session.commit()
    empty = _write(tmp_path, "successions: []\n")
    report = await sx.run_successions(db_session, clock=CLOCK, write=False, reviewed_path=empty)
    assert (len(report.scan.auto), len(report.scan.needs_factor)) == (1, 1)
    assert report.stored is None
    count = await db_session.scalar(select(func.count()).select_from(InstrumentSuccession))
    assert count == 0


async def test_a_dry_run_is_refused_even_if_scan_tried_to_write(
    db_session: AsyncSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The dry run's `SET TRANSACTION READ ONLY` is its second line of defence:

    a `scan` that wrote anyway is refused by Postgres, not merely skipped.
    """
    old, new = await _base_pair(db_session)
    await db_session.commit()

    async def writing_scan(session: AsyncSession, *args: object, **kwargs: object) -> None:
        await session.execute(
            text(
                "INSERT INTO instrument_successions VALUES "
                "(:o, :n, '2025-01-09', 'auto', 'active', NULL, 'x', now())"
            ),
            {"o": old, "n": new},
        )

    monkeypatch.setattr(sx, "scan", writing_scan)
    empty = _write(tmp_path, "successions: []\n")
    with pytest.raises(Exception, match=r"(?i)read-only"):
        await sx.run_successions(db_session, clock=CLOCK, write=False, reviewed_path=empty)


async def test_the_dry_run_report_carries_a_paste_ready_unreviewed_block(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    await _base_pair(db_session, first_open=Decimal("21"))
    await db_session.commit()
    empty = _write(tmp_path, "successions: []\n")
    report = await sx.run_successions(db_session, clock=CLOCK, write=False, reviewed_path=empty)
    lines = sx.render(report)
    block = "\n".join(lines)
    assert "predecessor_isin: INE001A01011" in block
    assert "successor_isin: INE001A01029" in block
    # Pasted unedited, the proposal is refused: a ratio is not a review.
    pasted = _write(tmp_path, "successions:\n" + block.split("successions:\n", 1)[1])
    with pytest.raises(sx.ReviewedFileError, match=r"UNREVIEWED"):
        sx.load_reviewed(pasted)


# --- fix round: RULING 1, store reconciles to the scan -----------------------


async def _row(db: AsyncSession, predecessor: int) -> InstrumentSuccession:
    db.expire_all()
    row = await db.get(InstrumentSuccession, predecessor)
    assert row is not None
    return row


async def test_a_stored_factor_is_cleared_when_an_action_comes_to_cover_the_switch(
    db_session: AsyncSession,
) -> None:
    """The reviewer's probe: the double application, a 100x error for a 0.1 split.

    The file supplies 0.2 while no action exists. Later the split is ingested
    and linked. Research and the engine would apply the action *and* the
    stored factor, so `store` must clear the stored one.
    """
    old, _ = await _base_pair(db_session, first_open=Decimal("20"))
    await sx.store(db_session, await sx.scan(db_session, [_reviewed()]), clock=CLOCK)
    assert (await _row(db_session, old)).price_factor == Decimal("0.2")

    await _action(db_session, isin=OLD, symbol="ACME", ex_date=JAN[9], instrument_id=old)
    report = await sx.store(db_session, await sx.scan(db_session, [_reviewed()]), clock=CLOCK)
    assert (report.cleared, report.inserted, report.promoted, report.changed) == (1, 0, 0, 0)
    row = await _row(db_session, old)
    assert (row.status, row.price_factor) == ("active", None)
    again = await sx.store(db_session, await sx.scan(db_session, [_reviewed()]), clock=CLOCK)
    assert (again.cleared, again.changed, again.skipped) == (0, 0, 1)


async def test_a_manual_row_loses_its_factor_once_an_action_covers_the_switch(
    db_session: AsyncSession,
) -> None:
    # The manual row survives an auto re-detection -- but not with a factor
    # the switch's own action now carries.
    old, new = await _base_pair(db_session, first_open=Decimal("20"))
    db_session.add(
        InstrumentSuccession(
            predecessor_id=old,
            successor_id=new,
            effective_date=JAN[9],
            rule="manual",
            status="active",
            price_factor=Decimal("0.2"),
            evidence="owner's ruling",
            detected_at=CLOCK.now(),
        )
    )
    await _action(db_session, isin=OLD, symbol="ACME", ex_date=JAN[9], instrument_id=old)
    report = await sx.store(db_session, await sx.scan(db_session), clock=CLOCK)
    assert report.cleared == 1
    row = await _row(db_session, old)
    assert (row.rule, row.status, row.price_factor) == ("manual", "active", None)
    assert row.evidence.startswith("owner's ruling; reconciled")


async def test_a_stored_factor_the_scan_no_longer_produces_is_swept(
    db_session: AsyncSession,
) -> None:
    # A cross-prefix pair stored from the file; its entry is then removed, so
    # the scan no longer produces it. A covering action must still clear it.
    old, new = await _base_pair(db_session, new_isin="INE002B01011", first_open=Decimal("20"))
    reviewed = [_reviewed(successor="INE002B01011")]
    await sx.store(db_session, await sx.scan(db_session, reviewed), clock=CLOCK)
    await _action(db_session, isin=OLD, symbol="ACME", ex_date=JAN[9], instrument_id=old)
    found = await sx.scan(db_session)
    assert found.manual == [] and found.auto == []
    report = await sx.store(db_session, found, clock=CLOCK)
    assert report.cleared == 1
    row = await _row(db_session, old)
    assert (row.successor_id, row.price_factor) == (new, None)


async def test_a_changed_reviewed_factor_converges(db_session: AsyncSession) -> None:
    old, _ = await _base_pair(db_session, first_open=Decimal("20"))
    await sx.store(db_session, await sx.scan(db_session, [_reviewed()]), clock=CLOCK)
    fixed = [_reviewed(factor=Decimal("0.25"))]
    report = await sx.store(db_session, await sx.scan(db_session, fixed), clock=CLOCK)
    assert (report.changed, report.inserted) == (1, 0)
    assert (await _row(db_session, old)).price_factor == Decimal("0.25")
    again = await sx.store(db_session, await sx.scan(db_session, fixed), clock=CLOCK)
    assert (again.changed, again.skipped) == (0, 1)


async def test_the_dry_run_plans_the_clear_without_writing(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    old, new = await _base_pair(db_session, first_open=Decimal("20"))
    await sx.store(db_session, await sx.scan(db_session, [_reviewed()]), clock=CLOCK)
    await _action(db_session, isin=OLD, symbol="ACME", ex_date=JAN[9], instrument_id=old)
    await db_session.commit()
    path = _write(
        tmp_path,
        _ENTRY.format(factor='"0.2"', evidence='"NSE record"'),
    )
    report = await sx.run_successions(db_session, clock=CLOCK, write=False, reviewed_path=path)
    assert report.plan is not None
    assert [(c.kind, c.predecessor_id, c.successor_id) for c in report.plan] == [
        ("clear", old, new)
    ]
    assert (await _row(db_session, old)).price_factor == Decimal("0.2")


# --- fix round: I-3, the dry run previews against the scan's own pairs -----


async def test_the_dry_run_previews_the_linker_against_the_scans_own_pairs(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    """I-3: the preview must use the pairs the scan *would* store, not the

    (possibly still empty) table. `instrument_successions` has 0 rows
    throughout this test -- `store` is never called. Fed nothing, `plan_link`
    reads the empty table and correctly predicts 0; `run_successions`'s dry
    run feeds it the scan's own would-be `active` pairs instead, so it
    predicts what the *next* `store` would make relinkable (measured on real
    data: the printed line read 0 against an actual ~1,834).
    """
    _old, _new = await _base_pair(db_session)
    await _action(db_session, isin=THIRD, symbol="ACME", ex_date=JAN[9])
    await db_session.commit()
    empty = _write(tmp_path, "successions: []\n")

    # Unfed (the bug): the table really is empty, so there is no chain yet.
    unfed = await plan_link(db_session)
    assert (unfed.exact, unfed.relinked) == (0, 0)

    report = await sx.run_successions(db_session, clock=CLOCK, write=False, reviewed_path=empty)
    assert len(report.scan.auto) == 1
    assert report.link is not None
    assert (report.link.exact, report.link.relinked) == (0, 1)
    count = await db_session.scalar(select(func.count()).select_from(InstrumentSuccession))
    assert count == 0


# --- Task 2: the linker interacts with RULING 1, never doubling the factor ---


async def test_the_linker_does_not_double_count_a_cleared_reviewed_factor(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """RULING 1 (Task 1) meets Task 2's linker.

    `store`'s own coverage check (through `scan` -> `action_matches_chain`)
    clears a reviewed factor once a covering action exists, **whether or not
    that action has been physically linked yet**: `scan` reads the action's
    raw `isin`/`symbol`, never `corporate_actions.instrument_id`. Task 2's
    linker then catches the same action up for its own reason (Task 4's
    applier finds a split only by `instrument_id`), using the identical
    predicate -- never a second match. Confirms the order is harmless either
    way: nothing is cleared twice, and the physical link does not retrigger
    a clear.

    `link_instruments` is monkeypatched live (M-4): pass 2 is gated by
    `successions_live`, off by default, and this test is about pass 2's own
    behaviour, not the gate.
    """
    monkeypatch.setattr(
        "paperbull.market_data.corporate_actions.service.get_settings",
        lambda: Settings(successions_live=True),
    )
    old, _new = await _base_pair(db_session, first_open=Decimal("20"))
    await sx.store(db_session, await sx.scan(db_session, [_reviewed()]), clock=CLOCK)
    assert (await _row(db_session, old)).price_factor == Decimal("0.2")

    # Filed under a third ISIN, unlinked -- exactly the real HDFCBANK shape.
    action_id = await _action(db_session, isin=THIRD, symbol="ACME", ex_date=JAN[9])
    action = await db_session.get(CorporateAction, action_id)
    assert action is not None and action.instrument_id is None

    cleared = await sx.store(db_session, await sx.scan(db_session, [_reviewed()]), clock=CLOCK)
    assert (cleared.cleared, cleared.changed) == (1, 0)
    row = await _row(db_session, old)
    assert (row.status, row.price_factor) == ("active", None)

    link_report = await CorporateActionsService(db_session, CLOCK).link_instruments()
    assert link_report.relinked == 1
    db_session.expire_all()
    action = await db_session.get(CorporateAction, action_id)
    assert action is not None and action.instrument_id == old

    # A third `store`, now against a physically linked action, changes nothing.
    again = await sx.store(db_session, await sx.scan(db_session, [_reviewed()]), clock=CLOCK)
    assert (again.cleared, again.changed, again.skipped) == (0, 0, 1)
    assert (await _row(db_session, old)).price_factor is None


# --- fix round: RULING 3, reviewed gaps and consolidations -------------------

GAP_SESSIONS = [date(2025, 1, d) for d in (6, 7, 8, 9, 10, 13, 14, 15, 16, 17)]


def _gap(entry: sx.ReviewedSuccession, reason: str | None) -> sx.ReviewedSuccession:
    return sx.ReviewedSuccession(
        predecessor_isin=entry.predecessor_isin,
        successor_isin=entry.successor_isin,
        effective_date=entry.effective_date,
        factor=entry.factor,
        evidence=entry.evidence,
        gap_reason=reason,
    )


@pytest.mark.parametrize(
    ("first", "accepted"), [(date(2025, 1, 14), True), (date(2025, 1, 15), False)]
)
async def test_a_reviewed_gap_may_span_at_most_five_sessions(
    db_session: AsyncSession, first: date, accepted: bool
) -> None:
    await _market(db_session, GAP_SESSIONS)
    old = await _instrument(db_session, OLD, "ACME")
    await _bars(db_session, old, [date(2025, 1, 6)])
    new = await _instrument(db_session, NEW, "ACME")
    await _bars(db_session, new, [first, date(2025, 1, 17)], first_prev=Decimal("100"))
    # 6 Jan -> 14 Jan: 7, 8, 9, 10, 13 = 5 sessions. 6 Jan -> 15 Jan: 6.
    entry = _gap(_reviewed(effective=first, factor=None), "no trade on the ex-date")
    if accepted:
        found = await sx.scan(db_session, [entry])
        assert [(s.predecessor_id, s.successor_id, s.rule) for s in found.manual] == [
            (old, new, "manual")
        ]
    else:
        with pytest.raises(sx.ReviewedFileError, match=r"6 sessions between"):
            await sx.scan(db_session, [entry])


async def test_a_reviewed_gap_needs_a_reason(db_session: AsyncSession) -> None:
    await _base_pair(db_session, new_days=[JAN[10]])
    entry = _reviewed(effective=JAN[10], factor=None)
    with pytest.raises(sx.ReviewedFileError, match=r"needs gap_reason"):
        await sx.scan(db_session, [entry])
    found = await sx.scan(db_session, [_gap(entry, "SME to main board: no trade on 9 Jan")])
    assert len(found.manual) == 1
    assert "gap: SME to main board" in found.manual[0].evidence


async def test_an_action_ex_inside_a_reviewed_gap_covers_the_switch(
    db_session: AsyncSession,
) -> None:
    # DRCSYSTEMS: the split went ex on 9 Jan, a session neither ISIN traded.
    old, _ = await _base_pair(db_session, new_days=[JAN[10]], first_open=Decimal("20"))
    await _action(db_session, isin=OLD, symbol="ACME", ex_date=JAN[9], instrument_id=old)
    with_factor = _gap(_reviewed(effective=JAN[10]), "ex-date 9 Jan, no trade")
    found = await sx.scan(db_session, [with_factor])
    assert [(s.status, s.price_factor) for s in found.manual] == [("active", None)]
    assert len(found.conflicts) == 1


def test_a_consolidation_factor_needs_its_record(tmp_path: Path) -> None:
    body = _ENTRY.format(factor='"10"', evidence='"NSE record"')
    with pytest.raises(sx.ReviewedFileError, match=r"must be > 0 and <= 1"):
        sx.load_reviewed(_write(tmp_path, body))
    cited = body + '    consolidation_record: "NSE: Consolidation From Re 1 To Rs 10"\n'
    [entry] = sx.load_reviewed(_write(tmp_path, cited))
    assert entry.factor == Decimal("10")
    below = _ENTRY.format(factor='"0.5"', evidence='"x"') + '    consolidation_record: "y"\n'
    with pytest.raises(sx.ReviewedFileError, match=r"only for a factor above 1"):
        sx.load_reviewed(_write(tmp_path, below))


async def test_a_reviewed_consolidation_is_stored_with_its_factor(
    db_session: AsyncSession,
) -> None:
    old, _ = await _base_pair(db_session, first_open=Decimal("1000"))
    entry = sx.ReviewedSuccession(
        predecessor_isin=OLD,
        successor_isin=NEW,
        effective_date=JAN[9],
        factor=Decimal("10"),
        evidence="NSE record",
        consolidation_record="Consolidation From Re 1 To Rs 10",
    )
    await sx.store(db_session, await sx.scan(db_session, [entry]), clock=CLOCK)
    row = await _row(db_session, old)
    assert (row.status, row.price_factor) == ("active", Decimal("10"))


# --- fix round: RULING 4, the factor sanity check ----------------------------


async def test_a_typed_factor_that_disagrees_with_the_switch_is_refused(
    db_session: AsyncSession,
) -> None:
    # The switch is 100 -> 20 (0.2). "0.02" is the typo the check exists for.
    await _base_pair(db_session, first_open=Decimal("20"))
    with pytest.raises(sx.ReviewedFileError, match=r"disagrees with factor 0.02"):
        await sx.scan(db_session, [_reviewed(factor=Decimal("0.02"))])


@pytest.mark.parametrize(
    ("first_open", "ok"),
    [
        (Decimal("15"), True),  # 0.15 / 0.2 = 0.75, the low edge
        (Decimal("14.9"), False),
        (Decimal("26.66"), True),  # 0.2666 / 0.2 = 1.333
        (Decimal("26.7"), False),
    ],
)
async def test_the_sanity_band_edges(
    db_session: AsyncSession, first_open: Decimal, ok: bool
) -> None:
    await _base_pair(db_session, first_open=first_open)
    if ok:
        assert len((await sx.scan(db_session, [_reviewed()])).auto) == 1
    else:
        with pytest.raises(sx.ReviewedFileError, match=r"disagrees"):
            await sx.scan(db_session, [_reviewed()])


async def test_nse_prev_close_that_states_another_factor_is_refused(
    db_session: AsyncSession,
) -> None:
    # NSE carried prev_close 10 against a last close of 100: it says 0.1.
    await _base_pair(db_session, first_open=Decimal("20"), first_prev=Decimal("10"))
    with pytest.raises(sx.ReviewedFileError, match=r"prev_close 10.0000 states factor 0.1000"):
        await sx.scan(db_session, [_reviewed()])


# --- fix round: RULING 7, fund-house re-issues are listed ---------------------


async def test_a_fund_house_reissue_is_listed_and_its_crossed_sibling_is_not(
    db_session: AsyncSession,
) -> None:
    await _market(db_session, [JAN[6], JAN[7], JAN[8], JAN[9], JAN[10]])
    a1 = await _instrument(db_session, "INF109KB10T8", "OLDNIFTY")
    await _bars(db_session, a1, [JAN[7], JAN[8]], close=Decimal("100"))
    a2 = await _instrument(db_session, "INF109KB1WY5", "OLDBANK")
    await _bars(db_session, a2, [JAN[7], JAN[8]], close=Decimal("50"))
    b1 = await _instrument(db_session, "INF109KC19U5", "NIFTYETF")
    await _bars(db_session, b1, [JAN[9], JAN[10]], close=Decimal("101"), first_prev=Decimal("100"))
    b2 = await _instrument(db_session, "INF109KC11V0", "BANKETF")
    await _bars(db_session, b2, [JAN[9], JAN[10]], close=Decimal("49"), first_prev=Decimal("50"))
    found = await sx.scan(db_session)
    assert found.auto == []
    assert sorted(
        (c.predecessor_id, c.successor_id, c.failed, c.prev_continuous) for c in found.review
    ) == [
        (a1, b1, ("symbol", "prefix"), True),
        (a2, b2, ("symbol", "prefix"), True),
    ]
