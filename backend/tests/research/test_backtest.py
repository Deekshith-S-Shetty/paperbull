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
    Decline,
    DeclineReason,
    Fill,
    FillReason,
    rebalance_bucket,
    run_backtest,
    run_simulation,
    score_curve,
)
from paperbull.research.pit import PointInTimeData
from paperbull.research.strategy import Horizon, RebalanceSchedule, TargetPosition
from paperbull.trading.charges import ChargeRates
from paperbull.trading.enums import OrderSide, TriggerReason
from paperbull.trading.models import ExitPlan
from tests.research.test_chains import make_succession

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
_QTY_SCALE = Decimal("0.00000001")  # holdings.qty, NUMERIC(18,8)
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
        self.books: list[frozenset[int] | None] = []

    async def select(self, as_of: date, data: PointInTimeData) -> list[TargetPosition]:
        assert data.as_of == as_of, "the harness must build both from one value"
        index = len(self.calls)
        self.calls.append(as_of)
        self.books.append(data.held)  # the spy: what the harness said the book holds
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


def _target_qty(equity: Decimal, reference: Decimal, weight: Decimal = Decimal(1)) -> Decimal:
    """Whole shares a selected name should hold, recomputed here from the two
    spec numbers.

    The denominator is §5.5's don't-chase limit -- the worst price the order
    can fill at -- grown by §4.1's `CASH_BUFFER`, because the fill then pays
    slippage and charges on top of that worst price. Both constants are
    restated as literals rather than imported, so this stays an independent
    derivation.

    **One function for an entry and for a re-weight, which is the production
    rule rather than this helper's convenience** (`backtest.py`'s
    `_target_qty` docstring says why a different denominator for the sell
    side was rejected). It means `held == target` exactly when nothing has
    drifted, so a rebalance that changes nothing trades nothing.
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
    qty = _target_qty(INITIAL_CASH, Decimal("100"))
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
    of ₹101, and **the July rebalance trims it** -- the price outran the
    portfolio, because the ₹12,989.09 of idle cash did not rise with it, so
    weight 1 of ₹22,27,374.09 at a close of ₹227 is 9,571 shares against the
    9,755 held. That trim is Ruling 1 after M3c reversed it; this test
    carried the no-resize figure (`2.44674909`) until then, and the diff
    between the two is the record of the reversal.

        entry : 9755 @ ₹101.06 slipped, ₹1,170.61 charge, cash ₹12,989.09
        trim  : 184 @ ₹227.88 slipped (open ₹228), ₹58.84 charge
        net   : cash ₹54,860.17 + 9571 x 352 = ₹34,23,852.17  ->  2.42385217
        gross : ₹34,25,689.00                                 ->  2.425689
        drag  : 2.425689 - 2.42385217                         =  0.00183683
    """
    instrument = await make_instrument(db_session, symbol="RISE", isin="INERISE0001")
    for offset, day in enumerate(YEAR_DAYS):
        await make_candle(db_session, instrument.id, day, close=str(100 + offset))
    await db_session.flush()

    entrant = Entrant(hold(instrument.id))
    run = await run_simulation(
        db_session, entrant, start=YEAR_DAYS[0], end=YEAR_DAYS[-1], rates=RATES
    )

    qty = _target_qty(INITIAL_CASH, Decimal("100"))
    price = _slipped(Decimal("101"), qty, buy=True)  # fills at day two's open
    assert (qty, price) == (Decimal(9755), Decimal("101.06"))
    turnover = (qty * price).quantize(_PAISE, rounding=ROUND_HALF_UP)
    cost = _charges(turnover, buy=True)
    assert (turnover, cost) == (Decimal("985840.30"), Decimal("1170.61"))
    cash = INITIAL_CASH - turnover - cost
    assert cash == Decimal("12989.09")

    # The July rebalance, derived the same way: equity is the curve's own
    # value on the signal day, and the target is sized against that day's
    # close exactly as the entry was sized against January's.
    july = date(2026, 7, 1)
    equity_at_july = dict(run.equity_curve)[july]
    assert equity_at_july == (cash + qty * Decimal("227")).quantize(_PAISE, rounding=ROUND_HALF_UP)
    kept = _target_qty(equity_at_july, Decimal("227"))
    trimmed = qty - kept
    assert (kept, trimmed) == (Decimal(9571), Decimal(184))
    trim_price = _slipped(Decimal("228"), trimmed, buy=False)  # next day's open
    trim_turnover = (trimmed * trim_price).quantize(_PAISE, rounding=ROUND_HALF_UP)
    trim_cost = _charges(trim_turnover, buy=False)
    assert (trim_price, trim_turnover, trim_cost) == (
        Decimal("227.88"),
        Decimal("41929.92"),
        Decimal("58.84"),
    )
    cash_after_trim = cash + trim_turnover - trim_cost
    assert cash_after_trim == Decimal("54860.17")

    net_end = cash_after_trim + kept * Decimal("352")
    gross_end = (
        INITIAL_CASH - qty * Decimal("101") + trimmed * Decimal("228") + kept * Decimal("352")
    )
    assert (net_end, gross_end) == (Decimal("3423852.17"), Decimal("3425689"))

    # Hard literals, because the exponent is 1: CAGR *is* total return here.
    assert run.result.cagr_after_costs == pytest.approx(2.42385217, rel=1e-12)
    assert run.result.cost_drag == pytest.approx(0.00183683, rel=1e-9)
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
    # and only decline in the window -- the trim happens on a day the rising
    # price lifts the curve past its previous peak anyway -- so max drawdown
    # here is exactly the friction on the *entry*:
    #
    #     peak - trough   = 1000000.00 - 998244.09        = 1755.91
    #     entry friction  = 9755 x (101.06 - 101) + 1170.61 = 1755.91
    #
    # **`cost_drag` and `max_drawdown` used to be the identical figure here,
    # and the gap between them is now the trim's friction** -- which is the
    # cleanest statement in this file of what Ruling 1's reversal costs:
    #
    #     gross - net     = 3425689.00 - 3423852.17       = 1836.83
    #     trim friction   = 184 x (228 - 227.88) + 58.84  =   80.92
    #     1755.91 + 80.92                                 = 1836.83
    #
    # So the two fields are still pinned against each other and against the
    # fills, rather than only against literals. Before `_statistics` read
    # drawdown from the level curve, the drawdown here reported 0.0 -- the
    # returns accessor rebases at the second point, so a fall on the first
    # period was invisible.
    entry_friction = qty * (price - Decimal("101")) + cost
    trim_friction = trimmed * (Decimal("228") - trim_price) + trim_cost
    assert (entry_friction, trim_friction) == (Decimal("1755.91"), Decimal("80.92"))
    assert run.result.max_drawdown == pytest.approx(0.00175591, rel=1e-9)
    assert run.result.max_drawdown == pytest.approx(float(entry_friction / INITIAL_CASH), rel=1e-9)
    assert run.result.cost_drag == pytest.approx(
        float((entry_friction + trim_friction) / INITIAL_CASH), rel=1e-9
    )
    assert run.result.cost_drag > run.result.max_drawdown  # the trim is in the drag
    assert run.equity_curve[1][1] == Decimal("998244.09")
    assert run.result.trades == 0  # the position is still open at `end`
    # Two fills, not one: the entry, and the trim a trade count never sees.
    assert [(f.reason, f.side, f.qty) for f in run.fills] == [
        (FillReason.ENTRY, OrderSide.BUY, qty),
        (FillReason.RESIZE, OrderSide.SELL, trimmed),
    ]
    # Two halves of 2026 are in the window, so a semiannual entrant selects
    # twice -- and the second selection re-picks what is already held, which
    # is a re-weight and not a round trip.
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


# ------------------------------------ M3e R-B: the book handed to `select` --


async def test_select_sees_the_book_after_the_day_s_fills_not_what_it_asked_for(
    db_session: AsyncSession,
) -> None:
    """**`data.held` is what filled**, read after the day's fills and before
    the day's rebalance -- the spy test (M3e Task 1).

    A daily entrant over a flat ₹100 series:

    - day 0 asks for A and B at 0.25 each; the book is empty;
    - day 1: A fills, B gaps to ₹103 over the ₹102.00 limit and is declined
      `DONT_CHASE`. It asks for B only;
    - day 2: A is sold (removal) and B is bought. It asks for nothing;
    - day 3: B is sold.

    So the books `select` sees are `{}`, `{A}`, `{B}`, `{}`, ... Two wrong
    hand-offs each give a different list: the ids `select` *returned* give
    `{A, B}` on day 1 (M3c Ruling 57's leak, one layer down), and the book
    *before* the day's fills gives `{}`, `{}`, `{A}`, `{B}`.
    """
    a = await make_instrument(db_session, symbol="SPYA", isin="INESPYA0001")
    b = await make_instrument(db_session, symbol="SPYB", isin="INESPYB0001")
    for day in FLAT_DAYS:
        await make_candle(db_session, a.id, day, close="100")
        gapped = day == FLAT_DAYS[1]
        await make_candle(
            db_session,
            b.id,
            day,
            close="100",
            open_="103" if gapped else None,
            high="103" if gapped else None,
        )
    await db_session.flush()

    def picks(index: int, _day: date) -> list[TargetPosition]:
        if index == 0:
            return [
                TargetPosition(instrument_id=a.id, weight=Decimal("0.25")),
                TargetPosition(instrument_id=b.id, weight=Decimal("0.25")),
            ]
        if index == 1:
            return [TargetPosition(instrument_id=b.id, weight=Decimal("0.25"))]
        return []

    entrant = Entrant(picks, rebalance=RebalanceSchedule.DAILY)
    run = await run_simulation(
        db_session, entrant, start=FLAT_DAYS[0], end=FLAT_DAYS[-1], rates=RATES
    )

    # The fixture does what the docstring says, before the spy is read.
    assert [(d.trade_date, d.instrument_id, d.reason) for d in run.declines] == [
        (FLAT_DAYS[1], b.id, DeclineReason.DONT_CHASE)
    ]
    assert [(f.trade_date, f.instrument_id, f.side, f.reason) for f in run.fills] == [
        (FLAT_DAYS[1], a.id, OrderSide.BUY, FillReason.ENTRY),
        (FLAT_DAYS[2], a.id, OrderSide.SELL, FillReason.REMOVAL),
        (FLAT_DAYS[2], b.id, OrderSide.BUY, FillReason.ENTRY),
        (FLAT_DAYS[3], b.id, OrderSide.SELL, FillReason.REMOVAL),
    ]
    assert entrant.calls == FLAT_DAYS
    assert entrant.books == [
        frozenset(),
        frozenset({a.id}),
        frozenset({b.id}),
        *[frozenset()] * (len(FLAT_DAYS) - 3),
    ]


# ------------------------------- Ruling 1, reversed: a rebalance re-weights --


@pytest.mark.parametrize("direction", ["rising", "falling"])
async def test_a_rebalance_resizes_a_position_it_reselects(
    db_session: AsyncSession, direction: str
) -> None:
    """**M3a's `test_a_rebalance_does_not_resize_a_position_it_reselects`,
    inverted in place.** Ruling 14 said a reversal of R1 should show up as a
    changed test rather than a changed number, so this is the same fixture
    asserting the opposite outcome; the measurement that justified the
    reversal is `docs/superpowers/notes/2026-11-19-r1-measurement.md`.

    The fixture is M3a's, unchanged, and its reasons still hold. **Weight
    0.25, so three quarters of the book is cash throughout** -- at weight 1
    the resize buy would be declined for cash and at 0.5 the rising
    direction's naive re-entry would be too, which is how M3a's predecessor
    assertion passed for the wrong reason. Both directions run, because they
    resize opposite ways:

    - **rising** (₹100 -> ₹352): the price outruns the portfolio, because the
      ₹7,53,323.15 of idle cash does not rise with it, so 25% of
      ₹13,06,749.15 at a close of ₹227 is 1,403 shares against 2,438 held --
      a **trim of 1,035**.
    - **falling** (₹352 -> ₹100): 25% of ₹9,12,394.88 at ₹225 is 988 shares
      against 692 held -- a **top-up of 296**, and the brief's warning about
      M3a's vacuous F1 is answered by asserting the affordability outright
      (₹66,418.30 needed against ₹7,53,323.15 of cash) rather than assuming
      it.

    Both directions also assert that **turnover and `cost_drag` carry the
    resize**, which is the pair of figures §5.4 decides on and the pair R1
    understated. `cost_drag` is checked against the resize fill's *own*
    slippage and charge, so a resize routed around the cost model -- the one
    sabotage a turnover-only assertion cannot see -- fails here.
    """
    instrument = await make_instrument(db_session, symbol="DRIFT", isin="INEDRFT0001")
    closes = [
        Decimal(100 + offset) if direction == "rising" else Decimal(352 - offset)
        for offset in range(len(YEAR_DAYS))
    ]
    for day, close in zip(YEAR_DAYS, closes, strict=True):
        await make_candle(db_session, instrument.id, day, close=str(close))
    await db_session.flush()

    weight = Decimal("0.25")
    entrant = Entrant(hold(instrument.id, "0.25"))
    run = await run_simulation(
        db_session, entrant, start=YEAR_DAYS[0], end=YEAR_DAYS[-1], rates=RATES
    )

    # Both rebalances happened, and the second re-selected what was held.
    assert entrant.calls == [date(2026, 1, 5), date(2026, 7, 1)]

    # --- the entry, derived exactly as every other fixture in this file ----
    entry_qty = _target_qty(INITIAL_CASH, closes[0], weight)
    entry_price = _slipped(closes[1], entry_qty, buy=True)
    entry_turnover = (entry_qty * entry_price).quantize(_PAISE, rounding=ROUND_HALF_UP)
    entry_charge = _charges(entry_turnover, buy=True)
    cash_after_entry = INITIAL_CASH - entry_turnover - entry_charge
    expected_entry = {
        "rising": (Decimal(2438), Decimal("101.06"), Decimal("753323.15")),
        "falling": (Decimal(692), Decimal("351.18"), Decimal("756694.88")),
    }[direction]
    assert (entry_qty, entry_price, cash_after_entry) == expected_entry

    # --- the July re-weight ------------------------------------------------
    july = date(2026, 7, 1)
    july_index = YEAR_DAYS.index(july)
    assert july_index == 127
    close_at_july = closes[july_index]
    equity_at_july = dict(run.equity_curve)[july]
    assert equity_at_july == (cash_after_entry + entry_qty * close_at_july).quantize(
        _PAISE, rounding=ROUND_HALF_UP
    )
    target = _target_qty(equity_at_july, close_at_july, weight)
    assert target != entry_qty, "the fixture must make the resize observable"
    resize_qty = abs(target - entry_qty)
    buying = target > entry_qty
    assert buying == (direction == "falling")
    resize_open = closes[july_index + 1]
    resize_price = _slipped(resize_open, resize_qty, buy=buying)
    resize_turnover = (resize_qty * resize_price).quantize(_PAISE, rounding=ROUND_HALF_UP)
    resize_charge = _charges(resize_turnover, buy=buying)
    expected_resize = {
        "rising": (Decimal(1403), Decimal(1035), Decimal("227.88"), Decimal("260.03")),
        "falling": (Decimal(988), Decimal(296), Decimal("224.12"), Decimal("78.78")),
    }[direction]
    assert (target, resize_qty, resize_price, resize_charge) == expected_resize

    # The two fills, and only two: the entry, and the re-weight.
    assert run.fills == (
        Fill(
            trade_date=YEAR_DAYS[1],
            instrument_id=instrument.id,
            side=OrderSide.BUY,
            qty=entry_qty,
            price=entry_price,
            charge=entry_charge,
            reason=FillReason.ENTRY,
        ),
        Fill(
            trade_date=YEAR_DAYS[july_index + 1],
            instrument_id=instrument.id,
            side=OrderSide.BUY if buying else OrderSide.SELL,
            qty=resize_qty,
            price=resize_price,
            charge=resize_charge,
            reason=FillReason.RESIZE,
        ),
    )
    # A re-weight is not a round trip: the position is still open at `end`.
    assert run.result.trades == 0

    # **Affordability, asserted rather than assumed.** M3a's F1 was vacuous
    # at weight 0.5 because §5.6 declined the top-up and the test passed
    # anyway; at 0.25 the cash is three quarters of the book.
    if buying:
        assert resize_turnover + resize_charge == Decimal("66418.30")
        assert resize_turnover + resize_charge < cash_after_entry
    # ... and the buy is inside §5.5's don't-chase limit, the other way a
    # top-up can be silently declined.
    assert resize_open <= (close_at_july * (Decimal(1) + DONT_CHASE_HEADROOM)).quantize(
        _PAISE, rounding=ROUND_FLOOR
    )

    # --- the quantity actually held afterwards -----------------------------
    cash_after_resize = (
        cash_after_entry - resize_turnover - resize_charge
        if buying
        else cash_after_entry + resize_turnover - resize_charge
    )
    assert run.equity_curve[-1][1] == cash_after_resize + target * closes[-1]
    # Whole shares, exactly representable at `holdings.qty`'s NUMERIC(18,8):
    # `_target_qty` floors, so a re-weight can never ask for a fraction of a
    # share and the column's eight decimal places are never exercised by one.
    for fill in run.fills:
        assert fill.qty == fill.qty.to_integral_value()
        assert fill.qty == fill.qty.quantize(_QTY_SCALE)
    assert entry_qty + (resize_qty if buying else -resize_qty) == target

    # --- turnover and cost drag both carry the re-weight -------------------
    # The expected curve is built here rather than read back: cash is flat
    # between fills and the holding changes only on the resize day, so every
    # point is one multiplication.
    expected_curve = [INITIAL_CASH] + [
        (cash_after_entry + entry_qty * closes[i])
        if i <= july_index
        else (cash_after_resize + target * closes[i])
        for i in range(1, len(YEAR_DAYS))
    ]
    assert [value for _day, value in run.equity_curve] == expected_curve
    mean_equity = sum(expected_curve, Decimal(0)) / len(expected_curve)
    assert len(run.equity_curve) - 1 == TRADING_DAYS_PER_YEAR  # annualisation factor 1
    traded = entry_qty * entry_price + resize_qty * resize_price
    entry_only = entry_qty * entry_price
    assert run.result.turnover == pytest.approx(float(traded / mean_equity), rel=1e-12)
    # **The no-resize counterfactual, stated as a separate magnitude.** R1
    # traded the entry and nothing else, so its numerator was `entry_only`;
    # the two figures are plainly different numbers, which is what stops the
    # assertion above from being satisfied by a run that skipped the resize.
    expected_turnover = {"rising": 0.3789919960071435, "falling": 0.34222239626653955}[direction]
    expected_entry_only = {"rising": 0.19363315894851157, "falling": 0.2688348956828367}[direction]
    assert run.result.turnover == pytest.approx(expected_turnover, rel=1e-9)
    assert float(entry_only / mean_equity) == pytest.approx(expected_entry_only, rel=1e-9)
    assert float(entry_only / mean_equity) < run.result.turnover

    # `cost_drag` is (CAGR before costs) - (CAGR after), and with 253 closes
    # the exponent is 1, so it is exactly the friction over initial cash.
    entry_friction = entry_qty * (entry_price - closes[1]) + entry_charge
    resize_friction = resize_qty * abs(resize_price - resize_open) + resize_charge
    expected_friction = {
        "rising": (Decimal("438.85"), Decimal("384.23")),
        "falling": (Decimal("413.12"), Decimal("114.30")),
    }[direction]
    assert (entry_friction, resize_friction) == expected_friction
    assert run.result.cost_drag == pytest.approx(
        float((entry_friction + resize_friction) / INITIAL_CASH), rel=1e-9
    )
    # The half R1 was missing, as its own assertion: the drag is strictly
    # more than the entry's friction alone.
    assert run.result.cost_drag > float(entry_friction / INITIAL_CASH)
    assert run.result.cagr_after_costs == pytest.approx(
        float(run.equity_curve[-1][1] / INITIAL_CASH - 1), rel=1e-12
    )


async def test_reselecting_a_held_position_at_a_different_weight_is_resized_not_refused(
    db_session: AsyncSession,
) -> None:
    """M3a's `test_reselecting_a_held_position_at_a_different_weight_is_
    refused`, inverted: `_refuse_reweight` is gone and the weight is carried
    out instead of raised on.

    This is the path `clenow_momentum` (ATR risk-parity sizing) and
    `mom_regime` ("scaled to cash in Risk-off mood") take: both recompute a
    weight per rebalance for names they keep holding, and for `mom_regime` a
    weight change on a held name *is* the strategy. Under R1 this fixture
    raised `ValueError`; Task 6 could not have been built while it did.

    A flat ₹100 series isolates the weight: equity barely moves, so the whole
    change in the target quantity comes from 0.5 -> 0.25 and not from drift.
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
    run = await run_simulation(
        db_session, entrant, start=YEAR_DAYS[0], end=YEAR_DAYS[-1], rates=RATES
    )

    entry_qty = _target_qty(INITIAL_CASH, Decimal("100"), Decimal("0.5"))
    entry_price = _slipped(Decimal("100"), entry_qty, buy=True)
    entry_turnover = (entry_qty * entry_price).quantize(_PAISE, rounding=ROUND_HALF_UP)
    cash = INITIAL_CASH - entry_turnover - _charges(entry_turnover, buy=True)
    assert (entry_qty, entry_price, cash) == (
        Decimal(4877),
        Decimal("100.06"),
        Decimal("511427.94"),
    )

    equity_at_july = dict(run.equity_curve)[date(2026, 7, 1)]
    assert equity_at_july == Decimal("999127.94")
    target = _target_qty(equity_at_july, Decimal("100"), Decimal("0.25"))
    trimmed = entry_qty - target
    assert (target, trimmed) == (Decimal(2436), Decimal(2441))
    trim_price = _slipped(Decimal("100"), trimmed, buy=False)
    trim_turnover = (trimmed * trim_price).quantize(_PAISE, rounding=ROUND_HALF_UP)
    assert (trim_price, trim_turnover) == (Decimal("99.94"), Decimal("243953.54"))

    assert [(f.reason, f.side, f.qty, f.price) for f in run.fills] == [
        (FillReason.ENTRY, OrderSide.BUY, entry_qty, entry_price),
        (FillReason.RESIZE, OrderSide.SELL, trimmed, trim_price),
    ]
    assert run.fills[1].charge == _charges(trim_turnover, buy=False)
    # Halved weight, roughly halved holding -- and the "roughly" is the
    # friction of two fills, not a rounding artefact: 2436 against 4877/2.
    assert target * 2 < entry_qty


async def test_a_constant_weight_reselection_still_re_weights_to_the_drifted_target(
    db_session: AsyncSession,
) -> None:
    """M3a's `test_reselecting_a_held_position_at_the_same_weight_is_not_
    refused`, inverted -- and this is the test that carries the *second-order*
    point of the R1 measurement.

    The five fixed-count index replicas (`nifty200_mom30`, `midcap150_mom50`,
    `quality50`, `lowvol50`, `dual_momentum`) re-select at a **constant**
    weight, which is why M3a expected them to "pass through unchanged". They
    do not: a constant weight is not a constant quantity. On a flat ₹100
    series the only thing that moves is equity -- down by the entry's own
    ₹1,572.06 of friction -- and that alone moves the 50% target from 4,877
    shares to 4,873, so the July rebalance sells **4**.

    **That tiny trade is the cheapest available demonstration of why R1's
    understatement is not confined to weight-changing entrants, and of the
    cost shape it exposes**: ₹399.76 of turnover pays ₹15.75 of charges --
    3.9% -- because §4.4's depository charge is a flat ₹15.34 per sell
    regardless of size. A no-trade band would suppress trades like this one,
    and it was rejected: the engine has no minimum order value
    (`trading/validation.py`), so a band would be an unstated parameter whose
    only effect on the figures is to understate turnover -- the exact
    direction of error R1 was reversed to stop.
    """
    instrument = await make_instrument(db_session, symbol="SAMEW", isin="INESAMW0001")
    for day in YEAR_DAYS:
        await make_candle(db_session, instrument.id, day, close="100")
    await db_session.flush()

    entrant = Entrant(hold(instrument.id, "0.5"))
    run = await run_simulation(
        db_session, entrant, start=YEAR_DAYS[0], end=YEAR_DAYS[-1], rates=RATES
    )
    assert len(entrant.calls) == 2

    entry_qty = _target_qty(INITIAL_CASH, Decimal("100"), Decimal("0.5"))
    entry_price = _slipped(Decimal("100"), entry_qty, buy=True)
    entry_turnover = (entry_qty * entry_price).quantize(_PAISE, rounding=ROUND_HALF_UP)
    entry_charge = _charges(entry_turnover, buy=True)
    friction = entry_qty * (entry_price - Decimal("100")) + entry_charge
    assert friction == Decimal("872.06")

    equity_at_july = dict(run.equity_curve)[date(2026, 7, 1)]
    assert equity_at_july == INITIAL_CASH - friction
    target = _target_qty(equity_at_july, Decimal("100"), Decimal("0.5"))
    assert (entry_qty, target) == (Decimal(4877), Decimal(4873))

    trim_price = _slipped(Decimal("100"), Decimal(4), buy=False)
    trim_turnover = (Decimal(4) * trim_price).quantize(_PAISE, rounding=ROUND_HALF_UP)
    trim_charge = _charges(trim_turnover, buy=False)
    assert (trim_turnover, trim_charge) == (Decimal("399.76"), Decimal("15.75"))
    assert trim_charge > trim_turnover * Decimal("0.03")  # the flat ₹15.34 dominates

    assert [(f.reason, f.side, f.qty, f.charge) for f in run.fills] == [
        (FillReason.ENTRY, OrderSide.BUY, entry_qty, entry_charge),
        (FillReason.RESIZE, OrderSide.SELL, Decimal(4), trim_charge),
    ]
    assert run.result.trades == 0  # a *partial* resize closes no round trip


@pytest.mark.parametrize("direction", ["rising", "falling"])
async def test_a_resized_position_reports_its_round_trip_on_an_average_basis(
    db_session: AsyncSession, direction: str
) -> None:
    """A position that is re-weighted and then removed: one trade, priced off
    an **average** cost basis rather than a FIFO lot queue (`_Position`).

    A **quarterly** entrant over the same 253 days gives four rebalances
    (05 Jan, 01 Apr, 01 Jul, 01 Oct), so `DRIFT` can be entered, re-weighted
    and *removed* inside one window -- which `trades`, `hit_rate` and the two
    averages cannot be witnessed without, since a re-weight on its own never
    closes anything. `OTHER` takes its place from the July rebalance on, so
    the removal is a real selection change and not an empty basket.

    Two things are pinned that nothing else in this file reaches:

    - **The closed return is computed against the basis of the shares still
      held**, charges included on both ends. A top-up raises that basis, a
      trim lowers it pro-rata, and the resulting figure is what `hit_rate`,
      `avg_win` and `avg_loss` read.
    - **A trim leaves the per-share basis unchanged**, which is the property
      that makes "average basis, no lots" coherent: the shares sold cost
      what the shares kept cost, because nothing distinguishes them. Checked
      to the paise the pro-rata reduction is quantized at, which is the only
      place the arithmetic can lose anything.
    """
    drift = await make_instrument(db_session, symbol="DRIFT", isin="INEDRFT0001")
    other = await make_instrument(db_session, symbol="OTHER", isin="INEOTHR0001")
    closes = [
        Decimal(100 + offset) if direction == "rising" else Decimal(352 - offset)
        for offset in range(len(YEAR_DAYS))
    ]
    for day, close in zip(YEAR_DAYS, closes, strict=True):
        await make_candle(db_session, drift.id, day, close=str(close))
        await make_candle(db_session, other.id, day, close="100")
    await db_session.flush()

    weight = Decimal("0.25")
    picks = [drift.id, drift.id, other.id, other.id]
    entrant = Entrant(
        lambda index, _day: [TargetPosition(instrument_id=picks[index], weight=weight)],
        rebalance=RebalanceSchedule.QUARTERLY,
    )
    run = await run_simulation(
        db_session, entrant, start=YEAR_DAYS[0], end=YEAR_DAYS[-1], rates=RATES
    )
    assert entrant.calls == [
        date(2026, 1, 5),
        date(2026, 4, 1),
        date(2026, 7, 1),
        date(2026, 10, 1),
    ]

    april, july = YEAR_DAYS.index(date(2026, 4, 1)), YEAR_DAYS.index(date(2026, 7, 1))
    assert (april, july) == (62, 127)

    entry_qty = _target_qty(INITIAL_CASH, closes[0], weight)
    entry_price = _slipped(closes[1], entry_qty, buy=True)
    entry_turnover = (entry_qty * entry_price).quantize(_PAISE, rounding=ROUND_HALF_UP)
    paid = entry_turnover + _charges(entry_turnover, buy=True)

    equity_at_april = dict(run.equity_curve)[date(2026, 4, 1)]
    target = _target_qty(equity_at_april, closes[april], weight)
    resize_qty = abs(target - entry_qty)
    buying = target > entry_qty
    resize_price = _slipped(closes[april + 1], resize_qty, buy=buying)
    resize_turnover = (resize_qty * resize_price).quantize(_PAISE, rounding=ROUND_HALF_UP)
    resize_charge = _charges(resize_turnover, buy=buying)
    expected = {
        "rising": (Decimal(2438), Decimal(1728), Decimal(710), False),
        "falling": (Decimal(692), Decimal(805), Decimal(113), True),
    }[direction]
    assert (entry_qty, target, resize_qty, buying) == expected

    if buying:
        basis = paid + resize_turnover + resize_charge
    else:
        # Pro-rata out, quantized to paise -- the one division in the whole
        # accounting, and therefore the only place precision is at stake.
        basis = paid - (paid * resize_qty / entry_qty).quantize(_PAISE, rounding=ROUND_HALF_UP)
        # The per-share basis survives the trim, to within that quantization.
        assert abs(basis / target - paid / entry_qty) < Decimal("0.01")

    exit_price = _slipped(closes[july + 1], target, buy=False)
    exit_turnover = (target * exit_price).quantize(_PAISE, rounding=ROUND_HALF_UP)
    exit_charge = _charges(exit_turnover, buy=False)
    closed = (exit_turnover - exit_charge - basis) / basis
    expected_closed = {"rising": 1.2497994012207227, "falling": -0.3477918421655758}[direction]
    assert float(closed) == pytest.approx(expected_closed, rel=1e-12)

    assert run.result.trades == 1  # `OTHER` is still open at `end`
    assert [(f.instrument_id, f.reason, f.qty) for f in run.fills] == [
        (drift.id, FillReason.ENTRY, entry_qty),
        (drift.id, FillReason.RESIZE, resize_qty),
        (drift.id, FillReason.REMOVAL, target),
        (other.id, FillReason.ENTRY, run.fills[3].qty),
        (other.id, FillReason.RESIZE, run.fills[4].qty),
    ]
    if direction == "rising":
        assert run.result.hit_rate == 1.0
        assert run.result.avg_win == pytest.approx(expected_closed, rel=1e-12)
        assert run.result.avg_loss == 0.0
    else:
        assert run.result.hit_rate == 0.0
        assert run.result.avg_win == 0.0
        assert run.result.avg_loss == pytest.approx(expected_closed, rel=1e-12)


async def test_a_sell_larger_than_the_holding_is_refused(db_session: AsyncSession) -> None:
    """`_execute`'s oversell refusal, called directly because nothing builds
    such an order.

    Every sell this module constructs is either a removal of `position.qty`,
    a trigger on `position.qty`, or a trim of `held - target` with
    `target >= 0`, so the branch is unreachable through the supported path --
    the same shape as `_triggers`' `entry_date >= day` backstop, and kept for
    the same reason. **It is not an invention either: the live engine refuses
    the identical thing** (`trading/validation.py`: "short selling is not
    supported"), so a backtester that quietly closed the position and booked
    the extra shares would disagree with the engine §5.7 requires it to be
    comparable against.

    Deleting the raise leaves `order.qty == position.qty` false and
    `order.qty > position.qty` falling into the partial branch, which drives
    `position.qty` negative and credits cash for shares the book never held.
    """
    instrument = await make_instrument(db_session, symbol="OVER", isin="INEOVER0001")
    days = weekdays(date(2026, 1, 5), 3)
    for day in days:
        await make_candle(db_session, instrument.id, day, close="100")
    await db_session.flush()

    simulation = backtest_module._Simulation(
        db_session,
        Entrant(lambda _i, _d: []),
        days=days,
        rates=RATES,
        initial_cash=INITIAL_CASH,
    )
    assert await simulation._bar(instrument.id, days[1]) is not None

    positions = {
        instrument.id: backtest_module._Position(
            qty=Decimal(10),
            entry_date=days[0],
            paid=Decimal("1000.00"),
            exit_date=None,
            plan=ExitPlan(stop_loss=None, target=None),
        )
    }
    order = backtest_module._Order(
        instrument_id=instrument.id,
        side=OrderSide.SELL,
        qty=Decimal(11),
        reference=None,
        limit=None,
        slips=True,
        reason=FillReason.RESIZE,
    )
    with pytest.raises(ValueError, match=r"is held at 10 and a resize sell asks for 11"):
        await simulation._execute(order, days[1], INITIAL_CASH, positions)
    # Exactly the holding is fine, and closes the position.
    whole = await simulation._execute(
        backtest_module._Order(
            instrument_id=instrument.id,
            side=OrderSide.SELL,
            qty=Decimal(10),
            reference=None,
            limit=None,
            slips=True,
            reason=FillReason.REMOVAL,
        ),
        days[1],
        INITIAL_CASH,
        positions,
    )
    assert whole is not None
    assert positions == {}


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
    qty = _target_qty(INITIAL_CASH, Decimal("1000"))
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
    other tests' failures.** It is what made the first attempt at M3a's
    `test_a_rebalance_does_not_resize_a_position_it_reselects` vacuous in the
    rising direction, and what made the original rising-series test look as
    though it pinned Ruling 1 when it did not: a fully invested book declines
    the next buy for cash, so "no second fill" proves nothing about *why*.
    A mechanism that can mask an assertion should itself be pinned, so that
    it is a known quantity rather than an ambient one -- and it still can
    mask one now that the rebalance re-weights, which is why the top-up in
    `test_a_rebalance_resizes_a_position_it_reselects` asserts its own
    affordability instead of assuming it.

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
    qty = _target_qty(INITIAL_CASH, Decimal("100"), Decimal("0.6"))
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

    # **And §5.6's "with reason" half, which until M3c had no observable at
    # all.** The second name is simply absent from `fills`, `equity_curve`
    # and every metric; this is the only field that says it was *wanted* and
    # which rule refused it. `held == 0` is the basket-decay signal -- a name
    # the entrant selected and the book does not have.
    assert run.declines == (
        Decline(
            trade_date=FLAT_DAYS[1],
            instrument_id=second.id,
            qty=qty,
            held=Decimal(0),
            reason=DeclineReason.CASH,
        ),
    )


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
    qty = _target_qty(INITIAL_CASH, Decimal("100"))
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
    qty = _target_qty(INITIAL_CASH, Decimal("100"), weight=Decimal("0.5"))
    assert qty == Decimal(4877)
    chased = _slipped(Decimal("103"), qty, buy=True)
    turnover = (qty * chased).quantize(_PAISE, rounding=ROUND_HALF_UP)
    assert turnover + _charges(turnover, buy=True) < INITIAL_CASH, (
        "the entry must be affordable, or the affordability rule masks this test"
    )

    # The decline names the limit, **not** cash -- which is the distinction
    # that makes the record worth having. This exact fixture is where the two
    # rules were once indistinguishable: at weight 1 the order was both
    # unaffordable and over the limit, and a reason-less `not_taken` could
    # not have told a reader which one fired.
    assert run.declines == (
        Decline(
            trade_date=FLAT_DAYS[1],
            instrument_id=instrument.id,
            qty=qty,
            held=Decimal(0),
            reason=DeclineReason.DONT_CHASE,
        ),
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

    `rebalance_bucket` is pure, so this needs no database and no simulation.
    Each row asserts **both** directions: a date in the next period gets a
    different bucket (otherwise the schedule never rebalances), and a date
    inside the same period gets the same one (otherwise it rebalances every
    day and the schedule is decorative). One direction alone is satisfiable
    by a function that returns a constant, or by one that returns the day.
    """
    assert rebalance_bucket(day, schedule) != rebalance_bucket(next_bucket, schedule)
    assert rebalance_bucket(day, schedule) == rebalance_bucket(same_bucket, schedule)


@pytest.mark.parametrize("schedule", ["daily", "weekly", "annual", ""])
def test_a_schedule_that_is_not_a_rebalance_schedule_member_is_refused(schedule: str) -> None:
    """A raw string is `==` a `StrEnum` member and `is` none of them.

    `rebalance_bucket` compares by identity, so `"daily"` matched no branch
    and used to fall through to the semiannual return -- the **least
    frequent** cadence, and so the flattering direction: a weekly entrant
    silently rebalanced twice a year, reporting a CAGR, turnover and cost drag
    for a strategy nobody wrote. Nothing downstream would notice: the
    re-weight at each of those two phantom rebalances is a perfectly
    well-formed set of orders, so the only symptom is a cadence the entrant
    never declared.

    `"daily"` and `"weekly"` are the two that were most dangerous (they name
    real members, so a config file or registry row reads as correct);
    `"annual"` and `""` are values no member has. All four must raise, not
    just the ones that look wrong.
    """
    with pytest.raises(ValueError, match="unknown rebalance schedule"):
        rebalance_bucket(date(2026, 1, 5), schedule)  # type: ignore[arg-type]


# ---------------------- §5.6's "with reason": the decline record --


def test_every_decline_reason_is_a_distinct_value() -> None:
    """**The only test in the suite that can see two reasons collapse**, and
    the whole mapping is asserted rather than a count, because a count could
    not see a *new* reason arrive.

    Every other assertion about a decline compares against
    `DeclineReason.CASH`, `.DONT_CHASE` and friends **by name**, so two
    constants sharing a string moves those expectations along with the value
    and the suite stays green. This file's header states the general form of
    that trap ("a test whose expectation tracks the value under test cannot
    see that value change"); these constants are restated as literals for
    exactly that reason.

    **The first version of this test asserted `len(set(reasons)) == 5` over a
    hand-listed five, and it stopped being a witness the moment a sixth
    reason arrived.** Measured by review: with `SUPERSEDED_BY_TRIGGER` set to
    `"cash"`, and again to `"dont_chase"`, all 191 tests passed. Reading the
    names off the class and comparing the **whole dict** fixes both halves at
    once -- two names sharing a value breaks the equality, and a seventh
    reason added without being listed here breaks it too, so this test cannot
    silently fall behind the class again.
    """
    declared = {name: value for name, value in vars(DeclineReason).items() if name.isupper()}
    assert declared == {
        "NO_SIGNAL_BAR": "no_signal_bar",
        "BELOW_ONE_SHARE": "below_one_share",
        "NO_FILL_BAR": "no_fill_bar",
        "DONT_CHASE": "dont_chase",
        "CASH": "cash",
        "SUPERSEDED_BY_TRIGGER": "superseded_by_trigger",
    }
    # Not a `FillReason` by accident either: a fill and a decline must never
    # be confused by a caller filtering on the string. Asserted over the same
    # declared mapping, so a new reason is covered here as well.
    assert not set(declared.values()) & {
        FillReason.ENTRY,
        FillReason.REMOVAL,
        FillReason.RESIZE,
    }


async def test_a_weight_that_buys_no_whole_share_is_declined_rather_than_silent(
    db_session: AsyncSession,
) -> None:
    """**The fixture straddles the one-share boundary**, because a test that
    only ever declined could not tell "the weight is too small" from "this
    code never buys anything".

    At a ₹100 close the denominator is ₹102.51 (§5.5's limit grown by §4.1's
    buffer), so a weight of `0.0001` asks for `₹100 / 102.51 = 0.9755`
    shares -- floored to **zero** -- and `0.0002` asks for `1.95`, floored to
    **one**. One rebalance, one instrument, and the only thing that differs
    between the two runs is the fourth decimal place of a weight.

    This is not a contrived edge. §5.7 gives every entrant a ₹10L portfolio,
    but a `nifty200_mom30` replica run on a smaller book declines its whole
    basket this way, and **every other field looks healthy**: a plausible
    CAGR, a non-zero trade count, no error. See
    `test_a_book_too_small_for_one_share_reports_a_plausible_figure_and_says_why`
    in `test_r1_resize.py`, which is that case on the real entrant.
    """
    instrument = await make_instrument(db_session, symbol="TINY", isin="INETINY0001")
    for day in FLAT_DAYS:
        await make_candle(db_session, instrument.id, day, close="100")
    await db_session.flush()

    # Derived here: the boundary is a property of the two spec numbers.
    assert _target_qty(INITIAL_CASH, Decimal("100"), Decimal("0.0001")) == Decimal(0)
    assert _target_qty(INITIAL_CASH, Decimal("100"), Decimal("0.0002")) == Decimal(1)

    declined = await run_simulation(
        db_session,
        Entrant(hold(instrument.id, "0.0001")),
        start=FLAT_DAYS[0],
        end=FLAT_DAYS[-1],
        rates=RATES,
    )
    assert declined.fills == ()
    assert declined.declines == (
        Decline(
            trade_date=FLAT_DAYS[0],  # decided at the rebalance, not at a fill
            instrument_id=instrument.id,
            qty=Decimal(0),
            held=Decimal(0),
            reason=DeclineReason.BELOW_ONE_SHARE,
        ),
    )
    # Nothing else in the record distinguishes this from an entrant that
    # selected nothing -- which is exactly why the decline is needed.
    assert declined.result.trades == 0
    assert declined.result.cagr_after_costs == 0.0

    # One decimal place up, and the same entrant buys its one share with no
    # decline at all.
    taken = await run_simulation(
        db_session,
        Entrant(hold(instrument.id, "0.0002")),
        start=FLAT_DAYS[0],
        end=FLAT_DAYS[-1],
        rates=RATES,
    )
    assert taken.declines == ()
    assert [(f.qty, f.reason) for f in taken.fills] == [(Decimal(1), FillReason.ENTRY)]


async def test_a_name_with_no_bar_on_the_rebalance_day_is_declined_with_an_unknown_quantity(
    db_session: AsyncSession,
) -> None:
    """`NO_SIGNAL_BAR`, in **both** of the states `held` exists to separate.

    There is no price to size a target against, so the quantity wanted is not
    zero -- it is **unknowable**, and `qty is None` says so rather than
    claiming a figure the simulation cannot compute. That is the only reason
    carrying a `None`, and `test_every_decline_reason...` above keeps it
    distinguishable from the genuine zero `BELOW_ONE_SHARE` reports.

    - `LATE` has no bar on the January rebalance, so it is a name the entrant
      selected and the book does **not** hold: `held == 0`.
    - `HELD` has no bar on the July rebalance, so it is a re-weight that did
      not happen: the book holds the right name in a stale size,
      `held == 2438`.

    Both are divergences from the intended book and they need different
    fixes, which is the distinction a bare count would lose. Each name fills
    on the rebalance where it *does* print a bar, so neither half of this
    fixture is satisfied by an instrument that simply never traded.
    """
    held_name = await make_instrument(db_session, symbol="HELD", isin="INEHELD0001")
    late = await make_instrument(db_session, symbol="LATE", isin="INELATE0001")
    july = date(2026, 7, 1)
    for day in YEAR_DAYS:
        if day != july:
            await make_candle(db_session, held_name.id, day, close="100")
        if day != YEAR_DAYS[0]:
            await make_candle(db_session, late.id, day, close="100")
    await db_session.flush()
    # The window's calendar still has both days -- the gaps are per
    # instrument, not holes in the trading calendar.
    assert july in YEAR_DAYS

    entrant = Entrant(
        lambda _index, _day: [
            TargetPosition(instrument_id=held_name.id, weight=Decimal("0.25")),
            TargetPosition(instrument_id=late.id, weight=Decimal("0.25")),
        ]
    )
    run = await run_simulation(
        db_session, entrant, start=YEAR_DAYS[0], end=YEAR_DAYS[-1], rates=RATES
    )
    assert entrant.calls == [YEAR_DAYS[0], july]

    entry_qty = _target_qty(INITIAL_CASH, Decimal("100"), Decimal("0.25"))
    assert entry_qty == Decimal(2438)
    assert run.declines == (
        Decline(
            trade_date=YEAR_DAYS[0],
            instrument_id=late.id,
            qty=None,
            held=Decimal(0),
            reason=DeclineReason.NO_SIGNAL_BAR,
        ),
        Decline(
            trade_date=july,
            instrument_id=held_name.id,
            qty=None,
            held=entry_qty,
            reason=DeclineReason.NO_SIGNAL_BAR,
        ),
    )
    # `HELD` was never removed and never re-weighted: it still holds the
    # January quantity, which is what `held` on the second decline reports.
    assert [(f.instrument_id, f.reason, f.qty) for f in run.fills] == [
        (held_name.id, FillReason.ENTRY, entry_qty),
        (late.id, FillReason.ENTRY, run.fills[1].qty),
    ]


async def test_a_queued_order_whose_instrument_prints_no_bar_is_declined(
    db_session: AsyncSession,
) -> None:
    """`NO_FILL_BAR`: the rebalance sized the order, so the quantity *is*
    known -- it is the fill day that has no price.

    `GONE` prints a bar on the signal day and then stops; `FILLER` keeps the
    window's calendar at eleven days, so the fill day exists for the
    simulation and not for this instrument. The difference from
    `NO_SIGNAL_BAR` is the whole point: the same missing-bar data gap refuses
    the instruction at two different stages and leaves two different
    remainders -- there, nothing was ever sized; here, a fully sized order
    was dropped on its way to the open.
    """
    gone = await make_instrument(db_session, symbol="GONE", isin="INEGONE0001")
    filler = await make_instrument(db_session, symbol="FILLER", isin="INEFILL0001")
    for day in FLAT_DAYS:
        await make_candle(db_session, filler.id, day, close="100")
    await make_candle(db_session, gone.id, FLAT_DAYS[0], close="100")
    await db_session.flush()

    run = await run_simulation(
        db_session,
        Entrant(hold(gone.id, "0.25")),
        start=FLAT_DAYS[0],
        end=FLAT_DAYS[-1],
        rates=RATES,
    )
    qty = _target_qty(INITIAL_CASH, Decimal("100"), Decimal("0.25"))
    assert qty == Decimal(2438)
    assert run.fills == ()
    assert run.declines == (
        Decline(
            trade_date=FLAT_DAYS[1],  # the fill day, not the signal day
            instrument_id=gone.id,
            qty=qty,
            held=Decimal(0),
            reason=DeclineReason.NO_FILL_BAR,
        ),
    )
    # The book never left cash, and no charge was paid for the order that
    # could not fill.
    assert {value for _day, value in run.equity_curve} == {INITIAL_CASH}


async def test_a_decline_on_a_held_position_reports_what_the_book_still_holds(
    db_session: AsyncSession,
) -> None:
    """`Decline.held` on the three reasons decided in `_execute`, in the state
    that makes the field worth having.

    **This test exists because a sabotage found its absence.** Zeroing
    `_execute`'s `held` lookup -- a pure reporting mutation there, since the
    variable feeds nothing but the three `_decline` calls -- left all 187
    research tests passing: every other `_execute` decline fixture in this
    file declines a *new* name, so `held` was already `0` in each of them and
    the lookup was unwitnessed for the case it was written for. The field's
    whole purpose is to separate the two divergences:

    - `held == 0` -- a name the entrant selected and the book does **not**
      have. Basket decay; the shape that hid the R1 measurement's 30/29/27/25.
    - `held > 0` -- the book holds the right name in the **wrong size**, or
      is still holding a name the entrant dropped. A different fault with a
      different fix, and the one `clenow_momentum`'s ATR sizing will hit most
      often, since it re-weights held names at every rebalance.

    **Part one: a top-up declined for cash, and the ordering it depends on.**
    `_net_day_orders` returns sells before buys and buys by `instrument_id`,
    so `NEWNAME` (the lower id) fills first and consumes the cash the held
    name's top-up needed. On a flat ₹100 series: `HELDNAME` enters January at
    weight 0.4 (3,902 shares), both names are selected at 0.6 in July, and of
    the two buys only the first fits -- ₹5,85,945.88 against ₹6,09,102.27 of
    cash, leaving ₹23,156.39 against the ₹1,95,048.14 the 1,947-share top-up
    wanted. Both margins are wide, so neither half is a knife-edge.

    **Part two: a removal that cannot fill.** The book is left holding a name
    the entrant dropped, which is the inverse of basket decay and equally
    invisible in every other field.
    """
    # Created in this order deliberately: `_net_day_orders` breaks ties on
    # `instrument_id`, and this test depends on which buy is served first.
    new_name = await make_instrument(db_session, symbol="NEWNAME", isin="INENEWN0001")
    held_name = await make_instrument(db_session, symbol="HELDNAME", isin="INEHELD0002")
    assert new_name.id < held_name.id, "the funding order is what this fixture turns on"
    for day in YEAR_DAYS:
        await make_candle(db_session, new_name.id, day, close="100")
        await make_candle(db_session, held_name.id, day, close="100")
    await db_session.flush()

    both_at_six = [
        TargetPosition(instrument_id=new_name.id, weight=Decimal("0.6")),
        TargetPosition(instrument_id=held_name.id, weight=Decimal("0.6")),
    ]
    entrant = Entrant(
        lambda index, _day: (
            [TargetPosition(instrument_id=held_name.id, weight=Decimal("0.4"))]
            if index == 0
            else both_at_six
        ),
    )
    run = await run_simulation(
        db_session, entrant, start=YEAR_DAYS[0], end=YEAR_DAYS[-1], rates=RATES
    )

    # Derivation, independent of the module: January's entry, then July's two
    # buys against the cash January left.
    entered = _target_qty(INITIAL_CASH, Decimal("100"), Decimal("0.4"))
    entry_price = _slipped(Decimal("100"), entered, buy=True)
    entry_turnover = (entered * entry_price).quantize(_PAISE, rounding=ROUND_HALF_UP)
    cash = INITIAL_CASH - entry_turnover - _charges(entry_turnover, buy=True)
    assert (entered, cash) == (Decimal(3902), Decimal("609102.27"))

    equity_at_july = dict(run.equity_curve)[date(2026, 7, 1)]
    assert equity_at_july == Decimal("999302.27")
    target = _target_qty(equity_at_july, Decimal("100"), Decimal("0.6"))
    assert target == Decimal(5849)

    first_price = _slipped(Decimal("100"), target, buy=True)
    first_turnover = (target * first_price).quantize(_PAISE, rounding=ROUND_HALF_UP)
    first_cost = first_turnover + _charges(first_turnover, buy=True)
    assert first_cost == Decimal("585945.88")
    assert first_cost < cash, "the first buy must fit, or the ordering proves nothing"
    left = cash - first_cost
    assert left == Decimal("23156.39")

    top_up = target - entered
    top_up_price = _slipped(Decimal("100"), top_up, buy=True)
    top_up_turnover = (top_up * top_up_price).quantize(_PAISE, rounding=ROUND_HALF_UP)
    top_up_cost = top_up_turnover + _charges(top_up_turnover, buy=True)
    assert (top_up, top_up_cost) == (Decimal(1947), Decimal("195048.14"))
    assert top_up_cost > left, "the top-up must not fit, or there is no decline"

    assert run.declines == (
        Decline(
            trade_date=YEAR_DAYS[YEAR_DAYS.index(date(2026, 7, 1)) + 1],
            instrument_id=held_name.id,
            qty=top_up,
            held=entered,  # the point of this test: NOT zero
            reason=DeclineReason.CASH,
        ),
    )
    # The book holds the right name in the wrong size: still January's 3,902.
    assert [(f.instrument_id, f.reason, f.qty) for f in run.fills] == [
        (held_name.id, FillReason.ENTRY, entered),
        (new_name.id, FillReason.ENTRY, target),
    ]

    # --- part two: a removal that cannot fill ------------------------------
    dropped = await make_instrument(db_session, symbol="DROPPED", isin="INEDROP0001")
    filler = await make_instrument(db_session, symbol="CALFILL", isin="INECALF0001")
    gap = YEAR_DAYS[YEAR_DAYS.index(date(2026, 7, 1)) + 1]
    for day in YEAR_DAYS:
        await make_candle(db_session, filler.id, day, close="100")
        if day != gap:
            await make_candle(db_session, dropped.id, day, close="100")
    await db_session.flush()

    leaver = Entrant(
        lambda index, _day: (
            [TargetPosition(instrument_id=dropped.id, weight=Decimal("0.25"))] if index == 0 else []
        ),
    )
    second = await run_simulation(
        db_session, leaver, start=YEAR_DAYS[0], end=YEAR_DAYS[-1], rates=RATES
    )
    sold_qty = _target_qty(INITIAL_CASH, Decimal("100"), Decimal("0.25"))
    assert sold_qty == Decimal(2438)
    assert second.declines == (
        Decline(
            trade_date=gap,
            instrument_id=dropped.id,
            qty=sold_qty,
            held=sold_qty,  # the removal wanted the whole holding and got none
            reason=DeclineReason.NO_FILL_BAR,
        ),
    )
    # It is still held at `end`, so it never becomes a closed round trip --
    # the entrant's book says flat and the simulated book says 2,438 shares.
    assert second.result.trades == 0
    assert [(f.reason, f.qty) for f in second.fills] == [(FillReason.ENTRY, sold_qty)]


async def test_a_trigger_beats_a_queued_resize_on_the_same_bar(
    db_session: AsyncSession,
) -> None:
    """**A stop breached on a top-up day must not be overwritten by the
    top-up.** Reversing Ruling 1 created this conflict and nothing in M3a's
    netting rule had considered it.

    `_net_day_orders` merged `queued` over `triggered`, so a queued order
    won unconditionally. That was right while a queued order could only be
    an **entry** or a **removal**: a removal and a stop exit the position in
    the same direction, and an entry implies a flat position with no stop to
    breach. A **resize** is the first queued order that can oppose a trigger,
    and under the plain merge it won silently -- the simulation bought
    **2,437 more shares** into a breached stop, which is the opposite of what
    the entrant asked for.

    The fixture is the smallest one that reaches it: weight 0.25 in January
    (2,438 shares, stop ₹90), weight 0.5 in July (target 4,875, so a 2,437
    top-up is queued), and the fill day's bar prints a low of ₹89. The stop
    now wins, the position closes whole at ₹89.95, and the resize is
    **recorded** rather than dropped -- the entrant wanted 4,875 shares and
    ended with none, which is precisely the class §5.6's `not_taken` exists
    for.
    """
    instrument = await make_instrument(db_session, symbol="BREACH", isin="INEBRCH0001")
    fill_day = YEAR_DAYS[YEAR_DAYS.index(date(2026, 7, 1)) + 1]
    assert fill_day == date(2026, 7, 2)
    for day in YEAR_DAYS:
        # Only the fill day breaches; every other bar is a flat ₹100.
        low = "89" if day == fill_day else "100"
        await make_candle(db_session, instrument.id, day, close="100", low=low)
    await db_session.flush()

    weights = ["0.25", "0.5"]
    entrant = Entrant(
        lambda index, _day: [
            TargetPosition(
                instrument_id=instrument.id,
                weight=Decimal(weights[index]),
                target=Decimal("500"),  # unreachable on a ₹100 series
                stop=Decimal("90"),
                exit_date=date(2027, 1, 1),  # beyond `end`, so never due
            )
        ]
    )
    run = await run_simulation(
        db_session, entrant, start=YEAR_DAYS[0], end=YEAR_DAYS[-1], rates=RATES
    )

    held = _target_qty(INITIAL_CASH, Decimal("100"), Decimal("0.25"))
    entry_price = _slipped(Decimal("100"), held, buy=True)
    entry_turnover = (held * entry_price).quantize(_PAISE, rounding=ROUND_HALF_UP)
    entry_charge = _charges(entry_turnover, buy=True)
    paid = entry_turnover + entry_charge
    cash = INITIAL_CASH - paid
    assert (held, paid) == (Decimal(2438), Decimal("244235.94"))

    equity_at_july = dict(run.equity_curve)[date(2026, 7, 1)]
    assert equity_at_july == (cash + held * Decimal("100")).quantize(_PAISE, rounding=ROUND_HALF_UP)
    wanted = _target_qty(equity_at_july, Decimal("100"), Decimal("0.5"))
    top_up = wanted - held
    assert (wanted, top_up) == (Decimal(4875), Decimal(2437))

    # The stop fills the whole holding at its own level, with slippage.
    stop_price = _slipped(Decimal("90"), held, buy=False)
    stop_turnover = (held * stop_price).quantize(_PAISE, rounding=ROUND_HALF_UP)
    stop_charge = _charges(stop_turnover, buy=False)
    assert (stop_price, stop_charge) == (Decimal("89.95"), Decimal("242.84"))

    assert run.fills == (
        Fill(
            trade_date=YEAR_DAYS[1],
            instrument_id=instrument.id,
            side=OrderSide.BUY,
            qty=held,
            price=entry_price,
            charge=entry_charge,
            reason=FillReason.ENTRY,
        ),
        Fill(
            trade_date=fill_day,
            instrument_id=instrument.id,
            side=OrderSide.SELL,
            qty=held,  # the whole position, not `held + top_up`
            price=stop_price,
            charge=stop_charge,
            reason=TriggerReason.STOP_LOSS,
        ),
    )
    # One round trip, closed by the stop at a loss -- and no buy on the day
    # the stop fired, which is the whole point.
    assert run.result.trades == 1
    assert run.result.hit_rate == 0.0
    assert run.result.avg_loss == pytest.approx(
        float((stop_turnover - stop_charge - paid) / paid), rel=1e-12
    )
    assert not any(fill.trade_date == fill_day and fill.side == OrderSide.BUY for fill in run.fills)

    # The suppressed resize is recorded, with the holding it was computed
    # against rather than the zero the stop left behind.
    assert run.declines == (
        Decline(
            trade_date=fill_day,
            instrument_id=instrument.id,
            qty=top_up,
            held=held,
            reason=DeclineReason.SUPERSEDED_BY_TRIGGER,
        ),
    )


async def test_a_resize_that_only_wanted_the_position_closed_is_not_a_decline(
    db_session: AsyncSession,
) -> None:
    """The one netting case that is **not** recorded, and the reason it is not.

    A resize whose target is zero shares wants the whole holding sold. When a
    trigger fires on the same bar it sells the whole holding -- so the
    instruction was carried out, by another route and at another price, and
    calling that `not_taken` would make `declines` mean "something happened
    differently" instead of "something the entrant asked for did not happen".

    The fixture reaches a zero target the only way one can: a book too small
    for one share at the weight asked. ₹2,000 of capital at weight 0.25 is
    ₹500 against a ₹100 share... which buys 4. So the *second* rebalance is
    where the target collapses -- the stop on the fill day takes the position
    first, and the resize that wanted the same thing is silent.
    """
    instrument = await make_instrument(db_session, symbol="ZEROTGT", isin="INEZERO0001")
    fill_day = YEAR_DAYS[YEAR_DAYS.index(date(2026, 7, 1)) + 1]
    for day in YEAR_DAYS:
        low = "89" if day == fill_day else "100"
        await make_candle(db_session, instrument.id, day, close="100", low=low)
    await db_session.flush()

    # 0.25 of ₹2,000 buys 4 shares; 0.0001 of it buys none at all.
    weights = ["0.25", "0.0001"]
    entrant = Entrant(
        lambda index, _day: [
            TargetPosition(
                instrument_id=instrument.id,
                weight=Decimal(weights[index]),
                target=Decimal("500"),
                stop=Decimal("90"),
                exit_date=date(2027, 1, 1),
            )
        ]
    )
    capital = Decimal("2000")
    run = await run_simulation(
        db_session,
        entrant,
        start=YEAR_DAYS[0],
        end=YEAR_DAYS[-1],
        rates=RATES,
        initial_cash=capital,
    )

    held = _target_qty(capital, Decimal("100"), Decimal("0.25"))
    assert held == Decimal(4)
    equity_at_july = dict(run.equity_curve)[date(2026, 7, 1)]
    assert _target_qty(equity_at_july, Decimal("100"), Decimal("0.0001")) == Decimal(0)

    # The stop sold the position; the resize wanted it sold. So the only
    # decline is the `BELOW_ONE_SHARE` the zero target records in its own
    # right -- never a `SUPERSEDED_BY_TRIGGER`.
    assert [fill.reason for fill in run.fills] == [FillReason.ENTRY, TriggerReason.STOP_LOSS]
    assert [decline.reason for decline in run.declines] == [DeclineReason.BELOW_ONE_SHARE]
    assert DeclineReason.SUPERSEDED_BY_TRIGGER not in {d.reason for d in run.declines}


async def test_a_top_up_refused_by_the_dont_chase_limit_reports_the_holding(
    db_session: AsyncSession,
) -> None:
    """`Decline.held` on the `DONT_CHASE` path, which D8c's fix left one site
    short.

    The cash path got a held-position fixture and this one did not, so
    zeroing `held` still passed here -- and this is the site an ATR entrant
    re-weighting weekly hits most, since every rebalance queues a top-up into
    a position it already holds. A wrong `held` there corrupts exactly the
    `held == 0` query that separates basket decay from a stale size.

    The fixture isolates the limit from drift: the series is a flat ₹100, so
    the target moves only because the **weight** does (0.25 -> 0.6, i.e.
    2,438 held against a 5,850 target), and the fill day alone gaps to ₹103 --
    past the ₹102.00 cap §5.5 sets on the ₹100 signal close.
    """
    instrument = await make_instrument(db_session, symbol="CHASED", isin="INECHSD0001")
    fill_day = YEAR_DAYS[YEAR_DAYS.index(date(2026, 7, 1)) + 1]
    for day in YEAR_DAYS:
        gapped = "103" if day == fill_day else "100"
        await make_candle(db_session, instrument.id, day, close=gapped)
    await db_session.flush()

    weights = ["0.25", "0.6"]
    entrant = Entrant(
        lambda index, _day: [
            TargetPosition(instrument_id=instrument.id, weight=Decimal(weights[index]))
        ]
    )
    run = await run_simulation(
        db_session, entrant, start=YEAR_DAYS[0], end=YEAR_DAYS[-1], rates=RATES
    )

    held = _target_qty(INITIAL_CASH, Decimal("100"), Decimal("0.25"))
    equity_at_july = dict(run.equity_curve)[date(2026, 7, 1)]
    wanted = _target_qty(equity_at_july, Decimal("100"), Decimal("0.6"))
    top_up = wanted - held
    assert (held, wanted, top_up) == (Decimal(2438), Decimal(5850), Decimal(3412))

    # §5.5's cap on the signal close, and the open that cleared it.
    cap = (Decimal("100") * (Decimal(1) + DONT_CHASE_HEADROOM)).quantize(
        _PAISE, rounding=ROUND_FLOOR
    )
    assert cap == Decimal("102.00")
    assert Decimal("103") > cap

    # Affordable, so the cash rule cannot be what refused it -- the same
    # confound `test_an_open_above_the_dont_chase_limit_is_not_taken` had to
    # escape, one layer in.
    chased = _slipped(Decimal("103"), top_up, buy=True)
    chased_turnover = (top_up * chased).quantize(_PAISE, rounding=ROUND_HALF_UP)
    entry_turnover = (held * _slipped(Decimal("100"), held, buy=True)).quantize(
        _PAISE, rounding=ROUND_HALF_UP
    )
    cash = INITIAL_CASH - entry_turnover - _charges(entry_turnover, buy=True)
    assert chased_turnover + _charges(chased_turnover, buy=True) < cash

    assert run.declines == (
        Decline(
            trade_date=fill_day,
            instrument_id=instrument.id,
            qty=top_up,
            held=held,  # NOT zero: the book holds the right name in the wrong size
            reason=DeclineReason.DONT_CHASE,
        ),
    )
    assert [(f.reason, f.qty) for f in run.fills] == [(FillReason.ENTRY, held)]


async def test_an_exit_date_due_on_a_top_up_day_executes_both_orders(
    db_session: AsyncSession,
) -> None:
    """**§4.3's clock, not the end state, is what separates the three
    triggers** — and an earlier version of this module got that wrong in the
    flattering direction.

    §4.3's table prices a stop or a target at the **open** when the session
    gaps through it, and an exit date at **15:20 IST** on the last trading day
    at or before the deadline (`_triggers` prices it at `bar.close` for that
    reason). So a stop genuinely contends with a queued order for the same
    instant and one of them must lose — but a top-up and a same-day exit-date
    exit are four hours apart, and **live the engine fills both**: two fills,
    two charge sets. Suppressing the buy recorded a refusal that never
    happened and understated turnover and cost drag, which are the two §5.4
    metrics this module reversed Ruling 1 to stop understating.

    Flat ₹100, weight 0.25 → 0.5, and the position's `exit_date` is the
    **fill day itself**. Both orders execute, buy first:

        top-up : 2,437 @ ₹100.06, charge ₹289.54   (09:15, the open)
        exit   : 4,875 @ ₹99.94,  charge ₹520.78   (15:20, the close)

    The exit sells **4,875** — the whole post-top-up holding, not the 2,438
    `_triggers` saw when it built the order. That is `_Order.whole_position`,
    and without it §4.3's deadline would pass with the top-up's 2,437 shares
    still open.
    """
    instrument = await make_instrument(db_session, symbol="PAIRED", isin="INEPAIR0001")
    fill_day = YEAR_DAYS[YEAR_DAYS.index(date(2026, 7, 1)) + 1]
    assert fill_day == date(2026, 7, 2)
    for day in YEAR_DAYS:
        await make_candle(db_session, instrument.id, day, close="100")
    await db_session.flush()

    weights = ["0.25", "0.5"]
    entrant = Entrant(
        lambda index, _day: [
            TargetPosition(
                instrument_id=instrument.id,
                weight=Decimal(weights[index]),
                target=Decimal("500"),  # unreachable on a flat ₹100 series
                stop=Decimal("1"),  # unreachable the other way
                exit_date=fill_day,  # due exactly on the top-up's fill day
            )
        ]
    )
    run = await run_simulation(
        db_session, entrant, start=YEAR_DAYS[0], end=YEAR_DAYS[-1], rates=RATES
    )

    held = _target_qty(INITIAL_CASH, Decimal("100"), Decimal("0.25"))
    entry_price = _slipped(Decimal("100"), held, buy=True)
    entry_turnover = (held * entry_price).quantize(_PAISE, rounding=ROUND_HALF_UP)
    entry_charge = _charges(entry_turnover, buy=True)
    cash = INITIAL_CASH - entry_turnover - entry_charge
    assert (held, cash) == (Decimal(2438), Decimal("755764.06"))

    equity_at_july = dict(run.equity_curve)[date(2026, 7, 1)]
    target = _target_qty(equity_at_july, Decimal("100"), Decimal("0.5"))
    top_up = target - held
    assert (target, top_up) == (Decimal(4875), Decimal(2437))

    top_up_price = _slipped(Decimal("100"), top_up, buy=True)
    top_up_turnover = (top_up * top_up_price).quantize(_PAISE, rounding=ROUND_HALF_UP)
    top_up_charge = _charges(top_up_turnover, buy=True)
    assert (top_up_price, top_up_charge) == (Decimal("100.06"), Decimal("289.54"))
    assert top_up_turnover + top_up_charge < cash  # affordable, so cash cannot mask this

    exit_price = _slipped(Decimal("100"), target, buy=False)
    exit_turnover = (target * exit_price).quantize(_PAISE, rounding=ROUND_HALF_UP)
    exit_charge = _charges(exit_turnover, buy=False)
    assert (exit_price, exit_charge) == (Decimal("99.94"), Decimal("520.78"))

    # Three fills, and the order of the last two is §4.3's clock: the buy at
    # the open precedes the 15:20 sell.
    assert run.fills == (
        Fill(
            trade_date=YEAR_DAYS[1],
            instrument_id=instrument.id,
            side=OrderSide.BUY,
            qty=held,
            price=entry_price,
            charge=entry_charge,
            reason=FillReason.ENTRY,
        ),
        Fill(
            trade_date=fill_day,
            instrument_id=instrument.id,
            side=OrderSide.BUY,
            qty=top_up,
            price=top_up_price,
            charge=top_up_charge,
            reason=FillReason.RESIZE,
        ),
        Fill(
            trade_date=fill_day,
            instrument_id=instrument.id,
            side=OrderSide.SELL,
            qty=target,  # the WHOLE post-top-up holding
            price=exit_price,
            charge=exit_charge,
            reason=TriggerReason.EXIT_DATE,
        ),
    )
    # One buy and one sell, so `costs.py`'s `dp_applies = (side == SELL)` is
    # still exact: the ₹15.34 depository charge is collected once.
    same_day = [fill for fill in run.fills if fill.trade_date == fill_day]
    assert [fill.side for fill in same_day] == [OrderSide.BUY, OrderSide.SELL]
    assert sum(1 for fill in same_day if fill.side == OrderSide.SELL) == 1

    # Nothing was refused: the entrant asked for a top-up and got one.
    assert run.declines == ()
    # One round trip, closed against the averaged basis of both buys, and the
    # book is flat afterwards -- no residue from the top-up.
    basis = entry_turnover + entry_charge + top_up_turnover + top_up_charge
    assert run.result.trades == 1
    assert run.result.avg_loss == pytest.approx(
        float((exit_turnover - exit_charge - basis) / basis), rel=1e-12
    )
    assert run.equity_curve[-1][1] == cash - top_up_turnover - top_up_charge + (
        exit_turnover - exit_charge
    )


async def test_an_exit_date_due_on_a_trim_day_suppresses_the_trim(
    db_session: AsyncSession,
) -> None:
    """The other half of the direction split, and **a divergence from the
    live engine rather than a faithful reading of it.**

    Live, a trim fills at the open and pays the ₹15.34 depository charge as
    the day's first sell; the 15:20 exit then pays everything except DP,
    because the engine's `dp_charge_applies` is stateful. This module's
    `costs.py` rules `dp_applies = (side == SELL)` instead, which is exact
    only while no instrument sells twice in a day — so executing both would
    collect ₹15.34 twice. The trim is suppressed and **recorded**; the cost is
    one trim's turnover on a day no entrant shipped so far can reach, and the
    fix if one ever does is to make `costs.py`'s DP rule stateful, which is
    that module's ruling and not this one's.

    Same fixture as the top-up case with the weight moving the other way
    (0.5 → 0.25), so the resize is a **sell** of 2,441 shares.
    """
    instrument = await make_instrument(db_session, symbol="TRIMEX", isin="INETRIM0001")
    fill_day = YEAR_DAYS[YEAR_DAYS.index(date(2026, 7, 1)) + 1]
    for day in YEAR_DAYS:
        await make_candle(db_session, instrument.id, day, close="100")
    await db_session.flush()

    weights = ["0.5", "0.25"]
    entrant = Entrant(
        lambda index, _day: [
            TargetPosition(
                instrument_id=instrument.id,
                weight=Decimal(weights[index]),
                target=Decimal("500"),
                stop=Decimal("1"),
                exit_date=fill_day,
            )
        ]
    )
    run = await run_simulation(
        db_session, entrant, start=YEAR_DAYS[0], end=YEAR_DAYS[-1], rates=RATES
    )

    held = _target_qty(INITIAL_CASH, Decimal("100"), Decimal("0.5"))
    equity_at_july = dict(run.equity_curve)[date(2026, 7, 1)]
    target = _target_qty(equity_at_july, Decimal("100"), Decimal("0.25"))
    trim = held - target
    assert (held, target, trim) == (Decimal(4877), Decimal(2436), Decimal(2441))

    # Exactly one sell on the fill day -- the exit, for the whole holding.
    same_day = [fill for fill in run.fills if fill.trade_date == fill_day]
    assert [(fill.side, fill.qty, fill.reason) for fill in same_day] == [
        (OrderSide.SELL, held, TriggerReason.EXIT_DATE)
    ]
    assert sum(fill.charge for fill in same_day) == _charges(
        (held * _slipped(Decimal("100"), held, buy=False)).quantize(_PAISE, rounding=ROUND_HALF_UP),
        buy=False,
    )
    # The ₹15.34 depository charge once, not twice -- which is the whole
    # reason the trim is dropped rather than executed alongside.
    assert RATES.dp_charge == Decimal("15.34")

    # And the trim is recorded, with the holding it was computed against.
    assert run.declines == (
        Decline(
            trade_date=fill_day,
            instrument_id=instrument.id,
            qty=trim,
            held=held,
            reason=DeclineReason.SUPERSEDED_BY_TRIGGER,
        ),
    )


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
    # with it would prove nothing. The same figure
    # `test_a_rising_series_yields_the_hand_computed_cagr` derives by hand,
    # July's re-weight included -- it read 2.44674909 until M3c reversed
    # Ruling 1 and the rebalance started trimming this position.
    assert run.result.cagr_after_costs == pytest.approx(2.42385217, rel=1e-12)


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


# ------------------------------------------- ISIN successions (Ruling 7) --


SPLIT_DAYS = weekdays(date(2026, 1, 5), 30)  # 2026-01-05 .. 2026-02-13
SPLIT_SWITCH = SPLIT_DAYS[12]  # 2026-01-21, a Wednesday: weeks straddle it


async def _split_listing(
    db_session: AsyncSession,
    instrument: Instrument,
    days: Sequence[date],
    turnover: Callable[[int], Decimal] = lambda _i: TURNOVER_PER_DAY,
) -> None:
    """`500 + 5i` before the switch, `100 + i` from it: a 1:5 split at the switch.
    `turnover(i)` is session i's rupee turnover (₹1,000 cr by default)."""
    for i, day in enumerate(SPLIT_DAYS):
        if day in days:
            await make_candle(
                db_session,
                instrument.id,
                day,
                close=str(500 + 5 * i if i < 12 else 100 + i),
                turnover=turnover(i),
            )


async def _split_company(
    db_session: AsyncSession,
    tag: str,
    turnover: Callable[[int], Decimal] = lambda _i: TURNOVER_PER_DAY,
) -> tuple[Instrument, Instrument, Instrument]:
    """OLD -> NEW at `SPLIT_SWITCH` with a 1:5 split linked to OLD, and SAME:
    the same bars and split on one listing that never changed ISIN."""
    old = await make_instrument(db_session, symbol=f"{tag}CO", isin=f"INE{tag}1011")
    new = await make_instrument(db_session, symbol=f"{tag}CO", isin=f"INE{tag}1029")
    same = await make_instrument(db_session, symbol=f"{tag}SAME", isin=f"INE{tag}2011")
    await _split_listing(db_session, old, SPLIT_DAYS[:12], turnover)
    await _split_listing(db_session, new, SPLIT_DAYS[12:], turnover)
    await _split_listing(db_session, same, SPLIT_DAYS, turnover)
    for listing in (old, same):
        db_session.add(
            CorporateAction(
                instrument_id=listing.id,
                isin=listing.isin,
                symbol=listing.symbol,
                ex_date=SPLIT_SWITCH,
                kind=ActionKind.SPLIT.value,
                price_factor=Decimal("0.2"),
                subject="Face Value Split (Sub-Division) - From Rs 10/- To Rs 2/-",
                created_at=NOW,
            )
        )
    await make_succession(db_session, old, new, SPLIT_SWITCH)
    await db_session.commit()
    return old, new, same


async def test_a_position_held_through_an_isin_change_is_never_stranded(
    db_session: AsyncSession,
) -> None:
    """A strategy holds OLD until the switch and re-selects NEW after it.

    Keyed by the emitted id, OLD would have no bar after 2026-01-20: its
    removal declines `NO_FILL_BAR` every week and the holding is carried at
    its last close for ever, while NEW is bought a second time. Keyed by the
    chain head as of `end` (Ruling 7), it is **one position**: one entry, then
    weekly resizes, no removal and no decline.

    **The control is the same company with no ISIN change**: SAME carries
    every bar and the same 1:5 split on one listing, and a strategy that
    holds it throughout. The two runs must agree fill for fill (date, side,
    quantity, price, charge, reason) and on every equity point. At ₹1,000 cr
    a day the slippage impact term rounds away, so this test says nothing
    about slippage: `test_slippage_reads_the_chain_s_turnover_at_the_fill_day`
    does.
    """
    old, new, same = await _split_company(db_session, "SPLT")

    def chain_pick(_index: int, day: date) -> list[TargetPosition]:
        listing = old.id if day < SPLIT_SWITCH else new.id
        return [TargetPosition(instrument_id=listing, weight=Decimal("0.5"))]

    chained = Entrant(chain_pick, rebalance=RebalanceSchedule.WEEKLY)
    control = Entrant(hold(same.id, "0.5"), rebalance=RebalanceSchedule.WEEKLY)
    start, end = SPLIT_DAYS[0], SPLIT_DAYS[-1]
    run = await run_simulation(db_session, chained, start=start, end=end, rates=RATES)
    reference = await run_simulation(db_session, control, start=start, end=end, rates=RATES)

    assert any(day >= SPLIT_SWITCH for day in chained.calls)
    assert {fill.instrument_id for fill in run.fills} == {new.id}
    assert run.declines == ()
    assert [fill.reason for fill in run.fills].count(FillReason.ENTRY) == 1
    assert FillReason.REMOVAL not in {fill.reason for fill in run.fills}
    assert len(run.fills) >= 3, "the fixture must resize across the switch to mean anything"
    assert [(f.trade_date, f.side, f.qty, f.price, f.charge, f.reason) for f in run.fills] == [
        (f.trade_date, f.side, f.qty, f.price, f.charge, f.reason) for f in reference.fills
    ]
    assert run.equity_curve == reference.equity_curve
    assert run.result == reference.result


async def test_the_book_names_the_listing_trading_on_the_rebalance_day_never_a_later_one(
    db_session: AsyncSession,
) -> None:
    """The simulation keys a position by its chain's head **as of `end`**
    (Ruling 7), a fact a strategy must never see: before the switch that id
    is a listing with no bars, and handing it to `select` would tell the
    entrant, in 2026-01-12, which ISIN the company will trade under from
    2026-01-21. So `data.held` names each holding by the listing trading on
    the rebalance day: OLD before the switch, NEW from it -- the same id the
    universe gives the strategy on that day, which is what lets
    `clenow_momentum`'s gate keep a held name across an ISIN change.

    Weekly rebalances fall on Mondays 01-05, 01-12, 01-19, 01-26, 02-02 and
    02-09; the switch is Wednesday 01-21.
    """
    old, new, _same = await _split_company(db_session, "BOOK")

    def chain_pick(_index: int, day: date) -> list[TargetPosition]:
        listing = old.id if day < SPLIT_SWITCH else new.id
        return [TargetPosition(instrument_id=listing, weight=Decimal("0.5"))]

    entrant = Entrant(chain_pick, rebalance=RebalanceSchedule.WEEKLY)
    run = await run_simulation(
        db_session, entrant, start=SPLIT_DAYS[0], end=SPLIT_DAYS[-1], rates=RATES
    )

    assert {fill.instrument_id for fill in run.fills} == {new.id}  # keyed by the head
    assert entrant.calls == [
        date(2026, 1, 5),
        date(2026, 1, 12),
        date(2026, 1, 19),
        date(2026, 1, 26),
        date(2026, 2, 2),
        date(2026, 2, 9),
    ]
    assert entrant.books == [
        frozenset(),
        frozenset({old.id}),
        frozenset({old.id}),
        frozenset({new.id}),
        frozenset({new.id}),
        frozenset({new.id}),
    ]


async def test_on_the_switch_day_the_book_already_names_the_new_listing(
    db_session: AsyncSession,
) -> None:
    """The boundary of the test above, which its weekly rebalances never land
    on (the switch is a Wednesday). Daily, the book is OLD through Tuesday
    01-20 and NEW from Wednesday 01-21, the switch day itself: a succession
    effective on `as_of` has happened by `as_of`, the same fence as an
    ex-date. A `<` in that fence would name OLD on 01-21, a listing that no
    longer trades and that the universe no longer shows."""
    old, new, _same = await _split_company(db_session, "EDGE")

    def chain_pick(_index: int, day: date) -> list[TargetPosition]:
        listing = old.id if day < SPLIT_SWITCH else new.id
        return [TargetPosition(instrument_id=listing, weight=Decimal("0.5"))]

    entrant = Entrant(chain_pick, rebalance=RebalanceSchedule.DAILY)
    await run_simulation(db_session, entrant, start=SPLIT_DAYS[0], end=SPLIT_DAYS[-1], rates=RATES)

    assert entrant.calls == SPLIT_DAYS
    assert SPLIT_DAYS[11] == date(2026, 1, 20)
    assert SPLIT_DAYS[12] == SPLIT_SWITCH == date(2026, 1, 21)
    assert entrant.books == [
        frozenset(),
        *[frozenset({old.id})] * 11,
        *[frozenset({new.id})] * (len(SPLIT_DAYS) - 12),
    ]


async def test_two_listings_of_one_company_in_one_selection_are_refused(
    db_session: AsyncSession,
) -> None:
    """They would collide on one position, so naming both is a bug in the
    entrant, refused loudly like an index rather than merged silently."""
    old = await make_instrument(db_session, symbol="TWICECO", isin="INETWICE1011")
    new = await make_instrument(db_session, symbol="TWICECO", isin="INETWICE1029")
    await _split_listing(db_session, old, SPLIT_DAYS[:12])
    await _split_listing(db_session, new, SPLIT_DAYS[12:])
    await make_succession(db_session, old, new, SPLIT_SWITCH, factor="0.2")
    await db_session.commit()

    both = Entrant(
        lambda _index, _day: [
            TargetPosition(instrument_id=old.id, weight=Decimal("0.2")),
            TargetPosition(instrument_id=new.id, weight=Decimal("0.2")),
        ]
    )
    with pytest.raises(ValueError, match="listings of one company"):
        await run_simulation(db_session, both, start=SPLIT_DAYS[0], end=SPLIT_DAYS[-1], rates=RATES)


async def test_slippage_reads_the_chain_s_turnover_at_the_fill_day(
    db_session: AsyncSession,
) -> None:
    """§4.2's impact term, across an ISIN change (review finding 2).

    Turnover is ₹2 cr a session for the first 16 sessions and ₹20 cr after,
    on the chain and on SAME alike. The position is keyed by NEW, which has
    no bars until 2026-01-21, so the entry on 2026-01-06 is the case that
    matters: **every pre-switch fill** asks for the head's ADTV.

    The entry, derived by hand:
    - signal 2026-01-05 at the adjusted close 100 (500 x 0.2); weight 0.5;
      qty = floor(500,000 / (102.00 x 1.005)) = floor(4877.57) = **4877**;
    - fill 2026-01-06 at the adjusted open **101**; the chain's bars at or
      before that day are two sessions at ₹2 cr, so ADTV = 20,000,000;
    - fraction = 0.0005 + 0.10 x (4877 x 101 / 20,000,000)
      = 0.0005 + 0.10 x 0.02462885 = 0.002962885;
    - 101 x 1.002962885 = 101.29925..., rounded up to the paisa: **101.30**.

    The two mutations this pins, each a different price:
    - ADTV read at `end` (the last 20 sessions: 6 at ₹2 cr, 14 at ₹20 cr,
      mean ₹14.6 cr): fraction 0.000837..., price **101.09**. A look-ahead
      that SAME would share, so only the literal sees it;
    - ADTV from NEW's own bars: none before the switch, so `None`, base
      slippage 0.0005, price **101.06**. SAME disagrees, so the fill-for-fill
      comparison sees it too.
    """
    old, new, same = await _split_company(
        db_session,
        "SLIP",
        lambda i: Decimal("20000000.00") if i < 16 else Decimal("200000000.00"),
    )

    def chain_pick(_index: int, day: date) -> list[TargetPosition]:
        listing = old.id if day < SPLIT_SWITCH else new.id
        return [TargetPosition(instrument_id=listing, weight=Decimal("0.5"))]

    start, end = SPLIT_DAYS[0], SPLIT_DAYS[-1]
    run = await run_simulation(
        db_session,
        Entrant(chain_pick, rebalance=RebalanceSchedule.WEEKLY),
        start=start,
        end=end,
        rates=RATES,
    )
    reference = await run_simulation(
        db_session,
        Entrant(hold(same.id, "0.5"), rebalance=RebalanceSchedule.WEEKLY),
        start=start,
        end=end,
        rates=RATES,
    )

    entry = run.fills[0]
    assert (entry.trade_date, entry.side, entry.qty, entry.reason) == (
        date(2026, 1, 6),
        OrderSide.BUY,
        Decimal(4877),
        FillReason.ENTRY,
    )
    assert entry.price == Decimal("101.30")
    assert [(f.trade_date, f.side, f.qty, f.price, f.charge, f.reason) for f in run.fills] == [
        (f.trade_date, f.side, f.qty, f.price, f.charge, f.reason) for f in reference.fills
    ]
