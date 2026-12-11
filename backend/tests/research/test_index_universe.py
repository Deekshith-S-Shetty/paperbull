from datetime import date, timedelta
from decimal import Decimal

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.sessions import AssetClass
from paperbull.research.index_universe import index_universe_at
from paperbull.research.universe import UniverseMember
from tests.research.test_chains import make_succession
from tests.research.test_universe import make_instrument


async def _make_candle(
    db_session: AsyncSession, instrument_id: int, trade_date: date, turnover: int
) -> None:
    price = Decimal("100.0000")
    db_session.add(
        CandleDaily(
            instrument_id=instrument_id,
            trade_date=trade_date,
            open=price,
            high=price,
            low=price,
            close=price,
            prev_close=price,
            volume=1000,
            turnover=Decimal(turnover),
            source="test",
        )
    )
    await db_session.flush()


async def _seed(
    db_session: AsyncSession,
    *,
    turnovers: dict[str, int],
    sessions: int,
    as_of: date,
    short: dict[str, int] | None = None,
    after: dict[str, int] | None = None,
    indices: dict[str, int] | None = None,
) -> dict[str, int]:
    """Insert instruments and `candles_daily` rows for a ranking fixture.

    Each symbol in `turnovers` gets `sessions` consecutive daily candles (one
    per calendar day, as in `test_candle_queries.py`'s fixtures) ending at
    `as_of`, every candle carrying the *same* turnover -- held constant so
    the mean the ranking computes equals the given value exactly,
    with no rounding to reason about.

    - `short` overrides the session count for one symbol, to exercise the
      `min_sessions` floor with fewer candles than the rest of the fixture.
    - `after` adds one further candle the day *after* `as_of` for a symbol,
      to catch a window that leaks forward past the cutoff.
    - `indices` seeds the same way but with `asset_class=AssetClass.NSE_INDEX`,
      so a test can prove an index is excluded even when its turnover would
      otherwise win the ranking outright.

    Returns a mapping of symbol to the inserted instrument's id.
    """
    short = short or {}
    after = after or {}
    indices = indices or {}
    ids: dict[str, int] = {}
    counter = 0

    async def seed_one(symbol: str, turnover: int, asset_class: str) -> None:
        nonlocal counter
        counter += 1
        instrument = await make_instrument(
            db_session,
            symbol=symbol,
            isin=f"INE{counter:03d}A01011",
            asset_class=asset_class,
        )
        ids[symbol] = instrument.id
        for offset in range(short.get(symbol, sessions)):
            await _make_candle(db_session, instrument.id, as_of - timedelta(days=offset), turnover)
        if symbol in after:
            await _make_candle(db_session, instrument.id, as_of + timedelta(days=1), after[symbol])

    for symbol, turnover in turnovers.items():
        await seed_one(symbol, turnover, AssetClass.NSE_EQUITY)
    for symbol, turnover in indices.items():
        await seed_one(symbol, turnover, AssetClass.NSE_INDEX)

    await db_session.commit()
    return ids


async def test_it_takes_the_most_traded_n_of_the_point_in_time_universe(
    db_session: AsyncSession,
) -> None:
    # Five instruments with distinct, deliberately non-monotonic turnover, so a
    # sabotage that sorts ascending or drops the sort entirely cannot pass.
    ids = await _seed(
        db_session,
        turnovers={"AAA": 500, "BBB": 100, "CCC": 900, "DDD": 300, "EEE": 700},
        sessions=20,
        as_of=date(2026, 3, 31),
    )
    members = await index_universe_at(db_session, date(2026, 3, 31), size=3)
    assert [m.symbol for m in members] == ["CCC", "EEE", "AAA"]
    assert all(m.instrument_id in ids.values() for m in members)


async def test_an_instrument_with_too_few_sessions_is_excluded(
    db_session: AsyncSession,
) -> None:
    # A newly listed name can post enormous turnover on its first days. Ranking
    # on a 3-session mean would hand it a top slot it has not earned, so the
    # minimum-sessions floor is what stops a listing from looking like a
    # constituent. Its turnover is the highest in the fixture on purpose.
    await _seed(
        db_session,
        turnovers={"AAA": 500, "BBB": 400, "NEW": 9999},
        sessions=20,
        as_of=date(2026, 3, 31),
        short={"NEW": 3},
    )
    members = await index_universe_at(db_session, date(2026, 3, 31), size=3)
    assert [m.symbol for m in members] == ["AAA", "BBB"]


async def test_it_never_reads_a_candle_after_as_of(db_session: AsyncSession) -> None:
    # The whole point of the module. BBB is quiet up to as_of and then posts
    # huge turnover the next day; if the window leaked forward it would outrank
    # AAA. The assertion is the ordering, not the row count, because a leak
    # that merely widened the window would keep the count right.
    await _seed(
        db_session,
        turnovers={"AAA": 500, "BBB": 100},
        sessions=20,
        as_of=date(2026, 3, 31),
        after={"BBB": 99999},
    )
    members = await index_universe_at(db_session, date(2026, 3, 31), size=2)
    assert [m.symbol for m in members] == ["AAA", "BBB"]


async def test_an_index_instrument_is_never_a_constituent(db_session: AsyncSession) -> None:
    # universe_at already excludes indices, so this is a regression guard on
    # that contract rather than a second filter here -- an index in a
    # constituent list would become a TargetPosition and break a Global
    # Constraint four guards downstream.
    await _seed(
        db_session,
        turnovers={"AAA": 500},
        sessions=20,
        as_of=date(2026, 3, 31),
        indices={"NIFTY 50": 10_000_000},
    )
    members = await index_universe_at(db_session, date(2026, 3, 31), size=5)
    assert [m.symbol for m in members] == ["AAA"]


async def test_size_larger_than_the_universe_returns_everything_available(
    db_session: AsyncSession,
) -> None:
    await _seed(
        db_session, turnovers={"AAA": 500, "BBB": 100}, sessions=20, as_of=date(2026, 3, 31)
    )
    assert len(await index_universe_at(db_session, date(2026, 3, 31), size=200)) == 2


@pytest.mark.parametrize("size", [0, -1])
async def test_a_non_positive_size_is_refused(db_session: AsyncSession, size: int) -> None:
    with pytest.raises(ValueError, match="size"):
        await index_universe_at(db_session, date(2026, 3, 31), size=size)


async def test_a_wrong_window_width_in_either_direction_changes_the_ranking(
    db_session: AsyncSession,
) -> None:
    """`lookback_days` must actually control the ranking window's width, in

    *both* directions -- not merely be accepted and ignored, and not be
    silently replaced by some other constant. (The window was each name's
    own last `lookback_days` candles when this test was written; it is now
    the market's last `lookback_days` sessions -- Ruling 55. Both names here
    print on every session, so the two readings coincide in this fixture and
    the tests below this one are what tell them apart.)

    This replaces an earlier version of this test (two mirrored instruments,
    constant turnover within each 20-session half) that pinned widening but
    could not pin narrowing, and a reviewer caught it: shrinking a window
    that is piecewise-uniform only drops rows from inside an already-uniform
    stretch, so the mean does not move and `days=lookback_days - 5` has
    nothing to catch. Any piecewise-uniform fixture has this blind spot in
    at least one direction, because a mean over a uniform stretch is
    insensitive to how much of that stretch you take.

    So here every 5-day block carries its own distinct, non-repeating value,
    chosen so each of the three plausible windows (15, 20, 25 days) ranks the
    two names differently:

    - days 0-14 (the 15 nearest `as_of`, present in every window): AAA=100,
      BBB=200/day -> a 15-day window ranks BBB first (1500 vs 3000).
    - days 15-19 (pulled in once the window passes 15): AAA=1000, BBB=0/day
      -> the 20-day window (the default, and what this test calls with)
      ranks AAA first (6500 vs 3000).
    - days 20-24 (pulled in only once the window passes 20): AAA=0,
      BBB=1000/day -> a 25-day window ranks BBB first again (6500 vs 8000).

    A single call with the default `lookback_days=20` asserts AAA first.
    `days=lookback_days - 5` would actually average only the first block
    (BBB wins); `days=lookback_days + 5` would average all three (BBB wins
    again) -- so either direction of a wrong width flips this assertion.
    """
    as_of = date(2026, 3, 31)
    aaa = await make_instrument(db_session, symbol="AAA", isin="INE900A01011")
    bbb = await make_instrument(db_session, symbol="BBB", isin="INE901A01011")
    for offset in range(15):
        await _make_candle(db_session, aaa.id, as_of - timedelta(days=offset), 100)
        await _make_candle(db_session, bbb.id, as_of - timedelta(days=offset), 200)
    for offset in range(15, 20):
        await _make_candle(db_session, aaa.id, as_of - timedelta(days=offset), 1000)
        await _make_candle(db_session, bbb.id, as_of - timedelta(days=offset), 0)
    for offset in range(20, 25):
        await _make_candle(db_session, aaa.id, as_of - timedelta(days=offset), 0)
        await _make_candle(db_session, bbb.id, as_of - timedelta(days=offset), 1000)
    await db_session.commit()

    members = await index_universe_at(db_session, as_of, size=2, lookback_days=20)
    assert [m.symbol for m in members] == ["AAA", "BBB"]


async def test_min_sessions_floor_is_exactly_fifteen(db_session: AsyncSession) -> None:
    """The floor's *value* must be 15, not merely present as some floor.

    `short={"NEW": 3}` elsewhere in this file proves the floor exists, but
    3 sessions is below 15 and below any plausible wrong value too, so it
    cannot pin 15 specifically -- `min_sessions` could be 5 or 12 and that
    fixture would stay green. This straddles the real boundary instead: one
    session short of 15 and one session exactly at it. A `min_sessions` of
    12 would wrongly admit BELOW; one of 18 would wrongly exclude AT. Either
    way the assertion -- exactly one name, and it is AT -- catches it.
    """
    await _seed(
        db_session,
        turnovers={"BELOW": 500, "AT": 400},
        sessions=20,
        as_of=date(2026, 3, 31),
        short={"BELOW": 14, "AT": 15},
    )
    members = await index_universe_at(db_session, date(2026, 3, 31), size=5)
    assert [m.symbol for m in members] == ["AT"]


async def test_equal_turnover_breaks_the_tie_by_instrument_id(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`universe_at`'s query carries no `ORDER BY`, so absent an explicit

    tie-break, two instruments with genuinely equal mean turnover would come
    back from Postgres in whatever order the planner produces -- not
    guaranteed by any contract. A constituent list that could reorder
    between runs would make two backtests of the same strategy over the same
    window disagree for no reason the strategy itself can see, which would
    look like a real difference in the entrant rather than the coincidence
    it actually is. The ranking breaks ties on `instrument_id` so the
    ordering is total regardless of what Postgres returns.

    A fixture built purely from real inserts cannot witness this: for a
    freshly truncated table, Postgres's planner returns a Seq Scan's rows in
    physical order, which for fresh sequential inserts is insertion order --
    and `instrument_id` is an identity column assigned in that same
    insertion order, so "whatever Postgres happens to return" and "sorted by
    instrument_id" are the *same* order by construction, no matter which
    symbol is seeded first. Dropping the tie-break key is therefore invisible
    to any fixture that only controls insert order (confirmed empirically:
    it was tried and 138 tests stayed green). So `universe_at` is
    monkeypatched here to hand `index_universe_at` the two equal-turnover
    members in the *opposite* order from their ids -- decoupling the
    pre-sort input order from Postgres's incidental layout entirely, so only
    the explicit tie-break (and not an accident of row order this test
    cannot otherwise control) can produce the expected, ascending-id result.
    """
    ids = await _seed(
        db_session,
        turnovers={"AAA": 500, "BBB": 500},
        sessions=20,
        as_of=date(2026, 3, 31),
    )
    lower_symbol, higher_symbol = sorted(ids, key=lambda symbol: ids[symbol])
    reversed_members = [
        UniverseMember(
            instrument_id=ids[higher_symbol],
            isin="INEIGNORE01",
            symbol=higher_symbol,
            asset_class=AssetClass.NSE_EQUITY,
        ),
        UniverseMember(
            instrument_id=ids[lower_symbol],
            isin="INEIGNORE02",
            symbol=lower_symbol,
            asset_class=AssetClass.NSE_EQUITY,
        ),
    ]

    async def fake_universe_at(
        session: AsyncSession, as_of: date, **_successions: object
    ) -> list[UniverseMember]:
        return reversed_members

    monkeypatch.setattr("paperbull.research.index_universe.universe_at", fake_universe_at)

    members = await index_universe_at(db_session, date(2026, 3, 31), size=2)
    assert [m.symbol for m in members] == [lower_symbol, higher_symbol]


async def _run(
    db_session: AsyncSession, instrument_id: int, *, last: date, count: int, turnover: int
) -> None:
    """`count` consecutive daily candles ending at `last`, at one turnover."""
    for offset in range(count):
        await _make_candle(db_session, instrument_id, last - timedelta(days=offset), turnover)


async def test_a_name_that_stopped_trading_a_year_ago_loses_its_slot(
    db_session: AsyncSession,
) -> None:
    """**H1 of the M3c whole-branch review, reproduced as it was measured.**

    `universe_at` never drops a delisted name -- it answers existence, not
    tradeability -- so the ranking window is the only thing that can. DEAD
    stopped printing a year before `as_of`, on fifty times LIVE's turnover.
    Ranked on its own last twenty candles, as the first version of this
    module did, DEAD still clears the fifteen-session floor and takes the one
    slot at `size=1` for every backtest date after it delisted. Ranked on the
    market's last twenty sessions it has no candle in the window at all.

    Every other fixture in this file ends each name's candles exactly on
    `as_of`, which is why none of them could produce this input (catalogue
    A in `test-discipline.md`). Ruling 55.
    """
    as_of = date(2026, 6, 30)
    live = await make_instrument(db_session, symbol="LIVE", isin="INELIVE0001")
    dead = await make_instrument(db_session, symbol="DEAD", isin="INEDEAD0001")
    await _run(db_session, live.id, last=as_of, count=30, turnover=1_000)
    await _run(db_session, dead.id, last=date(2025, 6, 30), count=30, turnover=50_000)
    await db_session.commit()

    assert [m.symbol for m in await index_universe_at(db_session, as_of, size=1)] == ["LIVE"]
    assert [m.symbol for m in await index_universe_at(db_session, as_of, size=5)] == ["LIVE"]


async def test_a_name_that_stopped_inside_the_window_below_the_floor_is_excluded(
    db_session: AsyncSession,
) -> None:
    """STOPPED's last print is six days before `as_of`, so of the market's
    last twenty sessions it traded on fourteen -- one below the floor of
    fifteen. It is excluded, although it has thirty candles in all and its
    own last twenty would clear the floor and outrank LIVE fifty times over.

    The sibling below is the same shape one session the other side of the
    floor, so the pair straddles `min_sessions` *measured inside the market
    window*, not merely the floor's existence.
    """
    as_of = date(2026, 6, 30)
    live = await make_instrument(db_session, symbol="LIVE", isin="INELIVE0001")
    stopped = await make_instrument(db_session, symbol="STOPPED", isin="INESTOP0001")
    await _run(db_session, live.id, last=as_of, count=30, turnover=1_000)
    await _run(db_session, stopped.id, last=as_of - timedelta(days=6), count=30, turnover=50_000)
    await db_session.commit()

    members = await index_universe_at(db_session, as_of, size=2)
    assert [m.symbol for m in members] == ["LIVE"]


async def test_a_name_that_stopped_inside_the_window_is_ranked_on_its_in_window_candles(
    db_session: AsyncSession,
) -> None:
    """FADING's last print is five days before `as_of`: fifteen of the
    market's last twenty sessions, exactly at the floor, so it is ranked --
    but **only on those fifteen**.

    The ten candles before the window carry 10,000 a day, a hundred times
    its in-window 100, and that is what makes the window's lower edge
    observable (catalogue A: a fixture whose out-of-window candles look like
    its in-window ones cannot see where the window starts). Counted, they
    flip the order against LIVE's flat 500:

    - market window, the correct reading: FADING = 100 < 500, LIVE first;
    - FADING's own last twenty candles: (15 x 100 + 5 x 10,000) / 20 =
      2,575 > 500, FADING first;
    - every FADING candle at or before `as_of`: (15 x 100 + 10 x 10,000) / 25
      = 4,060 > 500, FADING first.
    """
    as_of = date(2026, 6, 30)
    live = await make_instrument(db_session, symbol="LIVE", isin="INELIVE0001")
    fading = await make_instrument(db_session, symbol="FADING", isin="INEFADE0001")
    await _run(db_session, live.id, last=as_of, count=30, turnover=500)
    await _run(db_session, fading.id, last=as_of - timedelta(days=5), count=15, turnover=100)
    await _run(db_session, fading.id, last=as_of - timedelta(days=20), count=10, turnover=10_000)
    await db_session.commit()

    members = await index_universe_at(db_session, as_of, size=2)
    assert [m.symbol for m in members] == ["LIVE", "FADING"]


async def test_a_date_before_any_candle_gives_an_empty_universe(db_session: AsyncSession) -> None:
    """A backtest's first rebalance can precede every stored candle. The
    market calendar is then empty and there is no window to rank on: the
    universe is empty, not an error -- this is the guard that keeps a `None`
    window start out of the aggregate's `>=`. AAA's one candle is the day
    *after* `as_of`, so AAA exists in the universe and only the calendar is
    empty. (This is not a lookahead witness: the aggregate is bounded at
    `as_of` on its own, so a forward-leaking calendar alone would still
    return nothing here.)"""
    as_of = date(2026, 3, 31)
    aaa = await make_instrument(db_session, symbol="AAA", isin="INEAAA00001")
    await _make_candle(db_session, aaa.id, as_of + timedelta(days=1), 500)
    await db_session.commit()

    assert await index_universe_at(db_session, as_of, size=5) == []


# --------------------------------------------- ISIN successions (S-D) --


async def test_a_successor_ranks_on_its_whole_chain_in_the_window(
    db_session: AsyncSession,
) -> None:
    """Five sessions after its ISIN change, NEWCO has 5 of its own sessions
    and 15 of its predecessor's in the 20-session window.

    Read alone it would fall below `min_sessions = 15` and drop out of every
    turnover-ranked replica for three weeks after every split. As one chain
    it has 20 sessions, at a mean of (15 x 100 + 5 x 200) / 20 = **125**: it
    ranks between HIGH (130) and LOW (120). A mean of the two listings' means,
    (100 + 200) / 2 = 150, would put it first; the predecessor's own 100 would
    put it last. The predecessor itself is not a second name.

    The window is the market's: OLDCO's five bars before it (days 0-4 of 25)
    must not count, or NEWCO's mean would be (20 x 100 + 1000) / 25 = 120 and
    tie LOW.
    """
    days = [date(2026, 3, 2) + timedelta(days=offset) for offset in range(25)]
    as_of = days[-1]
    high = await make_instrument(db_session, symbol="HIGH", isin="INEHIGH01011")
    low = await make_instrument(db_session, symbol="LOW", isin="INELOWW01011")
    old = await make_instrument(db_session, symbol="NEWCO", isin="INENEWC01011")
    new = await make_instrument(db_session, symbol="NEWCO", isin="INENEWC01029")
    for day in days:
        await _make_candle(db_session, high.id, day, 130)
        await _make_candle(db_session, low.id, day, 120)
    for day in days[:20]:
        await _make_candle(db_session, old.id, day, 100)
    for day in days[20:]:
        await _make_candle(db_session, new.id, day, 200)
    await make_succession(db_session, old, new, days[20])
    await db_session.commit()

    ranked = await index_universe_at(db_session, as_of, size=4, lookback_days=20, min_sessions=15)
    assert [m.instrument_id for m in ranked] == [high.id, new.id, low.id]

    # The floor still bites the chain as a whole: 20 sessions clear 15 and not 21.
    floor = await index_universe_at(db_session, as_of, size=4, lookback_days=20, min_sessions=21)
    assert floor == []


# ------------------------------------------- equity shares only (M3e 6b) --


async def _ranked_fixture(
    db_session: AsyncSession, listings: dict[str, tuple[str, str, int]]
) -> date:
    """Each `symbol: (isin, series, turnover)` trades all 20 sessions ending
    `as_of`, at a constant turnover."""
    as_of = date(2026, 3, 31)
    for symbol, (isin, series, turnover) in listings.items():
        instrument = await make_instrument(db_session, symbol=symbol, isin=isin, series=series)
        await _run(db_session, instrument.id, last=as_of, count=20, turnover=turnover)
    await db_session.commit()
    return as_of


@pytest.mark.parametrize(
    ("size", "expected"),
    [
        (1, ["AAA"]),
        (2, ["AAA", "BBB"]),
        (3, ["AAA", "BBB", "CCC"]),
        (500, ["AAA", "BBB", "CCC"]),
    ],
)
async def test_a_fund_with_top_turnover_never_enters_at_any_size(
    db_session: AsyncSession, size: int, expected: list[str]
) -> None:
    """M3e Ruling 6b. On 2026-12-09 the replicas held LIQUIDCASE and
    BANKBEES. Both are funds (`INF` ISINs) stored as `nse_equity`, series EQ,
    and here they out-trade every company. NSE's indices hold no fund, so at
    every size the slots go to the shares, and the share just below the
    cut moves in: at size 2 that is BBB. With the funds ranked, size 2 would
    be [LIQUIDCASE, BANKBEES] and size 3 would end at AAA."""
    as_of = await _ranked_fixture(
        db_session,
        {
            "LIQUIDCASE": ("INF0R8F01034", "EQ", 9_000),
            "BANKBEES": ("INF204KB15I9", "EQ", 8_000),
            "AAA": ("INE001A01011", "EQ", 500),
            "BBB": ("INE002A01019", "EQ", 400),
            "CCC": ("INE003A01017", "EQ", 300),
        },
    )
    members = await index_universe_at(db_session, as_of, size=size)
    assert [m.symbol for m in members] == expected


async def test_a_dvr_and_an_sme_share_never_enter(db_session: AsyncSession) -> None:
    """The rest of `EQUITY_SHARES`. A DVR carries an `IN9` ISIN, so the
    prefix drops it. An SME share has an `INE` ISIN, so only its series (SM
    or ST) drops it. Each out-trades the companies, so at size 2 the slots
    fall to AAA and BBB only if all three are excluded. A T2T (BE) share is
    still a share, and ranks."""
    as_of = await _ranked_fixture(
        db_session,
        {
            "TATAMTRDVR": ("IN9155A01020", "EQ", 9_000),
            "SMECO": ("INE004A01015", "SM", 8_000),
            "STCO": ("INE005A01012", "ST", 7_000),
            "AAA": ("INE001A01011", "BE", 500),
            "BBB": ("INE002A01019", "EQ", 400),
            "CCC": ("INE003A01017", "EQ", 300),
        },
    )
    members = await index_universe_at(db_session, as_of, size=2)
    assert [m.symbol for m in members] == ["AAA", "BBB"]
