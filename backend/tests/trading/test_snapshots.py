import logging
from datetime import UTC, date, datetime
from decimal import Decimal

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from paperbull.market_data.calendar.domain import CalendarDay, TradingCalendar
from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.sessions import NseSessions
from paperbull.platform.clock import FakeClock
from paperbull.trading.enums import DataQuality, OrderSide
from paperbull.trading.fills import execute_fill
from paperbull.trading.models import Holding, PortfolioSnapshot
from paperbull.trading.portfolios import STARTING_CAPITAL
from paperbull.trading.snapshots import write_snapshot

from .test_charges import RATES
from .test_fills import pending_order
from .test_ledger import NOW, make_portfolio
from .test_schema import make_instrument

DAY = date(2026, 9, 28)  # a Monday
PREVIOUS = date(2026, 9, 25)  # the Friday before it
SUNDAY = date(2026, 9, 27)
# 17:30 IST on DAY -- after the 15:30 close, which is when the snapshot job runs.
AFTER_CLOSE = datetime(2026, 9, 28, 12, 0, tzinfo=UTC)
# 11:30 IST on DAY -- the market is still open and the day has no close yet.
MID_SESSION = datetime(2026, 9, 28, 6, 0, tzinfo=UTC)


def sessions() -> NseSessions:
    """Plain NSE hours: weekdays 09:15-15:30 IST, no holiday overrides."""
    return NseSessions(TradingCalendar([]))


async def put_candle(db_session, instrument_id: int, day: date, close: str) -> CandleDaily:
    candle = CandleDaily(
        instrument_id=instrument_id,
        trade_date=day,
        open=Decimal(close),
        high=Decimal(close),
        low=Decimal(close),
        close=Decimal(close),
        prev_close=Decimal(close),
        volume=10_000,
        turnover=Decimal("0.00"),
        source="test",
    )
    db_session.add(candle)
    await db_session.flush()
    return candle


async def put_holding(
    db_session,
    portfolio_id: int,
    instrument_id: int,
    *,
    qty: str,
    avg_cost: str,
    realised_pnl: str = "0.00",
) -> Holding:
    holding = Holding(
        portfolio_id=portfolio_id,
        instrument_id=instrument_id,
        qty=Decimal(qty),
        avg_cost=Decimal(avg_cost),
        realised_pnl=Decimal(realised_pnl),
        opened_at=NOW,
        updated_at=NOW,
    )
    db_session.add(holding)
    await db_session.flush()
    return holding


async def snapshot_count(db_session, portfolio_id: int) -> int:
    total = await db_session.scalar(
        select(func.count())
        .select_from(PortfolioSnapshot)
        .where(PortfolioSnapshot.portfolio_id == portfolio_id)
    )
    return int(total or 0)


async def buy_then_sell(
    db_session,
    portfolio_id: int,
    instrument_id: int,
    *,
    qty: str = "100",
    buy: str = "1250",
    sell: str = "1300",
) -> None:
    """Buy then sell the whole position, leaving the holding at quantity zero.

    The defaults are the golden fill pair -- 100 shares bought at 1,250 and
    sold at 1,300, leaving `realised_pnl` 4,849.80 (the ₹5,000 gross gain
    less the sell's ₹150.20 of charges) -- the figures
    `test_a_sell_realises_pnl_net_of_its_charges` already pins in
    `test_fills.py`, reused here so this file asserts no charge arithmetic
    of its own.

    The prices are parameters because the **sign** of the realised figure
    decides which way a `WHERE qty > 0` aggregate goes wrong, and a profit
    pins only one of the two directions.
    """
    clock = FakeClock(NOW)
    for side, price in ((OrderSide.BUY, buy), (OrderSide.SELL, sell)):
        order = await pending_order(
            db_session, portfolio_id, instrument_id, side=side, qty=qty, price=price
        )
        await execute_fill(
            db_session,
            clock,
            order=order,
            price=Decimal(price),
            data_quality=DataQuality.LIVE,
            rates=RATES,
        )


async def test_a_snapshot_values_holdings_at_the_days_official_close(db_session) -> None:
    # 10 shares bought at 1,200, closing at 1,250: invested 12,000,
    # total_value 12,500 + cash, unrealised 500.
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    await put_holding(db_session, portfolio.id, inst.id, qty="10", avg_cost="1200.0000")
    await put_candle(db_session, inst.id, DAY, "1250.0000")

    snap = await write_snapshot(
        db_session,
        FakeClock(AFTER_CLOSE),
        portfolio_id=portfolio.id,
        day=DAY,
        sessions=sessions(),
    )

    assert snap is not None
    assert snap.snapshot_date == DAY
    assert snap.invested == Decimal("12000.0000")
    assert snap.unrealised_pnl == Decimal("500.0000")
    assert snap.total_value == snap.cash + Decimal("12500.0000")
    assert snap.realised_pnl == Decimal("0.0000")


async def test_the_close_is_the_days_own_close_not_the_previous_days(db_session) -> None:
    # The day before closed at 1,100 and this day at 1,250. Valuing at the
    # wrong day's close is a stale-price bug that would still produce a
    # plausible-looking row, so the two days are deliberately far apart.
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    await put_holding(db_session, portfolio.id, inst.id, qty="10", avg_cost="1200.0000")
    await put_candle(db_session, inst.id, PREVIOUS, "1100.0000")
    await put_candle(db_session, inst.id, DAY, "1250.0000")

    snap = await write_snapshot(
        db_session,
        FakeClock(AFTER_CLOSE),
        portfolio_id=portfolio.id,
        day=DAY,
        sessions=sessions(),
    )

    assert snap is not None
    assert snap.unrealised_pnl == Decimal("500.0000")  # not -1,000, the previous day's figure
    assert snap.total_value == snap.cash + Decimal("12500.0000")


async def test_every_open_holding_is_in_the_sum(db_session) -> None:
    # Two positions, each valued at its own close. A sum that quietly skips
    # one still looks like money, so the figures below are the only thing
    # that can tell.
    portfolio = await make_portfolio(db_session)
    reliance = await make_instrument(db_session)
    infy = await make_instrument(db_session, symbol="INFY", isin="INE009A01021")
    await put_holding(db_session, portfolio.id, reliance.id, qty="10", avg_cost="1200.0000")
    await put_holding(db_session, portfolio.id, infy.id, qty="20", avg_cost="1500.0000")
    await put_candle(db_session, reliance.id, DAY, "1250.0000")
    await put_candle(db_session, infy.id, DAY, "1400.0000")

    snap = await write_snapshot(
        db_session,
        FakeClock(AFTER_CLOSE),
        portfolio_id=portfolio.id,
        day=DAY,
        sessions=sessions(),
    )

    assert snap is not None
    # 12,000 + 30,000 of cost; 12,500 + 28,000 of value; +500 and -2,000 of P&L.
    assert snap.invested == Decimal("42000.0000")
    assert snap.unrealised_pnl == Decimal("-1500.0000")
    assert snap.total_value == snap.cash + Decimal("40500.0000")


async def test_cash_in_a_snapshot_is_the_derived_balance(db_session) -> None:
    # Not a stored figure: the snapshot records what summing `cash_ledger`
    # returned, and a probe that sums the ledger independently must agree.
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    await buy_then_sell(db_session, portfolio.id, inst.id)

    snap = await write_snapshot(
        db_session,
        FakeClock(AFTER_CLOSE),
        portfolio_id=portfolio.id,
        day=DAY,
        sessions=sessions(),
    )

    assert snap is not None
    # Raw SQL, not `ledger.balance`: if the snapshot and the ledger module
    # ever disagreed, reusing the module under test could not tell us.
    probe = await db_session.scalar(
        text("SELECT sum(amount) FROM cash_ledger WHERE portfolio_id = :pid"),
        {"pid": portfolio.id},
    )
    assert snap.cash == probe
    # The buy, the sell and both charge rows all moved it, so a snapshot that
    # had quietly stored starting capital (or zero) would also fail here.
    assert snap.cash != STARTING_CAPITAL
    assert snap.cash == Decimal("1004701.3700")
    # Nothing is held any more, so the whole portfolio is cash.
    assert snap.total_value == snap.cash
    assert snap.invested == Decimal("0.0000")


async def test_realised_pnl_includes_positions_closed_to_zero(db_session) -> None:
    # A holding row deliberately survives its quantity reaching zero so a
    # later re-buy can reuse it (`fills.py`). Aggregating realised P&L with
    # `WHERE qty > 0` would therefore drop every closed trade -- which, for
    # a portfolio that has been trading a while, is most of it.
    portfolio = await make_portfolio(db_session)
    closed = await make_instrument(db_session)
    still_open = await make_instrument(db_session, symbol="INFY", isin="INE009A01021")
    await buy_then_sell(db_session, portfolio.id, closed.id)
    await put_holding(
        db_session,
        portfolio.id,
        still_open.id,
        qty="10",
        avg_cost="1200.0000",
        realised_pnl="25.50",
    )
    # Only the open position gets a candle: a closed one needs no price.
    await put_candle(db_session, still_open.id, DAY, "1250.0000")

    snap = await write_snapshot(
        db_session,
        FakeClock(AFTER_CLOSE),
        portfolio_id=portfolio.id,
        day=DAY,
        sessions=sessions(),
    )

    assert snap is not None
    # 4,849.80 from the position sold to zero plus 25.50 from the open one.
    assert snap.realised_pnl == Decimal("4875.3000")
    # Unrealised P&L and invested, by contrast, legitimately only concern
    # open positions -- the closed row contributes nothing to either.
    assert snap.invested == Decimal("12000.0000")
    assert snap.unrealised_pnl == Decimal("500.0000")


async def test_a_closing_loss_is_not_reported_as_no_realised_pnl(db_session) -> None:
    """The flattering direction of the same trap, which a profit cannot pin.

    `test_realised_pnl_includes_positions_closed_to_zero` above closes its
    position at a *gain*, so a `WHERE qty > 0` aggregate makes realised P&L
    **shrink** -- a wrong number, but one whose owner would notice and
    report it. Close the position at a **loss** and the identical filter
    makes realised P&L *rise*, here from -530.37 to 0.0000: the portfolio
    is reported as having realised nothing when it in fact lost money.

    That is the direction worth a dedicated test. A paper-trading platform
    exists to say what would really have happened, so a defect that
    flatters the simulation is worse than one that understates it -- nobody
    files a bug against a result that looks good.
    """
    portfolio = await make_portfolio(db_session)
    lost = await make_instrument(db_session)
    # 10 shares bought at 1,500 and sold at 1,450: a 500 gross loss, plus
    # the sell's charges, all of it on the one closed holding -- so the
    # filtered aggregate has nothing left to report at all.
    await buy_then_sell(db_session, portfolio.id, lost.id, qty="10", buy="1500", sell="1450")

    snap = await write_snapshot(
        db_session,
        FakeClock(AFTER_CLOSE),
        portfolio_id=portfolio.id,
        day=DAY,
        sessions=sessions(),
    )

    assert snap is not None
    assert snap.realised_pnl < Decimal("0")
    assert snap.realised_pnl == Decimal("-530.3700")
    # No open position anywhere, so these two are genuinely zero rather
    # than zero because something was filtered out.
    assert snap.invested == Decimal("0.0000")
    assert snap.unrealised_pnl == Decimal("0.0000")


async def test_a_day_with_no_close_writes_no_snapshot(db_session, caplog) -> None:
    # A holiday the scheduler fired on, or an instrument with no candle:
    # better no row than a row valued at a stale price. The previous day's
    # candle exists on purpose -- a fallback to "the last close we have"
    # would find it, and this test is what stops that.
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    await put_holding(db_session, portfolio.id, inst.id, qty="10", avg_cost="1200.0000")
    await put_candle(db_session, inst.id, PREVIOUS, "1100.0000")

    with caplog.at_level(logging.WARNING):
        assert (
            await write_snapshot(
                db_session,
                FakeClock(AFTER_CLOSE),
                portfolio_id=portfolio.id,
                day=DAY,
                sessions=sessions(),
            )
            is None
        )

    assert await snapshot_count(db_session, portfolio.id) == 0
    # Which instrument was missing, by name: a gap in the curve has to be
    # traceable to the ingest that failed.
    assert any("RELIANCE" in record.message for record in caplog.records)


async def test_a_suspended_holding_is_not_valued_at_a_stale_price(db_session) -> None:
    # Section 4.5's "suspended holdings are valued at last traded price" is
    # about the holdings screen, not a historical series: a suspended scrip
    # stops getting candles, and carrying its last price forward night after
    # night would draw an equity curve out of a price that no longer exists.
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    inst.is_suspended = True
    await put_holding(db_session, portfolio.id, inst.id, qty="10", avg_cost="1200.0000")
    await put_candle(db_session, inst.id, PREVIOUS, "1100.0000")

    assert (
        await write_snapshot(
            db_session,
            FakeClock(AFTER_CLOSE),
            portfolio_id=portfolio.id,
            day=DAY,
            sessions=sessions(),
        )
        is None
    )
    assert await snapshot_count(db_session, portfolio.id) == 0


async def test_a_holiday_the_scheduler_fired_on_writes_no_snapshot(db_session) -> None:
    portfolio = await make_portfolio(db_session)

    # A weekend, which the plain calendar already knows is not a session.
    assert (
        await write_snapshot(
            db_session,
            FakeClock(AFTER_CLOSE),
            portfolio_id=portfolio.id,
            day=SUNDAY,
            sessions=sessions(),
        )
        is None
    )
    # And a declared holiday on what would otherwise be a trading weekday.
    holiday = NseSessions(
        TradingCalendar([CalendarDay(day=DAY, is_trading=False, note="Dussehra")])
    )
    assert (
        await write_snapshot(
            db_session,
            FakeClock(AFTER_CLOSE),
            portfolio_id=portfolio.id,
            day=DAY,
            sessions=holiday,
        )
        is None
    )
    assert await snapshot_count(db_session, portfolio.id) == 0


async def test_a_session_that_has_not_closed_yet_writes_no_snapshot(db_session) -> None:
    # Section 4.5 takes the snapshot *after* close. A portfolio holding
    # nothing would otherwise get a perfectly valid-looking cash row written
    # at 11:30, with no official close behind it at all.
    portfolio = await make_portfolio(db_session)

    assert (
        await write_snapshot(
            db_session,
            FakeClock(MID_SESSION),
            portfolio_id=portfolio.id,
            day=DAY,
            sessions=sessions(),
        )
        is None
    )
    assert await snapshot_count(db_session, portfolio.id) == 0


async def test_a_portfolio_that_does_not_exist_writes_no_snapshot(db_session) -> None:
    assert (
        await write_snapshot(
            db_session,
            FakeClock(AFTER_CLOSE),
            portfolio_id=999_999,
            day=DAY,
            sessions=sessions(),
        )
        is None
    )


async def test_a_portfolio_holding_nothing_gets_a_cash_only_snapshot(db_session) -> None:
    # A funded portfolio that has never traded still has an equity curve;
    # it is a flat line at ₹10 lakh.
    portfolio = await make_portfolio(db_session)

    snap = await write_snapshot(
        db_session,
        FakeClock(AFTER_CLOSE),
        portfolio_id=portfolio.id,
        day=DAY,
        sessions=sessions(),
    )

    assert snap is not None
    assert snap.cash == STARTING_CAPITAL
    assert snap.total_value == STARTING_CAPITAL
    assert snap.invested == Decimal("0.0000")
    assert snap.realised_pnl == Decimal("0.0000")
    assert snap.unrealised_pnl == Decimal("0.0000")


async def test_writing_twice_replaces_rather_than_duplicates(db_session) -> None:
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    await put_holding(db_session, portfolio.id, inst.id, qty="10", avg_cost="1200.0000")
    candle = await put_candle(db_session, inst.id, DAY, "1250.0000")
    clock = FakeClock(AFTER_CLOSE)

    first = await write_snapshot(
        db_session, clock, portfolio_id=portfolio.id, day=DAY, sessions=sessions()
    )
    assert first is not None
    assert first.unrealised_pnl == Decimal("500.0000")

    # A corrected bhavcopy arrives and the job re-runs (§9.1).
    candle.close = Decimal("1300.0000")
    await db_session.flush()
    second = await write_snapshot(
        db_session, clock, portfolio_id=portfolio.id, day=DAY, sessions=sessions()
    )

    assert second is not None
    assert await snapshot_count(db_session, portfolio.id) == 1
    assert second.unrealised_pnl == Decimal("1000.0000")
    assert second.total_value == second.cash + Decimal("13000.0000")


async def test_the_figures_round_half_up_and_still_add_up(db_session) -> None:
    # Half a share is unreachable through an NSE equity order (`validation.py`
    # insists on whole shares), but `holdings.qty` is NUMERIC(18,8) precisely
    # so a future fractional asset class works -- and with whole shares and
    # four-decimal prices every product below is exact, so this is the only
    # shape that can show the rounding *mode* at all.
    #
    #   invested      0.5 x 1000.0001 =   500.00005 -> 500.0001 (half up)
    #   market value  0.5 x 1200.0002 =   600.00010 -> 600.0001 (exact)
    #
    # ROUND_DOWN (or Python's ROUND_HALF_EVEN default) would make invested
    # 500.0000. And unrealised P&L is the difference between those two
    # rounded figures, not a third independently rounded product: the exact
    # difference is 100.00005, and rounding it on its own would give
    # 100.0001, leaving cash + invested + unrealised 0.0001 above the
    # portfolio's actual value. The snapshot's four money columns have to
    # add up, so the headline value and the cost basis are each rounded from
    # their own exact sum and the P&L is what is left.
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    await put_holding(db_session, portfolio.id, inst.id, qty="0.50000000", avg_cost="1000.0001")
    await put_candle(db_session, inst.id, DAY, "1200.0002")

    snap = await write_snapshot(
        db_session,
        FakeClock(AFTER_CLOSE),
        portfolio_id=portfolio.id,
        day=DAY,
        sessions=sessions(),
    )

    assert snap is not None
    assert snap.invested == Decimal("500.0001")
    assert snap.unrealised_pnl == Decimal("100.0000")
    assert snap.total_value == snap.cash + Decimal("600.0001")
    assert snap.total_value - snap.cash - snap.invested == snap.unrealised_pnl


async def test_four_decimal_places_survive_a_round_trip_through_a_fresh_session(
    db_session, db_sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    # Task 3's review mutated `cash` from NUMERIC(18,4) to NUMERIC(18,2) in
    # the migration and the entire suite stayed green: Postgres silently
    # rounds to a column's declared scale, and nothing read a row back to
    # notice. This is the first task that persists real snapshot values, so
    # it closes that -- a figure with a significant fourth decimal, read
    # back over a different connection, plus the declared scale of every
    # money column including the two whose values cannot reach four
    # significant decimals today (`cash` is derived at paise, and
    # `holdings.realised_pnl` is itself NUMERIC(18,2)).
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    await put_holding(
        db_session,
        portfolio.id,
        inst.id,
        qty="0.50000000",
        avg_cost="1000.0001",
        realised_pnl="12.34",
    )
    await put_candle(db_session, inst.id, DAY, "1200.0002")
    await write_snapshot(
        db_session,
        FakeClock(AFTER_CLOSE),
        portfolio_id=portfolio.id,
        day=DAY,
        sessions=sessions(),
    )
    await db_session.commit()

    async with db_sessionmaker() as fresh:
        stored = await fresh.scalar(
            select(PortfolioSnapshot).where(PortfolioSnapshot.portfolio_id == portfolio.id)
        )

    assert stored is not None
    assert stored.invested == Decimal("500.0001")  # not 500.00, as scale 2 would store
    assert stored.total_value == Decimal("1000600.0001")
    assert stored.unrealised_pnl == Decimal("100.0000")
    assert stored.cash == Decimal("1000000.0000")
    assert stored.realised_pnl == Decimal("12.3400")
    # Decimal equality is numeric, so 500.00 == 500.0000 -- the exponent is
    # what actually carries the column's declared scale back from Postgres,
    # and it is the only thing that can catch a scale change on a column
    # whose honest values stop at two decimals.
    for column, value in (
        ("total_value", stored.total_value),
        ("cash", stored.cash),
        ("invested", stored.invested),
        ("realised_pnl", stored.realised_pnl),
        ("unrealised_pnl", stored.unrealised_pnl),
    ):
        assert value.as_tuple().exponent == -4, f"{column} came back at a different scale"
