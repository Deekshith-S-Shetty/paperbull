"""§5.7's `lowvol50`: Nifty500 Low Volatility 50 replica.

**Why the fixture's price path is a zero-drift, alternating wobble rather
than `test_momentum_entrants.py`'s drift-plus-wobble ramp.** That sibling
file needs volatility to stay *merely bounded away from zero* while its
scored quantity (momentum) moves with drift; this file needs volatility
*itself* to be the scored quantity, varying cleanly across sixty names while
nothing else about the fixture does. `_price_at(t, start, amp) = start * (1
+ amp * (-1)**t)` with no drift term gives a closed form for exactly that:
every daily log return over an even-length window is one of exactly two
values, `+L` or `-L` on alternating steps, where `L = ln((1 + amp) / (1 -
amp))`, so the series' mean is exactly zero and its population standard
deviation is exactly `L`. `realised_volatility`'s window here is 252 steps
(an even count), so the two signs split evenly and this holds exactly, with
no numerical slop to account for. Annualised volatility is therefore `L *
sqrt(252)` -- a closed form in `amp` alone, independent of `start_price` and
of any drift, and strictly increasing in `amp` for `amp` in `(0, 1)`.
Confirmed against the real `realised_volatility` by running this file
before trusting the fixture, not merely by the algebra above.

**That closed form holds only because `realised_volatility` uses the
*population* standard deviation (`ddof=0`), and this file's magnitudes depend
on that silently.** The sample standard deviation over the same window is
`L * sqrt(n / (n - 1))`, so every magnitude below would shift by a factor of
about 1.002 — small enough to look like rounding and large enough to fail an
exact assertion. The convention lives in `factors.py`'s own docstring, which
is one hop from here; it is restated because a future change from population
to sample std would invalidate this fixture's arithmetic with nothing in
*this* file explaining why, and the ranking tests would keep passing while
the magnitude tests failed for a reason that reads as a numerical bug.

**Why insertion order is a permutation of volatility rank, not the rank
itself.** On a fresh table, `instrument_id` ascends in insertion order; a
fixture that happened to insert in rank order would let a sabotage that
sorts by `instrument_id` instead of by score pass by accident -- the exact
shape of one of the three defects the task brief names in fixtures it
prescribed. `(i * 37) % 60` is a fixed, deterministic bijection of
`range(60)` (`gcd(37, 60) == 1`) used to scatter each instrument's
volatility rank across its insertion position.
"""

from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.sessions import AssetClass
from paperbull.research.entrants.lowvol50 import LOWVOL50, LowVolatility50
from paperbull.research.pit import PointInTimeData
from paperbull.research.strategy import Horizon, RebalanceSchedule
from tests.research.test_universe import make_instrument

# `realised_volatility(candles, 252)` needs 253 closes to form 252 log
# returns -- one more than the window length itself. Every "full history"
# instrument below gets exactly this many, no more, so a fixture that
# accidentally relied on slack beyond the floor would not be this one.
FULL_HISTORY_SESSIONS = 253

AS_OF = date(2026, 1, 1) + timedelta(days=FULL_HISTORY_SESSIONS - 1)

#: Constant across every seeded candle: `index_universe_at`'s turnover
#: ranking must never be what decides which of these instruments survives,
#: only `realised_volatility`'s score may do that -- see
#: test_momentum_entrants.py's identical constant and reasoning.
TURNOVER = Decimal("100000")

WEIGHT_SCALE = Decimal("0.000001")


def _price_at(t: int, start_price: Decimal, amp: Decimal) -> Decimal:
    """Close price on session `t` (0 = oldest) of a zero-drift, alternating
    wobble: `start_price * (1 + amp * (-1)**t)`. See the module docstring
    for why this gives a closed-form, `amp`-only annualised volatility.
    """
    sign = Decimal(1) if t % 2 == 0 else Decimal(-1)
    return (start_price * (Decimal(1) + amp * sign)).quantize(
        Decimal("0.0001"), rounding=ROUND_HALF_UP
    )


async def _seed_instrument(
    db_session: AsyncSession,
    *,
    symbol: str,
    isin: str,
    amp: Decimal,
    sessions: int = FULL_HISTORY_SESSIONS,
    start_price: Decimal = Decimal("1000"),
    asset_class: str = AssetClass.NSE_EQUITY,
) -> int:
    """One instrument with `sessions` daily candles ending at `AS_OF`, priced
    by `_price_at` and carrying the identical `TURNOVER` on every candle --
    see the module docstring for why that value is shared rather than
    varied. `sessions` below `FULL_HISTORY_SESSIONS` is how a short-history
    (not-yet-eligible) instrument is built; its candles still end at
    `AS_OF`, they simply start later.
    """
    instrument = await make_instrument(
        db_session, symbol=symbol, isin=isin, asset_class=asset_class
    )
    for t in range(sessions):
        close = _price_at(t, start_price, amp)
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


def _rank_amp(rank: int) -> Decimal:
    """The wobble amplitude for volatility rank `rank` (0 = lowest). Strictly
    increasing for ranks 0..58, so `realised_volatility` is strictly
    increasing in `rank` too (by the module docstring's closed form, `L =
    ln((1 + amp) / (1 - amp))` is strictly increasing in `amp`) -- no ties.
    Rank 59 is a deliberate, stark jump upward rather than one more step of
    the same progression: the "wild" name the brief asks for, unambiguously
    excluded rather than merely the next step past the boundary.
    """
    if rank < 59:
        return Decimal("0.002") + Decimal(rank) * Decimal("0.003")
    return Decimal("0.45")


async def test_it_selects_the_fifty_lowest_volatility_names(db_session: AsyncSession) -> None:
    """Sixty instruments with distinct, non-monotonic-in-insertion-order
    volatility (`_rank_amp`, scattered across insertion order by the
    permutation `(i * 37) % 60` -- see the module docstring on why insertion
    order must never track volatility rank). Assert the boundary -- that the
    50th-lowest (`VOL49`) IS selected and the 51st-lowest (`VOL50`) is NOT --
    never merely that 50 came back, because a count assertion passes for any
    50 of the 60. `VOL59` is the deliberately wild outlier (`_rank_amp`'s
    stark jump), checked separately so exclusion is proven for an
    unambiguous case too, not only at the boundary.
    """
    assert LowVolatility50.universe_size == 500
    assert LowVolatility50.basket_size == 50

    n = 60
    ids: dict[int, int] = {}
    for i in range(n):
        rank = (i * 37) % n
        symbol = f"VOL{rank:02d}"
        ids[rank] = await _seed_instrument(
            db_session, symbol=symbol, isin=f"INEV{rank:03d}O0001", amp=_rank_amp(rank)
        )
    await db_session.commit()

    data = PointInTimeData(db_session, AS_OF)
    selected = await LOWVOL50.select(data.as_of, data)

    assert selected  # non-empty before trusting anything below
    selected_ids = {p.instrument_id for p in selected}
    assert len(selected_ids) == 50
    assert selected_ids == {ids[rank] for rank in range(50)}
    # The boundary itself, named explicitly per the brief.
    assert ids[49] in selected_ids
    assert ids[50] not in selected_ids
    # The deliberately wild outlier: unambiguously excluded, not merely the
    # next name past the boundary.
    assert ids[59] not in selected_ids


async def test_a_name_without_a_year_of_history_is_not_selected(db_session: AsyncSession) -> None:
    """`realised_volatility` returns `None` below 252 sessions. A `None`
    score must mean INELIGIBLE, never zero.

    The direction of this error is what makes it dangerous and is the
    reason this test exists: in a LOWEST-volatility ranking a zero sorts to
    the TOP, so a newly listed name with no history would not merely slip
    in, it would rank first. The equivalent bug in Task 3's momentum
    entrants is far more benign, where a zero lands mid-pack.

    `basket_size` is narrowed to 3 on a fresh, local instance (production's
    50 on `LOWVOL50` is untouched) purely so this fixture needs four
    instruments rather than fifty-one: three real, distinctly-ranked
    eligible names (`LOW1`, `LOW2`, `EDGE` -- `EDGE` standing in for "the
    highest real volatility that still makes the basket") and one
    short-history name (`SHORT`, 100 of the needed 253 closes) that would,
    under a `None`-as-zero bug, score a pseudo-zero lower than every real
    volatility and outrank `EDGE` for the third slot -- bumping `EDGE` out of
    the basket and `SHORT` into it. Asserting the selection is non-empty
    *before* the boundary check, because an empty selection would also
    satisfy a bare `not in` assertion for the wrong reason.
    """
    replica = LowVolatility50()
    replica.basket_size = 3

    low1 = await _seed_instrument(
        db_session, symbol="LOW1", isin="INELOW10001", amp=Decimal("0.01")
    )
    low2 = await _seed_instrument(
        db_session, symbol="LOW2", isin="INELOW20001", amp=Decimal("0.02")
    )
    edge = await _seed_instrument(
        db_session, symbol="EDGE", isin="INEEDGE0001", amp=Decimal("0.03")
    )
    short = await _seed_instrument(
        db_session, symbol="SHORT", isin="INESHORT001", amp=Decimal("0.015"), sessions=100
    )
    await db_session.commit()

    data = PointInTimeData(db_session, AS_OF)
    selected = await replica.select(data.as_of, data)

    assert selected
    selected_ids = {p.instrument_id for p in selected}
    assert len(selected_ids) == 3
    assert selected_ids == {low1, low2, edge}
    assert edge in selected_ids  # the None-as-zero trap would bump this out
    assert short not in selected_ids


async def test_the_basket_is_equal_weight_at_one_fiftieth(db_session: AsyncSession) -> None:
    """Three real-scored, distinctly-ranked instruments -- comfortably
    inside the top 50, so every one of them is selected. Assert the
    *individual* weight, not the sum: a sabotage that weighted by inverse
    volatility would still sum to 1 (or to this fixture's partial sum)
    across however many names are held, so a sum-only assertion could never
    distinguish equal weighting from a rank-weighted scheme normalised to
    the same total.
    """
    ids: dict[str, int] = {}
    for symbol, amp in [
        ("A", Decimal("0.01")),
        ("B", Decimal("0.02")),
        ("C", Decimal("0.03")),
    ]:
        ids[symbol] = await _seed_instrument(
            db_session, symbol=symbol, isin=f"INEEQW{symbol}001", amp=amp
        )
    await db_session.commit()

    data = PointInTimeData(db_session, AS_OF)
    selected = await LOWVOL50.select(data.as_of, data)

    assert selected
    assert {p.instrument_id for p in selected} == set(ids.values())
    expected_weight = (Decimal(1) / Decimal(50)).quantize(WEIGHT_SCALE, rounding=ROUND_HALF_UP)
    for position in selected:
        assert position.weight == expected_weight
        assert (position.target, position.stop, position.exit_date) == (None, None, None)
    # Sum is far less than 1 (3 * 1/50 = 0.06) -- a reminder that the sum
    # alone could never have distinguished equal weighting from a
    # rank-weighted scheme normalised to this same small total.
    assert sum((p.weight for p in selected), Decimal(0)) == expected_weight * 3


async def test_it_emits_no_position_for_an_index(db_session: AsyncSession) -> None:
    """A Global Constraint. `index_universe_at` already excludes indices
    (via `universe_at`, `research/universe.py`); this is the regression
    guard at the entrant boundary, not a second filter this module invents.
    The index is given the *lowest* volatility in the fixture, deliberately
    -- if the upstream filter ever regressed, this is the instrument that
    would otherwise win the ranking outright.
    """
    equity_id = await _seed_instrument(
        db_session, symbol="EQAAA", isin="INEEQAAA001", amp=Decimal("0.05")
    )
    index_id = await _seed_instrument(
        db_session,
        symbol="NIFTY 50",
        isin="INEINDEX001",
        amp=Decimal("0.001"),
        asset_class=AssetClass.NSE_INDEX,
    )
    await db_session.commit()

    data = PointInTimeData(db_session, AS_OF)
    selected = await LOWVOL50.select(data.as_of, data)

    assert selected
    selected_ids = {p.instrument_id for p in selected}
    assert equity_id in selected_ids
    assert index_id not in selected_ids


def test_it_reports_the_spec_s_identity() -> None:
    """code == "lowvol50", Horizon.LONG_TERM, RebalanceSchedule.QUARTERLY.

    QUARTERLY is the enum member M3a added as its Ruling 7, because §5.7's
    inline comment lists only four cadences while its entrant table gives
    this entrant a quarterly rebalance. Do not "fix" the enum back to four.
    """
    assert LOWVOL50.code == "lowvol50"
    assert LOWVOL50.horizon is Horizon.LONG_TERM
    assert LOWVOL50.rebalance is RebalanceSchedule.QUARTERLY
