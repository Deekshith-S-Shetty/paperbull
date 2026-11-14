"""The backtester: §5.4's deciding metric, proved on fixtures only.

**Every expected figure in this file is derived by arithmetic written out
here, from the published rates and §4.2's slippage formula -- never read back
from `backtest.py` or `costs.py`.** That is the point of the file. A test
that asked the code under test what the answer should be would pass for any
cost model, including none at all, which is exactly the failure `cost_drag`
exists to make visible.

The derivations are small enough to check by eye because the fixtures were
chosen to make them so:

- **₹10,00,000 initial cash, one instrument at a close of ₹100, weight 1.**
  The don't-chase limit is ₹102.00 (§5.5's +2%) and sizing allows §4.1's
  0.5% cash buffer on top, so the entry is
  `floor(1000000 / 102.51) = 9755` shares -- and `9755 x 100 = 975500`,
  leaving exactly ₹24,500. A *gross* (no-cost) buy-and-hold on a flat ₹100
  series therefore holds equity at exactly ₹10,00,000 on every single day.
  That identity is what makes "CAGR before costs is 0" a fact about the
  fixture rather than a reading taken from the implementation -- and it holds
  for **any** share count, because a gross fill at ₹100 and a mark at ₹100
  are the same number, so the fixture proves it regardless of how sizing is
  later changed.
- **253 trading days.** `annualized()` raises total return to the power
  `252 / periods`, and 253 daily closes span 252 return periods, so the
  exponent is exactly 1 and **CAGR equals total return**. Every literal in
  `test_a_rising_series_yields_the_hand_computed_cagr` is a plain division.
- **Daily turnover of ₹1,000 crore** on every bar, so the 20-day ADTV is
  exactly `Decimal("10000000000.00")` however many bars precede the signal.
  §4.2's impact term is then a clean fraction of a round number.
"""

from collections.abc import Callable, Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.corporate_actions.models import CorporateAction
from paperbull.market_data.corporate_actions.parser import ActionKind
from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.sessions import AssetClass
from paperbull.research import backtest as backtest_module

from paperbull.research.backtest import (
    BacktestResult,
    Fill,
    FillReason,
    _rebalance_bucket,
    run_backtest,
    run_simulation,
)
from paperbull.research.pit import PointInTimeData
from paperbull.research.strategy import Horizon, RebalanceSchedule, TargetPosition
from paperbull.trading.charges import ChargeRates
from paperbull.trading.enums import OrderSide, TriggerReason

# **Restated as literals, deliberately, and this is not duplication for its
# own sake.** This file's header promises every expected figure is derived by
# arithmetic written out here rather than read back from `backtest.py` -- and
# importing these three broke that promise in a way that cost a firing:
# review measured that the 252 -> 365 annualisation mutation did NOT fire
# `test_a_flat_series_...`, because the test's own `expected` moved with the
# imported constant. A test whose expectation tracks the value under test
# cannot see that value change. If `backtest.py` changes one of these, the
# right outcome is that these tests FAIL and a human decides whether the new
# figure is correct.
INITIAL_CASH = Decimal("1000000")  # backtest.py's own, restated
DONT_CHASE_HEADROOM = Decimal("0.02")  # §5.5's +2% don't-chase limit
TRADING_DAYS_PER_YEAR = 252  # NSE's approximate annual session count

NOW = datetime(2026, 11, 1, 9, 0, tzinfo=UTC)

# The seeded rates (alembic/versions/0013_charge_rates.py), restated here as
# literals rather than loaded with `rates_for`. Every charge figure below is
# computed from *these* numbers by `_charges`, so a reader can check the
# arithmetic without opening the migration, and a future rate change breaks
# the derivation visibly instead of silently moving every expected CAGR.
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

_PAISE = Decimal("0.01")
TURNOVER_PER_DAY = Decimal("10000000000.00")  # ₹1,000 cr -- see the module docstring
ADTV = TURNOVER_PER_DAY  # constant turnover, so any 20-day mean is this exactly
SLIPPAGE_BASE = Decimal("0.0005")  # §4.2
SLIPPAGE_IMPACT = Decimal("0.10")  # §4.2
CASH_BUFFER = Decimal("0.005")  # §4.1's cash-check allowance, trading/validation.py


# ---------------------------------------------------------------- fixtures --


async def make_instrument(
    db_session: AsyncSession,
    *,
    symbol: str,
    isin: str,
    asset_class: str = AssetClass.NSE_EQUITY,
    tick_size_paise: int | None = None,
) -> Instrument:
    instrument = Instrument(
        isin=isin,
        symbol=symbol,
        name=symbol,
        series="EQ",
        symbol_as_of=date(2026, 1, 1),
        asset_class=asset_class,
        tick_size_paise=tick_size_paise,
        created_at=NOW,
        updated_at=NOW,
    )
    db_session.add(instrument)
    await db_session.flush()
    return instrument


async def make_candle(
    db_session: AsyncSession,
    instrument_id: int,
    trade_date: date,
    *,
    close: str,
    open_: str | None = None,
    high: str | None = None,
    low: str | None = None,
    turnover: Decimal = TURNOVER_PER_DAY,
) -> None:
    last = Decimal(close)
    db_session.add(
        CandleDaily(
            instrument_id=instrument_id,
            trade_date=trade_date,
            open=Decimal(open_) if open_ is not None else last,
            high=Decimal(high) if high is not None else last,
            low=Decimal(low) if low is not None else last,
            close=last,
            prev_close=last,
            volume=int(turnover / last),
            turnover=turnover,
            source="test",
        )
    )


def weekdays(anchor: date, count: int) -> list[date]:
    """`count` consecutive weekdays from `anchor` inclusive.

    The simulation takes its calendar from the trade dates it actually finds,
    so these *are* the fixture's trading days; weekends are skipped only so
    the dates read like real sessions.
    """
    days: list[date] = []
    day = anchor
    while len(days) < count:
        if day.weekday() < 5:
            days.append(day)
        day += timedelta(days=1)
    return days


FLAT_DAYS = weekdays(date(2026, 1, 5), 11)  # 2026-01-05 .. 2026-01-19, all January
YEAR_DAYS = weekdays(date(2026, 1, 5), 253)  # 2026-01-05 .. 2026-12-23, 252 periods


class Entrant:
    """A `Strategy` whose `select` is supplied per test, and which counts calls.

    The call count is the direct observable for
    `test_a_semiannual_schedule_is_honoured_...`: it is the one thing a
    `vectorbt` integration that quietly re-derives its own rebalance dates
    cannot fake.
    """

    def __init__(
        self,
        picks: Callable[[int, date], Sequence[TargetPosition]],
        *,
        rebalance: RebalanceSchedule = RebalanceSchedule.SEMIANNUAL,
        code: str = "fixture",
    ) -> None:
        self.code = code
        self.horizon = Horizon.POSITIONAL
        self.rebalance = rebalance
        self._picks = picks
        self.calls: list[date] = []

    async def select(self, as_of: date, data: PointInTimeData) -> list[TargetPosition]:
        assert data.as_of == as_of, "the harness must build both from one value"
        index = len(self.calls)
        self.calls.append(as_of)
        return list(self._picks(index, as_of))


def hold(instrument_id: int, weight: str = "1") -> Callable[[int, date], list[TargetPosition]]:
    return lambda _index, _day: [
        TargetPosition(instrument_id=instrument_id, weight=Decimal(weight))
    ]


# ------------------------------------------------- independent arithmetic --


def _charges(turnover: Decimal, *, buy: bool) -> Decimal:
    """§3.x's charge table, recomputed here from `RATES` rather than called.

    Each component is quantized to paise *before* the sum, which is the
    engine's own order (`trading/charges.py`) and is why the total is not
    simply `turnover x total_rate`.
    """
    brokerage = (RATES.brokerage_flat + turnover * RATES.brokerage_pct).quantize(
        _PAISE, rounding=ROUND_HALF_UP
    )
    stt = (turnover * RATES.stt_pct).quantize(_PAISE, rounding=ROUND_HALF_UP)
    exchange = (turnover * RATES.exchange_txn_pct).quantize(_PAISE, rounding=ROUND_HALF_UP)
    ipft = (turnover * RATES.ipft_pct).quantize(_PAISE, rounding=ROUND_HALF_UP)
    sebi = (turnover * RATES.sebi_pct).quantize(_PAISE, rounding=ROUND_HALF_UP)
    stamp = (
        (turnover * RATES.stamp_duty_pct).quantize(_PAISE, rounding=ROUND_HALF_UP)
        if buy
        else Decimal("0.00")
    )
    gst = ((brokerage + exchange + ipft + sebi) * RATES.gst_pct).quantize(
        _PAISE, rounding=ROUND_HALF_UP
    )
    dp = Decimal("0.00") if buy else RATES.dp_charge.quantize(_PAISE, rounding=ROUND_HALF_UP)
    return brokerage + stt + exchange + ipft + sebi + stamp + gst + dp


def _slipped(
    reference: Decimal, qty: Decimal, *, buy: bool, tick: Decimal | None = None
) -> Decimal:
    """§4.2's slippage, recomputed here: 0.05% + 10% x (order value / ADTV),
    pushed against the trader and aligned away from them."""
    fraction = SLIPPAGE_BASE + SLIPPAGE_IMPACT * (qty * reference / ADTV)
    moved = reference * (Decimal(1) + fraction) if buy else reference * (Decimal(1) - fraction)
    rounding = ROUND_CEILING if buy else ROUND_FLOOR
    if tick is None:
        return moved.quantize(_PAISE, rounding=rounding)
    steps = (moved / tick).quantize(Decimal("1"), rounding=rounding)
    return (steps * tick).quantize(_PAISE, rounding=rounding)


def _entry_qty(equity: Decimal, reference: Decimal, weight: Decimal = Decimal(1)) -> Decimal:
    """Whole shares an entry buys, recomputed here from the two spec numbers.

    The denominator is §5.5's don't-chase limit -- the worst price the order
    can fill at -- grown by §4.1's `CASH_BUFFER`, because the fill then pays
    slippage and charges on top of that worst price. Both constants are
    restated as literals rather than imported, so this stays an independent
    derivation.
    """
    limit = (reference * (Decimal(1) + DONT_CHASE_HEADROOM)).quantize(_PAISE, rounding=ROUND_FLOOR)
    return (equity * weight / (limit * (Decimal(1) + CASH_BUFFER))).to_integral_value(
        rounding=ROUND_FLOOR
    )


# ------------------------------------------------------- the plan's tests --


async def test_a_flat_series_has_zero_cagr_before_costs_and_negative_after(
    db_session: AsyncSession,
) -> None:
    """The simplest possible proof that costs are applied at all.

    The fixture is built so that **CAGR before costs is exactly 0 by
    construction, not by measurement**: a gross buy of 9755 shares at ₹100
    costs ₹9,75,500 of ₹10,00,000, and `24500 + 9755 x 100` is ₹10,00,000
    again on every one of the eleven days. So any negative CAGR the
    backtester reports here is the cost model and nothing else, and
    `cost_drag` must equal its negation exactly.
    """
    instrument = await make_instrument(db_session, symbol="FLAT", isin="INEFLAT0001")
    for day in FLAT_DAYS:
        await make_candle(db_session, instrument.id, day, close="100")
    await db_session.flush()

    result = await run_backtest(
        db_session,
        Entrant(hold(instrument.id)),
        start=FLAT_DAYS[0],
        end=FLAT_DAYS[-1],
        rates=RATES,
    )

    # Derivation, every step independent of the code under test.
    qty = _entry_qty(INITIAL_CASH, Decimal("100"))
    assert qty == Decimal(9755)  # floor(1000000 / (102.00 x 1.005))
    price = _slipped(Decimal("100"), qty, buy=True)
    assert price == Decimal("100.06")
    turnover = (qty * price).quantize(_PAISE, rounding=ROUND_HALF_UP)
    cost = _charges(turnover, buy=True)
    assert (turnover, cost) == (Decimal("976085.30"), Decimal("1159.02"))
    # The gross identity: a fill at ₹100 and a mark at ₹100 leave ₹10,00,000.
    assert INITIAL_CASH - qty * Decimal("100") + qty * Decimal("100") == INITIAL_CASH
    cash = INITIAL_CASH - turnover - cost
    equity = cash + qty * Decimal("100")
    assert equity == Decimal("998255.68")
    # 11 closes span 10 return periods; only the first is non-zero.
    total = equity / INITIAL_CASH - Decimal(1)
    expected = float((Decimal(1) + total) ** (Decimal(TRADING_DAYS_PER_YEAR) / Decimal(10)) - 1)

    assert result.cagr_after_costs == pytest.approx(expected, rel=1e-9)
    assert result.cagr_after_costs < 0.0
    # CAGR before costs is 0 by construction, so the drag is the whole of it.
    assert result.cost_drag == pytest.approx(-expected, rel=1e-9)
    assert result.cost_drag > 0.0


async def test_a_rising_series_yields_the_hand_computed_cagr(db_session: AsyncSession) -> None:
    """253 trading days, so the annualisation exponent is exactly 1 and every
    expected figure below is a plain division.

    Closes run ₹100, ₹101, ... ₹352. The entry fills at the second day's open
    of ₹101 and is never sold, so:

        net  : cash ₹12,989.09 + 9755 x 352 = ₹34,46,749.09  ->  2.44674909
        gross: cash ₹14,745.00 + 9755 x 352 = ₹34,48,505.00  ->  2.448505
        drag : 2.448505 - 2.44674909                         =  0.00175591
    """
    instrument = await make_instrument(db_session, symbol="RISE", isin="INERISE0001")
    for offset, day in enumerate(YEAR_DAYS):
        await make_candle(db_session, instrument.id, day, close=str(100 + offset))
    await db_session.flush()

    entrant = Entrant(hold(instrument.id))
    run = await run_simulation(
        db_session, entrant, start=YEAR_DAYS[0], end=YEAR_DAYS[-1], rates=RATES
    )

    qty = _entry_qty(INITIAL_CASH, Decimal("100"))
    price = _slipped(Decimal("101"), qty, buy=True)  # fills at day two's open
    assert (qty, price) == (Decimal(9755), Decimal("101.06"))
    turnover = (qty * price).quantize(_PAISE, rounding=ROUND_HALF_UP)
    cost = _charges(turnover, buy=True)
    assert (turnover, cost) == (Decimal("985840.30"), Decimal("1170.61"))

    net_end = INITIAL_CASH - turnover - cost + qty * Decimal("352")
    gross_end = INITIAL_CASH - qty * Decimal("101") + qty * Decimal("352")
    assert (net_end, gross_end) == (Decimal("3446749.09"), Decimal("3448505"))

    # Hard literals, because the exponent is 1: CAGR *is* total return here.
    assert run.result.cagr_after_costs == pytest.approx(2.44674909, rel=1e-12)
    assert run.result.cost_drag == pytest.approx(0.00175591, rel=1e-9)
    # ... and the two literals above are consistent with the two equity ends.
    assert run.result.cagr_after_costs == pytest.approx(
        float(net_end / INITIAL_CASH - 1), rel=1e-12
    )
    assert run.result.cost_drag == pytest.approx(
        float((gross_end - net_end) / INITIAL_CASH), rel=1e-9
    )

    assert run.result.max_drawdown == 0.0  # monotonically rising
    assert run.result.trades == 0  # the position is still open at `end`
    assert len(run.fills) == 1
    assert run.fills[0].reason == FillReason.ENTRY
    # Two halves of 2026 are in the window, so a semiannual entrant selects
    # twice -- and the second selection re-picks what is already held, which
    # is not a trade (see `backtest.py`'s no-resize ruling).
    assert entrant.calls == [date(2026, 1, 5), date(2026, 7, 1)]


async def test_a_strategy_that_selects_nothing_trades_nothing_and_does_not_raise(
    db_session: AsyncSession,
) -> None:
    """§5.7's `nifty50_bh` reads an index series and emits no position, so the
    harness has to score a position-free entrant rather than divide by zero."""
    instrument = await make_instrument(db_session, symbol="IDLE", isin="INEIDLE0001")
    for day in FLAT_DAYS:
        await make_candle(db_session, instrument.id, day, close="100")
    await db_session.flush()

    result = await run_backtest(
        db_session,
        Entrant(lambda _i, _d: []),
        start=FLAT_DAYS[0],
        end=FLAT_DAYS[-1],
        rates=RATES,
    )

    assert result == BacktestResult(
        cagr_after_costs=0.0,
        max_drawdown=0.0,
        sharpe=0.0,
        hit_rate=0.0,
        avg_win=0.0,
        avg_loss=0.0,
        turnover=0.0,
        cost_drag=0.0,
        trades=0,
    )


async def test_a_semiannual_schedule_is_honoured_against_a_daily_changing_selection(
    db_session: AsyncSession,
) -> None:
    """The entrant's `select` returns a *different* name every call, so a
    backtester that re-derived its own (daily) rebalance dates would select
    253 times and churn through ~250 round trips instead of one.

    Both halves of the assertion matter: `calls` catches a harness that calls
    `select` daily and filters afterwards, and `trades` catches one that
    honours the schedule for `select` but rebalances the book daily anyway.
    """
    ids = []
    for n in range(3):
        instrument = await make_instrument(db_session, symbol=f"ROT{n}", isin=f"INEROT000{n}")
        ids.append(instrument.id)
        for day in YEAR_DAYS:
            await make_candle(db_session, instrument.id, day, close="100")
    await db_session.flush()

    entrant = Entrant(
        lambda index, _day: [TargetPosition(instrument_id=ids[index % 3], weight=Decimal("0.5"))],
        rebalance=RebalanceSchedule.SEMIANNUAL,
    )
    run = await run_simulation(
        db_session, entrant, start=YEAR_DAYS[0], end=YEAR_DAYS[-1], rates=RATES
    )

    assert entrant.calls == [date(2026, 1, 5), date(2026, 7, 1)]
    # Buy ROT0 (06 Jan), then at the July rebalance sell ROT0 and buy ROT1.
    assert run.result.trades == 1
    assert [(f.trade_date, f.instrument_id, f.side) for f in run.fills] == [
        (date(2026, 1, 6), ids[0], OrderSide.BUY),
        (date(2026, 7, 2), ids[0], OrderSide.SELL),
        (date(2026, 7, 2), ids[1], OrderSide.BUY),
    ]


# --------------------------------------- constraint 1: one `as_of`, always --


async def test_a_bonus_inside_the_window_moves_the_equity_curve_by_no_more_than_costs(
    db_session: AsyncSession,
) -> None:
    """**The enforcement of "the simulation's price path is read once".**

    A 1:1 bonus (`price_factor` 0.5) goes ex on 2026-01-13, strictly inside
    the window. The stored closes step ₹2000 -> ₹1000 across that date, so
    adjusted at a *single* `as_of` of `end` the path is flat at ₹1000: the
    pre-ex bars are multiplied by 0.5 and the ex-date bar is left alone
    (`apply_price_factors` adjusts candles *before* the ex-date).

    A path stitched from one accessor per date instead reads ₹2000 on
    2026-01-12 -- that `as_of` excludes a factor that has not gone ex -- and
    ₹1000 on 2026-01-13, handing the returns engine a -50% day for an action
    that cost the holder nothing. So the threshold below has to be tight: the
    only real move in this fixture is the entry's own cost, about -0.17%.
    """
    instrument = await make_instrument(db_session, symbol="BONUS", isin="INEBONUS001")
    ex_date = date(2026, 1, 13)
    for day in FLAT_DAYS:
        await make_candle(db_session, instrument.id, day, close="2000" if day < ex_date else "1000")
    db_session.add(
        CorporateAction(
            instrument_id=instrument.id,
            isin=instrument.isin,
            symbol=instrument.symbol,
            ex_date=ex_date,
            kind=ActionKind.BONUS.value,
            price_factor=Decimal("0.5"),  # the reciprocal of §3.4's 1:1 ratio
            subject="Bonus 1:1",
            created_at=NOW,
        )
    )
    await db_session.flush()

    run = await run_simulation(
        db_session,
        Entrant(hold(instrument.id)),
        start=FLAT_DAYS[0],
        end=FLAT_DAYS[-1],
        rates=RATES,
    )

    equity = [value for _day, value in run.equity_curve]
    returns = {
        day: float(equity[i + 1] / equity[i] - 1)
        for i, (day, _value) in enumerate(run.equity_curve[1:])
    }
    assert max(abs(r) for r in returns.values()) < 0.005, returns
    # The ex-date and the day before it are the two the stitched path moves.
    assert returns[ex_date] == 0.0
    assert returns[date(2026, 1, 14)] == 0.0
    # The one real move is the entry, and it is the cost of the entry.
    qty = _entry_qty(INITIAL_CASH, Decimal("1000"))
    price = _slipped(Decimal("1000"), qty, buy=True)
    turnover = (qty * price).quantize(_PAISE, rounding=ROUND_HALF_UP)
    settled = INITIAL_CASH - turnover - _charges(turnover, buy=True) + qty * Decimal("1000")
    assert returns[FLAT_DAYS[1]] == pytest.approx(float(settled / INITIAL_CASH - 1), rel=1e-12)
    # The whole path was adjusted on one basis, so the entry priced at ₹1000 --
    # not at the ₹2000 an accessor dated on the signal day would have returned.
    assert run.fills[0].price == price
    assert qty == Decimal(975)  # floor(1000000 / (1020.00 x 1.005))


# ---------------------- constraint 2: one order per instrument per day --


async def test_a_trigger_and_a_queued_removal_on_one_day_net_into_a_single_sell(
    db_session: AsyncSession,
) -> None:
    """`costs.py`'s `dp_applies = (side == SELL)` is exact only while no
    instrument sells twice in a day -- and the composite primary key on
    `candles_daily` constrains *bars*, not orders.

    This fixture produces the collision on purpose. A daily entrant picks
    HITS on day one with a full exit triple and nothing thereafter, so the
    day-two rebalance queues a removal that fills on day three -- the same
    day the bar's low of ₹90 takes out the ₹95 stop. Un-netted that is two
    sells of one instrument on one date, and the ₹15.34 depository charge is
    collected twice where the engine collects it once.

    The two orders also price *differently*, which is what makes the
    assertion specific rather than merely a count: the queued removal fills
    at the open of ₹100 (slipped to ₹99.94) because the open is the first
    price of the session, while the stop would have filled at ₹94.95. Ruling
    2's ordering is therefore observable, not a tie.
    """
    instrument = await make_instrument(db_session, symbol="HITS", isin="INEHITS0001")
    days = weekdays(date(2026, 1, 5), 5)
    for day in days:
        await make_candle(db_session, instrument.id, day, close="100")
    # Day three opens flat and then trades down through the stop intraday.
    await db_session.flush()
    bar = await db_session.get(CandleDaily, {"instrument_id": instrument.id, "trade_date": days[2]})
    assert bar is not None
    bar.open, bar.high, bar.low, bar.close = (
        Decimal("100"),
        Decimal("100"),
        Decimal("90"),
        Decimal("95"),
    )
    await db_session.flush()

    def picks(index: int, _day: date) -> list[TargetPosition]:
        if index > 0:
            return []
        return [
            TargetPosition(
                instrument_id=instrument.id,
                weight=Decimal("1"),
                target=Decimal("120"),
                stop=Decimal("95"),
                exit_date=days[4],
            )
        ]

    run = await run_simulation(
        db_session,
        Entrant(picks, rebalance=RebalanceSchedule.DAILY),
        start=days[0],
        end=days[-1],
        rates=RATES,
    )

    same_day = [(f.instrument_id, f.trade_date) for f in run.fills]
    assert len(same_day) == len(set(same_day)), run.fills
    sells = [f for f in run.fills if f.side == OrderSide.SELL]
    assert len(sells) == 1
    # The queued order owns the day: it executes at the open, and the stop
    # that the bar's low would have hit never gets to fire.
    assert sells[0].trade_date == days[2]
    assert sells[0].reason == FillReason.REMOVAL
    assert sells[0].price == _slipped(Decimal("100"), sells[0].qty, buy=False)
    assert sells[0].price == Decimal("99.94")
    assert sells[0].price != _slipped(Decimal("95"), sells[0].qty, buy=False)
    # One depository charge, not two: the whole of `costs.py`'s equivalence.
    turnover = (sells[0].qty * sells[0].price).quantize(_PAISE, rounding=ROUND_HALF_UP)
    assert sells[0].charge == _charges(turnover, buy=False)
    assert sells[0].charge > RATES.dp_charge  # the dp charge is genuinely in there
    assert run.result.trades == 1


async def test_no_instrument_is_ever_ordered_twice_on_one_date(db_session: AsyncSession) -> None:
    """The same invariant over a longer, busier run: a daily entrant rotating
    two names with full exit triples, so entries, removals and triggers all
    land in the same stream."""
    ids = []
    for n in range(2):
        instrument = await make_instrument(db_session, symbol=f"CHURN{n}", isin=f"INECHRN000{n}")
        ids.append(instrument.id)
        for offset, day in enumerate(FLAT_DAYS):
            await make_candle(
                db_session, instrument.id, day, close=str(100 + (offset * (n + 1)) % 7)
            )
    await db_session.flush()

    entrant = Entrant(
        lambda index, _day: [
            TargetPosition(
                instrument_id=ids[index % 2],
                weight=Decimal("0.5"),
                target=Decimal("103"),
                stop=Decimal("99"),
                exit_date=FLAT_DAYS[-1],
            )
        ],
        rebalance=RebalanceSchedule.DAILY,
    )
    run = await run_simulation(
        db_session, entrant, start=FLAT_DAYS[0], end=FLAT_DAYS[-1], rates=RATES
    )

    keys = [(f.instrument_id, f.trade_date) for f in run.fills]
    assert keys, "the fixture must actually trade, or this proves nothing"
    assert len(keys) == len(set(keys)), sorted(keys)


# ------------------- constraint 3: "all three exits, or none" is checked --


@pytest.mark.parametrize(
    "extras",
    [
        {"target": Decimal("120")},
        {"stop": Decimal("90")},
        {"exit_date": date(2026, 1, 16)},
        {"target": Decimal("120"), "stop": Decimal("90")},
        {"target": Decimal("120"), "exit_date": date(2026, 1, 16)},
        {"stop": Decimal("90"), "exit_date": date(2026, 1, 16)},
    ],
)
async def test_a_partial_exit_triple_is_refused(
    db_session: AsyncSession, extras: dict[str, object]
) -> None:
    """`TargetPosition` accepts a mixed shape and nothing in the type rejects
    it; §5.7 defines only two -- a rebalance position that exits on removal
    (no exits) and a triple-barrier position (all three)."""
    instrument = await make_instrument(db_session, symbol="MIX", isin="INEMIX00001")
    for day in FLAT_DAYS:
        await make_candle(db_session, instrument.id, day, close="100")
    await db_session.flush()

    entrant = Entrant(
        lambda _i, _d: [TargetPosition(instrument_id=instrument.id, weight=Decimal("1"), **extras)]  # type: ignore[arg-type]
    )
    with pytest.raises(ValueError, match="all three exits or none"):
        await run_backtest(db_session, entrant, start=FLAT_DAYS[0], end=FLAT_DAYS[-1], rates=RATES)


@pytest.mark.parametrize("triple", [False, True])
async def test_both_legitimate_exit_shapes_are_accepted(
    db_session: AsyncSession, triple: bool
) -> None:
    """The two shapes §5.7 defines: no exits (exit on removal) and all three.

    `triple=True` also pins that the exit date actually fires -- the barrier
    is a wide ₹1 stop and ₹200 target, so the only thing that can close the
    position is the clock.
    """
    instrument = await make_instrument(db_session, symbol="OK", isin="INEOK000001")
    for day in FLAT_DAYS:
        await make_candle(db_session, instrument.id, day, close="100")
    await db_session.flush()

    def picks(_index: int, _day: date) -> list[TargetPosition]:
        if not triple:
            return [TargetPosition(instrument_id=instrument.id, weight=Decimal("1"))]
        return [
            TargetPosition(
                instrument_id=instrument.id,
                weight=Decimal("1"),
                target=Decimal("200"),
                stop=Decimal("1"),
                exit_date=FLAT_DAYS[-1],
            )
        ]

    run = await run_simulation(
        db_session, Entrant(picks), start=FLAT_DAYS[0], end=FLAT_DAYS[-1], rates=RATES
    )
    reasons = [fill.reason for fill in run.fills]
    expected = [FillReason.ENTRY, TriggerReason.EXIT_DATE] if triple else [FillReason.ENTRY]
    assert reasons == expected
    assert run.result.trades == (1 if triple else 0)


# ------------------------------------------- an index is not tradeable --


async def test_a_target_position_naming_an_index_is_refused(db_session: AsyncSession) -> None:
    """The fifth guard site. A strategy may *read* an index series
    (`PointInTimeData.index_series`); a `TargetPosition` naming one is a bug
    in the entrant, and silently dropping it would leave the entrant's
    remaining weights quietly wrong instead."""
    index = await make_instrument(
        db_session, symbol="NIFTY 50", isin="INEIDX00001", asset_class=AssetClass.NSE_INDEX
    )
    for day in FLAT_DAYS:
        await make_candle(db_session, index.id, day, close="24000")
    await db_session.flush()

    with pytest.raises(ValueError, match="it is an index"):
        await run_backtest(
            db_session,
            Entrant(hold(index.id)),
            start=FLAT_DAYS[0],
            end=FLAT_DAYS[-1],
            rates=RATES,
        )


# ------------------------------------------------ the don't-chase limit --


async def test_an_open_above_the_dont_chase_limit_is_not_taken(db_session: AsyncSession) -> None:
    """§5.5's +2% cap. The signal close is ₹100 so the limit is ₹102.00; the
    next open gaps to ₹103 and the entry is simply not taken -- no fill, no
    charge, and the equity curve never leaves cash."""
    instrument = await make_instrument(db_session, symbol="GAP", isin="INEGAP00001")
    for day in FLAT_DAYS:
        gapped = "100" if day == FLAT_DAYS[0] else "103"
        await make_candle(db_session, instrument.id, day, close=gapped)
    await db_session.flush()

    entrant = Entrant(hold(instrument.id), rebalance=RebalanceSchedule.SEMIANNUAL)
    run = await run_simulation(
        db_session, entrant, start=FLAT_DAYS[0], end=FLAT_DAYS[-1], rates=RATES
    )

    assert run.fills == ()
    assert {value for _day, value in run.equity_curve} == {INITIAL_CASH}
    assert run.result.cagr_after_costs == 0.0
    assert run.result.cost_drag == 0.0


async def test_an_open_exactly_at_the_dont_chase_limit_is_taken(db_session: AsyncSession) -> None:
    """ "within the limit" includes the limit itself; ₹102.00 is exactly +2%."""
    instrument = await make_instrument(db_session, symbol="EDGE", isin="INEEDGE0001")
    for day in FLAT_DAYS:
        at_limit = "100" if day == FLAT_DAYS[0] else "102"
        await make_candle(db_session, instrument.id, day, close=at_limit)
    await db_session.flush()

    run = await run_simulation(
        db_session,
        Entrant(hold(instrument.id)),
        start=FLAT_DAYS[0],
        end=FLAT_DAYS[-1],
        rates=RATES,
    )
    assert len(run.fills) == 1
    assert run.fills[0].price == _slipped(Decimal("102"), run.fills[0].qty, buy=True)


# ------------------------------------- constraint 5: the tick is wired in --


async def test_the_instruments_tick_size_governs_the_fill_price(db_session: AsyncSession) -> None:
    """Slippage is aligned to the instrument's own tick, not to paise.

    The reference open is ₹50.02, which is a whole paise but not a whole
    5-paise tick. A backtester that forgot to pass `tick` would quantize the
    slipped ₹50.045 to ₹50.05 -- the same answer by luck -- so the fixture
    uses an open that lands differently under the two rules: ₹50.02 slips to
    ₹50.045, which is ₹50.05 on the tick and ₹50.05 on paise... so the
    *reference* is chosen off-tick and the assertion is on the tick grid
    itself, which paise rounding cannot satisfy for ₹50.01.
    """
    instrument = await make_instrument(
        db_session, symbol="TICK", isin="INETICK0001", tick_size_paise=5
    )
    for day in FLAT_DAYS:
        await make_candle(
            db_session, instrument.id, day, close="50.01" if day != FLAT_DAYS[0] else "50"
        )
    await db_session.flush()

    run = await run_simulation(
        db_session,
        Entrant(hold(instrument.id)),
        start=FLAT_DAYS[0],
        end=FLAT_DAYS[-1],
        rates=RATES,
    )
    assert len(run.fills) == 1
    price = run.fills[0].price
    assert price == _slipped(Decimal("50.01"), run.fills[0].qty, buy=True, tick=Decimal("0.05"))
    assert price == Decimal("50.05")  # not ₹50.04, which paise rounding would give
    assert price % Decimal("0.05") == 0


# -------------------------------------------- the trade-shaped metrics --


async def test_hit_rate_and_average_win_and_loss_are_per_trade_return_fractions(
    db_session: AsyncSession,
) -> None:
    """Ruling 3: `avg_win` and `avg_loss` are *return fractions*, not rupees.

    Two names, one closed at a profit and one at a loss, so `hit_rate` is
    exactly 0.5 and each average is a single trade's own return -- derived
    here from the fills rather than from the metric fields.
    """
    up = await make_instrument(db_session, symbol="UP", isin="INEUP000001")
    down = await make_instrument(db_session, symbol="DOWN", isin="INEDOWN0001")
    days = weekdays(date(2026, 1, 5), 6)
    for day in days:
        await make_candle(db_session, up.id, day, close="100")
        await make_candle(db_session, down.id, day, close="100")
    # Day four: UP gaps through its ₹110 target, DOWN through its ₹90 stop.
    await db_session.flush()
    for instrument_id, level in ((up.id, "112"), (down.id, "88")):
        bar = await db_session.get(
            CandleDaily, {"instrument_id": instrument_id, "trade_date": days[3]}
        )
        assert bar is not None
        bar.open = bar.high = bar.low = bar.close = Decimal(level)
    await db_session.flush()

    def picks(index: int, _day: date) -> list[TargetPosition]:
        if index > 0:
            return []
        return [
            TargetPosition(
                instrument_id=i,
                weight=Decimal("0.4"),
                target=Decimal("110"),
                stop=Decimal("90"),
                exit_date=days[-1],
            )
            for i in (up.id, down.id)
        ]

    run = await run_simulation(
        db_session,
        Entrant(picks, rebalance=RebalanceSchedule.SEMIANNUAL),
        start=days[0],
        end=days[-1],
        rates=RATES,
    )

    assert run.result.trades == 2
    assert run.result.hit_rate == 0.5
    by_instrument: dict[int, list[Fill]] = {}
    for fill in run.fills:
        by_instrument.setdefault(fill.instrument_id, []).append(fill)
    assert sorted(len(f) for f in by_instrument.values()) == [2, 2]
    expected: list[float] = []
    for entry, exit_ in by_instrument.values():
        paid = entry.qty * entry.price + entry.charge
        got = exit_.qty * exit_.price - exit_.charge
        expected.append(float((got - paid) / paid))
    assert run.result.avg_win == pytest.approx(max(expected), rel=1e-12)
    assert run.result.avg_loss == pytest.approx(min(expected), rel=1e-12)
    assert run.result.avg_win > 0.0 > run.result.avg_loss
    # The target exits at its own level with no slippage (§4.3's table, and
    # `triggers.py`'s ruling on it); the stop exits slipped against the seller.
    exits = {f.instrument_id: f for f in run.fills if f.side == OrderSide.SELL}
    assert exits[up.id].reason == TriggerReason.TARGET
    assert exits[up.id].price == Decimal("112.0000")
    assert exits[down.id].reason == TriggerReason.STOP_LOSS
    assert exits[down.id].price == _slipped(Decimal("88"), exits[down.id].qty, buy=False)


async def test_turnover_is_annualised_traded_value_over_mean_equity(
    db_session: AsyncSession,
) -> None:
    """One entry and nothing else over 253 days, so the annualisation factor
    is `252 / 252 = 1` and turnover is a single division.

    That the factor is 1 is a fact about **252**, not about the window: this
    assertion therefore pins the annualisation basis as well as the ratio,
    and annualising on 365 calendar days instead reports 1.4162 where the
    division gives 0.9778.
    """
    instrument = await make_instrument(db_session, symbol="TURN", isin="INETURN0001")
    for day in YEAR_DAYS:
        await make_candle(db_session, instrument.id, day, close="100")
    await db_session.flush()

    run = await run_simulation(
        db_session,
        Entrant(hold(instrument.id)),
        start=YEAR_DAYS[0],
        end=YEAR_DAYS[-1],
        rates=RATES,
    )
    traded = sum((f.qty * f.price for f in run.fills), Decimal(0))
    mean_equity = sum((v for _d, v in run.equity_curve), Decimal(0)) / len(run.equity_curve)
    assert run.result.turnover == pytest.approx(float(traded / mean_equity), rel=1e-12)
    assert run.result.turnover > 0.9  # one near-full-portfolio entry


# ------------------------------------------------------------ the window --


async def test_a_window_with_fewer_than_two_trading_days_is_refused(
    db_session: AsyncSession,
) -> None:
    instrument = await make_instrument(db_session, symbol="ONE", isin="INEONE00001")
    await make_candle(db_session, instrument.id, FLAT_DAYS[0], close="100")
    await db_session.flush()

    with pytest.raises(ValueError, match="at least two trading days"):
        await run_backtest(
            db_session,
            Entrant(hold(instrument.id)),
            start=FLAT_DAYS[0],
            end=FLAT_DAYS[0],
            rates=RATES,
        )


async def test_the_simulation_reads_no_candle_after_end(db_session: AsyncSession) -> None:
    """`end` is the single `as_of`, and it is an upper bound as well as the
    adjustment basis: bars after it must not reach the equity curve."""
    instrument = await make_instrument(db_session, symbol="AFTER", isin="INEAFTR0001")
    for day in FLAT_DAYS:
        await make_candle(db_session, instrument.id, day, close="100")
    for day in weekdays(FLAT_DAYS[-1] + timedelta(days=1), 5):
        await make_candle(db_session, instrument.id, day, close="500")
    await db_session.flush()

    run = await run_simulation(
        db_session,
        Entrant(hold(instrument.id)),
        start=FLAT_DAYS[0],
        end=FLAT_DAYS[-1],
        rates=RATES,
    )
    assert [day for day, _value in run.equity_curve] == FLAT_DAYS
    assert run.result.cagr_after_costs < 0.0  # the ₹500 bars never arrive


async def test_run_backtest_returns_exactly_the_run_s_result(db_session: AsyncSession) -> None:
    """Two entry points, one simulation: `run_backtest` must not be a second
    code path that could drift from `run_simulation`."""
    instrument = await make_instrument(db_session, symbol="SAME", isin="INESAME0001")
    for day in FLAT_DAYS:
        await make_candle(db_session, instrument.id, day, close="100")
    await db_session.flush()

    result = await run_backtest(
        db_session,
        Entrant(hold(instrument.id)),
        start=FLAT_DAYS[0],
        end=FLAT_DAYS[-1],
        rates=RATES,
    )
    run = await run_simulation(
        db_session,
        Entrant(hold(instrument.id)),
        start=FLAT_DAYS[0],
        end=FLAT_DAYS[-1],
        rates=RATES,
    )
    assert result == run.result


@pytest.mark.parametrize(
    ("schedule", "day", "next_bucket", "same_bucket"),
    [
        (RebalanceSchedule.DAILY, date(2026, 1, 5), date(2026, 1, 6), date(2026, 1, 5)),
        (RebalanceSchedule.WEEKLY, date(2026, 1, 5), date(2026, 1, 12), date(2026, 1, 7)),
        (RebalanceSchedule.MONTHLY, date(2026, 1, 5), date(2026, 2, 5), date(2026, 1, 28)),
        (RebalanceSchedule.QUARTERLY, date(2026, 1, 5), date(2026, 4, 5), date(2026, 3, 30)),
        (RebalanceSchedule.SEMIANNUAL, date(2026, 1, 5), date(2026, 7, 5), date(2026, 6, 30)),
    ],
    ids=["daily", "weekly", "monthly", "quarterly", "semiannual"],
)
def test_every_rebalance_schedule_buckets_its_own_period(
    schedule: str, day: date, next_bucket: date, same_bucket: date
) -> None:
    """All five members, because only two of them were exercised.

    Review measured that collapsing WEEKLY, MONTHLY and QUARTERLY to "once a
    year" fired **zero** tests -- only DAILY and SEMIANNUAL were reached by
    any fixture. §5.7 has entrants on each of the three unpinned cadences
    (`clenow_momentum` weekly, `dual_momentum` monthly, `lowvol50`
    quarterly), and `quarterly` exists at all only because Task 4's Ruling 7
    added it for `lowvol50` -- so an untested member is an untested entrant.

    `_rebalance_bucket` is pure, so this needs no database and no simulation.
    Each row asserts **both** directions: a date in the next period gets a
    different bucket (otherwise the schedule never rebalances), and a date
    inside the same period gets the same one (otherwise it rebalances every
    day and the schedule is decorative). One direction alone is satisfiable
    by a function that returns a constant, or by one that returns the day.
    """
    assert _rebalance_bucket(day, schedule) != _rebalance_bucket(next_bucket, schedule)
    assert _rebalance_bucket(day, schedule) == _rebalance_bucket(same_bucket, schedule)
