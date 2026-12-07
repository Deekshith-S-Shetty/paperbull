import pytest
from sqlalchemy.exc import IntegrityError

from paperbull.market_data.indices import ensure_index_instrument
from paperbull.platform.clock import FakeClock
from paperbull.trading import watchlist
from paperbull.trading.errors import InstrumentNotWatchable

from .test_ledger import NOW, make_portfolio
from .test_schema import make_instrument


async def make_user(db_session, email: str):
    portfolio = await make_portfolio(db_session, email)
    return portfolio.user_id


async def test_adding_a_stock_puts_it_on_the_list(db_session) -> None:
    user_id = await make_user(db_session, "a@example.com")
    inst = await make_instrument(db_session)
    await watchlist.add(db_session, FakeClock(NOW), user_id=user_id, instrument_id=inst.id)
    assert await watchlist.list_for(db_session, user_id) == [(inst.id, inst.symbol, inst.name)]


async def test_adding_the_same_stock_twice_is_idempotent(db_session) -> None:
    user_id = await make_user(db_session, "a@example.com")
    inst = await make_instrument(db_session)
    clock = FakeClock(NOW)
    await watchlist.add(db_session, clock, user_id=user_id, instrument_id=inst.id)
    await watchlist.add(db_session, clock, user_id=user_id, instrument_id=inst.id)
    assert len(await watchlist.list_for(db_session, user_id)) == 1


async def test_removing_reports_whether_it_was_there(db_session) -> None:
    user_id = await make_user(db_session, "a@example.com")
    inst = await make_instrument(db_session)
    await watchlist.add(db_session, FakeClock(NOW), user_id=user_id, instrument_id=inst.id)
    assert await watchlist.remove(db_session, user_id=user_id, instrument_id=inst.id) is True
    assert await watchlist.remove(db_session, user_id=user_id, instrument_id=inst.id) is False
    assert await watchlist.list_for(db_session, user_id) == []


async def test_the_list_is_ordered_by_symbol_not_insertion(db_session) -> None:
    user_id = await make_user(db_session, "a@example.com")
    zee = await make_instrument(db_session, symbol="ZEEL", isin="INE256A01028")
    acc = await make_instrument(db_session, symbol="ACC", isin="INE012A01025")
    clock = FakeClock(NOW)
    await watchlist.add(db_session, clock, user_id=user_id, instrument_id=zee.id)
    await watchlist.add(db_session, clock, user_id=user_id, instrument_id=acc.id)
    assert [row[1] for row in await watchlist.list_for(db_session, user_id)] == ["ACC", "ZEEL"]


async def test_one_users_list_is_invisible_to_another(db_session) -> None:
    mine = await make_user(db_session, "mine@example.com")
    theirs = await make_user(db_session, "theirs@example.com")
    inst = await make_instrument(db_session)
    await watchlist.add(db_session, FakeClock(NOW), user_id=mine, instrument_id=inst.id)
    assert await watchlist.list_for(db_session, theirs) == []


async def test_watching_an_instrument_that_does_not_exist_is_refused_by_the_database(
    db_session,
) -> None:
    user_id = await make_user(db_session, "a@example.com")
    # `add` executes its INSERT immediately, so the foreign key rejects it here
    # rather than at a later flush.
    with pytest.raises(IntegrityError):
        await watchlist.add(db_session, FakeClock(NOW), user_id=user_id, instrument_id=999_999)


async def test_an_index_cannot_be_watched(db_session) -> None:
    # Global Constraint: an index must not appear on the watchlist. Raised
    # from `add` itself, not only from whatever route calls it -- every
    # caller of this feature gets refused the same way.
    user_id = await make_user(db_session, "a@example.com")
    index = await ensure_index_instrument(db_session)

    with pytest.raises(InstrumentNotWatchable):
        await watchlist.add(db_session, FakeClock(NOW), user_id=user_id, instrument_id=index.id)
    assert await watchlist.list_for(db_session, user_id) == []


async def test_moving_a_watch_follows_the_listing_once_and_is_idempotent(db_session) -> None:
    """ISIN-successions S-E: every watch on the old listing moves to the new one.

    `both` already watches the new listing, so it keeps exactly one row there,
    with its original instrument order intact; `one` gains it. Two rows are
    removed from the old listing, and a second call removes none.
    """
    one = await make_user(db_session, "move-one@example.com")
    both = await make_user(db_session, "move-both@example.com")
    old = await make_instrument(db_session, symbol="OLDISIN", isin="INE0M0A01026")
    new = await make_instrument(db_session, symbol="OLDISIN", isin="INE0M0A01034")
    clock = FakeClock(NOW)
    for user_id, instrument_id in ((one, old.id), (both, old.id), (both, new.id)):
        await watchlist.add(db_session, clock, user_id=user_id, instrument_id=instrument_id)

    moved = await watchlist.move(
        db_session, clock, from_instrument_id=old.id, to_instrument_id=new.id
    )
    again = await watchlist.move(
        db_session, clock, from_instrument_id=old.id, to_instrument_id=new.id
    )

    assert (moved, again) == (2, 0)
    assert await watchlist.list_for(db_session, one) == [(new.id, new.symbol, new.name)]
    assert await watchlist.list_for(db_session, both) == [(new.id, new.symbol, new.name)]
