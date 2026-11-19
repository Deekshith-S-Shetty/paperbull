from datetime import date, timedelta
from decimal import Decimal

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.sessions import AssetClass
from paperbull.research.index_universe import index_universe_at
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
    the mean `average_daily_traded` computes equals the given value exactly,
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


async def test_lookback_days_controls_both_the_window_and_the_ranking(
    db_session: AsyncSession,
) -> None:
    """`lookback_days` must actually reach `average_daily_traded`'s `days`

    argument and control the window's width -- not merely be accepted and
    ignored, and not be silently replaced by some other constant. A fixture
    where turnover is held constant throughout (as the other tests use)
    cannot witness this: widening the window then has nothing different to
    pull in, which is exactly why the `days=lookback_days + 5` sabotage did
    not fire against those fixtures.

    AAA is active in the 20 sessions right before `as_of` and was quiet for
    the 20 before that; BBB is the exact mirror. A 20-day window (the
    default) sees only each name's active half and ranks AAA first. A 40-day
    window blends in each name's quiet half from the other 20 sessions and
    flips the ranking to BBB. Two calls, differing only in `lookback_days`,
    must produce opposite orderings -- that pins both forwarding and width at
    once, and the two assertions catch opposite mutations of either.
    """
    as_of = date(2026, 3, 31)
    aaa = await make_instrument(db_session, symbol="AAA", isin="INE900A01011")
    bbb = await make_instrument(db_session, symbol="BBB", isin="INE901A01011")
    for offset in range(20):
        await _make_candle(db_session, aaa.id, as_of - timedelta(days=offset), 600)
        await _make_candle(db_session, bbb.id, as_of - timedelta(days=offset), 400)
    for offset in range(20, 40):
        await _make_candle(db_session, aaa.id, as_of - timedelta(days=offset), 0)
        await _make_candle(db_session, bbb.id, as_of - timedelta(days=offset), 2000)
    await db_session.commit()

    narrow = await index_universe_at(db_session, as_of, size=2, lookback_days=20)
    assert [m.symbol for m in narrow] == ["AAA", "BBB"]

    wide = await index_universe_at(db_session, as_of, size=2, lookback_days=40)
    assert [m.symbol for m in wide] == ["BBB", "AAA"]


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
