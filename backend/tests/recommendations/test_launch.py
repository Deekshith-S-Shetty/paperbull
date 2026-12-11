"""`launch_models` (M3e Task 6, R-G): ₹10L model portfolios, one per
non-benchmark entrant, no duplicate, and the launch session a rebalance day."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from paperbull.config import Settings
from paperbull.platform.clock import FakeClock
from paperbull.recommendations.arena.launch import launch_models, preview_first_rebalance
from paperbull.recommendations.arena.registry import ENTRANTS
from paperbull.recommendations.arena.runner import run_models
from paperbull.research.pit import PointInTimeData
from paperbull.research.strategy import RebalanceSchedule, TargetPosition
from paperbull.trading.ledger import balance
from paperbull.trading.models import CashLedgerEntry, Portfolio
from tests.conftest import PgUrls
from tests.recommendations.arena_fixtures import (
    Scripted,
    by_day,
    ist,
    launch,
    make_bar,
    make_instrument,
    night_of,
    spec_for,
    w,
)

#: R-G's six, restated as literals: every enabled entrant except the index.
SIX = {
    "nifty200_mom30",
    "midcap150_mom50",
    "lowvol50",
    "clenow_momentum",
    "dual_momentum",
    "mom_regime",
}


async def test_launch_creates_six_funded_model_portfolios_and_none_for_the_index(
    db_session: AsyncSession,
) -> None:
    clock = FakeClock(ist(date(2026, 12, 14), 17, 15))
    report = await launch_models(db_session, clock, write=True)
    await db_session.commit()

    assert {m.code for m in report.models} == SIX
    assert {m.status for m in report.models} == {"created"}
    assert report.launch_date == date(2026, 12, 14)
    rows = list(await db_session.scalars(select(Portfolio).order_by(Portfolio.id)))
    assert {r.strategy_code for r in rows} == SIX
    for row in rows:
        assert (row.kind, row.user_id, row.status) == ("model", None, "active")
        assert row.starting_capital == Decimal("1000000.00")
        assert await balance(db_session, row.id) == Decimal("1000000.00")
        kinds = list(
            await db_session.scalars(
                select(CashLedgerEntry.type).where(CashLedgerEntry.portfolio_id == row.id)
            )
        )
        assert kinds == ["initial"]


async def test_a_second_launch_refuses_the_duplicates(db_session: AsyncSession) -> None:
    clock = FakeClock(ist(date(2026, 12, 14), 17, 15))
    first = await launch_models(db_session, clock, write=True)
    await db_session.commit()
    again = await launch_models(db_session, clock, write=True)
    await db_session.commit()
    assert {m.status for m in again.models} == {"already_active"}
    assert {m.portfolio_id for m in again.models} == {m.portfolio_id for m in first.models}
    assert await db_session.scalar(select(func.count()).select_from(Portfolio)) == 6


async def test_a_dry_run_writes_nothing(db_session: AsyncSession) -> None:
    clock = FakeClock(ist(date(2026, 12, 14), 17, 15))
    report = await launch_models(db_session, clock, write=False)
    assert {m.status for m in report.models} == {"would_create"}
    assert {m.portfolio_id for m in report.models} == {None}
    assert await db_session.scalar(select(func.count()).select_from(Portfolio)) == 0
    assert len(ENTRANTS) == 7  # the index is in the registry and still gets none


async def test_the_launch_session_is_a_rebalance_day_even_mid_week(
    db_session: AsyncSession, db_sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    """R-G: launched on a Wednesday, a weekly entrant rebalances that
    Wednesday (not the next Monday), and again on the next Monday."""
    a = await make_instrument(db_session)
    days = [date(2026, 1, d) for d in (7, 8, 9, 12)]
    for day in days:
        await make_bar(db_session, a, day, close="100")

    async def always(as_of: date, data: PointInTimeData) -> list[TargetPosition]:
        return [w(a, "0.5")]

    strategy = Scripted(always, rebalance=RebalanceSchedule.WEEKLY)
    spec = spec_for(strategy)
    await launch(db_session, [spec], date(2026, 1, 7))
    await run_models(db_sessionmaker, night_of(date(2026, 1, 12)), entrants=[spec])
    assert strategy.calls == [date(2026, 1, 7), date(2026, 1, 12)]


async def test_a_weekend_launch_starts_at_the_next_session_and_is_never_backfilled(
    db_session: AsyncSession, db_sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    """§5.6: no history before launch. Sessions before the launch date are
    never booked; the first session after a Saturday launch is Monday."""
    a = await make_instrument(db_session)
    for day in (date(2026, 1, 8), date(2026, 1, 9), date(2026, 1, 12)):
        await make_bar(db_session, a, day, close="100")
    strategy = Scripted(by_day({}), rebalance=RebalanceSchedule.WEEKLY)
    spec = spec_for(strategy)
    await launch(db_session, [spec], date(2026, 1, 10))
    report = await run_models(db_sessionmaker, night_of(date(2026, 1, 12)), entrants=[spec])
    assert [r.session_date for r in report.processed] == [date(2026, 1, 12)]
    assert strategy.calls == [date(2026, 1, 12)]


async def test_the_preview_plans_a_fresh_book_without_writing(db_session: AsyncSession) -> None:
    """The dry run's first-rebalance preview: an empty ₹10L book, 50 % in a
    ₹100 name, plans 4,877 shares (floor(500000 / 102.51))."""
    a = await make_instrument(db_session)
    day = date(2026, 1, 7)
    await make_bar(db_session, a, day, close="100")
    strategy = Scripted(by_day({day: [w(a, "0.5")]}))
    _targets, plan = await preview_first_rebalance(db_session, spec_for(strategy), day=day)
    assert [(o.instrument_id, o.side, o.qty) for o in plan.orders] == [(a, "buy", Decimal("4877"))]
    assert strategy.books == [frozenset()]
    assert await db_session.scalar(select(func.count()).select_from(Portfolio)) == 0


async def test_the_clis_dry_run_by_default_and_write_when_asked(
    pg_urls: PgUrls,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`make arena-launch` / `make arena-run`: a dry run writes nothing; the
    write launches the six and books what there is to book."""
    from paperbull.recommendations.arena import launch as launch_module
    from paperbull.recommendations.arena import runner as runner_module

    monkeypatch.setattr(
        "paperbull.config.get_settings", lambda: Settings(database_url=pg_urls.async_url)
    )
    await launch_module._main(write=False)
    assert "would_create" in capsys.readouterr().out
    assert await db_session.scalar(select(func.count()).select_from(Portfolio)) == 0

    await launch_module._main(write=True)
    assert "# launched on" in capsys.readouterr().out
    assert await db_session.scalar(select(func.count()).select_from(Portfolio)) == 6

    await runner_module._main(write=False)
    out = capsys.readouterr().out
    assert "last_run=None" in out and "dry run" in out
    await runner_module._main(write=True)
    assert "sessions=0" in capsys.readouterr().out


async def test_the_launch_dry_run_previews_each_entrant_on_the_latest_session(
    pg_urls: PgUrls,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from paperbull.recommendations.arena import launch as launch_module

    monkeypatch.setattr(
        "paperbull.config.get_settings", lambda: Settings(database_url=pg_urls.async_url)
    )
    a = await make_instrument(db_session)
    await make_bar(db_session, a, date(2026, 1, 7), close="100")
    await db_session.commit()
    strategy = Scripted(by_day({date(2026, 1, 7): [w(a, "0.5")]}), code="preview")
    monkeypatch.setattr(launch_module, "ENTRANTS", (spec_for(strategy),))
    await launch_module._main(write=False)
    out = capsys.readouterr().out
    assert "preview on 2026-01-07: 1 orders" in out
    assert "qty=4877" in out
