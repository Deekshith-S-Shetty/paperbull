import asyncio
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import select

from paperbull.platform.clock import FakeClock
from paperbull.trading.enums import OrderSide, OrderStatus, OrderType, Validity
from paperbull.trading.errors import ExitPlanInvalid
from paperbull.trading.exit_plans import (
    WATCH_KEY,
    clear_plan,
    get_plan,
    refresh_watch_set,
    set_plan,
    settle_watch_entry,
    watched_instruments,
)
from paperbull.trading.models import ExitPlan, Holding, Order

from .test_ledger import NOW, make_portfolio
from .test_schema import make_holding, make_instrument

# `set_plan` takes the injected clock (§2.4), so "today" in this file is
# `NOW` -- Monday 2026-09-28, 09:30 IST -- and every exit-date fixture below
# is positioned relative to it rather than to the real calendar.
CLOCK = FakeClock(NOW)
TOMORROW = date(2026, 9, 29)
NEXT_WEEK = date(2026, 10, 5)
YESTERDAY = date(2026, 9, 27)


@pytest.fixture
async def holding(db_session) -> Holding:
    """A holding on its own portfolio and instrument -- built inline per

    test file rather than added to the shared trading conftest, since no
    other test module needs it.
    """
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    return await make_holding(db_session, portfolio.id, inst.id)


async def test_setting_a_plan_adds_the_instrument_to_the_watch_set(
    db_session, redis_client, holding
) -> None:
    await set_plan(
        db_session,
        CLOCK,
        redis_client,
        holding=holding,
        stop_loss=Decimal("1200.00"),
        target=None,
        exit_date=None,
    )
    assert holding.instrument_id in await watched_instruments(redis_client)


async def test_clearing_a_plan_removes_it_from_the_watch_set(
    db_session, redis_client, holding
) -> None:
    await set_plan(
        db_session,
        CLOCK,
        redis_client,
        holding=holding,
        stop_loss=Decimal("1200.00"),
        target=None,
        exit_date=None,
    )
    await clear_plan(db_session, redis_client, holding_id=holding.id)
    assert holding.instrument_id not in await watched_instruments(redis_client)
    assert await get_plan(db_session, holding_id=holding.id) is None


async def test_clearing_a_never_set_plan_is_an_idempotent_no_op(
    db_session, redis_client, holding
) -> None:
    """DELETE /exit-plan is idempotent at the route layer (routes.py) precisely

    because `clear_plan` no-ops on a holding that never had a plan -- but
    nothing exercised that branch before this test, so a mutation of it could
    reach production unnoticed. The status quo (no exception) is the less
    interesting half of the assertion; the one that matters is the watch set:
    a holding with no plan of its own, sharing an instrument with a sibling
    holding whose plan is genuinely live, must not disturb that sibling's
    watch-set entry by falling through into the recount-and-srem logic that
    assumes a plan existed to clear.
    """
    other_portfolio = await make_portfolio(db_session, email="other@example.com")
    other_holding = await make_holding(db_session, other_portfolio.id, holding.instrument_id)
    await set_plan(
        db_session,
        CLOCK,
        redis_client,
        holding=other_holding,
        stop_loss=Decimal("1100.00"),
        target=None,
        exit_date=None,
    )

    # `holding` itself never had a plan set -- this is the uncovered path.
    await clear_plan(db_session, redis_client, holding_id=holding.id)

    assert await get_plan(db_session, holding_id=holding.id) is None
    # The sibling's plan is untouched and its instrument is still watched --
    # clearing a plan that never existed must not collaterally evict an
    # instrument another holding's live plan still needs watched.
    assert await get_plan(db_session, holding_id=other_holding.id) is not None
    assert holding.instrument_id in await watched_instruments(redis_client)


async def test_clearing_one_holdings_plan_keeps_the_instrument_watched_if_another_holds_it(
    db_session, redis_client, holding
) -> None:
    # A second portfolio holding the same instrument, with its own plan,
    # makes the "still watched by someone else" check load-bearing: an
    # unconditional `srem` would pass every other test here but silently
    # stop the second portfolio's trigger from ever firing.
    other_portfolio = await make_portfolio(db_session, email="other@example.com")
    other_holding = await make_holding(db_session, other_portfolio.id, holding.instrument_id)

    await set_plan(
        db_session,
        CLOCK,
        redis_client,
        holding=holding,
        stop_loss=Decimal("1200.00"),
        target=None,
        exit_date=None,
    )
    await set_plan(
        db_session,
        CLOCK,
        redis_client,
        holding=other_holding,
        stop_loss=Decimal("1100.00"),
        target=None,
        exit_date=None,
    )

    await clear_plan(db_session, redis_client, holding_id=holding.id)

    assert holding.instrument_id in await watched_instruments(redis_client)
    assert await get_plan(db_session, holding_id=other_holding.id) is not None


# --- Task 13: the recount's second reason -- a pending limit order --------


def _pending_limit_order(portfolio_id: int, instrument_id: int, limit: str = "1200.00") -> Order:
    return Order(
        portfolio_id=portfolio_id,
        instrument_id=instrument_id,
        side=OrderSide.BUY,
        type=OrderType.LIMIT,
        qty=Decimal("10"),
        limit_price=Decimal(limit),
        validity=Validity.DAY,
        status=OrderStatus.PENDING,
        placed_at=NOW,
    )


async def test_a_pending_limit_order_keeps_an_instrument_watched_with_no_plan_at_all(
    db_session, redis_client, holding
) -> None:
    # settle_watch_entry's recount now has two reasons to keep an
    # instrument watched, not one -- a pending limit order is the second
    # (place_order adds it to WATCH_KEY directly; this proves the *recount*
    # every removal call site shares also honours it), with zero exit plans
    # anywhere in the picture. Without this, a lone pending limit order's
    # cancellation elsewhere, or any other caller's settle, would evict an
    # instrument this order still needs watched.
    db_session.add(_pending_limit_order(holding.portfolio_id, holding.instrument_id))
    await db_session.commit()
    await redis_client.sadd(WATCH_KEY, holding.instrument_id)  # what place_order would have done

    await settle_watch_entry(db_session, redis_client, instrument_id=holding.instrument_id)

    assert holding.instrument_id in await watched_instruments(redis_client)


async def test_settle_evicts_an_instrument_with_neither_a_plan_nor_a_pending_order(
    db_session, redis_client, holding
) -> None:
    # The mirror of the test above: with genuinely nothing live on this
    # instrument (no plan, no pending limit order -- just a stale Redis
    # entry), the recount must still evict it. Proves the new OR in the
    # recount query didn't turn it into something that never evicts.
    await redis_client.sadd(WATCH_KEY, holding.instrument_id)

    await settle_watch_entry(db_session, redis_client, instrument_id=holding.instrument_id)

    assert holding.instrument_id not in await watched_instruments(redis_client)


async def test_refresh_rebuilds_the_watch_set_for_a_pending_limit_order_too(
    db_session, redis_client, holding
) -> None:
    # refresh_watch_set now rebuilds from both sources -- a Redis flush
    # must not silently stop a pending limit order from ever crossing,
    # any more than it stops an exit plan from ever firing.
    db_session.add(_pending_limit_order(holding.portfolio_id, holding.instrument_id))
    await db_session.commit()
    assert await watched_instruments(redis_client) == set()  # nothing in Redis yet

    count = await refresh_watch_set(db_session, redis_client)

    assert count == 1
    assert holding.instrument_id in await watched_instruments(redis_client)


async def test_refresh_unions_a_plan_and_a_pending_order_on_different_instruments(
    db_session, redis_client, holding
) -> None:
    other_portfolio = await make_portfolio(db_session, email="limit-order@example.com")
    other_inst = await make_instrument(db_session, symbol="TCS", isin="INE467B01029")
    db_session.add(_pending_limit_order(other_portfolio.id, other_inst.id))
    await set_plan(
        db_session,
        CLOCK,
        redis_client,
        holding=holding,
        stop_loss=Decimal("1200.00"),
        target=None,
        exit_date=None,
    )
    await db_session.commit()
    await redis_client.delete(WATCH_KEY)

    count = await refresh_watch_set(db_session, redis_client)

    assert count == 2
    watched = await watched_instruments(redis_client)
    assert holding.instrument_id in watched
    assert other_inst.id in watched


async def test_replacing_a_plan_keeps_one_row(db_session, redis_client, holding) -> None:
    # Section 4.3's keep/replace: buying more of a held stock prompts the
    # user, and "replace" overwrites rather than adding a second plan.
    first = await set_plan(
        db_session,
        CLOCK,
        redis_client,
        holding=holding,
        stop_loss=Decimal("1200.00"),
        target=None,
        exit_date=None,
    )
    second = await set_plan(
        db_session,
        CLOCK,
        redis_client,
        holding=holding,
        stop_loss=None,
        target=Decimal("1400.00"),
        exit_date=None,
    )
    assert second.id == first.id
    assert second.stop_loss is None
    assert second.target == Decimal("1400.0000")


async def test_an_empty_plan_is_refused(db_session, redis_client, holding) -> None:
    with pytest.raises(ExitPlanInvalid, match="at least one"):
        await set_plan(
            db_session,
            CLOCK,
            redis_client,
            holding=holding,
            stop_loss=None,
            target=None,
            exit_date=None,
        )


async def test_a_stop_above_the_target_is_refused(db_session, redis_client, holding) -> None:
    with pytest.raises(ExitPlanInvalid, match="stop"):
        await set_plan(
            db_session,
            CLOCK,
            redis_client,
            holding=holding,
            stop_loss=Decimal("1400.00"),
            target=Decimal("1200.00"),
            exit_date=None,
        )


async def test_a_stop_above_cost_is_allowed(db_session, redis_client, holding) -> None:
    # Locking in a gain is a legitimate plan, so the service must not
    # second-guess where the stop sits relative to average cost.
    holding.avg_cost = Decimal("1000.0000")
    await db_session.flush()
    plan = await set_plan(
        db_session,
        CLOCK,
        redis_client,
        holding=holding,
        stop_loss=Decimal("1100.00"),
        target=None,
        exit_date=None,
    )
    assert plan.stop_loss == Decimal("1100.0000")


async def test_an_exit_date_in_the_past_is_refused(db_session, redis_client, holding) -> None:
    # Judged against the *injected* clock, in IST -- so "the past" is the day
    # before `CLOCK`'s, not the day before whenever this test happens to run.
    with pytest.raises(ExitPlanInvalid, match="exit date"):
        await set_plan(
            db_session,
            CLOCK,
            redis_client,
            holding=holding,
            stop_loss=None,
            target=None,
            exit_date=YESTERDAY,
        )


async def test_an_exit_date_is_judged_against_the_injected_clock_not_the_wall_clock(
    db_session, redis_client, holding
) -> None:
    """The one test that makes §2.4's "all now comes from the injected Clock"

    true of this module rather than merely intended. Both halves matter and
    neither alone is enough: a date in the real, distant past is accepted
    because the injected clock says it is still ahead, and a date in the
    real future is refused because that same clock says it has passed. On
    `SystemClock` the two verdicts are exactly reversed, so this test cannot
    pass by accident on the wall clock -- and, unlike the suite's old
    workaround of pinning fixtures to real future dates, it is as true in
    2030 as today.
    """
    past_clock = FakeClock(datetime(2020, 6, 1, 4, 0, tzinfo=UTC))
    plan = await set_plan(
        db_session,
        past_clock,
        redis_client,
        holding=holding,
        stop_loss=None,
        target=None,
        exit_date=date(2020, 6, 2),  # tomorrow for `past_clock`, long past for the wall clock
    )
    assert plan.exit_date == date(2020, 6, 2)
    assert plan.created_at == past_clock.now()  # stamped from the injected clock too

    future_clock = FakeClock(datetime(2099, 6, 1, 4, 0, tzinfo=UTC))
    with pytest.raises(ExitPlanInvalid, match="exit date"):
        await set_plan(
            db_session,
            future_clock,
            redis_client,
            holding=holding,
            stop_loss=None,
            target=None,
            exit_date=date(2099, 5, 31),  # yesterday for `future_clock`, far ahead in real time
        )


async def test_refresh_rebuilds_the_watch_set_from_postgres(
    db_session, redis_client, holding
) -> None:
    # A Redis flush must degrade to a rebuild, not to triggers that silently
    # never fire. This runs at streamer start.
    await set_plan(
        db_session,
        CLOCK,
        redis_client,
        holding=holding,
        stop_loss=Decimal("1200.00"),
        target=None,
        exit_date=None,
    )
    await redis_client.delete(WATCH_KEY)
    assert await watched_instruments(redis_client) == set()

    count = await refresh_watch_set(db_session, redis_client)
    assert count == 1
    assert holding.instrument_id in await watched_instruments(redis_client)


async def test_a_concurrent_create_race_on_the_same_holding_becomes_a_replace(
    db_session, db_sessionmaker, redis_client, holding
) -> None:
    # Fix round 1, finding I1: a double-submitted form or two tabs can send
    # two first-time set_plan calls for the same holding at once. Both can
    # read no existing row and both attempt an insert; the loser must become
    # a replace (retrying against the winner's now-committed row) rather
    # than letting a raw IntegrityError escape as an opaque 500 -- a double
    # submit is routine, not exceptional.
    await db_session.commit()  # make the fixture visible to the other connections

    async def attempt(stop_loss: str) -> ExitPlan:
        async with db_sessionmaker() as session:
            return await set_plan(
                session,
                CLOCK,
                redis_client,
                holding=holding,
                stop_loss=Decimal(stop_loss),
                target=None,
                exit_date=None,
            )

    first, second = await asyncio.gather(attempt("1200.00"), attempt("1100.00"))

    # Whichever insert actually landed, the UNIQUE constraint guarantees at
    # most one row -- both calls must report the same one.
    assert first.id == second.id
    plan = await get_plan(db_session, holding_id=holding.id)
    assert plan is not None
    # Whichever call lost the race applied its own values as the replace,
    # so the stored plan is one of the two inputs, never a third value and
    # never absent.
    assert plan.stop_loss in (Decimal("1200.0000"), Decimal("1100.0000"))


async def test_the_create_races_savepoint_does_not_discard_the_rest_of_the_transaction(
    db_session, db_sessionmaker, redis_client, holding
) -> None:
    """set_plan recovers the race above with a SAVEPOINT (`session.begin_nested()`),

    not a full `session.rollback()` -- and the difference is exactly the risk
    carried forward from this task's review: a caller that already did other,
    still-uncommitted work on the same session before reaching `set_plan` (a
    route that opens a holding and sets its first plan in one request, say)
    would have that earlier work silently discarded by a full rollback, with
    no error to say so, because a full rollback unwinds the *whole*
    transaction rather than just the failed insert.

    Reusing the race from the test above to force the recovery path: of two
    concurrent first-create `set_plan` calls on the same holding, exactly one
    must hit the unique-constraint violation on `holding_id` and take the
    except branch -- that is what the UNIQUE constraint guarantees, win or
    lose. Each side does its own extra, unrelated, uncommitted write (a
    second holding, on its own session) immediately before calling
    `set_plan`; both writes must survive regardless of which side turned out
    to be the one that lost.

    Swapping the SAVEPOINT in `set_plan` for `await session.rollback()` in
    the `except IntegrityError` branch makes this test fail: SQLAlchemy
    expires every pending object in the session on a full rollback (moving a
    never-flushed one back to transient), so the loser's extra holding
    vanishes along with its failed insert, and `set_plan`'s own final commit
    has nothing left of it to save.
    """
    await db_session.commit()  # make the fixture's holding visible to the other connections

    async def attempt(stop_loss: str, symbol: str, isin: str) -> tuple[ExitPlan, int]:
        async with db_sessionmaker() as session:
            # Stands in for whatever a caller already did earlier in this same
            # transaction, before ever reaching set_plan. Flushed, not
            # committed -- exactly the state set_plan's own SAVEPOINT must
            # leave alone when it unwinds just the failed insert below.
            marker_inst = await make_instrument(session, symbol=symbol, isin=isin)
            marker_holding = await make_holding(session, holding.portfolio_id, marker_inst.id)
            plan = await set_plan(
                session,
                CLOCK,
                redis_client,
                holding=holding,
                stop_loss=Decimal(stop_loss),
                target=None,
                exit_date=None,
            )
            return plan, marker_holding.id

    (first, marker_a_id), (second, marker_b_id) = await asyncio.gather(
        attempt("1200.00", "MARKA", "INEMARKA0001"),
        attempt("1100.00", "MARKB", "INEMARKB0001"),
    )
    assert first.id == second.id  # the race invariant from the test above still holds

    surviving = set(
        await db_session.scalars(
            select(Holding.id).where(Holding.id.in_([marker_a_id, marker_b_id]))
        )
    )
    assert surviving == {marker_a_id, marker_b_id}


async def test_a_misaligned_stop_loss_rounds_down_to_the_tick(
    db_session, redis_client, holding
) -> None:
    # Fix round 1, finding I3: every other test here passes an
    # already-tick-aligned price, so align_to_tick's rounding never actually
    # moves anything -- swapping direction="down" for direction="up" in
    # set_plan would pass all of them. 1200.07 is not a multiple of the
    # instrument's 5-paise tick (make_instrument's default), so this is the
    # case that actually exercises the direction.
    plan = await set_plan(
        db_session,
        CLOCK,
        redis_client,
        holding=holding,
        stop_loss=Decimal("1200.07"),
        target=None,
        exit_date=None,
    )
    assert plan.stop_loss == Decimal("1200.0500")


async def test_a_misaligned_target_rounds_up_to_the_tick(db_session, redis_client, holding) -> None:
    # Fix round 1, finding I3's other half: 1399.97 is not a multiple of the
    # 5-paise tick, so a target here must round up, never down.
    plan = await set_plan(
        db_session,
        CLOCK,
        redis_client,
        holding=holding,
        stop_loss=None,
        target=Decimal("1399.97"),
        exit_date=None,
    )
    assert plan.target == Decimal("1400.0000")


async def test_an_exit_date_is_stored_and_read_back(db_session, redis_client, holding) -> None:
    # Fix round 1, finding I4: forcing exit_date to None on the insert
    # branch of set_plan passes every other test here, since none of them
    # assert on it after a fresh create.
    chosen = TOMORROW
    plan = await set_plan(
        db_session,
        CLOCK,
        redis_client,
        holding=holding,
        stop_loss=None,
        target=None,
        exit_date=chosen,
    )
    assert plan.exit_date == chosen
    fetched = await get_plan(db_session, holding_id=holding.id)
    assert fetched is not None
    assert fetched.exit_date == chosen


async def test_replacing_a_plan_updates_the_exit_date(db_session, redis_client, holding) -> None:
    # Fix round 1, finding I4's other half: forcing exit_date to None on the
    # update branch passes every other test here too, since
    # test_replacing_a_plan_keeps_one_row never sets an exit_date at all.
    await set_plan(
        db_session,
        CLOCK,
        redis_client,
        holding=holding,
        stop_loss=None,
        target=None,
        exit_date=TOMORROW,
    )
    replaced = NEXT_WEEK
    second = await set_plan(
        db_session,
        CLOCK,
        redis_client,
        holding=holding,
        stop_loss=None,
        target=None,
        exit_date=replaced,
    )
    assert second.exit_date == replaced


async def test_a_plan_cannot_be_set_on_a_position_that_has_been_closed(
    db_session, redis_client, holding
) -> None:
    """The other direction of §4.3's one-plan-per-holding rule.

    `execute_fill` deletes a plan when a sell takes the holding to zero
    (fills.py, the only place that rule lives) -- but the qty-0 row itself
    survives on purpose, so nothing stopped a `PUT /exit-plan` arriving a
    moment later from writing a fresh plan onto a closed position. The
    order ticket could do it with a full sell plus anything typed; any
    other client could too, which is why the refusal is here.

    What it prevents is concrete, not tidiness: `fills.py` reuses the row on
    a re-buy, so a stop left on a zero holding fires the instant the holding
    goes positive again and liquidates a position the trader never set it
    for.
    """
    holding.qty = Decimal("0")
    await db_session.flush()

    with pytest.raises(ExitPlanInvalid, match="no longer hold"):
        await set_plan(
            db_session,
            CLOCK,
            redis_client,
            holding=holding,
            stop_loss=Decimal("1100.00"),
            target=None,
            exit_date=None,
        )

    assert await get_plan(db_session, holding_id=holding.id) is None
    # And nothing was added to the watch set for an instrument with no live
    # plan -- the refusal happens before any Redis write.
    assert holding.instrument_id not in await watched_instruments(redis_client)
