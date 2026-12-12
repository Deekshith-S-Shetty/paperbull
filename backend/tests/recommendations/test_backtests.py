"""The backtest cycle (M3e Task 5): `_window_start`, `_strategy_row`,

`_summarise_declines`, `_calendar_returns_json`, `_round_curve`,
`_SelectSpy`, `_ensure_write_is_safe`, `_run_one` and `run_cycle`'s own
orchestration.

`run_cycle` itself is tested against a monkeypatched `ENTRANTS` tuple of
two trivial fake strategies (always selecting nothing) plus the real
`nifty50_bh` spec -- the per-entrant *figures* (clenow's regime gate,
lowvol's ranking, ...) are already pinned in `tests/research/`; this file's
job is the cycle's own shape: two windows, the mood skip, idempotence, the
read-only simulation transactions, and what gets written.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from paperbull.config import Settings
from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.series.keys import NIFTY_50
from paperbull.market_data.series.models import MarketSeriesPoint
from paperbull.platform.clock import FakeClock
from paperbull.recommendations.arena import backtests as backtests_module
from paperbull.recommendations.arena.backtests import (
    CycleReport,
    _ensure_write_is_safe,
    _round_curve,
    _run_one,
    _SelectSpy,
    _strategy_row,
    _summarise_declines,
    _window_start,
    latest_session,
    run_cycle,
)
from paperbull.recommendations.arena.registry import ENTRANTS as REGISTRY_ENTRANTS
from paperbull.recommendations.arena.registry import EntrantSpec
from paperbull.research.backtest import Decline
from paperbull.research.strategy import Horizon, RebalanceSchedule, TargetPosition
from paperbull.trading.charges import ChargeRates

NOW = datetime(2026, 12, 9, 2, 0, tzinfo=UTC)
CLOCK = FakeClock(NOW)

RATES = ChargeRates(
    brokerage_pct=Decimal("0"),
    brokerage_flat=Decimal("0"),
    stt_pct=Decimal("0.001"),
    exchange_txn_pct=Decimal("0.0000297"),
    ipft_pct=Decimal("0.000001"),
    sebi_pct=Decimal("0.000001"),
    stamp_duty_pct=Decimal("0.00015"),
    gst_pct=Decimal("0.18"),
    dp_charge=Decimal("15.34"),
)

BENCHMARK_SPEC = next(spec for spec in REGISTRY_ENTRANTS if spec.code == "nifty50_bh")


class _EmptyStrategy:
    """A strategy that never selects anything -- a deterministic cash
    sitter, used only to exercise `run_cycle`'s own orchestration (never to
    stand in for a real entrant's figures)."""

    def __init__(self, code: str, horizon: Horizon, rebalance: RebalanceSchedule) -> None:
        self.code = code
        self.horizon = horizon
        self.rebalance = rebalance

    async def select(self, as_of: date, data: object) -> list[TargetPosition]:
        return []


def _fake_entrants() -> tuple[EntrantSpec, ...]:
    return (
        EntrantSpec(
            code="fake_a",
            name="Fake A",
            description="always cash",
            factory=lambda: _EmptyStrategy("fake_a", Horizon.SWING, RebalanceSchedule.WEEKLY),
            is_benchmark=False,
            needs_mood=False,
        ),
        EntrantSpec(
            code="fake_mood",
            name="Fake Mood",
            description="always cash, but needs mood",
            factory=lambda: _EmptyStrategy(
                "fake_mood", Horizon.POSITIONAL, RebalanceSchedule.WEEKLY
            ),
            is_benchmark=False,
            needs_mood=True,
        ),
        BENCHMARK_SPEC,
    )


async def _seed_candle(db: AsyncSession, instrument_id: int, day: date) -> None:
    price = Decimal("100.0000")
    db.add(
        CandleDaily(
            instrument_id=instrument_id,
            trade_date=day,
            open=price,
            high=price,
            low=price,
            close=price,
            prev_close=price,
            volume=1000,
            turnover=price * 1000,
            source="test",
        )
    )
    await db.flush()


async def _seed_nifty_point(db: AsyncSession, day: date, value: str) -> None:
    db.add(
        MarketSeriesPoint(
            series_key=NIFTY_50,
            trade_date=day,
            value=Decimal(value),
            source="test",
            updated_at=NOW,
        )
    )
    await db.flush()


_instrument_seq = iter(range(1, 10_000))


async def _make_instrument(db: AsyncSession) -> int:
    n = next(_instrument_seq)
    inst = Instrument(
        isin=f"INE{n:06d}TST",
        symbol=f"GHOST{n}",
        name=f"Ghost Co {n}",
        series="EQ",
        symbol_as_of=date(2020, 1, 1),
        created_at=NOW,
        updated_at=NOW,
    )
    db.add(inst)
    await db.flush()
    return inst.id


# ---------------------------------------------------------- _window_start --


def test_oos_reads_the_ranking_key_and_extended_reads_the_other_one() -> None:
    assert _window_start("oos", "2022") == date(2022, 1, 3)
    assert _window_start("extended", "2022") == date(2018, 1, 1)
    assert _window_start("oos", "2018") == date(2018, 1, 1)
    assert _window_start("extended", "2018") == date(2022, 1, 3)


# ----------------------------------------------------------- _strategy_row --


def test_strategy_row_stores_benchmark_for_the_benchmark_code() -> None:
    row = _strategy_row(BENCHMARK_SPEC)
    assert row.code == "nifty50_bh"
    assert row.horizon == "benchmark"


def test_strategy_row_stores_the_instances_own_horizon_for_a_non_benchmark() -> None:
    spec = next(s for s in REGISTRY_ENTRANTS if s.code == "clenow_momentum")
    row = _strategy_row(spec)
    assert row.horizon == "positional"
    assert row.rebalance == "weekly"
    assert row.is_ml is False
    assert row.enabled is True


# ------------------------------------------------------- _summarise_declines --


def test_declines_are_counted_by_reason_and_held_positive_not_by_quantity() -> None:
    declines = (
        Decline(
            trade_date=date(2024, 1, 1),
            instrument_id=1,
            qty=None,
            held=Decimal("0"),
            reason="no_signal_bar",
        ),
        Decline(
            trade_date=date(2024, 1, 2),
            instrument_id=2,
            qty=None,
            held=Decimal("0"),
            reason="no_signal_bar",
        ),
        Decline(
            trade_date=date(2024, 1, 3),
            instrument_id=3,
            qty=Decimal("5"),
            held=Decimal("5"),
            reason="cash",
        ),
        Decline(
            trade_date=date(2024, 1, 4),
            instrument_id=4,
            qty=Decimal("0"),
            held=Decimal("7"),
            reason="cash",
        ),
    )
    summary = _summarise_declines(declines)
    assert summary == [
        {"reason": "cash", "held_positive": True, "count": 2},
        {"reason": "no_signal_bar", "held_positive": False, "count": 2},
    ]


def test_an_empty_decline_sequence_summarises_to_an_empty_list() -> None:
    assert _summarise_declines(()) == []


# ------------------------------------------------------------- _round_curve --


def test_round_curve_rounds_half_up_to_two_decimal_places() -> None:
    curve = [
        (date(2024, 1, 1), Decimal("1000000.005")),  # rounds up under HALF_UP
        (date(2024, 1, 2), Decimal("1000000.004")),  # rounds down
        (date(2024, 1, 3), Decimal("1000000")),  # gains trailing zeros
    ]
    rounded = _round_curve(curve)
    assert [v for _d, v in rounded] == [
        Decimal("1000000.01"),
        Decimal("1000000.00"),
        Decimal("1000000.00"),
    ]
    assert all(v.as_tuple().exponent == -2 for _d, v in rounded)


# ------------------------------------------------------------- _SelectSpy --


class _Toggle:
    code = "toggle"
    horizon = Horizon.SWING
    rebalance = RebalanceSchedule.DAILY

    def __init__(self) -> None:
        self.answers: dict[date, list[TargetPosition]] = {}

    async def select(self, as_of: date, data: object) -> list[TargetPosition]:
        return self.answers.get(as_of, [])


@pytest.mark.asyncio
async def test_the_spy_forwards_to_inner_and_remembers_only_the_last_call() -> None:
    inner = _Toggle()
    non_empty = [TargetPosition(instrument_id=1, weight=Decimal("1"))]
    inner.answers = {date(2024, 1, 1): non_empty, date(2024, 1, 2): []}
    spy = _SelectSpy(inner)
    assert spy.code == "toggle"
    assert spy.horizon is Horizon.SWING
    assert spy.rebalance is RebalanceSchedule.DAILY

    first = await spy.select(date(2024, 1, 1), object())
    assert first == non_empty
    assert spy.last_selection == non_empty
    assert spy.calls == 1

    second = await spy.select(date(2024, 1, 2), object())
    assert second == []
    assert spy.last_selection == []  # the LAST call, not the first
    assert spy.calls == 2


# -------------------------------------------------------- _ensure_write_is_safe --


@pytest.mark.asyncio
async def test_ensure_write_is_safe_refuses_when_the_ranking_window_is_unset(
    db_session: AsyncSession,
) -> None:
    with pytest.raises(RuntimeError, match="ranking window"):
        await _ensure_write_is_safe(db_session, Settings(_env_file=None, arena_ranking_window=None))


@pytest.mark.asyncio
async def test_ensure_write_is_safe_refuses_below_migration_0022(db_session: AsyncSession) -> None:
    # Never committed: the test's own session sees this uncommitted write
    # (read-your-own-writes), and the session is torn down without commit,
    # so the shared testcontainer's real alembic_version is untouched.
    await db_session.execute(text("UPDATE alembic_version SET version_num = '0021'"))
    with pytest.raises(RuntimeError, match="0022"):
        await _ensure_write_is_safe(db_session, Settings(_env_file=None))


@pytest.mark.asyncio
async def test_ensure_write_is_safe_refuses_while_instrument_successions_is_empty(
    db_session: AsyncSession,
) -> None:
    # The testcontainer schema is at head (0023) with an empty
    # instrument_successions table -- exactly the state this refuses on.
    with pytest.raises(RuntimeError, match="instrument_successions"):
        await _ensure_write_is_safe(db_session, Settings(_env_file=None))


@pytest.mark.asyncio
async def test_ensure_write_is_safe_passes_once_every_condition_holds(
    db_session: AsyncSession,
) -> None:
    pred = await _make_instrument(db_session)
    succ = await _make_instrument(db_session)
    await db_session.execute(
        text(
            "INSERT INTO instrument_successions "
            "(predecessor_id, successor_id, effective_date, rule, status, evidence, detected_at) "
            "VALUES (:p, :s, :d, 'auto', 'active', 'test', :now)"
        ),
        {"p": pred, "s": succ, "d": date(2024, 1, 1), "now": NOW},
    )
    await _ensure_write_is_safe(db_session, Settings(_env_file=None))  # does not raise


# ------------------------------------------------------------------ _run_one --


@pytest.mark.asyncio
async def test_run_one_scores_the_benchmark_from_its_index_series_not_the_engine(
    db_session: AsyncSession,
) -> None:
    """3 Nifty 50 points, rounded on storage to 2dp (the third is seeded at
    3dp to prove the rounding, not merely restate a value already at 2dp).
    CAGR/drawdown are the same `score_curve` arithmetic `test_nifty50_bh.py`
    pins by hand; this test's own job is that `_run_one` reaches that path
    at all for a benchmark spec, with no trades and no declines."""
    await _seed_nifty_point(db_session, date(2024, 1, 1), "100.00")
    await _seed_nifty_point(db_session, date(2024, 1, 2), "110.00")
    await _seed_nifty_point(db_session, date(2024, 1, 3), "99.005")

    row = await _run_one(
        db_session,
        BENCHMARK_SPEC,
        window_kind="oos",
        start=date(2024, 1, 1),
        end=date(2024, 1, 3),
        rates=RATES,
    )
    assert row.strategy_code == "nifty50_bh"
    assert row.trades == 0
    assert row.final_selection_empty is True
    assert row.declines == []
    assert [v for _d, v in row.equity_curve] == [
        Decimal("100.00"),
        Decimal("110.00"),
        Decimal("99.01"),  # 99.005 rounds half-up to 99.01
    ]
    # Fix round F4: literals, not a tautology. Stats are computed on the
    # full-precision curve (99.005, not the stored 99.01): peak 110
    # (2024-01-02) -> trough 99.005 (2024-01-03), drawdown (110-99.005)/110
    # = 0.0999545454545... -> quantized to RATIO_SCALE (1e-10), HALF_UP.
    # It never recovers inside this 3-point window, so recovery counts the
    # 1 calendar day from the peak (01-02) to the window's last point
    # (01-03).
    assert row.max_drawdown == Decimal("0.0999545455")
    assert row.recovered is False
    assert row.recovery_days == 1


@pytest.mark.asyncio
async def test_run_one_refuses_a_benchmark_window_with_fewer_than_two_points(
    db_session: AsyncSession,
) -> None:
    await _seed_nifty_point(db_session, date(2024, 1, 1), "100.00")
    with pytest.raises(ValueError, match="fewer than two"):
        await _run_one(
            db_session,
            BENCHMARK_SPEC,
            window_kind="oos",
            start=date(2024, 1, 1),
            end=date(2024, 1, 1),
            rates=RATES,
        )


@pytest.mark.asyncio
async def test_run_one_reads_final_selection_empty_from_the_last_rebalance_only(
    db_session: AsyncSession,
) -> None:
    """A fake daily entrant selects a ghost instrument (no candle, so it is
    declined `NO_SIGNAL_BAR`) on the first day and nothing on the second --
    `final_selection_empty` must read the *second* (last) call, not "was it
    ever empty"."""
    ghost_id = await _make_instrument(db_session)
    # Give the simulation two trading days to walk -- any instrument's bar
    # makes a trading day exist; the ghost itself never gets one.
    other_id = await _make_instrument(db_session)
    await _seed_candle(db_session, other_id, date(2024, 1, 1))
    await _seed_candle(db_session, other_id, date(2024, 1, 2))

    class _GhostOnFirstDay:
        code = "ghost_entrant"
        horizon = Horizon.SWING
        rebalance = RebalanceSchedule.DAILY

        async def select(self, as_of: date, data: object) -> list[TargetPosition]:
            if as_of == date(2024, 1, 1):
                return [TargetPosition(instrument_id=ghost_id, weight=Decimal("0.5"))]
            return []

    spec = EntrantSpec(
        code="ghost_entrant",
        name="Ghost",
        description="d",
        factory=_GhostOnFirstDay,
        is_benchmark=False,
        needs_mood=False,
    )
    row = await _run_one(
        db_session,
        spec,
        window_kind="oos",
        start=date(2024, 1, 1),
        end=date(2024, 1, 2),
        rates=RATES,
    )
    assert row.final_selection_empty is True
    assert row.declines == [{"reason": "no_signal_bar", "held_positive": False, "count": 1}]


# --------------------------------------------------------------- run_cycle --


@pytest.fixture
async def _seeded_cycle(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> tuple[date, date, date]:
    """Three trading days (2026-01-05..07) for the `oos` window, reused by
    the `extended` window too (its own start, 2020-01-01, is before mood
    exists and finds no data of its own in this minimal fixture -- `_trading_days`
    just returns whatever candle dates fall in its range, which is these
    same three). `fake_mood`'s `needs_mood=True` is what must then skip it
    for `extended`, not an absence of data -- this fixture makes that the
    *only* difference between the two windows' outcome counts."""
    monkeypatch.setattr(backtests_module, "ENTRANTS", _fake_entrants())
    oos_start, extended_start, end = date(2026, 1, 5), date(2020, 1, 1), date(2026, 1, 7)
    inst = await _make_instrument(db_session)
    for day in (date(2026, 1, 5), date(2026, 1, 6), date(2026, 1, 7)):
        await _seed_candle(db_session, inst, day)
        await _seed_nifty_point(db_session, day, "100.00")
    await (
        db_session.commit()
    )  # db_sessionmaker is a separate connection; needs a commit, not a flush
    monkeypatch.setitem(backtests_module.RANKING_WINDOW_CHOICES, "2022", oos_start)
    monkeypatch.setitem(backtests_module.RANKING_WINDOW_CHOICES, "2018", extended_start)
    return oos_start, extended_start, end


@pytest.mark.asyncio
async def test_run_cycle_produces_every_entrant_window_pair_except_the_mood_skip(
    db_sessionmaker: async_sessionmaker[AsyncSession],
    _seeded_cycle: tuple[date, date, date],
) -> None:
    _oos_start, _extended_start, end = _seeded_cycle
    report = await run_cycle(
        db_sessionmaker, end=end, windows=("oos", "extended"), clock=CLOCK, write=False
    )
    assert isinstance(report, CycleReport)
    assert report.wrote is False
    pairs = {(o.strategy_code, o.window_kind) for o in report.outcomes}
    assert pairs == {
        ("fake_a", "oos"),
        ("fake_mood", "oos"),
        ("nifty50_bh", "oos"),
        ("fake_a", "extended"),
        ("nifty50_bh", "extended"),
    }
    assert [(s.strategy_code, s.window_kind) for s in report.skipped] == [("fake_mood", "extended")]


@pytest.mark.asyncio
async def test_a_dry_run_inserts_nothing_into_either_arena_table(
    db_session: AsyncSession,
    db_sessionmaker: async_sessionmaker[AsyncSession],
    _seeded_cycle: tuple[date, date, date],
) -> None:
    """The spy this sabotage targets: a simulation transaction that tried
    to INSERT would be refused by Postgres (`SET TRANSACTION READ ONLY`),
    and even if it were not, `write=False` must still leave both Arena
    tables empty -- the simplest possible witness."""
    _oos_start, _extended_start, end = _seeded_cycle
    await run_cycle(db_sessionmaker, end=end, windows=("oos", "extended"), clock=CLOCK, write=False)
    strategies = await db_session.scalar(text("SELECT count(*) FROM strategies"))
    backtests = await db_session.scalar(text("SELECT count(*) FROM strategy_backtests"))
    assert strategies == 0
    assert backtests == 0


class _WriterStrategy:
    """A deliberately misbehaving entrant (fix round F3): it writes
    directly through the session `data` hands it, reaching `data._session`
    -- `PointInTimeData`'s own docstring calls this "private by
    convention", the documented seam a caller can always reach through.
    This is the only way to witness that a simulation's transaction is
    genuinely `SET TRANSACTION READ ONLY` and genuinely rolled back:
    nothing on the real entrant/research path ever writes, so with a
    well-behaved entrant "committed" and "rolled back" are indistinguishable
    -- there is nothing pending either way (the review's own F3 finding).
    """

    code = "writer"
    horizon = Horizon.SWING
    rebalance = RebalanceSchedule.DAILY

    async def select(self, as_of: date, data: object) -> list[TargetPosition]:
        session = data._session  # type: ignore[attr-defined]
        await session.execute(
            text(
                "INSERT INTO strategies "
                "(code, name, horizon, rebalance, description, is_ml, enabled, updated_at) "
                "VALUES ('writer_leak', 'leak', 'swing', 'daily', 'd', false, true, :now)"
            ),
            {"now": NOW},
        )
        return []  # unreached: the INSERT above always raises first


@pytest.mark.asyncio
async def test_an_entrant_that_writes_through_its_own_session_is_refused_and_leaves_no_trace(
    db_session: AsyncSession,
    db_sessionmaker: async_sessionmaker[AsyncSession],
    _seeded_cycle: tuple[date, date, date],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fix round F3. Witnesses both of the review's re-run sabotages at
    once: dropping `SET TRANSACTION READ ONLY` would let the INSERT above
    succeed silently (no raise -- `pytest.raises` below would then see
    nothing and fail), and changing the simulation's `finally: rollback()`
    to `commit()` only matters once something is pending to commit, which
    only a misbehaving entrant like this one can arrange."""
    _oos_start, _extended_start, end = _seeded_cycle
    writer_spec = EntrantSpec(
        code="writer",
        name="Writer",
        description="writes through its own session",
        factory=_WriterStrategy,
        is_benchmark=False,
        needs_mood=False,
    )
    monkeypatch.setattr(backtests_module, "ENTRANTS", (writer_spec,))
    with pytest.raises(Exception, match="read-only"):
        await run_cycle(db_sessionmaker, end=end, windows=("oos",), clock=CLOCK, write=False)
    leaked = await db_session.scalar(
        text("SELECT count(*) FROM strategies WHERE code = 'writer_leak'")
    )
    assert leaked == 0


@pytest.mark.asyncio
async def test_a_write_run_refuses_without_successions_data_and_still_writes_nothing(
    db_session: AsyncSession,
    db_sessionmaker: async_sessionmaker[AsyncSession],
    _seeded_cycle: tuple[date, date, date],
) -> None:
    _oos_start, _extended_start, end = _seeded_cycle
    with pytest.raises(RuntimeError, match="instrument_successions"):
        await run_cycle(db_sessionmaker, end=end, windows=("oos",), clock=CLOCK, write=True)
    strategies = await db_session.scalar(text("SELECT count(*) FROM strategies"))
    assert strategies == 0


class _CountingStrategy:
    """Records every `select()` call it is given, so a test can prove the
    sweep did or did not start (fix round F5)."""

    code = "counter"
    horizon = Horizon.SWING
    rebalance = RebalanceSchedule.DAILY

    def __init__(self, calls: list[date]) -> None:
        self._calls = calls

    async def select(self, as_of: date, data: object) -> list[TargetPosition]:
        self._calls.append(as_of)
        return []


@pytest.mark.asyncio
async def test_write_refuses_before_the_sweep_starts_not_only_before_the_commit(
    db_sessionmaker: async_sessionmaker[AsyncSession],
    _seeded_cycle: tuple[date, date, date],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fix round F5. `_ensure_write_is_safe`'s DB-backed conditions
    (`alembic_version`, `instrument_successions`) used to be checked only
    immediately before the commit -- correct, but only after the whole
    ~28-minute sweep had already run for nothing. A counting entrant
    proves the sweep itself never starts now: if the early check were
    removed, `calls` would be non-empty by the time `run_cycle` raises."""
    _oos_start, _extended_start, end = _seeded_cycle
    calls: list[date] = []
    spec = EntrantSpec(
        code="counter",
        name="Counter",
        description="counts select() calls",
        factory=lambda: _CountingStrategy(calls),
        is_benchmark=False,
        needs_mood=False,
    )
    monkeypatch.setattr(backtests_module, "ENTRANTS", (spec,))
    with pytest.raises(RuntimeError, match="instrument_successions"):
        await run_cycle(db_sessionmaker, end=end, windows=("oos",), clock=CLOCK, write=True)
    assert calls == []


@pytest.mark.asyncio
async def test_write_is_idempotent_on_the_unique_key(
    db_session: AsyncSession,
    db_sessionmaker: async_sessionmaker[AsyncSession],
    _seeded_cycle: tuple[date, date, date],
) -> None:
    _oos_start, _extended_start, end = _seeded_cycle
    pred = await _make_instrument(db_session)
    succ = await _make_instrument(db_session)
    await db_session.execute(
        text(
            "INSERT INTO instrument_successions "
            "(predecessor_id, successor_id, effective_date, rule, status, evidence, detected_at) "
            "VALUES (:p, :s, :d, 'auto', 'active', 'test', :now)"
        ),
        {"p": pred, "s": succ, "d": date(2024, 1, 1), "now": NOW},
    )
    await db_session.commit()

    first = await run_cycle(db_sessionmaker, end=end, windows=("oos",), clock=CLOCK, write=True)
    assert first.wrote is True
    count_after_first = await db_session.scalar(text("SELECT count(*) FROM strategy_backtests"))
    assert count_after_first == 3  # fake_a, fake_mood, nifty50_bh

    second = await run_cycle(db_sessionmaker, end=end, windows=("oos",), clock=CLOCK, write=True)
    assert second.wrote is True
    count_after_second = await db_session.scalar(text("SELECT count(*) FROM strategy_backtests"))
    assert count_after_second == 3  # same unique key, updated in place, not appended

    strategies_count = await db_session.scalar(text("SELECT count(*) FROM strategies"))
    assert strategies_count == 3


@pytest.mark.asyncio
async def test_a_written_row_reads_back_correctly_in_a_fresh_session(
    db_session: AsyncSession,
    db_sessionmaker: async_sessionmaker[AsyncSession],
    _seeded_cycle: tuple[date, date, date],
) -> None:
    """Fix round F4: the idempotence test above counts rows but never
    reads a single column back. This reads `fake_a`'s own stored
    `strategy_backtests` row in a session distinct from both the one
    `run_cycle` wrote with and `db_session` (`db_sessionmaker` is its own
    engine/connection, per its own fixture docstring), and checks the
    values against the in-memory `CycleReport` `run_cycle` returned --
    proving the round trip, not just the row count."""
    oos_start, _extended_start, end = _seeded_cycle
    pred = await _make_instrument(db_session)
    succ = await _make_instrument(db_session)
    await db_session.execute(
        text(
            "INSERT INTO instrument_successions "
            "(predecessor_id, successor_id, effective_date, rule, status, evidence, detected_at) "
            "VALUES (:p, :s, :d, 'auto', 'active', 'test', :now)"
        ),
        {"p": pred, "s": succ, "d": date(2024, 1, 1), "now": NOW},
    )
    await db_session.commit()

    report = await run_cycle(db_sessionmaker, end=end, windows=("oos",), clock=CLOCK, write=True)
    fake_a_outcome = next(o for o in report.outcomes if o.strategy_code == "fake_a")

    async with db_sessionmaker() as fresh_session:
        row = (
            (
                await fresh_session.execute(
                    text(
                        "SELECT strategy_code, oos_start, oos_end, cagr, trades, "
                        "final_selection_empty, equity_curve "
                        "FROM strategy_backtests WHERE strategy_code = 'fake_a'"
                    )
                )
            )
            .mappings()
            .one()
        )

    assert row["strategy_code"] == "fake_a"
    assert row["oos_start"] == oos_start
    assert row["oos_end"] == end
    assert Decimal(row["cagr"]) == fake_a_outcome.row.cagr
    assert row["trades"] == fake_a_outcome.row.trades == 0
    assert row["final_selection_empty"] == fake_a_outcome.row.final_selection_empty is True
    # `fake_a` never trades: a flat curve at the ₹10L starting cash,
    # rounded to 2dp, for every seeded trading day.
    assert [point[1] for point in row["equity_curve"]] == ["1000000.00"] * 3


@pytest.mark.asyncio
async def test_run_cycle_refuses_a_write_before_running_any_simulation_when_window_is_unset(
    db_sessionmaker: async_sessionmaker[AsyncSession],
    _seeded_cycle: tuple[date, date, date],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R-D's own early refusal, inside `run_cycle` itself -- distinct from
    `_ensure_write_is_safe`'s later, DB-backed check: this one fires before
    any simulation runs at all, so a mis-set window never wastes the
    cycle's wall time."""
    _oos_start, _extended_start, end = _seeded_cycle
    monkeypatch.setattr(
        backtests_module,
        "get_settings",
        lambda: Settings(_env_file=None, arena_ranking_window=None),
    )
    with pytest.raises(RuntimeError, match="arena_ranking_window is unset"):
        await run_cycle(db_sessionmaker, end=end, windows=("oos",), clock=CLOCK, write=True)


@pytest.mark.asyncio
async def test_latest_session_reads_the_newest_candle_date(
    db_session: AsyncSession, db_sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    inst = await _make_instrument(db_session)
    await _seed_candle(db_session, inst, date(2026, 2, 1))
    await _seed_candle(db_session, inst, date(2026, 2, 3))  # the newer of the two
    await db_session.commit()
    assert await latest_session(db_sessionmaker) == date(2026, 2, 3)


@pytest.mark.asyncio
async def test_latest_session_refuses_an_empty_candles_table(
    db_session: AsyncSession, db_sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    with pytest.raises(RuntimeError, match="candles_daily is empty"):
        await latest_session(db_sessionmaker)


# ------------------------------------------ the cycle ends by evaluating --


@pytest.mark.asyncio
async def test_a_written_cycle_ends_by_evaluating_the_champion_on_what_it_stored(
    db_session: AsyncSession,
    db_sessionmaker: async_sessionmaker[AsyncSession],
    _seeded_cycle: tuple[date, date, date],
) -> None:
    """R-E: "re-evaluated after each walk-forward cycle". The fake registry's
    cash-sitters stand in their own classes' slots (`fake_a` swing,
    `fake_mood` positional); the long-term slot holds only the benchmark, so
    it has no champion. A dry run evaluates nothing."""
    _oos_start, _extended_start, end = _seeded_cycle
    pred = await _make_instrument(db_session)
    succ = await _make_instrument(db_session)
    await db_session.execute(
        text(
            "INSERT INTO instrument_successions "
            "(predecessor_id, successor_id, effective_date, rule, status, evidence, detected_at) "
            "VALUES (:p, :s, :d, 'auto', 'active', 'test', :now)"
        ),
        {"p": pred, "s": succ, "d": date(2024, 1, 1), "now": NOW},
    )
    await db_session.commit()

    dry = await run_cycle(db_sessionmaker, end=end, windows=("oos",), clock=CLOCK, write=False)
    assert dry.champions == ()
    assert await db_session.scalar(text("SELECT count(*) FROM strategy_champions")) == 0

    report = await run_cycle(db_sessionmaker, end=end, windows=("oos",), clock=CLOCK, write=True)

    stored = (
        await db_session.execute(
            text(
                "SELECT horizon, ranking, strategy_code, basis FROM strategy_champions "
                "ORDER BY horizon, ranking"
            )
        )
    ).all()
    assert [tuple(row) for row in stored] == [
        ("long_term", "default", None, "walk_forward"),
        ("long_term", "max_return", None, "walk_forward"),
        ("positional", "default", "fake_mood", "walk_forward"),
        ("positional", "max_return", "fake_mood", "walk_forward"),
        ("swing", "default", "fake_a", "walk_forward"),
        ("swing", "max_return", "fake_a", "walk_forward"),
    ]
    assert len(report.champions) == 6
