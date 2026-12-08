"""Research reads one company across an ISIN change (ISIN-successions Task 3).

A face-value split usually gives an NSE company a new ISIN, and so a new
`instruments` row whose bars start on the switch day. These tests pin what
`research` makes of an `instrument_successions` row:

- **continuity**: the stitched, adjusted series equals, value for value, a
  single listing that never changed ISIN, in all three shapes (a split at the
  switch, a split inside the old series, a reviewed succession factor);
- **point-in-time**: a succession effective after `as_of` is invisible, and a
  Hypothesis property deletes every row dated after `as_of` and requires
  every read to be unchanged. **That property is the only cover for
  `chain_at`'s fence**: `pit.py` delegates to it, so the AST fence in
  `test_pit.py` cannot see it;
- **`needs_factor` is not a link**.

**Every expected value is a literal, derived in the comment beside it.** The
fixtures are ramps chosen so that the right answer is `100 + i`: an old
listing at `500 + 5i` under a 1:5 split (`price_factor` 0.2, the reciprocal
convention) reads `100 + i`, and the new listing continues the ramp.
"""

from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from itertools import pairwise

import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.candles.queries import Candle
from paperbull.market_data.corporate_actions.models import CorporateAction
from paperbull.market_data.corporate_actions.parser import ActionKind
from paperbull.market_data.instruments.models import Instrument, InstrumentSuccession
from paperbull.market_data.instruments.successions import ChainLink
from paperbull.market_data.sessions import AssetClass
from paperbull.research.chains import (
    average_turnover,
    canonical_ids,
    chain_at,
    chains_at,
    listing_at,
    succeeded,
    superseded,
)
from paperbull.research.factors import risk_adjusted_momentum
from paperbull.research.pit import PointInTimeData, Since

NOW = datetime(2026, 11, 1, 9, 0, tzinfo=UTC)
TURNOVER = Decimal("1000000.00")


def weekdays(anchor: date, count: int) -> list[date]:
    """`count` consecutive weekdays from `anchor` inclusive."""
    days: list[date] = []
    day = anchor
    while len(days) < count:
        if day.weekday() < 5:
            days.append(day)
        day += timedelta(days=1)
    return days


DAYS = weekdays(date(2026, 1, 5), 30)  # 2026-01-05 .. 2026-02-13
SWITCH = DAYS[10]  # 2026-01-19: the successor's first bar, the effective date


# ---------------------------------------------------------------- fixtures --


async def make_instrument(
    db_session: AsyncSession,
    *,
    symbol: str,
    isin: str,
    listing_date: date | None = None,
    asset_class: str = AssetClass.NSE_EQUITY,
) -> Instrument:
    instrument = Instrument(
        isin=isin,
        symbol=symbol,
        name=symbol,
        series="EQ",
        listing_date=listing_date,
        symbol_as_of=date(2026, 1, 1),
        asset_class=asset_class,
        created_at=NOW,
        updated_at=NOW,
    )
    db_session.add(instrument)
    await db_session.flush()
    return instrument


async def make_bar(
    db_session: AsyncSession,
    instrument_id: int,
    day: date,
    close: Decimal | str,
    *,
    volume: int = 1000,
    turnover: Decimal = TURNOVER,
) -> None:
    price = Decimal(close)
    db_session.add(
        CandleDaily(
            instrument_id=instrument_id,
            trade_date=day,
            open=price,
            high=price,
            low=price,
            close=price,
            prev_close=price,
            volume=volume,
            turnover=turnover,
            source="test",
        )
    )


async def make_action(
    db_session: AsyncSession,
    instrument: Instrument,
    ex_date: date,
    factor: str,
    *,
    kind: ActionKind = ActionKind.SPLIT,
) -> None:
    db_session.add(
        CorporateAction(
            instrument_id=instrument.id,
            isin=instrument.isin,
            symbol=instrument.symbol,
            ex_date=ex_date,
            kind=kind.value,
            price_factor=Decimal(factor),
            subject=f"fixture {kind.value} {factor}",
            created_at=NOW,
        )
    )
    await db_session.flush()


async def make_succession(
    db_session: AsyncSession,
    predecessor: Instrument,
    successor: Instrument,
    effective: date,
    *,
    factor: str | None = None,
    status: str = "active",
    rule: str = "auto",
) -> None:
    db_session.add(
        InstrumentSuccession(
            predecessor_id=predecessor.id,
            successor_id=successor.id,
            effective_date=effective,
            rule=rule,
            status=status,
            price_factor=Decimal(factor) if factor is not None else None,
            evidence="fixture",
            detected_at=NOW,
        )
    )
    await db_session.flush()


def closes(candles: Sequence[Candle]) -> list[Decimal]:
    return [candle.close for candle in candles]


RAMP = [Decimal(100 + i) for i in range(15)]
"""The answer every continuity fixture below must give over `DAYS[:15]`."""


async def jump_at_switch(db_session: AsyncSession, tag: str) -> tuple[Instrument, Instrument]:
    """MCX's shape: a 1:5 split goes ex on the successor's first bar, linked to
    the predecessor (S-C). The old listing closes `500 + 5i` on `DAYS[0..9]`;
    the new one opens the switch at a fifth of that and continues the ramp,
    `100 + i` on `DAYS[10..14]`."""
    prefix = f"INE{tag}"[:9].ljust(9, "X")  # 12 characters: the column's width
    old = await make_instrument(db_session, symbol=tag, isin=f"{prefix}011")
    new = await make_instrument(db_session, symbol=tag, isin=f"{prefix}029")
    for i in range(10):
        await make_bar(db_session, old.id, DAYS[i], Decimal(500 + 5 * i))
    for i in range(10, 15):
        await make_bar(db_session, new.id, DAYS[i], Decimal(100 + i), volume=5000)
    await make_action(db_session, old, SWITCH, "0.2")
    await make_succession(db_session, old, new, SWITCH)
    return old, new


# ------------------------------------------------------------- continuity --


async def test_a_split_at_the_switch_reads_as_one_continuous_series(
    db_session: AsyncSession,
) -> None:
    """The jump shape, read after the switch: no return below -20 %, and the
    split scales the old listing's history **once**.

    Unadjusted, the switch day reads 545 -> 110, a -79.8 % return. Adjusted
    once (x 0.2) the old bars read `100 + i`, the ramp. Scaled twice they
    would read `20 + i/5`. Volume moves the other way: 1000 / 0.2 = 5000, the
    new listing's own volume.
    """
    _old, new = await jump_at_switch(db_session, "JUMPCO")
    await db_session.commit()

    out = await PointInTimeData(db_session, DAYS[14]).candles(new.id, 50)

    assert [c.trade_date for c in out] == DAYS[:15]
    assert closes(out) == RAMP
    assert {c.volume for c in out} == {5000}
    worst = min(b.close / a.close - 1 for a, b in pairwise(out))
    assert worst > Decimal("-0.2")
    since = await PointInTimeData(db_session, DAYS[14]).candles_since(new.id, Since(DAYS[3]))
    assert since == out[3:]


async def test_a_switch_split_filed_under_both_isins_scales_the_history_once(
    db_session: AsyncSession,
) -> None:
    """Fix wave W-R4: the jump shape, with the same 1:5 split filed a second
    time under the new ISIN, ex the switch day. One event: the old bars read
    `100 + i`, the ramp. Taking both rows, as before the fix, they read
    `500 + 5i` x 0.04 = `20 + i/5`, and the engine's migration agrees with
    research only if both count it once.
    """
    _old, new = await jump_at_switch(db_session, "DUALCO")
    await make_action(db_session, new, SWITCH, "0.2")
    await db_session.commit()

    out = await PointInTimeData(db_session, DAYS[14]).candles(new.id, 50)

    assert closes(out) == RAMP


async def test_a_stitched_series_equals_one_listing_that_never_changed_isin(
    db_session: AsyncSession,
) -> None:
    """Value for value, every field: the chain is indistinguishable from a
    single listing carrying the same bars and the same action."""
    _old, new = await jump_at_switch(db_session, "CHAINCO")
    single = await make_instrument(db_session, symbol="SINGLE", isin="INESINGLE019")
    for i in range(10):
        await make_bar(db_session, single.id, DAYS[i], Decimal(500 + 5 * i))
    for i in range(10, 15):
        await make_bar(db_session, single.id, DAYS[i], Decimal(100 + i), volume=5000)
    await make_action(db_session, single, SWITCH, "0.2")
    await db_session.commit()

    for as_of in (DAYS[10], DAYS[12], DAYS[14]):
        pit = PointInTimeData(db_session, as_of)
        assert await pit.candles(new.id, 50) == await pit.candles(single.id, 50)
        assert await pit.candles(new.id, 3) == await pit.candles(single.id, 3)
        assert await pit.candles_since(new.id, Since(DAYS[2])) == await pit.candles_since(
            single.id, Since(DAYS[2])
        )


async def test_a_split_inside_the_old_series_is_read_from_the_predecessor(
    db_session: AsyncSession,
) -> None:
    """HDFCBANK's continuous shape: the 1:2 split goes ex on the old listing
    (`DAYS[8]`), and the ISIN changes two sessions later with no jump.

    Old: `200 + 2i` on `DAYS[0..7]`, then 108 and 109 post-split; new:
    `100 + i` on `DAYS[10..14]`. Adjusted by 0.5 the first eight read
    `100 + i`, so the whole read is the ramp. **The split is filed under the
    predecessor and read through the successor**, which is the case "factors
    from every chain member" exists for: with the queried id's factors only,
    the first eight would read `200 + 2i`.
    """
    old = await make_instrument(db_session, symbol="CONTCO", isin="INECONTC1011")
    new = await make_instrument(db_session, symbol="CONTCO", isin="INECONTC1029")
    for i in range(8):
        await make_bar(db_session, old.id, DAYS[i], Decimal(200 + 2 * i))
    for i in (8, 9):
        await make_bar(db_session, old.id, DAYS[i], Decimal(100 + i))
    for i in range(10, 15):
        await make_bar(db_session, new.id, DAYS[i], Decimal(100 + i))
    await make_action(db_session, old, DAYS[8], "0.5")
    await make_succession(db_session, old, new, SWITCH)
    await db_session.commit()

    out = await PointInTimeData(db_session, DAYS[14]).candles(new.id, 50)

    assert [c.trade_date for c in out] == DAYS[:15]
    assert closes(out) == RAMP


async def test_a_reviewed_succession_factor_is_a_split_dated_the_switch(
    db_session: AsyncSession,
) -> None:
    """S-B: no action row, a reviewed `price_factor` of 0.2 on the succession.

    It scales every bar before `effective_date` exactly as a split with that
    ex-date would: `500 + 5i` reads `100 + i`. Before the switch it is not in
    force, so on `DAYS[9]` the old listing reads raw.
    """
    old = await make_instrument(db_session, symbol="REVCO", isin="INEREVCO1011")
    new = await make_instrument(db_session, symbol="REVCO", isin="INEREVCO1029")
    for i in range(10):
        await make_bar(db_session, old.id, DAYS[i], Decimal(500 + 5 * i))
    for i in range(10, 15):
        await make_bar(db_session, new.id, DAYS[i], Decimal(100 + i))
    await make_succession(db_session, old, new, SWITCH, factor="0.2", rule="manual")
    await db_session.commit()

    assert closes(await PointInTimeData(db_session, DAYS[14]).candles(new.id, 50)) == RAMP
    before = await PointInTimeData(db_session, DAYS[9]).candles(old.id, 50)
    assert closes(before) == [Decimal(500 + 5 * i) for i in range(10)]


async def test_a_needs_factor_succession_is_not_stitched(db_session: AsyncSession) -> None:
    """S-B: a jump with no factor is not a link. The new listing reads only
    its own five bars, the old one its own ten, raw, and both stay in the
    universe -- the old one as an ordinary name that stopped trading."""
    old = await make_instrument(db_session, symbol="NEEDCO", isin="INENEEDC1011")
    new = await make_instrument(db_session, symbol="NEEDCO", isin="INENEEDC1029")
    for i in range(10):
        await make_bar(db_session, old.id, DAYS[i], Decimal(500 + 5 * i))
    for i in range(10, 15):
        await make_bar(db_session, new.id, DAYS[i], Decimal(100 + i))
    await make_succession(db_session, old, new, SWITCH, status="needs_factor")
    await db_session.commit()

    pit = PointInTimeData(db_session, DAYS[14])
    assert closes(await pit.candles(new.id, 50)) == [Decimal(100 + i) for i in range(10, 15)]
    assert closes(await pit.candles(old.id, 50)) == [Decimal(500 + 5 * i) for i in range(10)]
    members = {m.instrument_id for m in await pit.universe()}
    assert {old.id, new.id} <= members
    assert await chain_at(db_session, new.id, DAYS[14]) == (ChainLink(new.id, None, None),)


async def test_lookback_counts_bars_across_the_chain(db_session: AsyncSession) -> None:
    """Catalogue D's 253/252 boundary, across a switch.

    `risk_adjusted_momentum` needs 253 closes (a 252-session return needs
    two ends). LONGCO has 248 old bars and 5 new: 253, so the factor scores.
    SHORTCO has 247 old and 5 new: 252, so it is `None`. A read that counted
    the new listing's own bars would hand both 5 closes and both would be
    `None`: the pair is what makes the first assertion mean something.
    """
    days = weekdays(date(2025, 1, 1), 253)
    long_old = await make_instrument(db_session, symbol="LONGCO", isin="INELONGC1011")
    long_new = await make_instrument(db_session, symbol="LONGCO", isin="INELONGC1029")
    short_old = await make_instrument(db_session, symbol="SHORTCO", isin="INESHORT1011")
    short_new = await make_instrument(db_session, symbol="SHORTCO", isin="INESHORT1029")
    for i, day in enumerate(days):
        price = Decimal(100 + i)
        await make_bar(db_session, (long_old if i < 248 else long_new).id, day, price)
        if i >= 1:
            await make_bar(db_session, (short_old if i < 248 else short_new).id, day, price)
    await make_succession(db_session, long_old, long_new, days[248])
    await make_succession(db_session, short_old, short_new, days[248])
    await db_session.commit()

    pit = PointInTimeData(db_session, days[-1])
    long_read = await pit.candles(long_new.id, 253)
    short_read = await pit.candles(short_new.id, 253)
    assert len(long_read) == 253
    assert long_read[0].trade_date == days[0]
    assert len(short_read) == 252
    assert risk_adjusted_momentum(long_read) is not None
    assert risk_adjusted_momentum(short_read) is None
    assert len(await pit.candles(long_new.id, 6)) == 6


# ---------------------------------------------------------- point in time --


async def test_before_the_switch_the_old_listing_reads_as_it_did_and_the_new_reads_empty(
    db_session: AsyncSession,
) -> None:
    """On `DAYS[9]` the succession has not happened. The old listing's ten bars
    read raw (the split's ex-date is after `as_of`), the new listing has no
    history, and the chain is the old listing alone. On the switch day itself
    the chain is joined: the new listing reads eleven bars, the ramp's first
    eleven."""
    old, new = await jump_at_switch(db_session, "PITCO")
    await db_session.commit()

    before = PointInTimeData(db_session, DAYS[9])
    assert closes(await before.candles(old.id, 50)) == [Decimal(500 + 5 * i) for i in range(10)]
    assert await before.candles(new.id, 50) == []
    assert await chain_at(db_session, old.id, DAYS[9]) == (ChainLink(old.id, None, None),)
    assert await chain_at(db_session, new.id, DAYS[9]) == (ChainLink(new.id, None, None),)

    on = PointInTimeData(db_session, SWITCH)
    assert closes(await on.candles(new.id, 50)) == RAMP[:11]
    assert await chain_at(db_session, old.id, SWITCH) == (
        ChainLink(old.id, None, None),
        ChainLink(new.id, SWITCH, None),
    )


# The Hypothesis fixture: a chain A -> B -> C and a lone D, with an action of
# every kind the fence must hold back. Seeded once; `db_session` is shared
# across examples, as in test_pit.py.
#
# **Both switches fall on a Wednesday (DAYS[12] = 2026-01-21, DAYS[22] =
# 2026-02-04), and that is load-bearing** (review finding 1). `as_of` is drawn
# from weekdays, so a Monday switch leaves the closest `as_of` three calendar
# days early, and a fence moved one day early (`<= as_of + 1 day`) crossed it
# unseen. A mid-week switch puts `as_of` one day before it. C also carries a
# `listing_date` (DAYS[27]) after its switch, the shape T3-R8 admits.
_PROP_SWITCH_AB = DAYS[12]
_PROP_SWITCH_BC = DAYS[22]
_PROP_TAGS = ("PROPA", "PROPB", "PROPC", "PROPD")


async def _seed_chain_property(db_session: AsyncSession) -> list[Instrument]:
    found = (
        await db_session.scalars(select(Instrument).where(Instrument.symbol.in_(_PROP_TAGS)))
    ).all()
    if found:
        return sorted(found, key=lambda instrument: instrument.symbol)
    a, b, c, d = [
        await make_instrument(db_session, symbol=tag, isin=f"INE{tag}011") for tag in _PROP_TAGS
    ]
    for i, day in enumerate(DAYS):
        owner = a if i < 12 else b if i < 22 else c
        await make_bar(db_session, owner.id, day, Decimal(1000 - 7 * i), volume=100 + i)
        await make_bar(db_session, d.id, day, Decimal(300 + i), volume=50 + i)
    await make_action(db_session, a, _PROP_SWITCH_AB, "0.2")  # a split at the A -> B switch
    await make_action(db_session, b, DAYS[16], "0.5", kind=ActionKind.BONUS)  # in B's series
    await make_action(db_session, c, DAYS[26], "0.5")  # in C's series
    await make_action(db_session, d, DAYS[12], "0.25")  # an unrelated listing
    await make_succession(db_session, a, b, _PROP_SWITCH_AB)
    await make_succession(db_session, b, c, _PROP_SWITCH_BC, factor="0.1", rule="manual")
    c.listing_date = DAYS[27]
    await db_session.commit()
    return [a, b, c, d]


async def _reads(db_session: AsyncSession, ids: Sequence[int], as_of: date) -> dict[str, object]:
    pit = PointInTimeData(db_session, as_of)
    out: dict[str, object] = {}
    for instrument_id in ids:
        out[f"candles {instrument_id} 40"] = await pit.candles(instrument_id, 40)
        out[f"candles {instrument_id} 7"] = await pit.candles(instrument_id, 7)
        out[f"since {instrument_id}"] = await pit.candles_since(instrument_id, Since(DAYS[4]))
        out[f"chain {instrument_id}"] = await chain_at(db_session, instrument_id, as_of)
    out["universe"] = sorted(m.instrument_id for m in await pit.universe())
    out["index universe"] = [
        m.instrument_id for m in await pit.index_universe(size=4, lookback_days=6, min_sessions=4)
    ]
    out["superseded"] = await superseded(db_session, as_of)
    out["succeeded"] = await succeeded(db_session, as_of)
    out["chains"] = await chains_at(db_session, as_of)
    out["canonical"] = await canonical_ids(db_session, ids, end=as_of)
    return out


@pytest.mark.timeout(300)
@settings(
    deadline=None, max_examples=60, suppress_health_check=[HealthCheck.function_scoped_fixture]
)
@given(index=st.integers(min_value=0, max_value=len(DAYS) - 1))
@example(index=11)  # the Tuesday before A -> B
@example(index=21)  # the Tuesday before B -> C, whose 0.1 factor would rescale B
async def test_truncating_every_row_after_as_of_changes_no_read(
    db_session: AsyncSession, index: int
) -> None:
    """**The behavioural cover for `chain_at`'s fence, and its only one.**

    `pit.py` reads chains through `research/chains.py` and selects no
    succession itself, so `test_every_time_series_query_is_fenced_at_as_of`
    has nothing to read. This property is what holds the fence instead: every
    read at `as_of` must be identical after deleting every row dated after
    `as_of` -- candles, corporate actions **and successions**. A read that
    could see a succession effective after `as_of` (B -> C, effective
    `DAYS[22]`, carries a 0.1 factor that would rescale all of B's history)
    changes the moment the row is gone. The two `@example`s pin the Tuesday
    before each Wednesday switch, so a fence one calendar day early is always
    tried, not only when Hypothesis happens to draw it.

    `listing` is deliberately absent: it is not truncation-invariant, by
    ruling (T3-R5, `chains.listing_at`'s docstring).

    The deletes run in a savepoint that is rolled back, and the counts are
    re-asserted each example so a vacuous fixture cannot pass.
    """
    as_of = DAYS[index]
    instruments = await _seed_chain_property(db_session)
    ids = [instrument.id for instrument in instruments]
    assert (await db_session.scalar(select(func.count()).select_from(InstrumentSuccession))) == 2
    assert (await db_session.scalar(select(func.count()).select_from(CandleDaily))) == 60

    full = await _reads(db_session, ids, as_of)
    nested = await db_session.begin_nested()
    removed = (
        await db_session.execute(delete(CandleDaily).where(CandleDaily.trade_date > as_of))
    ).rowcount
    await db_session.execute(delete(CorporateAction).where(CorporateAction.ex_date > as_of))
    await db_session.execute(
        delete(InstrumentSuccession).where(InstrumentSuccession.effective_date > as_of)
    )
    truncated = await _reads(db_session, ids, as_of)
    await nested.rollback()

    assert removed == 2 * (len(DAYS) - 1 - index)
    assert truncated == full


# --------------------------------------------------- the chain functions --


async def test_a_chain_of_three_is_fenced_link_by_link(db_session: AsyncSession) -> None:
    """`chain_at` from any member gives the whole chain known on `as_of`, and
    `canonical_ids` gives its last member: the listing trading on that date."""
    a, b, c, _d = await _seed_chain_property(db_session)
    whole = (
        ChainLink(a.id, None, None),
        ChainLink(b.id, _PROP_SWITCH_AB, None),
        ChainLink(c.id, _PROP_SWITCH_BC, Decimal("0.1")),
    )
    for member in (a, b, c):
        assert await chain_at(db_session, member.id, DAYS[29]) == whole
    assert await chain_at(db_session, a.id, DAYS[21]) == whole[:2]
    assert await chain_at(db_session, c.id, DAYS[21]) == (ChainLink(c.id, None, None),)
    assert await chain_at(db_session, a.id, DAYS[11]) == whole[:1]
    assert await canonical_ids(db_session, [a.id, b.id, c.id], end=DAYS[29]) == {
        a.id: c.id,
        b.id: c.id,
        c.id: c.id,
    }
    assert await canonical_ids(db_session, [a.id, b.id, c.id], end=DAYS[15]) == {
        a.id: b.id,
        b.id: b.id,
        c.id: c.id,
    }
    assert await chains_at(db_session, DAYS[29]) == {c.id: (a.id, b.id, c.id)}
    assert await chains_at(db_session, DAYS[11]) == {}
    assert await superseded(db_session, DAYS[21]) == {a.id}
    assert await superseded(db_session, DAYS[22]) == {a.id, b.id}
    assert await succeeded(db_session, DAYS[21]) == {b.id}
    assert await succeeded(db_session, DAYS[22]) == {b.id, c.id}


async def test_the_listing_of_an_isin_is_the_one_trading_on_the_date(
    db_session: AsyncSession,
) -> None:
    """`listing_at` names a listing by today's ISIN, and answers with the
    member trading on `as_of`: from any member, before or after a switch."""
    a, b, c, _d = await _seed_chain_property(db_session)
    for isin in (a.isin, b.isin, c.isin):
        assert await listing_at(db_session, isin, DAYS[11]) == a.id
        assert await listing_at(db_session, isin, DAYS[12]) == b.id
        assert await listing_at(db_session, isin, DAYS[21]) == b.id
        assert await listing_at(db_session, isin, DAYS[22]) == c.id
    assert await listing_at(db_session, "INENOSUCH011", DAYS[22]) is None


async def test_average_turnover_spans_the_chain(db_session: AsyncSession) -> None:
    """The last 20 bars of the company, not of one listing: 15 old bars at
    ₹100 and 5 new at ₹300 average (1500 + 1500) / 20 = ₹150."""
    days = weekdays(date(2026, 3, 2), 25)
    old = await make_instrument(db_session, symbol="ADTVCO", isin="INEADTVC1011")
    new = await make_instrument(db_session, symbol="ADTVCO", isin="INEADTVC1029")
    for day in days[:20]:
        await make_bar(db_session, old.id, day, "10", turnover=Decimal("100"))
    for day in days[20:]:
        await make_bar(db_session, new.id, day, "10", turnover=Decimal("300"))
    await db_session.commit()

    assert await average_turnover(db_session, [old.id, new.id], days[-1]) == Decimal("150.00")
    assert await average_turnover(db_session, [new.id], days[-1]) == Decimal("300.00")
    assert await average_turnover(db_session, [old.id, new.id], days[19]) == Decimal("100.00")
    assert await average_turnover(db_session, [new.id], days[19]) is None
