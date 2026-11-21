"""R1's measurement: `NIFTY200_MOM30` over four semi-annual rebalances.

This file exists for two jobs M3a could not do and Tasks 3 and 4 each
correctly declined to do:

1. **Settle R1 with a measurement** (M3a Ruling 14). `backtest.py`'s Ruling 1
   did not resize a position a rebalance re-selects, and Ruling 14 recorded
   that the omission understates turnover and therefore cost drag for every
   rebalance entrant -- two of §5.4's deciding metrics -- with no entrant to
   measure it on. Task 3 built one. The figures both ways are in
   `docs/superpowers/notes/2026-11-19-r1-measurement.md`.

2. **Close the cadence-wiring gap.** `select` never reads `self.rebalance`;
   only `backtest.py`'s `_rebalance_bucket` does, and M3a pinned all five
   buckets generically from a test double's constructor argument. So each
   half was tested and the *composition* -- that a real entrant's own
   declared `.rebalance` is what the backtester reads for that entrant -- was
   unwitnessed. `test_the_backtester_acts_on_the_entrant_s_own_declared_
   cadence` is that witness, and it fires: changing the declared cadence on a
   fresh instance of the real class moves the dates.

**The fixture, and why every number in it is what it is.**

- **35 instruments**, five more than `basket_size`, so the basket's
  composition can change between rebalances instead of being "all of them,
  always". A 30-instrument fixture would hold every name forever and the
  removal/entry turnover that a real rebalance pays would be absent.
- **772 daily closes per instrument**: 252 sessions before the window plus
  the window's own 520. `risk_adjusted_momentum` needs
  `TWELVE_MONTH_SESSIONS + 1` = 253 closes, so the first rebalance -- the
  window's own first day -- sees exactly 253 and no more. **This is the
  floor, deliberately.** One fewer and every score is `None`, every
  selection is empty, the simulation trades nothing, and every assertion
  about resizing passes because nothing was ever held.
- **A window of 2027-01-04 .. 2028-12-29**, 520 weekdays, which holds
  **four** semi-annual buckets -- (2027, H1), (2027, H2), (2028, H1),
  (2028, H2) -- so the fixture spans four rebalances rather than the two a
  single year gives.
- **Price = a compounding drift times a fixed alternating wobble.** The
  wobble (`AMP`) never vanishes, so `realised_volatility` never collapses to
  zero and no score is `None` for that reason; `test_momentum_entrants.py`'s
  module docstring records why a plain ramp cannot do this. `AMP` is
  **0.005, not that file's 0.01**, and the difference is load-bearing here
  where it is not there: a 0.01 wobble makes the largest day-to-day rise
  `1.004 x 1.01 / 0.99 - 1` = **2.43%**, above §5.5's +2% don't-chase limit,
  so every buy queued on a down-wobble day would be refused at the open and
  the measurement would be of the don't-chase rule rather than of resizing.
  At 0.005 the largest rise is 1.41% and every queued buy is reachable.
- **The drift ladder rotates every 126 sessions** (`ROTATION` positions per
  six months), so the 12-month momentum ranking is a different permutation
  at each rebalance and names enter and leave the basket. Without rotation
  the ranking is frozen and the only turnover is the drift correction.
- **Turnover is the same ₹1,000 cr on every bar of every instrument**, so
  `index_universe_at`'s turnover ranking is a tie broken by `instrument_id`
  and all 35 names are inside a "top 200" universe. Only
  `risk_adjusted_momentum` decides who is in the basket -- the same
  discipline `test_momentum_entrants.py` applies, for the same reason -- and
  §4.2's impact term is negligible against a ₹10L book, so the slippage is
  essentially the 0.05% base.
"""

from collections import Counter
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

import pytest
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.candles.models import CandleDaily
from paperbull.research.backtest import BacktestRun, DeclineReason, FillReason, run_simulation
from paperbull.research.entrants.momentum import NIFTY200_MOM30, Nifty200Momentum30
from paperbull.research.factors import SIX_MONTH_SESSIONS, TWELVE_MONTH_SESSIONS
from paperbull.research.numeric import PRICE_SCALE
from paperbull.research.pit import PointInTimeData
from paperbull.research.strategy import RebalanceSchedule, TargetPosition
from paperbull.trading.enums import OrderSide
from tests.research.test_backtest import RATES, make_instrument

INSTRUMENT_COUNT = 35
"""Five more than `basket_size`, so the basket can rotate."""

AMP = Decimal("0.005")
"""The fixed day-to-day wobble. See the module docstring for why it is half
`test_momentum_entrants.py`'s: at 0.01 the up-wobble day exceeds §5.5's +2%
don't-chase limit and every queued buy is refused."""

START_PRICE = Decimal("1000")

TURNOVER_PER_DAY = Decimal("10000000000.00")  # ₹1,000 cr on every bar

ROTATION = 7
"""Ladder positions the drift assignment shifts every `SIX_MONTH_SESSIONS`."""


def _weekdays(anchor: date, count: int) -> list[date]:
    days: list[date] = []
    day = anchor
    while len(days) < count:
        if day.weekday() < 5:
            days.append(day)
        day += timedelta(days=1)
    return days


def _weekdays_before(anchor: date, count: int) -> list[date]:
    days: list[date] = []
    day = anchor - timedelta(days=1)
    while len(days) < count:
        if day.weekday() < 5:
            days.append(day)
        day -= timedelta(days=1)
    return list(reversed(days))


WINDOW = _weekdays(date(2027, 1, 4), 520)
"""2027-01-04 .. 2028-12-29: four semi-annual buckets."""

SERIES = _weekdays_before(WINDOW[0], TWELVE_MONTH_SESSIONS) + WINDOW
"""772 sessions. The 253rd is `WINDOW[0]`, which is the first rebalance."""

SEMIANNUAL_REBALANCES = [date(2027, 1, 4), date(2027, 7, 1), date(2028, 1, 3), date(2028, 7, 3)]
"""The first trading day of each semi-annual bucket in `WINDOW`, as literals
rather than derived with `_rebalance_bucket` -- deriving them from the code
under test would let a bucketing change relabel what this file expects."""

SEMIANNUAL_FILL_DAYS = [date(2027, 1, 5), date(2027, 7, 2), date(2028, 1, 4), date(2028, 7, 4)]
"""§5.4's "entry at next open": the trading day after each rebalance."""

QUARTERLY_REBALANCES = [
    date(2027, 1, 4),
    date(2027, 4, 1),
    date(2027, 7, 1),
    date(2027, 10, 1),
    date(2028, 1, 3),
    date(2028, 4, 3),
    date(2028, 7, 3),
    date(2028, 10, 2),
]


def _drift(rung: int) -> Decimal:
    """The ladder: strictly decreasing, so `risk_adjusted_momentum`'s score is
    strictly decreasing in the rung too (`test_momentum_entrants.py::_drift`
    verified that against the real function for rungs 0..50)."""
    return Decimal("0.004") - Decimal(rung) * Decimal("0.0002")


def _drift_at(instrument: int, session: int) -> Decimal:
    """Instrument `instrument`'s drift on session `session`.

    The ladder assignment shifts `ROTATION` rungs every six months, so the
    trailing-12-month ranking is a different permutation at each rebalance.
    """
    rung = (instrument + ROTATION * (session // SIX_MONTH_SESSIONS)) % INSTRUMENT_COUNT
    return _drift(rung)


def _closes(instrument: int) -> list[Decimal]:
    """The instrument's whole close series, one per session of `SERIES`."""
    closes: list[Decimal] = []
    level = START_PRICE
    for session in range(len(SERIES)):
        if session:
            level *= Decimal(1) + _drift_at(instrument, session - 1)
        sign = Decimal(1) if session % 2 == 0 else Decimal(-1)
        closes.append(
            (level * (Decimal(1) + AMP * sign)).quantize(PRICE_SCALE, rounding=ROUND_HALF_UP)
        )
    return closes


async def _seed(db_session: AsyncSession) -> list[int]:
    """The whole fixture: 35 instruments x 772 bars. Returns the ids in order.

    Bars are `open == high == low == close`, so a fill at "the next open" is
    the next session's close and every price in the derivation below is one
    number per session rather than four. No entrant here carries an exit
    triple, so no high/low range is ever consulted.
    """
    ids: list[int] = []
    rows: list[dict[str, object]] = []
    for i in range(INSTRUMENT_COUNT):
        instrument = await make_instrument(
            db_session, symbol=f"R1M{i:02d}", isin=f"INER1M{i:02d}001"
        )
        ids.append(instrument.id)
        for day, close in zip(SERIES, _closes(i), strict=True):
            rows.append(
                {
                    "instrument_id": instrument.id,
                    "trade_date": day,
                    "open": close,
                    "high": close,
                    "low": close,
                    "close": close,
                    "prev_close": close,
                    "volume": int(TURNOVER_PER_DAY / close),
                    "turnover": TURNOVER_PER_DAY,
                    "source": "test",
                }
            )
    await db_session.execute(insert(CandleDaily), rows)
    await db_session.commit()
    return ids


class _Recording(Nifty200Momentum30):
    """The real entrant, recording the dates it was asked to select on.

    It overrides **nothing but** `select`, and the override delegates to the
    real one -- so `code`, `horizon`, `basket_size`, `universe_size` and, the
    point of this class, **`rebalance`** are the production class's own
    attributes, inherited rather than restated. That is what makes the
    cadence assertion a statement about `Nifty200Momentum30` and not about a
    double.
    """

    def __init__(self) -> None:
        self.calls: list[date] = []

    async def select(self, as_of: date, data: PointInTimeData) -> list[TargetPosition]:
        self.calls.append(as_of)
        return await super().select(as_of, data)


def _summary(run: BacktestRun) -> str:
    """The figures the measurement note records, in one printable block.

    Kept in the file rather than deleted after the note was written: the
    note's "before" column came from this exact function at commit e3f3d3d,
    and reproducing it means checking that commit out and running this test
    with `-s`. A reader who cannot reproduce a figure cannot check it.
    """
    counts: dict[str, int] = {}
    for fill in run.fills:
        counts[fill.reason] = counts.get(fill.reason, 0) + 1
    result = run.result
    return (
        f"\ncagr_after_costs = {result.cagr_after_costs!r}"
        f"\nturnover         = {result.turnover!r}"
        f"\ncost_drag        = {result.cost_drag!r}"
        f"\nmax_drawdown     = {result.max_drawdown!r}"
        f"\nsharpe           = {result.sharpe!r}"
        f"\nhit_rate         = {result.hit_rate!r}"
        f"\navg_win          = {result.avg_win!r}"
        f"\navg_loss         = {result.avg_loss!r}"
        f"\ntrades           = {result.trades!r}"
        f"\nfills            = {len(run.fills)}"
        f"\nby reason        = {sorted(counts.items())}"
        f"\nfinal equity     = {run.equity_curve[-1][1]}"
        f"\nbuy fills        = {sum(1 for f in run.fills if f.side == OrderSide.BUY)}"
        f"\nsell fills       = {sum(1 for f in run.fills if f.side == OrderSide.SELL)}"
        f"\ncharges paid     = {sum((f.charge for f in run.fills), Decimal(0))}"
        f"\ntraded value     = {sum((f.qty * f.price for f in run.fills), Decimal(0))}"
        f"\nper fill day     = {_per_day(run)}"
        f"\ndeclines         = {len(run.declines)}"
        f"\n  by reason      = {sorted(Counter(d.reason for d in run.declines).items())}"
        f"\n  by day         = {sorted(Counter(d.trade_date for d in run.declines).items())}"
        f"\n  held == 0      = {sum(1 for d in run.declines if d.held == 0)}"
    )


def _per_day(run: BacktestRun) -> list[tuple[date, list[tuple[str, int]]]]:
    by_day: dict[date, dict[str, int]] = {}
    for fill in run.fills:
        day = by_day.setdefault(fill.trade_date, {})
        day[fill.reason] = day.get(fill.reason, 0) + 1
    return [(day, sorted(by_day[day].items())) for day in sorted(by_day)]


def _holdings_after(run: BacktestRun, day: date) -> dict[int, Decimal]:
    """The book at the close of `day`, reconstructed from the fill list.

    `BacktestRun` exposes the curve and the fills, not the positions, so this
    is the only way a test can see how many names the entrant actually held
    -- and it is the observable that catches the second half of R1's cost:
    a book that cannot trim a winner cannot fund the entrant it is supposed
    to replace it with, so the basket quietly runs short of `basket_size`.
    """
    held: dict[int, Decimal] = {}
    for fill in run.fills:
        if fill.trade_date > day:
            break
        delta = fill.qty if fill.side == OrderSide.BUY else -fill.qty
        held[fill.instrument_id] = held.get(fill.instrument_id, Decimal(0)) + delta
    return {instrument: qty for instrument, qty in held.items() if qty > 0}


async def test_the_real_momentum_entrant_re_weights_every_basket_it_keeps(
    db_session: AsyncSession,
) -> None:
    """R1's measurement, kept as the pin on the figures it produced.

    The two headline figures are asserted as literals because
    `docs/superpowers/notes/2026-11-19-r1-measurement.md` quotes them: a
    change here should be a visible test change with a human deciding whether
    the new number is right, which is the same reason this file's siblings
    restate `backtest.py`'s constants instead of importing them. The
    no-resize column of that note, measured at commit `e3f3d3d` on this exact
    fixture, was `turnover=0.7225244033129309` and
    `cost_drag=0.001309354154967135` -- so the understatement this test's
    literals replace is **43% of turnover and 57% of cost drag**.

    **The basket-completeness assertion is the half of the finding that is
    not about cost.** Under R1 the book held 30 names after the first
    rebalance and then 29, 27 and 25: five names left at each rebalance and
    only four, three and three of their replacements could be afforded,
    because a book that cannot trim its winners has no cash to buy with. A
    `nifty200_mom30` replica holding 25 names is not a replica of a top-30
    index, and nothing in §5.4's metrics says so.
    """
    ids = await _seed(db_session)
    assert len(ids) == INSTRUMENT_COUNT
    assert len(SERIES) == TWELVE_MONTH_SESSIONS + len(WINDOW)

    entrant = _Recording()
    run = await run_simulation(db_session, entrant, start=WINDOW[0], end=WINDOW[-1], rates=RATES)
    print(_summary(run))

    # Nothing below is trustworthy unless the fixture actually traded: the
    # 253-close floor is one short of every score being `None`.
    assert entrant.calls == SEMIANNUAL_REBALANCES
    assert sorted({fill.trade_date for fill in run.fills}) == SEMIANNUAL_FILL_DAYS

    by_day = dict(_per_day(run))
    # The first rebalance enters the whole basket and re-weights nothing --
    # there is nothing held to re-weight.
    assert by_day[SEMIANNUAL_FILL_DAYS[0]] == [(FillReason.ENTRY, Nifty200Momentum30.basket_size)]
    # Every later one re-weights the names it keeps, replaces the five it
    # drops, and affords all five replacements.
    for fill_day in SEMIANNUAL_FILL_DAYS[1:]:
        counts = dict(by_day[fill_day])
        assert counts[FillReason.REMOVAL] == 5
        assert counts[FillReason.ENTRY] == 5
        assert counts[FillReason.RESIZE] >= 20

    # The basket stays complete after every rebalance. Under R1: 30, 29, 27, 25.
    for fill_day in SEMIANNUAL_FILL_DAYS:
        assert len(_holdings_after(run, fill_day)) == Nifty200Momentum30.basket_size

    # Every re-weight went through the cost model. A resize that skipped it
    # would leave turnover right and `cost_drag` silently low.
    resizes = [fill for fill in run.fills if fill.reason == FillReason.RESIZE]
    assert len(resizes) == 69
    assert all(fill.charge > 0 for fill in resizes)
    assert sum((fill.charge for fill in resizes), Decimal(0)) == Decimal("1084.53")

    assert run.result.turnover == pytest.approx(1.0334943307009332, rel=1e-9)
    assert run.result.cost_drag == pytest.approx(0.0020522603943613493, rel=1e-9)
    # Both strictly above the no-resize figures this fixture measured at
    # e3f3d3d, stated as the inequality the ruling turns on.
    assert run.result.turnover > 0.7225244033129309
    assert run.result.cost_drag > 0.001309354154967135

    # Every re-weight here is partial -- a ₹10L book never drops a name below
    # one share -- so none of them closes a round trip and the four
    # trade-shaped fields are untouched by the reversal: 15 removals, 15
    # trades, both ways. (On a small book a resize *to zero* does close one;
    # `test_a_book_too_small_for_one_share...` is where that shows.)
    assert run.result.trades == 15
    assert len([fill for fill in run.fills if fill.reason == FillReason.REMOVAL]) == 15

    # **`declines == ()` is the basket-completeness claim stated from the
    # other side, and it is the one §5.6 asks for.** Every instruction this
    # entrant issued over four rebalances was carried out: nothing was
    # refused for cash, for §5.5's limit, or for a missing bar.
    #
    # Measured on this same fixture with the re-weight disabled -- which
    # reproduces R1's turnover and cost drag to the last digit, so it is that
    # regime and not an approximation of it -- the record shows **nine
    # `CASH` declines, 1 then 3 then 5**, every one with `held == 0`. The
    # count grows because the shortfall compounds: the entrant keeps
    # re-selecting the names it could not afford, so each rebalance wants
    # five replacements plus everything it still owes. That is the
    # 30/29/27/25 decay above, and no field in `BacktestResult` said a word
    # about it.
    #
    # It is also a proof rather than a coincidence, which is why it is safe
    # to assert as an equality. At a rebalance the book re-targets to
    # `1/1.0251` = 97.551% of equity, and the cash it needs is
    # `0.97551 x equity - holdings`, which is `cash - 0.02449 x equity`: a
    # re-weighted book always has 2.449% of equity spare, and the charges on
    # the day's traded value are ~0.1% of it. Only the intra-day ordering
    # could break that, and `_net_day_orders` puts every sell before every
    # buy precisely so the day's proceeds fund the day's purchases.
    assert run.declines == ()


async def test_a_book_too_small_for_one_share_reports_a_plausible_figure_and_says_why(
    db_session: AsyncSession,
) -> None:
    """The hazard the decline record exists for, on the real entrant: **a
    figure that looks entirely healthy for a replica that held a fifth of its
    basket.**

    §5.7 gives every entrant a ₹10L portfolio and the run above holds all 30
    names on it. Run the identical entrant over the identical fixture on
    **₹30,000** and `1/30` of the book is ₹1,000 against prices starting at
    ₹1,000 and compounding upward, so at every rebalance only the handful of
    cheapest names clear one whole share: **25, 25, 27 and 26 of the 30
    selections are declined**, and the book ends each rebalance holding 5, 5,
    3 and 4 names. (This sentence said "24 of the 30 each time" through two
    rounds of corrections; the counts are neither 24 nor equal, and they are
    asserted below rather than described.)

    **Every other field reads as a working backtest**: a positive CAGR of
    ~3.08%, ten closed round trips, a curve that rises, no error and no
    warning. `BacktestResult` has no field that distinguishes this from the
    full-capital run except in magnitude, and magnitude is exactly what a
    reader cannot audit without knowing what the entrant asked for. The
    declines are the only place that is written down.

    Asserting the **count and the reason** rather than non-emptiness, and the
    per-rebalance count rather than only the total, because a single decline
    recorded once would satisfy a bare `assert run.declines`.
    """
    await _seed(db_session)

    run = await run_simulation(
        db_session,
        _Recording(),
        start=WINDOW[0],
        end=WINDOW[-1],
        rates=RATES,
        initial_cash=Decimal("30000"),
    )

    # The figure a reader would see, and would have no reason to doubt.
    assert run.result.cagr_after_costs == pytest.approx(0.030846399623294607, rel=1e-9)
    assert run.result.trades == 10
    assert run.equity_curve[-1][1] == Decimal("31937.03")

    # The record that explains it. Every decline is `BELOW_ONE_SHARE`; **96
    # carry `held == 0` and seven carry `held > 0`**, and the comment here
    # used to claim the second group was "structurally impossible" four lines
    # above the assertion that counts them. It is not: a zero target against
    # a non-zero holding sells the holding *and* records the decline, because
    # the entrant asked for a position and the book ends without one.
    #
    # **So `held > 0` does not mean "right name, wrong size" -- all seven of
    # these end flat.** `held` is the holding at the moment of the refusal,
    # and it has to be read with the reason: `BELOW_ONE_SHARE` and
    # `SUPERSEDED_BY_TRIGGER` end flat, while `CASH`, `DONT_CHASE` and
    # `NO_SIGNAL_BAR` leave the position standing at a stale size. See
    # `Decline`'s own docstring, which carried the same error.
    assert len(run.declines) == 103
    assert {decline.reason for decline in run.declines} == {DeclineReason.BELOW_ONE_SHARE}
    assert {decline.qty for decline in run.declines} == {Decimal(0)}

    # **Seven of the 103 carry `held > 0`**, and they are the half an earlier
    # version of this test missed entirely. A held name whose target falls
    # below one share is *sold* -- the fill is a `RESIZE` of the whole
    # holding -- and it is recorded here too, because the entrant asked for a
    # position and the book ends without one. Without it, the query "names
    # this entrant selected and could not hold" silently skips every name it
    # had already bought.
    assert sum(1 for decline in run.declines if decline.held > 0) == 7
    liquidations = [fill for fill in run.fills if fill.reason == FillReason.RESIZE]
    assert len(liquidations) == 7
    assert {fill.qty for fill in liquidations} == {Decimal(1)}

    # Refused at every one of the four rebalances, decided on the rebalance
    # day itself rather than at a fill. **The per-rebalance counts are not
    # uniform, and the asymmetry is the fixture being honest**: the drift
    # ladder rotates, so the names cheap enough to clear one whole share
    # differ at each rebalance. Asserting a flat 24 failed here, which is how
    # the real shape was found rather than assumed.
    per_day: dict[date, int] = {}
    for decline in run.declines:
        per_day[decline.trade_date] = per_day.get(decline.trade_date, 0) + 1
    assert per_day == {
        date(2027, 1, 4): 25,
        date(2027, 7, 1): 25,
        date(2028, 1, 3): 27,
        date(2028, 7, 3): 26,
    }
    assert sorted(per_day) == SEMIANNUAL_REBALANCES

    # **The basket is measured, not inferred.** A previous version of this
    # test computed `basket_size - declines` and reported "5 to 7 of 30".
    # That subtraction is not the holding: a name that is *not* declined may
    # still be one the book already holds at the right size (no order, no
    # decline), so the difference counts selections that cleared one share
    # rather than positions. `_holdings_after` replays the fills, which is
    # the only thing that knows.
    assert [len(_holdings_after(run, fill_day)) for fill_day in SEMIANNUAL_FILL_DAYS] == [
        5,
        5,
        3,
        4,
    ]
    assert max(len(_holdings_after(run, day)) for day in SEMIANNUAL_FILL_DAYS) < 6

    # **Seven of the ten trades are those liquidations**, so `hit_rate` is
    # mostly computed over them -- which is correct accounting and is why
    # `FillReason.RESIZE` must not be read as "partial".
    assert run.result.hit_rate == 0.7
    removals = [fill for fill in run.fills if fill.reason == FillReason.REMOVAL]
    assert len(removals) == 3
    assert run.result.trades == len(liquidations) + len(removals) == 10


async def test_the_backtester_acts_on_the_entrant_s_own_declared_cadence(
    db_session: AsyncSession,
) -> None:
    """**The composition three entrants reported as a gap and none owned.**

    `select` never reads `self.rebalance`; only `backtest.py`'s
    `_rebalance_bucket` does. M3a pinned all five buckets generically, from a
    test double's constructor argument, and `test_both_entrants_report_the_
    spec_s_identity` pins that `NIFTY200_MOM30.rebalance is SEMIANNUAL`. Both
    halves, and nothing joining them: that the dates `run_simulation` acts on
    for **this** entrant are the ones **its own** declared cadence implies.

    So this asserts the dates, and then **changes the declared cadence and
    watches them move** -- because an assertion that only ever sees one
    cadence cannot tell "the backtester read the entrant's `.rebalance`" from
    "the backtester is hard-wired semi-annual", and semi-annual is exactly the
    value `_rebalance_bucket`'s own docstring records as the flattering
    fall-through a bug once produced.

    The cadence is changed on a **fresh instance**, the idiom
    `test_momentum_entrants.py` uses for `basket_size`; the module singleton
    `NIFTY200_MOM30` is untouched, and the assertion below checks that.
    """
    await _seed(db_session)

    declared = _Recording()
    assert declared.rebalance is RebalanceSchedule.SEMIANNUAL  # inherited, not restated
    semiannual = await run_simulation(
        db_session, declared, start=WINDOW[0], end=WINDOW[-1], rates=RATES
    )
    assert declared.calls == SEMIANNUAL_REBALANCES
    assert sorted({fill.trade_date for fill in semiannual.fills}) == SEMIANNUAL_FILL_DAYS

    # The same entrant class, the same fixture, the same window -- one
    # attribute different.
    rewired = _Recording()
    rewired.rebalance = RebalanceSchedule.QUARTERLY
    quarterly = await run_simulation(
        db_session, rewired, start=WINDOW[0], end=WINDOW[-1], rates=RATES
    )
    assert rewired.calls == QUARTERLY_REBALANCES
    assert len(QUARTERLY_REBALANCES) == 2 * len(SEMIANNUAL_REBALANCES)
    # The four extra quarter-starts are dates the semi-annual run never saw.
    assert set(SEMIANNUAL_REBALANCES) < set(rewired.calls)
    assert len(quarterly.fills) > len(semiannual.fills)
    assert quarterly.result.turnover > semiannual.result.turnover

    # The singleton the Arena will register is unchanged by the instance above.
    assert NIFTY200_MOM30.rebalance is RebalanceSchedule.SEMIANNUAL
    assert Nifty200Momentum30.rebalance is RebalanceSchedule.SEMIANNUAL
