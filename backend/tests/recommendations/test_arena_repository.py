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
    StrategyRow,
    append_champion,
    insert_signals,
    last_run_session,
    latest_backtests,
    latest_champions,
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
