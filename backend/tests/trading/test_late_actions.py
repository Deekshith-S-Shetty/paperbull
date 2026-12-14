"""A late corporate action scales only what was held at its ex-date (T12-R4/R5, F6).

The whole-branch review's F6: on the late path a split or bonus scaled a
holding's *whole* quantity, the shares bought since the ex-date included, and a
dividend was credited on the current quantity. `_since_the_ex_date` now reads
the window -- the fills from midnight IST on the ex-date to the application --
and the applier scales only `qty - net window fills`; a shape the record cannot
reconstruct is refused, rolled back and reported, never guessed.

Every fixture writes the late book directly: the holding as `fills.py` would
have left it (average cost blended at each buy, realised P&L accrued at each
sale, no charges) and the fills that produced it. Every expected figure is
worked by hand in the test's docstring. The action goes ex Monday 2026-09-28
and the sweep runs at 08:45 IST on Tuesday 09-29 unless a test says otherwise.
"""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select, update

from paperbull.market_data.corporate_actions.models import CorporateAction
from paperbull.market_data.corporate_actions.parser import ActionKind
from paperbull.market_data.instruments.models import InstrumentSuccession
from paperbull.platform.clock import FakeClock
from paperbull.trading.corporate_actions import (
    LateApplicationRefused,
    apply_due_corporate_actions,
    apply_due_successions,
)
from paperbull.trading.enums import DataQuality, OrderSide, OrderStatus, OrderType, Validity
from paperbull.trading.models import (
    CorporateActionApplication,
    ExitPlan,
    Fill,
    Holding,
    InstrumentSuccessionApplication,
    Order,
    Portfolio,
)

from .test_corporate_actions import (
    _EX_DATE,
    _applications,
    _applied_at,
    _dividend_credit,
    _make_model_portfolio,
    _seed_action,
)
from .test_ledger import NOW, make_portfolio
from .test_schema import make_instrument
from .test_successions_apply import _listings, _switch

_FRIDAY = datetime(2026, 9, 25, 4, 0, tzinfo=UTC)  # 09:30 IST, before the ex-date
_LAST_MINUTE = datetime(2026, 9, 27, 18, 29, tzinfo=UTC)  # 23:59 IST, the eve of the ex-date
_ON_TIME = datetime(2026, 9, 28, 3, 15, tzinfo=UTC)  # 08:45 IST on the ex-date
_EX_OPEN = datetime(2026, 9, 28, 3, 45, tzinfo=UTC)  # 09:15 IST on the ex-date
_WINDOW = datetime(2026, 9, 28, 4, 30, tzinfo=UTC)  # 10:00 IST on the ex-date
_WINDOW_LATER = datetime(2026, 9, 28, 5, 30, tzinfo=UTC)  # 11:00 IST on the ex-date
_LATE = datetime(2026, 9, 29, 3, 15, tzinfo=UTC)  # 08:45 IST the day after
_SPLIT = "From Rs 10/- Per Share To Rs 2/- Per Share"
_TWELVE_FIFTY = Decimal("12.5000")


async def _filled(
    db_session,
    *,
    portfolio_id: int,
    instrument_id: int,
    at: datetime,
    side: str,
    qty: str,
    price: str,
) -> None:
    """One filled market order and its fill, charges nil: the only record of
    *when* a share arrived or left (`fills` carries no side; its order does)."""
    order = Order(
        portfolio_id=portfolio_id,
        instrument_id=instrument_id,
        side=side,
        type=OrderType.MARKET,
        qty=Decimal(qty),
        limit_price=None,
        validity=Validity.DAY,
        status=OrderStatus.FILLED,
        reserved_amount=None,
        placed_at=at,
    )
    db_session.add(order)
    await db_session.flush()
    db_session.add(
        Fill(
            order_id=order.id,
            qty=Decimal(qty),
            price=Decimal(price),
            charges={},
            charges_total=Decimal("0.00"),
            data_quality=DataQuality.LIVE,
            filled_at=at,
        )
    )
    await db_session.flush()


async def _book(
    db_session,
    portfolio: Portfolio,
    instrument_id: int,
    *,
    qty: str,
    avg_cost: str,
    realised: str = "0.00",
    window: tuple[tuple[datetime, str, str, str], ...] = (),
    held: str = "100",
    held_at: str = "1250.0000",
    bought: datetime = _FRIDAY,
) -> Holding:
    """A late book: `held` bought on `bought` at `held_at`, then the `window`'s
    fills, and the holding row those left behind (`qty`/`avg_cost`/`realised`)."""
    await _filled(
        db_session,
        portfolio_id=portfolio.id,
        instrument_id=instrument_id,
        at=bought,
        side=OrderSide.BUY,
        qty=held,
        price=held_at,
    )
    for at, side, fill_qty, price in window:
        await _filled(
            db_session,
            portfolio_id=portfolio.id,
            instrument_id=instrument_id,
            at=at,
            side=side,
            qty=fill_qty,
            price=price,
        )
    holding = Holding(
        portfolio_id=portfolio.id,
        instrument_id=instrument_id,
        qty=Decimal(qty),
        avg_cost=Decimal(avg_cost),
        realised_pnl=Decimal(realised),
        opened_at=bought,
        updated_at=bought,
    )
    db_session.add(holding)
    await db_session.flush()
    return holding


async def _position(db_session, holding: Holding | int) -> tuple[Decimal, Decimal, Decimal]:
    """`qty`, `avg_cost`, `realised_pnl` as Postgres holds them. Takes an id
    too: a refusal rolls the sweep's session back, which expires every ORM
    object the test holds."""
    holding_id = holding if isinstance(holding, int) else holding.id
    row = (
        await db_session.execute(
            select(Holding.qty, Holding.avg_cost, Holding.realised_pnl).where(
                Holding.id == holding_id
            )
        )
    ).one()
    return row[0], row[1], row[2]


async def _recorded(db_session, action_id: int) -> list[int]:
    return list(
        await db_session.scalars(
            select(CorporateActionApplication.portfolio_id)
            .where(CorporateActionApplication.corporate_action_id == action_id)
            .order_by(CorporateActionApplication.portfolio_id)
        )
    )


async def _stamped(db_session, action_id: int) -> datetime | None:
    return await db_session.scalar(
        select(CorporateAction.applied_at).where(CorporateAction.id == action_id)
    )


async def _plan(db_session, holding: Holding, *, written: datetime) -> ExitPlan:
    plan = ExitPlan(
        holding_id=holding.id,
        stop_loss=Decimal("1000.0000"),
        target=Decimal("1500.0000"),
        exit_date=None,
        created_at=written,
        updated_at=written,
    )
    db_session.add(plan)
    await db_session.flush()
    return plan


async def _split(db_session, instrument, *, factor: str = "0.2", subject: str = _SPLIT):
    return await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.SPLIT,
        subject=subject,
        price_factor=Decimal(factor),
    )


# --- the shapes the record reconstructs ------------------------------------


async def test_a_late_split_scales_what_was_held_at_the_ex_date_and_not_the_top_up(
    db_session, redis_client
) -> None:
    """F6's own shape. Held 100 @ ₹1,250 going into the ex-date, an exit plan
    (stop ₹1,000, target ₹1,500) set on Friday; a ₹10 -> ₹2 split (0.2) goes
    ex Monday and is linked only on Tuesday; on Monday at 10:00 the user
    bought 50 more at the adjusted ₹260. The late book: 150 @ (125,000 +
    13,000) / 150 = ₹920.0000.

    On time it would have read 500 @ ₹250, then the 50 @ ₹260: 550 @
    138,000 / 550 = 250.90909 -> **₹250.9091**; the cost is unchanged by a
    split, so the late book's 150 x 920 = ₹1,38,000 over 550 is the same
    figure. The plan was priced before the ex-date: 1,000 x 0.2 = **200**,
    1,500 x 0.2 = **300**, both on the 5-paise tick. The whole-holding scaling
    gave 750 @ ₹184 -- 200 shares the user never owned."""
    user = await make_portfolio(db_session, "t12-topup@example.com")
    instrument = await make_instrument(db_session, symbol="T12TOP", isin="INET12TOP001")
    holding = await _book(
        db_session,
        user,
        instrument.id,
        qty="150",
        avg_cost="920.0000",
        window=((_WINDOW, OrderSide.BUY, "50", "260.0000"),),
    )
    plan = await _plan(db_session, holding, written=_FRIDAY)
    action = await _split(db_session, instrument)
    await db_session.commit()

    claimed = await apply_due_corporate_actions(db_session, FakeClock(_LATE), redis=redis_client)

    assert await _position(db_session, holding) == (
        Decimal("550.00000000"),
        Decimal("250.9091"),
        Decimal("0.00"),
    )
    stored_plan = (
        await db_session.execute(
            select(ExitPlan.stop_loss, ExitPlan.target).where(ExitPlan.id == plan.id)
        )
    ).one()
    assert tuple(stored_plan) == (Decimal("200.0000"), Decimal("300.0000"))
    assert claimed == 1
    assert await _applied_at(db_session, action) == _LATE


async def test_a_late_split_on_a_trimmed_position_restates_what_its_sale_realised(
    db_session, redis_client
) -> None:
    """Held 100 @ ₹1,250; on the ex-date, before the split was applied, the
    user sold 40 at the adjusted ₹260. The late book: 60 @ ₹1,250 (a sale
    never moves the average cost), and `fills.py` realised (260 - 1,250) x 40
    = **-₹39,600.00** -- a loss that never happened.

    On time: 500 @ ₹250, sell 40 @ ₹260, realising (260 - 250) x 40 =
    **₹400.00**, leaving **460 @ ₹250.0000**. The late book's average cost
    is the ex-date's, so 1,250 x 0.2 = 250.0000 exactly, and the sale is
    restated against it: -39,600 - (-39,600) + 400 = 400.00. The
    whole-holding scaling gave 300 @ ₹250 and kept the false loss."""
    user = await make_portfolio(db_session, "t12-trim@example.com")
    instrument = await make_instrument(db_session, symbol="T12TRM", isin="INET12TRM001")
    holding = await _book(
        db_session,
        user,
        instrument.id,
        qty="60",
        avg_cost="1250.0000",
        realised="-39600.00",
        window=((_WINDOW, OrderSide.SELL, "40", "260.0000"),),
    )
    await _split(db_session, instrument)
    await db_session.commit()

    claimed = await apply_due_corporate_actions(db_session, FakeClock(_LATE), redis=redis_client)

    assert await _position(db_session, holding) == (
        Decimal("460.00000000"),
        Decimal("250.0000"),
        Decimal("400.00"),
    )
    assert claimed == 1


async def test_a_late_bonus_on_a_topped_up_position_rounds_as_the_on_time_book_would(
    db_session, redis_client
) -> None:
    """A bonus, at the factor that does not terminate: `Bonus 2:1` stores
    0.3333333333. Held 300 @ ₹100, bought 30 more at ₹34 on the ex-date:
    the late book is 330 @ (30,000 + 1,020) / 330 = ₹94.0000.

    The ex-date's 300 scale exactly as `adjust()` scales a whole holding:
    300 / 0.3333333333 = 900.00000009000... -> **900.00000009** at 8dp, plus
    the 30 unscaled = **930.00000009**. The cost, ₹31,020, over that:
    33.354838706... -> **₹33.3548**. Whole-holding scaling gave
    990.00000010 @ ₹31.3333 -- 60 bonus shares on shares bought after the
    record date."""
    user = await make_portfolio(db_session, "t12-bonus@example.com")
    instrument = await make_instrument(db_session, symbol="T12BON", isin="INET12BON001")
    holding = await _book(
        db_session,
        user,
        instrument.id,
        qty="330",
        avg_cost="94.0000",
        held="300",
        held_at="100.0000",
        window=((_WINDOW, OrderSide.BUY, "30", "34.0000"),),
    )
    await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.BONUS,
        subject="Bonus 2:1",
        price_factor=Decimal("0.3333333333"),
    )
    await db_session.commit()

    await apply_due_corporate_actions(db_session, FakeClock(_LATE), redis=redis_client)

    assert (await _position(db_session, holding))[:2] == (
        Decimal("930.00000009"),
        Decimal("33.3548"),
    )


async def test_a_model_portfolios_top_up_booked_at_the_open_survives_a_same_day_late_split(
    db_session, redis_client
) -> None:
    """A model portfolio, and the same-day late claim. The runner booked
    4,877 @ ₹100 on Friday and, on the ex-date's own session, a top-up the
    split re-sized to 4,850 @ ₹20, stamped at the 09:15 open (T6-R1). The
    08:45 run missed the split; it is applied at 23:55 IST the same day.

    The late book: 9,727 @ (4,87,700 + 97,000) / 9,727 = 60.11103... ->
    ₹60.1110. On time: 24,385 @ ₹20, then 4,850 @ ₹20 = **29,235** -- the
    runner suite's own figure. Here the ex-date's 4,877 scale to 24,385 and
    the window's 4,850 are added: 29,235, at 9,727 x 60.1110 / 29,235 =
    19.99998... -> **₹20.0000**. Whole-holding scaling gave 48,635: the
    whole-branch review's 19,400 phantom shares."""
    model = await _make_model_portfolio(db_session, strategy_code="T12_MODEL")
    instrument = await make_instrument(db_session, symbol="T12MOD", isin="INET12MOD001")
    holding = await _book(
        db_session,
        model,
        instrument.id,
        qty="9727",
        avg_cost="60.1110",
        held="4877",
        held_at="100.0000",
        window=((_EX_OPEN, OrderSide.BUY, "4850", "20.0000"),),
    )
    await _split(db_session, instrument)
    await db_session.commit()

    same_day = FakeClock(datetime(2026, 9, 28, 18, 25, tzinfo=UTC))  # 23:55 IST
    claimed = await apply_due_corporate_actions(db_session, same_day, redis=redis_client)

    assert (await _position(db_session, holding))[:2] == (
        Decimal("29235.00000000"),
        Decimal("20.0000"),
    )
    assert claimed == 1


async def test_an_on_time_split_scales_everything_bought_before_the_ex_date(
    db_session, redis_client
) -> None:
    """The on-time path is untouched. A buy at 23:59 IST the evening before
    the ex-date is held going into it, and the 08:45 run scales the whole
    holding: 100 @ ₹1,250 -> **500 @ ₹250**. The window starts at midnight,
    not a minute earlier."""
    user = await make_portfolio(db_session, "t12-ontime@example.com")
    instrument = await make_instrument(db_session, symbol="T12ONT", isin="INET12ONT001")
    holding = await _book(
        db_session, user, instrument.id, qty="100", avg_cost="1250.0000", bought=_LAST_MINUTE
    )
    await _split(db_session, instrument)
    await db_session.commit()

    await apply_due_corporate_actions(db_session, FakeClock(_ON_TIME), redis=redis_client)

    assert await _position(db_session, holding) == (
        Decimal("500.00000000"),
        Decimal("250.0000"),
        Decimal("0.00"),
    )


async def test_a_late_split_and_bonus_sharing_an_ex_date_both_scale_only_the_ex_date_holding(
    db_session, redis_client
) -> None:
    """Two factors, one ex-date, both late, over a top-up. The split goes
    first (lower id): 100 held -> 500, plus the 50 bought = 550 @ 138,000 /
    550 = ₹250.9091 (as in the first test). The bonus (1:1, 0.5) then finds
    a split already applied *on its own ex-date* -- the holding is in that
    ex-date's share base, not a later one -- so it scales 550 - 50 = 500 ->
    1,000, plus the 50 = **1,050** @ 550 x 250.9091 / 1,050 = 131.42857...
    -> **₹131.4286**. On time: 100 -> 500 -> 1,000 @ ₹125, plus 50 @ ₹260 =
    1,050 @ 1,38,000 / 1,050 = ₹131.4286. Read as a *later* share base, the
    bonus would be refused and the holding left at 550."""
    user = await make_portfolio(db_session, "t12-pair@example.com")
    instrument = await make_instrument(db_session, symbol="T12PAR", isin="INET12PAR001")
    holding = await _book(
        db_session,
        user,
        instrument.id,
        qty="150",
        avg_cost="920.0000",
        window=((_WINDOW, OrderSide.BUY, "50", "260.0000"),),
    )
    await _split(db_session, instrument)
    await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.BONUS,
        subject="Bonus 1:1",
        price_factor=Decimal("0.5"),
    )
    await db_session.commit()

    claimed = await apply_due_corporate_actions(db_session, FakeClock(_LATE), redis=redis_client)

    assert (await _position(db_session, holding))[:2] == (
        Decimal("1050.00000000"),
        Decimal("131.4286"),
    )
    assert claimed == 2


@pytest.mark.parametrize(
    ("window", "now_held"),
    [
        pytest.param(((_WINDOW, OrderSide.BUY, "50", "260.0000"),), "150", id="topped_up"),
        pytest.param(((_WINDOW, OrderSide.SELL, "40", "260.0000"),), "60", id="trimmed"),
        pytest.param(
            (
                (_WINDOW, OrderSide.SELL, "100", "250.0000"),
                (_WINDOW_LATER, OrderSide.BUY, "30", "255.0000"),
            ),
            "30",
            id="closed_and_reopened",
        ),
        pytest.param(((_WINDOW, OrderSide.SELL, "100", "250.0000"),), "0", id="sold_out"),
    ],
)
async def test_a_late_dividend_is_credited_on_what_was_held_at_the_ex_date(
    db_session, redis_client, window, now_held: str
) -> None:
    """§3.4 row 2: *"amount per share x qty held at ex-date"*. Held 100 going
    into the ex-date, ₹12.50 a share, linked a day late: **₹1,250.00** in
    every shape, because a dividend needs no cost and the window's net
    fills always give the quantity -- 150 - 50, 60 + 40, 30 - (30 - 100),
    0 + 100. The current quantity paid ₹1,875.00, ₹750.00, ₹375.00 and
    nothing."""
    user = await make_portfolio(db_session, f"t12-div-{now_held}@example.com")
    instrument = await make_instrument(db_session, symbol="T12DIV", isin="INET12DIV001")
    await _book(db_session, user, instrument.id, qty=now_held, avg_cost="0.0000", window=window)
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.DIVIDEND,
        subject="Dividend - Rs 12.50 Per Share",
        dividend_amount=_TWELVE_FIFTY,
    )
    await db_session.commit()

    await apply_due_corporate_actions(db_session, FakeClock(_LATE), redis=redis_client)

    assert await _dividend_credit(db_session, user.id) == Decimal("1250.00")
    assert await _applications(db_session, action) == [user.id]


# --- the shapes it refuses ---------------------------------------------------


@pytest.mark.parametrize(
    ("factor", "book", "window", "plan_written", "reason"),
    [
        pytest.param(
            "0.2",
            ("130", "920.0000", "-13000.00"),
            (
                (_WINDOW, OrderSide.BUY, "50", "260.0000"),
                (_WINDOW_LATER, OrderSide.SELL, "20", "270.0000"),
            ),
            None,
            "bought and sold",
            id="bought_and_sold",
        ),
        pytest.param(
            "0.2",
            ("0", "0.0000", "-100000.00"),
            ((_WINDOW, OrderSide.SELL, "100", "250.0000"),),
            None,
            "closed the position",
            id="closed",
        ),
        pytest.param(
            "0.2",
            ("30", "255.0000", "-100000.00"),
            (
                (_WINDOW, OrderSide.SELL, "100", "250.0000"),
                (_WINDOW_LATER, OrderSide.BUY, "30", "255.0000"),
            ),
            None,
            "bought and sold",
            id="closed_and_reopened",
        ),
        pytest.param(
            # "From Rs 1/- To Rs 10/-": a consolidation, stored factor 10.
            # 100 held -> 10 on time, so a sale of 95 could never have been.
            "10",
            ("5", "1250.0000", "4750.00"),
            ((_WINDOW, OrderSide.SELL, "95", "1300.0000"),),
            None,
            "could not have made the sale",
            id="oversold_consolidation",
        ),
        pytest.param(
            "0.2",
            ("150", "920.0000", "0.00"),
            ((_WINDOW, OrderSide.BUY, "50", "260.0000"),),
            _WINDOW,
            "exit plan was written",
            id="plan_rewritten_after_the_open",
        ),
    ],
)
async def test_a_late_split_the_record_cannot_reconstruct_is_refused_loudly(
    db_session, redis_client, factor: str, book, window, plan_written, reason: str
) -> None:
    """T12-R4's refusals. Each holding was held at the ex-date and traded in
    the window in a shape the stored record cannot take apart: a window that
    both bought and sold (the cost each sale realised against is not
    stored), a position closed in it (`fills.py` zeroed the ex-date's
    average cost), the same closed and reopened, a consolidation's
    impossible sale, and a top-up whose plan was rewritten after the open
    (adjusted prices or the old ones re-saved: the record cannot say).

    Refused means: the holding and its plan untouched, no gate row, the
    action unstamped, the refusal named to the caller -- and every other
    holder applied as usual (`clean`, 100 @ ₹1,250 -> 500 @ ₹250)."""
    user = await make_portfolio(db_session, f"t12-refuse-{reason[:6]}@example.com")
    clean = await make_portfolio(db_session, f"t12-clean-{reason[:6]}@example.com")
    instrument = await make_instrument(db_session, symbol="T12REF", isin="INET12REF001")
    qty, avg_cost, realised = book
    holding = await _book(
        db_session,
        user,
        instrument.id,
        qty=qty,
        avg_cost=avg_cost,
        realised=realised,
        held_at="1250.0000",
        window=window,
    )
    if plan_written is not None:
        await _plan(db_session, holding, written=plan_written)
    clean_holding = await _book(db_session, clean, instrument.id, qty="100", avg_cost="1250.0000")
    action = await _split(db_session, instrument, factor=factor)
    await db_session.commit()
    # Read now: a refusal rolls the session back, expiring every ORM object.
    action_id, user_id, clean_id, holding_id, clean_holding_id = (
        action.id,
        user.id,
        clean.id,
        holding.id,
        clean_holding.id,
    )
    refusals: list[LateApplicationRefused] = []

    claimed = await apply_due_corporate_actions(
        db_session, FakeClock(_LATE), redis=redis_client, refusals=refusals
    )

    assert await _position(db_session, holding_id) == (
        Decimal(qty),
        Decimal(avg_cost),
        Decimal(realised),
    )
    assert [(r.action_id, r.portfolio_id) for r in refusals] == [(action_id, user_id)]
    assert reason in refusals[0].reason
    assert await _recorded(db_session, action_id) == [clean_id]
    assert await _stamped(db_session, action_id) is None
    assert claimed == 1
    expected_clean = (
        (Decimal("500.00000000"), Decimal("250.0000"))
        if factor == "0.2"
        else (Decimal("10.00000000"), Decimal("12500.0000"))
    )
    assert (await _position(db_session, clean_holding_id))[:2] == expected_clean


async def test_a_late_split_on_a_holding_already_in_a_later_share_base_is_refused(
    db_session, redis_client
) -> None:
    """Held 100 @ ₹1,250 at Monday's ex-date, bought 50 @ ₹260 that morning
    (150 @ ₹920); a 1:1 bonus going ex **Tuesday** was applied on time at
    Tuesday 08:45 to the whole 150 -> 300 @ ₹460. Monday's split is linked
    on Wednesday. The window's fills (50, Monday) are in Monday's shares, the
    holding in Tuesday's: no subtraction of the two means anything, so it
    is refused and the holding stays at 300 @ ₹460."""
    user = await make_portfolio(db_session, "t12-rebased@example.com")
    instrument = await make_instrument(db_session, symbol="T12REB", isin="INET12REB001")
    holding = await _book(
        db_session,
        user,
        instrument.id,
        qty="300",
        avg_cost="460.0000",
        window=((_WINDOW, OrderSide.BUY, "50", "260.0000"),),
    )
    tuesday = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.BONUS,
        subject="Bonus 1:1",
        price_factor=Decimal("0.5"),
        ex_date=_EX_DATE + timedelta(days=1),
        applied_at=_LATE,
    )
    db_session.add(
        CorporateActionApplication(
            corporate_action_id=tuesday.id, portfolio_id=user.id, applied_at=_LATE
        )
    )
    action = await _split(db_session, instrument)
    await db_session.commit()
    # Read now: a refusal rolls the session back, expiring every ORM object.
    action_id, user_id, holding_id = action.id, user.id, holding.id
    refusals: list[LateApplicationRefused] = []

    await apply_due_corporate_actions(
        db_session, FakeClock(_LATE + timedelta(days=1)), redis=redis_client, refusals=refusals
    )

    assert (await _position(db_session, holding_id))[:2] == (
        Decimal("300.00000000"),
        Decimal("460.0000"),
    )
    assert [(r.action_id, r.portfolio_id) for r in refusals] == [(action_id, user_id)]
    assert "another share base" in refusals[0].reason


async def test_a_late_dividend_after_its_own_ex_dates_split_was_applied_is_refused(
    db_session, redis_client
) -> None:
    """A ₹12.50 dividend and a 1:5 split share Monday's ex-date. The split
    was applied on time (100 -> 500); the dividend is linked on Tuesday. It
    was declared on the pre-split 100 (₹1,250.00), but the holding now
    counts 500, so crediting it would pay ₹6,250.00. Refused, nothing
    paid, rather than reversing the split's factor by hand."""
    user = await make_portfolio(db_session, "t12-div-rebased@example.com")
    instrument = await make_instrument(db_session, symbol="T12DRB", isin="INET12DRB001")
    await _book(db_session, user, instrument.id, qty="500", avg_cost="250.0000")
    split = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.SPLIT,
        subject=_SPLIT,
        price_factor=Decimal("0.2"),
        applied_at=_ON_TIME,
    )
    db_session.add(
        CorporateActionApplication(
            corporate_action_id=split.id, portfolio_id=user.id, applied_at=_ON_TIME
        )
    )
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.DIVIDEND,
        subject="Dividend - Rs 12.50 Per Share",
        dividend_amount=_TWELVE_FIFTY,
    )
    await db_session.commit()
    # Read now: a refusal rolls the session back, expiring every ORM object.
    action_id, user_id = action.id, user.id
    refusals: list[LateApplicationRefused] = []

    await apply_due_corporate_actions(
        db_session, FakeClock(_LATE), redis=redis_client, refusals=refusals
    )

    assert await _dividend_credit(db_session, user_id) is None
    assert [(r.action_id, r.portfolio_id) for r in refusals] == [(action_id, user_id)]
    assert await _stamped(db_session, action_id) is None


# --- successions --------------------------------------------------------------


async def _migrated(
    db_session, portfolio: Portfolio, *, predecessor, successor, holding: Holding, at: datetime
) -> None:
    """A `moved` migration of `holding` off `predecessor`, recorded at `at`, as
    `migrate_portfolio` records one (the fields `_lineage` and the follower
    path read)."""
    db_session.add(
        InstrumentSuccessionApplication(
            predecessor_id=predecessor.id,
            portfolio_id=portfolio.id,
            applied_at=at,
            detail={
                "successor_id": successor.id,
                "mode": "moved",
                "factors": [],
                "holding_id": holding.id,
                "before": {"qty": str(holding.qty), "avg_cost": "1250.0000"},
            },
        )
    )
    await db_session.flush()


async def _succession(db_session, predecessor, successor, effective: date) -> None:
    db_session.add(
        InstrumentSuccession(
            predecessor_id=predecessor.id,
            successor_id=successor.id,
            effective_date=effective,
            rule="auto",
            status="active",
            price_factor=None,
            evidence="test fixture",
            detected_at=NOW,
        )
    )
    await db_session.flush()


async def test_a_late_split_on_a_holding_a_migration_reached_in_the_window_is_refused(
    db_session, redis_client
) -> None:
    """The old listing switched to the new one effective Friday 09-25, but the
    holding migrated only on Monday evening (successions were switched on
    late): 100 @ ₹1,250, then 50 more of the new listing bought on Tuesday at
    ₹260, so 150 @ ₹920. A split on the new listing, ex Monday, is linked on
    Wednesday. The migration moved shares *and* cost into the holding inside
    the window, which the fills on this listing do not record: refused, left
    at 150 @ ₹920. Read as an ordinary top-up it would be 550."""
    user = await make_portfolio(db_session, "t12-migrated@example.com")
    old = await make_instrument(db_session, symbol="T12OLD", isin="INET12OLD001")
    new = await make_instrument(db_session, symbol="T12OLD", isin="INET12NEW001")
    await _succession(db_session, old, new, date(2026, 9, 25))
    await _filled(
        db_session,
        portfolio_id=user.id,
        instrument_id=old.id,
        at=datetime(2026, 9, 10, 4, 0, tzinfo=UTC),
        side=OrderSide.BUY,
        qty="100",
        price="1250.0000",
    )
    await _filled(
        db_session,
        portfolio_id=user.id,
        instrument_id=new.id,
        at=_LATE + timedelta(hours=1),
        side=OrderSide.BUY,
        qty="50",
        price="260.0000",
    )
    holding = Holding(
        portfolio_id=user.id,
        instrument_id=new.id,
        qty=Decimal("150"),
        avg_cost=Decimal("920.0000"),
        realised_pnl=Decimal("0.00"),
        opened_at=_FRIDAY,
        updated_at=_LATE,
    )
    db_session.add(holding)
    await db_session.flush()
    await _migrated(
        db_session,
        user,
        predecessor=old,
        successor=new,
        holding=holding,
        at=datetime(2026, 9, 28, 14, 30, tzinfo=UTC),  # Monday 20:00 IST
    )
    action = await _split(db_session, new)
    await db_session.commit()
    # Read now: a refusal rolls the session back, expiring every ORM object.
    action_id, user_id, holding_id = action.id, user.id, holding.id
    refusals: list[LateApplicationRefused] = []

    await apply_due_corporate_actions(
        db_session, FakeClock(_LATE + timedelta(days=1)), redis=redis_client, refusals=refusals
    )

    assert (await _position(db_session, holding_id))[:2] == (
        Decimal("150.00000000"),
        Decimal("920.0000"),
    )
    assert [(r.action_id, r.portfolio_id) for r in refusals] == [(action_id, user_id)]
    assert "succession" in refusals[0].reason


async def test_a_late_dividend_on_a_holding_whose_old_listing_traded_in_the_window_is_refused(
    db_session, redis_client
) -> None:
    """The holding is on the new listing, moved there on Tuesday 09-29 (the
    switch's effective date) from the old one: 100 held for weeks, plus 50
    of the *old* listing bought on Monday, the dividend's ex-date. The
    dividend on the new listing is linked on Wednesday. Its window holds a
    fill on the old listing, so the new listing's fills (none) do not date
    the 150: refused. The current quantity would pay ₹1,875.00 for the 100
    held (₹1,250.00)."""
    user = await make_portfolio(db_session, "t12-lineage@example.com")
    old = await make_instrument(db_session, symbol="T12LIN", isin="INET12LIN001")
    new = await make_instrument(db_session, symbol="T12LIN", isin="INET12LIN002")
    await _succession(db_session, old, new, _EX_DATE + timedelta(days=1))
    await _filled(
        db_session,
        portfolio_id=user.id,
        instrument_id=old.id,
        at=datetime(2026, 9, 10, 4, 0, tzinfo=UTC),
        side=OrderSide.BUY,
        qty="100",
        price="1250.0000",
    )
    await _filled(
        db_session,
        portfolio_id=user.id,
        instrument_id=old.id,
        at=_WINDOW,
        side=OrderSide.BUY,
        qty="50",
        price="1250.0000",
    )
    holding = Holding(
        portfolio_id=user.id,
        instrument_id=new.id,
        qty=Decimal("150"),
        avg_cost=Decimal("1250.0000"),
        realised_pnl=Decimal("0.00"),
        opened_at=_FRIDAY,
        updated_at=_LATE,
    )
    db_session.add(holding)
    await db_session.flush()
    await _migrated(db_session, user, predecessor=old, successor=new, holding=holding, at=_LATE)
    action = await _seed_action(
        db_session,
        new,
        kind=ActionKind.DIVIDEND,
        subject="Dividend - Rs 12.50 Per Share",
        dividend_amount=_TWELVE_FIFTY,
    )
    await db_session.commit()
    # Read now: a refusal rolls the session back, expiring every ORM object.
    action_id, user_id = action.id, user.id
    refusals: list[LateApplicationRefused] = []

    await apply_due_corporate_actions(
        db_session, FakeClock(_LATE + timedelta(days=1)), redis=redis_client, refusals=refusals
    )

    assert await _dividend_credit(db_session, user_id) is None
    assert [(r.action_id, r.portfolio_id) for r in refusals] == [(action_id, user_id)]
    assert "migrated from traded" in refusals[0].reason


async def test_a_follower_that_traded_the_old_listing_after_the_ex_date_is_refused(
    db_session, redis_client
) -> None:
    """T12-R5. The holder bought 100 of the old listing on 09-01 and 50 more
    on 09-16; a ₹7 dividend went ex 09-15; the switch on 09-23 carried all
    150 off; the dividend is linked to the old listing on 09-24, after the
    migration. It is entitled on 100 (₹700.00) but carried 150: T4-R14
    credited the carried ₹1,050.00. Now it is refused: nothing credited, no
    gate row, the action unstamped."""
    clock = FakeClock(datetime(2026, 9, 24, 3, 15, tzinfo=UTC))  # Thursday 08:45 IST
    holder = await make_portfolio(db_session, "t12-follower@example.com")
    pred, succ = await _listings(db_session, "T")
    await _switch(db_session, pred, succ)
    await _book(
        db_session,
        holder,
        pred.id,
        qty="150",
        avg_cost="1250.0000",
        bought=datetime(2026, 9, 1, 5, 0, tzinfo=UTC),
        window=((datetime(2026, 9, 16, 5, 0, tzinfo=UTC), OrderSide.BUY, "50", "1250.0000"),),
    )
    await db_session.commit()
    assert await apply_due_successions(db_session, clock, redis=redis_client) == 1
    action = await _seed_action(
        db_session,
        pred,
        kind=ActionKind.DIVIDEND,
        subject="Dividend - Rs 7 Per Share",
        dividend_amount=Decimal("7.0000"),
        ex_date=date(2026, 9, 15),
    )
    await db_session.commit()
    # Read now: a refusal rolls the session back, expiring every ORM object.
    action_id, holder_id = action.id, holder.id
    refusals: list[LateApplicationRefused] = []

    claimed = await apply_due_corporate_actions(
        db_session, clock, redis=redis_client, refusals=refusals
    )

    assert await _dividend_credit(db_session, holder_id) is None
    assert [(r.action_id, r.portfolio_id) for r in refusals] == [(action_id, holder_id)]
    assert claimed == 0
    assert await _recorded(db_session, action_id) == []
    stamped = await db_session.scalar(
        select(CorporateAction.applied_at).where(CorporateAction.id == action_id)
    )
    assert stamped is None


# --- fix round 12b ------------------------------------------------------------

_TUESDAY = _EX_DATE + timedelta(days=1)
_WEDNESDAY_0845 = _LATE + timedelta(days=1)


class _TickingClock(FakeClock):
    """A clock that moves a millisecond each time it is read, as a real one
    does between two statements. `FakeClock` returns one instant to every
    caller, which would let two reads of "now" in one application agree by
    accident."""

    def now(self) -> datetime:
        at = super().now()
        self.advance(timedelta(milliseconds=1))
        return at


async def _refused_split_book(db_session, email: str, symbol: str):
    """The bought-and-sold book (refused for a split): 100 @ ₹1,250 on Friday;
    on Monday, the split's ex-date, bought 50 @ ₹260 (150 @ ₹920) and sold 20
    @ ₹270, realising (270 - 920) x 20 = -₹13,000.00. Late book 130 @ ₹920."""
    user = await make_portfolio(db_session, email)
    instrument = await make_instrument(db_session, symbol=symbol, isin=f"INE{symbol}0001")
    holding = await _book(
        db_session,
        user,
        instrument.id,
        qty="130",
        avg_cost="920.0000",
        realised="-13000.00",
        window=(
            (_WINDOW, OrderSide.BUY, "50", "260.0000"),
            (_WINDOW_LATER, OrderSide.SELL, "20", "270.0000"),
        ),
    )
    return user, instrument, holding


@pytest.mark.parametrize("seeded", ["split_first", "later_first"])
@pytest.mark.parametrize("later", ["dividend", "bonus"])
async def test_a_later_action_on_a_holding_whose_split_was_refused_is_refused_too(
    db_session, redis_client, later: str, seeded: str
) -> None:
    """T12-R9 (the T12 review's I-1). The split, ex Monday, is refused for
    `user` (bought and sold in its window), so `user`'s holding stays in the
    pre-split base: 130, where the on-time book holds 500 + 50 - 20 = 530.
    A second action goes ex Tuesday, on time:

    * a ₹12.50 dividend would be credited on the 130, ₹1,625.00, where the
      on-time book is owed 530 x 12.50 = ₹6,625.00;
    * a 1:1 bonus would take the 130 to 260 @ ₹460, where on time it is
      1,060.

    Both are refused instead, named after the split, and left unstamped; the
    next morning's sweep refuses both again, because the split is re-offered
    first. `clean` (100 @ ₹1,250, no trades) gets both as usual: 500 @ ₹250,
    then ₹6,250.00, or 1,000 @ ₹125.

    `later_first` seeds the Tuesday action *before* the split, so it has the
    lower id -- the order a split ingested or linked late arrives in. The
    block follows the sweep's ex-date order, not ids (T12-R15)."""
    user, instrument, holding = await _refused_split_book(
        db_session, f"t12b-chain-{later}@example.com", f"T12C{later[0].upper()}"
    )
    clean = await make_portfolio(db_session, f"t12b-chain-clean-{later}@example.com")
    clean_holding = await _book(db_session, clean, instrument.id, qty="100", avg_cost="1250.0000")
    if seeded == "split_first":
        split = await _split(db_session, instrument)
    if later == "dividend":
        second = await _seed_action(
            db_session,
            instrument,
            kind=ActionKind.DIVIDEND,
            subject="Dividend - Rs 12.50 Per Share",
            dividend_amount=_TWELVE_FIFTY,
            ex_date=_TUESDAY,
        )
    else:
        second = await _seed_action(
            db_session,
            instrument,
            kind=ActionKind.BONUS,
            subject="Bonus 1:1",
            price_factor=Decimal("0.5"),
            ex_date=_TUESDAY,
        )
    if seeded == "later_first":
        split = await _split(db_session, instrument)
    await db_session.commit()
    user_id, clean_id, split_id, second_id = user.id, clean.id, split.id, second.id
    assert (split_id < second_id) is (seeded == "split_first")
    holding_id, clean_holding_id = holding.id, clean_holding.id

    for morning in (_LATE, _WEDNESDAY_0845):
        refusals: list[LateApplicationRefused] = []
        await apply_due_corporate_actions(
            db_session, FakeClock(morning), redis=redis_client, refusals=refusals
        )
        assert [(r.action_id, r.portfolio_id) for r in refusals] == [
            (split_id, user_id),
            (second_id, user_id),
        ]
        assert f"corporate action {split_id}" in refusals[1].reason
        assert [r.blocked_by for r in refusals] == [None, split_id]

    assert await _position(db_session, holding_id) == (
        Decimal("130.00000000"),
        Decimal("920.0000"),
        Decimal("-13000.00"),
    )
    assert await _recorded(db_session, second_id) == [clean_id]
    assert await _stamped(db_session, second_id) is None
    if later == "dividend":
        assert await _dividend_credit(db_session, user_id) is None
        assert await _dividend_credit(db_session, clean_id) == Decimal("6250.00")
    else:
        assert (await _position(db_session, clean_holding_id))[:2] == (
            Decimal("1000.00000000"),
            Decimal("125.0000"),
        )


async def test_a_dividend_sharing_a_refused_splits_ex_date_is_still_credited(
    db_session, redis_client
) -> None:
    """The block's other edge (T12-R9). A ₹12.50 dividend shares the refused
    split's Monday ex-date. The sweep credits a dividend before a split on
    one ex-date, and it was declared on the pre-split count -- the base the
    refused holding is still in. So it is credited, on 130 - (50 - 20) = 100:
    ₹1,250.00, exactly as on time; only the split is refused."""
    user, instrument, _holding = await _refused_split_book(
        db_session, "t12b-sameday@example.com", "T12SD"
    )
    split = await _split(db_session, instrument)
    await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.DIVIDEND,
        subject="Dividend - Rs 12.50 Per Share",
        dividend_amount=_TWELVE_FIFTY,
    )
    await db_session.commit()
    user_id, split_id = user.id, split.id
    refusals: list[LateApplicationRefused] = []

    await apply_due_corporate_actions(
        db_session, FakeClock(_LATE), redis=redis_client, refusals=refusals
    )

    assert [(r.action_id, r.portfolio_id) for r in refusals] == [(split_id, user_id)]
    assert await _dividend_credit(db_session, user_id) == Decimal("1250.00")


async def test_the_engines_own_plan_write_does_not_refuse_the_next_late_factor(
    db_session, redis_client
) -> None:
    """T12-R10 (the review's M-1, probe P8). A split ex Monday and a 1:1
    bonus ex Tuesday, both linked Wednesday. Held 100 @ ₹1,250 with a plan
    (stop ₹1,000, target ₹1,500) set on Friday; bought 50 @ ₹260 on Monday and
    10 @ ₹130 on Tuesday. Late book: 160 @ (1,25,000 + 13,000 + 1,300) / 160
    = ₹870.6250.

    On time: 100 -> 500, + 50 = 550; the bonus -> 1,100, + 10 = **1,110** @
    1,39,300 / 1,110 = 125.4954... -> **₹125.4955**; the plan 1,000 x 0.2 x
    0.5 = **100**, 1,500 x 0.2 x 0.5 = **150**. The split's application
    scales the plan on Wednesday; the bonus must recognise that write as the
    engine's, not the trader's. The clock ticks between reads, as a real one
    does, so the write is recognised by its claim's time, not by luck."""
    user = await make_portfolio(db_session, "t12b-plan@example.com")
    instrument = await make_instrument(db_session, symbol="T12PLN", isin="INET12PLN001")
    holding = await _book(
        db_session,
        user,
        instrument.id,
        qty="160",
        avg_cost="870.6250",
        window=(
            (_WINDOW, OrderSide.BUY, "50", "260.0000"),
            (_WINDOW + timedelta(days=1), OrderSide.BUY, "10", "130.0000"),
        ),
    )
    plan = await _plan(db_session, holding, written=_FRIDAY)
    await _split(db_session, instrument)
    await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.BONUS,
        subject="Bonus 1:1",
        price_factor=Decimal("0.5"),
        ex_date=_TUESDAY,
    )
    await db_session.commit()
    holding_id, plan_id = holding.id, plan.id
    refusals: list[LateApplicationRefused] = []

    claimed = await apply_due_corporate_actions(
        db_session, _TickingClock(_WEDNESDAY_0845), redis=redis_client, refusals=refusals
    )

    assert [r.reason for r in refusals] == []
    assert await _position(db_session, holding_id) == (
        Decimal("1110.00000000"),
        Decimal("125.4955"),
        Decimal("0.00"),
    )
    stored = (
        await db_session.execute(
            select(ExitPlan.stop_loss, ExitPlan.target).where(ExitPlan.id == plan_id)
        )
    ).one()
    assert tuple(stored) == (Decimal("100.0000"), Decimal("150.0000"))
    assert claimed == 2


@pytest.mark.parametrize(
    ("held_at", "sale", "late_qty", "late_realised", "expected"),
    [
        # 300 @ ₹100 -> 900.00000009 @ 100 x 0.3333333333 = 33.33333333 ->
        # 33.3333; sell 50 @ ₹34: (34 - 33.3333) x 50 = 33.335 -> 33.34. Late:
        # (34 - 100) x 50 = -3,300.00, taken out.
        ("100.0000", "50", "250", "-3300.00", ("850.00000009", "33.3333", "33.34")),
        # 300 @ ₹100.0030 -> @ 100.003 x 0.3333333333 = 33.33433333... -> 33.3343; sell 45 @ ₹34:
        # 0.6657 x 45 = 29.9565 -> 29.96. Late: -66.003 x 45 = -2,970.135 ->
        # -2,970.14. One rounding of the difference would give
        # -2,970.14 + (66.6687 x 45 = 3,000.0915 -> 3,000.09) = 29.95.
        ("100.0030", "45", "255", "-2970.14", ("855.00000009", "33.3343", "29.96")),
    ],
    ids=["the_cost_rounds", "half_paisa_on_both_sides"],
)
async def test_a_late_bonus_trim_restates_the_sale_to_the_paisa_where_rounding_bites(
    db_session, redis_client, held_at, sale, late_qty, late_realised, expected
) -> None:
    """T12-R11 (the review's M-2, probe P3). A trim under `Bonus 2:1` (stored
    0.3333333333), where the on-time cost and both sides of the restatement
    round: 300 held, `sale` sold at ₹34 on the ex-date. The 300 scale to
    900.00000009; the on-time book sells against the 4dp adjusted cost, each
    sale rounded to the paisa as `fills.py` rounds it."""
    user = await make_portfolio(db_session, f"t12b-trim-{sale}@example.com")
    instrument = await make_instrument(db_session, symbol=f"T12T{sale}", isin=f"INET12T{sale}001")
    holding = await _book(
        db_session,
        user,
        instrument.id,
        qty=late_qty,
        avg_cost=held_at,
        realised=late_realised,
        held="300",
        held_at=held_at,
        window=((_WINDOW, OrderSide.SELL, sale, "34.0000"),),
    )
    await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.BONUS,
        subject="Bonus 2:1",
        price_factor=Decimal("0.3333333333"),
    )
    await db_session.commit()

    await apply_due_corporate_actions(db_session, FakeClock(_LATE), redis=redis_client)

    qty, avg_cost, realised = expected
    assert await _position(db_session, holding) == (
        Decimal(qty),
        Decimal(avg_cost),
        Decimal(realised),
    )


async def test_a_consolidation_trim_that_sold_exactly_the_adjusted_holding_is_refused_truly(
    db_session, redis_client
) -> None:
    """T12-R12 (the review's M-2 and N-2, probe P6). A 1:10 consolidation
    (stored 10): 100 @ ₹1,250 held -> 10 on time. On the ex-date the trader
    sold 10 @ ₹1,300 (late book 90 @ ₹1,250, realised (1,300 - 1,250) x 10 =
    ₹500.00). On time that sale closes the position: 10 - 10 = 0, which
    `fills.py` would have closed (cost zeroed, plan spent). Refused, with a
    reason that says so rather than "sold more"."""
    user = await make_portfolio(db_session, "t12b-zero@example.com")
    instrument = await make_instrument(db_session, symbol="T12ZER", isin="INET12ZER001")
    holding = await _book(
        db_session,
        user,
        instrument.id,
        qty="90",
        avg_cost="1250.0000",
        realised="500.00",
        window=((_WINDOW, OrderSide.SELL, "10", "1300.0000"),),
    )
    action = await _split(db_session, instrument, factor="10")
    await db_session.commit()
    holding_id, action_id, user_id = holding.id, action.id, user.id
    refusals: list[LateApplicationRefused] = []

    await apply_due_corporate_actions(
        db_session, FakeClock(_LATE), redis=redis_client, refusals=refusals
    )

    assert [(r.action_id, r.portfolio_id) for r in refusals] == [(action_id, user_id)]
    assert "would have closed the position" in refusals[0].reason
    assert await _position(db_session, holding_id) == (
        Decimal("90.00000000"),
        Decimal("1250.0000"),
        Decimal("500.00"),
    )
    assert await _stamped(db_session, action_id) is None


async def test_a_position_bought_entirely_in_the_window_is_recorded_unchanged_not_refused(
    db_session, redis_client
) -> None:
    """T12-R13 (the review's M-3, probe P2). An earlier split (ex 09-25) was
    applied to this portfolio on Monday, inside this bonus's window, which
    suspends the selection's latecomer fence -- so a position bought entirely
    in the window reaches the applier: 100 bought @ ₹1,250 on Tuesday, 20
    sold @ ₹1,260 (late book 80 @ ₹1,250, realised ₹200.00). It held nothing
    at Monday's ex-date: 80 - (100 - 20) = 0. Nothing to scale and nothing
    to refuse, although the window both bought and sold: recorded, left at
    80 @ ₹1,250, ₹200.00."""
    user = await make_portfolio(db_session, "t12b-whole-window@example.com")
    instrument = await make_instrument(db_session, symbol="T12WW", isin="INET12WW0001")
    holding = await _book(
        db_session,
        user,
        instrument.id,
        qty="80",
        avg_cost="1250.0000",
        realised="200.00",
        bought=_LATE + timedelta(hours=1),
        window=((_LATE + timedelta(hours=2), OrderSide.SELL, "20", "1260.0000"),),
    )
    earlier = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.SPLIT,
        subject="From Rs 10/- Per Share To Rs 5/- Per Share",
        price_factor=Decimal("0.5"),
        ex_date=_EX_DATE - timedelta(days=3),
        applied_at=_WINDOW,
    )
    db_session.add(
        CorporateActionApplication(
            corporate_action_id=earlier.id, portfolio_id=user.id, applied_at=_WINDOW
        )
    )
    action = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.BONUS,
        subject="Bonus 1:1",
        price_factor=Decimal("0.5"),
    )
    await db_session.commit()
    action_id, user_id, holding_id = action.id, user.id, holding.id
    refusals: list[LateApplicationRefused] = []

    await apply_due_corporate_actions(
        db_session, FakeClock(_WEDNESDAY_0845), redis=redis_client, refusals=refusals
    )

    assert refusals == []
    assert await _recorded(db_session, action_id) == [user_id]
    assert await _position(db_session, holding_id) == (
        Decimal("80.00000000"),
        Decimal("1250.0000"),
        Decimal("200.00"),
    )


async def test_a_no_op_action_after_a_refused_split_passes_the_block_and_is_stamped(
    db_session, redis_client
) -> None:
    """T12-R17 (the 12b re-review's M-7(c), probe Q1). An `OTHER` row (an AGM:
    no factor, no dividend) goes ex Tuesday on the refused split's listing. It
    changes no holding, so it has no share base to be wrong in: it is not
    refused, not counted, and is stamped as the no-op it is. Only the split
    waits for a person."""
    user, instrument, _holding = await _refused_split_book(
        db_session, "t12c-other@example.com", "T12OT"
    )
    split = await _split(db_session, instrument)
    other = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.OTHER,
        subject="Annual General Meeting",
        ex_date=_TUESDAY,
    )
    await db_session.commit()
    split_id, other_id, user_id = split.id, other.id, user.id
    refusals: list[LateApplicationRefused] = []

    await apply_due_corporate_actions(
        db_session, FakeClock(_LATE), redis=redis_client, refusals=refusals
    )

    assert [(r.action_id, r.portfolio_id) for r in refusals] == [(split_id, user_id)]
    assert await _stamped(db_session, other_id) == _LATE
    assert await _stamped(db_session, split_id) is None


async def test_a_traders_plan_edit_after_the_engines_write_still_refuses(
    db_session, redis_client
) -> None:
    """T12-R10's other direction (the 12b re-review's M-5, probe Q2). The same
    book as the engine-write test: 160 @ ₹870.6250 (100 held Friday, + 50 @
    ₹260 Monday, + 10 @ ₹130 Tuesday), a plan of 1,000/1,500 set Friday.

    Wednesday 08:45: the split (ex Monday) is applied alone: 100 -> 500, +
    60 = **560** @ 1,39,300 / 560 = **₹248.7500**, plan 200/300, stamped
    with the claim. At 10:00 the trader re-saves the plan as 110/160. On
    Thursday a 1:1 bonus ex Tuesday is ingested; its window holds Tuesday's
    buy, so the plan matters. The last write was the trader's, after
    Tuesday's open, not the engine's: refused, the plan left at 110/160 and
    the holding at 560 @ ₹248.75. Read as "any engine write in the window",
    the bonus would halve the trader's plan."""
    user = await make_portfolio(db_session, "t12c-trader-plan@example.com")
    instrument = await make_instrument(db_session, symbol="T12TP", isin="INET12TP0001")
    holding = await _book(
        db_session,
        user,
        instrument.id,
        qty="160",
        avg_cost="870.6250",
        window=(
            (_WINDOW, OrderSide.BUY, "50", "260.0000"),
            (_WINDOW + timedelta(days=1), OrderSide.BUY, "10", "130.0000"),
        ),
    )
    plan = await _plan(db_session, holding, written=_FRIDAY)
    await _split(db_session, instrument)
    await db_session.commit()
    holding_id, plan_id, user_id = holding.id, plan.id, user.id

    await apply_due_corporate_actions(db_session, FakeClock(_WEDNESDAY_0845), redis=redis_client)
    assert (await _position(db_session, holding_id))[:2] == (
        Decimal("560.00000000"),
        Decimal("248.7500"),
    )
    await db_session.execute(
        update(ExitPlan)
        .where(ExitPlan.id == plan_id)
        .values(
            stop_loss=Decimal("110.0000"),
            target=Decimal("160.0000"),
            updated_at=_WEDNESDAY_0845 + timedelta(hours=1, minutes=15),
        )
    )
    bonus = await _seed_action(
        db_session,
        instrument,
        kind=ActionKind.BONUS,
        subject="Bonus 1:1",
        price_factor=Decimal("0.5"),
        ex_date=_TUESDAY,
    )
    await db_session.commit()
    bonus_id = bonus.id
    refusals: list[LateApplicationRefused] = []

    await apply_due_corporate_actions(
        db_session,
        FakeClock(_WEDNESDAY_0845 + timedelta(days=1)),
        redis=redis_client,
        refusals=refusals,
    )

    assert [(r.action_id, r.portfolio_id) for r in refusals] == [(bonus_id, user_id)]
    assert "exit plan was written" in refusals[0].reason
    stored = (
        await db_session.execute(
            select(ExitPlan.stop_loss, ExitPlan.target).where(ExitPlan.id == plan_id)
        )
    ).one()
    assert tuple(stored) == (Decimal("110.0000"), Decimal("160.0000"))
    assert (await _position(db_session, holding_id))[:2] == (
        Decimal("560.00000000"),
        Decimal("248.7500"),
    )


async def test_a_followers_refusal_blocks_the_successors_later_dividend(
    db_session, redis_client
) -> None:
    """T12-R9 through a succession (the 12b re-review's M-5, probe Q3). The
    holder bought 100 of the old listing on 09-01 and 50 more on 09-16; the
    09-23 switch carried all 150 to the new listing. A 1:5 split on the old
    listing, ex 09-15, is linked only on 09-24: a follower whose old listing
    traded in the window, so it is refused (T12-R5). A ₹12.50 dividend on the
    *new* listing goes ex 09-24, on time. The holding on the new listing lacks
    the split's shares (on time it would hold 100 x 5 + 50 = 550, owed
    ₹6,875.00; unblocked it would be credited 150 x 12.50 = ₹1,875.00). The
    two listings are one chain, so the dividend is refused behind the split:
    nothing credited, nothing recorded."""
    clock = FakeClock(datetime(2026, 9, 24, 3, 15, tzinfo=UTC))  # Thursday 08:45 IST
    holder = await make_portfolio(db_session, "t12c-follower-chain@example.com")
    pred, succ = await _listings(db_session, "C")
    await _switch(db_session, pred, succ)
    await _book(
        db_session,
        holder,
        pred.id,
        qty="150",
        avg_cost="1250.0000",
        bought=datetime(2026, 9, 1, 5, 0, tzinfo=UTC),
        window=((datetime(2026, 9, 16, 5, 0, tzinfo=UTC), OrderSide.BUY, "50", "1250.0000"),),
    )
    await db_session.commit()
    assert await apply_due_successions(db_session, clock, redis=redis_client) == 1
    split = await _seed_action(
        db_session,
        pred,
        kind=ActionKind.SPLIT,
        subject=_SPLIT,
        price_factor=Decimal("0.2"),
        ex_date=date(2026, 9, 15),
    )
    dividend = await _seed_action(
        db_session,
        succ,
        kind=ActionKind.DIVIDEND,
        subject="Dividend - Rs 12.50 Per Share",
        dividend_amount=_TWELVE_FIFTY,
        ex_date=date(2026, 9, 24),
    )
    await db_session.commit()
    split_id, dividend_id, holder_id = split.id, dividend.id, holder.id
    refusals: list[LateApplicationRefused] = []

    await apply_due_corporate_actions(db_session, clock, redis=redis_client, refusals=refusals)

    assert [(r.action_id, r.portfolio_id, r.blocked_by) for r in refusals] == [
        (split_id, holder_id, None),
        (dividend_id, holder_id, split_id),
    ]
    assert await _dividend_credit(db_session, holder_id) is None
    assert await _recorded(db_session, dividend_id) == []
