"""ISIN-successions Task 4: the engine follows a listing to its new ISIN.

S-E's table, one test per row, plus S-F's "a factor applies once" in both
orders, RULING 1's late-linked action, the Task 3b fence obligation, S-G's
model portfolio and the read-only dry run. Every expected figure is a literal
worked by hand in the test's own docstring or comment.

The fixture switch, used throughout: the predecessor's last bar is Tuesday
2026-09-22 (close 1,250.00), the successor's first is Wednesday 2026-09-23
(close 250.00). The window an in-window action falls in is therefore
`(09-22, 09-23]`. Most tests run at 08:45 IST on Thursday 09-24, the morning
after, so an action dated 09-23 is on the late path (`ex_date < today`).
"""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
import respx
from sqlalchemy import func, select, text

from paperbull.config import Settings
from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.corporate_actions.models import CorporateAction
from paperbull.market_data.corporate_actions.parser import ActionKind
from paperbull.market_data.corporate_actions.service import CorporateActionsService
from paperbull.market_data.instruments.models import InstrumentSuccession
from paperbull.market_data.instruments.successions import active_successions
from paperbull.market_data.jobs import JobDeps, sync_corporate_actions
from paperbull.market_data.live.store import TickStore
from paperbull.market_data.nse.http import NseHttp
from paperbull.market_data.nse.urls import corporate_actions_url
from paperbull.platform.clock import IST, FakeClock
from paperbull.trading import exit_plans, ledger
from paperbull.trading.corporate_actions import (
    PlannedMigration,
    apply_due_corporate_actions,
    apply_due_successions,
    dry_run_successions,
    merged_avg_cost,
    migrate_portfolio,
    plan_switch,
    run_due_successions,
    sweep_reach,
)
from paperbull.trading.enums import (
    CancelReason,
    LedgerType,
    OrderSide,
    OrderStatus,
    OrderType,
    PortfolioStatus,
    Validity,
)
from paperbull.trading.errors import OrderRejected
from paperbull.trading.models import (
    CashLedgerEntry,
    ExitPlan,
    Fill,
    Holding,
    InstrumentSuccessionApplication,
    Order,
    PortfolioSnapshot,
    WatchlistEntry,
)
from paperbull.trading.orders import place_order
from paperbull.trading.portfolios import STARTING_CAPITAL
from paperbull.trading.validation import OrderRequest

from .test_corporate_actions import (
    _applications,
    _applied_at,
    _dividend_credit,
    _filled_buy,
    _make_model_portfolio,
    _pending_order,
    _plan_on,
    _seed_action,
)
from .test_ledger import NOW, make_portfolio
from .test_orders import seed_price, sessions
from .test_schema import make_instrument

PRED_LAST = date(2026, 9, 22)  # Tuesday: the predecessor's last bar
EFFECTIVE = date(2026, 9, 23)  # Wednesday: the successor's first bar
MORNING_AFTER = datetime(2026, 9, 24, 3, 15, tzinfo=UTC)  # Thursday 08:45 IST
SWITCH_MORNING = datetime(2026, 9, 23, 3, 15, tzinfo=UTC)  # Wednesday 08:45 IST
LONG_AGO = datetime(2026, 9, 1, 4, 0, tzinfo=UTC)
FIRST_SUCCESSOR_SESSION = datetime(2026, 9, 23, 5, 0, tzinfo=UTC)  # Wed 10:30 IST
EFFECTIVE_AT = FIRST_SUCCESSOR_SESSION
_SPLIT = "From Rs 10/- Per Share To Rs 2/- Per Share"


async def _bar(db_session, instrument, day: date, close: str) -> None:
    db_session.add(
        CandleDaily(
            instrument_id=instrument.id,
            trade_date=day,
            open=Decimal(close),
            high=Decimal(close),
            low=Decimal(close),
            close=Decimal(close),
            prev_close=Decimal(close),
            volume=1_000,
            turnover=Decimal(close) * 1_000,
            source="nse_bhavcopy",
        )
    )
    await db_session.flush()


async def _listings(
    db_session, tag: str = "A", *, last_close: str = "1250.00", first_close: str = "250.00"
):
    """A predecessor and its successor, one symbol, two ISINs, with their edge bars."""
    pred = await make_instrument(db_session, symbol=f"SPLT{tag}", isin=f"INE0{tag}0A01026")
    succ = await make_instrument(db_session, symbol=f"SPLT{tag}", isin=f"INE0{tag}0A01034")
    await _bar(db_session, pred, PRED_LAST, last_close)
    await _bar(db_session, succ, EFFECTIVE, first_close)
    return pred, succ


async def _switch(
    db_session,
    pred,
    succ,
    *,
    factor: str | None = None,
    status: str = "active",
    effective: date = EFFECTIVE,
) -> None:
    db_session.add(
        InstrumentSuccession(
            predecessor_id=pred.id,
            successor_id=succ.id,
            effective_date=effective,
            rule="auto" if factor is None else "manual",
            status=status,
            price_factor=None if factor is None else Decimal(factor),
            evidence="test fixture",
            detected_at=NOW,
        )
    )
    await db_session.flush()


async def _holding(
    db_session,
    portfolio_id: int,
    instrument_id: int,
    *,
    qty: str = "100",
    avg_cost: str = "1250.0000",
    realised: str = "0.00",
    opened_at: datetime = LONG_AGO,
) -> Holding:
    holding = Holding(
        portfolio_id=portfolio_id,
        instrument_id=instrument_id,
        qty=Decimal(qty),
        avg_cost=Decimal(avg_cost),
        realised_pnl=Decimal(realised),
        opened_at=opened_at,
        updated_at=opened_at,
    )
    db_session.add(holding)
    await db_session.flush()
    return holding


async def _row(db_session, holding_id: int):
    """The holding as Postgres holds it, never the ORM object."""
    return (
        await db_session.execute(
            select(
                Holding.instrument_id,
                Holding.qty,
                Holding.avg_cost,
                Holding.realised_pnl,
                Holding.opened_at,
            ).where(Holding.id == holding_id)
        )
    ).one()


async def _plan_row(db_session, plan_id: int):
    return (
        await db_session.execute(
            select(
                ExitPlan.holding_id, ExitPlan.stop_loss, ExitPlan.target, ExitPlan.exit_date
            ).where(ExitPlan.id == plan_id)
        )
    ).one_or_none()


async def _detail(db_session, pred, portfolio_id: int) -> dict[str, object] | None:
    return await db_session.scalar(
        select(InstrumentSuccessionApplication.detail).where(
            InstrumentSuccessionApplication.predecessor_id == pred.id,
            InstrumentSuccessionApplication.portfolio_id == portfolio_id,
        )
    )


# --- S-E row 1: an open holding with no successor row moves in place --------


async def test_an_open_holding_moves_in_place_keeping_its_id_plan_and_history(
    db_session, redis_client
) -> None:
    """A reviewed 0.2 switch (₹10 to ₹2), nothing on the successor yet.

    100 @ 1,250.0000 becomes 100 / 0.2 = 500 @ 1,250 x 0.2 = 250.0000, on the
    **same row**: id, `opened_at` and `realised_pnl` (321.50) survive. The plan
    moves with it: stop 1,101.10 x 0.2 = 220.22, aligned *down* to the
    five-paise tick, 220.20; target 1,499.90 x 0.2 = 299.98, aligned *up*,
    300.00. The value is unchanged to the paisa: 100 x 1,250.00 (the
    predecessor's last close) = 500 x 250.00 (the successor's first) =
    125,000.00.
    """
    clock = FakeClock(MORNING_AFTER)
    portfolio = await make_portfolio(db_session, "inplace@example.com")
    pred, succ = await _listings(db_session)
    await _switch(db_session, pred, succ, factor="0.2")
    holding = await _holding(db_session, portfolio.id, pred.id, realised="321.50")
    plan = await _plan_on(
        db_session,
        holding,
        stop_loss=Decimal("1101.10"),
        target=Decimal("1499.90"),
        exit_date=date(2026, 12, 31),
    )
    await db_session.commit()
    await redis_client.sadd(exit_plans.WATCH_KEY, pred.id)

    claimed = await apply_due_successions(db_session, clock, redis=redis_client)

    instrument_id, qty, avg_cost, realised, opened_at = await _row(db_session, holding.id)
    assert (instrument_id, qty, avg_cost) == (
        succ.id,
        Decimal("500.00000000"),
        Decimal("250.0000"),
    )
    assert (realised, opened_at) == (Decimal("321.50"), LONG_AGO)
    assert await _plan_row(db_session, plan.id) == (
        holding.id,
        Decimal("220.2000"),
        Decimal("300.0000"),
        date(2026, 12, 31),
    )
    assert qty * Decimal("250.00") == Decimal("100") * Decimal("1250.00") == Decimal("125000")
    assert claimed == 1
    assert (
        await db_session.scalar(
            select(func.count()).select_from(Holding).where(Holding.instrument_id == pred.id)
        )
        == 0
    )
    detail = await _detail(db_session, pred, portfolio.id)
    assert detail is not None
    assert (detail["mode"], detail["factor_source"], detail["factors"]) == (
        "moved",
        "reviewed",
        ["0.2000000000"],
    )
    # The moved plan is watched on its new listing, and the dead one is not.
    assert await exit_plans.watched_instruments(redis_client) == {succ.id}


# --- S-E row 2: the portfolio also holds the successor, so the rows merge --


async def test_a_holding_merges_into_the_successor_row_weighting_its_cost(
    db_session, redis_client
) -> None:
    """Predecessor 100 @ 1,250.0000 (realised 100.00, opened 09-01, plan A);
    successor 50 @ 260.0000 (realised 20.00, opened 09-23, plan B); factor 0.2.

    Carried: 500 @ 250.0000. Merged: 550 shares at
    (50 x 260 + 500 x 250) / 550 = 138,000 / 550 = 250.909090... -> 250.9091.
    Realised P&L 120.00 on the successor row and 0.00 on the predecessor's
    (a snapshot sums every row, so leaving it would count 100.00 twice);
    `opened_at` the earlier, 09-01. Plan B wins and is untouched; plan A is
    deleted and its figures kept in the application's detail.
    """
    clock = FakeClock(MORNING_AFTER)
    portfolio = await make_portfolio(db_session, "merge@example.com")
    pred, succ = await _listings(db_session)
    await _switch(db_session, pred, succ, factor="0.2")
    old = await _holding(db_session, portfolio.id, pred.id, realised="100.00")
    new = await _holding(
        db_session,
        portfolio.id,
        succ.id,
        qty="50",
        avg_cost="260.0000",
        realised="20.00",
        opened_at=FIRST_SUCCESSOR_SESSION,
    )
    plan_a = await _plan_on(
        db_session, old, stop_loss=Decimal("1101.10"), target=Decimal("1499.90")
    )
    plan_b = await _plan_on(db_session, new, stop_loss=Decimal("240.00"), target=Decimal("300.00"))
    await db_session.commit()

    claimed = await apply_due_successions(db_session, clock, redis=redis_client)

    assert await _row(db_session, new.id) == (
        succ.id,
        Decimal("550.00000000"),
        Decimal("250.9091"),
        Decimal("120.00"),
        LONG_AGO,
    )
    assert await _row(db_session, old.id) == (
        pred.id,
        Decimal("0E-8"),
        Decimal("0.0000"),
        Decimal("0.00"),
        LONG_AGO,
    )
    assert await _plan_row(db_session, plan_b.id) == (
        new.id,
        Decimal("240.0000"),
        Decimal("300.0000"),
        None,
    )
    assert await _plan_row(db_session, plan_a.id) is None
    assert claimed == 1
    detail = await _detail(db_session, pred, portfolio.id)
    assert detail is not None
    assert detail["mode"] == "merged"
    assert detail["holding_id"] == new.id
    assert detail["deleted_plan"] == {
        "stop_loss": "1101.1000",
        "target": "1499.9000",
        "exit_date": None,
    }


async def test_a_merge_rounds_the_weighted_cost_half_up_at_an_exact_tie(
    db_session, redis_client
) -> None:
    """A continuous switch (no factor): 1 @ 100.0000 merged into 1 @ 100.0001.

    (100.0001 + 100.0000) / 2 = 100.00005: the fifth decimal is a 5 and the
    fourth (0) is even, so `ROUND_HALF_UP` gives 100.0001 where Python's
    default `ROUND_HALF_EVEN` gives 100.0000.
    """
    clock = FakeClock(MORNING_AFTER)
    portfolio = await make_portfolio(db_session, "tie@example.com")
    pred, succ = await _listings(db_session)
    await _switch(db_session, pred, succ)
    await _holding(db_session, portfolio.id, pred.id, qty="1", avg_cost="100.0000")
    new = await _holding(db_session, portfolio.id, succ.id, qty="1", avg_cost="100.0001")
    await db_session.commit()

    await apply_due_successions(db_session, clock, redis=redis_client)

    _, qty, avg_cost, _, _ = await _row(db_session, new.id)
    assert (qty, avg_cost) == (Decimal("2.00000000"), Decimal("100.0001"))
    assert merged_avg_cost(
        successor_qty=Decimal("1"),
        successor_avg=Decimal("100.0001"),
        carried_qty=Decimal("1"),
        carried_avg=Decimal("100.0000"),
    ) == Decimal("100.0001")


async def test_a_closed_successor_row_takes_the_predecessors_plan(db_session, redis_client) -> None:
    """The successor row exists but is closed (qty 0, realised -50.00) and has
    no plan, so it cannot be the "winning" plan: the predecessor's plan is
    re-pointed to it. A continuous switch, so nothing is rescaled: 100 @
    1,250.0000, realised -50.00 + 10.00 = -40.00, stop and target unchanged.
    """
    clock = FakeClock(MORNING_AFTER)
    portfolio = await make_portfolio(db_session, "closed-succ@example.com")
    pred, succ = await _listings(db_session)
    await _switch(db_session, pred, succ)
    old = await _holding(db_session, portfolio.id, pred.id, realised="10.00")
    new = await _holding(
        db_session,
        portfolio.id,
        succ.id,
        qty="0",
        avg_cost="0.0000",
        realised="-50.00",
        opened_at=FIRST_SUCCESSOR_SESSION,
    )
    plan = await _plan_on(db_session, old, stop_loss=Decimal("1100.00"), target=Decimal("1500.00"))
    await db_session.commit()

    await apply_due_successions(db_session, clock, redis=redis_client)

    assert await _row(db_session, new.id) == (
        succ.id,
        Decimal("100.00000000"),
        Decimal("1250.0000"),
        Decimal("-40.00"),
        LONG_AGO,
    )
    assert await _plan_row(db_session, plan.id) == (
        new.id,
        Decimal("1100.0000"),
        Decimal("1500.0000"),
        None,
    )


# --- S-E rows 3 and 5: a closed holding and every history table stay put ----


async def test_a_closed_holding_and_the_history_are_untouched(db_session, redis_client) -> None:
    """`closed` bought and sold the predecessor: its row is at qty 0 with
    realised 77.00, and it has orders, fills, ledger rows and a snapshot. None
    of that moves, and it gets no application row. `open` is there to prove
    the run did happen (one pair claimed).
    """
    clock = FakeClock(MORNING_AFTER)
    closed = await make_portfolio(db_session, "history@example.com")
    open_ = await make_portfolio(db_session, "history-open@example.com")
    pred, succ = await _listings(db_session)
    await _switch(db_session, pred, succ, factor="0.2")
    closed_row = await _holding(
        db_session, closed.id, pred.id, qty="0", avg_cost="0.0000", realised="77.00"
    )
    await _filled_buy(db_session, portfolio_id=closed.id, instrument_id=pred.id, at=LONG_AGO)
    db_session.add(
        PortfolioSnapshot(
            portfolio_id=closed.id,
            snapshot_date=date(2026, 9, 2),
            total_value=Decimal("1000077.0000"),
            cash=Decimal("1000077.0000"),
            invested=Decimal("0.0000"),
            realised_pnl=Decimal("77.0000"),
            unrealised_pnl=Decimal("0.0000"),
        )
    )
    await _holding(db_session, open_.id, pred.id)
    await db_session.commit()

    async def counts() -> tuple[int, ...]:
        return tuple(
            [
                await db_session.scalar(select(func.count()).select_from(table))
                for table in (Order, Fill, CashLedgerEntry, PortfolioSnapshot)
            ]
        )

    before = await counts()

    claimed = await apply_due_successions(db_session, clock, redis=redis_client)

    assert await _row(db_session, closed_row.id) == (
        pred.id,
        Decimal("0E-8"),
        Decimal("0.0000"),
        Decimal("77.00"),
        LONG_AGO,
    )
    assert await _detail(db_session, pred, closed.id) is None
    assert await counts() == before
    assert set(
        await db_session.scalars(select(Order.instrument_id).where(Order.portfolio_id == closed.id))
    ) == {pred.id}
    assert claimed == 1


# --- S-E row 4: pending orders are cancelled, not migrated (T4-R2) ----------


async def test_every_pending_order_on_the_predecessor_is_cancelled(
    db_session, redis_client
) -> None:
    """`holder` has a pending limit buy and a pending market buy on the
    predecessor (₹100,500.00 reserved each) and a pending limit buy on the
    successor; `order_only` has one pending limit buy on the predecessor and no
    holding. Both predecessor orders of each are cancelled with
    `cancel_reason = 'corporate_action'` and their cash released; the
    successor's order stays pending and reserved. The market order is
    cancelled too: on a listing that never prints again it would hold its
    reservation until expiry.
    """
    clock = FakeClock(MORNING_AFTER)
    holder = await make_portfolio(db_session, "orders@example.com")
    order_only = await make_portfolio(db_session, "orders-only@example.com")
    pred, succ = await _listings(db_session)
    await _switch(db_session, pred, succ, factor="0.2")
    await _holding(db_session, holder.id, pred.id)
    limit = await _pending_order(
        db_session, clock, portfolio_id=holder.id, instrument_id=pred.id, order_type=OrderType.LIMIT
    )
    market = await _pending_order(
        db_session,
        clock,
        portfolio_id=holder.id,
        instrument_id=pred.id,
        order_type=OrderType.MARKET,
    )
    keep = await _pending_order(
        db_session, clock, portfolio_id=holder.id, instrument_id=succ.id, order_type=OrderType.LIMIT
    )
    lone = await _pending_order(
        db_session,
        clock,
        portfolio_id=order_only.id,
        instrument_id=pred.id,
        order_type=OrderType.LIMIT,
    )
    await db_session.commit()

    claimed = await apply_due_successions(db_session, clock, redis=redis_client)

    rows = {
        order_id: (status, reason, reserved)
        for order_id, status, reason, reserved in (
            await db_session.execute(
                select(Order.id, Order.status, Order.cancel_reason, Order.reserved_amount)
            )
        ).tuples()
    }
    cancelled = (OrderStatus.CANCELLED, CancelReason.CORPORATE_ACTION, None)
    assert rows == {
        limit.id: cancelled,
        market.id: cancelled,
        lone.id: cancelled,
        keep.id: (OrderStatus.PENDING, None, Decimal("100500.00")),
    }
    assert await ledger.balance(db_session, holder.id) == STARTING_CAPITAL - Decimal("100500.00")
    assert await ledger.balance(db_session, order_only.id) == STARTING_CAPITAL
    assert claimed == 2
    detail = await _detail(db_session, pred, order_only.id)
    assert detail is not None and detail["mode"] == "orders_only"


# --- S-E row 6: watchlist entries move -------------------------------------


async def test_watchlist_entries_move_and_an_existing_successor_entry_is_kept_once(
    db_session, redis_client
) -> None:
    """`one` watches the predecessor; `both` watches both listings, the
    successor since 09-02. Afterwards each watches the successor once, `both`
    keeps its original `added_at`, and nobody watches the predecessor. Nothing
    is held, so no pair is claimed: the watchlist is per user, not per
    portfolio.
    """
    clock = FakeClock(MORNING_AFTER)
    one = await make_portfolio(db_session, "watch-one@example.com")
    both = await make_portfolio(db_session, "watch-both@example.com")
    pred, succ = await _listings(db_session)
    await _switch(db_session, pred, succ)
    earlier = datetime(2026, 9, 2, 4, 0, tzinfo=UTC)
    for user_id, instrument_id, added in (
        (one.user_id, pred.id, LONG_AGO),
        (both.user_id, pred.id, LONG_AGO),
        (both.user_id, succ.id, earlier),
    ):
        db_session.add(WatchlistEntry(user_id=user_id, instrument_id=instrument_id, added_at=added))
    await db_session.commit()

    claimed = await apply_due_successions(db_session, clock, redis=redis_client)

    rows = set(
        (
            await db_session.execute(
                select(
                    WatchlistEntry.user_id, WatchlistEntry.instrument_id, WatchlistEntry.added_at
                )
            )
        ).tuples()
    )
    assert rows == {
        (one.user_id, succ.id, MORNING_AFTER),
        (both.user_id, succ.id, earlier),
    }
    assert claimed == 0


# --- S-E row 7: archived portfolios migrate too, and nothing is credited ----


async def test_an_archived_portfolios_holding_migrates_and_writes_no_ledger_row(
    db_session, redis_client
) -> None:
    clock = FakeClock(MORNING_AFTER)
    portfolio = await make_portfolio(db_session, "archived-succ@example.com")
    pred, succ = await _listings(db_session)
    await _switch(db_session, pred, succ, factor="0.2")
    holding = await _holding(db_session, portfolio.id, pred.id)
    portfolio.status = PortfolioStatus.ARCHIVED
    await db_session.commit()
    ledger_rows = await db_session.scalar(
        select(func.count())
        .select_from(CashLedgerEntry)
        .where(CashLedgerEntry.portfolio_id == portfolio.id)
    )

    claimed = await apply_due_successions(db_session, clock, redis=redis_client)

    instrument_id, qty, avg_cost, _, _ = await _row(db_session, holding.id)
    assert (instrument_id, qty, avg_cost) == (succ.id, Decimal("500.00000000"), Decimal("250.0000"))
    assert claimed == 1
    assert (
        await db_session.scalar(
            select(func.count())
            .select_from(CashLedgerEntry)
            .where(CashLedgerEntry.portfolio_id == portfolio.id)
        )
        == ledger_rows
    )


# --- S-G: a model portfolio is an ordinary book ----------------------------


async def test_a_model_portfolios_holding_migrates(db_session, redis_client) -> None:
    clock = FakeClock(MORNING_AFTER)
    model = await _make_model_portfolio(db_session)
    pred, succ = await _listings(db_session)
    await _switch(db_session, pred, succ, factor="0.2")
    holding = await _holding(db_session, model.id, pred.id)
    await db_session.commit()

    claimed = await apply_due_successions(db_session, clock, redis=redis_client)

    instrument_id, qty, avg_cost, _, _ = await _row(db_session, holding.id)
    assert (instrument_id, qty, avg_cost) == (succ.id, Decimal("500.00000000"), Decimal("250.0000"))
    assert claimed == 1


# --- once only ---------------------------------------------------------------


async def test_a_migration_is_recorded_once_even_across_the_commit_a_cancellation_forces(
    db_session, redis_client
) -> None:
    """The first call cancels a pending order, so `cancel_order` commits in the
    middle of it. A second call on the same pair finds the record, reports
    `already_applied`, and moves nothing; a full re-run claims nothing. One
    row in `instrument_succession_applications`, and the holding is scaled
    once: 500, not 2,500.
    """
    clock = FakeClock(MORNING_AFTER)
    portfolio = await make_portfolio(db_session, "once@example.com")
    pred, succ = await _listings(db_session)
    await _switch(db_session, pred, succ, factor="0.2")
    holding = await _holding(db_session, portfolio.id, pred.id)
    await _pending_order(
        db_session, clock, portfolio_id=portfolio.id, instrument_id=pred.id, order_type="limit"
    )
    await db_session.commit()
    [switch] = await active_successions(db_session)
    plan = await plan_switch(db_session, switch, today=date(2026, 9, 24))

    first = await migrate_portfolio(
        db_session, clock, plan=plan, portfolio_id=portfolio.id, redis=redis_client
    )
    await db_session.commit()
    second = await migrate_portfolio(
        db_session, clock, plan=plan, portfolio_id=portfolio.id, redis=redis_client
    )
    await db_session.commit()
    rerun = await apply_due_successions(db_session, clock, redis=redis_client)

    assert (first.already_applied, first.mode, len(first.cancelled_order_ids)) == (
        False,
        "moved",
        1,
    )
    assert (second.already_applied, second.mode) == (True, None)
    assert rerun == 0
    _, qty, _, _, _ = await _row(db_session, holding.id)
    assert qty == Decimal("500.00000000")
    assert (
        await db_session.scalar(select(func.count()).select_from(InstrumentSuccessionApplication))
        == 1
    )


# --- S-B: a `needs_factor` succession is not followed ----------------------


async def test_a_needs_factor_succession_is_not_applied(db_session, redis_client) -> None:
    clock = FakeClock(MORNING_AFTER)
    portfolio = await make_portfolio(db_session, "needs-factor@example.com")
    pred, succ = await _listings(db_session)
    await _switch(db_session, pred, succ, status="needs_factor")
    holding = await _holding(db_session, portfolio.id, pred.id)
    order = await _pending_order(
        db_session, clock, portfolio_id=portfolio.id, instrument_id=pred.id, order_type="limit"
    )
    await db_session.commit()

    claimed = await apply_due_successions(db_session, clock, redis=redis_client)

    instrument_id, qty, _, _, _ = await _row(db_session, holding.id)
    assert (instrument_id, qty) == (pred.id, Decimal("100.00000000"))
    assert await db_session.scalar(select(Order.status).where(Order.id == order.id)) == "pending"
    assert claimed == 0


# --- S-F: a factor applies once, in both orders ----------------------------


async def test_a_switch_covered_by_a_predecessor_action_is_scaled_once(
    db_session, redis_client
) -> None:
    """The 1:5 split is linked to the predecessor with the switch's ex-date,
    and the succession still carries a reviewed 0.2 that `store` has not yet
    cleared (RULING 1's window). The migration first **waits** for the sweep,
    because the split is owed to the holding while it is on the predecessor;
    the sweep scales it to 500 @ 250; the migration then moves it **without**
    the reviewed factor. One scaling: 500, not 2,500 and not 100.
    """
    clock = FakeClock(MORNING_AFTER)
    portfolio = await make_portfolio(db_session, "covered-pred@example.com")
    pred, succ = await _listings(db_session)
    await _switch(db_session, pred, succ, factor="0.2")
    holding = await _holding(db_session, portfolio.id, pred.id)
    await _seed_action(
        db_session,
        pred,
        kind=ActionKind.SPLIT,
        subject=_SPLIT,
        price_factor=Decimal("0.2"),
        ex_date=EFFECTIVE,
    )
    await db_session.commit()

    waited = await apply_due_successions(db_session, clock, redis=redis_client)
    assert waited == 0
    assert (await _row(db_session, holding.id))[:2] == (pred.id, Decimal("100.00000000"))

    await apply_due_corporate_actions(db_session, clock, redis=redis_client)
    claimed = await apply_due_successions(db_session, clock, redis=redis_client)

    instrument_id, qty, avg_cost, _, _ = await _row(db_session, holding.id)
    assert (instrument_id, qty, avg_cost) == (succ.id, Decimal("500.00000000"), Decimal("250.0000"))
    assert claimed == 1
    detail = await _detail(db_session, pred, portfolio.id)
    assert detail is not None
    assert (detail["factor_source"], detail["factors"]) == ("predecessor_actions", [])


async def test_a_reviewed_switch_is_not_rescaled_by_an_action_linked_after_the_migration(
    db_session, redis_client
) -> None:
    """RULING 1, the engine half. The migration applies the reviewed 0.2
    (500 @ 250). The day after, the record it stood in for is ingested and
    linked -- one copy to the successor and one to the predecessor, both
    dated the switch. The sweep stamps both and scales nothing: the holding
    has left the predecessor, and the successor's copy falls in the switch
    window a migration already accounted for. 2,500 would be the double.
    """
    clock = FakeClock(MORNING_AFTER)
    portfolio = await make_portfolio(db_session, "late-link@example.com")
    pred, succ = await _listings(db_session)
    await _switch(db_session, pred, succ, factor="0.2")
    holding = await _holding(db_session, portfolio.id, pred.id)
    await db_session.commit()
    assert await apply_due_successions(db_session, clock, redis=redis_client) == 1

    on_successor = await _seed_action(
        db_session,
        succ,
        kind=ActionKind.SPLIT,
        subject=_SPLIT,
        price_factor=Decimal("0.2"),
        ex_date=EFFECTIVE,
    )
    on_predecessor = await _seed_action(
        db_session,
        pred,
        kind=ActionKind.SPLIT,
        subject=_SPLIT,
        price_factor=Decimal("0.2"),
        ex_date=EFFECTIVE,
    )
    await db_session.commit()
    reach = await sweep_reach(
        db_session,
        instrument_id=succ.id,
        ex_date=EFFECTIVE,
        price_factor=Decimal("0.2"),
        today=date(2026, 9, 24),
    )

    claimed = await apply_due_corporate_actions(db_session, clock, redis=redis_client)

    _, qty, avg_cost, _, _ = await _row(db_session, holding.id)
    assert (qty, avg_cost) == (Decimal("500.00000000"), Decimal("250.0000"))
    assert (reach.visited, reach.migrated) == ((), (portfolio.id,))
    assert claimed == 0
    assert await _applications(db_session, on_successor) == []
    assert await _applied_at(db_session, on_successor) == MORNING_AFTER
    assert await _applied_at(db_session, on_predecessor) == MORNING_AFTER


async def test_a_switch_covered_by_a_successor_action_is_scaled_by_the_migration(
    db_session, redis_client
) -> None:
    """The split is filed under the **new** ISIN, so it is linked to the
    successor, where the sweep would never meet a holder still on the
    predecessor. With `successions_live` the sweep holds it back while the
    holder has not migrated; the migration applies its 0.2 (500 @ 250); the
    second sweep stamps it and skips the migrated holder. `native` bought 100
    of the successor during its first session, after the ex-date boundary, so
    it is not entitled to the split either and stays at 100.
    """
    clock = FakeClock(MORNING_AFTER)
    holder = await make_portfolio(db_session, "covered-succ@example.com")
    native = await make_portfolio(db_session, "native@example.com")
    pred, succ = await _listings(db_session)
    await _switch(db_session, pred, succ)
    holding = await _holding(db_session, holder.id, pred.id)
    native_row = await _holding(
        db_session, native.id, succ.id, avg_cost="250.0000", opened_at=FIRST_SUCCESSOR_SESSION
    )
    await _filled_buy(
        db_session,
        portfolio_id=native.id,
        instrument_id=succ.id,
        at=FIRST_SUCCESSOR_SESSION,
        price=Decimal("250.0000"),
    )
    action = await _seed_action(
        db_session,
        succ,
        kind=ActionKind.SPLIT,
        subject=_SPLIT,
        price_factor=Decimal("0.2"),
        ex_date=EFFECTIVE,
    )
    await db_session.commit()

    first_sweep = await apply_due_corporate_actions(
        db_session, clock, redis=redis_client, successions_live=True
    )
    assert first_sweep == 0
    assert await _applied_at(db_session, action) is None
    migrated = await apply_due_successions(db_session, clock, redis=redis_client)
    second_sweep = await apply_due_corporate_actions(
        db_session, clock, redis=redis_client, successions_live=True
    )

    _, qty, avg_cost, _, _ = await _row(db_session, holding.id)
    assert (qty, avg_cost) == (Decimal("500.00000000"), Decimal("250.0000"))
    assert (await _row(db_session, native_row.id))[1] == Decimal("100.00000000")
    assert (migrated, second_sweep) == (1, 0)
    assert await _applied_at(db_session, action) == MORNING_AFTER
    detail = await _detail(db_session, pred, holder.id)
    assert detail is not None
    assert (detail["factor_source"], detail["factors"], detail["action_ids"]) == (
        "successor_actions",
        ["0.2000000000"],
        [action.id],
    )


async def test_a_successor_dividend_waits_for_the_migration_and_reaches_the_migrated_holder(
    db_session, redis_client
) -> None:
    """A ₹12.50 dividend on the successor, ex 09-24 (today). Swept before the
    migration it would reach nobody and be stamped, so the holder still on the
    predecessor -- the same company's shareholder -- would never be paid.
    With `successions_live` it waits; after the migration it pays
    100 x 12.50 = 1,250.00.
    """
    clock = FakeClock(MORNING_AFTER)
    portfolio = await make_portfolio(db_session, "succ-div@example.com")
    pred, succ = await _listings(db_session)
    await _switch(db_session, pred, succ)
    await _holding(db_session, portfolio.id, pred.id)
    action = await _seed_action(
        db_session,
        succ,
        kind=ActionKind.DIVIDEND,
        subject="Dividend - Rs 12.50 Per Share",
        dividend_amount=Decimal("12.5000"),
        ex_date=date(2026, 9, 24),
    )
    await db_session.commit()

    await apply_due_corporate_actions(db_session, clock, redis=redis_client, successions_live=True)
    assert await _applied_at(db_session, action) is None
    await apply_due_successions(db_session, clock, redis=redis_client)
    await apply_due_corporate_actions(db_session, clock, redis=redis_client, successions_live=True)

    assert await _dividend_credit(db_session, portfolio.id) == Decimal("1250.00")
    assert await _applied_at(db_session, action) == MORNING_AFTER


# --- Task 3b: a migrated holding is still dated by its fills ---------------


async def test_a_migrated_holding_stays_fenced_against_an_action_before_its_purchase(
    db_session, redis_client
) -> None:
    """Both portfolios hold 100 of the predecessor and migrate across a
    reviewed 0.2 (500 @ 250 each). Then a historical 1:1 bonus, ex 09-01,
    is linked late to the successor. `early` bought on 08-25, before it, and
    is owed it: 1,000 @ 125. `late` bought on 09-10, after it: its fills are
    on the predecessor, 100 shares, which are 100 / 0.2 = 500 of the
    successor -- everything it holds -- so it is a latecomer and stays at 500.
    Read against the successor's own fills alone, `late` would have none and
    would be scaled.
    """
    clock = FakeClock(MORNING_AFTER)
    early = await make_portfolio(db_session, "fence-early@example.com")
    late = await make_portfolio(db_session, "fence-late@example.com")
    pred, succ = await _listings(db_session)
    await _switch(db_session, pred, succ, factor="0.2")
    early_row = await _holding(db_session, early.id, pred.id)
    late_row = await _holding(db_session, late.id, pred.id)
    await _filled_buy(
        db_session,
        portfolio_id=early.id,
        instrument_id=pred.id,
        at=datetime(2026, 8, 25, 5, 0, tzinfo=UTC),
    )
    await _filled_buy(
        db_session,
        portfolio_id=late.id,
        instrument_id=pred.id,
        at=datetime(2026, 9, 10, 5, 0, tzinfo=UTC),
    )
    await db_session.commit()
    assert await apply_due_successions(db_session, clock, redis=redis_client) == 2
    await _seed_action(
        db_session,
        succ,
        kind=ActionKind.BONUS,
        subject="Bonus 1:1",
        price_factor=Decimal("0.5"),
        ex_date=date(2026, 9, 1),
    )
    await db_session.commit()

    claimed = await apply_due_corporate_actions(db_session, clock, redis=redis_client)

    assert (await _row(db_session, late_row.id))[1:3] == (
        Decimal("500.00000000"),
        Decimal("250.0000"),
    )
    assert (await _row(db_session, early_row.id))[1:3] == (
        Decimal("1000.00000000"),
        Decimal("125.0000"),
    )
    assert claimed == 1


# --- the refusal ------------------------------------------------------------


async def test_an_order_on_a_superseded_listing_is_refused_from_its_effective_date(
    db_session, redis_client
) -> None:
    """Effective 09-28 (the order's own day): refused, buy and sell alike.
    Effective 09-29, one calendar day later: accepted, because `successor_of`
    is fenced at the order's date."""
    clock = FakeClock(datetime(2026, 9, 28, 5, 0, tzinfo=UTC))  # Monday 10:30 IST
    portfolio = await make_portfolio(db_session, "refuse@example.com")
    store = TickStore(redis_client, clock)
    pred = await make_instrument(db_session, symbol="OLDLIST", isin="INE0R0A01026")
    succ = await make_instrument(db_session, symbol="OLDLIST", isin="INE0R0A01034")
    later = await make_instrument(db_session, symbol="NEXTLIST", isin="INE0S0A01026")
    later_succ = await make_instrument(db_session, symbol="NEXTLIST", isin="INE0S0A01034")
    for instrument in (pred, later):
        await seed_price(db_session, store, instrument)
    await _holding(db_session, portfolio.id, pred.id)
    await _switch(db_session, pred, succ, effective=date(2026, 9, 28))
    await _switch(db_session, later, later_succ, effective=date(2026, 9, 29))
    await db_session.commit()

    def request(instrument, side: str) -> OrderRequest:
        return OrderRequest(
            instrument_id=instrument.id,
            side=side,
            type=OrderType.MARKET,
            qty=Decimal("1"),
            limit_price=None,
            validity=Validity.DAY,
        )

    for side in (OrderSide.BUY, OrderSide.SELL):
        with pytest.raises(OrderRejected) as refused:
            await place_order(
                db_session,
                clock,
                store,
                portfolio=portfolio,
                request=request(pred, side),
                sessions=sessions(),
            )
        assert str(refused.value) == (
            "OLDLIST now trades under ISIN INE0R0A01034; trade the current listing."
        )

    placed = await place_order(
        db_session,
        clock,
        store,
        portfolio=portfolio,
        request=request(later, OrderSide.BUY),
        sessions=sessions(),
    )
    assert placed.order.status == OrderStatus.FILLED


# --- the dry run --------------------------------------------------------------


async def test_the_dry_run_reports_each_portfolio_and_writes_nothing(
    db_session, redis_client
) -> None:
    """Three portfolios against one reviewed 0.2 switch, read inside
    `SET TRANSACTION READ ONLY`: a move (100 @ 1,250 -> 500 @ 250), a merge
    into 50 @ 260 (550 @ 250.9091), and one with only a pending order.
    """
    movers = await make_portfolio(db_session, "dry-move@example.com")
    mergers = await make_portfolio(db_session, "dry-merge@example.com")
    orders = await make_portfolio(db_session, "dry-orders@example.com")
    pred, succ = await _listings(db_session)
    await _switch(db_session, pred, succ, factor="0.2")
    await _holding(db_session, movers.id, pred.id)
    await _holding(db_session, mergers.id, pred.id)
    await _holding(db_session, mergers.id, succ.id, qty="50", avg_cost="260.0000")
    order = await _pending_order(
        db_session,
        FakeClock(MORNING_AFTER),
        portfolio_id=orders.id,
        instrument_id=pred.id,
        order_type="limit",
    )
    await db_session.commit()
    # Plain ints, read before the rollback below expires every ORM object.
    ids = {
        "pred": pred.id,
        "succ": succ.id,
        "movers": movers.id,
        "mergers": mergers.id,
        "orders": orders.id,
        "order": order.id,
    }

    await db_session.execute(text("SET TRANSACTION READ ONLY"))
    planned = await dry_run_successions(db_session, today=date(2026, 9, 24))
    await db_session.rollback()

    factors = (Decimal("0.2000000000"),)
    common = dict(
        predecessor_id=ids["pred"],
        successor_id=ids["succ"],
        factor_source="reviewed",
        factors=factors,
        already_applied=False,
        blocked=None,
    )
    assert planned == [
        PlannedMigration(
            portfolio_id=ids["movers"],
            mode="moved",
            qty_before=Decimal("100.00000000"),
            avg_cost_before=Decimal("1250.0000"),
            qty_after=Decimal("500.00000000"),
            avg_cost_after=Decimal("250.0000"),
            pending_order_ids=(),
            **common,
        ),
        PlannedMigration(
            portfolio_id=ids["mergers"],
            mode="merged",
            qty_before=Decimal("100.00000000"),
            avg_cost_before=Decimal("1250.0000"),
            qty_after=Decimal("550.00000000"),
            avg_cost_after=Decimal("250.9091"),
            pending_order_ids=(),
            **common,
        ),
        PlannedMigration(
            portfolio_id=ids["orders"],
            mode="orders_only",
            qty_before=None,
            avg_cost_before=None,
            qty_after=None,
            avg_cost_after=None,
            pending_order_ids=(ids["order"],),
            **common,
        ),
    ]
    assert (
        await db_session.scalar(select(func.count()).select_from(InstrumentSuccessionApplication))
        == 0
    )


# --- fix round I-1: an old-listing action linked after the migration ---------


async def test_a_predecessor_dividend_linked_after_the_migration_reaches_the_migrated_holder(
    db_session, redis_client
) -> None:
    """The reviewer's first probe. `holder` bought 100 of the old listing on
    09-01 and held it through a ₹7 dividend, ex 09-15; the switch on 09-23
    moved the holding (continuous, so 100 shares). The dividend is linked to
    the old listing only on 09-24, after the migration. It is credited on the
    100 shares carried off: 100 x 7 = ₹700.00, and the action is stamped.
    `newcomer` bought its 100 on 09-16, after the ex-date: a follower, but a
    latecomer, so nothing. Before the fix the sweep found no holder of the old
    listing, credited nobody and stamped the action, permanently.
    """
    clock = FakeClock(MORNING_AFTER)
    holder = await make_portfolio(db_session, "follow-div@example.com")
    newcomer = await make_portfolio(db_session, "follow-div-late@example.com")
    pred, succ = await _listings(db_session)
    await _switch(db_session, pred, succ)
    for portfolio, bought in (
        (holder, datetime(2026, 9, 1, 5, 0, tzinfo=UTC)),
        (newcomer, datetime(2026, 9, 16, 5, 0, tzinfo=UTC)),
    ):
        await _holding(db_session, portfolio.id, pred.id)
        await _filled_buy(db_session, portfolio_id=portfolio.id, instrument_id=pred.id, at=bought)
    await db_session.commit()
    assert await apply_due_successions(db_session, clock, redis=redis_client) == 2
    action = await _seed_action(
        db_session,
        pred,
        kind=ActionKind.DIVIDEND,
        subject="Dividend - Rs 7 Per Share",
        dividend_amount=Decimal("7.0000"),
        ex_date=date(2026, 9, 15),
    )
    await db_session.commit()

    claimed = await apply_due_corporate_actions(db_session, clock, redis=redis_client)

    assert await _dividend_credit(db_session, holder.id) == Decimal("700.00")
    assert await _dividend_credit(db_session, newcomer.id) is None
    assert claimed == 1
    assert await _applications(db_session, action) == [holder.id]
    assert await _applied_at(db_session, action) == MORNING_AFTER


async def test_a_predecessor_bonus_linked_after_the_migration_scales_the_migrated_shares(
    db_session, redis_client
) -> None:
    """The reviewer's second probe, and its merged shape. A 1:1 bonus, ex
    09-15, linked to the old listing after a continuous switch.

    * `moved` carried 100 @ 1,250.0000 in place: 100 -> **200**, cost
      100 x 1,250 / 200 = **625.0000**.
    * `merged` carried the same 100 into 50 @ 260.0000 it bought natively on
      09-23, so it holds 150 @ (13,000 + 125,000) / 150 = 920.0000. Only the
      carried 100 gain 100 shares: 250, at 150 x 920 / 250 = **552.0000**.
      The native 50 were bought after the ex-date and gain nothing.
    """
    clock = FakeClock(MORNING_AFTER)
    moved = await make_portfolio(db_session, "follow-bonus@example.com")
    merged = await make_portfolio(db_session, "follow-bonus-merged@example.com")
    pred, succ = await _listings(db_session)
    await _switch(db_session, pred, succ)
    moved_row = await _holding(db_session, moved.id, pred.id)
    await _holding(db_session, merged.id, pred.id)
    merged_row = await _holding(
        db_session, merged.id, succ.id, qty="50", avg_cost="260.0000", opened_at=EFFECTIVE_AT
    )
    for portfolio in (moved, merged):
        await _filled_buy(
            db_session,
            portfolio_id=portfolio.id,
            instrument_id=pred.id,
            at=datetime(2026, 9, 1, 5, 0, tzinfo=UTC),
        )
    await _filled_buy(
        db_session,
        portfolio_id=merged.id,
        instrument_id=succ.id,
        at=FIRST_SUCCESSOR_SESSION,
        qty=Decimal("50"),
        price=Decimal("260.0000"),
    )
    await db_session.commit()
    assert await apply_due_successions(db_session, clock, redis=redis_client) == 2
    action = await _seed_action(
        db_session,
        pred,
        kind=ActionKind.BONUS,
        subject="Bonus 1:1",
        price_factor=Decimal("0.5"),
        ex_date=date(2026, 9, 15),
    )
    await db_session.commit()

    claimed = await apply_due_corporate_actions(db_session, clock, redis=redis_client)

    assert (await _row(db_session, moved_row.id))[:3] == (
        succ.id,
        Decimal("200.00000000"),
        Decimal("625.0000"),
    )
    assert (await _row(db_session, merged_row.id))[:3] == (
        succ.id,
        Decimal("250.00000000"),
        Decimal("552.0000"),
    )
    assert claimed == 2
    assert await _applications(db_session, action) == sorted([moved.id, merged.id])
    assert await _applied_at(db_session, action) == MORNING_AFTER


async def test_a_follower_bonus_rounds_the_spread_cost_half_up(db_session, redis_client) -> None:
    """Re-review R-3: a follower's cost whose division does not terminate.

    A reviewed 0.2 switch merges the 100 carried shares (500 @ 250.0000) into
    50 @ 260.0000 bought natively: 550 @ (13,000 + 125,000) / 550 = 250.9091.
    A late 1:1 bonus, ex 09-15, on the old listing: the carried 100 would have
    been 200, which is 1,000 successor shares, so 500 shares are added at no
    cost. 550 x 250.9091 / 1,050 = 138,000.005 / 1,050 = 131.428576...:
    `ROUND_HALF_UP` gives **131.4286**, where rounding down would give
    131.4285.
    """
    clock = FakeClock(MORNING_AFTER)
    portfolio = await make_portfolio(db_session, "follow-rounding@example.com")
    pred, succ = await _listings(db_session)
    await _switch(db_session, pred, succ, factor="0.2")
    await _holding(db_session, portfolio.id, pred.id)
    merged_row = await _holding(
        db_session, portfolio.id, succ.id, qty="50", avg_cost="260.0000", opened_at=EFFECTIVE_AT
    )
    await _filled_buy(
        db_session,
        portfolio_id=portfolio.id,
        instrument_id=pred.id,
        at=datetime(2026, 9, 1, 5, 0, tzinfo=UTC),
    )
    await _filled_buy(
        db_session,
        portfolio_id=portfolio.id,
        instrument_id=succ.id,
        at=FIRST_SUCCESSOR_SESSION,
        qty=Decimal("50"),
        price=Decimal("260.0000"),
    )
    await db_session.commit()
    assert await apply_due_successions(db_session, clock, redis=redis_client) == 1
    assert (await _row(db_session, merged_row.id))[1:3] == (
        Decimal("550.00000000"),
        Decimal("250.9091"),
    )
    await _seed_action(
        db_session,
        pred,
        kind=ActionKind.BONUS,
        subject="Bonus 1:1",
        price_factor=Decimal("0.5"),
        ex_date=date(2026, 9, 15),
    )
    await db_session.commit()

    claimed = await apply_due_corporate_actions(db_session, clock, redis=redis_client)

    assert (await _row(db_session, merged_row.id))[1:3] == (
        Decimal("1050.00000000"),
        Decimal("131.4286"),
    )
    assert claimed == 1


# --- fix round M-1: a consolidation's fraction is paid in cash ---------------


async def test_a_consolidation_floors_the_holding_and_pays_the_fraction_in_cash(
    db_session, redis_client
) -> None:
    """CCAVENUE's shape: a reviewed 10:1 consolidation (factor 10). The old
    listing's last close is ₹50.00, the new one's first close ₹520.00.

    `active` holds 25 @ 50.0000 (stop 45, target 60): carried 25 / 10 = 2.5
    @ 500.0000, stop 450.00, target 600.00. The whole 2 shares stay; the half
    share is paid at the successor's first close, 0.5 x 520.00 = **₹260.00**
    (`cash_in_lieu`), and its gain over the carried cost is realised:
    (520.00 - 500.0000) x 0.5 = **₹10.00**. `archived` holds the same 25 and
    keeps 2.5: a read-only book gets no ledger entry (Ruling 19).
    """
    clock = FakeClock(MORNING_AFTER)
    active = await make_portfolio(db_session, "lieu@example.com")
    archived = await make_portfolio(db_session, "lieu-archived@example.com")
    pred, succ = await _listings(db_session, last_close="50.00", first_close="520.00")
    await _switch(db_session, pred, succ, factor="10")
    active_row = await _holding(db_session, active.id, pred.id, qty="25", avg_cost="50.0000")
    plan = await _plan_on(
        db_session, active_row, stop_loss=Decimal("45.00"), target=Decimal("60.00")
    )
    archived_row = await _holding(db_session, archived.id, pred.id, qty="25", avg_cost="50.0000")
    archived.status = PortfolioStatus.ARCHIVED
    await db_session.commit()
    # Plain ints: the dry run's rollback below expires every ORM object.
    active_id, archived_id, succ_id = active.id, archived.id, succ.id
    active_row_id, archived_row_id, plan_id = active_row.id, archived_row.id, plan.id
    before = await ledger.balance(db_session, active_id)

    await db_session.execute(text("SET TRANSACTION READ ONLY"))
    planned = {
        p.portfolio_id: (p.qty_after, p.cash_in_lieu)
        for p in await dry_run_successions(db_session, today=date(2026, 9, 24))
    }
    await db_session.rollback()
    claimed = await apply_due_successions(db_session, clock, redis=redis_client)

    assert (await _row(db_session, active_row_id))[:4] == (
        succ_id,
        Decimal("2.00000000"),
        Decimal("500.0000"),
        Decimal("10.00"),
    )
    assert await _plan_row(db_session, plan_id) == (
        active_row_id,
        Decimal("450.0000"),
        Decimal("600.0000"),
        None,
    )
    assert await ledger.balance(db_session, active_id) - before == Decimal("260.00")
    assert await db_session.scalar(
        select(CashLedgerEntry.amount).where(
            CashLedgerEntry.portfolio_id == active_id,
            CashLedgerEntry.type == LedgerType.CASH_IN_LIEU,
        )
    ) == Decimal("260.00")
    assert (await _row(db_session, archived_row_id))[1] == Decimal("2.50000000")
    assert claimed == 2
    assert planned == {
        active_id: (Decimal("2"), Decimal("260.00")),
        archived_id: (Decimal("2.50000000"), None),
    }


# --- fix round M-3: witnesses -------------------------------------------------


async def test_a_moved_plan_is_aligned_to_the_successors_tick(db_session, redis_client) -> None:
    """Different ticks: the old listing trades in 5 paise, the new in 10.

    Factor 0.2: stop 1,100.75 x 0.2 = 220.15, target 1,500.25 x 0.2 = 300.05.
    On the new 10-paise tick the stop goes *down* to **220.10** and the target
    *up* to **300.10**. On the old 5-paise tick both would have stayed put
    (220.15, 300.05), which is how aligning to the wrong listing shows.
    """
    clock = FakeClock(MORNING_AFTER)
    portfolio = await make_portfolio(db_session, "ticks@example.com")
    pred, succ = await _listings(db_session)
    succ.tick_size_paise = 10
    await _switch(db_session, pred, succ, factor="0.2")
    holding = await _holding(db_session, portfolio.id, pred.id)
    plan = await _plan_on(
        db_session, holding, stop_loss=Decimal("1100.75"), target=Decimal("1500.25")
    )
    await db_session.commit()

    await apply_due_successions(db_session, clock, redis=redis_client)

    assert await _plan_row(db_session, plan.id) == (
        holding.id,
        Decimal("220.1000"),
        Decimal("300.1000"),
        None,
    )


async def test_a_merged_holding_stays_fenced_through_its_predecessor_fills(
    db_session, redis_client
) -> None:
    """The fence's lineage through a **merge**. The portfolio bought 100 of
    the old listing on 09-10 and 50 of the new one at its first session; the
    reviewed 0.2 merges them into 50 + 500 = 550 @ (50 x 250 + 500 x 250) /
    550 = 250.0000. A historical 1:1 bonus, ex 09-01, then lands on the new
    listing. Every share was bought after it: 50 native plus 100 / 0.2 = 500
    carried is all 550, so the holding is a latecomer and stays at 550.
    Read through `moved` migrations only, the carried 500 would be undated and
    the holding scaled to 1,100.
    """
    clock = FakeClock(MORNING_AFTER)
    portfolio = await make_portfolio(db_session, "fence-merged@example.com")
    pred, succ = await _listings(db_session)
    await _switch(db_session, pred, succ, factor="0.2")
    await _holding(db_session, portfolio.id, pred.id)
    merged_row = await _holding(
        db_session, portfolio.id, succ.id, qty="50", avg_cost="250.0000", opened_at=EFFECTIVE_AT
    )
    await _filled_buy(
        db_session,
        portfolio_id=portfolio.id,
        instrument_id=pred.id,
        at=datetime(2026, 9, 10, 5, 0, tzinfo=UTC),
    )
    await _filled_buy(
        db_session,
        portfolio_id=portfolio.id,
        instrument_id=succ.id,
        at=FIRST_SUCCESSOR_SESSION,
        qty=Decimal("50"),
        price=Decimal("250.0000"),
    )
    await db_session.commit()
    assert await apply_due_successions(db_session, clock, redis=redis_client) == 1
    await _seed_action(
        db_session,
        succ,
        kind=ActionKind.BONUS,
        subject="Bonus 1:1",
        price_factor=Decimal("0.5"),
        ex_date=date(2026, 9, 1),
    )
    await db_session.commit()

    claimed = await apply_due_corporate_actions(db_session, clock, redis=redis_client)

    assert (await _row(db_session, merged_row.id))[1:3] == (
        Decimal("550.00000000"),
        Decimal("250.0000"),
    )
    assert claimed == 0


# --- fix round M-2: a stuck migration is visible, and narrow ----------------


async def test_a_stuck_migration_holds_back_only_its_own_holder_and_is_counted(
    db_session, redis_client
) -> None:
    """An action on the old listing that can never complete (it carries both
    a factor and a dividend, so every application raises) blocks `stuck`'s
    migration. With the hold-back narrowed, a ₹5 dividend on the new listing
    still pays `native` 100 x 5 = ₹500.00 now; only `stuck` waits, so the
    dividend stays unstamped. `stuck`'s pending order on the old listing is
    cancelled anyway, its ₹100,500.00 released. The run reports one holder
    waiting, on the old listing.
    """
    clock = FakeClock(MORNING_AFTER)
    stuck = await make_portfolio(db_session, "stuck@example.com")
    native = await make_portfolio(db_session, "stuck-native@example.com")
    pred, succ = await _listings(db_session)
    await _switch(db_session, pred, succ)
    stuck_row = await _holding(db_session, stuck.id, pred.id)
    order = await _pending_order(
        db_session, clock, portfolio_id=stuck.id, instrument_id=pred.id, order_type="limit"
    )
    await _holding(db_session, native.id, succ.id, avg_cost="250.0000")
    await _seed_action(
        db_session,
        pred,
        kind=ActionKind.BONUS,
        subject="Malformed",
        price_factor=Decimal("0.5"),
        dividend_amount=Decimal("1.0000"),
        ex_date=date(2026, 9, 15),
    )
    dividend = await _seed_action(
        db_session,
        succ,
        kind=ActionKind.DIVIDEND,
        subject="Dividend - Rs 5 Per Share",
        dividend_amount=Decimal("5.0000"),
        ex_date=date(2026, 9, 24),
    )
    await db_session.commit()
    # Plain ints: a failed application rolls back and expires every ORM object.
    ids = {"stuck": stuck.id, "native": native.id, "pred": pred.id}
    stuck_row_id, order_id = stuck_row.id, order.id

    await apply_due_corporate_actions(db_session, clock, redis=redis_client, successions_live=True)
    run = await run_due_successions(db_session, clock, redis=redis_client)
    await apply_due_corporate_actions(db_session, clock, redis=redis_client, successions_live=True)

    assert await _dividend_credit(db_session, ids["native"]) == Decimal("500.00")
    assert await _dividend_credit(db_session, ids["stuck"]) is None
    assert await _applied_at(db_session, dividend) is None
    assert (await _row(db_session, stuck_row_id))[0] == ids["pred"]
    assert await db_session.scalar(select(Order.status).where(Order.id == order_id)) == (
        OrderStatus.CANCELLED
    )
    assert await ledger.balance(db_session, ids["stuck"]) == STARTING_CAPITAL
    assert run.detail() == f"migrated=0 waiting=1 on={ids['pred']}"


# --- fix wave: the whole-branch review's I-1, I-2 and I-3 -------------------
#
# Dates beyond the module's fixture switch (Tue 09-22 -> Wed 09-23):
# the successor also trades Thu 09-24, so pass 2 links an action ex Fri 09-25
# to it (the session before is 09-24, which only the successor traded).

THU = date(2026, 9, 24)
FRI = date(2026, 9, 25)
THU_0730 = datetime(2026, 9, 24, 2, 0, tzinfo=UTC)
FRI_0730 = datetime(2026, 9, 25, 2, 0, tzinfo=UTC)
FRI_0845 = datetime(2026, 9, 25, 3, 15, tzinfo=UTC)
MON_0845 = datetime(2026, 9, 28, 3, 15, tzinfo=UTC)
WED_1900 = datetime(2026, 9, 23, 13, 30, tzinfo=UTC)


def _live_linker(monkeypatch: pytest.MonkeyPatch) -> None:
    """Both switches the owner turned on, for the job and for pass 2."""
    live = Settings(successions_live=True)
    monkeypatch.setattr("paperbull.market_data.jobs.get_settings", lambda: live)
    monkeypatch.setattr(
        "paperbull.market_data.corporate_actions.service.get_settings", lambda: live
    )


async def _job_0845(db_session, at: datetime, redis_client) -> None:
    """The worker's 08:45 sequence: sweep, migrate, sweep."""
    clock = FakeClock(at)
    await apply_due_corporate_actions(db_session, clock, redis=redis_client, successions_live=True)
    await run_due_successions(db_session, clock, redis=redis_client)
    await apply_due_corporate_actions(db_session, clock, redis=redis_client, successions_live=True)


async def _job_0730(db_session, tmp_path: Path, at: datetime, records: list[dict]) -> str:
    """The real 07:30 `corporate_actions_sync`, NSE answered by `records`."""
    day = at.astimezone(IST).date()
    with respx.mock:
        respx.get(corporate_actions_url(day - timedelta(days=30), day + timedelta(days=90))).mock(
            return_value=httpx.Response(200, json=records)
        )
        async with NseHttp(tmp_path / str(day), min_interval=0.0) as http:
            deps = JobDeps(http=http, clock=FakeClock(at), assets=http)
            detail = await sync_corporate_actions(db_session, deps, day)
    await db_session.commit()
    return detail


async def _link(db_session, at: datetime) -> None:
    """What the 08:00 `instruments_sync` (or the evening ingest) does to links."""
    await CorporateActionsService(db_session, FakeClock(at)).link_instruments()
    await db_session.commit()


async def test_a_post_switch_dividend_under_the_old_isin_is_paid_when_the_08_00_job_is_missed(
    db_session, redis_client, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The whole-branch review's I-1 fixture, through the real 07:30 job.

    100 shares bought on the old listing; a 1:5 split goes ex on the switch
    day (Wed 09-23) on the old listing, so Wednesday's 08:45 job splits them
    to 500 and migrates them to the new listing. A ₹5 dividend, ex Fri 09-25,
    is filed under the **old** ISIN. It arrives Thursday and the 08:00 job
    links it to the new listing. Friday 07:30 re-sends it; Friday's 08:00 job
    fails; 08:45 sweeps; the link runs again later; Monday 08:45 sweeps.

    Owed: 500 x 5 = **₹2,500.00**. Before the fix wave, Friday's re-send put
    the row back on the old listing, the 08:45 sweep found no holder there
    and stamped it, and nothing was ever credited.
    """
    _live_linker(monkeypatch)
    portfolio = await make_portfolio(db_session, "missed-0800@example.com")
    pred, succ = await _listings(db_session, "W")
    await _bar(db_session, succ, THU, "252.00")
    await _switch(db_session, pred, succ)
    await _holding(db_session, portfolio.id, pred.id)
    await _filled_buy(db_session, portfolio_id=portfolio.id, instrument_id=pred.id, at=LONG_AGO)
    await _seed_action(
        db_session,
        pred,
        kind=ActionKind.SPLIT,
        subject=_SPLIT,
        price_factor=Decimal("0.2"),
        ex_date=EFFECTIVE,
    )
    await db_session.commit()
    portfolio_id, pred_isin, succ_id = portfolio.id, pred.isin, succ.id
    record = {
        "symbol": "SPLTW",
        "series": "EQ",
        "isin": pred_isin,
        "subject": "Dividend - Rs 5 Per Share",
        "exDate": "25-Sep-2026",
        "recDate": "25-Sep-2026",
    }

    await _job_0845(db_session, SWITCH_MORNING, redis_client)
    await _job_0730(db_session, tmp_path, THU_0730, [record])
    await _link(db_session, THU_0730)
    await _job_0730(db_session, tmp_path, FRI_0730, [record])
    await _job_0845(db_session, FRI_0845, redis_client)
    await _link(db_session, FRI_0845)
    await _job_0845(db_session, MON_0845, redis_client)

    dividend = await db_session.scalar(
        select(CorporateAction).where(
            CorporateAction.isin == pred_isin, CorporateAction.kind == ActionKind.DIVIDEND.value
        )
    )
    assert dividend is not None
    assert dividend.instrument_id == succ_id
    assert await _dividend_credit(db_session, portfolio_id) == Decimal("2500.00")
    assert await _applications(db_session, dividend) == [portfolio_id]
    assert await _applied_at(db_session, dividend) is not None


async def test_an_action_misfiled_on_a_superseded_listing_after_its_switch_is_not_stamped(
    db_session, redis_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """W-R3, the sweep's own guard, without the linker's help. A continuous
    switch moved 100 shares on Thursday. A ₹5 dividend ex Fri 09-25 is linked
    to the **old** listing (as a re-send left it before W-R1). Friday's sweep
    must not stamp it: nobody holds the old listing, and a stamp would be
    final. Once pass 2 moves it, Monday's sweep pays 100 x 5 = **₹500.00**.

    `on_switch_day`, a split dated the switch itself on the old listing, is
    the predecessor's own in-window action and is still swept (500 shares
    are not the point here; the stamp is): the guard is strictly *after*.
    """
    _live_linker(monkeypatch)
    portfolio = await make_portfolio(db_session, "misfiled@example.com")
    pred, succ = await _listings(db_session, "X")
    await _bar(db_session, succ, THU, "252.00")
    await _switch(db_session, pred, succ)
    await _holding(db_session, portfolio.id, pred.id)
    await _filled_buy(db_session, portfolio_id=portfolio.id, instrument_id=pred.id, at=LONG_AGO)
    await db_session.commit()
    assert await apply_due_successions(db_session, FakeClock(MORNING_AFTER), redis=redis_client)
    dividend = await _seed_action(
        db_session,
        pred,
        kind=ActionKind.DIVIDEND,
        subject="Dividend - Rs 5 Per Share",
        dividend_amount=Decimal("5.0000"),
        ex_date=FRI,
    )
    on_switch_day = await _seed_action(
        db_session, pred, kind=ActionKind.OTHER, subject="Annual General Meeting", ex_date=EFFECTIVE
    )
    await db_session.commit()
    portfolio_id, succ_id = portfolio.id, succ.id

    await apply_due_corporate_actions(
        db_session, FakeClock(FRI_0845), redis=redis_client, successions_live=True
    )

    assert await _applied_at(db_session, dividend) is None
    assert await _applied_at(db_session, on_switch_day) == FRI_0845
    assert await _dividend_credit(db_session, portfolio_id) is None

    await _link(db_session, FRI_0845)
    await apply_due_corporate_actions(
        db_session, FakeClock(MON_0845), redis=redis_client, successions_live=True
    )

    assert (
        await db_session.scalar(
            select(CorporateAction.instrument_id).where(CorporateAction.id == dividend.id)
        )
        == succ_id
    )
    assert await _dividend_credit(db_session, portfolio_id) == Decimal("500.00")
    assert await _applied_at(db_session, dividend) == MON_0845


async def _dual_filed(db_session, redis_client, tag: str, pred_copy: tuple, succ_copy: tuple):
    """The whole-branch review's I-2 shape. One holder of 100 @ 1,250.6500 on
    the old listing, and one in-window action on each listing, ex the switch
    day, both present before Wednesday's 08:45 sweep. The succession is
    stored only that evening (the 19:00 detection), and migrates then.
    Returns the holding id and the predecessor's migration detail."""
    portfolio = await make_portfolio(db_session, f"dual-{tag}@example.com")
    pred, succ = await _listings(db_session, tag)
    holding = await _holding(db_session, portfolio.id, pred.id, avg_cost="1250.6500")
    for listing, (kind, subject, factor) in ((pred, pred_copy), (succ, succ_copy)):
        await _seed_action(
            db_session,
            listing,
            kind=kind,
            subject=subject,
            price_factor=Decimal(factor),
            ex_date=EFFECTIVE,
        )
    await db_session.commit()
    holding_id, portfolio_id = holding.id, portfolio.id

    await apply_due_corporate_actions(
        db_session, FakeClock(SWITCH_MORNING), redis=redis_client, successions_live=True
    )
    await _switch(db_session, pred, succ)
    await db_session.commit()
    await run_due_successions(db_session, FakeClock(WED_1900), redis=redis_client)

    return holding_id, succ.id, await _detail(db_session, pred, portfolio_id)


async def test_a_switch_split_filed_under_both_isins_is_applied_once(
    db_session, redis_client
) -> None:
    """W-R4. The same 1:5 split filed under both ISINs. Wednesday's sweep
    applies the old listing's copy to the holder: 100 / 0.2 = 500 @
    1,250.65 x 0.2 = **250.1300**. The new listing's copy has no holder at
    08:45 and is stamped. At the evening migration it is the same event, so
    nothing more applies: 500 @ 250.1300, from `predecessor_actions`. Before
    the fix the migration took the new listing's copy as well: 2,500 @
    50.0260.
    """
    holding_id, succ_id, detail = await _dual_filed(
        db_session,
        redis_client,
        "Y",
        (ActionKind.SPLIT, _SPLIT, "0.2"),
        (ActionKind.SPLIT, _SPLIT, "0.2"),
    )

    assert (await _row(db_session, holding_id))[:3] == (
        succ_id,
        Decimal("500.00000000"),
        Decimal("250.1300"),
    )
    assert detail is not None
    assert (detail["factor_source"], detail["factors"]) == ("predecessor_actions", [])


async def test_a_same_day_split_and_bonus_on_the_two_listings_both_apply(
    db_session, redis_client
) -> None:
    """W-R4's key includes the kind. A 1:2 split (0.5) on the old listing
    and a 1:1 bonus (0.5) on the new one, the same day, are two events: the
    sweep splits 100 @ 1,250.65 to 200 @ 1,250.65 x 0.5 = 625.3250, and
    the migration applies the bonus: **400 @ 312.6625**. Keyed on factor and
    date alone, the bonus would be dropped and the holder left at 200 @
    625.3250.
    """
    holding_id, succ_id, detail = await _dual_filed(
        db_session,
        redis_client,
        "Z",
        (ActionKind.SPLIT, "From Rs 10/- Per Share To Rs 5/- Per Share", "0.5"),
        (ActionKind.BONUS, "Bonus 1:1", "0.5"),
    )

    assert (await _row(db_session, holding_id))[:3] == (
        succ_id,
        Decimal("400.00000000"),
        Decimal("312.6625"),
    )
    assert detail is not None
    assert (detail["factor_source"], detail["factors"]) == (
        "successor_actions",
        ["0.5000000000"],
    )


async def test_a_pre_switch_dividend_linked_after_the_split_and_migration_pays_on_the_shares_then(
    db_session, redis_client
) -> None:
    """W-R5 (the whole-branch review's I-3), with its figures. 100 shares
    held on the old listing; a ₹10 dividend goes ex Thu 09-17. Wednesday's
    sweep splits them 1:5 on the old listing (500), and that evening they
    migrate. The dividend is linked only on Thursday 09-24, after both.

    Owed: 100 x 10 = **₹1,000.00**, the shares held at the ex-date. The
    carried 500 are taken back through the split the sweep applied after
    the ex-date: 500 x 0.2 = 100. Before the fix: 500 x 10 = ₹5,000.00.
    """
    portfolio = await make_portfolio(db_session, "late-div-split@example.com")
    pred, succ = await _listings(db_session, "V")
    await _switch(db_session, pred, succ)
    await _holding(db_session, portfolio.id, pred.id)
    await _filled_buy(db_session, portfolio_id=portfolio.id, instrument_id=pred.id, at=LONG_AGO)
    await _seed_action(
        db_session,
        pred,
        kind=ActionKind.SPLIT,
        subject=_SPLIT,
        price_factor=Decimal("0.2"),
        ex_date=EFFECTIVE,
    )
    await db_session.commit()
    await apply_due_corporate_actions(db_session, FakeClock(SWITCH_MORNING), redis=redis_client)
    assert await apply_due_successions(db_session, FakeClock(WED_1900), redis=redis_client) == 1
    dividend = await _seed_action(
        db_session,
        pred,
        kind=ActionKind.DIVIDEND,
        subject="Dividend - Rs 10 Per Share",
        dividend_amount=Decimal("10.0000"),
        ex_date=date(2026, 9, 17),
    )
    await db_session.commit()
    portfolio_id = portfolio.id

    claimed = await apply_due_corporate_actions(
        db_session, FakeClock(MORNING_AFTER), redis=redis_client
    )

    assert await _dividend_credit(db_session, portfolio_id) == Decimal("1000.00")
    assert claimed == 1
    assert await _applications(db_session, dividend) == [portfolio_id]


async def test_a_late_dividend_on_the_split_day_pays_on_the_pre_split_shares(
    db_session, redis_client
) -> None:
    """W-R5's boundary. The ₹10 dividend goes ex the switch day itself, the
    day the 1:5 split goes ex on the old listing. The sweep pays a same-day
    dividend before the split (it was declared on the pre-split count), so
    a late one is owed on the 100 shares too: **₹1,000.00**. Undoing only
    splits dated strictly after the dividend would pay 500 x 10 = ₹5,000.00.
    """
    portfolio = await make_portfolio(db_session, "late-div-same-day@example.com")
    pred, succ = await _listings(db_session, "U")
    await _switch(db_session, pred, succ)
    await _holding(db_session, portfolio.id, pred.id)
    await _filled_buy(db_session, portfolio_id=portfolio.id, instrument_id=pred.id, at=LONG_AGO)
    await _seed_action(
        db_session,
        pred,
        kind=ActionKind.SPLIT,
        subject=_SPLIT,
        price_factor=Decimal("0.2"),
        ex_date=EFFECTIVE,
    )
    await db_session.commit()
    await apply_due_corporate_actions(db_session, FakeClock(SWITCH_MORNING), redis=redis_client)
    assert await apply_due_successions(db_session, FakeClock(WED_1900), redis=redis_client) == 1
    await _seed_action(
        db_session,
        pred,
        kind=ActionKind.DIVIDEND,
        subject="Dividend - Rs 10 Per Share",
        dividend_amount=Decimal("10.0000"),
        ex_date=EFFECTIVE,
    )
    await db_session.commit()
    portfolio_id = portfolio.id

    await apply_due_corporate_actions(db_session, FakeClock(MORNING_AFTER), redis=redis_client)

    assert await _dividend_credit(db_session, portfolio_id) == Decimal("1000.00")


async def test_a_late_dividend_is_not_taken_back_through_a_bonus_applied_after_the_migration(
    db_session, redis_client
) -> None:
    """W-R5 undoes only what the sweep applied **before** the migration,
    which is all `before.qty` reflects. A continuous switch carries 100
    shares on Thursday. A 1:1 bonus ex 09-18 on the old listing is linked
    Friday and follows them (100 -> 200); a ₹10 dividend ex 09-15 is linked
    Monday. At 09-15 the holder had 100: **₹1,000.00**. Taking the carried
    100 back through the follower bonus as well would pay on 50: ₹500.00.
    """
    portfolio = await make_portfolio(db_session, "late-div-after-bonus@example.com")
    pred, succ = await _listings(db_session, "T", first_close="1250.00")
    await _switch(db_session, pred, succ)
    holding = await _holding(db_session, portfolio.id, pred.id)
    await _filled_buy(db_session, portfolio_id=portfolio.id, instrument_id=pred.id, at=LONG_AGO)
    await db_session.commit()
    holding_id, portfolio_id = holding.id, portfolio.id
    assert await apply_due_successions(db_session, FakeClock(MORNING_AFTER), redis=redis_client)
    await _seed_action(
        db_session,
        pred,
        kind=ActionKind.BONUS,
        subject="Bonus 1:1",
        price_factor=Decimal("0.5"),
        ex_date=date(2026, 9, 18),
    )
    await db_session.commit()
    await apply_due_corporate_actions(db_session, FakeClock(FRI_0845), redis=redis_client)
    assert (await _row(db_session, holding_id))[1] == Decimal("200.00000000")
    await _seed_action(
        db_session,
        pred,
        kind=ActionKind.DIVIDEND,
        subject="Dividend - Rs 10 Per Share",
        dividend_amount=Decimal("10.0000"),
        ex_date=date(2026, 9, 15),
    )
    await db_session.commit()

    await apply_due_corporate_actions(db_session, FakeClock(MON_0845), redis=redis_client)

    assert await _dividend_credit(db_session, portfolio_id) == Decimal("1000.00")
