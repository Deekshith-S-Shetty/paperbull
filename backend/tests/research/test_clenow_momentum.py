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

**The regime fixtures are 200-point Nifty 50 windows, with one deliberate
exception.** `data.index_series(NIFTY_50, lookback=200)` needs 200 points to
form a 200-DMA at all; `ClenowMomentum._regime_is_bullish` treats fewer than
200 as "cannot confirm the regime", which this file reads conservatively as
gate-closed (see the entrant module's own docstring for why). Every gate test
seeds exactly 200 except `test_fewer_than_200_index_points_keep_the_gate_shut`,
which straddles that floor at 199/200 -- until it was added, the floor's
`return False` could be flipped to `return True` with the suite green (M3c
whole-branch review, M3).

**The book is an input (M3e R-B).** `select` reads what is held from
`data.held` and keeps no state, so every direct call here passes the book it
means -- `held=frozenset()` for an empty one -- and `None` raises
(`test_select_without_the_book_raises`). The "existing positions are held"
test therefore asks one rebalance date twice, with and without the book,
on fresh instances; the old version had to call one instance twice in order,
because the book was the instance's memory of its own last answer.
"""

from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.series.keys import NIFTY_50
from paperbull.market_data.series.models import MarketSeriesPoint
from paperbull.market_data.sessions import AssetClass
from paperbull.research.backtest import DeclineReason, run_simulation
from paperbull.research.entrants.clenow_momentum import CLENOW_MOMENTUM, ClenowMomentum
from paperbull.research.pit import PointInTimeData
from paperbull.research.strategy import Horizon, RebalanceSchedule
from tests.research.test_backtest import RATES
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

    data = PointInTimeData(db_session, as_of, held=frozenset())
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

    data = PointInTimeData(db_session, as_of, held=frozenset())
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

    data = PointInTimeData(db_session, as_of, held=frozenset())
    selected = await ClenowMomentum().select(data.as_of, data)

    assert selected
    assert {p.instrument_id for p in selected} == {instrument_id}
    position = selected[0]
    assert Decimal(0) < position.weight <= Decimal(1)
    assert position.weight == Decimal("1.000000")


async def test_capacity_runs_out_across_several_names_and_the_last_admitted_is_clamped(
    db_session: AsyncSession,
) -> None:
    """**The sum-to-at-most-1 half of the greedy fill, which had no witness
    (M3c whole-branch review, M2).** The only other clamp fixture has one
    name, where the remaining capacity is 1, so clamping to "what remains"
    and clamping to 1 were the same number and either could stand in for
    the other with the suite green.

    Five names, ranked by slope (`drift` 0.0005 down to 0.0001), every one
    with `offset = 1.5`, so ATR is exactly `3.0000` (the true range's
    `high - low` term dominates: the day-to-day close moves at most ~0.52).
    Raw weight `0.001 / (3 / close)` is about 0.34 each, so three of them
    already ask for more than the whole book. By hand, at the 90th close of
    each path:

    | rank | close | raw weight | weight |
    |---|---|---|---|
    | 1 | 1045.4933 | 0.348498 | 0.348498 |
    | 2 | 1036.2339 | 0.345411 | 0.345411 |
    | 3 | 1027.0555 | 0.342352 | **0.306091** -- clamped to `1 - 0.693909` |
    | 4 | 1017.9576 | 0.339319 | cut: no capacity left |
    | 5 | 1008.9393 | 0.336313 | cut |

    So the weights sum to exactly 1, the third name is the one clamped and
    the two lowest-ranked are the ones cut. Clamping to 1 instead of to the
    remainder gives the third name 0.342352 and a sum of 1.036261. The names
    are inserted lowest rank first, so `instrument_id` order is the reverse
    of rank order and an id-ordered fill would cut the wrong names.
    """
    as_of = _day(FULL_HISTORY_SESSIONS - 1)
    await _seed_regime(db_session, _bullish_regime(as_of))

    drifts = ["0.0005", "0.0004", "0.0003", "0.0002", "0.0001"]
    ids: dict[int, int] = {}
    for rank in reversed(range(5)):
        ids[rank] = await _seed_instrument(
            db_session,
            symbol=f"CAP{rank}",
            isin=f"INECAP{rank:04d}1",
            end_date=as_of,
            sessions=FULL_HISTORY_SESSIONS,
            drift=Decimal(drifts[rank]),
            offset=Decimal("1.5"),
        )
    await db_session.commit()

    data = PointInTimeData(db_session, as_of, held=frozenset())
    selected = await ClenowMomentum().select(data.as_of, data)

    weights = {p.instrument_id: p.weight for p in selected}
    assert weights == {
        ids[0]: Decimal("0.348498"),
        ids[1]: Decimal("0.345411"),
        ids[2]: Decimal("0.306091"),
    }
    assert sum(weights.values(), Decimal(0)) == Decimal("1.000000")


@pytest.mark.parametrize(("points", "bought"), [(199, False), (200, True)])
async def test_fewer_than_200_index_points_keep_the_gate_shut(
    db_session: AsyncSession, points: int, bought: bool
) -> None:
    """**The "insufficient data means gate shut" floor, straddled (M3c
    whole-branch review, M3).** Every other gate fixture seeds exactly 200
    points, so the `len(series) < 200` branch never ran and flipping its
    `return False` to `return True` left the suite green.

    Both cases are the same strictly rising ramp, the last `points` of
    `_bullish_regime` -- latest above the mean in either -- so the only
    difference is the count. At 200 the gate opens and the name is bought;
    at 199 the 200-DMA cannot be formed, the gate stays shut and nothing is.
    This matters beyond the boundary: every backtest whose index history
    starts inside its window spends its first ~200 sessions on this branch.
    """
    as_of = _day(FULL_HISTORY_SESSIONS - 1)
    await _seed_regime(db_session, _bullish_regime(as_of)[200 - points :])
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

    data = PointInTimeData(db_session, as_of, held=frozenset())
    selected = {p.instrument_id for p in await ClenowMomentum().select(data.as_of, data)}

    assert selected == ({instrument_id} if bought else set())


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

    data = PointInTimeData(db_session, as_of, held=frozenset())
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

    data = PointInTimeData(db_session, as_of, held=frozenset())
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

    data = PointInTimeData(db_session, as_of, held=frozenset())
    selected = await ClenowMomentum().select(data.as_of, data)

    assert selected
    assert {p.instrument_id for p in selected} == {instrument_id}


async def test_existing_positions_are_held_when_the_gate_later_closes(
    db_session: AsyncSession,
) -> None:
    """**The reading this entrant's module docstring states: "buy only
    when" constrains entries, not exits.**

    - Week 1 (`AS_OF_1`), gate open: only `HELD` has any history at all
      (`NEW` has none yet), so `HELD` is bought.
    - Week 2 (`AS_OF_2`, 90 days later), gate closed: `NEW` now has a full
      90-session history and would, on slope alone, also make the basket
      (`basket_size=2`, room for both) -- but the gate is shut, so `NEW` is
      refused as a new entry. `HELD` is retained: it is still inside the
      natural top-2 ranking *and* the book holds it, so it is not removed
      either by the gate (which does not touch exits) or by ranking decay
      (it never left the ranking).

    **Since M3e the book comes from `data.held`, not from the instance.**
    Week 2 is asked twice, on two fresh instances: with the book holding
    `HELD` it keeps `HELD`; with an empty book it buys nothing. The only
    input that differs is `held`, so the gate reads the book and nothing
    else.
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

    def two_names() -> ClenowMomentum:
        strategy = ClenowMomentum()
        strategy.basket_size = 2
        return strategy

    data_1 = PointInTimeData(db_session, as_of_1, held=frozenset())
    week_1 = await two_names().select(data_1.as_of, data_1)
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

    data_2 = PointInTimeData(db_session, as_of_2, held=frozenset({held_id}))
    week_2 = await two_names().select(data_2.as_of, data_2)

    assert {p.instrument_id for p in week_2} == {held_id}
    assert new_id not in {p.instrument_id for p in week_2}

    flat = PointInTimeData(db_session, as_of_2, held=frozenset())
    assert await two_names().select(flat.as_of, flat) == []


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

    data = PointInTimeData(db_session, as_of, held=frozenset())
    selected = await ClenowMomentum().select(data.as_of, data)

    assert selected
    selected_ids = {p.instrument_id for p in selected}
    assert equity_id in selected_ids
    assert index_id not in selected_ids


def _weekdays(first: date, count: int) -> list[date]:
    days: list[date] = []
    day = first
    while len(days) < count:
        if day.weekday() < 5:
            days.append(day)
        day += timedelta(days=1)
    return days


async def _seed_a_refused_entry(db_session: AsyncSession) -> tuple[int, list[date]]:
    """One name, weekly buckets, the gate open on the first rebalance and shut
    on the second, and the first week's entry refused at the open.

    - Mon 2026-06-01, rebalance, gate open (200 rising Nifty points end
      here): AAA is selected;
    - Tue 06-02: AAA opens 3% above Monday's close, over §5.5's +2% cap:
      declined `DONT_CHASE`, `held == 0`;
    - Mon 06-08, rebalance, gate shut (five Nifty points at 5,000 since):
      AAA is still the only ranked name;
    - Tue 06-09: the day M3c bought it.

    Returns AAA's id and the ten-weekday window 06-01 .. 06-12.
    """
    window = _weekdays(date(2026, 6, 1), 10)
    assert (window[0], window[1], window[5], window[6]) == (
        date(2026, 6, 1),
        date(2026, 6, 2),
        date(2026, 6, 8),
        date(2026, 6, 9),
    )
    gap_day = window[1]
    history = [d for d in _weekdays(date(2026, 1, 1), 200) if d < window[0]][
        -(FULL_HISTORY_SESSIONS - 1) :
    ]
    days = history + window
    assert days.index(window[0]) == FULL_HISTORY_SESSIONS - 1  # 90 candles at the first rebalance

    regime = [
        (window[0] - timedelta(days=199 - t), Decimal(10000 + 10 * t)) for t in range(200)
    ] + [(d, Decimal(5000)) for d in window[1:]]
    await _seed_regime(db_session, regime)

    instrument = await make_instrument(db_session, symbol="AAA", isin="INEAAA00001")
    offset = Decimal("20")
    for t, day in enumerate(days):
        close = _price_at(t, Decimal("1000"), Decimal("0.001"))
        open_ = close
        if day == gap_day:
            open_ = (
                _price_at(t - 1, Decimal("1000"), Decimal("0.001")) * Decimal("1.03")
            ).quantize(PRICE_SCALE, rounding=ROUND_HALF_UP)
        db_session.add(
            CandleDaily(
                instrument_id=instrument.id,
                trade_date=day,
                open=open_,
                high=max(open_, close) + offset,
                low=close - offset,
                close=close,
                prev_close=close,
                volume=1000,
                turnover=TURNOVER,
                source="test",
            )
        )
    await db_session.commit()
    return instrument.id, window


async def test_a_refused_entry_is_not_bought_after_the_gate_shuts(
    db_session: AsyncSession,
) -> None:
    """**M3c Ruling 57, fixed by M3e Task 1 (R-B), and this test is its
    inversion.** It was `test_known_limitation_a_refused_entry_is_bought_
    after_the_gate_shuts`, which pinned an `ENTRY` on 2026-06-09 with the
    gate shut.

    `self._held` recorded what `select` *returned*, so a name whose
    gate-open entry was refused (`DONT_CHASE` here, the realistic trigger:
    momentum names gap up at the open) passed the "already held" filter once
    the gate shut, and the backtester bought it. `select` now reads the book
    from `data.held`, which the backtester fills with what *filled*: on
    06-08 the book is empty, so with the gate shut nothing is selected and
    nothing is bought.

    Two direct calls on 06-08 show the gate is shut there rather than
    assumed, and that it reads the book: with an empty book AAA is refused,
    with AAA in the book it is kept.
    """
    aaa, window = await _seed_a_refused_entry(db_session)
    gap_day, rebalance_2 = window[1], window[5]

    empty = PointInTimeData(db_session, rebalance_2, held=frozenset())
    assert await ClenowMomentum().select(empty.as_of, empty) == []
    holding = PointInTimeData(db_session, rebalance_2, held=frozenset({aaa}))
    assert [p.instrument_id for p in await ClenowMomentum().select(holding.as_of, holding)] == [aaa]

    run = await run_simulation(
        db_session, ClenowMomentum(), start=window[0], end=window[-1], rates=RATES
    )

    assert [(d.trade_date, d.instrument_id, d.reason, d.held) for d in run.declines] == [
        (gap_day, aaa, DeclineReason.DONT_CHASE, Decimal(0))
    ]
    assert run.fills == ()


async def test_select_without_the_book_raises(db_session: AsyncSession) -> None:
    """`held is None` means the caller gave no book, and this entrant cannot
    tell "nothing held" from "not told": with the gate shut, an empty book
    liquidates everything. So it refuses rather than guess (M3e R-B). The
    plan's trap: a `frozenset()` default would make this silent."""
    as_of = _day(FULL_HISTORY_SESSIONS - 1)
    await _seed_regime(db_session, _bullish_regime(as_of))
    await db_session.commit()

    data = PointInTimeData(db_session, as_of)
    with pytest.raises(ValueError, match="held"):
        await ClenowMomentum().select(data.as_of, data)
    with pytest.raises(ValueError, match="held"):
        await CLENOW_MOMENTUM.select(data.as_of, data)


async def test_two_calls_with_one_accessor_are_identical_and_leave_no_state(
    db_session: AsyncSession,
) -> None:
    """**M3c Ruling 31 closed: the entrant is stateless.** Two calls with the
    same `PointInTimeData` give the same basket, and `vars(instance)` is the
    same before and after, so nothing a call does can reach the next one. The
    gate is shut and the book holds one of two ranked names, the state the
    old `self._held` used to answer."""
    as_of = _day(FULL_HISTORY_SESSIONS - 1)
    await _seed_regime(db_session, _bearish_regime(as_of))
    kept = await _seed_instrument(
        db_session,
        symbol="KEPT",
        isin="INEKEPT0001",
        end_date=as_of,
        sessions=FULL_HISTORY_SESSIONS,
        drift=Decimal("0.002"),
        offset=Decimal("20"),
    )
    await _seed_instrument(
        db_session,
        symbol="REFUSED",
        isin="INEREFUSED1",
        end_date=as_of,
        sessions=FULL_HISTORY_SESSIONS,
        drift=Decimal("0.004"),
        offset=Decimal("20"),
    )
    await db_session.commit()

    strategy = ClenowMomentum()
    before = dict(vars(strategy))
    data = PointInTimeData(db_session, as_of, held=frozenset({kept}))
    first = await strategy.select(data.as_of, data)
    second = await strategy.select(data.as_of, data)

    assert [p.instrument_id for p in first] == [kept]
    assert second == first
    assert vars(strategy) == before


async def test_interleaved_runs_on_one_instance_give_identical_results(
    db_session: AsyncSession,
) -> None:
    """**The singleton is now safe to share (Ruling 31's risk, gone).** One
    instance -- the shipped `CLENOW_MOMENTUM` itself -- runs the late window
    (06-08 ..), then the whole window, then the late window again. The two
    late runs must agree fill for fill, decline for decline and on every
    equity point.

    The fixture is the one that made the old state visible: the whole
    window's last `select` (06-08, gate shut) used to leave AAA in
    `self._held`, so the second late run would have bought AAA on 06-09
    where the first, starting fresh, bought nothing.
    """
    _aaa, window = await _seed_a_refused_entry(db_session)
    late = window[5]

    async def run(start: date) -> tuple[object, ...]:
        result = await run_simulation(
            db_session, CLENOW_MOMENTUM, start=start, end=window[-1], rates=RATES
        )
        return (result.fills, result.declines, result.equity_curve, result.result)

    first = await run(late)
    whole = await run(window[0])
    second = await run(late)

    assert whole[1] != ()  # the whole window did run the refused entry
    assert second == first
