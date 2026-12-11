"""The central property of M3e Task 6: the live runner, session by session
from launch, books what `run_simulation` simulates.

One deterministic weekly strategy over three weeks at ₹10L, run both ways:

- fill for fill (date, instrument, side, quantity, price, charges, reason);
- decline for decline (date, instrument, reason, quantity, holding);
- equity for equity: every snapshot's `total_value` is the simulation's
  equity point for that day, and the final ledger balance its final cash.

The fixture is built to reach every path the runner shares with the
backtester: a removal, a top-up, an entry that needs the removal's
proceeds, a `CASH` refusal, a `DONT_CHASE` refusal, a `NO_FILL_BAR`
refusal, a `NO_SIGNAL_BAR` refusal, a `BELOW_ONE_SHARE` refusal, trims, and
§4.2 slippage with a material impact term (₹5 crore of daily turnover).

Stated constraints (plan, Task 6): no dividends (R-J: the engine credits
them and the backtester does not) and no instrument sold twice in one day
(`costs.py`'s DP equivalence) -- this fixture has no triggers, so neither
can occur. No corporate actions or successions either: the backtester reads
one end-adjusted price path, so share counts across a split are in
different units by design; the split and succession paths are pinned in
`test_runner.py`.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from paperbull.platform.clock import IST
from paperbull.recommendations.arena.models import ModelSignal
from paperbull.recommendations.arena.runner import run_models
from paperbull.research.backtest import BacktestRun, DeclineReason, run_simulation
from paperbull.research.pit import PointInTimeData
from paperbull.research.strategy import RebalanceSchedule, TargetPosition
from paperbull.trading.charge_repository import rates_for
from paperbull.trading.ledger import balance
from paperbull.trading.models import Fill, Order, PortfolioSnapshot
from tests.recommendations.arena_fixtures import (
    Scripted,
    launch,
    make_bar,
    make_instrument,
    night_of,
    spec_for,
    w,
    weekdays,
)

DAYS = weekdays(date(2026, 1, 5), 15)  # Mon 01-05 .. Fri 01-23: three ISO weeks
MONDAYS = (DAYS[0], DAYS[5], DAYS[10])
TURNOVER = Decimal("50000000.00")
#: The two fixtures' final cash, from the simulation's fills by
#: `_simulated_cash` (measured once, 2026-12-12, and pinned): a change to
#: either path's cash arithmetic moves these, not only their agreement.
WEEKLY_FINAL_CASH = Decimal("718516.63")
DAILY_FINAL_CASH = Decimal("439565.17")  # ₹5 crore: a ₹4.5L order pays ~0.09 % of impact


def _q2(value: Decimal) -> str:
    return str(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


async def _seed(db: AsyncSession) -> dict[str, int]:
    ids = {name: await make_instrument(db, f"EQ{name}") for name in "ABCEFG"}
    for i, day in enumerate(DAYS):
        a_close = Decimal(100 + i)
        a_open = Decimal(99 + i) * Decimal("1.004")
        if i == 11:  # the Tuesday after week 3's entry: +3 % over Monday's ₹110
            a_open = Decimal("113.30")
        await make_bar(db, ids["A"], day, close=_q2(a_close), open_=_q2(a_open), turnover=TURNOVER)
        if i != 6:  # B prints nothing on week 2's fill day: NO_FILL_BAR
            b_close = Decimal(200) - Decimal("0.75") * i
            b_open = (Decimal(200) - Decimal("0.75") * (i - 1)) * Decimal("0.998")
            await make_bar(
                db, ids["B"], day, close=_q2(b_close), open_=_q2(b_open), turnover=TURNOVER
            )
        c_close = Decimal(50) + Decimal("0.4") * i
        await make_bar(db, ids["C"], day, close=_q2(c_close), turnover=TURNOVER)
        await make_bar(db, ids["E"], day, close="5000", turnover=TURNOVER)
        if i != 5:  # F has no bar on week 2's signal day: NO_SIGNAL_BAR
            await make_bar(db, ids["F"], day, close="20", turnover=TURNOVER)
        await make_bar(db, ids["G"], day, close="300", turnover=TURNOVER)
    await db.commit()
    return ids


def _strategy(ids: dict[str, int]) -> Scripted:
    table = {
        # Week 1: two entries; E's 0.4 % buys no ₹5,000 share (BELOW_ONE_SHARE).
        MONDAYS[0]: [w(ids["A"], "0.45"), w(ids["B"], "0.45"), w(ids["E"], "0.004")],
        # Week 2: A removed (its sale funds C), B topped up (no bar: NO_FILL_BAR),
        # C entered at 50 %, F has no signal bar, and G's 20 % finds the cash
        # gone after C (buys fill by ascending id): CASH.
        MONDAYS[1]: [
            w(ids["B"], "0.6"),
            w(ids["C"], "0.5"),
            w(ids["F"], "0.01"),
            w(ids["G"], "0.2"),
        ],
        # Week 3: B removed, A re-entered (opens +3 %: DONT_CHASE), C trimmed.
        MONDAYS[2]: [w(ids["A"], "0.3"), w(ids["C"], "0.3")],
    }

    async def picks(as_of: date, data: PointInTimeData) -> list[TargetPosition]:
        return table.get(as_of, [])

    return Scripted(picks, code="equivalence", rebalance=RebalanceSchedule.WEEKLY)


async def _run_both(
    db_session: AsyncSession,
    db_sessionmaker: async_sessionmaker[AsyncSession],
    make: Callable[[], Scripted],
) -> tuple[BacktestRun, int, Scripted]:
    rates = await rates_for(db_session, DAYS[-1])
    simulated = await run_simulation(db_session, make(), start=DAYS[0], end=DAYS[-1], rates=rates)
    await db_session.rollback()
    strategy = make()
    spec = spec_for(strategy)
    pid = (await launch(db_session, [spec], DAYS[0]))[strategy.code]
    report = await run_models(db_sessionmaker, night_of(DAYS[-1]), entrants=[spec])
    assert report.stopped == ()
    assert [r.session_date for r in report.processed] == DAYS
    return simulated, pid, strategy


async def _fills_of(db_session: AsyncSession, pid: int) -> list[tuple[object, ...]]:
    booked = (
        await db_session.execute(
            select(Order, Fill, ModelSignal.reason)
            .join(Fill, Fill.order_id == Order.id)
            .join(ModelSignal, ModelSignal.order_id == Order.id)
            .where(Order.portfolio_id == pid)
            .order_by(Fill.filled_at, Order.id)
        )
    ).tuples()
    return [
        (
            fill.filled_at.astimezone(IST).date(),
            order.instrument_id,
            order.side,
            order.qty,
            fill.price,
            fill.charges_total,
            reason,
        )
        for order, fill, reason in booked
    ]


def _simulated_cash(simulated: BacktestRun) -> Decimal:
    """The simulation's final cash, from its own fills alone (review M3):
    ₹10,00,000, less each buy's turnover and charges, plus each sell's
    turnover less its charges -- turnover at 4-dp price, rounded to the paisa
    as both the backtester and the engine round it."""
    cash = Decimal("1000000.00")
    for f in simulated.fills:
        turnover = (f.qty * f.price).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        cash += (-turnover if f.side == "buy" else turnover) - f.charge
    return cash


async def _equity_matches(
    db_session: AsyncSession, pid: int, simulated: BacktestRun, unpriced: set[date]
) -> Decimal:
    """Every snapshot's total value is the simulation's equity that day, and
    the ledger's final balance is the cash its fills leave. Returns it."""
    snapshots = {
        snap.snapshot_date: snap
        for snap in await db_session.scalars(
            select(PortfolioSnapshot).where(PortfolioSnapshot.portfolio_id == pid)
        )
    }
    assert sorted(snapshots) == [d for d in DAYS if d not in unpriced]
    curve = dict(simulated.equity_curve)
    for day, snap in snapshots.items():
        assert snap.total_value.quantize(Decimal("0.01")) == curve[day], day
    cash = _simulated_cash(simulated)
    assert await balance(db_session, pid) == cash
    return cash


async def test_the_runner_books_what_the_backtester_simulates(
    db_session: AsyncSession, db_sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    ids = await _seed(db_session)
    simulated, pid, strategy = await _run_both(db_session, db_sessionmaker, lambda: _strategy(ids))
    assert strategy.calls == list(MONDAYS)

    # ---- fills, fill for fill
    live = await _fills_of(db_session, pid)
    expected = [
        (f.trade_date, f.instrument_id, f.side, f.qty, f.price, f.charge, f.reason)
        for f in simulated.fills
    ]
    assert live == expected
    # The fixture really trades: two entries, a removal funding an entry, a
    # second removal and a trim.
    assert [(e[1], e[2], e[6]) for e in expected] == [
        (ids["A"], "buy", "entry"),
        (ids["B"], "buy", "entry"),
        (ids["A"], "sell", "removal"),
        (ids["C"], "buy", "entry"),
        (ids["B"], "sell", "removal"),
        (ids["C"], "sell", "resize"),
    ]

    # ---- declines, decline for decline
    declined = list(
        await db_session.scalars(
            select(ModelSignal).where(
                ModelSignal.portfolio_id == pid, ModelSignal.status == "declined"
            )
        )
    )
    at_signal = {DeclineReason.NO_SIGNAL_BAR, DeclineReason.BELOW_ONE_SHARE}
    live_declines = sorted(
        (
            row.signal_date if row.decline_reason in at_signal else row.fill_date,
            row.instrument_id,
            str(row.decline_reason),
            row.qty,
            row.held_at_decline,
        )
        for row in declined
    )
    simulated_declines = sorted(
        (d.trade_date, d.instrument_id, d.reason, d.qty, d.held)
        for d in simulated.declines
        # T6-R4: a held name's BELOW_ONE_SHARE rides on its liquidating sell row.
        if not (d.reason == DeclineReason.BELOW_ONE_SHARE and d.held > 0)
    )
    assert live_declines == simulated_declines
    reasons = {reason for _d, _i, reason, _q, _h in simulated_declines}
    assert reasons == {
        DeclineReason.BELOW_ONE_SHARE,
        DeclineReason.NO_SIGNAL_BAR,
        DeclineReason.NO_FILL_BAR,
        DeclineReason.CASH,
        DeclineReason.DONT_CHASE,
    }

    # ---- equity, day by day, and the final cash (B is unpriced on i=6)
    cash = await _equity_matches(db_session, pid, simulated, {DAYS[6]})
    assert cash == WEEKLY_FINAL_CASH


async def test_the_runner_matches_the_backtester_rebalancing_daily(
    db_session: AsyncSession, db_sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    """The weekly case above cannot see *when* equity is read: under a
    weekly cadence with a next-open fill, no rebalance session ever has
    fills of its own, so equity before and after them is the same number
    (Task 6 sabotage 2 did not fire on it). Daily, every rebalance follows
    the same session's fills, and sizing on equity before them changes the
    next day's resize quantities."""
    ids = await _seed(db_session)
    weights = ("0.30", "0.34", "0.26")

    def make() -> Scripted:
        async def picks(as_of: date, data: PointInTimeData) -> list[TargetPosition]:
            i = DAYS.index(as_of)
            return [w(ids["A"], weights[i % 3]), w(ids["C"], weights[(i + 1) % 3])]

        return Scripted(picks, code="daily_equivalence", rebalance=RebalanceSchedule.DAILY)

    simulated, pid, strategy = await _run_both(db_session, db_sessionmaker, make)
    assert strategy.calls == DAYS
    expected = [
        (f.trade_date, f.instrument_id, f.side, f.qty, f.price, f.charge, f.reason)
        for f in simulated.fills
    ]
    assert await _fills_of(db_session, pid) == expected
    assert len(expected) >= 20  # A and C resized on most of the 14 fill days
    declined = list(
        await db_session.scalars(
            select(ModelSignal).where(
                ModelSignal.portfolio_id == pid, ModelSignal.status == "declined"
            )
        )
    )
    assert sorted(
        (r.fill_date, r.instrument_id, str(r.decline_reason), r.qty, r.held_at_decline)
        for r in declined
    ) == sorted(
        (d.trade_date, d.instrument_id, d.reason, d.qty, d.held) for d in simulated.declines
    )
    cash = await _equity_matches(db_session, pid, simulated, set())
    assert cash == DAILY_FINAL_CASH
