"""Champion evaluation (M3e Task 7; R-E, R-F, §5.7).

Every entrant here is a registry `EntrantSpec` whose strategy class states
its own horizon, and every backtest is a stored `strategy_backtests` row:
the evaluation reads the database, as the monthly job and the CLI do.
Figures are literals; a live-weighted CAGR is the hand mean of two.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.config import Settings
from paperbull.market_data.series.keys import NIFTY_50
from paperbull.market_data.series.models import MarketSeriesPoint
from paperbull.platform.clock import FakeClock
from paperbull.recommendations.arena.champions import (
    ChampionRow,
    RankingWindowUnset,
    contenders,
    evaluate,
)
from paperbull.recommendations.arena.models import StrategyChampion
from paperbull.recommendations.arena.registry import ENTRANTS, EntrantSpec
from paperbull.recommendations.arena.repository import (
    BacktestRow,
    StrategyRow,
    append_champion,
    upsert_backtest,
    upsert_strategies,
)
from paperbull.research.strategy import Horizon, RebalanceSchedule, TargetPosition
from paperbull.trading.models import Portfolio, PortfolioSnapshot
from tests.conftest import PgUrls
from tests.recommendations.arena_fixtures import ist
from tests.recommendations.test_live import _booked

START = date(2022, 1, 3)
END = date(2026, 12, 9)
#: 2026-12-10 12:00 IST.
CLOCK = FakeClock(datetime(2026, 12, 10, 6, 30, tzinfo=UTC))
WINDOW_2022 = Settings(_env_file=None, arena_ranking_window="2022")  # type: ignore[call-arg]
BENCHMARK = next(spec for spec in ENTRANTS if spec.code == "nifty50_bh")


class _Fixed:
    """A strategy that states its horizon and never runs here."""

    def __init__(self, code: str, horizon: Horizon) -> None:
        self.code = code
        self.horizon = horizon
        self.rebalance = RebalanceSchedule.MONTHLY

    async def select(self, as_of: date, data: object) -> list[TargetPosition]:
        return []


def _spec(code: str, horizon: Horizon) -> EntrantSpec:
    return EntrantSpec(
        code=code,
        name=code,
        description="test",
        factory=lambda: _Fixed(code, horizon),
        is_benchmark=False,
        needs_mood=False,
    )


async def _store(
    db: AsyncSession,
    code: str,
    *,
    cagr: str,
    drawdown: str = "0.10",
    turnover: str = "1.0",
    final_selection_empty: bool = False,
    stored_horizon: str = "positional",
    oos_start: date = START,
    oos_end: date = END,
    enabled: bool = True,
) -> int:
    await upsert_strategies(
        db,
        [
            StrategyRow(
                code=code,
                name=code,
                horizon=stored_horizon,
                rebalance="monthly",
                description="test",
                is_ml=False,
                enabled=enabled,
            )
        ],
        clock=CLOCK,
    )
    zero = Decimal("0")
    return await upsert_backtest(
        db,
        BacktestRow(
            strategy_code=code,
            window_kind="oos",
            data_snapshot_date=oos_end,
            oos_start=oos_start,
            oos_end=oos_end,
            cagr=Decimal(cagr),
            max_drawdown=Decimal(drawdown),
            recovery_days=10,
            recovered=True,
            volatility=zero,
            sharpe=zero,
            hit_rate=zero,
            avg_win=zero,
            avg_loss=zero,
            turnover=Decimal(turnover),
            cost_drag=zero,
            trades=0,
            final_selection_empty=final_selection_empty,
            calendar_returns=[],
            declines=[],
            equity_curve=[(oos_start, Decimal("1000000.00"))],
        ),
        clock=CLOCK,
    )


def _slot(rows: list[ChampionRow], horizon: str, ranking: str = "default") -> ChampionRow:
    return next(r for r in rows if r.horizon == horizon and r.ranking == ranking)


async def _launch_flat(db: AsyncSession, code: str, first: date, last: date) -> int:
    """A model portfolio booked on two sessions, flat at ₹10L: live CAGR 0.0
    and drawdown 0.0, so a live-weighted CAGR is half the backtest's."""
    portfolio = Portfolio(
        user_id=None,
        kind="model",
        strategy_code=code,
        name=code,
        starting_capital=Decimal("1000000.00"),
        status="active",
        created_at=ist(first, 10, 0),
    )
    db.add(portfolio)
    await db.flush()
    for day in (first, last):
        db.add(
            PortfolioSnapshot(
                portfolio_id=portfolio.id,
                snapshot_date=day,
                total_value=Decimal("1000000.00"),
                cash=Decimal("1000000.00"),
                invested=Decimal(0),
                realised_pnl=Decimal(0),
                unrealised_pnl=Decimal(0),
            )
        )
    await db.flush()
    await _booked(db, portfolio.id, first, last)
    return portfolio.id


# --------------------------------------------------------------- the slot --


async def test_the_champion_reads_its_horizon_from_the_strategy_through_the_registry(
    db_session: AsyncSession,
) -> None:
    """The stored `strategies.horizon` says positional; the strategy class
    says long-term. The class wins (M3c deferred: "`Entrant.horizon` is
    supplied by the caller")."""
    await _store(db_session, "drifter", cagr="0.10", stored_horizon="positional")
    entrants = [_spec("drifter", Horizon.LONG_TERM)]

    rows = await evaluate(
        db_session, CLOCK, basis="walk_forward", write=False, settings=WINDOW_2022,
        entrants=entrants,
    )  # fmt: skip

    assert _slot(rows, "long_term").strategy_code == "drifter"
    assert _slot(rows, "positional").strategy_code is None


async def test_swing_is_a_null_code_row_with_its_reason(db_session: AsyncSession) -> None:
    await _store(db_session, "pos", cagr="0.10")

    rows = await evaluate(
        db_session, CLOCK, basis="walk_forward", write=True, settings=WINDOW_2022,
        entrants=[_spec("pos", Horizon.POSITIONAL)],
    )  # fmt: skip

    for ranking in ("default", "max_return"):
        swing = _slot(rows, "swing", ranking)
        assert (swing.strategy_code, swing.since, swing.backtest_id) == (None, None, None)
        assert swing.rationale == {
            "reason": "no entrant in the swing slot (Ruling 60: Swing has no entrant until M4)",
            "basis": "walk_forward",
        }
    stored = await db_session.scalar(
        select(func.count())
        .select_from(StrategyChampion)
        .where(StrategyChampion.horizon == "swing", StrategyChampion.strategy_code.is_(None))
    )
    assert stored == 2
    assert await db_session.scalar(select(func.count()).select_from(StrategyChampion)) == 6


async def test_a_default_view_with_nobody_inside_the_limit_is_a_null_row(
    db_session: AsyncSession,
) -> None:
    await _store(db_session, "wild", cagr="0.30", drawdown="0.40")

    rows = await evaluate(
        db_session, CLOCK, basis="walk_forward", write=False, settings=WINDOW_2022,
        entrants=[_spec("wild", Horizon.POSITIONAL)],
    )  # fmt: skip

    assert _slot(rows, "positional").rationale["reason"] == (
        "no positional entrant within the 25% drawdown limit (default view)"
    )
    max_return = _slot(rows, "positional", "max_return")
    assert max_return.strategy_code == "wild"
    assert max_return.rationale["constraint_met"] == "false"


# ------------------------------------------------- incumbent and `since` --


async def test_the_incumbent_is_the_latest_stored_row_and_hysteresis_defends_it(
    db_session: AsyncSession,
) -> None:
    """A leads B by half a point, under §5.7's one-point hysteresis. The
    history holds A first and B later: the latest row (B) is the incumbent,
    so B is retained and keeps its `since`."""
    await _store(db_session, "aaa", cagr="0.105")
    await _store(db_session, "bbb", cagr="0.100")
    for code, decided, since in (
        ("aaa", datetime(2026, 1, 2, tzinfo=UTC), date(2026, 1, 2)),
        ("bbb", datetime(2026, 6, 2, tzinfo=UTC), date(2026, 6, 2)),
    ):
        await append_champion(
            db_session, horizon="positional", ranking="default", strategy_code=code,
            since=since, decided_at=decided, basis="walk_forward", backtest_id=None,
            rationale={},
        )  # fmt: skip
    entrants = [_spec("aaa", Horizon.POSITIONAL), _spec("bbb", Horizon.POSITIONAL)]

    rows = await evaluate(
        db_session, CLOCK, basis="live_monthly", write=False, settings=WINDOW_2022,
        entrants=entrants,
    )  # fmt: skip

    default = _slot(rows, "positional")
    assert default.strategy_code == "bbb"
    assert default.since == date(2026, 6, 2)
    assert default.rationale["incumbent_retained"] == "true"
    # The max-return view has no history: the leader wins outright, since today.
    max_return = _slot(rows, "positional", "max_return")
    assert (max_return.strategy_code, max_return.since) == ("aaa", date(2026, 12, 10))


async def test_since_carries_forward_on_the_same_code_and_resets_on_a_change(
    db_session: AsyncSession,
) -> None:
    await _store(db_session, "aaa", cagr="0.10")
    await _store(db_session, "bbb", cagr="0.095")
    entrants = [_spec("aaa", Horizon.POSITIONAL), _spec("bbb", Horizon.POSITIONAL)]

    async def run(on: datetime) -> ChampionRow:
        rows = await evaluate(
            db_session, FakeClock(on), basis="live_monthly", write=True, settings=WINDOW_2022,
            entrants=entrants,
        )  # fmt: skip
        return _slot(rows, "positional")

    first = await run(datetime(2027, 1, 2, 1, 0, tzinfo=UTC))
    assert (first.strategy_code, first.since) == ("aaa", date(2027, 1, 2))
    second = await run(datetime(2027, 2, 2, 1, 0, tzinfo=UTC))
    assert (second.strategy_code, second.since) == ("aaa", date(2027, 1, 2))

    await _store(db_session, "bbb", cagr="0.11")  # leads by exactly one point
    third = await run(datetime(2027, 3, 2, 1, 0, tzinfo=UTC))
    assert (third.strategy_code, third.since) == ("bbb", date(2027, 3, 2))
    assert third.rationale["incumbent_retained"] == "false"


# --------------------------------------------------------------- benchmark --


async def test_the_benchmark_is_never_champion_even_with_a_live_row(
    db_session: AsyncSession,
) -> None:
    """`nifty50_bh` has the best backtest in the long-term slot (its class
    says `LONG_TERM`) and a twelve-month live row (Nifty 100 -> 101 over one
    session pair, annualised to a huge CAGR). Only `BENCHMARK_CODES` keeps it
    out. `steady` is champion, live-weighted: (0.08 + 0.0) / 2."""
    await _store(db_session, "nifty50_bh", cagr="0.20", stored_horizon="benchmark")
    await _store(db_session, "steady", cagr="0.08", stored_horizon="long_term")
    first, last = date(2026, 1, 5), date(2027, 1, 5)
    await _launch_flat(db_session, "steady", first, last)
    for day, value in ((first, "100.00"), (last, "101.00")):
        db_session.add(
            MarketSeriesPoint(
                series_key=NIFTY_50, trade_date=day, value=Decimal(value), source="test",
                updated_at=datetime(2026, 1, 1, tzinfo=UTC),
            )
        )  # fmt: skip
    await db_session.flush()
    entrants = [BENCHMARK, _spec("steady", Horizon.LONG_TERM)]

    field = {c.entrant.code: c for c in await contenders(
        db_session, window_start=START, entrants=entrants
    )}  # fmt: skip
    # The benchmark really reaches the live path, in the long-term slot.
    assert field["nifty50_bh"].entrant.horizon == Horizon.LONG_TERM
    assert field["nifty50_bh"].entrant.live_months == 12
    assert field["nifty50_bh"].entrant.live is not None

    rows = await evaluate(
        db_session, CLOCK, basis="live_monthly", write=False, settings=WINDOW_2022,
        entrants=entrants,
    )  # fmt: skip

    for ranking in ("default", "max_return"):
        row = _slot(rows, "long_term", ranking)
        assert row.strategy_code == "steady"
        assert row.rationale["cagr"] == "0.0400000000"
        assert row.rationale["live_weighted"] == "true"
        assert row.rationale["live_months"] == "12"


@pytest.mark.parametrize(
    ("last", "weighted", "cagr"),
    [(date(2027, 1, 4), "false", "0.0800000000"), (date(2027, 1, 5), "true", "0.0400000000")],
)
async def test_live_weighting_starts_at_twelve_whole_months(
    db_session: AsyncSession, last: date, weighted: str, cagr: str
) -> None:
    await _store(db_session, "steady", cagr="0.08", stored_horizon="long_term")
    await _launch_flat(db_session, "steady", date(2026, 1, 5), last)

    rows = await evaluate(
        db_session, CLOCK, basis="live_monthly", write=False, settings=WINDOW_2022,
        entrants=[_spec("steady", Horizon.LONG_TERM)],
    )  # fmt: skip

    row = _slot(rows, "long_term")
    assert (row.rationale["live_weighted"], row.rationale["cagr"]) == (weighted, cagr)


# ---------------------------------------------------- a cash-sitting champion --


async def test_a_cash_sitting_champion_is_stored_with_traded_false_and_holds_cash_true(
    db_session: AsyncSession,
) -> None:
    """R-F: a cash-sitter (turnover 0, empty final selection, CAGR 0) beats a
    traded entrant at -5 %, and is stored saying so. Every rationale value
    is a string."""
    sitter_id = await _store(
        db_session, "sitter", cagr="0", drawdown="0", turnover="0", final_selection_empty=True
    )
    await _store(db_session, "loser", cagr="-0.05", drawdown="0.20", turnover="2.0")
    entrants = [_spec("sitter", Horizon.POSITIONAL), _spec("loser", Horizon.POSITIONAL)]

    await evaluate(
        db_session, CLOCK, basis="walk_forward", write=True, settings=WINDOW_2022,
        entrants=entrants,
    )  # fmt: skip

    stored = await db_session.scalar(
        select(StrategyChampion).where(
            StrategyChampion.horizon == "positional", StrategyChampion.ranking == "default"
        )
    )
    assert stored is not None
    assert (stored.strategy_code, stored.since, stored.basis, stored.backtest_id) == (
        "sitter", date(2026, 12, 10), "walk_forward", sitter_id,
    )  # fmt: skip
    assert stored.rationale == {
        "cagr": "0.0000000000",
        "effective_drawdown": "0.0000000000",
        "constraint_met": "true",
        "incumbent_retained": "false",
        "live_weighted": "false",
        "traded": "false",
        "holds_cash": "true",
        "basis": "walk_forward",
        "backtest_id": str(sitter_id),
        "live_months": "0",
        "window_start": "2022-01-03",
    }


async def test_a_launched_champion_reads_holds_cash_from_its_book_not_its_backtest(
    db_session: AsyncSession,
) -> None:
    """The backtest's last selection was empty, but the live book has booked
    sessions: `holds_cash` is the book's (no holding, no pending buy: true)
    -- and before launch the backtest's word stands (the test above)."""
    await _store(db_session, "steady", cagr="0.08", stored_horizon="long_term",
                 final_selection_empty=False)  # fmt: skip
    await _launch_flat(db_session, "steady", date(2026, 11, 2), date(2026, 12, 9))

    rows = await evaluate(
        db_session, CLOCK, basis="live_monthly", write=False, settings=WINDOW_2022,
        entrants=[_spec("steady", Horizon.LONG_TERM)],
    )  # fmt: skip

    assert _slot(rows, "long_term").rationale["holds_cash"] == "true"


# ------------------------------------------------------- window and refusal --


async def test_the_write_refuses_while_the_ranking_window_is_unset(
    db_session: AsyncSession,
) -> None:
    await _store(db_session, "pos", cagr="0.10")
    unset = Settings(_env_file=None, arena_ranking_window=None)  # type: ignore[call-arg]
    entrants = [_spec("pos", Horizon.POSITIONAL)]

    with pytest.raises(RankingWindowUnset, match="arena_ranking_window is unset"):
        await evaluate(
            db_session, CLOCK, basis="walk_forward", write=True, settings=unset,
            entrants=entrants,
        )  # fmt: skip
    assert await db_session.scalar(select(func.count()).select_from(StrategyChampion)) == 0

    # The dry run still answers, on whatever `oos` rows are stored.
    rows = await evaluate(
        db_session, CLOCK, basis="walk_forward", write=False, settings=unset, entrants=entrants
    )
    assert _slot(rows, "positional").strategy_code == "pos"


async def test_only_the_ranking_windows_backtest_is_read(db_session: AsyncSession) -> None:
    """A later `oos` row from a 2018 window (left by a switched setting) has
    the better CAGR and the later end; the 2022 window's row is the one read."""
    chosen = await _store(db_session, "pos", cagr="0.05")
    await _store(db_session, "pos", cagr="0.20", oos_start=date(2018, 1, 1),
                 oos_end=date(2026, 12, 10))  # fmt: skip

    rows = await evaluate(
        db_session, CLOCK, basis="walk_forward", write=False, settings=WINDOW_2022,
        entrants=[_spec("pos", Horizon.POSITIONAL)],
    )  # fmt: skip

    row = _slot(rows, "positional")
    assert (row.backtest_id, row.rationale["cagr"]) == (chosen, "0.0500000000")


async def test_a_dry_run_writes_nothing_and_a_disabled_strategy_does_not_stand(
    db_session: AsyncSession,
) -> None:
    await _store(db_session, "pos", cagr="0.10")
    await _store(db_session, "off", cagr="0.50", enabled=False)
    entrants = [_spec("pos", Horizon.POSITIONAL), _spec("off", Horizon.POSITIONAL)]

    rows = await evaluate(
        db_session, CLOCK, basis="walk_forward", write=False, settings=WINDOW_2022,
        entrants=entrants,
    )  # fmt: skip

    assert _slot(rows, "positional").strategy_code == "pos"
    assert await db_session.scalar(select(func.count()).select_from(StrategyChampion)) == 0


async def test_an_unknown_basis_is_refused(db_session: AsyncSession) -> None:
    with pytest.raises(ValueError, match="basis"):
        await evaluate(db_session, CLOCK, basis="weekly", write=False, settings=WINDOW_2022)


# --------------------------------------------------------------------- CLI --


async def test_the_cli_dry_run_prints_and_writes_nothing_and_write_commits(
    pg_urls: PgUrls,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`make arena-champions` is the controller's O3 path. `evaluate` only
    flushes (T4-R1), so the CLI's own commit is what makes `WRITE=1` stick:
    the rows are read back here on another connection."""
    from paperbull.recommendations.arena import champions as module

    await _store(db_session, "nifty200_mom30", cagr="0.10", drawdown="0.30")
    await _store(db_session, "clenow_momentum", cagr="0.0125", drawdown="0.17")
    await db_session.commit()
    monkeypatch.setattr(
        module,
        "get_settings",
        lambda: Settings(database_url=pg_urls.async_url, arena_ranking_window="2022"),
    )

    await module._main(write=False, basis="walk_forward")
    dry = capsys.readouterr().out
    assert "positional default    -> clenow_momentum" in dry
    assert "positional max_return -> nifty200_mom30" in dry
    assert "dry run (READ ONLY)" in dry
    assert await db_session.scalar(select(func.count()).select_from(StrategyChampion)) == 0

    await module._main(write=True, basis="walk_forward")
    assert "dry run" not in capsys.readouterr().out
    await db_session.rollback()  # a fresh snapshot of the committed rows
    assert await db_session.scalar(select(func.count()).select_from(StrategyChampion)) == 6
