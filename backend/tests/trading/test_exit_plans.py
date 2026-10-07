from datetime import date
from decimal import Decimal

import pytest

from paperbull.trading.errors import ExitPlanInvalid
from paperbull.trading.exit_plans import (
    WATCH_KEY,
    clear_plan,
    get_plan,
    refresh_watch_set,
    set_plan,
    watched_instruments,
)
from paperbull.trading.models import Holding

from .test_ledger import make_portfolio
from .test_schema import make_holding, make_instrument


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
        redis_client,
        holding=holding,
        stop_loss=Decimal("1200.00"),
        target=None,
        exit_date=None,
    )
    await clear_plan(db_session, redis_client, holding_id=holding.id)
    assert holding.instrument_id not in await watched_instruments(redis_client)
    assert await get_plan(db_session, holding_id=holding.id) is None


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
        redis_client,
        holding=holding,
        stop_loss=Decimal("1200.00"),
        target=None,
        exit_date=None,
    )
    await set_plan(
        db_session,
        redis_client,
        holding=other_holding,
        stop_loss=Decimal("1100.00"),
        target=None,
        exit_date=None,
    )

    await clear_plan(db_session, redis_client, holding_id=holding.id)

    assert holding.instrument_id in await watched_instruments(redis_client)
    assert await get_plan(db_session, holding_id=other_holding.id) is not None


async def test_replacing_a_plan_keeps_one_row(db_session, redis_client, holding) -> None:
    # Section 4.3's keep/replace: buying more of a held stock prompts the
    # user, and "replace" overwrites rather than adding a second plan.
    first = await set_plan(
        db_session,
        redis_client,
        holding=holding,
        stop_loss=Decimal("1200.00"),
        target=None,
        exit_date=None,
    )
    second = await set_plan(
        db_session,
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
        redis_client,
        holding=holding,
        stop_loss=Decimal("1100.00"),
        target=None,
        exit_date=None,
    )
    assert plan.stop_loss == Decimal("1100.0000")


async def test_an_exit_date_in_the_past_is_refused(db_session, redis_client, holding) -> None:
    # `set_plan` has no clock to fake, so this is judged against the real
    # wall clock (in IST) -- safe because 2020-01-01 is unambiguously past
    # no matter when this test actually runs.
    with pytest.raises(ExitPlanInvalid, match="exit date"):
        await set_plan(
            db_session,
            redis_client,
            holding=holding,
            stop_loss=None,
            target=None,
            exit_date=date(2020, 1, 1),
        )


async def test_refresh_rebuilds_the_watch_set_from_postgres(
    db_session, redis_client, holding
) -> None:
    # A Redis flush must degrade to a rebuild, not to triggers that silently
    # never fire. This runs at streamer start.
    await set_plan(
        db_session,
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
