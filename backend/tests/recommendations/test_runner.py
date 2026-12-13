"""The nightly model-portfolio runner (M3e Task 6, R-H/R-I) on fixtures.

Every expected figure is derived here by hand -- see `arena_fixtures.py`
for the constants. The equivalence against `run_simulation` lives in
`test_runner_equivalence.py`; launch in `test_launch.py`.
"""

from __future__ import annotations

import asyncio
from datetime import date, datetime
from decimal import Decimal

import pytest
from redis.asyncio import Redis
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from paperbull.market_data.calendar.models import CalendarRow
from paperbull.market_data.corporate_actions.models import CorporateAction
from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.sessions import AssetClass, sessions_for
from paperbull.platform.clock import IST, FakeClock
from paperbull.platform.db import make_engine, make_sessionmaker
from paperbull.recommendations.arena.models import ArenaModelRun, ModelSignal
from paperbull.recommendations.arena.registry import EntrantSpec
from paperbull.recommendations.arena.runner import plan_signal, run_models
from paperbull.research.pit import MoodUnavailable, PointInTimeData
from paperbull.research.strategy import RebalanceSchedule, TargetPosition
from paperbull.sentiment.mood.models import MarketMoodDay
from paperbull.trading.corporate_actions import apply_due_corporate_actions
from paperbull.trading.ledger import balance
from paperbull.trading.models import Fill, Holding, Order, PortfolioSnapshot
from paperbull.trading.snapshots import write_snapshot
from tests.conftest import PgUrls
from tests.recommendations.arena_fixtures import (
    NOW,
    Scripted,
    by_day,
    ist,
    launch,
    make_bar,
    make_instrument,
    night_of,
    spec_for,
    w,
    weekdays,
)
from tests.research.test_chains import make_succession

DAYS = weekdays(date(2026, 1, 5), 10)  # Mon 2026-01-05 .. Fri 2026-01-16
D0, D1, D2, D3, D4 = DAYS[:5]
#: floor(1,000,000 x 0.5 / (102.00 x 1.005)) = floor(500000 / 102.51) = 4877
#: (102.51 x 4877 = 499,941.27; 102.51 x 4878 = 500,043.78).
HALF_AT_100 = Decimal("4877")
#: Half the book in A at a flat ₹100, re-weighted daily: D1 buys 4,877 at
#: ₹100.06 for ₹4,87,992.62 plus about ₹580 of charges, so D1's equity is
#: about ₹9,99,128 and the target becomes floor(499,564 / 102.51) = 4,873:
#: D2 trims 4. After that the target stays 4,873.
FLAT_HALF_FILLS = [(D1, "buy", Decimal("4877")), (D2, "sell", Decimal("4"))]
#: Sized on equity *before* D1's fill (₹10,00,000) the D1 target would stay
#: 4,877 and the trim would slip to D3: the date is the witness.


async def _rows(db: AsyncSession, portfolio_id: int) -> list[ModelSignal]:
    return list(
        await db.scalars(
            select(ModelSignal)
            .where(ModelSignal.portfolio_id == portfolio_id)
            .order_by(ModelSignal.signal_date, ModelSignal.instrument_id)
            .execution_options(populate_existing=True)
        )
    )


async def _fills(db: AsyncSession, portfolio_id: int) -> list[tuple[Order, Fill]]:
    return [
        (order, fill)
        for order, fill in (
            await db.execute(
                select(Order, Fill)
                .join(Fill, Fill.order_id == Order.id)
                .where(Order.portfolio_id == portfolio_id)
                .order_by(Fill.filled_at, Order.id)
                .execution_options(populate_existing=True)
            )
        ).tuples()
    ]


async def _run_dates(db: AsyncSession, portfolio_id: int) -> list[date]:
    return list(
        await db.scalars(
            select(ArenaModelRun.session_date)
            .where(ArenaModelRun.portfolio_id == portfolio_id)
            .order_by(ArenaModelRun.session_date)
        )
    )


async def test_every_fill_is_reconciled_at_the_daily_open_plus_slippage(
    db_session: AsyncSession, db_sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    """R-H step 1. 4,877 shares at an open of ₹100.00: slippage is
    0.05 % + 10 % x (487,700 / 10,000,000,000) = 0.000504877, so the buy
    pays 100.0504877, rounded up to the paisa: **₹100.06**. Stamped at the
    fill session's own 09:15 IST open (T6-R1), labelled `reconciled`."""
    a = await make_instrument(db_session)
    await make_bar(db_session, a, D0, close="100")
    await make_bar(db_session, a, D1, close="100", open_="100")
    strategy = Scripted(by_day({D0: [w(a, "0.5")], D1: [w(a, "0.5")]}))
    pid = (await launch(db_session, [spec_for(strategy)], D0))[strategy.code]

    report = await run_models(db_sessionmaker, night_of(D1), entrants=[spec_for(strategy)])
    assert [r.session_date for r in report.processed] == [D0, D1]

    [(order, fill)] = await _fills(db_session, pid)
    assert (order.instrument_id, order.side, order.qty) == (a, "buy", HALF_AT_100)
    assert fill.price == Decimal("100.0600")
    assert fill.data_quality == "reconciled"
    assert fill.filled_at == ist(D1, 9, 15)
    [signal] = [s for s in await _rows(db_session, pid) if s.signal_date == D0]
    assert (signal.status, signal.order_id, signal.reference_open) == (
        "filled",
        order.id,
        Decimal("100.0000"),
    )


async def test_sells_fill_before_buys_so_a_rebalance_funds_its_own_purchases(
    db_session: AsyncSession, db_sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    """D0 buys 8,779 of A (90 %: floor(900000 / 102.51)), leaving about
    ₹1.21L. D1 swaps A for B at 90 %: B's ~₹8.78L buy is affordable only
    from A's sale on the same open. Buys first would decline it `CASH`."""
    a = await make_instrument(db_session)
    b = await make_instrument(db_session)
    for day in (D0, D1, D2):
        await make_bar(db_session, a, day, close="100")
        await make_bar(db_session, b, day, close="100")
    strategy = Scripted(by_day({D0: [w(a, "0.9")], D1: [w(b, "0.9")], D2: [w(b, "0.9")]}))
    pid = (await launch(db_session, [spec_for(strategy)], D0))[strategy.code]

    await run_models(db_sessionmaker, night_of(D2), entrants=[spec_for(strategy)])

    fills = [(o.instrument_id, o.side, o.qty) for o, _f in await _fills(db_session, pid)]
    assert fills[0] == (a, "buy", Decimal("8779"))
    assert fills[1] == (a, "sell", Decimal("8779"))
    assert fills[2][:2] == (b, "buy")
    declined = [s.decline_reason for s in await _rows(db_session, pid) if s.status == "declined"]
    assert declined == []
    held = await db_session.scalar(
        select(Holding.qty).where(Holding.portfolio_id == pid, Holding.instrument_id == b)
    )
    assert held == fills[2][2]


async def test_a_declined_signal_creates_no_order(
    db_session: AsyncSession, db_sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    """§5.5/§5.6: D1 opens at ₹102.01, above the ₹102.00 don't-chase limit
    over D0's ₹100 close. The signal is `declined`, with the quantity it
    wanted and the holding at refusal, and no `Order` row exists."""
    a = await make_instrument(db_session)
    await make_bar(db_session, a, D0, close="100")
    await make_bar(db_session, a, D1, close="102", open_="102.01")
    strategy = Scripted(by_day({D0: [w(a, "0.5")]}))
    pid = (await launch(db_session, [spec_for(strategy)], D0))[strategy.code]

    await run_models(db_sessionmaker, night_of(D1), entrants=[spec_for(strategy)])

    [signal] = await _rows(db_session, pid)
    assert (signal.status, signal.decline_reason, signal.qty, signal.held_at_decline) == (
        "declined",
        "dont_chase",
        HALF_AT_100,
        Decimal("0"),
    )
    assert signal.order_id is None
    assert signal.dont_chase_limit == Decimal("102.0000")
    assert await db_session.scalar(select(func.count()).select_from(Order)) == 0
    assert await balance(db_session, pid) == Decimal("1000000.00")


async def test_a_split_on_the_fill_date_rescales_the_signal(
    db_session: AsyncSession, db_sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    """R-H: a ₹10 -> ₹2 split (stored factor 0.2) going ex on the fill date.
    The D0 entry of 4,877 at a ₹102.00 limit becomes 4,877 / 0.2 = 24,385
    at 102.00 x 0.2 = ₹20.40, and fills against the post-split ₹20.10 open.
    Unrescaled, the open would sit far below the old limit and 4,877 shares
    would fill: a fifth of the position."""
    a = await make_instrument(db_session)
    await make_bar(db_session, a, D0, close="100")
    await make_bar(db_session, a, D1, close="20", open_="20.10")
    db_session.add(
        CorporateAction(
            instrument_id=a,
            isin="INEXXXXXXXXX",
            symbol="A",
            ex_date=D1,
            record_date=None,
            kind="split",
            price_factor=Decimal("0.2"),
            dividend_amount=None,
            subject="Face value split from Rs 10 to Rs 2",
            created_at=NOW,
            # The 08:45 applier has swept it (nothing held, so it only
            # stamps the action): D1 may be booked (C1, T6-R11).
            applied_at=ist(D1, 8, 45),
        )
    )
    strategy = Scripted(by_day({D0: [w(a, "0.5")]}))
    pid = (await launch(db_session, [spec_for(strategy)], D0))[strategy.code]

    await run_models(db_sessionmaker, night_of(D1), entrants=[spec_for(strategy)])

    [signal] = [s for s in await _rows(db_session, pid) if s.signal_date == D0]
    assert (signal.qty, signal.dont_chase_limit, signal.reference_close) == (
        Decimal("24385"),
        Decimal("20.4000"),
        Decimal("20.0000"),
    )
    [(order, _fill)] = await _fills(db_session, pid)
    assert order.qty == Decimal("24385")


async def test_a_succession_on_the_fill_date_repoints_the_signal(
    db_session: AsyncSession, db_sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    """R-H: OLD moves to NEW effective on the fill date. The signal follows
    the company: it fills NEW at NEW's open, and the row now names NEW."""
    old = await make_instrument(db_session)
    new = await make_instrument(db_session)
    await make_bar(db_session, old, D0, close="100")
    await make_bar(db_session, new, D1, close="100")
    old_row = await db_session.get(Instrument, old)
    new_row = await db_session.get(Instrument, new)
    assert old_row is not None and new_row is not None
    await make_succession(db_session, old_row, new_row, D1)
    strategy = Scripted(by_day({D0: [w(old, "0.5")]}))
    pid = (await launch(db_session, [spec_for(strategy)], D0))[strategy.code]

    await run_models(db_sessionmaker, night_of(D1), entrants=[spec_for(strategy)])

    [(order, _fill)] = await _fills(db_session, pid)
    assert (order.instrument_id, order.qty) == (new, HALF_AT_100)
    entry = next(s for s in await _rows(db_session, pid) if s.signal_date == D0)
    assert (entry.instrument_id, entry.status) == (new, "filled")


async def test_a_removal_sells_the_whole_position_as_held_at_the_fill(
    db_session: AsyncSession, db_sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    """R-H / Task 1 review F2: a `whole_position` sell closes whatever is
    held when it fills, not the quantity it was signalled with. The holding
    is moved from 4,877 to 4,880 between signal and fill (as an applied
    bonus would move it); the sale is 4,880 and the book ends flat."""
    a = await make_instrument(db_session)
    for day in (D0, D1, D2):
        await make_bar(db_session, a, day, close="100")
    strategy = Scripted(by_day({D0: [w(a, "0.5")]}))  # D1 selects nothing: a removal
    spec = spec_for(strategy)
    pid = (await launch(db_session, [spec], D0))[strategy.code]
    await run_models(db_sessionmaker, night_of(D1), through=D1, entrants=[spec])
    removal = next(s for s in await _rows(db_session, pid) if s.signal_date == D1)
    assert (removal.reason, removal.whole_position, removal.qty) == ("removal", True, HALF_AT_100)

    await db_session.execute(
        text("UPDATE holdings SET qty = 4880 WHERE portfolio_id = :p"), {"p": pid}
    )
    await db_session.commit()
    await run_models(db_sessionmaker, night_of(D2), through=D2, entrants=[spec])

    sells = [(o.qty, o.side) for o, _f in await _fills(db_session, pid) if o.side == "sell"]
    assert sells == [(Decimal("4880"), "sell")]
    held = await db_session.scalar(
        select(Holding.qty)
        .where(Holding.portfolio_id == pid)
        .execution_options(populate_existing=True)
    )
    assert held == 0


async def test_missed_sessions_run_in_order_and_a_rerun_does_nothing(
    db_session: AsyncSession, db_sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    """R-I: five sessions never processed are booked in date order by one
    run; a second run processes none and writes nothing (`arena_model_runs`
    is the marker)."""
    a = await make_instrument(db_session)
    for day in (D0, D1, D2, D3, D4):
        await make_bar(db_session, a, day, close="100")
    strategy = Scripted(by_day({d: [w(a, "0.5")] for d in (D0, D1, D2, D3, D4)}))
    spec = spec_for(strategy)
    pid = (await launch(db_session, [spec], D0))[strategy.code]

    first = await run_models(db_sessionmaker, night_of(D4), entrants=[spec])
    assert [r.session_date for r in first.processed] == [D0, D1, D2, D3, D4]
    assert strategy.calls == [D0, D1, D2, D3, D4]
    signals = len(await _rows(db_session, pid))

    again = await run_models(db_sessionmaker, night_of(D4), entrants=[spec])
    assert again.processed == ()
    assert again.stopped == ()
    assert await _run_dates(db_session, pid) == [D0, D1, D2, D3, D4]
    assert len(await _rows(db_session, pid)) == signals
    assert [
        (f.filled_at.astimezone(IST).date(), o.side, o.qty)
        for o, f in await _fills(db_session, pid)
    ] == FLAT_HALF_FILLS


async def test_concurrent_runs_book_each_session_once(
    pg_urls: PgUrls, db_session: AsyncSession
) -> None:
    """R-I's wake-up herd: two runs at once serialise on the portfolio lock
    and the re-read marker, so each session is booked exactly once."""
    a = await make_instrument(db_session)
    for day in (D0, D1, D2, D3, D4):
        await make_bar(db_session, a, day, close="100")
    strategy_a = Scripted(by_day({d: [w(a, "0.5")] for d in (D0, D1, D2, D3, D4)}))
    strategy_b = Scripted(by_day({d: [w(a, "0.5")] for d in (D0, D1, D2, D3, D4)}))
    pid = (await launch(db_session, [spec_for(strategy_a)], D0))[strategy_a.code]

    engines = [make_engine(pg_urls.async_url) for _ in range(2)]
    try:
        reports = await asyncio.gather(
            run_models(
                make_sessionmaker(engines[0]), night_of(D4), entrants=[spec_for(strategy_a)]
            ),
            run_models(
                make_sessionmaker(engines[1]), night_of(D4), entrants=[spec_for(strategy_b)]
            ),
        )
    finally:
        for engine in engines:
            await engine.dispose()

    booked = sorted(r.session_date for report in reports for r in report.processed)
    assert booked == [D0, D1, D2, D3, D4]
    # Review M2: without the portfolio lock the loser of the race hits a
    # unique key and stops (non-retryably) while the money still matches.
    assert all(report.stopped == () for report in reports)
    assert await _run_dates(db_session, pid) == [D0, D1, D2, D3, D4]
    assert [
        (f.filled_at.astimezone(IST).date(), o.side, o.qty)
        for o, f in await _fills(db_session, pid)
    ] == FLAT_HALF_FILLS


async def test_a_catch_up_across_a_bucket_boundary_rebalances_once_per_bucket(
    db_session: AsyncSession, db_sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    """R-I trap: a rebalance day is a bucket change from the previous
    *processed* session. Ten sessions over two ISO weeks, booked in one
    catch-up run on a later night, call a weekly `select` exactly twice:
    the launch Monday and the next Monday."""
    a = await make_instrument(db_session)
    for day in DAYS:
        await make_bar(db_session, a, day, close="100")

    async def always(as_of: date, data: PointInTimeData) -> list[TargetPosition]:
        return [w(a, "0.5")]

    strategy = Scripted(always, rebalance=RebalanceSchedule.WEEKLY)
    spec = spec_for(strategy)
    await launch(db_session, [spec], D0)

    report = await run_models(db_sessionmaker, night_of(date(2026, 1, 21)), entrants=[spec])
    assert len(report.processed) == 10
    assert strategy.calls == [date(2026, 1, 5), date(2026, 1, 12)]


async def test_a_due_mood_entrant_with_no_mood_stops_alone_and_retryably(
    db_session: AsyncSession, db_sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    """R-I / T2-R9: `MoodUnavailable` stops that one portfolio, leaves its
    session unbooked for the next tick, and the other portfolio proceeds.
    Once the mood row lands, the next run books it."""
    a = await make_instrument(db_session)
    await make_bar(db_session, a, D0, close="100")

    async def needs_mood(as_of: date, data: PointInTimeData) -> list[TargetPosition]:
        if await data.mood() is None:
            raise MoodUnavailable(f"no mood for {as_of}")
        return [w(a, "0.5")]

    moody = Scripted(needs_mood, code="moody")
    plain = Scripted(by_day({D0: [w(a, "0.5")]}), code="plain")
    specs = [spec_for(moody, needs_mood=True), spec_for(plain)]
    ids = await launch(db_session, specs, D0)

    report = await run_models(db_sessionmaker, night_of(D0), entrants=specs)
    assert [(s.strategy_code, s.session_date, s.retryable) for s in report.stopped] == [
        ("moody", D0, True)
    ]
    assert report.needs_retry
    assert await _run_dates(db_session, ids["moody"]) == []
    assert await _run_dates(db_session, ids["plain"]) == [D0]
    assert await _rows(db_session, ids["moody"]) == []

    db_session.add(
        MarketMoodDay(
            trade_date=D0,
            score=Decimal("55.00"),
            regime="neutral",
            components=[],
            weights_version=None,
            null_reason=None,
            computed_at=NOW,
        )
    )
    await db_session.commit()
    retry = await run_models(db_sessionmaker, night_of(D0), entrants=specs)
    assert [(r.strategy_code, r.session_date) for r in retry.processed] == [("moody", D0)]
    assert retry.stopped == ()


async def test_a_trading_day_past_its_close_with_no_candles_is_retryable(
    db_session: AsyncSession, db_sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    """R-I: at 23:50 on D1 with only D0's candles, the run books D0 and
    reports D1 as awaited, so the job records a retryable failure."""
    a = await make_instrument(db_session)
    await make_bar(db_session, a, D0, close="100")
    strategy = Scripted(by_day({D0: [w(a, "0.5")]}))
    spec = spec_for(strategy)
    await launch(db_session, [spec], D0)

    report = await run_models(db_sessionmaker, night_of(D1), entrants=[spec])
    assert [r.session_date for r in report.processed] == [D0]
    assert report.awaiting == D1
    assert report.needs_retry
    # Before the close the day is not yet owed.
    early = await run_models(db_sessionmaker, FakeClock(ist(D1, 7, 15)), entrants=[spec])
    assert early.awaiting is None


async def test_the_snapshot_is_upserted_after_the_sessions_fills(
    db_session: AsyncSession, db_sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    """R-H step 3: the 18:45 snapshot of D1 (before the runner books D1's
    fill) is replaced by one valued after it: cash = the ledger, invested =
    4,877 x 100.06, total = cash + 4,877 x the ₹100 close."""
    a = await make_instrument(db_session)
    await make_bar(db_session, a, D0, close="100")
    await make_bar(db_session, a, D1, close="100")
    strategy = Scripted(by_day({D0: [w(a, "0.5")]}))
    spec = spec_for(strategy)
    pid = (await launch(db_session, [spec], D0))[strategy.code]
    await run_models(db_sessionmaker, night_of(D0), through=D0, entrants=[spec])

    sessions = await sessions_for(AssetClass.NSE_EQUITY, db_session)
    early = await write_snapshot(
        db_session, FakeClock(ist(D1, 18, 45)), portfolio_id=pid, day=D1, sessions=sessions
    )
    await db_session.commit()
    assert early is not None and early.cash == Decimal("1000000.0000")

    await run_models(db_sessionmaker, night_of(D1), through=D1, entrants=[spec])
    snap = await db_session.scalar(
        select(PortfolioSnapshot)
        .where(PortfolioSnapshot.portfolio_id == pid, PortfolioSnapshot.snapshot_date == D1)
        .execution_options(populate_existing=True)
    )
    assert snap is not None
    cash = await balance(db_session, pid)
    assert snap.cash == cash
    assert snap.invested == Decimal("487992.6200")  # 4,877 x 100.06
    assert snap.total_value == cash + Decimal("487700")


async def test_an_exit_triple_stops_the_portfolio_before_any_signal(
    db_session: AsyncSession, db_sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    """R-H / T1-R3: a `TargetPosition` carrying target/stop/exit_date is
    refused on `select`'s output; nothing is signalled or booked."""
    a = await make_instrument(db_session)
    await make_bar(db_session, a, D0, close="100")
    triple = TargetPosition(
        instrument_id=a,
        weight=Decimal("0.5"),
        target=Decimal("120"),
        stop=Decimal("90"),
        exit_date=date(2026, 3, 1),
    )
    strategy = Scripted(by_day({D0: [triple]}))
    spec = spec_for(strategy)
    pid = (await launch(db_session, [spec], D0))[strategy.code]

    report = await run_models(db_sessionmaker, night_of(D0), entrants=[spec])
    [stop] = report.stopped
    assert not stop.retryable and "exit plan" in stop.reason
    assert await _run_dates(db_session, pid) == []
    assert await _rows(db_session, pid) == []


async def test_an_exit_triple_on_a_held_name_is_refused_too(db_session: AsyncSession) -> None:
    """Task 1 review F1: the planner drops the triple on a top-up, so the
    refusal must read `select`'s output. A held name with a triple raises."""
    a = await make_instrument(db_session)
    await make_bar(db_session, a, D0, close="100")
    triple = TargetPosition(
        instrument_id=a,
        weight=Decimal("0.9"),
        target=Decimal("120"),
        stop=Decimal("90"),
        exit_date=date(2026, 3, 1),
    )
    with pytest.raises(ValueError, match="exit plan"):
        await plan_signal(
            db_session,
            Scripted(by_day({D0: [triple]})),
            day=D0,
            book={a: Decimal("10")},
            equity=Decimal("1000000.00"),
        )


async def test_an_index_target_is_refused(db_session: AsyncSession) -> None:
    index = await make_instrument(db_session, asset_class=AssetClass.NSE_INDEX)
    with pytest.raises(ValueError, match="index"):
        await plan_signal(
            db_session,
            Scripted(by_day({D0: [w(index, "0.5")]})),
            day=D0,
            book={},
            equity=Decimal("1000000.00"),
        )


async def test_the_book_names_the_listing_trading_that_day_before_the_migration(
    db_session: AsyncSession, db_sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    """T1-R1: OLD is held when it moves to NEW on Monday 01-12, and the
    engine has not migrated the holding (successions are pinned off in the
    suite). The book a weekly `select` sees on that Monday names NEW, the
    listing trading that day, as the backtester's book does. Launched on the
    Wednesday before, so no signal is pending across the switch."""
    old = await make_instrument(db_session)
    new = await make_instrument(db_session)
    wednesday, thursday, friday, monday = (
        date(2026, 1, 7),
        date(2026, 1, 8),
        date(2026, 1, 9),
        date(2026, 1, 12),
    )
    for day in (wednesday, thursday, friday):
        await make_bar(db_session, old, day, close="100")
    await make_bar(db_session, new, monday, close="100")
    old_row = await db_session.get(Instrument, old)
    new_row = await db_session.get(Instrument, new)
    assert old_row is not None and new_row is not None
    await make_succession(db_session, old_row, new_row, monday)

    async def follow(as_of: date, data: PointInTimeData) -> list[TargetPosition]:
        return [w(await data.current_listing(old), "0.5")]

    strategy = Scripted(follow, rebalance=RebalanceSchedule.WEEKLY)
    spec = spec_for(strategy)
    pid = (await launch(db_session, [spec], wednesday))[strategy.code]

    report = await run_models(db_sessionmaker, night_of(monday), entrants=[spec])
    assert [r.session_date for r in report.processed] == [wednesday, thursday, friday, monday]
    assert strategy.calls == [wednesday, monday]
    assert strategy.books == [frozenset(), frozenset({new})]
    holding = await db_session.scalar(select(Holding).where(Holding.portfolio_id == pid))
    assert holding is not None and holding.instrument_id == old  # not migrated here


@pytest.mark.parametrize(
    ("kind", "applied", "expected_runs", "expected_stop"),
    [
        # A split ex D3 already applied: D2 cannot be booked honestly.
        ("split", True, [D0, D1], (D2, False)),
        # The same split not yet applied: D2 books, D3 waits for the applier.
        ("split", False, [D0, D1, D2], (D3, True)),
        # A dividend ex D3 already applied, on a name D2 only holds: an early
        # credit, not a stop (T6-R13). D3's own dividend is applied too.
        ("dividend", True, [D0, D1, D2, D3], None),
    ],
)
async def test_a_catch_up_across_an_applied_action(
    db_session: AsyncSession,
    db_sessionmaker: async_sessionmaker[AsyncSession],
    kind: str,
    applied: bool,
    expected_runs: list[date],
    expected_stop: tuple[date, bool] | None,
) -> None:
    """T6-R5/T6-R11/T6-R13. A is held after D1; D2 and D3 are booked late."""
    a = await make_instrument(db_session)
    for day in (D0, D1, D2, D3):
        await make_bar(db_session, a, day, close="100")
    strategy = Scripted(by_day({D0: [w(a, "0.5")]}), rebalance=RebalanceSchedule.WEEKLY)
    spec = spec_for(strategy)
    pid = (await launch(db_session, [spec], D0))[strategy.code]
    await run_models(db_sessionmaker, night_of(D1), through=D1, entrants=[spec])
    db_session.add(
        CorporateAction(
            instrument_id=a,
            isin="INEXXXXXXXXX",
            symbol="A",
            ex_date=D3,
            record_date=None,
            kind=kind,
            price_factor=Decimal("0.2") if kind == "split" else None,
            dividend_amount=Decimal("5.0000") if kind == "dividend" else None,
            subject=kind,
            created_at=NOW,
            applied_at=ist(D3, 8, 45) if applied else None,
        )
    )
    await db_session.commit()

    report = await run_models(db_sessionmaker, night_of(D3), entrants=[spec])
    assert await _run_dates(db_session, pid) == expected_runs
    if expected_stop is None:
        assert report.stopped == ()
    else:
        [stop] = report.stopped
        assert (stop.session_date, stop.retryable) == expected_stop
        assert ("manual replay" in stop.reason) is (not expected_stop[1])
        assert ("waiting for the applier" in stop.reason) is expected_stop[1]
        assert ("needs_replay=1" in report.detail()) is (not expected_stop[1])


async def test_a_holding_already_migrated_past_the_session_stops_the_catch_up(
    db_session: AsyncSession, db_sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    """T6-R5, successions: the book already holds NEW, the successor of a
    switch effective D3. Booking D2 after that would be booking a session
    the engine has already migrated past."""
    other = await make_instrument(db_session)
    new = await make_instrument(db_session)
    for day in (D0, D1, D2, D3):
        await make_bar(db_session, new, day, close="100")
    strategy = Scripted(by_day({D0: [w(new, "0.5")]}), rebalance=RebalanceSchedule.WEEKLY)
    spec = spec_for(strategy)
    pid = (await launch(db_session, [spec], D0))[strategy.code]
    await run_models(db_sessionmaker, night_of(D1), through=D1, entrants=[spec])
    other_row = await db_session.get(Instrument, other)
    new_row = await db_session.get(Instrument, new)
    assert other_row is not None and new_row is not None
    await make_succession(db_session, other_row, new_row, D3)
    await db_session.commit()

    report = await run_models(db_sessionmaker, night_of(D3), entrants=[spec])
    [stop] = report.stopped
    assert (stop.session_date, stop.retryable) == (D2, False)
    assert "succession" in stop.reason
    assert await _run_dates(db_session, pid) == [D0, D1]


async def test_a_sell_whose_holding_awaits_its_migration_stops_retryably(
    db_session: AsyncSession, db_sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    """T1-R1, the fill side. A removal of OLD signalled on D1 is re-pointed
    to NEW, effective D2; the holding is still on OLD (the engine has not
    migrated it). The runner does not migrate holdings itself: it stops the
    portfolio retryably at D2 until the engine's migration runs."""
    old = await make_instrument(db_session)
    new = await make_instrument(db_session)
    await make_bar(db_session, old, D0, close="100")
    await make_bar(db_session, old, D1, close="100")
    await make_bar(db_session, new, D2, close="100")
    old_row = await db_session.get(Instrument, old)
    new_row = await db_session.get(Instrument, new)
    assert old_row is not None and new_row is not None
    await make_succession(db_session, old_row, new_row, D2)
    strategy = Scripted(by_day({D0: [w(old, "0.5")]}))  # D1 selects nothing
    spec = spec_for(strategy)
    pid = (await launch(db_session, [spec], D0))[strategy.code]

    report = await run_models(db_sessionmaker, night_of(D2), entrants=[spec])
    [stop] = report.stopped
    assert (stop.session_date, stop.retryable) == (D2, True)
    assert "migration" in stop.reason
    assert "retry[" in report.detail()
    assert await _run_dates(db_session, pid) == [D0, D1]
    removal = next(s for s in await _rows(db_session, pid) if s.signal_date == D1)
    assert (removal.instrument_id, removal.status) == (old, "pending")  # rolled back whole


async def test_the_book_converts_an_unmigrated_holding_through_the_switch_factor(
    db_session: AsyncSession,
) -> None:
    """T1-R1 with a factor: 4,877 OLD at a 1:5 switch (factor 0.2) is
    4,877 / 0.2 = 24,385 NEW in the book, as the migration would make it."""
    from paperbull.recommendations.arena.runner import book_and_equity

    old = await make_instrument(db_session)
    new = await make_instrument(db_session)
    await make_bar(db_session, old, D0, close="100")
    await make_bar(db_session, new, D1, close="20")
    old_row = await db_session.get(Instrument, old)
    new_row = await db_session.get(Instrument, new)
    assert old_row is not None and new_row is not None
    await make_succession(db_session, old_row, new_row, D1, factor="0.2")
    strategy = Scripted(by_day({}))
    pid = (await launch(db_session, [spec_for(strategy)], D0))[strategy.code]
    db_session.add(
        Holding(
            portfolio_id=pid,
            instrument_id=old,
            qty=Decimal("4877"),
            avg_cost=Decimal("100.0000"),
            realised_pnl=Decimal("0.00"),
            opened_at=NOW,
            updated_at=NOW,
        )
    )
    await db_session.flush()
    book, equity = await book_and_equity(db_session, pid, D1)
    assert book == {new: Decimal("24385.00000000")}
    # Valued in NEW's shares at NEW's close: 1,000,000 + 24,385 x 20.
    assert equity == Decimal("1487700.00")


async def test_carry_signal_rescales_whole_positions_and_follows_a_factored_switch(
    db_session: AsyncSession,
) -> None:
    """R-H, `carry_signal` directly. A whole-position sell keeps its
    fractional rescale (the fill reads the holding anyway); a fixed buy
    across a factored switch is re-pointed and rescaled, its limit rounded
    down; a switch effective by the signal date is not followed again."""
    from paperbull.recommendations.arena.runner import carry_signal

    old = await make_instrument(db_session)
    new = await make_instrument(db_session)
    held = await make_instrument(db_session)
    old_row = await db_session.get(Instrument, old)
    new_row = await db_session.get(Instrument, new)
    assert old_row is not None and new_row is not None
    await make_succession(db_session, old_row, new_row, D2, factor="0.4")
    db_session.add(
        CorporateAction(
            instrument_id=held,
            isin="INEYYYYYYYYY",
            symbol="H",
            ex_date=D2,
            record_date=None,
            kind="bonus",
            price_factor=Decimal("0.4"),
            dividend_amount=None,
            subject="Bonus 3:2",
            created_at=NOW,
            applied_at=None,
        )
    )
    await db_session.flush()

    sell = ModelSignal(
        portfolio_id=1,
        signal_date=D1,
        fill_date=D2,
        instrument_id=held,
        side="sell",
        qty=Decimal("5"),
        whole_position=True,
        reason="removal",
        reference_close=None,
        dont_chase_limit=None,
        status="pending",
    )
    carried = await carry_signal(db_session, sell, D2)
    assert (carried.instrument_id, carried.qty, carried.limit) == (held, Decimal("12.5"), None)

    buy = ModelSignal(
        portfolio_id=1,
        signal_date=D1,
        fill_date=D2,
        instrument_id=old,
        side="buy",
        qty=Decimal("5"),
        whole_position=False,
        reason="entry",
        reference_close=Decimal("100.0000"),
        dont_chase_limit=Decimal("102.0050"),
        status="pending",
    )
    carried = await carry_signal(db_session, buy, D2)
    # 5 / 0.4 = 12.5 -> 12 whole shares; 102.0050 x 0.4 = 40.802 -> 40.8020.
    assert (carried.instrument_id, carried.qty, carried.reference_close, carried.limit) == (
        new,
        Decimal("12"),
        Decimal("40.0000"),
        Decimal("40.8020"),
    )
    late = ModelSignal(
        portfolio_id=1,
        signal_date=D2,
        fill_date=D3,
        instrument_id=old,
        side="buy",
        qty=Decimal("5"),
        whole_position=False,
        reason="entry",
        reference_close=None,
        dont_chase_limit=None,
        status="pending",
    )
    carried = await carry_signal(db_session, late, D3)
    assert (carried.instrument_id, carried.qty) == (old, Decimal("5"))


async def test_two_listings_of_one_company_in_one_selection_are_refused(
    db_session: AsyncSession,
) -> None:
    old = await make_instrument(db_session)
    new = await make_instrument(db_session)
    old_row = await db_session.get(Instrument, old)
    new_row = await db_session.get(Instrument, new)
    assert old_row is not None and new_row is not None
    await make_succession(db_session, old_row, new_row, D1)
    with pytest.raises(ValueError, match="one company"):
        await plan_signal(
            db_session,
            Scripted(by_day({D1: [w(old, "0.3"), w(new, "0.3")]})),
            day=D1,
            book={},
            equity=Decimal("1000000.00"),
        )


async def test_a_portfolio_with_no_runnable_entrant_is_reported_not_run(
    db_session: AsyncSession, db_sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    a = await make_instrument(db_session)
    await make_bar(db_session, a, D0, close="100")
    strategy = Scripted(by_day({}), code="retired")
    await launch(db_session, [spec_for(strategy)], D0)
    report = await run_models(db_sessionmaker, night_of(D0), entrants=[])
    [stop] = report.stopped
    assert (stop.strategy_code, stop.retryable, stop.reason) == (
        "retired",
        False,
        "no runnable entrant",
    )
    assert "STOP[retired@None]" in report.detail()


async def test_an_empty_candle_table_reports_nothing_to_run(
    db_session: AsyncSession, db_sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    report = await run_models(db_sessionmaker, FakeClock(ist(D0, 7, 15)), entrants=[])
    assert (report.processed, report.stopped, report.through) == ((), (), None)


async def _split_on_d2_fixture(
    db_session: AsyncSession,
    db_sessionmaker: async_sessionmaker[AsyncSession],
) -> tuple[int, int, EntrantSpec]:
    """The review's C1(b) case. A is bought on D1 at 4,877 (50 %); D1's
    rebalance asks for 60 %, a top-up of 970 (floor(E1 x 0.6 / 102.51) =
    5,847, E1 about ₹9,99,128); a 1:5 split goes ex on D2, the top-up's fill
    day. Right answer: 4,877 x 5 + 970 / 0.2 = **29,235** shares."""
    a = await make_instrument(db_session)
    await make_bar(db_session, a, D0, close="100")
    await make_bar(db_session, a, D1, close="100")
    await make_bar(db_session, a, D2, close="20", open_="20")
    db_session.add(
        CorporateAction(
            instrument_id=a,
            isin="INEXXXXXXXXX",
            symbol="A",
            ex_date=D2,
            record_date=None,
            kind="split",
            price_factor=Decimal("0.2"),
            dividend_amount=None,
            subject="Face value split from Rs 10 to Rs 2",
            created_at=NOW,
            applied_at=None,
        )
    )
    strategy = Scripted(by_day({D0: [w(a, "0.5")], D1: [w(a, "0.6")], D2: [w(a, "0.6")]}))
    spec = spec_for(strategy)
    pid = (await launch(db_session, [spec], D0))[strategy.code]
    await run_models(db_sessionmaker, night_of(D1), through=D1, entrants=[spec])
    top_up = next(s for s in await _rows(db_session, pid) if s.signal_date == D1)
    assert (top_up.side, top_up.reason, top_up.qty) == ("buy", "resize", Decimal("970"))
    return a, pid, spec


async def _apply(sm: async_sessionmaker[AsyncSession], redis: Redis, at: datetime) -> None:
    async with sm() as session:
        await apply_due_corporate_actions(session, FakeClock(at), redis=redis)
        await session.commit()


async def _held(db_session: AsyncSession, pid: int) -> Decimal | None:
    held: Decimal | None = await db_session.scalar(
        select(Holding.qty)
        .where(Holding.portfolio_id == pid)
        .execution_options(populate_existing=True)
    )
    return held


async def test_a_split_on_the_fill_day_with_the_applier_first_books_29235(
    db_session: AsyncSession,
    db_sessionmaker: async_sessionmaker[AsyncSession],
    redis_client: Redis,
) -> None:
    """The normal order: the 08:45 applier scales 4,877 to 24,385, then
    23:50 books the rescaled top-up of 4,850."""
    _a, pid, spec = await _split_on_d2_fixture(db_session, db_sessionmaker)
    await _apply(db_sessionmaker, redis_client, ist(D2, 8, 45))
    report = await run_models(db_sessionmaker, night_of(D2), through=D2, entrants=[spec])
    assert report.stopped == ()
    assert await _held(db_session, pid) == Decimal("29235")


async def test_a_split_on_the_fill_day_with_the_runner_first_waits_then_books_29235(
    db_session: AsyncSession,
    db_sessionmaker: async_sessionmaker[AsyncSession],
    redis_client: Redis,
) -> None:
    """C1(a), T6-R11: an evening herd runs the runner before D2's applier.
    It must wait (retryably), not book the top-up onto the unscaled 4,877.
    Before T12-R4 the applier would then have scaled that too, to 48,635
    (19,400 phantom shares); it now scales only the ex-date's 4,877, and the
    wait still keeps D2's sizing off an unscaled book. After the applier,
    the next tick books 29,235."""
    _a, pid, spec = await _split_on_d2_fixture(db_session, db_sessionmaker)
    early = await run_models(db_sessionmaker, night_of(D2), through=D2, entrants=[spec])
    [stop] = early.stopped
    assert (stop.session_date, stop.retryable) == (D2, True)
    assert "waiting for the applier" in stop.reason
    assert await _held(db_session, pid) == Decimal("4877")

    await _apply(db_sessionmaker, redis_client, ist(D2, 23, 55))
    later = await run_models(db_sessionmaker, night_of(D2), through=D2, entrants=[spec])
    assert later.stopped == ()
    assert await _held(db_session, pid) == Decimal("29235")


async def test_an_action_applied_on_its_own_ex_date_lets_that_session_book(
    db_session: AsyncSession, db_sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    """Review M1: a dividend going ex on D2, applied at 08:45 on D2, is the
    ordinary day. Booking D2 at 23:50 proceeds; a `>=` in T6-R5's
    `ex_date > D` would stop it for good."""
    a = await make_instrument(db_session)
    for day in (D0, D1, D2):
        await make_bar(db_session, a, day, close="100")
    strategy = Scripted(by_day({D0: [w(a, "0.5")], D1: [w(a, "0.5")], D2: [w(a, "0.5")]}))
    spec = spec_for(strategy)
    pid = (await launch(db_session, [spec], D0))[strategy.code]
    await run_models(db_sessionmaker, night_of(D1), through=D1, entrants=[spec])
    db_session.add(
        CorporateAction(
            instrument_id=a,
            isin="INEXXXXXXXXX",
            symbol="A",
            ex_date=D2,
            record_date=None,
            kind="dividend",
            price_factor=None,
            dividend_amount=Decimal("5.0000"),
            subject="Dividend - Rs 5 Per Share",
            created_at=NOW,
            applied_at=ist(D2, 8, 45),
        )
    )
    await db_session.commit()
    report = await run_models(db_sessionmaker, night_of(D2), through=D2, entrants=[spec])
    assert report.stopped == ()
    assert await _run_dates(db_session, pid) == [D0, D1, D2]


async def test_a_suspended_instrument_is_a_declined_signal_not_a_stop(
    db_session: AsyncSession, db_sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    """Review M4: `execute_fill` refuses a suspended instrument. The runner
    records a `suspended` decline, books the session, and goes on."""
    a = await make_instrument(db_session)
    await make_bar(db_session, a, D0, close="100")
    await make_bar(db_session, a, D1, close="100")
    strategy = Scripted(by_day({D0: [w(a, "0.5")]}))
    spec = spec_for(strategy)
    pid = (await launch(db_session, [spec], D0))[strategy.code]
    await db_session.execute(
        text("UPDATE instruments SET is_suspended = true WHERE id = :a"), {"a": a}
    )
    await db_session.commit()
    report = await run_models(db_sessionmaker, night_of(D1), entrants=[spec])
    assert report.stopped == ()
    assert await _run_dates(db_session, pid) == [D0, D1]
    entry = next(s for s in await _rows(db_session, pid) if s.signal_date == D0)
    assert (entry.status, entry.decline_reason) == ("declined", "suspended")
    assert await db_session.scalar(select(func.count()).select_from(Order)) == 0


async def test_any_other_engine_refusal_is_a_declined_signal_not_a_stop(
    db_session: AsyncSession,
    db_sessionmaker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review M4: an `OrderNotFillable` from `execute_fill` (a sell whose
    charges overdraw, an index) is rolled back to its savepoint and
    recorded as `engine_refused`; no `Order` survives."""
    from paperbull.recommendations.arena import runner as runner_module
    from paperbull.trading.errors import OrderNotFillable

    async def refuse(*args: object, **kwargs: object) -> None:
        raise OrderNotFillable("Filling order 1 would leave cash at -3.00, below zero.")

    monkeypatch.setattr(runner_module, "execute_fill", refuse)
    a = await make_instrument(db_session)
    await make_bar(db_session, a, D0, close="100")
    await make_bar(db_session, a, D1, close="100")
    strategy = Scripted(by_day({D0: [w(a, "0.5")]}))
    spec = spec_for(strategy)
    pid = (await launch(db_session, [spec], D0))[strategy.code]
    report = await run_models(db_sessionmaker, night_of(D1), entrants=[spec])
    assert report.stopped == ()
    entry = next(s for s in await _rows(db_session, pid) if s.signal_date == D0)
    assert (entry.status, entry.decline_reason) == ("declined", "engine_refused")
    assert await db_session.scalar(select(func.count()).select_from(Order)) == 0


async def test_an_untimed_special_session_is_booked_with_its_snapshot(
    db_session: AsyncSession, db_sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    """Review M5: a Muhurat-style session the calendar announces with no
    timings (Sunday 2026-01-11 here) has candles, so the runner books it,
    and now snapshots it like the backtester's curve has it."""
    sunday = date(2026, 1, 11)
    db_session.add(
        CalendarRow(
            day=sunday,
            is_trading=True,
            open_time=None,
            close_time=None,
            session_note="Muhurat trading",
        )
    )
    a = await make_instrument(db_session)
    for day in (date(2026, 1, 9), sunday):
        await make_bar(db_session, a, day, close="100")
    strategy = Scripted(by_day({}), rebalance=RebalanceSchedule.WEEKLY)
    spec = spec_for(strategy)
    pid = (await launch(db_session, [spec], date(2026, 1, 9)))[strategy.code]
    report = await run_models(db_sessionmaker, night_of(sunday), entrants=[spec])
    assert [(r.session_date, r.snapshot) for r in report.processed] == [
        (date(2026, 1, 9), True),
        (sunday, True),
    ]
    snap = await db_session.scalar(
        select(PortfolioSnapshot).where(
            PortfolioSnapshot.portfolio_id == pid, PortfolioSnapshot.snapshot_date == sunday
        )
    )
    assert snap is not None and snap.total_value == Decimal("1000000.0000")


async def test_an_open_beyond_the_band_with_no_action_recorded_stops_retryably(
    db_session: AsyncSession, db_sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    """Review M6: A opens at ₹20 against a ₹100 reference and no split is on
    file: possibly an action NSE has not published yet. The portfolio waits
    (retryably); once the split is filed and applied, the session books."""
    a = await make_instrument(db_session)
    await make_bar(db_session, a, D0, close="100")
    await make_bar(db_session, a, D1, close="20", open_="20")
    strategy = Scripted(by_day({D0: [w(a, "0.5")]}))
    spec = spec_for(strategy)
    pid = (await launch(db_session, [spec], D0))[strategy.code]
    report = await run_models(db_sessionmaker, night_of(D1), entrants=[spec])
    [stop] = report.stopped
    assert (stop.session_date, stop.retryable) == (D1, True)
    assert "possible unrecorded action" in stop.reason
    assert await _run_dates(db_session, pid) == [D0]

    db_session.add(
        CorporateAction(
            instrument_id=a,
            isin="INEXXXXXXXXX",
            symbol="A",
            ex_date=D1,
            record_date=None,
            kind="split",
            price_factor=Decimal("0.2"),
            dividend_amount=None,
            subject="Face value split from Rs 10 to Rs 2",
            created_at=NOW,
            applied_at=ist(D1, 23, 55),
        )
    )
    await db_session.commit()
    again = await run_models(db_sessionmaker, night_of(D1), entrants=[spec])
    assert again.stopped == ()
    [(order, _f)] = await _fills(db_session, pid)
    assert order.qty == Decimal("24385")  # 4,877 / 0.2


async def test_a_partial_applier_run_that_reached_this_portfolio_lets_it_book(
    db_session: AsyncSession, db_sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    """C1, T6-R11: the applier scaled this portfolio (its own
    `corporate_action_applications` row) but another portfolio failed, so
    the global `applied_at` is still NULL. This portfolio is not kept
    waiting: it books D2, 29,235."""
    a, pid, spec = await _split_on_d2_fixture(db_session, db_sessionmaker)
    action_id = await db_session.scalar(
        select(CorporateAction.id).where(CorporateAction.instrument_id == a)
    )
    await db_session.execute(
        text("UPDATE holdings SET qty = 24385, avg_cost = 20.0120 WHERE portfolio_id = :p"),
        {"p": pid},
    )
    await db_session.execute(
        text(
            "INSERT INTO corporate_action_applications (corporate_action_id, portfolio_id, "
            "applied_at) VALUES (:c, :p, :t)"
        ),
        {"c": action_id, "p": pid, "t": ist(D2, 8, 45)},
    )
    await db_session.commit()
    report = await run_models(db_sessionmaker, night_of(D2), through=D2, entrants=[spec])
    assert report.stopped == ()
    assert await _held(db_session, pid) == Decimal("29235")


async def test_an_up_gap_is_not_an_unrecorded_action(
    db_session: AsyncSession, db_sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    """Re-review N1, T6-R22: a split or bonus only moves the price down, so a
    removal opening 30 % up on D2 simply sells."""
    a = await make_instrument(db_session)
    await make_bar(db_session, a, D0, close="100")
    await make_bar(db_session, a, D1, close="100")
    await make_bar(db_session, a, D2, close="130", open_="130")
    strategy = Scripted(by_day({D0: [w(a, "0.5")]}))  # D1 selects nothing: a removal
    spec = spec_for(strategy)
    pid = (await launch(db_session, [spec], D0))[strategy.code]
    report = await run_models(db_sessionmaker, night_of(D2), entrants=[spec])
    assert report.stopped == ()
    sells = [o.qty for o, _f in await _fills(db_session, pid) if o.side == "sell"]
    assert sells == [HALF_AT_100]


async def test_a_gap_stop_that_persists_escalates_to_needs_replay(
    db_session: AsyncSession, db_sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    """T6-R22: a genuine down-gap never clears by itself. Once three later
    sessions have printed with it still unresolved, the stop is reported as
    needing a person (`needs_replay`), not as a routine retry."""
    a = await make_instrument(db_session)
    await make_bar(db_session, a, D0, close="100")
    for day in (D1, D2, D3, D4):
        await make_bar(db_session, a, day, close="20", open_="20")
    strategy = Scripted(by_day({D0: [w(a, "0.5")]}))
    spec = spec_for(strategy)
    await launch(db_session, [spec], D0)
    report = await run_models(db_sessionmaker, night_of(D4), entrants=[spec])
    [stop] = report.stopped
    assert (stop.session_date, stop.retryable) == (D1, False)
    assert "possible unrecorded action" in stop.reason and "3 later sessions" in stop.reason
    assert report.detail().startswith("needs_replay=1 ")


async def test_a_calendar_session_with_no_candles_is_waited_for_never_skipped(
    db_session: AsyncSession, db_sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    """Re-review N3, T6-R21, the late-backfill shape that used to skip a day:
    D1's bhavcopy is missing while D2 and D3 have printed. The runner books
    D0 and waits at D1 (retryably), rather than booking D2 and losing D1 for
    good. Once D1 is backfilled, D1, D2 and D3 are booked in order."""
    a = await make_instrument(db_session)
    for day in (D0, D2, D3):
        await make_bar(db_session, a, day, close="100")
    strategy = Scripted(by_day({d: [w(a, "0.5")] for d in (D0, D1, D2, D3)}))
    spec = spec_for(strategy)
    pid = (await launch(db_session, [spec], D0))[strategy.code]

    report = await run_models(db_sessionmaker, night_of(D3), entrants=[spec])
    [stop] = report.stopped
    assert (stop.session_date, stop.retryable) == (D2, True)
    assert f"{D1} is a calendar trading session with no candles" in stop.reason
    assert await _run_dates(db_session, pid) == [D0]

    await make_bar(db_session, a, D1, close="100")
    await db_session.commit()
    again = await run_models(db_sessionmaker, night_of(D3), entrants=[spec])
    assert again.stopped == ()
    assert await _run_dates(db_session, pid) == [D0, D1, D2, D3]


async def test_the_sweeps_hold_back_names_what_the_next_booking_holds_and_trades(
    db_session: AsyncSession, db_sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    """T11-R1: `live_data.hold_backs`, the 08:45 sweep's `hold_back`, is the
    runner's own `touched` at the first unbooked session.

    After D0 the book holds nothing and its one signal buys A, so an action
    reaches it only through A: the outstanding signal alone (`traded`).
    After D1 it holds A (`held`), and D1's re-selection signals the sale of A
    and the purchase of B, so A and B."""
    from paperbull.recommendations.arena.live_data import hold_backs
    from paperbull.trading.corporate_actions import HoldBack

    a = await make_instrument(db_session)
    b = await make_instrument(db_session)
    await make_bar(db_session, a, D0, close="100")
    await make_bar(db_session, b, D0, close="100")
    strategy = Scripted(by_day({D0: [w(a, "0.5")], D1: [w(b, "0.5")]}))
    pid = (await launch(db_session, [spec_for(strategy)], D0))[strategy.code]
    sessions = await sessions_for(AssetClass.NSE_EQUITY, db_session)

    await run_models(db_sessionmaker, night_of(D0), entrants=[spec_for(strategy)])
    assert await hold_backs(db_session, sessions) == {
        pid: HoldBack(first_unbooked=D1, instruments=frozenset({a}))
    }

    await make_bar(db_session, a, D1, close="100")
    await make_bar(db_session, b, D1, close="100")
    await db_session.commit()
    await run_models(db_sessionmaker, night_of(D1), entrants=[spec_for(strategy)])
    assert await hold_backs(db_session, sessions) == {
        pid: HoldBack(first_unbooked=D2, instruments=frozenset({a, b}))
    }


async def test_a_signal_re_pointed_to_a_successor_waits_for_the_successors_action(
    db_session: AsyncSession, db_sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    """T12-R3, the re-pointed arm of `touched` (the T11 re-review's N-4). On
    D0 the model signals a buy of OLD; OLD moves to NEW effective D1, the
    fill date, so D1's fill re-points to NEW. A ₹5 dividend on NEW goes ex
    D1 and is not applied yet. The book holds nothing and the signal names
    OLD, so only `listing_on(OLD, D1) = NEW` puts NEW in what D1 touches:
    the runner waits for the applier, retryably, and books D0 only. Without
    that arm it books D1 before the dividend reaches it."""
    old = await make_instrument(db_session)
    new = await make_instrument(db_session)
    await make_bar(db_session, old, D0, close="100")
    await make_bar(db_session, new, D1, close="100")
    old_row = await db_session.get(Instrument, old)
    new_row = await db_session.get(Instrument, new)
    assert old_row is not None and new_row is not None
    await make_succession(db_session, old_row, new_row, D1)
    db_session.add(
        CorporateAction(
            instrument_id=new,
            isin="INEXXXXXXXXX",
            symbol="NEW",
            ex_date=D1,
            record_date=None,
            kind="dividend",
            price_factor=None,
            dividend_amount=Decimal("5.0000"),
            subject="dividend",
            created_at=NOW,
            applied_at=None,
        )
    )
    strategy = Scripted(by_day({D0: [w(old, "0.5")]}))
    pid = (await launch(db_session, [spec_for(strategy)], D0))[strategy.code]

    report = await run_models(db_sessionmaker, night_of(D1), entrants=[spec_for(strategy)])

    assert await _run_dates(db_session, pid) == [D0]
    [stop] = report.stopped
    assert (stop.session_date, stop.retryable) == (D1, True)
    assert "waiting for the applier" in stop.reason
