"""Arena storage (migration `0023`): every named CHECK, the partial index,

the ratio round-trip, JSONB's trailing zeros, and the repository's plain
reads/upserts.

Every CHECK test inserts with raw SQL, like
`tests/market_data/test_successions.py`'s own `0022`-CHECK tests: the
testcontainer schema comes from the migration, not the ORM, so a row that
violates a constraint the migration no longer enforces is the only thing
that can witness its removal (test-discipline.md, catalogue F).
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.instruments.models import Instrument
from paperbull.platform.clock import FakeClock
from paperbull.recommendations.arena.models import StrategyBacktest
from paperbull.recommendations.arena.repository import (
    RATIO_SCALE,
    BacktestRow,
    ModelSignalRow,
    SignalNotPending,
    StrategyRow,
    all_strategies,
    amend_pending_signal,
    append_champion,
    decline_signal,
    get_strategy,
    insert_signals,
    last_run_session,
    latest_backtests,
    latest_champions,
    outstanding_signals,
    pending_signals,
    record_run,
    resolve_signal,
    upsert_backtest,
    upsert_strategies,
)
from paperbull.research.numeric import from_float, to_float
from paperbull.trading.models import Order, Portfolio

CLOCK = FakeClock(datetime(2026, 12, 9, 2, 30, tzinfo=UTC))


async def _instrument(db: AsyncSession, isin: str, symbol: str) -> int:
    inst = Instrument(
        isin=isin,
        symbol=symbol,
        name=f"{symbol} Ltd",
        series="EQ",
        symbol_as_of=date(2025, 1, 1),
        created_at=CLOCK.now(),
        updated_at=CLOCK.now(),
    )
    db.add(inst)
    await db.flush()
    return inst.id


async def _portfolio(
    db: AsyncSession, *, strategy_code: str = "nifty200_mom30", status: str = "active"
) -> int:
    pf = Portfolio(
        user_id=None,
        kind="model",
        strategy_code=strategy_code,
        name=f"{strategy_code} model",
        starting_capital=Decimal("1000000.00"),
        status=status,
        created_at=CLOCK.now(),
    )
    db.add(pf)
    await db.flush()
    return pf.id


async def _order(db: AsyncSession, portfolio_id: int, instrument_id: int) -> int:
    order = Order(
        portfolio_id=portfolio_id,
        instrument_id=instrument_id,
        side="buy",
        type="market",
        qty=Decimal("10"),
        validity="DAY",
        status="pending",
        placed_at=CLOCK.now(),
    )
    db.add(order)
    await db.flush()
    return order.id


def _strategy_row(code: str = "nifty200_mom30") -> StrategyRow:
    return StrategyRow(
        code=code,
        name="Nifty200 Momentum 30",
        horizon="positional",
        rebalance="monthly",
        description="Top-30 momentum names from the Nifty200.",
        is_ml=False,
        enabled=True,
    )


def _backtest_row(
    *,
    strategy_code: str = "nifty200_mom30",
    window_kind: str = "oos",
    oos_start: date = date(2022, 1, 3),
    oos_end: date = date(2022, 12, 30),
    cagr: Decimal = Decimal("0.1234567890"),
    equity_curve: list[tuple[date, Decimal]] | None = None,
) -> BacktestRow:
    return BacktestRow(
        strategy_code=strategy_code,
        window_kind=window_kind,
        data_snapshot_date=date(2026, 12, 8),
        oos_start=oos_start,
        oos_end=oos_end,
        cagr=cagr,
        max_drawdown=Decimal("0.1500000000"),
        recovery_days=42,
        recovered=True,
        volatility=Decimal("0.2000000000"),
        sharpe=Decimal("0.8000000000"),
        hit_rate=Decimal("0.5500000000"),
        avg_win=Decimal("0.0300000000"),
        avg_loss=Decimal("-0.0200000000"),
        turnover=Decimal("1.0000000000"),
        cost_drag=Decimal("0.0100000000"),
        trades=24,
        final_selection_empty=False,
        calendar_returns=[{"year": 2022, "return": "0.1234567890", "partial": False}],
        declines=[{"reason": "BELOW_ONE_SHARE", "held_gt_zero": False, "count": 3}],
        equity_curve=equity_curve if equity_curve is not None else [(oos_start, Decimal("100"))],
    )


# --- migration 0023's CHECKs -------------------------------------------------


async def test_strategies_check_rejects_bad_horizon(db_session: AsyncSession) -> None:
    with pytest.raises(IntegrityError, match="ck_strategies_horizon"):
        await db_session.execute(
            text(
                "INSERT INTO strategies "
                "(code, name, horizon, rebalance, description, updated_at) "
                "VALUES ('x', 'X', 'quarterly', 'monthly', 'd', now())"
            )
        )
    await db_session.rollback()


async def test_strategy_backtests_check_rejects_bad_window_kind(db_session: AsyncSession) -> None:
    await upsert_strategies(db_session, [_strategy_row()], clock=CLOCK)
    await db_session.commit()
    with pytest.raises(IntegrityError, match="ck_strategy_backtests_window_kind"):
        await db_session.execute(
            text(
                "INSERT INTO strategy_backtests "
                "(strategy_code, window_kind, run_at, data_snapshot_date, oos_start, oos_end, "
                " cagr, max_drawdown, recovered, volatility, sharpe, hit_rate, avg_win, "
                " avg_loss, turnover, cost_drag, trades, final_selection_empty, "
                " calendar_returns, declines, equity_curve) "
                "VALUES ('nifty200_mom30', 'weekly', now(), '2026-12-08', "
                " '2022-01-03', '2022-12-30', 0, 0, false, 0, 0, 0, 0, 0, 0, 0, 0, false, "
                " '[]'::jsonb, '[]'::jsonb, '[]'::jsonb)"
            )
        )
    await db_session.rollback()


@pytest.mark.parametrize(
    ("column", "value", "constraint"),
    [
        # 'benchmark' is deliberately chosen, not a nonsense string: it is
        # a *valid* strategies.horizon value (R-L, nifty50_bh's slot) but
        # never a valid champion slot (F7) -- the sabotage this test must
        # catch is exactly "someone widened this CHECK to match
        # strategies.horizon's four values instead of Horizon's three".
        ("horizon", "'benchmark'", "ck_strategy_champions_horizon"),
        ("ranking", "'top'", "ck_strategy_champions_ranking"),
        ("basis", "'adhoc'", "ck_strategy_champions_basis"),
    ],
)
async def test_strategy_champions_check_rejects_its_bad_row(
    db_session: AsyncSession, column: str, value: str, constraint: str
) -> None:
    values = {
        "horizon": "'positional'",
        "ranking": "'default'",
        "strategy_code": "NULL",
        "since": "NULL",
        "decided_at": "now()",
        "basis": "'walk_forward'",
        "backtest_id": "NULL",
        "rationale": "'{}'::jsonb",
    } | {column: value}
    sql = (
        f"INSERT INTO strategy_champions ({', '.join(values)}) "
        f"VALUES ({', '.join(values.values())})"
    )
    with pytest.raises(IntegrityError, match=constraint):
        await db_session.execute(text(sql))
    await db_session.rollback()


async def test_strategy_champions_check_rejects_a_code_with_no_since(
    db_session: AsyncSession,
) -> None:
    await upsert_strategies(db_session, [_strategy_row()], clock=CLOCK)
    await db_session.commit()
    with pytest.raises(IntegrityError, match="ck_strategy_champions_code_since"):
        await db_session.execute(
            text(
                "INSERT INTO strategy_champions "
                "(horizon, ranking, strategy_code, since, decided_at, basis, rationale) "
                "VALUES ('positional', 'default', 'nifty200_mom30', NULL, now(), "
                " 'walk_forward', '{}'::jsonb)"
            )
        )
    await db_session.rollback()


async def test_strategy_champions_check_rejects_a_since_with_no_code(
    db_session: AsyncSession,
) -> None:
    """F1: the reverse direction of `ck_strategy_champions_code_since`.

    The CHECK is an equality, `(strategy_code IS NULL) = (since IS NULL)`,
    and the test above only ever witnesses "code set, since NULL". A
    one-way weakening to `strategy_code IS NULL OR since IS NOT NULL`
    still rejects that row (the `OR` is false either way) but admits this
    one -- `since` set with no code, a champion row claiming a date with
    no strategy behind it. The review's own sabotage proved this: all 22
    tests passed with the CHECK weakened this way until this test existed.
    """
    with pytest.raises(IntegrityError, match="ck_strategy_champions_code_since"):
        await db_session.execute(
            text(
                "INSERT INTO strategy_champions "
                "(horizon, ranking, strategy_code, since, decided_at, basis, rationale) "
                "VALUES ('positional', 'default', NULL, '2026-01-02', now(), "
                " 'walk_forward', '{}'::jsonb)"
            )
        )
    await db_session.rollback()


async def _model_signal_values(db: AsyncSession) -> dict[str, str]:
    portfolio_id = await _portfolio(db)
    instrument_id = await _instrument(db, "INE000A01999", "ACME")
    await db.commit()
    return {
        "portfolio_id": str(portfolio_id),
        "signal_date": "'2026-12-07'",
        "fill_date": "'2026-12-08'",
        "instrument_id": str(instrument_id),
        "side": "'buy'",
        "qty": "10",
        "whole_position": "false",
        "reason": "'ENTRY'",
        "status": "'pending'",
        "decline_reason": "NULL",
        "order_id": "NULL",
        "created_at": "now()",
    }


@pytest.mark.parametrize(
    ("column", "value", "constraint"),
    [
        ("status", "'actioned'", "ck_model_signals_status"),
        ("status", "'declined'", "ck_model_signals_decline_reason"),
        ("status", "'filled'", "ck_model_signals_order_id"),
    ],
)
async def test_model_signals_check_rejects_its_bad_row(
    db_session: AsyncSession, column: str, value: str, constraint: str
) -> None:
    values = await _model_signal_values(db_session)
    values = values | {column: value}
    sql = f"INSERT INTO model_signals ({', '.join(values)}) VALUES ({', '.join(values.values())})"
    with pytest.raises(IntegrityError, match=constraint):
        await db_session.execute(text(sql))
    await db_session.rollback()


async def test_model_signals_check_rejects_a_decline_reason_without_declined_status(
    db_session: AsyncSession,
) -> None:
    """F1: the reverse direction of `ck_model_signals_decline_reason`.

    The existing parametrized case only ever witnesses "status='declined',
    decline_reason=NULL". A one-way weakening to
    `status <> 'declined' OR decline_reason IS NOT NULL` still rejects
    that row, but admits this one -- a `pending` row carrying a
    `decline_reason` it was never declined with. The review's sabotage
    (M1) proved all 22 prior tests passed with the CHECK weakened this way.
    """
    values = await _model_signal_values(db_session)
    values = values | {"decline_reason": "'CASH'"}
    sql = f"INSERT INTO model_signals ({', '.join(values)}) VALUES ({', '.join(values.values())})"
    with pytest.raises(IntegrityError, match="ck_model_signals_decline_reason"):
        await db_session.execute(text(sql))
    await db_session.rollback()


async def test_model_signals_check_rejects_an_order_id_without_filled_status(
    db_session: AsyncSession,
) -> None:
    """F1: the reverse direction of `ck_model_signals_order_id`.

    This is the direction the review called out as the one that matters
    most: R-H's *"a declined signal never creates an `Order`"*, at the
    database layer. A one-way weakening to
    `status <> 'filled' OR order_id IS NOT NULL` admits a `pending` (or
    `declined`) row carrying a real `order_id` -- exactly the shape a
    runner bug that created an `Order` before it should have would write.
    Needs a real `orders` row: `order_id` is still a enforced foreign key
    even with the CHECK weakened.
    """
    values = await _model_signal_values(db_session)
    order_id = await _order(db_session, int(values["portfolio_id"]), int(values["instrument_id"]))
    await db_session.commit()
    values = values | {"order_id": str(order_id)}
    sql = f"INSERT INTO model_signals ({', '.join(values)}) VALUES ({', '.join(values.values())})"
    with pytest.raises(IntegrityError, match="ck_model_signals_order_id"):
        await db_session.execute(text(sql))
    await db_session.rollback()


async def test_deleting_a_referenced_order_is_refused(db_session: AsyncSession) -> None:
    """F2 / T4-R7: `model_signals.order_id` is `ON DELETE RESTRICT`, not the

    plan's literal `ON DELETE SET NULL`. `SET NULL` could only ever
    produce a row `ck_model_signals_order_id` immediately rejects, since a
    `filled` row's `order_id` may never be NULL -- so the plan's clause was
    an obscure `RESTRICT` that reports a CHECK name instead of an FK name.
    This pins the real, direct behaviour: deleting an `Order` a `filled`
    signal still points to is refused by the foreign key itself.
    """
    portfolio_id = await _portfolio(db_session)
    instrument_id = await _instrument(db_session, "INE000A01030", "EEE")
    await db_session.commit()
    order_id = await _order(db_session, portfolio_id, instrument_id)
    await db_session.commit()

    await insert_signals(
        db_session,
        [
            ModelSignalRow(
                portfolio_id=portfolio_id,
                signal_date=date(2026, 12, 7),
                fill_date=date(2026, 12, 8),
                instrument_id=instrument_id,
                side="buy",
                qty=Decimal("10"),
                whole_position=False,
                reason="ENTRY",
                status="pending",
            )
        ],
        clock=CLOCK,
    )
    await db_session.commit()
    [pending] = await pending_signals(db_session, portfolio_id, date(2026, 12, 8))
    await resolve_signal(
        db_session,
        pending.id,
        order_id=order_id,
        resolved_at=datetime(2026, 12, 8, 9, 17, tzinfo=UTC),
    )
    await db_session.commit()

    with pytest.raises(IntegrityError, match="model_signals_order_id_fkey"):
        await db_session.execute(text("DELETE FROM orders WHERE id = :id"), {"id": order_id})
    await db_session.rollback()


async def test_pending_signals_orders_by_instrument_id_not_the_index_scan_order(
    db_session: AsyncSession,
) -> None:
    """F5: `pending_signals`' ordering claim, with a fixture that genuinely

    discriminates it.

    A first attempt at this test inserted the *higher* `instrument_id`
    first, expecting "insertion order" and "ascending `instrument_id`" to
    disagree (test-discipline catalogue C's usual trap, a single-row
    fixture where insertion order already equals id order). **That attempt
    did not fire**, for a different, deeper reason than the usual one:
    `EXPLAIN` on `pending_signals`' query shows Postgres chooses an Index
    Scan on `uq_model_signals_portfolio_signal_instrument` for the
    `portfolio_id` equality filter, and that index's own column order is
    `(portfolio_id, signal_date, instrument_id)`. With one `signal_date`
    shared by both rows, scanning that index for one `portfolio_id`
    *incidentally* visits rows ascending by `instrument_id` too, and
    removing the explicit `.order_by(ModelSignal.instrument_id)` changed
    nothing (verified with a probe script against a testcontainer,
    2026-12-09, kept in the session scratchpad).

    **This fixture instead varies `signal_date`, which the index sorts on
    *before* `instrument_id`.** The higher `instrument_id` gets the
    *earlier* `signal_date`; both rows still fill on the same day (R-H
    allows a pending signal's `signal_date` to predate `fill_date` by more
    than one session -- a rescaled signal re-pointed across a succession,
    for one). The index-scan order is then `(signal_date, instrument_id)`
    ascending, i.e. the earlier-`signal_date`/higher-`instrument_id` row
    first -- the opposite of the ascending-`instrument_id` order
    `pending_signals` must return. Confirmed against the same probe:
    without the `ORDER BY`, the returned order is `[high, low]`; with it,
    `[low, high]`.
    """
    portfolio_id = await _portfolio(db_session)
    low_iid = await _instrument(db_session, "INE000A01040", "FFF")
    high_iid = await _instrument(db_session, "INE000A01041", "GGG")
    await db_session.commit()
    assert low_iid < high_iid

    await insert_signals(
        db_session,
        [
            ModelSignalRow(
                portfolio_id=portfolio_id,
                signal_date=date(2026, 12, 5),  # earlier signal_date
                fill_date=date(2026, 12, 8),
                instrument_id=high_iid,
                side="buy",
                qty=Decimal("5"),
                whole_position=False,
                reason="ENTRY",
                status="pending",
            ),
            ModelSignalRow(
                portfolio_id=portfolio_id,
                signal_date=date(2026, 12, 7),  # later signal_date
                fill_date=date(2026, 12, 8),
                instrument_id=low_iid,
                side="buy",
                qty=Decimal("10"),
                whole_position=False,
                reason="ENTRY",
                status="pending",
            ),
        ],
        clock=CLOCK,
    )
    await db_session.commit()

    pending = await pending_signals(db_session, portfolio_id, date(2026, 12, 8))
    assert [p.instrument_id for p in pending] == [low_iid, high_iid]


# --- the partial unique index on portfolios ----------------------------------


async def test_the_partial_index_rejects_a_second_active_model_portfolio(
    db_session: AsyncSession,
) -> None:
    await _portfolio(db_session, strategy_code="clenow_momentum", status="active")
    await db_session.commit()
    with pytest.raises(IntegrityError, match="uq_portfolios_active_model"):
        await _portfolio(db_session, strategy_code="clenow_momentum", status="active")
    await db_session.rollback()


async def test_the_partial_index_admits_a_second_portfolio_once_the_first_is_archived(
    db_session: AsyncSession,
) -> None:
    await _portfolio(db_session, strategy_code="clenow_momentum", status="archived")
    second = await _portfolio(db_session, strategy_code="clenow_momentum", status="active")
    await db_session.commit()
    assert second is not None


# --- the ratio round-trip and JSONB's trailing zeros -------------------------


async def test_a_ratio_round_trips_through_the_numeric_column(db_session: AsyncSession) -> None:
    await upsert_strategies(db_session, [_strategy_row()], clock=CLOCK)
    raw = 0.123456789012345
    stored = from_float(raw, RATIO_SCALE)
    row = _backtest_row(cagr=stored)
    backtest_id = await upsert_backtest(db_session, row, clock=CLOCK)
    await db_session.commit()

    fresh = await db_session.get(StrategyBacktest, backtest_id)
    assert fresh is not None
    assert to_float(fresh.cagr) == round(raw, 10)
    assert fresh.cagr == Decimal("0.1234567890")


async def test_jsonb_keeps_the_equity_curve_decimal_trailing_zeros(
    db_session: AsyncSession,
) -> None:
    await upsert_strategies(db_session, [_strategy_row()], clock=CLOCK)
    row = _backtest_row(equity_curve=[(date(2022, 1, 3), Decimal("1000000.00"))])
    backtest_id = await upsert_backtest(db_session, row, clock=CLOCK)
    await db_session.commit()

    fresh = await db_session.get(StrategyBacktest, backtest_id)
    assert fresh is not None
    assert fresh.equity_curve == [["2022-01-03", "1000000.00"]]


# --- the repository's own functions ------------------------------------------


async def test_upsert_strategies_with_no_rows_is_a_noop(db_session: AsyncSession) -> None:
    count = await upsert_strategies(db_session, [], clock=CLOCK)
    assert count == 0
    rows = (await db_session.execute(text("SELECT count(*) FROM strategies"))).scalar_one()
    assert rows == 0


async def test_insert_signals_with_no_rows_is_a_noop(db_session: AsyncSession) -> None:
    count = await insert_signals(db_session, [], clock=CLOCK)
    assert count == 0
    rows = (await db_session.execute(text("SELECT count(*) FROM model_signals"))).scalar_one()
    assert rows == 0


async def test_upsert_strategies_inserts_then_updates_in_place(db_session: AsyncSession) -> None:
    count = await upsert_strategies(db_session, [_strategy_row()], clock=CLOCK)
    await db_session.commit()
    assert count == 1

    later = CLOCK.now().replace(year=2026, month=12, day=10)
    updated = StrategyRow(
        code="nifty200_mom30",
        name="Nifty 200 Momentum 30 (renamed)",
        horizon="positional",
        rebalance="monthly",
        description="updated description",
        is_ml=False,
        enabled=False,
    )
    await upsert_strategies(db_session, [updated], clock=FakeClock(later))
    await db_session.commit()

    row = (
        await db_session.execute(
            text("SELECT name, enabled FROM strategies WHERE code = 'nifty200_mom30'")
        )
    ).one()
    assert row.name == "Nifty 200 Momentum 30 (renamed)"
    assert row.enabled is False


async def test_get_strategy_returns_the_row_or_none(db_session: AsyncSession) -> None:
    """M3e Task 8: the Arena API's 404 for an unknown code reads this as

    `None`, never an exception -- the route decides what a missing row
    means, this function only reports it."""
    assert await get_strategy(db_session, "nifty200_mom30") is None
    await upsert_strategies(db_session, [_strategy_row()], clock=CLOCK)
    await db_session.commit()
    row = await get_strategy(db_session, "nifty200_mom30")
    assert row is not None
    assert row.name == "Nifty200 Momentum 30"
    assert await get_strategy(db_session, "does_not_exist") is None


async def test_all_strategies_is_ordered_by_code(db_session: AsyncSession) -> None:
    await upsert_strategies(
        db_session,
        [_strategy_row(code="nifty200_mom30"), _strategy_row(code="dual_momentum")],
        clock=CLOCK,
    )
    await db_session.commit()
    rows = await all_strategies(db_session)
    assert [r.code for r in rows] == ["dual_momentum", "nifty200_mom30"]


async def test_upsert_backtest_is_idempotent_on_the_unique_key(db_session: AsyncSession) -> None:
    await upsert_strategies(db_session, [_strategy_row()], clock=CLOCK)
    first_id = await upsert_backtest(
        db_session, _backtest_row(cagr=Decimal("0.1000000000")), clock=CLOCK
    )
    await db_session.commit()

    second_id = await upsert_backtest(
        db_session, _backtest_row(cagr=Decimal("0.2000000000")), clock=CLOCK
    )
    await db_session.commit()

    assert first_id == second_id
    count = (await db_session.execute(text("SELECT count(*) FROM strategy_backtests"))).scalar_one()
    assert count == 1
    fresh = await db_session.get(StrategyBacktest, second_id)
    assert fresh is not None
    assert fresh.cagr == Decimal("0.2000000000")


async def test_latest_backtests_returns_the_most_recent_oos_end_per_strategy(
    db_session: AsyncSession,
) -> None:
    await upsert_strategies(
        db_session,
        [_strategy_row("nifty200_mom30"), _strategy_row("clenow_momentum")],
        clock=CLOCK,
    )
    await upsert_backtest(
        db_session,
        _backtest_row(
            strategy_code="nifty200_mom30",
            oos_start=date(2022, 1, 3),
            oos_end=date(2022, 12, 30),
            cagr=Decimal("0.1000000000"),
        ),
        clock=CLOCK,
    )
    await upsert_backtest(
        db_session,
        _backtest_row(
            strategy_code="nifty200_mom30",
            oos_start=date(2022, 1, 3),
            oos_end=date(2023, 6, 30),
            cagr=Decimal("0.2000000000"),
        ),
        clock=CLOCK,
    )
    await upsert_backtest(
        db_session,
        _backtest_row(
            strategy_code="clenow_momentum",
            oos_start=date(2022, 1, 3),
            oos_end=date(2022, 12, 30),
            cagr=Decimal("0.0420000000"),
        ),
        clock=CLOCK,
    )
    await db_session.commit()

    rows = await latest_backtests(db_session, "oos")
    by_code = {r.strategy_code: r for r in rows}
    assert set(by_code) == {"nifty200_mom30", "clenow_momentum"}
    assert by_code["nifty200_mom30"].cagr == Decimal("0.2000000000")
    assert by_code["nifty200_mom30"].oos_end == date(2023, 6, 30)
    assert by_code["clenow_momentum"].cagr == Decimal("0.0420000000")


async def test_append_champion_and_latest_champions_returns_the_newest_per_slot(
    db_session: AsyncSession,
) -> None:
    await upsert_strategies(db_session, [_strategy_row()], clock=CLOCK)
    backtest_id = await upsert_backtest(db_session, _backtest_row(), clock=CLOCK)
    await db_session.commit()

    await append_champion(
        db_session,
        horizon="positional",
        ranking="default",
        strategy_code="nifty200_mom30",
        since=date(2026, 1, 2),
        decided_at=datetime(2026, 1, 2, 6, 30, tzinfo=UTC),
        basis="walk_forward",
        backtest_id=backtest_id,
        rationale={"reason": "best_cagr"},
    )
    await append_champion(
        db_session,
        horizon="positional",
        ranking="default",
        strategy_code=None,
        since=None,
        decided_at=datetime(2026, 7, 1, 6, 30, tzinfo=UTC),
        basis="walk_forward",
        backtest_id=None,
        rationale={"reason": "no_eligible_entrant"},
    )
    await db_session.commit()

    latest = await latest_champions(db_session)
    assert len(latest) == 1
    row = latest[0]
    assert row.horizon == "positional"
    assert row.ranking == "default"
    assert row.strategy_code is None
    assert row.since is None
    assert row.rationale == {"reason": "no_eligible_entrant"}


async def test_insert_signals_and_pending_signals_filters_by_fill_date_and_status(
    db_session: AsyncSession,
) -> None:
    portfolio_id = await _portfolio(db_session)
    instrument_a = await _instrument(db_session, "INE000A01001", "AAA")
    instrument_b = await _instrument(db_session, "INE000A01002", "BBB")
    await db_session.commit()

    rows = [
        ModelSignalRow(
            portfolio_id=portfolio_id,
            signal_date=date(2026, 12, 7),
            fill_date=date(2026, 12, 8),
            instrument_id=instrument_a,
            side="buy",
            qty=Decimal("10"),
            whole_position=False,
            reason="ENTRY",
            status="pending",
        ),
        ModelSignalRow(
            portfolio_id=portfolio_id,
            signal_date=date(2026, 12, 7),
            fill_date=date(2026, 12, 8),
            instrument_id=instrument_b,
            side="buy",
            qty=None,
            whole_position=False,
            reason="BELOW_ONE_SHARE",
            status="declined",
            decline_reason="BELOW_ONE_SHARE",
            held_at_decline=Decimal("0"),
        ),
    ]
    count = await insert_signals(db_session, rows, clock=CLOCK)
    await db_session.commit()
    assert count == 2

    pending = await pending_signals(db_session, portfolio_id, date(2026, 12, 8))
    assert len(pending) == 1
    assert pending[0].instrument_id == instrument_a
    assert pending[0].status == "pending"


async def test_resolve_signal_marks_filled_and_records_the_order(
    db_session: AsyncSession,
) -> None:
    portfolio_id = await _portfolio(db_session)
    instrument_id = await _instrument(db_session, "INE000A01003", "CCC")
    await db_session.commit()

    await insert_signals(
        db_session,
        [
            ModelSignalRow(
                portfolio_id=portfolio_id,
                signal_date=date(2026, 12, 7),
                fill_date=date(2026, 12, 8),
                instrument_id=instrument_id,
                side="buy",
                qty=Decimal("10"),
                whole_position=False,
                reason="ENTRY",
                status="pending",
            )
        ],
        clock=CLOCK,
    )
    await db_session.commit()

    [pending] = await pending_signals(db_session, portfolio_id, date(2026, 12, 8))
    order_id = await _order(db_session, portfolio_id, instrument_id)
    resolved_at = datetime(2026, 12, 8, 9, 17, tzinfo=UTC)
    await resolve_signal(db_session, pending.id, order_id=order_id, resolved_at=resolved_at)
    await db_session.commit()

    assert await pending_signals(db_session, portfolio_id, date(2026, 12, 8)) == []
    row = (
        await db_session.execute(
            text("SELECT status, order_id, resolved_at FROM model_signals WHERE id = :id"),
            {"id": pending.id},
        )
    ).one()
    assert row.status == "filled"
    assert row.order_id == order_id
    assert row.resolved_at == resolved_at


async def test_last_run_session_is_none_then_the_latest_after_record_run(
    db_session: AsyncSession,
) -> None:
    portfolio_id = await _portfolio(db_session)
    await db_session.commit()

    assert await last_run_session(db_session, portfolio_id) is None

    await record_run(
        db_session,
        portfolio_id,
        date(2026, 12, 7),
        filled=1,
        declined=0,
        signalled=1,
        snapshot=True,
        completed_at=CLOCK.now(),
    )
    await record_run(
        db_session,
        portfolio_id,
        date(2026, 12, 8),
        filled=0,
        declined=1,
        signalled=0,
        snapshot=True,
        completed_at=CLOCK.now(),
    )
    await db_session.commit()

    assert await last_run_session(db_session, portfolio_id) == date(2026, 12, 8)


async def test_record_run_twice_for_the_same_session_raises(db_session: AsyncSession) -> None:
    portfolio_id = await _portfolio(db_session)
    await db_session.commit()

    await record_run(
        db_session,
        portfolio_id,
        date(2026, 12, 7),
        filled=1,
        declined=0,
        signalled=1,
        snapshot=True,
        completed_at=CLOCK.now(),
    )
    await db_session.commit()

    with pytest.raises(IntegrityError, match="pk_arena_model_runs"):
        await record_run(
            db_session,
            portfolio_id,
            date(2026, 12, 7),
            filled=1,
            declined=0,
            signalled=1,
            snapshot=True,
            completed_at=CLOCK.now(),
        )
    await db_session.rollback()


# ------------------------------------------- Task 6 (Task 4 review F6) --


async def _signal(
    db: AsyncSession,
    portfolio_id: int,
    instrument_id: int,
    *,
    signal_date: date = date(2026, 12, 7),
    status: str = "pending",
    side: str = "buy",
) -> None:
    await insert_signals(
        db,
        [
            ModelSignalRow(
                portfolio_id=portfolio_id,
                signal_date=signal_date,
                fill_date=date(2026, 12, 8),
                instrument_id=instrument_id,
                side=side,
                qty=Decimal("10"),
                whole_position=False,
                reason="entry",
                status=status,
                reference_close=Decimal("100.0000"),
                dont_chase_limit=Decimal("102.0000"),
                decline_reason="below_one_share" if status == "declined" else None,
                held_at_decline=Decimal("0") if status == "declined" else None,
            )
        ],
        clock=CLOCK,
    )


async def test_outstanding_signals_are_pending_ones_signalled_before_the_session(
    db_session: AsyncSession,
) -> None:
    """T6-R3: the runner fills every pending signal signalled on an earlier
    session, whatever `fill_date` the calendar guessed. A same-day signal,
    a later one, a declined one and another portfolio's are all excluded."""
    pf = await _portfolio(db_session)
    other = await _portfolio(db_session, strategy_code="lowvol50")
    a = await _instrument(db_session, "INE000T6A001", "T6A")
    b = await _instrument(db_session, "INE000T6B001", "T6B")
    c = await _instrument(db_session, "INE000T6C001", "T6C")
    await _signal(db_session, pf, b, signal_date=date(2026, 12, 4))
    await _signal(db_session, pf, a, signal_date=date(2026, 12, 7))
    await _signal(db_session, pf, c, signal_date=date(2026, 12, 8))  # same session: not yet
    await _signal(db_session, pf, c, signal_date=date(2026, 12, 3), status="declined")
    await _signal(db_session, other, a, signal_date=date(2026, 12, 7))
    await db_session.commit()

    found = await outstanding_signals(db_session, pf, before=date(2026, 12, 8))
    assert [(s.instrument_id, s.signal_date) for s in found] == [
        (a, date(2026, 12, 7)),
        (b, date(2026, 12, 4)),
    ]


async def test_resolve_signal_records_the_open_and_refuses_a_second_resolve(
    db_session: AsyncSession,
) -> None:
    """F6: `resolve_signal` sets `reference_open` (R-J) and the real fill
    date, and a second resolve of a `filled` row raises rather than
    silently overwriting its `order_id`."""
    pf = await _portfolio(db_session)
    inst = await _instrument(db_session, "INE000T6D001", "T6D")
    await _signal(db_session, pf, inst)
    first = await _order(db_session, pf, inst)
    second = await _order(db_session, pf, inst)
    await db_session.commit()
    [row] = await outstanding_signals(db_session, pf, before=date(2026, 12, 9))
    signal_id = row.id
    at = datetime(2026, 12, 9, 3, 45, tzinfo=UTC)
    await resolve_signal(
        db_session,
        signal_id,
        order_id=first,
        resolved_at=at,
        reference_open=Decimal("101.5000"),
        fill_date=date(2026, 12, 9),
    )
    await db_session.commit()
    stored = (
        await db_session.execute(
            text(
                "SELECT status, order_id, reference_open, fill_date FROM model_signals "
                "WHERE id = :id"
            ),
            {"id": signal_id},
        )
    ).one()
    assert tuple(stored) == ("filled", first, Decimal("101.5000"), date(2026, 12, 9))

    with pytest.raises(SignalNotPending):
        await resolve_signal(db_session, signal_id, order_id=second, resolved_at=at)
    await db_session.rollback()
    order_id = await db_session.scalar(
        text("SELECT order_id FROM model_signals WHERE id = :id"), {"id": signal_id}
    )
    assert order_id == first


async def test_decline_signal_records_the_refusal_without_an_order(
    db_session: AsyncSession,
) -> None:
    """R-H/§5.6: a fill-time refusal moves `pending -> declined` with its
    reason, the quantity it wanted and the holding at refusal, and no
    `order_id`. A second decline of the same row is refused (F6)."""
    pf = await _portfolio(db_session)
    inst = await _instrument(db_session, "INE000T6E001", "T6E")
    await _signal(db_session, pf, inst)
    await db_session.commit()
    [row] = await outstanding_signals(db_session, pf, before=date(2026, 12, 9))
    at = datetime(2026, 12, 9, 3, 45, tzinfo=UTC)
    await decline_signal(
        db_session,
        row.id,
        reason="dont_chase",
        held=Decimal("4"),
        qty=Decimal("10"),
        fill_date=date(2026, 12, 9),
        resolved_at=at,
        reference_open=Decimal("104.0000"),
    )
    await db_session.commit()
    stored = (
        await db_session.execute(
            text(
                "SELECT status, decline_reason, held_at_decline, qty, order_id, fill_date "
                "FROM model_signals WHERE id = :id"
            ),
            {"id": row.id},
        )
    ).one()
    assert tuple(stored) == (
        "declined",
        "dont_chase",
        Decimal("4.00000000"),
        Decimal("10.00000000"),
        None,
        date(2026, 12, 9),
    )
    with pytest.raises(SignalNotPending):
        await decline_signal(
            db_session,
            row.id,
            reason="cash",
            held=Decimal("0"),
            qty=Decimal("10"),
            fill_date=date(2026, 12, 9),
            resolved_at=at,
        )
    await db_session.rollback()


async def test_amend_pending_signal_rescales_and_repoints(db_session: AsyncSession) -> None:
    """R-H between signal and fill: a 1:5 split (factor 0.2) divides the
    quantity and multiplies the prices; a succession re-points the row."""
    pf = await _portfolio(db_session)
    old = await _instrument(db_session, "INE000T6F001", "T6F")
    new = await _instrument(db_session, "INE000T6F002", "T6FN")
    await _signal(db_session, pf, old)
    await db_session.commit()
    [row] = await outstanding_signals(db_session, pf, before=date(2026, 12, 9))
    await amend_pending_signal(
        db_session,
        row,
        instrument_id=new,
        qty=Decimal("50"),
        reference_close=Decimal("20.0000"),
        dont_chase_limit=Decimal("20.4000"),
    )
    await db_session.commit()
    stored = (
        await db_session.execute(
            text(
                "SELECT instrument_id, qty, reference_close, dont_chase_limit, status "
                "FROM model_signals WHERE id = :id"
            ),
            {"id": row.id},
        )
    ).one()
    assert tuple(stored) == (
        new,
        Decimal("50.00000000"),
        Decimal("20.0000"),
        Decimal("20.4000"),
        "pending",
    )


async def test_amend_refuses_a_repoint_onto_a_listing_already_signalled_that_day(
    db_session: AsyncSession,
) -> None:
    """F6: a re-point that would collide with
    `uq_model_signals_portfolio_signal_instrument` is refused by name."""
    pf = await _portfolio(db_session)
    old = await _instrument(db_session, "INE000T6G001", "T6G")
    new = await _instrument(db_session, "INE000T6G002", "T6GN")
    await _signal(db_session, pf, old)
    await _signal(db_session, pf, new)
    await db_session.commit()
    rows = await outstanding_signals(db_session, pf, before=date(2026, 12, 9))
    row = next(r for r in rows if r.instrument_id == old)
    with pytest.raises(SignalNotPending, match="already names it"):
        await amend_pending_signal(
            db_session,
            row,
            instrument_id=new,
            qty=Decimal("10"),
            reference_close=None,
            dont_chase_limit=None,
        )
    await db_session.rollback()


async def test_amend_refuses_a_signal_that_is_no_longer_pending(
    db_session: AsyncSession,
) -> None:
    pf = await _portfolio(db_session)
    inst = await _instrument(db_session, "INE000T6H001", "T6H")
    await _signal(db_session, pf, inst, status="declined")
    await db_session.commit()
    row = (
        await db_session.scalars(
            text("SELECT id FROM model_signals WHERE portfolio_id = :p"), {"p": pf}
        )
    ).one()
    from paperbull.recommendations.arena.models import ModelSignal

    signal = await db_session.get(ModelSignal, row)
    assert signal is not None
    with pytest.raises(SignalNotPending):
        await amend_pending_signal(
            db_session,
            signal,
            instrument_id=inst,
            qty=Decimal("5"),
            reference_close=None,
            dont_chase_limit=None,
        )
    await db_session.rollback()
