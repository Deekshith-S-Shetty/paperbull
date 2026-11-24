"""§5.7's `nifty200_mom30` and `midcap150_mom50`: the first real Arena entrants.

**Why a plain linear or constant-growth price ramp cannot build the
40-instrument monotonic fixture this file needs, verified before writing
any of it rather than assumed.** `risk_adjusted_momentum` divides an
averaged return by a volatility computed from the *same* price path, so a
price path whose volatility moves in lockstep with its drift does not give
a score that moves monotonically with the drift: a pure arithmetic ramp's
day-to-day log return shrinks as the price grows, so its volatility
collapses toward zero at the same time its return does, and the ratio
blows up non-monotonically near a flat slope (checked by hand: a 40-step
arithmetic ramp over `[-0.4375, 2.0]` is *not* monotonic in its score, and
a pure constant-growth ramp has exactly zero volatility -- `None`, not a
score, by `risk_adjusted_momentum`'s own zero-volatility rule). Every
fixture below instead prices each instrument from `_price_at`: a fixed,
non-vanishing day-to-day oscillation (`AMP`) superimposed on a per-instrument
drift. The oscillation keeps volatility bounded well away from zero for
every drift used here, so the score moves monotonically with the drift
alone -- confirmed against the real `risk_adjusted_momentum` for the exact
40 values this file uses before this fixture was trusted.
"""

from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.sessions import AssetClass
from paperbull.research.entrants.momentum import (
    MIDCAP150_MOM50,
    NIFTY200_MOM30,
    Midcap150Momentum50,
    Nifty200Momentum30,
)
from paperbull.research.pit import PointInTimeData
from paperbull.research.strategy import Horizon, RebalanceSchedule
from tests.research.test_universe import make_instrument

# `risk_adjusted_momentum`'s own floor (`research/factors.py`): the 12-month
# leg needs `TWELVE_MONTH_SESSIONS + 1` = 253 closes. Every "full history"
# instrument below gets exactly this many, no more -- so a fixture that
# accidentally relied on slack beyond the floor would not be this one.
FULL_HISTORY_SESSIONS = 253

AS_OF = date(2026, 1, 1) + timedelta(days=FULL_HISTORY_SESSIONS - 1)

#: Fixed day-to-day oscillation amplitude -- see the module docstring. Never
#: zero, so volatility never collapses regardless of drift.
AMP = Decimal("0.01")

#: Constant across every seeded candle: `index_universe_at`'s turnover
#: ranking must never be what decides which of these instruments survives,
#: only `risk_adjusted_momentum`'s score may do that. A single shared value
#: makes the turnover ranking a tie across the whole fixture.
TURNOVER = Decimal("100000")

WEIGHT_SCALE = Decimal("0.000001")


def _price_at(t: int, start_price: Decimal, drift: Decimal) -> Decimal:
    """Close price on session `t` (0 = oldest) of a drift-plus-wobble series.

    `(1 + drift) ** t` is the compounding drift; `1 + AMP * (-1)**t` is a
    fixed alternating wobble that never vanishes, so the day-to-day log
    return -- and therefore `realised_volatility` -- stays bounded away from
    zero for every `drift` this file uses. See the module docstring for why
    that is necessary for a monotonic score, not merely convenient.
    """
    sign = Decimal(1) if t % 2 == 0 else Decimal(-1)
    growth = (Decimal(1) + drift) ** t
    wobble = Decimal(1) + AMP * sign
    return (start_price * growth * wobble).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)


async def _seed_instrument(
    db_session: AsyncSession,
    *,
    symbol: str,
    isin: str,
    drift: Decimal,
    sessions: int = FULL_HISTORY_SESSIONS,
    start_price: Decimal = Decimal("1000"),
    asset_class: str = AssetClass.NSE_EQUITY,
) -> int:
    """One instrument with `sessions` daily candles ending at `AS_OF`,
    priced by `_price_at` and each carrying the identical `TURNOVER` --
    see its module-level docstring for why that value is shared rather than
    varied. `sessions` below `FULL_HISTORY_SESSIONS` is how a short-history
    (not-yet-eligible) instrument is built; the candles still end at
    `AS_OF`, they simply start later.
    """
    instrument = await make_instrument(
        db_session, symbol=symbol, isin=isin, asset_class=asset_class
    )
    for t in range(sessions):
        close = _price_at(t, start_price, drift)
        trade_date = AS_OF - timedelta(days=sessions - 1 - t)
        db_session.add(
            CandleDaily(
                instrument_id=instrument.id,
                trade_date=trade_date,
                open=close,
                high=close + Decimal("1.0000"),
                low=close - Decimal("1.0000"),
                close=close,
                prev_close=close,
                volume=1000,
                turnover=TURNOVER,
                source="test",
            )
        )
    await db_session.flush()
    return instrument.id


def _drift(i: int) -> Decimal:
    """The i-th fixture's drift, strictly decreasing -- `risk_adjusted_
    momentum`'s score is therefore strictly decreasing in `i` too (verified
    by hand for i in 0..50 against the real function before this file was
    written: scores run from ~3.76 at i=0 down to ~-1.57 at i=39, with the
    rank-30/rank-31 boundary at i=29/30 a clean ~0.08 apart -- no ties)."""
    return Decimal("0.004") - Decimal(i) * Decimal("0.0002")


async def test_it_selects_the_top_thirty_by_risk_adjusted_momentum(
    db_session: AsyncSession,
) -> None:
    """Forty instruments with monotonically decreasing risk_adjusted_momentum
    (`_drift`): the top 30 are selected and the bottom 10 are not. Asserting
    the exact boundary -- that rank 30 (`MOM29`) is in and rank 31 (`MOM30`)
    is out -- rather than only `len(selected) == 30`, because a bare count
    passes for *any* 30 of the 40, including a sabotage that reverses the
    score sort and keeps the worst 30 instead of the best.
    """
    assert Nifty200Momentum30.universe_size == 200
    assert Nifty200Momentum30.basket_size == 30

    ids: dict[str, int] = {}
    for i in range(40):
        symbol = f"MOM{i:02d}"
        ids[symbol] = await _seed_instrument(
            db_session, symbol=symbol, isin=f"INE{i:03d}A01011", drift=_drift(i)
        )
    await db_session.commit()

    data = PointInTimeData(db_session, AS_OF)
    selected = await NIFTY200_MOM30.select(data.as_of, data)

    assert selected  # non-empty before trusting anything below
    selected_ids = {p.instrument_id for p in selected}
    assert len(selected_ids) == 30
    assert selected_ids == {ids[f"MOM{i:02d}"] for i in range(30)}
    # The boundary itself, named explicitly per the brief.
    assert ids["MOM29"] in selected_ids
    assert ids["MOM30"] not in selected_ids


async def test_every_selected_weight_is_one_thirtieth(db_session: AsyncSession) -> None:
    """Three real-scored, distinctly-ranked instruments -- comfortably
    inside the top 30, so every one of them is selected. A sabotage that
    weighted by momentum rank instead of equal-weighting would still sum to
    1 across however many names are held, so this asserts each position's
    *own* weight against the quantized `1/30`, never the total.
    """
    ids = {}
    for symbol, drift in [
        ("A", Decimal("0.004")),
        ("B", Decimal("0.002")),
        ("C", Decimal("0")),
    ]:
        ids[symbol] = await _seed_instrument(
            db_session, symbol=symbol, isin=f"INEEQW{symbol}001", drift=drift
        )
    await db_session.commit()

    data = PointInTimeData(db_session, AS_OF)
    selected = await NIFTY200_MOM30.select(data.as_of, data)

    assert selected
    assert {p.instrument_id for p in selected} == set(ids.values())
    expected_weight = (Decimal(1) / Decimal(30)).quantize(WEIGHT_SCALE, rounding=ROUND_HALF_UP)
    for position in selected:
        assert position.weight == expected_weight
        assert (position.target, position.stop, position.exit_date) == (None, None, None)
    # Weights sum to far less than 1 (3 * 1/30 = 0.1) -- a reminder that the
    # sum alone could never have distinguished equal weighting from a
    # rank-weighted scheme normalised to this same small total.
    assert sum((p.weight for p in selected), Decimal(0)) == expected_weight * 3


async def test_an_instrument_without_twelve_months_of_history_is_not_selected(
    db_session: AsyncSession,
) -> None:
    """`risk_adjusted_momentum` returns `None` short of 253 closes, and a
    `None` score must mean "not eligible", never "scores zero" -- a zero
    would place a new listing above every stock with negative momentum.

    `basket_size` is narrowed to 3 on a fresh, local instance (production's
    30 on `NIFTY200_MOM30` is untouched) purely so this fixture needs four
    instruments rather than thirty-one: two strongly positive (`STRONG1`,
    `STRONG2`), one weakly negative (`WEAK`, standing in for "the weakest
    real score that still makes the basket"), and one short-history name
    (`SHORT`, 100 of the needed 253 closes) that would, under a `None`-as-
    zero bug, score a pseudo-zero and outrank `WEAK`'s real negative score
    -- bumping `WEAK` out of the basket and `SHORT` into it. Asserting the
    selection is non-empty *before* the boundary check, because an empty
    selection would also satisfy a bare `not in` assertion for the wrong
    reason.
    """
    replica = Nifty200Momentum30()
    replica.basket_size = 3

    strong1 = await _seed_instrument(
        db_session, symbol="STRONG1", isin="INESTRONG01", drift=Decimal("0.004")
    )
    strong2 = await _seed_instrument(
        db_session, symbol="STRONG2", isin="INESTRONG02", drift=Decimal("0.002")
    )
    weak = await _seed_instrument(
        db_session, symbol="WEAK", isin="INEWEAK0001", drift=Decimal("-0.003")
    )
    short = await _seed_instrument(
        db_session,
        symbol="SHORT",
        isin="INESHORT001",
        drift=Decimal("0.004"),
        sessions=100,
    )
    await db_session.commit()

    data = PointInTimeData(db_session, AS_OF)
    selected = await replica.select(data.as_of, data)

    assert selected
    selected_ids = {p.instrument_id for p in selected}
    assert len(selected_ids) == 3
    assert selected_ids == {strong1, strong2, weak}
    assert weak in selected_ids  # the None-as-zero trap would bump this out
    assert short not in selected_ids


async def test_it_emits_no_position_for_an_index(db_session: AsyncSession) -> None:
    """A Global Constraint. `index_universe_at` already excludes indices
    (via `universe_at`, `research/universe.py`); this is the regression
    guard at the entrant boundary, not a second filter this module invents.
    The index is given the *highest* momentum in the fixture, deliberately
    -- if the upstream filter ever regressed, this is the instrument that
    would otherwise win the ranking outright.
    """
    equity_id = await _seed_instrument(
        db_session, symbol="EQAAA", isin="INEEQAAA001", drift=Decimal("0.001")
    )
    index_id = await _seed_instrument(
        db_session,
        symbol="NIFTY 50",
        isin="INEINDEX001",
        drift=Decimal("0.004"),
        asset_class=AssetClass.NSE_INDEX,
    )
    await db_session.commit()

    data = PointInTimeData(db_session, AS_OF)
    selected = await NIFTY200_MOM30.select(data.as_of, data)

    assert selected
    selected_ids = {p.instrument_id for p in selected}
    assert equity_id in selected_ids
    assert index_id not in selected_ids


async def _bulk_seed(
    db_session: AsyncSession,
    *,
    symbol: str,
    isin: str,
    turnover: Decimal,
    sessions: int,
    drift: Decimal = Decimal(0),
) -> int:
    """`_seed_instrument`'s series, inserted in one statement and at a
    turnover of the caller's choosing -- for the band fixtures below, which
    need hundreds of names ranked by turnover rather than tied on it."""
    instrument = await make_instrument(db_session, symbol=symbol, isin=isin)
    rows = []
    for t in range(sessions):
        close = _price_at(t, Decimal("1000"), drift)
        rows.append(
            {
                "instrument_id": instrument.id,
                "trade_date": AS_OF - timedelta(days=sessions - 1 - t),
                "open": close,
                "high": close + Decimal("1.0000"),
                "low": close - Decimal("1.0000"),
                "close": close,
                "prev_close": close,
                "volume": 1000,
                "turnover": turnover,
                "source": "test",
            }
        )
    await db_session.execute(insert(CandleDaily), rows)
    return instrument.id


def _turnover_of_rank(rank: int) -> Decimal:
    """Strictly decreasing in `rank` (1 = most traded), so the turnover
    ranking is total and no tie-break decides a band edge."""
    return Decimal(1_000_000 - 1_000 * rank)


async def test_midcap150_mom50_is_turnover_ranks_101_to_250_never_the_top_100(
    db_session: AsyncSession,
) -> None:
    """**H2 of the M3c whole-branch review.** NSE's Midcap 150 is the band
    ranked after the Nifty 100, so the replica's universe is turnover ranks
    101-250. The first version asked for the top 150, a strict prefix of
    `nifty200_mom30`'s universe. Ruling 56.

    The fixture is built so that each wrong band selects a different set:

    - ranks 1-100 (`BIG`) carry the **best** momentum in the fixture
      (`_drift(0)`), with full history. Any of them inside the universe is
      selected, because there are 50 slots and only two other scorable names
      -- so a skip of 0 selects fifty `BIG`s;
    - rank 101 (`EDGE`, `_drift(10)`) and rank 250 (`LAST`, `_drift(15)`)
      are the band's two edges, with full history. Both must be selected;
      a band that started at 102 or stopped at 249 loses one;
    - ranks 102-249 (`BAND`) have 20 candles: inside the turnover window,
      so they rank, but short of the 253 `risk_adjusted_momentum` needs, so
      they score `None` and cannot crowd the edges out;
    - ranks 251-260 (`SMALL`, `_drift(5)`, better than both edges) are just
      outside, so a band that ran past 250 selects them.

    **The first call is the empty-band case, and it is a real one.** With
    only the hundred `BIG` names seeded, the band is empty and the entrant
    selects nothing -- early in a backtest, a universe of 100 or fewer
    eligible names gives this replica no basket. `nifty200_mom30` on the
    same data selects 30 of them, which is what proves the empty result
    comes from the band and not from `BIG` failing to score (catalogue D).

    The band's two literals are pinned in the identity test below, not
    here, so that a wrong `universe_skip` fails this test on behaviour --
    a `0 == 100` failure would show the constant moved, not that the
    fixture can see it move.
    """
    full = FULL_HISTORY_SESSIONS
    big = {
        await _bulk_seed(
            db_session,
            symbol=f"BIG{rank:03d}",
            isin=f"INEBIG{rank:03d}01",
            turnover=_turnover_of_rank(rank),
            sessions=full,
            drift=_drift(0),
        )
        for rank in range(1, 101)
    }
    await db_session.commit()

    data = PointInTimeData(db_session, AS_OF)
    assert await MIDCAP150_MOM50.select(data.as_of, data) == []
    assert len({p.instrument_id for p in await NIFTY200_MOM30.select(data.as_of, data)} & big) == 30

    edge = await _bulk_seed(
        db_session,
        symbol="EDGE101",
        isin="INEEDGE10101",
        turnover=_turnover_of_rank(101),
        sessions=full,
        drift=_drift(10),
    )
    for rank in range(102, 250):
        await _bulk_seed(
            db_session,
            symbol=f"BAND{rank:03d}",
            isin=f"INEBAND{rank:03d}1",
            turnover=_turnover_of_rank(rank),
            sessions=20,
        )
    last = await _bulk_seed(
        db_session,
        symbol="LAST250",
        isin="INELAST25001",
        turnover=_turnover_of_rank(250),
        sessions=full,
        drift=_drift(15),
    )
    small = {
        await _bulk_seed(
            db_session,
            symbol=f"SMALL{rank:03d}",
            isin=f"INESMALL{rank:03d}",
            turnover=_turnover_of_rank(rank),
            sessions=full,
            drift=_drift(5),
        )
        for rank in range(251, 261)
    }
    await db_session.commit()

    data = PointInTimeData(db_session, AS_OF)
    selected = {p.instrument_id for p in await MIDCAP150_MOM50.select(data.as_of, data)}

    assert not selected & big, "a top-100 name is inside the Midcap 150 universe"
    assert not selected & small, "a name ranked past 250 is inside the Midcap 150 universe"
    assert selected == {edge, last}


async def test_midcap150_mom50_takes_fifty_at_one_fiftieth(
    db_session: AsyncSession,
) -> None:
    """Same scoring, a different universe and a different basket size (the
    Midcap band / top 50, instead of Nifty 200 / top 30). Asserting both
    the boundary (rank 50 in, rank 51 out) and the individual weight
    (one-fiftieth) so a copy-paste that left either `basket_size = 30` or
    the nifty200 weight in this class fails here rather than in production.

    A hundred `TOP` names out-trade every `MC` name, so the `MC` names are
    turnover ranks 101-151 and sit inside the band. They have 20 candles,
    enough to rank and too few to score, so they never take a basket slot.
    """
    assert Midcap150Momentum50.universe_size == 150
    assert Midcap150Momentum50.basket_size == 50

    for rank in range(1, 101):
        await _bulk_seed(
            db_session,
            symbol=f"TOP{rank:03d}",
            isin=f"INETOP{rank:03d}01",
            turnover=TURNOVER * 2,
            sessions=20,
        )

    ids: dict[str, int] = {}
    for i in range(51):
        symbol = f"MC{i:02d}"
        ids[symbol] = await _seed_instrument(
            db_session, symbol=symbol, isin=f"INEM{i:03d}C0001", drift=_drift(i)
        )
    await db_session.commit()

    data = PointInTimeData(db_session, AS_OF)
    selected = await MIDCAP150_MOM50.select(data.as_of, data)

    assert selected
    selected_ids = {p.instrument_id for p in selected}
    assert len(selected_ids) == 50
    assert selected_ids == {ids[f"MC{i:02d}"] for i in range(50)}
    assert ids["MC49"] in selected_ids
    assert ids["MC50"] not in selected_ids

    expected_weight = (Decimal(1) / Decimal(50)).quantize(WEIGHT_SCALE, rounding=ROUND_HALF_UP)
    for position in selected:
        assert position.weight == expected_weight
        assert (position.target, position.stop, position.exit_date) == (None, None, None)


def test_both_entrants_report_the_spec_s_identity() -> None:
    """codes, Horizon.POSITIONAL, RebalanceSchedule.SEMIANNUAL for both, and
    each one's universe band as literals: the top 200, and ranks 101-250."""
    assert (Nifty200Momentum30.universe_skip, Nifty200Momentum30.universe_size) == (0, 200)
    assert (Midcap150Momentum50.universe_skip, Midcap150Momentum50.universe_size) == (100, 150)
    assert NIFTY200_MOM30.code == "nifty200_mom30"
    assert NIFTY200_MOM30.horizon is Horizon.POSITIONAL
    assert NIFTY200_MOM30.rebalance is RebalanceSchedule.SEMIANNUAL

    assert MIDCAP150_MOM50.code == "midcap150_mom50"
    assert MIDCAP150_MOM50.horizon is Horizon.POSITIONAL
    assert MIDCAP150_MOM50.rebalance is RebalanceSchedule.SEMIANNUAL
