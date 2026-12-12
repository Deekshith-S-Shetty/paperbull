"""Live results for the model portfolios (M3e Task 7, R-J).

Every figure is derived by hand from the literals here. CAGR follows
`score_curve`: n daily points span n - 1 return periods, annualised at 252,
so a three-point curve from V0 to V2 has CAGR `(V2 / V0) ** 126 - 1`.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from paperbull.market_data.series.keys import NIFTY_50
from paperbull.market_data.series.models import MarketSeriesPoint
from paperbull.platform.clock import FakeClock
from paperbull.recommendations.arena.live import (
    benchmark_live,
    live_declines,
    live_result,
    whole_months,
)
from paperbull.recommendations.arena.models import ModelSignal
from paperbull.recommendations.arena.repository import record_run
from paperbull.research.backtest import run_simulation
from paperbull.research.pit import PointInTimeData
from paperbull.research.strategy import RebalanceSchedule, TargetPosition
from paperbull.trading.charge_repository import rates_for
from paperbull.trading.models import Fill, Holding, Order, Portfolio, PortfolioSnapshot
from tests.recommendations.arena_fixtures import (
    NOW,
    Scripted,
    ist,
    launch,
    make_instrument,
    night_of,
    spec_for,
    w,
    weekdays,
)
from tests.recommendations.test_runner_equivalence import DAYS, _seed

CLOCK = FakeClock(NOW)
D0, D1, D2, D3 = date(2026, 1, 5), date(2026, 1, 6), date(2026, 1, 7), date(2026, 1, 8)


# ------------------------------------------------------------ whole_months --


@pytest.mark.parametrize(
    ("first", "last", "months"),
    [
        (date(2026, 1, 5), date(2026, 1, 5), 0),
        (date(2026, 1, 5), date(2027, 1, 4), 11),
        (date(2026, 1, 5), date(2027, 1, 5), 12),
        (date(2026, 1, 5), date(2026, 3, 4), 1),
        (date(2026, 1, 5), date(2026, 3, 5), 2),
        (date(2027, 1, 31), date(2027, 2, 28), 0),
        (date(2026, 12, 15), date(2027, 2, 15), 2),
    ],
)
def test_whole_months_counts_calendar_months_on_the_same_day_of_month(
    first: date, last: date, months: int
) -> None:
    assert whole_months(first, last) == months


def test_whole_months_refuses_a_reversed_range() -> None:
    with pytest.raises(ValueError, match="before"):
        whole_months(date(2026, 2, 1), date(2026, 1, 1))


# ---------------------------------------------------------------- fixtures --


async def _model(db: AsyncSession, code: str = "live_a", launched: date = D0) -> int:
    portfolio = Portfolio(
        user_id=None,
        kind="model",
        strategy_code=code,
        name=code,
        starting_capital=Decimal("1000000.00"),
        status="active",
        created_at=ist(launched, 10, 0),
    )
    db.add(portfolio)
    await db.flush()
    return portfolio.id


async def _snap(db: AsyncSession, pid: int, day: date, total: str) -> None:
    db.add(
        PortfolioSnapshot(
            portfolio_id=pid,
            snapshot_date=day,
            total_value=Decimal(total),
            cash=Decimal(total),
            invested=Decimal(0),
            realised_pnl=Decimal(0),
            unrealised_pnl=Decimal(0),
        )
    )
    await db.flush()


async def _booked(db: AsyncSession, pid: int, *days: date) -> None:
    for day in days:
        await record_run(
            db, pid, day, filled=0, declined=0, signalled=0, snapshot=True, completed_at=NOW
        )


async def _fill(
    db: AsyncSession,
    pid: int,
    instrument_id: int,
    *,
    day: date,
    side: str,
    qty: str,
    price: str,
    reference_open: str | None,
    charges: str,
) -> None:
    order = Order(
        portfolio_id=pid,
        instrument_id=instrument_id,
        side=side,
        type="market",
        qty=Decimal(qty),
        validity="DAY",
        status="filled",
        placed_at=ist(day, 9, 15),
    )
    db.add(order)
    await db.flush()
    db.add(
        Fill(
            order_id=order.id,
            qty=Decimal(qty),
            price=Decimal(price),
            charges={"total": charges},
            charges_total=Decimal(charges),
            data_quality="reconciled",
            filled_at=ist(day, 9, 15),
        )
    )
    db.add(
        ModelSignal(
            portfolio_id=pid,
            signal_date=day,
            fill_date=day,
            instrument_id=instrument_id,
            side=side,
            qty=Decimal(qty),
            whole_position=False,
            reason="entry" if side == "buy" else "resize",
            reference_open=Decimal(reference_open) if reference_open is not None else None,
            status="filled",
            order_id=order.id,
            created_at=NOW,
            resolved_at=NOW,
        )
    )
    await db.flush()


async def _signal(
    db: AsyncSession,
    pid: int,
    instrument_id: int,
    *,
    side: str = "buy",
    status: str = "pending",
    reason: str = "entry",
    whole_position: bool = False,
    decline_reason: str | None = None,
    held: str | None = None,
) -> None:
    db.add(
        ModelSignal(
            portfolio_id=pid,
            signal_date=D2,
            fill_date=D3,
            instrument_id=instrument_id,
            side=side,
            qty=Decimal("1"),
            whole_position=whole_position,
            reason=reason,
            status=status,
            decline_reason=decline_reason,
            held_at_decline=Decimal(held) if held is not None else None,
            created_at=NOW,
        )
    )
    await db.flush()


# ------------------------------------------------------------- live_result --


async def test_live_cost_drag_adds_back_charges_and_slippage_on_both_sides(
    db_session: AsyncSession,
) -> None:
    """R-J, by hand. D1 buys 100 at ₹101.00 against a ₹100.00 open: ₹100.00
    of slippage plus ₹100.00 of charges. D2 sells 50 at ₹99.00 against a
    ₹100.00 open: ₹50.00 of slippage plus ₹20.00. The net curve is 10,00,000
    / 9,99,800 / 9,99,730, so the gross curve is flat at 10,00,000 (CAGR 0)
    and the drag is `1 - 0.99973 ** 126`."""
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

    live = await live_result(db_session, pid)

    assert [day for day, _v in live.curve] == [D0, D1, D2]
    assert live.result is not None
    assert live.result.cagr_after_costs == pytest.approx(0.99973**126 - 1, abs=1e-12)
    assert live.cost_drag == pytest.approx(1 - 0.99973**126, abs=1e-12)
    assert live.return_since_launch == Decimal("-0.0002700000")
    assert live.live_months == 0
    assert live.cagr is None  # R-J: no CAGR before twelve months


async def test_a_fill_with_no_reference_open_adds_back_its_charges_only(
    db_session: AsyncSession,
) -> None:
    """₹200.00 of charges and an unknown reference: the gross curve is
    9,99,800 + 200 = 10,00,000 flat, so the drag is `1 - 0.9998 ** 126`
    (an invented slippage would move it)."""
    pid = await _model(db_session)
    inst = await make_instrument(db_session)
    await _fill(
        db_session, pid, inst, day=D1, side="buy", qty="100", price="101.00",
        reference_open=None, charges="200.00",
    )  # fmt: skip
    for day, total in ((D0, "1000000.00"), (D1, "999800.00"), (D2, "999800.00")):
        await _snap(db_session, pid, day, total)
    await _booked(db_session, pid, D0, D1, D2)

    live = await live_result(db_session, pid)

    assert live.cost_drag == pytest.approx(1 - 0.9998**126, abs=1e-12)


async def test_the_curve_stops_at_the_last_session_the_runner_booked(
    db_session: AsyncSession,
) -> None:
    """T7-R3: the 18:45 job snapshots a model portfolio before the runner's
    fills. D3's snapshot exists but D3 is not booked, so it is not read; a
    snapshot from before launch is not read either."""
    pid = await _model(db_session)
    await _snap(db_session, pid, date(2026, 1, 2), "1000000.00")  # before launch
    for day, total in ((D0, "1000000.00"), (D1, "1010000.00"), (D3, "500000.00")):
        await _snap(db_session, pid, day, total)
    await _booked(db_session, pid, D0, D1)

    live = await live_result(db_session, pid)

    assert [day for day, _v in live.curve] == [D0, D1]
    assert (live.first_session, live.last_session) == (D0, D1)
    assert live.return_since_launch == Decimal("0.0100000000")


async def test_a_portfolio_the_runner_has_not_booked_has_no_live_record(
    db_session: AsyncSession,
) -> None:
    pid = await _model(db_session)
    await _snap(db_session, pid, D0, "1000000.00")  # 18:45, before the runner

    live = await live_result(db_session, pid)

    assert live.curve == ()
    assert (live.first_session, live.last_session) == (None, None)
    assert live.result is None
    assert live.live_months == 0
    assert live.return_since_launch is None


async def test_live_months_are_whole_calendar_months_not_sessions_over_21(
    db_session: AsyncSession,
) -> None:
    """Two shapes that separate the two counts. Sparse: two booked sessions a
    year apart are 12 whole months, but 2 // 21 is 0. Dense: 43 weekday
    sessions from 2026-01-05 to 2026-03-04 are 1 whole month (the 5th has not
    come round), but 43 // 21 is 2."""
    sparse = await _model(db_session, "sparse")
    for day in (date(2026, 1, 5), date(2027, 1, 5)):
        await _snap(db_session, sparse, day, "1000000.00")
    await _booked(db_session, sparse, date(2026, 1, 5), date(2027, 1, 5))

    dense = await _model(db_session, "dense")
    days = weekdays(date(2026, 1, 5), 43)
    assert days[-1] == date(2026, 3, 4)
    for day in days:
        await _snap(db_session, dense, day, "1000000.00")
    await _booked(db_session, dense, *days)

    assert (await live_result(db_session, sparse)).live_months == 12
    assert (await live_result(db_session, dense)).live_months == 1


async def test_twelve_months_brings_the_cagr(db_session: AsyncSession) -> None:
    pid = await _model(db_session)
    for day, total in ((date(2026, 1, 5), "1000000.00"), (date(2027, 1, 5), "1100000.00")):
        await _snap(db_session, pid, day, total)
    await _booked(db_session, pid, date(2026, 1, 5), date(2027, 1, 5))

    live = await live_result(db_session, pid)

    assert live.live_months == 12
    assert live.cagr == pytest.approx(1.1**252 - 1, rel=1e-9)  # one period, annualised


async def test_holds_cash_means_no_open_holding_and_no_pending_buy(
    db_session: AsyncSession,
) -> None:
    cash = await _model(db_session, "cash")
    pending = await _model(db_session, "pending")
    holder = await _model(db_session, "holder")
    selling = await _model(db_session, "selling")
    inst = await make_instrument(db_session)
    await _signal(db_session, pending, inst, side="buy")
    db_session.add(
        Holding(
            portfolio_id=holder,
            instrument_id=inst,
            qty=Decimal("5"),
            avg_cost=Decimal("100"),
            opened_at=NOW,
            updated_at=NOW,
        )
    )
    await _signal(db_session, selling, inst, side="sell", reason="removal", whole_position=True)
    await db_session.flush()

    assert (await live_result(db_session, cash)).holds_cash is True
    assert (await live_result(db_session, pending)).holds_cash is False
    assert (await live_result(db_session, holder)).holds_cash is False
    assert (await live_result(db_session, selling)).holds_cash is True


async def test_a_user_portfolio_is_refused(db_session: AsyncSession) -> None:
    from tests.trading.test_ledger import make_portfolio

    portfolio = await make_portfolio(db_session)
    with pytest.raises(ValueError, match="not a model portfolio"):
        await live_result(db_session, portfolio.id)


# ------------------------------------------------------- on the runner's books --


async def test_live_cost_drag_matches_the_backtesters_on_the_runners_own_books(
    db_session: AsyncSession, db_sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    """R-J: "matching the backtester's gross-versus-net definition". Task 6's
    daily equivalence fixture, run through the real runner and through
    `run_simulation`: the live curve is the simulated curve point for point,
    and the live CAGR and cost drag are the backtester's."""
    ids = await _seed(db_session)
    weights = ("0.30", "0.34", "0.26")

    def make() -> Scripted:
        async def picks(as_of: date, data: PointInTimeData) -> list[TargetPosition]:
            i = DAYS.index(as_of)
            return [w(ids["A"], weights[i % 3]), w(ids["C"], weights[(i + 1) % 3])]

        return Scripted(picks, code="daily_live", rebalance=RebalanceSchedule.DAILY)

    rates = await rates_for(db_session, DAYS[-1])
    simulated = await run_simulation(db_session, make(), start=DAYS[0], end=DAYS[-1], rates=rates)
    await db_session.rollback()
    spec = spec_for(make())
    pid = (await launch(db_session, [spec], DAYS[0]))[spec.code]
    from paperbull.recommendations.arena.runner import run_models

    report = await run_models(db_sessionmaker, night_of(DAYS[-1]), entrants=[spec])
    assert report.stopped == ()

    live = await live_result(db_session, pid)

    assert live.curve == simulated.equity_curve
    assert simulated.result.cost_drag > 0.001  # the fixture really pays costs
    assert live.result is not None
    assert live.result.cagr_after_costs == pytest.approx(
        simulated.result.cagr_after_costs, abs=1e-12
    )
    assert live.cost_drag == pytest.approx(simulated.result.cost_drag, abs=1e-12)


# ------------------------------------------------------------ live_declines --


async def test_live_declines_count_a_liquidating_resize_as_a_held_below_one_share(
    db_session: AsyncSession,
) -> None:
    """T6-R4's hand-off: the planner carries a held name's BELOW_ONE_SHARE on
    its `resize` + `whole_position` sell. A removal (also whole-position) and
    a plain trim are not refusals."""
    pid = await _model(db_session)
    a, b, c, d, e, f = [await make_instrument(db_session) for _ in range(6)]
    await _signal(db_session, pid, a, status="declined", decline_reason="cash", held="0")
    await _signal(db_session, pid, b, status="declined", decline_reason="cash", held="7")
    await _signal(db_session, pid, c, status="declined", decline_reason="below_one_share", held="0")
    await _signal(db_session, pid, d, side="sell", reason="resize", whole_position=True)
    await _signal(db_session, pid, e, side="sell", reason="removal", whole_position=True)
    await _signal(db_session, pid, f, side="sell", reason="resize", whole_position=False)

    assert await live_declines(db_session, pid) == [
        {"reason": "below_one_share", "held_positive": False, "count": 1},
        {"reason": "below_one_share", "held_positive": True, "count": 1},
        {"reason": "cash", "held_positive": False, "count": 1},
        {"reason": "cash", "held_positive": True, "count": 1},
    ]


# ------------------------------------------------------------ benchmark_live --


async def test_the_benchmarks_live_row_is_the_index_from_launch_to_the_last_booked_session(
    db_session: AsyncSession,
) -> None:
    pid = await _model(db_session, launched=D1)
    await _booked(db_session, pid, D1, D2)
    for day, value in ((D0, "90.00"), (D1, "100.00"), (D2, "101.00"), (D3, "150.00")):
        db_session.add(
            MarketSeriesPoint(
                series_key=NIFTY_50, trade_date=day, value=Decimal(value), source="test",
                updated_at=NOW,
            )
        )  # fmt: skip
    await db_session.flush()

    live = await benchmark_live(db_session, "nifty50_bh")

    assert live is not None
    assert [day for day, _v in live.curve] == [D1, D2]
    assert live.return_since_launch == Decimal("0.0100000000")
    assert live.holds_cash is False


async def test_no_benchmark_live_row_before_any_launch(db_session: AsyncSession) -> None:
    assert await benchmark_live(db_session, "nifty50_bh") is None
