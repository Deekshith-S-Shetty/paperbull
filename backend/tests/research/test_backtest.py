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
    score_curve,
)
from paperbull.research.pit import PointInTimeData
from paperbull.research.strategy import Horizon, RebalanceSchedule, TargetPosition
from paperbull.trading.charges import ChargeRates
from paperbull.trading.enums import OrderSide, TriggerReason
from paperbull.trading.models import ExitPlan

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


def test_the_restated_constants_still_match_the_module() -> None:
    """The three constants above are restated, not imported -- so something
    has to notice when `backtest.py` moves one.

    This is the only place in the file that reads them off the module, and it
    is an equality check rather than a derivation. That separation is the
    point: the derivations stay blind to the module's values (so a change to
    one *fails* a test instead of silently relabelling what the test expects),
    and this one assertion says out loud which values the whole file assumes.
    A 252 -> 365 change in `backtest.py` now fires here **and** in every CAGR
    literal, where before it fired in neither.
    """
    assert backtest_module.INITIAL_CASH == INITIAL_CASH  # §5.7: ₹10L per entrant
    assert backtest_module.DONT_CHASE_HEADROOM == DONT_CHASE_HEADROOM  # §5.5: +2%
    assert backtest_module.TRADING_DAYS_PER_YEAR == TRADING_DAYS_PER_YEAR  # trading days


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

    # **The *price* series is monotonically rising; the *equity* curve is
    # not.** It starts at ₹10,00,000 of cash and drops to ₹9,98,244.09 the
    # moment the entry fills, because the fill price (₹101.06, slipped) is
    # above the mark (₹101.00) and the charge is paid on top. That is the one
    # and only decline in the window, so max drawdown here is exactly the
    # friction on one trade -- which is also what `cost_drag` measures, from
    # the other end of the curve:
    #
    #     peak - trough  = 1000000.00 - 998244.09 = 1755.91
    #     gross - net    = 3448505.00 - 3446749.09 = 1755.91
    #
    # The two agree because the exponent is 1 and both are divided by the
    # same ₹10,00,000, so this fixture pins the two fields against each other
    # and not just against literals. Before `_statistics` read drawdown from
    # the level curve, this reported 0.0 -- the returns accessor rebases at
    # the second point, so a fall on the first period was invisible.
    assert run.result.max_drawdown == pytest.approx(0.00175591, rel=1e-9)
    assert run.result.max_drawdown == pytest.approx(run.result.cost_drag, rel=1e-9)
    assert run.equity_curve[1][1] == Decimal("998244.09")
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


# ------------------------------------------------- Ruling 1: no resizing --


@pytest.mark.parametrize("direction", ["rising", "falling"])
async def test_a_rebalance_does_not_resize_a_position_it_reselects(
    db_session: AsyncSession, direction: str
) -> None:
    """Ruling 1, pinned **where the resize would have been affordable**.

    `test_a_rising_series_yields_the_hand_computed_cagr` looks like it pins
    this -- it re-selects a held name at the July rebalance and asserts one
    fill -- but at weight 1 the book is fully invested (cash ₹12,989) and the
    resize buy would be **declined for cash** regardless. That assertion is
    satisfied by the affordability refusal, not by the no-resize guard, so it
    is vacuous for this purpose. Review measured exactly that: deleting the
    guard leaves all 87 research tests passing.

    This fixture removes the confound by holding **weight 0.25**, so three
    quarters of the book is cash throughout, and runs both directions because
    they resize opposite ways:

    - **rising** (₹100 -> ₹352): the price outruns the portfolio, so a 25%
      weight needs *fewer* shares by July -- 1,403 against 2,438 held.
    - **falling** (₹352 -> ₹100): a 25% weight needs *more* -- 988 against
      692 held.

    **Weight 0.25 rather than 0.5, and that was measured, not chosen.** At
    0.5 the rising direction is *still* vacuous: deleting the guard makes the
    code attempt a full re-entry at the new target size, and 3,467 shares at
    ₹227 is ₹787,009 against ₹506,545 of cash, so the sabotage is declined for
    cash and the test passes anyway -- the same masking this test exists to
    escape, one layer down. At 0.25 both directions are affordable under
    *both* plausible resize shapes (a delta order and a naive full re-entry),
    and the assertions below check that rather than assume it.

    Everything non-vacuous here is executable rather than narrated: the test
    derives what the resize *would* have ordered from the equity curve and
    asserts both that it differs from what is held and that the book could
    have paid for it. When M3c reverses Ruling 1 (`clenow_momentum`,
    `mom_regime`), this test changes -- which is the point of it.
    """
    instrument = await make_instrument(db_session, symbol="DRIFT", isin="INEDRFT0001")
    closes = [
        str(100 + offset) if direction == "rising" else str(352 - offset)
        for offset in range(len(YEAR_DAYS))
    ]
    for day, close in zip(YEAR_DAYS, closes, strict=True):
        await make_candle(db_session, instrument.id, day, close=close)
    await db_session.flush()

    weight = Decimal("0.25")
    entrant = Entrant(hold(instrument.id, "0.25"))
    run = await run_simulation(
        db_session, entrant, start=YEAR_DAYS[0], end=YEAR_DAYS[-1], rates=RATES
    )

    # Both rebalances happened, and the second re-selected what was held.
    assert entrant.calls == [date(2026, 1, 5), date(2026, 7, 1)]

    # One fill, ever: the entry. No resize at the July rebalance.
    first_close = Decimal(closes[0])
    held_qty = _entry_qty(INITIAL_CASH, first_close, weight)
    assert run.fills == (
        Fill(
            trade_date=YEAR_DAYS[1],
            instrument_id=instrument.id,
            side=OrderSide.BUY,
            qty=held_qty,
            price=run.fills[0].price,
            charge=run.fills[0].charge,
            reason=FillReason.ENTRY,
        ),
    )
    assert run.result.trades == 0

    # The quantity never changed: final equity is cash-after-entry plus the
    # *entry* quantity marked at the last close.
    entry = run.fills[0]
    turnover = (entry.qty * entry.price).quantize(_PAISE, rounding=ROUND_HALF_UP)
    assert entry.charge == _charges(turnover, buy=True)
    cash = INITIAL_CASH - turnover - entry.charge
    assert run.equity_curve[-1][1] == cash + held_qty * Decimal(closes[-1])

    # --- the half that makes this non-vacuous, computed from the run itself --
    july = date(2026, 7, 1)
    equity_at_july = dict(run.equity_curve)[july]
    close_at_july = Decimal(closes[YEAR_DAYS.index(july)])
    would_resize_to = _entry_qty(equity_at_july, close_at_july, weight)
    assert would_resize_to != held_qty, (
        "the fixture must make the resize observable, or this test proves nothing"
    )
    cash_at_july = equity_at_july - held_qty * close_at_july
    if direction == "falling":
        assert would_resize_to > held_qty  # a top-up
        assert (would_resize_to - held_qty) * close_at_july < cash_at_july / 4
    else:
        assert would_resize_to < held_qty  # a reduction
    # And the naive shape -- re-entering the whole new target size rather
    # than ordering the delta -- is affordable too, so neither reading of
    # "resize" is silently blocked by the cash check. This is the assertion
    # that was missing at weight 0.5.
    assert would_resize_to * close_at_july < cash_at_july


async def test_reselecting_a_held_position_at_a_different_weight_is_refused(
    db_session: AsyncSession,
) -> None:
    """Ruling 1 cannot honour a reweight, so it refuses one rather than
    discarding it -- the same philosophy `_check_exit_shape` applies.

    This is the path `clenow_momentum` (ATR risk-parity sizing) and
    `mom_regime` ("scaled to cash in Risk-off mood") will take in M3c: both
    recompute a weight per rebalance for names they keep holding, and for
    `mom_regime` that *is* the strategy. Failing loudly beats reporting a
    CAGR for a strategy nobody wrote.
    """
    instrument = await make_instrument(db_session, symbol="REWT", isin="INEREWT0001")
    for day in YEAR_DAYS:
        await make_candle(db_session, instrument.id, day, close="100")
    await db_session.flush()

    # 0.5 at the January rebalance, 0.25 at the July one.
    weights = ["0.5", "0.25"]
    entrant = Entrant(
        lambda index, _day: [
            TargetPosition(instrument_id=instrument.id, weight=Decimal(weights[index]))
        ]
    )
    with pytest.raises(ValueError, match=r"already held at weight 0\.5 and this rebalance asks"):
        await run_simulation(
            db_session, entrant, start=YEAR_DAYS[0], end=YEAR_DAYS[-1], rates=RATES
        )


async def test_reselecting_a_held_position_at_the_same_weight_is_not_refused(
    db_session: AsyncSession,
) -> None:
    """The five fixed-count index replicas re-select at a constant weight, so
    the refusal above must not catch them."""
    instrument = await make_instrument(db_session, symbol="SAMEW", isin="INESAMW0001")
    for day in YEAR_DAYS:
        await make_candle(db_session, instrument.id, day, close="100")
    await db_session.flush()

    entrant = Entrant(hold(instrument.id, "0.5"))
    run = await run_simulation(
        db_session, entrant, start=YEAR_DAYS[0], end=YEAR_DAYS[-1], rates=RATES
    )
    assert len(entrant.calls) == 2
    assert len(run.fills) == 1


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


async def test_a_position_is_not_exit_evaluated_on_its_own_entry_day(
    db_session: AsyncSession,
) -> None:
    """Constraint 2's *other* collision shape: a same-day entry and exit would
    be two orders for one instrument on one date.

    The entry day's bar breaches its own stop -- it opens at ₹100 and trades
    down to a low of ₹90, through the ₹95 stop -- and the position still is
    not sold that day. It sells on the **next** bar, which breaches
    identically, so this pins a one-day deferral and not a permanent
    immunity: an exit that never fired at all would also produce one fill,
    and that is not what is asserted.

    **What enforces this is the ordering in `run`, not the guard that reads
    as though it does.** `_triggers(positions, day)` is awaited to completion
    *before* the day's orders execute, so a position entered today is not yet
    in `positions` when triggers are computed, and
    `if position.entry_date >= day: continue` can never be true. Measured:
    with this fixture in place, deleting that line still leaves every test
    passing -- it is a backstop against a future reordering of `run`, in the
    same spirit as `trading/fills.py`'s index and suspended-instrument
    checks, and it is documented as one. This test pins the **behaviour**,
    which is what callers depend on, and would catch a reordering that made
    the guard load-bearing and then removed it.
    """
    instrument = await make_instrument(db_session, symbol="SELFHIT", isin="INESLFH0001")
    days = weekdays(date(2026, 1, 5), 5)
    for day in days:
        await make_candle(db_session, instrument.id, day, close="100")
    await db_session.flush()
    # The entry day (days[1]) and the day after both trade through the stop.
    for day in (days[1], days[2]):
        bar = await db_session.get(CandleDaily, {"instrument_id": instrument.id, "trade_date": day})
        assert bar is not None
        bar.open, bar.high, bar.low, bar.close = (
            Decimal("100"),
            Decimal("100"),
            Decimal("90"),
            Decimal("100"),
        )
    await db_session.flush()

    stop = Decimal("95")
    entrant = Entrant(
        lambda _index, _day: [
            TargetPosition(
                instrument_id=instrument.id,
                weight=Decimal("1"),
                target=Decimal("120"),
                stop=stop,
                exit_date=days[4],
            )
        ]
    )
    run = await run_simulation(db_session, entrant, start=days[0], end=days[-1], rates=RATES)

    # The fixture is only meaningful if the entry day really does breach.
    entry_bar = await db_session.get(
        CandleDaily, {"instrument_id": instrument.id, "trade_date": days[1]}
    )
    assert entry_bar is not None
    assert entry_bar.low <= stop < entry_bar.open, "the entry bar must breach its own stop"

    assert [(f.trade_date, f.side, f.reason) for f in run.fills] == [
        (days[1], OrderSide.BUY, FillReason.ENTRY),
        (days[2], OrderSide.SELL, TriggerReason.STOP_LOSS),
    ]
    # One order per instrument per day, which is the rule this serves.
    assert run.fills[0].trade_date != run.fills[1].trade_date
    assert run.fills[1].price == _slipped(stop, run.fills[1].qty, buy=False)
    assert run.result.trades == 1


async def test_the_entry_day_backstop_suppresses_a_trigger_directly(
    db_session: AsyncSession,
) -> None:
    """`_triggers`' `entry_date >= day` check, exercised on its own.

    The test above pins the *behaviour* but cannot reach this check: `run`
    computes triggers before the day's fills land, so a position dated today
    is never in `positions` when `_triggers` runs, and deleting the check
    leaves the whole suite green. Rather than leave an unreachable branch
    with nothing behind it -- the "shadowed predicate" shape this project
    keeps catching -- the check is called directly here, with the *same*
    position dated two different ways against a bar that breaches its stop.
    That is what would make a future reordering of `run` fail loudly instead
    of silently round-tripping a position inside one day.
    """
    instrument = await make_instrument(db_session, symbol="BACKST", isin="INEBKST0001")
    days = weekdays(date(2026, 1, 5), 3)
    for day in days:
        await make_candle(db_session, instrument.id, day, close="100", low="90")
    await db_session.flush()

    simulation = backtest_module._Simulation(
        db_session,
        Entrant(lambda _i, _d: []),
        days=days,
        rates=RATES,
        initial_cash=INITIAL_CASH,
    )
    # Populate the price path through the supported accessor.
    assert await simulation._bar(instrument.id, days[1]) is not None

    def position_entered_on(day: date) -> backtest_module._Position:
        return backtest_module._Position(
            qty=Decimal(10),
            entry_date=day,
            paid=Decimal("1000.00"),
            exit_date=None,
            plan=ExitPlan(stop_loss=Decimal("95"), target=Decimal("120")),
            weight=Decimal("1"),
        )

    # Entered today: suppressed, even though the bar's low of ₹90 is through
    # the ₹95 stop.
    assert await simulation._triggers({instrument.id: position_entered_on(days[1])}, days[1]) == {}
    # Entered yesterday: the identical bar fires the stop.
    fired = await simulation._triggers({instrument.id: position_entered_on(days[0])}, days[1])
    assert [order.reason for order in fired.values()] == [TriggerReason.STOP_LOSS]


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


# --------------- §4.3's exit date: a deadline, resolved to a session --

# Ten weekdays straddling one weekend, so a Saturday exit date has a trading
# day on *both* sides of it. Every pre-existing exit-date fixture in this file
# puts the date on a weekday that has a bar -- the one case where "last trading
# day at or before" and "first trading day at or after" give the same answer,
# which is why the divergence from §4.3 survived to a whole-branch review.
SPAN_DAYS = weekdays(date(2026, 1, 5), 10)  # 05..09 Jan, then 12..16 Jan


def _barrier_at(instrument_id: int, exit_date: date) -> Callable[[int, date], list[TargetPosition]]:
    """A triple-barrier pick whose only live exit is the clock: the ₹200 target
    and ₹1 stop cannot be touched by a flat ₹100 series."""
    return lambda _index, _day: [
        TargetPosition(
            instrument_id=instrument_id,
            weight=Decimal("0.5"),
            target=Decimal("200"),
            stop=Decimal("1"),
            exit_date=exit_date,
        )
    ]


@pytest.mark.parametrize(
    ("exit_date", "fires_on", "never_on", "wrong_rule"),
    [
        (
            date(2026, 1, 10),
            date(2026, 1, 9),
            date(2026, 1, 12),
            "`day >= exit_date` fires on the first trading day at or AFTER the date",
        ),
        (
            date(2026, 1, 9),
            date(2026, 1, 9),
            date(2026, 1, 8),
            "`bisect_left` resolves a date that IS in the calendar to the one before it",
        ),
    ],
    ids=["a Saturday exit date", "a Friday exit date -- a trading day"],
)
async def test_an_exit_date_resolves_to_the_last_trading_day_at_or_before_it(
    db_session: AsyncSession,
    exit_date: date,
    fires_on: date,
    never_on: date,
    wrong_rule: str,
) -> None:
    """§4.3's table, spec line 212: *"Exit date | 15:20 IST on last trading day
    ≤ exit date | Market sell"*.

    **The spec states the rule outright, so this is not a question of matching
    the engine's convention -- the old behaviour contradicted the spec.** That
    matters for how re-litigable it is: `fire_due_exit_dates`
    (`trading/sweeps.py:860-864`) implements this row, and
    `_exit_date_is_due` now implements the same row, but "the engine does it
    this way" is an argument someone can reopen and a spec table row is not.

    **Two rows, because the rule has two halves and one fixture cannot witness
    both.** Each names the wrong answer it excludes, and the excluded day has
    an identically-priced bar in every case, so "a sell happened" passes under
    either wrong rule:

    - **Saturday 2026-01-10** has no session, so resolving the deadline *down*
      to the Friday is visible. `day >= position.exit_date` -- what this module
      used to do -- fires on the **Monday** instead: three calendar days later
      and a trading day *past* a deadline. §5.4 makes the comparison against
      the live paper-trading record the primary deciding metric, so that was
      the metric disagreeing with itself on the ~30% of exit dates that are not
      trading days.
    - **Friday 2026-01-09 is itself a trading day**, which is the *common* case
      and the one the resolution has to leave alone. Nothing else in this file
      can see it: for a date absent from the calendar `bisect_left` and
      `bisect_right` agree, so all three of the fix wave's own first fixtures
      were indifferent to the flip, and the four pre-existing `exit_date`
      fixtures assert counts, reasons and uniqueness but never the **sell
      date**. Measured: `bisect_right` → `bisect_left`, match count 1, left
      127 tests passing while every clock exit booked a trading day early.

    That second row is catalogued **shape 4 -- a fixture making the property
    vacuous -- recurring for the third time on this branch**, and this time
    inside the fix for one of the first two. The fixture that proves the *old*
    bug (a non-trading exit date) is exactly the fixture that cannot see the
    *new* one, because the two bisects only differ on a date that is present in
    the list. **A fixture chosen to exercise the interesting case is not
    thereby a witness for the ordinary one.**
    """
    instrument = await make_instrument(db_session, symbol="DEADLN", isin="INEDDLN0001")
    for day in SPAN_DAYS:
        await make_candle(db_session, instrument.id, day, close="100")
    await db_session.flush()

    # The fixture only means anything if the window really straddles a weekend
    # and the excluded day is a real, priced session.
    assert date(2026, 1, 10).weekday() == 5 and date(2026, 1, 10) not in SPAN_DAYS
    assert (date(2026, 1, 8), date(2026, 1, 9), date(2026, 1, 12)) == (
        SPAN_DAYS[3],
        SPAN_DAYS[4],
        SPAN_DAYS[5],
    )
    assert fires_on in SPAN_DAYS and never_on in SPAN_DAYS
    assert SPAN_DAYS.index(never_on) != SPAN_DAYS.index(fires_on)

    run = await run_simulation(
        db_session,
        Entrant(_barrier_at(instrument.id, exit_date)),
        start=SPAN_DAYS[0],
        end=SPAN_DAYS[-1],
        rates=RATES,
    )

    sells = [fill for fill in run.fills if fill.side == OrderSide.SELL]
    assert [fill.reason for fill in sells] == [TriggerReason.EXIT_DATE]
    assert sells[0].trade_date == fires_on, "§4.3: the last trading day at or before the date"
    assert sells[0].trade_date != never_on, wrong_rule
    assert sells[0].price == _slipped(Decimal("100"), sells[0].qty, buy=False)
    assert run.result.trades == 1


@pytest.mark.parametrize(
    ("exit_date", "sells_on"),
    [
        (date(2026, 1, 20), None),
        (date(2026, 1, 2), SPAN_DAYS[2]),
    ],
    ids=["after the window ends", "before the window starts"],
)
async def test_an_exit_date_outside_the_window_is_marked_or_overdue(
    db_session: AsyncSession, exit_date: date, sells_on: date | None
) -> None:
    """The two edges of resolving a deadline against the window's own calendar.

    **After `end`**: no trading day in the window is at or before the deadline
    *from below*, and Ruling 3 does not force-close an open position at `end`
    -- it is marked to market. Resolving the date to the window's last day
    instead would liquidate every long-horizon position on the final bar and
    charge the portfolio for a trade the strategy never made, which is exactly
    the understatement Ruling 3 exists to avoid.

    **Before `start`**: the deadline has already passed, so the engine's
    `effective > today` is false from its first sweep and it fires at the first
    opportunity. Here that is `SPAN_DAYS[2]` -- the entry lands on
    `SPAN_DAYS[1]` and a position is not exit-evaluated on its own entry day.
    """
    instrument = await make_instrument(db_session, symbol="EDGEDT", isin="INEEDGD0001")
    for day in SPAN_DAYS:
        await make_candle(db_session, instrument.id, day, close="100")
    await db_session.flush()

    run = await run_simulation(
        db_session,
        Entrant(_barrier_at(instrument.id, exit_date)),
        start=SPAN_DAYS[0],
        end=SPAN_DAYS[-1],
        rates=RATES,
    )

    assert [fill.trade_date for fill in run.fills if fill.side == OrderSide.BUY] == [SPAN_DAYS[1]]
    sells = [fill for fill in run.fills if fill.side == OrderSide.SELL]
    if sells_on is None:
        assert sells == [], "an exit date beyond `end` must not force a close (Ruling 3)"
        assert run.result.trades == 0
    else:
        assert [(fill.trade_date, fill.reason) for fill in sells] == [
            (sells_on, TriggerReason.EXIT_DATE)
        ]
        assert run.result.trades == 1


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


# ------------------------------- cash, and prices that stop arriving --


async def test_an_entry_the_cash_cannot_cover_is_not_taken(db_session: AsyncSession) -> None:
    """§5.6: "bought at next open if within the don't-chase limit **and cash
    is available**; otherwise logged `not_taken`".

    **This rule earns a test of its own because it is strong enough to hide
    other tests' failures.** It is what made the first attempt at
    `test_a_rebalance_does_not_resize_a_position_it_reselects` vacuous in the
    rising direction, and what made the original rising-series test look as
    though it pinned Ruling 1 when it did not: a fully invested book declines
    the next buy for cash, so "no second fill" proves nothing about *why*.
    A mechanism that can mask an assertion should itself be pinned, so that
    it is a known quantity rather than an ambient one.

    Two names at weight 0.6 ask for 120% of the book. The first fills; the
    second needs ₹5,86,346.59 against ₹4,13,653.41 left, and is dropped with
    no fill and no charge rather than part-filled.
    """
    first = await make_instrument(db_session, symbol="AFFORD1", isin="INEAFRD001")
    second = await make_instrument(db_session, symbol="AFFORD2", isin="INEAFRD002")
    for day in FLAT_DAYS:
        await make_candle(db_session, first.id, day, close="100")
        await make_candle(db_session, second.id, day, close="100")
    await db_session.flush()

    entrant = Entrant(
        lambda _index, _day: [
            TargetPosition(instrument_id=first.id, weight=Decimal("0.6")),
            TargetPosition(instrument_id=second.id, weight=Decimal("0.6")),
        ]
    )
    run = await run_simulation(
        db_session, entrant, start=FLAT_DAYS[0], end=FLAT_DAYS[-1], rates=RATES
    )

    # Derivation: both orders are sized identically, and only one fits.
    qty = _entry_qty(INITIAL_CASH, Decimal("100"), Decimal("0.6"))
    assert qty == Decimal(5853)
    price = _slipped(Decimal("100"), qty, buy=True)
    turnover = (qty * price).quantize(_PAISE, rounding=ROUND_HALF_UP)
    charge = _charges(turnover, buy=True)
    assert (turnover, charge) == (Decimal("585651.18"), Decimal("695.41"))
    cash_left = INITIAL_CASH - turnover - charge
    assert cash_left == Decimal("413653.41")
    assert turnover + charge > cash_left, "the fixture must make the second buy unaffordable"

    # Exactly one fill, and it is the one that fit. No partial fill.
    assert len(run.fills) == 1
    assert run.fills[0].instrument_id == first.id
    assert run.fills[0].qty == qty
    assert {value for _day, value in run.equity_curve[1:]} == {cash_left + qty * Decimal("100")}


async def test_a_holding_whose_bars_stop_arriving_is_carried_at_its_last_close(
    db_session: AsyncSession,
) -> None:
    """A suspended or untraded name keeps its last observed value rather than
    vanishing from the equity curve.

    HALTED trades for six days and then stops; FILLER keeps the window's
    calendar at eleven days. Without the forward-fill the holding would
    contribute nothing from the seventh day on and the curve would collapse
    to cash -- a 97% single-day loss on an instrument that merely stopped
    printing bars, which is the same class of error as a stitched price path:
    a data artifact scored as a return.
    """
    halted = await make_instrument(db_session, symbol="HALTED", isin="INEHALT0001")
    filler = await make_instrument(db_session, symbol="FILLER", isin="INEFILL0001")
    for day in FLAT_DAYS[:6]:
        await make_candle(db_session, halted.id, day, close="100")
    for day in FLAT_DAYS:  # never selected; it only supplies trading days
        await make_candle(db_session, filler.id, day, close="50")
    await db_session.flush()

    run = await run_simulation(
        db_session,
        Entrant(hold(halted.id)),
        start=FLAT_DAYS[0],
        end=FLAT_DAYS[-1],
        rates=RATES,
    )

    assert [day for day, _value in run.equity_curve] == FLAT_DAYS  # all eleven
    entry = run.fills[0]
    turnover = (entry.qty * entry.price).quantize(_PAISE, rounding=ROUND_HALF_UP)
    cash = INITIAL_CASH - turnover - entry.charge
    carried = cash + entry.qty * Decimal("100")
    # Flat from the entry to the end, straddling the day the bars stop.
    assert {value for _day, value in run.equity_curve[1:]} == {carried}
    assert run.equity_curve[-1][1] == carried
    assert carried > cash * 10, "the holding must dominate cash, or this proves nothing"
    assert run.result.max_drawdown < 0.005  # no phantom collapse


async def test_the_equity_curve_marks_holdings_at_the_close_not_the_open(
    db_session: AsyncSession,
) -> None:
    """**The first fixture in this file whose marked bars have `open != close`.**

    `make_candle` defaults `open_`, `high` and `low` to `close`, and until this
    test the whole file used exactly one non-default OHL value (`low="90"`, for
    a stop fixture). So every bar on which a position was marked had
    `open == close`, and `_equity`'s choice of price field was unobservable:
    review measured that changing `_last_close` to return `bar.open` fired
    **zero** of 115 research tests. The branch's own catalogued shape 4 -- a
    fixture making the property vacuous -- recurring uncaught, on the module's
    most consequential single value.

    It is the most consequential because the equity curve is the *sole* input
    to `score_curve`, hence to CAGR, max drawdown and Sharpe -- and §5.7's
    champion rule **gates** on max drawdown <= 25%. A mark taken from the wrong
    field shifts the entire curve, so CAGR and Sharpe move and drawdown is
    measured against the wrong peaks, with nothing in the figures saying so.

    Every bar after the signal day opens at ₹90 and closes at ₹110, so the two
    readings are ₹1,95,100 apart on a 9,755-share holding: ₹11,93,569.18
    against ₹9,98,469.18. That is not a rounding difference -- it is the
    difference between a book that is up 19% and one that is down 0.2%, and
    over 10 return periods the annualised figures are a gain of ~8,550% and a
    loss of ~3.8%.
    """
    instrument = await make_instrument(db_session, symbol="MARK", isin="INEMARK0001")
    await make_candle(db_session, instrument.id, FLAT_DAYS[0], close="100")
    for day in FLAT_DAYS[1:]:
        await make_candle(
            db_session, instrument.id, day, close="110", open_="90", high="115", low="88"
        )
    await db_session.flush()

    run = await run_simulation(
        db_session,
        Entrant(hold(instrument.id)),
        start=FLAT_DAYS[0],
        end=FLAT_DAYS[-1],
        rates=RATES,
    )

    # The entry is sized on the ₹100 signal close and fills at the ₹90 open,
    # which is inside §5.5's ₹102.00 cap. Derived, not read back.
    qty = _entry_qty(INITIAL_CASH, Decimal("100"))
    price = _slipped(Decimal("90"), qty, buy=True)
    assert (qty, price) == (Decimal(9755), Decimal("90.05"))
    turnover = (qty * price).quantize(_PAISE, rounding=ROUND_HALF_UP)
    cash = INITIAL_CASH - turnover - _charges(turnover, buy=True)
    assert [(f.price, f.reason) for f in run.fills] == [(price, FillReason.ENTRY)]

    at_close = (cash + qty * Decimal("110")).quantize(_PAISE, rounding=ROUND_HALF_UP)
    at_open = (cash + qty * Decimal("90")).quantize(_PAISE, rounding=ROUND_HALF_UP)
    assert at_close - at_open == qty * Decimal("20")  # ₹1,95,100 -- not a rounding gap
    assert (at_close, at_open) == (Decimal("1193569.18"), Decimal("998469.18"))

    marked = {value for _day, value in run.equity_curve[1:]}
    assert marked == {at_close}
    assert at_open not in marked
    assert run.equity_curve[0][1] == INITIAL_CASH  # cash-only on the signal day
    # ... and the statistic the gate reads moves with it.
    assert run.result.cagr_after_costs == pytest.approx(
        float((at_close / INITIAL_CASH) ** (Decimal(TRADING_DAYS_PER_YEAR) / Decimal(10)) - 1),
        rel=1e-9,
    )
    assert run.result.cagr_after_costs > 1.0  # the open-marked curve is negative


# ------------------------------------------------ the don't-chase limit --


async def test_an_open_above_the_dont_chase_limit_is_not_taken(db_session: AsyncSession) -> None:
    """§5.5's +2% cap. The signal close is ₹100 so the limit is ₹102.00; the
    next open gaps to ₹103 and the entry is simply not taken -- no fill, no
    charge, and the equity curve never leaves cash.

    **The weight is 0.5, and that is the whole test.** At `hold`'s default
    weight of 1.0 this test passed for the wrong reason: sizing against the
    ₹100 signal close buys 9,755 shares, which at the ₹103 gapped open slip
    to ₹103.06 for a turnover of ₹10,05,350.30 plus ₹1,193.77 of charges --
    **₹10,06,544.07 against ₹10,00,000 of cash**, so §5.6's affordability
    rule declined the order whether or not the don't-chase rule existed.
    Review measured that: replacing the limit check with `if False` left all
    115 research tests passing, and with the affordability check *also*
    disabled this test fired with exactly that 9,755-share fill. That is the
    branch's own catalogued masking shape (7) recurring on the rule §5.4
    names as mandatory.

    A 0.5 weight buys 4,877 shares, ≈₹5,02,623 at the gapped open --
    comfortably inside ₹10L -- so affordability cannot mask the refusal in
    either direction, and `run.fills == ()` now means the limit held.
    """
    instrument = await make_instrument(db_session, symbol="GAP", isin="INEGAP00001")
    for day in FLAT_DAYS:
        gapped = "100" if day == FLAT_DAYS[0] else "103"
        await make_candle(db_session, instrument.id, day, close=gapped)
    await db_session.flush()

    entrant = Entrant(hold(instrument.id, weight="0.5"), rebalance=RebalanceSchedule.SEMIANNUAL)
    run = await run_simulation(
        db_session, entrant, start=FLAT_DAYS[0], end=FLAT_DAYS[-1], rates=RATES
    )

    assert run.fills == ()
    assert {value for _day, value in run.equity_curve} == {INITIAL_CASH}
    assert run.result.cagr_after_costs == 0.0
    assert run.result.cost_drag == 0.0

    # The order the limit refused was affordable, so the refusal is the only
    # thing that can have stopped it. Derived here, not read back from the
    # module: half the portfolio sized on the ₹100 close, filled at the ₹103
    # open it would have chased.
    qty = _entry_qty(INITIAL_CASH, Decimal("100"), weight=Decimal("0.5"))
    assert qty == Decimal(4877)
    chased = _slipped(Decimal("103"), qty, buy=True)
    turnover = (qty * chased).quantize(_PAISE, rounding=ROUND_HALF_UP)
    assert turnover + _charges(turnover, buy=True) < INITIAL_CASH, (
        "the entry must be affordable, or the affordability rule masks this test"
    )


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

    **The reference open is ₹50.01** -- a whole paise, but not a whole
    5-paise tick, and that is the whole design of the fixture. ₹50.01 slips
    up to ₹50.0355, which is **₹50.05** rounded up to the tick and **₹50.04**
    rounded up to the paise. So a backtester that failed to pass `tick`
    through to `slipped_price` gets a different, cheaper fill and this test
    fails.

    **The reference that would not catch it is ₹50.02**, which slips to
    ₹50.0455 and is ₹50.05 under *both* rules -- the same answer by luck,
    which is exactly the shape this plan keeps catching. Measured across the
    paise around ₹50: only ₹50.02 is non-discriminating, and ₹50.00
    (₹50.0255 -> ₹50.05 on the tick, ₹50.03 on the paise) discriminates
    perfectly well.

    That matters because an earlier version of this docstring named ₹50.02 as
    the fixture's reference while the fixture used ₹50.01, and the correction
    moved the number but carried the "same answer by luck" label onto ₹50.00
    -- a true statement about the fixture paired with a false justification,
    which is worse than either alone. The fixture was right throughout.

    (Related, and the reason this is not also a masking test: with
    `align_to_tick`'s `ROUND_CEILING` and a reference already on a tick,
    slippage is never *masked* -- it is amplified to at least a full tick, so
    0.05% of ₹50 becomes a 0.1% move. Masking needs an **off**-tick
    reference, which a real NSE close on a 5-paise-tick instrument is not;
    the bound therefore applies to *derived* reference prices, not to closes.
    Nothing here reports a cost-sensitivity figure that would depend on it.)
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
    """One entry and nothing else, measured on **two** window lengths.

    The 253-day window makes the annualisation factor `252 / 252 = 1`, so
    turnover there is a single division. That the factor is 1 is a fact about
    **252**, not about the window, so it pins the annualisation *basis* -- and
    annualising on 365 calendar days instead reports 1.4162 where the division
    gives 0.9778.

    **It does not pin the factor's presence, and that is the second half of
    this test.** Review measured that dropping `* (TRADING_DAYS_PER_YEAR /
    periods)` from `_metrics` fired **zero** of 115 research tests, because
    `252/252 = 1.0` is exactly what the un-annualised code computes: the one
    window length on which the factor is invisible was the only one tested.
    §5.4's walk-forward uses **6-month** test windows (~126 periods, factor
    2.0), so every window the spec actually specifies is one where dropping
    the factor halves the reported turnover -- and §5.7 records "~4-5% p.a.
    cost drag from turnover" as the expectation this figure is checked
    against, so a 2x understatement reads as a strategy cheaper to run than it
    is. The branch's own catalogued shape 4 (a fixture making the property
    vacuous), recurring uncaught.

    The 11-day window below has `periods == 10` and a factor of **25.2**, so
    the ratio and the reported figure are two plainly different numbers.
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
    assert len(run.equity_curve) - 1 == TRADING_DAYS_PER_YEAR  # the factor is 1 here
    assert run.result.turnover == pytest.approx(float(traded / mean_equity), rel=1e-12)
    assert run.result.turnover > 0.9  # one near-full-portfolio entry

    # The same single entry over eleven days: 10 return periods, factor 25.2.
    short = await make_instrument(db_session, symbol="TURNSH", isin="INETRNS001")
    for day in FLAT_DAYS:
        await make_candle(db_session, short.id, day, close="100")
    await db_session.flush()

    brief = await run_simulation(
        db_session,
        Entrant(hold(short.id)),
        start=FLAT_DAYS[0],
        end=FLAT_DAYS[-1],
        rates=RATES,
    )
    periods = len(brief.equity_curve) - 1
    assert periods == 10
    brief_traded = sum((f.qty * f.price for f in brief.fills), Decimal(0))
    brief_mean = sum((v for _d, v in brief.equity_curve), Decimal(0)) / len(brief.equity_curve)
    ratio = float(brief_traded / brief_mean)
    assert brief.result.turnover == pytest.approx(ratio * (TRADING_DAYS_PER_YEAR / periods), 1e-12)
    # Stated as two separate magnitudes, so the assertion above cannot be
    # satisfied by a factor of 1: the bare ratio is ~0.98 and the annualised
    # figure is ~24.64.
    assert ratio == pytest.approx(0.9776355811790566, rel=1e-9)
    assert brief.result.turnover == pytest.approx(24.636416645712224, rel=1e-9)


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
    schedule: RebalanceSchedule, day: date, next_bucket: date, same_bucket: date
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


@pytest.mark.parametrize("schedule", ["daily", "weekly", "annual", ""])
def test_a_schedule_that_is_not_a_rebalance_schedule_member_is_refused(schedule: str) -> None:
    """A raw string is `==` a `StrEnum` member and `is` none of them.

    `_rebalance_bucket` compares by identity, so `"daily"` matched no branch
    and used to fall through to the semiannual return -- the **least
    frequent** cadence, and so the flattering direction: a weekly entrant
    silently rebalanced twice a year, reporting a CAGR, turnover and cost drag
    for a strategy nobody wrote. `_refuse_reweight`, the module's loud refusal
    for the *other* unimplementable instruction, would never fire either,
    because the entrant simply would not be asked.

    `"daily"` and `"weekly"` are the two that were most dangerous (they name
    real members, so a config file or registry row reads as correct);
    `"annual"` and `""` are values no member has. All four must raise, not
    just the ones that look wrong.
    """
    with pytest.raises(ValueError, match="unknown rebalance schedule"):
        _rebalance_bucket(date(2026, 1, 5), schedule)  # type: ignore[arg-type]


# ------------------------------- score_curve: one scorer, not two --


async def test_score_curve_agrees_with_the_simulation_on_the_same_curve(
    db_session: AsyncSession,
) -> None:
    """**The guarantee F7/Ruling 13 is actually asking for.**

    Task 7 scores §5.7's `nifty50_bh` benchmark from an index series, and the
    entrants from their portfolios. If those went through two different
    implementations of CAGR, the leaderboard would be ranking numbers that
    are not comparable -- and nothing would say so. So the same curve is fed
    to both paths here and the three shared metrics must agree exactly.

    They agree by construction rather than by coincidence: `_metrics` calls
    `score_curve`. This test is what would catch a refactor that gave it its
    own copy again.
    """
    instrument = await make_instrument(db_session, symbol="AGREE", isin="INEAGRE0001")
    for offset, day in enumerate(YEAR_DAYS):
        await make_candle(db_session, instrument.id, day, close=str(100 + offset))
    await db_session.flush()

    run = await run_simulation(
        db_session,
        Entrant(hold(instrument.id)),
        start=YEAR_DAYS[0],
        end=YEAR_DAYS[-1],
        rates=RATES,
    )
    scored = score_curve(run.equity_curve)

    assert scored.cagr_after_costs == run.result.cagr_after_costs
    assert scored.max_drawdown == run.result.max_drawdown
    assert scored.sharpe == run.result.sharpe
    # ... and the simulation's own figure is not trivially zero, or agreeing
    # with it would prove nothing.
    assert run.result.cagr_after_costs == pytest.approx(2.44674909, rel=1e-12)


def test_score_curve_reports_structural_zeros_for_a_traded_nothing() -> None:
    """A buy-and-hold index reference executes no trades, so six of the nine
    fields are **correct at zero**, not unmeasured.

    The curve doubles over exactly 253 points, so the annualisation exponent
    is 1 and CAGR is total return -- the same literal arithmetic the
    portfolio tests use, which is the point of there being one scorer.
    """
    curve = [(day, Decimal(100 + offset)) for offset, day in enumerate(YEAR_DAYS)]
    assert curve[0][1] == Decimal(100) and curve[-1][1] == Decimal(352)

    scored = score_curve(curve)

    assert scored.cagr_after_costs == pytest.approx(2.52, rel=1e-12)  # 352/100 - 1
    assert scored.max_drawdown == 0.0  # monotonically rising
    assert scored.sharpe > 0.0
    # The six that can never be non-zero from this function.
    assert (scored.hit_rate, scored.avg_win, scored.avg_loss) == (0.0, 0.0, 0.0)
    assert (scored.turnover, scored.cost_drag, scored.trades) == (0.0, 0.0, 0)


def test_score_curve_scores_a_falling_benchmark_as_a_loss_with_a_drawdown() -> None:
    """The zeros above must not be a function that zeroes everything: a
    falling series has to report a negative CAGR and a real drawdown."""
    curve = [(day, Decimal(352 - offset)) for offset, day in enumerate(YEAR_DAYS)]

    scored = score_curve(curve)

    assert scored.cagr_after_costs == pytest.approx(100 / 352 - 1, rel=1e-12)
    assert scored.cagr_after_costs < 0.0
    assert scored.max_drawdown == pytest.approx(1 - 100 / 352, rel=1e-12)
    assert scored.cost_drag == 0.0  # still no trades, so still no drag


def test_max_drawdown_counts_the_first_point_as_a_peak() -> None:
    """A decline that begins on day one must be measured in full.

    **This pins a real bug, not a rounding choice.** `_statistics` takes
    CAGR and Sharpe from the return series, which rebases its cumulative
    curve at the *second* point -- so if the drawdown were read from there
    too, the first point could never be the peak and any fall starting on day
    one would be missed. Measured on this fixture before the fix: **71.51%**
    (`1 - 100/351`) against a true **71.59%** (`1 - 100/352`).

    §5.7's champion rule makes this a gate, not a display value --
    "champion = highest ... CAGR after costs among entrants with max
    drawdown <= 25%" -- so an understatement admits entrants that should be
    excluded, and it is largest for exactly the entrants that start by
    losing. The literals below are the two readings, so the test names the
    wrong answer as well as the right one.
    """
    falling = [(day, Decimal(352 - offset)) for offset, day in enumerate(YEAR_DAYS)]

    drawdown = score_curve(falling).max_drawdown

    assert drawdown == pytest.approx(1 - 100 / 352, rel=1e-12)  # peak = point 0
    assert drawdown != pytest.approx(1 - 100 / 351, rel=1e-12)  # peak = point 1
    assert drawdown > 0.7159

    # The same understatement in its nastier form: a curve that falls once,
    # on the first period, and is flat after. Read from the return series
    # that reports a max drawdown of exactly zero.
    one_step = [(YEAR_DAYS[0], Decimal(1000))] + [(day, Decimal(900)) for day in YEAR_DAYS[1:]]
    assert score_curve(one_step).max_drawdown == pytest.approx(0.1, rel=1e-12)


def test_max_drawdown_measures_from_a_running_peak_not_from_the_start() -> None:
    """The peak is a **running maximum**, so a mid-series high counts.

    `test_max_drawdown_counts_the_first_point_as_a_peak` pins that point zero
    is *eligible* to be the peak. It does not pin that any later point is --
    and nothing else did either: pinning the peak at point zero
    (`min(values) / values[0] - 1`) left **all 106 research tests passing**.
    Neither the code before the drawdown fix nor the code after it gets this
    wrong, so there was never a failure to regress against; the running
    maximum was simply never the thing under test.

    The shape that carries the information is a **peak in the middle**.
    ₹150 -> ₹200 -> ₹120 is a true 0.4 measured from the ₹200 high, and 0.2
    measured from the ₹150 start -- so the two readings differ and the
    assertion can tell them apart. §5.7 makes that a gate: an entrant that
    ran up and then gave it back would look like it had drawn down from its
    *opening* value rather than from its high, and clear the 25% constraint
    on a decline that breached it.

    A fall-then-recover curve cannot do this job, which is worth recording
    because it looks like it should: ₹200 -> ₹100 -> ₹150 -> ₹200 -> ₹250 is
    0.5 under both readings, because its trough follows its peak either way.
    It discriminates the *other* drawdown bug (the returns-rebased one scores
    it 0.0) and not this one.
    """
    days = YEAR_DAYS[:3]
    three_points = list(zip(days, [Decimal(150), Decimal(200), Decimal(120)], strict=True))

    assert score_curve(three_points).max_drawdown == pytest.approx(0.4, rel=1e-12)
    # 0.2 is what pinning the peak at the first point reports. Named so the
    # assertion says which wrong answer it is excluding.
    assert score_curve(three_points).max_drawdown != pytest.approx(0.2, rel=1e-12)

    # The same shape at full length -- the "doubled, then gave it back"
    # entrant §5.7's constraint exists to catch -- so the property is pinned
    # on a curve the Arena could actually produce and not only on a stub.
    rise = [Decimal(150) + Decimal(50) * Decimal(offset) / Decimal(126) for offset in range(127)]
    fall = [
        Decimal(200) - Decimal(80) * Decimal(offset + 1) / Decimal(126) for offset in range(126)
    ]
    full = list(zip(YEAR_DAYS, rise + fall, strict=True))
    assert full[0][1] == Decimal(150)
    assert max(value for _day, value in full) == Decimal(200)
    assert min(value for _day, value in full) == Decimal(120)

    assert score_curve(full).max_drawdown == pytest.approx(0.4, rel=1e-9)
    assert score_curve(full).max_drawdown != pytest.approx(0.2, rel=1e-9)

    # --- a third wrong implementation, and the one curve that sees it ------
    #
    # `(max - min) / max` over the whole curve, order ignored, is the classic
    # naive max-drawdown. It is wrong whenever the trough comes *before* the
    # peak, because then the two are not a drawdown at all -- and it agrees
    # with the running-peak answer on all four curves the drawdown tests
    # otherwise use, so none of them sees it.
    #
    # Measured, and stated precisely because the first draft of this comment
    # overclaimed: the suite does catch that sabotage, but **incidentally**,
    # via two monotonically-rising fixtures whose drawdown must be 0 and which
    # it scores 0.716. This assertion is what catches it *here*, in the tests
    # that are about drawdown, on a curve where it is subtly wrong (0.6 for a
    # true 0.5) rather than grossly so.
    #
    # It cannot stand in for the mid-series peak above: pinning the peak at
    # point zero scores this curve 0.5 -- the right answer for the wrong
    # reason -- which is why the two halves of this test need different
    # curves.
    recovered = list(
        zip(
            YEAR_DAYS[:5],
            [Decimal(200), Decimal(100), Decimal(150), Decimal(200), Decimal(250)],
            strict=True,
        )
    )
    drawdown = score_curve(recovered).max_drawdown
    assert drawdown == pytest.approx(0.5, rel=1e-12)  # ₹200 peak to ₹100 trough
    assert drawdown != pytest.approx(0.6, rel=1e-12)  # 1 - 100/250, order ignored


def test_score_curve_refuses_a_curve_too_short_to_have_a_return() -> None:
    with pytest.raises(ValueError, match="at least two trading days"):
        score_curve([(YEAR_DAYS[0], Decimal(100))])


@pytest.mark.parametrize(
    ("values", "offender", "on"),
    [
        (["1000", "0", "500"], "0", YEAR_DAYS[1]),
        (["1000", "-500"], "-500", YEAR_DAYS[1]),
        (["0", "1000"], "0", YEAR_DAYS[0]),
    ],
    ids=["a zero mid-curve", "a negative value", "a zero at the start"],
)
def test_score_curve_refuses_a_non_positive_value(
    values: list[str], offender: str, on: date
) -> None:
    """The guard §5.7's benchmark path needs, on the function M3c is told to
    call with an arbitrary `market_series` curve.

    This is not reachable from `run_simulation` -- initial cash is positive
    and §5.6's affordability check forbids an overdraw -- but `score_curve` is
    the public entry point the deferred note instructs M3c to hand an index
    level series, i.e. rows parsed from an `ind_close_all_*.csv`. Unguarded,
    the two shapes fail differently and the **quiet** one is worse:

    - a `0` anywhere in the curve raised a bare `ZeroDivisionError: float
      division by zero` out of `_statistics`' return series, naming neither
      the series nor the date;
    - a **negative** value raised nothing at all and returned
      `max_drawdown=1.5` for `1000 -> -500` -- outside the 0-1 range §5.7's
      champion gate reads as a percentage, so a malformed CSV would silently
      exclude an entrant rather than fail.

    The message names the offending value *and* its date, because the caller
    is holding a whole parsed file and the date is what identifies the row.
    """
    curve = list(zip(YEAR_DAYS, [Decimal(v) for v in values], strict=False))
    with pytest.raises(ValueError, match="needs every value positive") as raised:
        score_curve(curve)
    assert offender in str(raised.value)
    assert str(on) in str(raised.value)
