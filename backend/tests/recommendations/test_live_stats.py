"""`recommendations/arena/live_stats.py` (M3e Task 8): the vectorbt-free

live-row scorer the Arena API uses, measured against `live.py`'s own
`vectorbt`-backed `live_result`/`benchmark_live` -- not "reading back the
code under test" (test-discipline.md's own anti-pattern), because the two
modules compute the same figures through two independent implementations
(`research.curve_stats` vs `research.backtest`'s `score_curve`). Agreement
here is the property T8-R2/T8-R3's rulings and both modules' docstrings
promise; this file is what must go red if a future change to either
breaks it.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.platform.clock import FakeClock
from paperbull.recommendations.arena.live import benchmark_live, live_result
from paperbull.recommendations.arena.live_stats import (
    benchmark_row_stats,
    live_row_stats,
)
from tests.recommendations.arena_fixtures import NOW, make_instrument
from tests.recommendations.test_live import D0, D1, D2, _booked, _fill, _model, _snap

D3 = date(2026, 1, 8)


async def test_live_row_stats_matches_live_result_on_the_same_book(
    db_session: AsyncSession,
) -> None:
    """The exact fixture `test_live_cost_drag_adds_back_charges_and_slippage_on_both_sides`

    (`test_live.py`) uses: a buy with slippage and charges, then a sell
    with slippage and charges, over three booked sessions. Both scorers
    must land on the same CAGR, max drawdown, Sharpe, cost drag,
    `return_since_launch`, `live_months` and `holds_cash`.
    """
    pid = await _model(db_session)
    inst = await make_instrument(db_session)
    await _fill(
        db_session, pid, inst, day=D1, side="buy", qty="100", price="101.00",
        reference_open="100.00", charges="100.00",
    )  # fmt: skip
    await _fill(
        db_session, pid, inst, day=D2, side="sell", qty="50", price="99.00",
        reference_open="100.00", charges="20.00",
    )  # fmt: skip
    for day, total in ((D0, "1000000.00"), (D1, "999800.00"), (D2, "999730.00")):
        await _snap(db_session, pid, day, total)
    await _booked(db_session, pid, D0, D1, D2)

    authoritative = await live_result(db_session, pid)
    vectorbt_free = await live_row_stats(db_session, pid)

    assert authoritative.result is not None
    assert vectorbt_free.cagr == pytest.approx(authoritative.result.cagr_after_costs, abs=1e-12)
    assert vectorbt_free.max_drawdown == pytest.approx(authoritative.result.max_drawdown, abs=1e-12)
    assert vectorbt_free.sharpe == pytest.approx(authoritative.result.sharpe, abs=1e-12)
    assert vectorbt_free.cost_drag == pytest.approx(authoritative.cost_drag, abs=1e-12)
    assert vectorbt_free.return_since_launch == authoritative.return_since_launch
    assert vectorbt_free.live_months == authoritative.live_months
    assert vectorbt_free.holds_cash == authoritative.holds_cash
    assert [d for d, _v in vectorbt_free.curve] == [d for d, _v in authoritative.curve]


async def test_live_row_stats_matches_live_result_on_a_longer_book(
    db_session: AsyncSession,
) -> None:
    """A second, independent fixture (no fills, a one-year gain) so the

    equivalence is not pinned by one shape alone: twelve whole months, a
    real gain, a real (if shallow) path for `curve_statistics` to walk.
    """
    pid = await _model(db_session, "longbook")
    days_values = [
        (date(2026, 1, 5), "1000000.00"),
        (date(2026, 4, 1), "950000.00"),
        (date(2026, 8, 1), "1080000.00"),
        (date(2027, 1, 5), "1100000.00"),
    ]
    for day, total in days_values:
        await _snap(db_session, pid, day, total)
    await _booked(db_session, pid, *[d for d, _v in days_values])

    authoritative = await live_result(db_session, pid)
    vectorbt_free = await live_row_stats(db_session, pid)

    assert authoritative.result is not None
    assert vectorbt_free.cagr == pytest.approx(authoritative.result.cagr_after_costs, rel=1e-9)
    assert vectorbt_free.max_drawdown == pytest.approx(authoritative.result.max_drawdown, rel=1e-9)
    assert vectorbt_free.sharpe == pytest.approx(authoritative.result.sharpe, rel=1e-9)
    assert vectorbt_free.recovery_days == authoritative.stats.recovery_days  # type: ignore[union-attr]
    assert vectorbt_free.recovered == authoritative.stats.recovered  # type: ignore[union-attr]
    assert vectorbt_free.volatility == pytest.approx(authoritative.stats.volatility, rel=1e-9)  # type: ignore[union-attr]


async def test_live_row_stats_below_two_points_is_all_none(db_session: AsyncSession) -> None:
    pid = await _model(db_session, "fresh")
    await _snap(db_session, pid, D0, "1000000.00")
    await _booked(db_session, pid, D0)

    stats = await live_row_stats(db_session, pid)

    assert stats.cagr is None
    assert stats.max_drawdown is None
    assert stats.recovery_days is None
    assert stats.recovered is None
    assert stats.volatility is None
    assert stats.sharpe is None
    assert stats.cost_drag == 0.0
    assert stats.live_months == 0


async def test_benchmark_row_stats_matches_benchmark_live(db_session: AsyncSession) -> None:
    from paperbull.market_data.series import keys
    from paperbull.market_data.series.repository import SeriesPoint, upsert_points

    pid = await _model(db_session, "bench_portfolio", D0)
    await _booked(db_session, pid, D0, D1, D2)
    await upsert_points(
        db_session,
        [
            SeriesPoint(keys.NIFTY_50, D0, Decimal("20000.00")),
            SeriesPoint(keys.NIFTY_50, D1, Decimal("20100.00")),
            SeriesPoint(keys.NIFTY_50, D2, Decimal("19950.00")),
        ],
        source="test",
        clock=FakeClock(NOW),
    )
    await db_session.flush()

    authoritative = await benchmark_live(db_session, "nifty50_bh")
    vectorbt_free = await benchmark_row_stats(db_session)

    assert authoritative is not None
    assert vectorbt_free is not None
    assert authoritative.result is not None
    assert vectorbt_free.cagr == pytest.approx(authoritative.result.cagr_after_costs, abs=1e-12)
    assert vectorbt_free.max_drawdown == pytest.approx(authoritative.result.max_drawdown, abs=1e-12)
    assert vectorbt_free.holds_cash is False
    assert vectorbt_free.cost_drag == 0.0


async def test_benchmark_row_stats_is_none_with_no_active_model_portfolio(
    db_session: AsyncSession,
) -> None:
    assert await benchmark_row_stats(db_session) is None


# -------------------------------------------------------- vectorbt isolation --


def test_live_data_and_live_stats_import_without_vectorbt() -> None:
    """The Arena API's container has no `vectorbt`. `live_data.py` and

    `live_stats.py` are the two modules `recommendations/arena/routes.py`
    reaches for live-mode figures, so both must import cleanly with
    `vectorbt` blocked. Run in a fresh interpreter, matching
    `test_the_worker_and_beat_start_without_vectorbt`'s own method
    (`tests/worker/test_worker.py`), so this suite's own prior imports of
    `vectorbt` (via other test modules) cannot mask a real failure.
    """
    import subprocess
    import sys

    code = (
        "import sys; sys.modules['vectorbt'] = None\n"
        "import paperbull.recommendations.arena.live_data\n"
        "import paperbull.recommendations.arena.live_stats\n"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr[-2000:]
