from datetime import UTC, date, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.instruments.models import Instrument, InstrumentSymbolChange
from paperbull.market_data.sessions import AssetClass
from paperbull.research.universe import UniverseMember, universe_at
from tests.research.test_chains import make_succession

NOW = datetime(2026, 11, 1, 9, 0, tzinfo=UTC)


# No shared instrument factory exists in this test package (there is no
# tests/research/factories.py) -- this is a minimal local stand-in for the
# brief's `make_instrument`, scoped to this module, matching the pattern used
# in tests/market_data/test_candle_queries.py and tests/trading/test_schema.py.
async def make_instrument(
    db_session: AsyncSession,
    *,
    symbol: str,
    isin: str,
    asset_class: str = AssetClass.NSE_EQUITY,
    symbol_as_of: date = date(2026, 1, 1),
    series: str = "EQ",
) -> Instrument:
    instrument = Instrument(
        isin=isin,
        symbol=symbol,
        name=symbol,
        series=series,
        symbol_as_of=symbol_as_of,
        asset_class=asset_class,
        created_at=NOW,
        updated_at=NOW,
    )
    db_session.add(instrument)
    await db_session.flush()
    return instrument


async def test_a_since_delisted_instrument_is_in_a_historical_universe(
    db_session: AsyncSession,
) -> None:
    """Survivorship bias, made impossible rather than unlikely.

    An instrument suspended *today* still existed at `as_of`, and excluding
    it is how a backtest quietly drops its losers.
    """
    live = await make_instrument(db_session, symbol="ALIVE", isin="INEALIVE001")
    gone = await make_instrument(db_session, symbol="GONE", isin="INEGONE0001")
    gone.is_suspended = True
    await db_session.commit()

    members = await universe_at(db_session, date(2026, 10, 1))
    ids = {m.instrument_id for m in members}
    assert live.id in ids
    assert gone.id in ids, "a since-suspended instrument was dropped from history"


async def test_the_symbol_is_the_one_in_use_at_that_date(db_session: AsyncSession) -> None:
    """The rename log, not the current `symbol`, decides the historical name.

    RENAMEDCO was ORIGCO until the rename on 2026-09-01 (logged in
    `InstrumentSymbolChange`, exactly as `InstrumentsService._rename` writes
    it). A query for a date before the rename must see ORIGCO -- printing
    today's name here would be a company that was renamed showing up under a
    name it had not yet adopted on that historical date.
    """
    inst = await make_instrument(
        db_session,
        symbol="RENAMEDCO",
        isin="INERENAME01",
        symbol_as_of=date(2026, 9, 1),
    )
    db_session.add(
        InstrumentSymbolChange(
            instrument_id=inst.id,
            old_symbol="ORIGCO",
            new_symbol="RENAMEDCO",
            changed_on=date(2026, 9, 1),
        )
    )
    await db_session.commit()

    before = await universe_at(db_session, date(2026, 8, 15))
    by_id_before = {m.instrument_id: m for m in before}
    assert by_id_before[inst.id].symbol == "ORIGCO", "today's name leaked backwards past the rename"

    after = await universe_at(db_session, date(2026, 9, 15))
    by_id_after = {m.instrument_id: m for m in after}
    assert by_id_after[inst.id].symbol == "RENAMEDCO"


async def test_symbol_as_of_alone_does_not_blank_an_unrenamed_symbol(
    db_session: AsyncSession,
) -> None:
    """`symbol_as_of` is bumped by every sync, not only by a rename

    (`InstrumentsService.sync_equity_master` advances it unconditionally once
    `as_of > symbol_as_of`, rename or not). So `as_of < symbol_as_of` alone is
    not proof a rename happened before `as_of`. Absent any logged
    `InstrumentSymbolChange`, the current `symbol` is the only truth there
    is, and must still be returned -- not blanked or dropped just because
    `symbol_as_of` sits in the future relative to `as_of`.
    """
    inst = await make_instrument(
        db_session,
        symbol="STABLECO",
        isin="INESTABLE01",
        symbol_as_of=date(2026, 12, 31),
    )
    await db_session.commit()

    members = await universe_at(db_session, date(2026, 10, 1))
    by_id = {m.instrument_id: m for m in members}
    assert by_id[inst.id].symbol == "STABLECO"


async def test_an_index_is_not_in_the_tradeable_universe(db_session: AsyncSession) -> None:
    """An index is not tradeable -- a global constraint, not specific to this
    query: four other call sites guard the same fact
    (`trading/validation.py:87`, `trading/fills.py:138`,
    `trading/watchlist.py:33`, `market_data/instruments/service.py:233`), and
    a fifth, `research/backtest.py`'s `_refuse_if_index`, arrived with Task 6.
    """
    equity = await make_instrument(db_session, symbol="EQUITYCO", isin="INEEQUITY1")
    index = await make_instrument(
        db_session, symbol="NIFTY 50", isin="ININDEX001", asset_class=AssetClass.NSE_INDEX
    )
    await db_session.commit()

    members = await universe_at(db_session, date(2026, 10, 1))
    ids = {m.instrument_id for m in members}
    assert equity.id in ids
    assert index.id not in ids


async def test_an_instrument_listed_after_as_of_is_excluded_but_a_null_listing_date_is_not(
    db_session: AsyncSession,
) -> None:
    """The null-safe half is the point, so all three rows are present.

    A plain `listing_date <= as_of` drops NULL rows under SQL's three-valued
    logic, and `ensure_from_bhavcopy` never sets the column -- 941 of this
    database's 3,599 instruments (26%) are NULL -- so the naive filter would
    silently remove a quarter of the real universe. That is the survivorship
    bias this module exists to prevent, in the opposite direction.

    **Three rows, deliberately**, because both plausible sabotages are
    row-selection changes and each needs a row it must get wrong: dropping
    the bound entirely admits `future`, and making it naive
    (`listing_date <= as_of`) drops `unknown`. A fixture with only two of the
    three would let one of them pass by luck.
    """
    past = await make_instrument(db_session, symbol="OLDCO", isin="INEOLD00001")
    past.listing_date = date(2020, 1, 1)
    unknown = await make_instrument(db_session, symbol="BHAVCO", isin="INEBHAV0001")
    unknown.listing_date = None
    future = await make_instrument(db_session, symbol="IPOCO", isin="INEIPO00001")
    future.listing_date = date(2026, 12, 1)
    await db_session.commit()

    ids = {m.instrument_id for m in await universe_at(db_session, date(2026, 10, 1))}
    assert past.id in ids, "a long-listed instrument was dropped"
    assert unknown.id in ids, "a NULL listing_date was dropped -- the naive filter's bug"
    assert future.id not in ids, "an instrument listed after as_of leaked into history"


async def test_the_symbol_resolves_to_the_middle_window_across_two_renames(
    db_session: AsyncSession,
) -> None:
    """Two renames, and `as_of` between them -- the case the task brief named
    as most likely to be subtly wrong, and the one a single-rename test cannot
    reach.

    X until 10 Oct, Y from 10 Oct to 20 Oct, Z after. Asking for 15 Oct must
    give **Y**: not the original name, and not today's. A lookup that took the
    earliest or the latest change row would return X or Z and pass every
    single-rename test in this file.
    """
    inst = await make_instrument(db_session, symbol="ZEDCO", isin="INETHREE001")
    db_session.add_all(
        [
            InstrumentSymbolChange(
                instrument_id=inst.id,
                old_symbol="EXCO",
                new_symbol="WHYCO",
                changed_on=date(2026, 10, 10),
            ),
            InstrumentSymbolChange(
                instrument_id=inst.id,
                old_symbol="WHYCO",
                new_symbol="ZEDCO",
                changed_on=date(2026, 10, 20),
            ),
        ]
    )
    await db_session.commit()

    def symbol_on(members: list[UniverseMember]) -> str:
        return next(m.symbol for m in members if m.instrument_id == inst.id)

    assert symbol_on(await universe_at(db_session, date(2026, 10, 15))) == "WHYCO"
    # The windows either side, so a lookup that always returned the middle row
    # would fail too.
    assert symbol_on(await universe_at(db_session, date(2026, 10, 5))) == "EXCO"
    assert symbol_on(await universe_at(db_session, date(2026, 10, 25))) == "ZEDCO"


# --------------------------------------------- ISIN successions (S-D) --


async def test_a_superseded_listing_leaves_when_its_successor_takes_effect(
    db_session: AsyncSession,
) -> None:
    """One company, one member, from the succession's `effective_date`.

    Before it, the universe is what it always was: the old listing, and the
    new one too (its `listing_date` is NULL, as `ensure_from_bhavcopy` leaves
    it). From it, the old listing is gone and the new one stays. A listing
    that simply stopped trading, with no successor (a true delisting), is
    never dropped: that is the survivorship rule above, untouched.

    **The switch is a Wednesday and `before` is the Tuesday**, one calendar
    day apart, so a supersession fence moved one day early fails here
    (review finding 1: with a Monday switch, the closest weekday before it
    was three days early, and that mutation passed).
    """
    old = await make_instrument(db_session, symbol="SPLITCO", isin="INESPLIT1011")
    new = await make_instrument(db_session, symbol="SPLITCO", isin="INESPLIT1029")
    delisted = await make_instrument(db_session, symbol="DEADCO", isin="INEDEADC1011")
    switch = date(2026, 9, 23)
    assert switch.weekday() == 2
    await make_succession(db_session, old, new, switch)
    await db_session.commit()

    before = {m.instrument_id for m in await universe_at(db_session, date(2026, 9, 22))}
    after = {m.instrument_id for m in await universe_at(db_session, switch)}
    assert before == {old.id, new.id, delisted.id}
    assert after == {new.id, delisted.id}


async def test_a_needs_factor_succession_supersedes_nothing(db_session: AsyncSession) -> None:
    """S-B: an unresolved jump is not a link, so both listings stay."""
    old = await make_instrument(db_session, symbol="NFCO", isin="INENFCOO1011")
    new = await make_instrument(db_session, symbol="NFCO", isin="INENFCOO1029")
    await make_succession(db_session, old, new, date(2026, 9, 21), status="needs_factor")
    await db_session.commit()

    after = {m.instrument_id for m in await universe_at(db_session, date(2026, 10, 1))}
    assert after == {old.id, new.id}


async def test_a_symbol_change_and_an_isin_change_together_are_one_member(
    db_session: AsyncSession,
) -> None:
    """The trap in `_historical_symbols`: the company renamed itself OLDNAME ->
    NEWNAME on 2026-10-05, after it had moved to a new ISIN on 2026-09-21. On
    2026-10-01 the new listing still reports its historical symbol, OLDNAME,
    which is also the old listing's symbol. The supersession is matched by
    the succession row, not by symbol, so there is one OLDNAME, not two."""
    old = await make_instrument(db_session, symbol="OLDNAME", isin="INERENAM1011")
    new = await make_instrument(db_session, symbol="NEWNAME", isin="INERENAM1029")
    db_session.add(
        InstrumentSymbolChange(
            instrument_id=new.id,
            old_symbol="OLDNAME",
            new_symbol="NEWNAME",
            changed_on=date(2026, 10, 5),
        )
    )
    await make_succession(db_session, old, new, date(2026, 9, 21))
    await db_session.commit()

    members = await universe_at(db_session, date(2026, 10, 1))
    assert [(m.instrument_id, m.symbol) for m in members] == [(new.id, "OLDNAME")]


async def test_a_successor_is_admitted_from_its_switch_whatever_its_listing_date(
    db_session: AsyncSession,
) -> None:
    """T3-R8. LATECO moved to a new ISIN on Wed 2026-09-23, and the new
    listing's `listing_date` says 2026-11-02 (six real successors look like
    this; LANCER's is 1,398 days late). From the switch, the old listing is
    superseded. If the new one waited for its `listing_date`, the company would
    be in neither for six weeks while it traded. Before the switch, the
    listing-date bound still keeps the new listing out, as it always did."""
    old = await make_instrument(db_session, symbol="LATECO", isin="INELATEC1011")
    new = await make_instrument(db_session, symbol="LATECO", isin="INELATEC1029")
    new.listing_date = date(2026, 11, 2)
    switch = date(2026, 9, 23)
    await make_succession(db_session, old, new, switch)
    await db_session.commit()

    assert {m.instrument_id for m in await universe_at(db_session, date(2026, 9, 22))} == {old.id}
    assert {m.instrument_id for m in await universe_at(db_session, switch)} == {new.id}
    assert {m.instrument_id for m in await universe_at(db_session, date(2026, 10, 1))} == {new.id}


# ------------------------------------------- equity shares only (M3e 6b) --


async def _one_of_each(db_session: AsyncSession) -> dict[str, int]:
    """One listing of each kind `nse_equity` stores, as the census of
    2026-12-11 found them: an EQ share, a T2T (BE) share, an ETF, a DVR and
    an SME (SM and ST) share. Every one is `nse_equity`."""
    kinds = {
        "SHARE": ("INE001A01011", "EQ"),
        "T2T": ("INE002A01019", "BE"),
        "NIFTYBEES": ("INF204KB14I2", "EQ"),
        "TATAMTRDVR": ("IN9155A01020", "EQ"),
        "SMECO": ("INE003A01017", "SM"),
        "STCO": ("INE004A01015", "ST"),
    }
    ids: dict[str, int] = {}
    for symbol, (isin, series) in kinds.items():
        ids[symbol] = (
            await make_instrument(db_session, symbol=symbol, isin=isin, series=series)
        ).id
    await db_session.commit()
    return ids


async def test_the_plain_universe_still_admits_funds_dvrs_and_sme(
    db_session: AsyncSession,
) -> None:
    """`dual_momentum` trades NIFTYBEES, MID150BEES and GOLDBEES (Ruling 32)
    and checks each proxy against `universe_at`. The default must keep every
    kind of listing, or that entrant would sit in cash."""
    ids = await _one_of_each(db_session)
    members = await universe_at(db_session, date(2026, 10, 1))
    assert {m.symbol for m in members} == {
        "SHARE",
        "T2T",
        "NIFTYBEES",
        "TATAMTRDVR",
        "SMECO",
        "STCO",
    }
    assert {m.instrument_id for m in members} == set(ids.values())


async def test_equity_shares_only_keeps_ine_main_board_shares(
    db_session: AsyncSession,
) -> None:
    """M3e Ruling 6b: `INE` ISINs, not SME. The ETF (`INF`) and the DVR
    (`IN9`) go, and so do both SME series. A T2T share is still an equity
    share, as it is in M3b breadth."""
    await _one_of_each(db_session)
    members = await universe_at(db_session, date(2026, 10, 1), equity_shares_only=True)
    assert sorted(m.symbol for m in members) == ["SHARE", "T2T"]
