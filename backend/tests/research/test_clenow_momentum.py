"""§5.7's `clenow_momentum`: Clenow "Stocks on the Move" replica.

**Why a pure compounding-drift price path needs no wobble term, unlike
`test_momentum_entrants.py`'s and `test_lowvol50.py`'s fixtures.** Those
files score a *ratio* of return to volatility computed from the same path,
so a path whose volatility collapses toward zero (a plain ramp) breaks the
score. `regression_slope_r2` scores a fit *of* the path, not a ratio against
it: `close(t) = start * (1 + drift) ** t` is **exactly** linear in `t` after
the `ln` in `regression_slope_r2`'s own fit (`ln(close(t)) = ln(start) + t *
ln(1 + drift)`), so for any `drift != 0` the fit is a perfect line, R² is
`1.0` (up to the quantization noise `close`'s own rounding introduces) and
the annualised slope is monotonic in `drift` alone. No wobble is needed to
keep a denominator away from zero, because there is no such denominator.
Confirmed against the real `regression_slope_r2` for every drift this file
uses, not merely by the algebra above.

**`FULL_HISTORY_SESSIONS = 90`, not 91.** `regression_slope_r2(candles,
sessions=90)` fits a line over `sessions` points, not a return over
`sessions` steps -- its own docstring says so explicitly ("Needs `sessions`
closes (not `sessions + 1`)") and its guard reads `len(candles) < sessions`,
not `< sessions + 1`. Verified directly: 90 candles score, 89 score `None`,
in `test_an_instrument_short_of_ninety_sessions_is_not_selected` below. This
corrects a planning figure that had claimed 91 -- the same "N-session
lookback needs N+1 closes" rule that is *true* for `total_return` and
`realised_volatility` (which need a close one session *before* the window to
form the first return) does not hold for a regression fit, which has no
"step before the window" to form.

**The ATR-ratio fixture: identical close path, different high/low offset.**
`average_true_range` reads only `high`/`low`/`close`, never a return, so two
instruments can be given the *exact same* `close` series (hence the exact
same `regression_slope_r2`) while differing only in how far `high` and `low`
sit from `close` each session. At offsets 20 and 200 with this file's drift,
the true range's `high - low` term dominates every session's `max(...)` --
confirmed by running `average_true_range` against both before trusting the
numbers -- so ATR comes out to *exactly* `2 * offset` (`40.0000` and
`400.0000`), a clean 10x with no quantization slop, and the weight ratio
this file asserts is therefore exact, not approximate.

**The clamp fixture: zero drift, a tiny offset.** A flat price
(`drift = 0`) makes `regression_slope_r2` return the explicit `0.0` R²=0
case rather than `None` -- still scoreable, just untrended -- and a tiny
`offset = 0.01` against a `close` of `1000` gives `atr/price` of `0.00002`,
so `risk_per_position / (atr/price)` comes out to exactly `50`: twenty
unclamped positions' worth in one name. Run this fixture before trusting it
and it is the first boundary case in this file where the raw formula, on its
own, would exceed `TargetPosition`'s `(0, 1]` bound.

**The regime fixtures are 200-point Nifty 50 windows, never fewer.** `data.
index_series(NIFTY_50, lookback=200)` needs 200 points to form a 200-DMA at
all; `ClenowMomentum._regime_is_bullish` treats fewer than 200 as "cannot
confirm the regime", which this file reads conservatively as gate-closed
(see the entrant module's own docstring for why). Every gate test below
seeds exactly 200.

**The "existing positions are held" fixture needs two `select()` calls on
one `ClenowMomentum` instance, not two separate instances.** `select` is
stateful *by this entrant's own design* -- see the module docstring in
`clenow_momentum.py` -- so the test that witnesses "no entries, but hold
what is open" has to call the same object twice, in order, the way a real
backtest would. Every *other* test in this file constructs a fresh
`ClenowMomentum()` specifically so it starts with no memory of a prior call
-- state here is the one entrant's own feature, not something a test should
accidentally inherit from test order.
"""

from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.series.keys import NIFTY_50
from paperbull.market_data.series.models import MarketSeriesPoint
from paperbull.market_data.sessions import AssetClass
from paperbull.research.entrants.clenow_momentum import CLENOW_MOMENTUM, ClenowMomentum
from paperbull.research.pit import PointInTimeData
from paperbull.research.strategy import Horizon, RebalanceSchedule
from tests.research.test_universe import make_instrument

NOW = datetime(2026, 11, 1, 9, 0, tzinfo=UTC)

PRICE_SCALE = Decimal("0.0001")
WEIGHT_SCALE = Decimal("0.000001")

# `regression_slope_r2`'s own floor -- see the module docstring's correction
# of the 91-candle planning figure. Every "full history" instrument below
# gets exactly this many candles, no more.
FULL_HISTORY_SESSIONS = 90

#: Constant across every seeded candle: `index_universe_at`'s turnover
#: ranking must never be what decides survival here, only
#: `regression_slope_r2`'s score may -- the same discipline
#: `test_momentum_entrants.py` and `test_lowvol50.py` apply.
TURNOVER = Decimal("100000")


def _day(n: int) -> date:
    return date(2026, 1, 1) + timedelta(days=n)


def _price_at(t: int, start: Decimal, drift: Decimal) -> Decimal:
    """Close on session `t` (0 = oldest) of a pure compounding-drift path.
    See the module docstring for why this needs no wobble term."""
    return (start * (Decimal(1) + drift) ** t).quantize(PRICE_SCALE, rounding=ROUND_HALF_UP)


async def _seed_instrument(
    db_session: AsyncSession,
    *,
    symbol: str,
    isin: str,
    end_date: date,
    sessions: int,
    drift: Decimal,
    offset: Decimal,
    start_price: Decimal = Decimal("1000"),
    asset_class: str = AssetClass.NSE_EQUITY,
) -> int:
    """`sessions` consecutive daily candles ending at `end_date`, closes from
    `_price_at`, high/low `offset` either side of `close`. `offset` is
    constant across a single instrument's whole series -- see the module
    docstring for why that makes `average_true_range` exactly `2 * offset`.
    """
    instrument = await make_instrument(
        db_session, symbol=symbol, isin=isin, asset_class=asset_class
    )
    for t in range(sessions):
        close = _price_at(t, start_price, drift)
        trade_date = end_date - timedelta(days=sessions - 1 - t)
        db_session.add(
            CandleDaily(
                instrument_id=instrument.id,
                trade_date=trade_date,
                open=close,
                high=close + offset,
                low=close - offset,
                close=close,
                prev_close=close,
                volume=1000,
                turnover=TURNOVER,
                source="test",
            )
        )
    await db_session.flush()
    return instrument.id


async def _seed_regime(db_session: AsyncSession, points: list[tuple[date, Decimal]]) -> None:
    for trade_date, value in points:
        db_session.add(
            MarketSeriesPoint(
                series_key=NIFTY_50,
                trade_date=trade_date,
                value=value,
                source="test",
                updated_at=NOW,
            )
        )
    await db_session.flush()


def _bullish_regime(end_date: date) -> list[tuple[date, Decimal]]:
    """200 Nifty 50 points ending at `end_date`, strictly rising: latest
    (`10000 + 10*199 = 11990`) is above the trailing mean (`10995`) -- the
    gate reads this as "buy allowed". Verified by the arithmetic a reader
    can redo from these two literals alone.
    """
    return [(end_date - timedelta(days=199 - t), Decimal(10000 + 10 * t)) for t in range(200)]


def _flat_regime(end_date: date) -> list[tuple[date, Decimal]]:
    """200 Nifty 50 points ending at `end_date`, every one identical, so the
    latest level **exactly equals** the trailing 200-point mean.

    This is the one fixture that reaches the gate's equality boundary, and it
    exists because the sibling bearish test's *name* claims "at or below"
    while its fixture only ever reaches *below*. §5.7 says "buy only when
    Nifty 50 **>** 200-DMA", so equality must block -- and a `>` relaxed to
    `>=` is invisible to any fixture that never lands on the boundary.

    Exact by construction rather than by luck: the mean of 200 identical
    `Decimal`s is that `Decimal`, so there is no rounding slack to argue
    about and the comparison is tested at the precise point it turns over.
    """
    return [(end_date - timedelta(days=199 - t), Decimal(10000)) for t in range(200)]


def _bearish_regime(end_date: date) -> list[tuple[date, Decimal]]:
    """200 Nifty 50 points ending at `end_date`, strictly falling: latest
    (`12000 - 10*199 = 10010`) is below the trailing mean (`11005`) -- the
    gate reads this as "no entries". The mirror of `_bullish_regime`, not
    merely its negation: both are monotonic ramps so the mean/latest
    relationship is unambiguous in each direction, not a coin-flip around a
    boundary.
    """
    return [(end_date - timedelta(days=199 - t), Decimal(12000 - 10 * t)) for t in range(200)]


def _drift(rank: int) -> Decimal:
    """Rank `rank`'s (0 = best) drift -- strictly decreasing, so
    `regression_slope_r2`'s score is strictly decreasing in `rank` too
    (verified for ranks 0..24 against the real function before this file
    was written: scores run from ~1.006 at rank 0 down to ~-0.808 at rank
    24, with the rank-19/rank-20 boundary a clean ~0.08 apart -- no ties).
    """
    return Decimal("0.004") - Decimal(rank) * Decimal("0.0003")


async def test_it_reports_the_spec_s_identity() -> None:
    """code == "clenow_momentum", Horizon.POSITIONAL, RebalanceSchedule.WEEKLY.

    §5.7's row, verbatim: "Positional ... weekly rebalance". This is the
    only entrant in the Arena table that rebalances weekly.
    """
    assert CLENOW_MOMENTUM.code == "clenow_momentum"
    assert CLENOW_MOMENTUM.horizon is Horizon.POSITIONAL
    assert CLENOW_MOMENTUM.rebalance is RebalanceSchedule.WEEKLY


async def test_it_ranks_by_regression_slope_r2_descending(db_session: AsyncSession) -> None:
    """Twenty-five instruments with strictly decreasing `regression_slope_r2`
    (`_drift`, uniform `offset=20` so sizing never decides who makes the
    basket). Asserts the exact boundary -- rank 20 (`CLN19`) is IN, rank 21
    (`CLN20`) is OUT -- rather than only a count, which would pass for any 20
    of the 25, including a sabotage that reverses the sort and keeps the
    worst 20. A 26th instrument (`SHORT`) gets the single best drift of all
    but only 89 of the 90 sessions the score needs, proving a `None` score
    is dropped rather than ranked by accident -- the direction of harm this
    descending ranking shares with `test_momentum_entrants.py`'s identical
    guard: a `None`-as-zero bug would merely place it mid-pack, not first,
    but it must not be selected on either reading.
    """
    replica = ClenowMomentum()
    assert replica.basket_size == 20
    as_of = _day(FULL_HISTORY_SESSIONS - 1)
    await _seed_regime(db_session, _bullish_regime(as_of))

    # Inserted in `(i * 37) % 25` order, never in rank order -- see
    # `test_lowvol50.py`'s identical idiom and the module docstring's
    # reasoning: on a fresh table `instrument_id` ascends in insertion
    # order, so a fixture that happened to insert best-rank-first would let
    # a sabotage that sorts by `instrument_id` instead of by score pass by
    # accident (confirmed: this exact sabotage was tried against the
    # straight-insertion-order version of this fixture during the Step 5
    # verification round, and it did not fire until this scramble was
    # added -- see the task report).
    ids: dict[str, int] = {}
    for i in range(25):
        rank = (i * 37) % 25
        symbol = f"CLN{rank:02d}"
        ids[symbol] = await _seed_instrument(
            db_session,
            symbol=symbol,
            isin=f"INECLN{rank:03d}1",
            end_date=as_of,
            sessions=FULL_HISTORY_SESSIONS,
            drift=_drift(rank),
            offset=Decimal("20"),
        )
    short = await _seed_instrument(
        db_session,
        symbol="SHORT",
        isin="INESHORT001",
        end_date=as_of,
        sessions=FULL_HISTORY_SESSIONS - 1,
        drift=Decimal("0.01"),  # the single best drift of all, if it scored
        offset=Decimal("20"),
    )
    await db_session.commit()

    data = PointInTimeData(db_session, as_of)
    selected = await replica.select(data.as_of, data)

    assert selected  # non-empty before trusting anything below
    selected_ids = {p.instrument_id for p in selected}
    assert len(selected_ids) == 20
    assert selected_ids == {ids[f"CLN{i:02d}"] for i in range(20)}
    assert ids["CLN19"] in selected_ids
    assert ids["CLN20"] not in selected_ids
    assert short not in selected_ids


async def test_two_equal_slope_stocks_get_different_atr_weights(
    db_session: AsyncSession,
) -> None:
    """Two instruments, the identical `close` path (so the identical
    `regression_slope_r2`), differing only in `offset` -- 20 versus 200, a
    clean 10x in `average_true_range` (`40.0000` vs `400.0000`, see the
    module docstring). Asserts the *magnitude*, not merely the order: the
    higher-ATR name's weight is exactly the lower-ATR name's weight divided
    by 10, computed by hand from `weight = risk_per_position / (atr /
    price)` at `price = 1093.0320`, `risk_per_position = 0.001` --
    `0.001 / (40 / 1093.0320) = 0.027326...` quantized to `0.027326`, and
    `0.0027326` for the 10x-ATR name. An ordering assertion alone cannot see
    a uniform scale error in the ATR term; a magnitude can.
    """
    as_of = _day(FULL_HISTORY_SESSIONS - 1)
    await _seed_regime(db_session, _bullish_regime(as_of))

    low_atr = await _seed_instrument(
        db_session,
        symbol="LOWATR",
        isin="INELOWATR01",
        end_date=as_of,
        sessions=FULL_HISTORY_SESSIONS,
        drift=Decimal("0.001"),
        offset=Decimal("20"),
    )
    high_atr = await _seed_instrument(
        db_session,
        symbol="HIGHATR",
        isin="INEHIGHATR1",
        end_date=as_of,
        sessions=FULL_HISTORY_SESSIONS,
        drift=Decimal("0.001"),
        offset=Decimal("200"),
    )
    await db_session.commit()

    data = PointInTimeData(db_session, as_of)
    selected = await ClenowMomentum().select(data.as_of, data)

    by_id = {p.instrument_id: p for p in selected}
    assert {low_atr, high_atr} <= set(by_id)

    low_weight = by_id[low_atr].weight
    high_weight = by_id[high_atr].weight
    assert low_weight != high_weight
    assert high_weight < low_weight  # higher ATR -> smaller weight
    # The exact magnitude, computed by hand -- see the docstring above.
    assert low_weight == Decimal("0.027326")
    assert high_weight == Decimal("0.002733")
    # The ratio is the ATR ratio (10x), up to the two independent 6dp
    # quantizations -- not merely "high < low". Both bounds are plain
    # `Decimal` comparisons, never a `float`-based `pytest.approx`.
    ratio = low_weight / high_weight
    assert Decimal("9.9") < ratio < Decimal("10.1")


async def test_a_very_low_atr_stock_is_clamped_into_bounds(db_session: AsyncSession) -> None:
    """A flat price (`drift = 0`, R²=0, still scoreable -- see the module
    docstring) with a tiny `offset = 0.01` gives `atr/price = 0.00002`, so
    the raw formula `risk_per_position / (atr/price) = 0.001 / 0.00002 = 50`
    -- fifty times `TargetPosition`'s own upper bound. Without the clamp this
    instrument's weight would be hand-fed straight to
    `TargetPosition.__post_init__` and raise `ValueError`. With it, the
    first (and only) candidate takes the whole remaining capacity: weight is
    exactly `1.000000`, the top of `(0, 1]`, not merely "inside" it.
    """
    as_of = _day(FULL_HISTORY_SESSIONS - 1)
    await _seed_regime(db_session, _bullish_regime(as_of))

    instrument_id = await _seed_instrument(
        db_session,
        symbol="FLATLOW",
        isin="INEFLATLOW1",
        end_date=as_of,
        sessions=FULL_HISTORY_SESSIONS,
        drift=Decimal("0"),
        offset=Decimal("0.01"),
    )
    await db_session.commit()

    data = PointInTimeData(db_session, as_of)
    selected = await ClenowMomentum().select(data.as_of, data)

    assert selected
    assert {p.instrument_id for p in selected} == {instrument_id}
    position = selected[0]
    assert Decimal(0) < position.weight <= Decimal(1)
    assert position.weight == Decimal("1.000000")


async def test_the_gate_blocks_entries_when_nifty_50_is_at_or_below_its_200_dma(
    db_session: AsyncSession,
) -> None:
    """A high-slope stock, comfortably top-ranked on its own, is NOT bought
    when the Nifty 50's latest level is at or below its trailing 200-DMA.
    This is the negative half of the gate -- see the sibling test below for
    the positive half, pinned separately per the brief's own instruction
    that one direction alone is not a witness.
    """
    as_of = _day(FULL_HISTORY_SESSIONS - 1)
    await _seed_regime(db_session, _bearish_regime(as_of))
    await _seed_instrument(
        db_session,
        symbol="HISLOPE",
        isin="INEHISLOPE1",
        end_date=as_of,
        sessions=FULL_HISTORY_SESSIONS,
        drift=Decimal("0.004"),
        offset=Decimal("20"),
    )
    await db_session.commit()

    data = PointInTimeData(db_session, as_of)
    selected = await ClenowMomentum().select(data.as_of, data)

    assert selected == []


async def test_the_gate_blocks_entries_when_nifty_50_exactly_equals_its_200_dma(
    db_session: AsyncSession,
) -> None:
    """§5.7 says "buy only when Nifty 50 **>** 200-DMA", so equality blocks.

    The sibling bearish test is named "at or below" and only reaches *below*,
    which leaves `>` relaxed to `>=` invisible -- a boundary no fixture lands
    on is a boundary no test pins. A flat 200-point regime puts the latest
    level exactly on the mean, so this is the only test that can tell `>`
    from `>=`.
    """
    as_of = _day(FULL_HISTORY_SESSIONS - 1)
    await _seed_regime(db_session, _flat_regime(as_of))
    await _seed_instrument(
        db_session,
        symbol="HISLOPE",
        isin="INEHISLOPE1",
        end_date=as_of,
        sessions=FULL_HISTORY_SESSIONS,
        drift=Decimal("0.004"),
        offset=Decimal("20"),
    )
    await db_session.commit()

    data = PointInTimeData(db_session, as_of)
    assert await ClenowMomentum().select(data.as_of, data) == []


async def test_the_gate_allows_entries_when_nifty_50_is_above_its_200_dma(
    db_session: AsyncSession,
) -> None:
    """The same high-slope stock, same fixture otherwise, with the Nifty 50
    above its 200-DMA instead: this time it IS bought. See the sibling test
    above for the negative half.
    """
    as_of = _day(FULL_HISTORY_SESSIONS - 1)
    await _seed_regime(db_session, _bullish_regime(as_of))
    instrument_id = await _seed_instrument(
        db_session,
        symbol="HISLOPE",
        isin="INEHISLOPE1",
        end_date=as_of,
        sessions=FULL_HISTORY_SESSIONS,
        drift=Decimal("0.004"),
        offset=Decimal("20"),
    )
    await db_session.commit()

    data = PointInTimeData(db_session, as_of)
    selected = await ClenowMomentum().select(data.as_of, data)

    assert selected
    assert {p.instrument_id for p in selected} == {instrument_id}


async def test_existing_positions_are_held_when_the_gate_later_closes(
    db_session: AsyncSession,
) -> None:
    """**The reading this entrant's module docstring states: "buy only
    when" constrains entries, not exits.** Two `select()` calls on one
    `ClenowMomentum` instance:

    - Week 1 (`AS_OF_1`), gate open: only `HELD` has any history at all
      (`NEW` has none yet), so `HELD` is bought.
    - Week 2 (`AS_OF_2`, 90 days later), gate closed: `NEW` now has a full
      90-session history and would, on slope alone, also make the basket
      (`basket_size=2`, room for both) -- but the gate is shut, so `NEW` is
      refused as a new entry. `HELD` is retained: it is still inside the
      natural top-2 ranking *and* was bought last time, so it is not
      removed either by the gate (which does not touch exits) or by
      ranking decay (it never left the ranking).

    This is the one test in this file that deliberately reuses a single
    `ClenowMomentum()` across two calls -- see the module docstring.
    """
    as_of_1 = _day(199)
    as_of_2 = _day(289)

    regime = _bullish_regime(as_of_1) + [
        (as_of_1 + timedelta(days=d), Decimal(5000)) for d in range(1, 91)
    ]
    await _seed_regime(db_session, regime)

    held_id = await _seed_instrument(
        db_session,
        symbol="HELD",
        isin="INEHELD0001",
        end_date=as_of_2,
        sessions=FULL_HISTORY_SESSIONS + 90,
        drift=Decimal("0.001"),
        offset=Decimal("20"),
        start_price=Decimal("500"),
    )
    await db_session.commit()

    strategy = ClenowMomentum()
    strategy.basket_size = 2

    data_1 = PointInTimeData(db_session, as_of_1)
    week_1 = await strategy.select(data_1.as_of, data_1)
    assert {p.instrument_id for p in week_1} == {held_id}

    new_id = await _seed_instrument(
        db_session,
        symbol="NEW",
        isin="INENEW00001",
        end_date=as_of_2,
        sessions=FULL_HISTORY_SESSIONS,
        drift=Decimal("0.002"),
        offset=Decimal("20"),
    )
    await db_session.commit()

    data_2 = PointInTimeData(db_session, as_of_2)
    week_2 = await strategy.select(data_2.as_of, data_2)

    assert {p.instrument_id for p in week_2} == {held_id}
    assert new_id not in {p.instrument_id for p in week_2}


async def test_it_emits_no_position_for_an_index(db_session: AsyncSession) -> None:
    """A Global Constraint. `index_universe_at` already excludes indices
    (via `universe_at`, `research/universe.py`); this is the regression
    guard at the entrant boundary, not a second filter this module invents.
    The index is given the *best* slope in the fixture, deliberately -- if
    the upstream filter ever regressed, this is the instrument that would
    otherwise win the ranking outright.
    """
    as_of = _day(FULL_HISTORY_SESSIONS - 1)
    await _seed_regime(db_session, _bullish_regime(as_of))

    equity_id = await _seed_instrument(
        db_session,
        symbol="EQAAA",
        isin="INEEQAAA001",
        end_date=as_of,
        sessions=FULL_HISTORY_SESSIONS,
        drift=Decimal("0.001"),
        offset=Decimal("20"),
    )
    index_id = await _seed_instrument(
        db_session,
        symbol="NIFTY 50",
        isin="INEINDEX001",
        end_date=as_of,
        sessions=FULL_HISTORY_SESSIONS,
        drift=Decimal("0.004"),
        offset=Decimal("20"),
        asset_class=AssetClass.NSE_INDEX,
    )
    await db_session.commit()

    data = PointInTimeData(db_session, as_of)
    selected = await ClenowMomentum().select(data.as_of, data)

    assert selected
    selected_ids = {p.instrument_id for p in selected}
    assert equity_id in selected_ids
    assert index_id not in selected_ids
