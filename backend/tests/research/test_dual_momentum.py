"""§5.7's `dual_momentum`: Nifty 50 vs Midcap 150 vs gold, traded through ETFs.

The legs are scored from the Nifty 50 / Midcap 150 index series and from
GOLDBEES's own candles. The trades go to NIFTYBEES, MID150BEES and GOLDBEES,
resolved by ISIN through `data.universe()`, and the whole thing runs through
`run_backtest`. The decision tests use `winner(data)` and `select`. The
cadence, weight and rotation tests use a real `run_simulation`, so the
backtester's monthly rebalance and the cost model are what produce the fills.

**Constants are restated as literals here, never imported** (catalogue B):
the 252-session window, the 253 points it needs, the series keys, the three
ISINs and the weight. A test that imported an ISIN would follow a wrong one.

**Every expected figure is derived by hand from the fixture levels** stated
next to it.

Fixture dates are consecutive weekdays from 2025-01-01. 2025 has 261 of them,
so index 261 is 2026-01-01 (the first trading day of January 2026), 283 is
2026-02-02 and 303 is 2026-03-02. Each is asserted as a literal where a test
depends on it.
"""

from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.instruments.models import Instrument, InstrumentSuccession
from paperbull.market_data.instruments.successions import REVIEWED_PATH, load_reviewed
from paperbull.market_data.series.models import MarketSeriesPoint
from paperbull.market_data.sessions import AssetClass
from paperbull.research.backtest import BacktestRun, DeclineReason, FillReason, run_simulation
from paperbull.research.entrants.dual_momentum import (
    DUAL_MOMENTUM,
    LEGS,
    DualMomentum,
    pick_winner,
)
from paperbull.research.factors import level_return
from paperbull.research.pit import PointInTimeData
from paperbull.research.strategy import Horizon, RebalanceSchedule, TargetPosition
from paperbull.trading.charges import ChargeRates
from paperbull.trading.enums import OrderSide

NOW = datetime(2026, 11, 1, 9, 0, tzinfo=UTC)

# `DUAL_MOMENTUM` is annotated `Strategy`, which has no `winner`. The decision
# tests use a `DualMomentum` so they type-check as written. The class has no
# per-instance state, and the identity test asserts the singleton is one.
ENTRANT = DualMomentum()

NIFTY = "index:nifty_50"
MIDCAP = "index:nifty_midcap_150"
NIFTYBEES_ISIN = "INF204KB14I2"
MID150BEES_ISIN = "INF204KB1V68"
GOLDBEES_ISIN = "INF204KB17I5"

# The seeded rates (alembic/versions/0013_charge_rates.py), restated as in
# test_backtest.py.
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
TURNOVER_PER_DAY = Decimal("10000000000.00")  # ₹1,000 cr: slippage stays at its 0.05% base


def weekdays(anchor: date, count: int) -> list[date]:
    days: list[date] = []
    day = anchor
    while len(days) < count:
        if day.weekday() < 5:
            days.append(day)
        day += timedelta(days=1)
    return days


DAYS = weekdays(date(2025, 1, 1), 320)
JAN_1, FEB_2, MAR_2 = 261, 283, 303


def levels(count: int, base: str = "100", at: Mapping[int, str] | None = None) -> list[str]:
    """`count` levels at `base`, with `at` overriding individual indices
    (negative indices count from the end)."""
    out = [base] * count
    for index, value in (at or {}).items():
        out[index] = value
    return out


# ---------------------------------------------------------------- fixtures --


async def seed_series(db_session: AsyncSession, key: str, values: Sequence[str]) -> None:
    """`values[i]` on `DAYS[i]`."""
    for day, value in zip(DAYS, values, strict=False):
        db_session.add(
            MarketSeriesPoint(
                series_key=key,
                trade_date=day,
                value=Decimal(value),
                source="test",
                updated_at=NOW,
            )
        )
    await db_session.flush()


async def make_etf(
    db_session: AsyncSession, *, symbol: str, isin: str, listing_date: date | None = None
) -> int:
    instrument = Instrument(
        isin=isin,
        symbol=symbol,
        name=symbol,
        series="EQ",
        listing_date=listing_date,
        symbol_as_of=date(2025, 1, 1),
        asset_class=AssetClass.NSE_EQUITY,
        created_at=NOW,
        updated_at=NOW,
    )
    db_session.add(instrument)
    await db_session.flush()
    return instrument.id


async def bars(
    db_session: AsyncSession,
    instrument_id: int,
    indices: Sequence[int],
    close: str | Sequence[str],
    *,
    opens: Mapping[int, str] | None = None,
) -> None:
    """One candle on `DAYS[i]` for each `i` in `indices`. `close` is either one
    level for every bar or one per index. `opens` overrides the open by index."""
    closes = [close] * len(indices) if isinstance(close, str) else list(close)
    for index, value in zip(indices, closes, strict=True):
        last = Decimal(value)
        first = Decimal((opens or {}).get(index, value))
        db_session.add(
            CandleDaily(
                instrument_id=instrument_id,
                trade_date=DAYS[index],
                open=first,
                high=max(first, last),
                low=min(first, last),
                close=last,
                prev_close=last,
                volume=int(TURNOVER_PER_DAY / last),
                turnover=TURNOVER_PER_DAY,
                source="test",
            )
        )
    await db_session.flush()


async def make_proxies(
    db_session: AsyncSession, *, midcap_listing: date | None = None
) -> dict[str, int]:
    """The three ETFs under their real ISINs, with no candles yet."""
    return {
        "nifty_50": await make_etf(db_session, symbol="NIFTYBEES", isin=NIFTYBEES_ISIN),
        "midcap_150": await make_etf(
            db_session, symbol="MID150BEES", isin=MID150BEES_ISIN, listing_date=midcap_listing
        ),
        "gold": await make_etf(db_session, symbol="GOLDBEES", isin=GOLDBEES_ISIN),
    }


async def setup_signal(
    db_session: AsyncSession,
    *,
    nifty: Sequence[str],
    midcap: Sequence[str],
    gold: Sequence[str] | None = None,
) -> tuple[dict[str, int], date]:
    """Index levels for the two equity legs, a NIFTYBEES and a MID150BEES bar
    on the as-of day (so both proxies are tradeable), and GOLDBEES candles from
    `gold` on `DAYS[0..]`. With `gold=None`, GOLDBEES has a single bar on the
    as-of day: tradeable, but one candle has no 12-month return, so gold is
    ineligible."""
    assert len(nifty) == len(midcap)
    last = len(nifty) - 1
    await seed_series(db_session, NIFTY, nifty)
    await seed_series(db_session, MIDCAP, midcap)
    ids = await make_proxies(db_session)
    await bars(db_session, ids["nifty_50"], [last], "250")
    await bars(db_session, ids["midcap_150"], [last], "200")
    if gold is None:
        await bars(db_session, ids["gold"], [last], "100")
    else:
        await bars(db_session, ids["gold"], range(len(gold)), gold)
    return ids, DAYS[last]


async def chosen(db_session: AsyncSession, as_of: date) -> str | None:
    pick = await ENTRANT.winner(PointInTimeData(db_session, as_of))
    return None if pick is None else pick.leg


# ------------------------------------------------------------- identity --


def test_identity_matches_the_spec_s_row() -> None:
    """§5.7: `dual_momentum | ... | Long-term | Monthly: ...`. Three legs,
    **in tie-break priority order**, each with its proxy's ISIN and the
    series that scores it (gold: its own candles)."""
    assert DUAL_MOMENTUM.code == "dual_momentum"
    assert DUAL_MOMENTUM.horizon is Horizon.LONG_TERM
    assert DUAL_MOMENTUM.rebalance is RebalanceSchedule.MONTHLY
    assert [(leg.name, leg.proxy_isin, leg.series_key) for leg in LEGS] == [
        ("nifty_50", "INF204KB14I2", "index:nifty_50"),
        ("midcap_150", "INF204KB1V68", "index:nifty_midcap_150"),
        ("gold", "INF204KB17I5", None),
    ]
    assert isinstance(DUAL_MOMENTUM, DualMomentum)


# --------------------------------------------------------- level_return --


def test_level_return_needs_253_levels_for_a_252_session_return() -> None:
    values = [Decimal("100")] * 252 + [Decimal("110")]
    assert level_return(values, 252) == Decimal("0.1")
    assert level_return(values[1:], 252) is None
    assert level_return([Decimal("0"), *values[1:]], 252) is None  # a zero start


# ---------------------------------------------------------------- select --


async def test_select_emits_the_winner_s_etf_at_weight_one(db_session: AsyncSession) -> None:
    """Nifty +20%, Midcap +10%: the winner is Nifty 50, so `select` emits
    NIFTYBEES (never the index) at weight 1."""
    ids, as_of = await setup_signal(
        db_session, nifty=levels(253, at={-1: "120"}), midcap=levels(253, at={-1: "110"})
    )
    data = PointInTimeData(db_session, as_of)
    assert await DUAL_MOMENTUM.select(data.as_of, data) == [
        TargetPosition(instrument_id=ids["nifty_50"], weight=Decimal("1"))
    ]


async def test_select_is_empty_for_cash(db_session: AsyncSession) -> None:
    _, as_of = await setup_signal(
        db_session, nifty=levels(253, at={-1: "95"}), midcap=levels(253, at={-1: "90"})
    )
    data = PointInTimeData(db_session, as_of)
    assert await DUAL_MOMENTUM.select(data.as_of, data) == []


# ---------------------------------------------------------------- winner --


@pytest.mark.parametrize(
    "nifty_end,midcap_end,gold_end,expected",
    [
        ("120", "110", "105", "nifty_50"),  # +20 / +10 / +5
        ("110", "120", "105", "midcap_150"),  # +10 / +20 / +5
        ("105", "110", "130", "gold"),  # +5 / +10 / +30
        # Nifty -10%, Midcap +5%, gold -2%: the cash rule looks at the winner,
        # not at whether any leg is negative.
        ("90", "105", "98", "midcap_150"),
    ],
)
async def test_the_highest_12_month_return_wins(
    db_session: AsyncSession, nifty_end: str, midcap_end: str, gold_end: str, expected: str
) -> None:
    """Each leg wins one case, so an inverted comparison or a constant answer
    fails at least two of them."""
    _, as_of = await setup_signal(
        db_session,
        nifty=levels(253, at={-1: nifty_end}),
        midcap=levels(253, at={-1: midcap_end}),
        gold=levels(253, at={-1: gold_end}),
    )
    assert await chosen(db_session, as_of) == expected


@pytest.mark.parametrize("gold_end,expected", [("108", "nifty_50"), ("115", "gold")])
async def test_the_return_is_over_exactly_252_sessions(
    db_session: AsyncSession, gold_end: str, expected: str
) -> None:
    """The window is the level 252 steps back, and **no other**.

    There are 254 points per leg. For Nifty and gold, every level except the
    one 252 steps back (-253) and the last (-1) is 200. So **any** other start
    gives Nifty 110/200-1 = -45% and gold about -46% or -42%. Midcap is 100
    throughout with a last level of 105, so it returns +5% for every window.

    - Correct window: Nifty +10%, Midcap +5%, gold +8% / +15% -> Nifty / gold.
    - Any wrong window on the index path: Nifty -45% -> the 108 case goes to
      gold (+8% > +5%).
    - Any wrong window on the gold path: gold < 0 -> the 115 case goes to
      Nifty.

    A *shorter* window keeps every leg eligible from the 253 points fetched,
    and so does a longer one when the fetch grows with it (254 are present).
    Either way this fails on the return's value, not on eligibility.
    """
    nifty = levels(254, base="200", at={-253: "100", -1: "110"})
    midcap = levels(254, at={-1: "105"})
    gold = levels(254, base="200", at={-253: "100", -1: gold_end})
    _, as_of = await setup_signal(db_session, nifty=nifty, midcap=midcap, gold=gold)
    assert await chosen(db_session, as_of) == expected


async def test_the_decision_is_fenced_at_as_of(db_session: AsyncSession) -> None:
    """A level after `as_of` cannot move the decision. On the 253rd day Nifty
    +10% beats Midcap +5%. The 254th day's Midcap level of 1000 would make
    Midcap the winner if it were read, and it is read once that day is
    `as_of`."""
    ids, _ = await setup_signal(
        db_session,
        nifty=levels(254, at={-2: "110", -1: "110"}),
        midcap=levels(254, at={-2: "105", -1: "1000"}),
    )
    await bars(db_session, ids["nifty_50"], [252], "250")
    await bars(db_session, ids["midcap_150"], [252], "200")
    await bars(db_session, ids["gold"], [252], "100")
    assert await chosen(db_session, DAYS[252]) == "nifty_50"
    assert await chosen(db_session, DAYS[253]) == "midcap_150"


async def test_all_legs_negative_is_cash_not_the_least_bad_leg(
    db_session: AsyncSession,
) -> None:
    """Nifty -5%, Midcap -10%, gold -1%. The least-bad leg is gold. The
    answer is cash."""
    _, as_of = await setup_signal(
        db_session,
        nifty=levels(253, at={-1: "95"}),
        midcap=levels(253, at={-1: "90"}),
        gold=levels(253, at={-1: "99"}),
    )
    assert await chosen(db_session, as_of) is None


async def test_a_winner_at_exactly_zero_is_held_not_cash(db_session: AsyncSession) -> None:
    """§5.7: "cash if absolute momentum **negative**". Zero is not negative.
    Nifty is 100 at both ends of its window, exactly 0, and it is the winner
    because Midcap is -10% and gold -5%. A `<= 0` rule goes to cash here. The
    next test is the neighbour just below the boundary."""
    _, as_of = await setup_signal(
        db_session,
        nifty=levels(253),
        midcap=levels(253, at={-1: "90"}),
        gold=levels(253, at={-1: "95"}),
    )
    assert await chosen(db_session, as_of) == "nifty_50"


async def test_a_winner_just_below_zero_is_cash(db_session: AsyncSession) -> None:
    _, as_of = await setup_signal(
        db_session, nifty=levels(253, at={-1: "99.99"}), midcap=levels(253, at={-1: "90"})
    )
    assert await chosen(db_session, as_of) is None


async def test_a_three_way_tie_goes_to_nifty_50(db_session: AsyncSession) -> None:
    _, as_of = await setup_signal(
        db_session,
        nifty=levels(253, at={-1: "110"}),
        midcap=levels(253, at={-1: "110"}),
        gold=levels(253, at={-1: "110"}),
    )
    assert await chosen(db_session, as_of) == "nifty_50"


async def test_a_midcap_gold_tie_goes_to_midcap(db_session: AsyncSession) -> None:
    """Nifty +5%, Midcap and gold both +10%: Midcap is before gold in the
    priority."""
    _, as_of = await setup_signal(
        db_session,
        nifty=levels(253, at={-1: "105"}),
        midcap=levels(253, at={-1: "110"}),
        gold=levels(253, at={-1: "110"}),
    )
    assert await chosen(db_session, as_of) == "midcap_150"


def test_the_tie_break_is_the_priority_not_the_mapping_s_order() -> None:
    """Catalogue C: `winner` builds its returns in `LEGS` order, so "first
    inserted wins" and "highest priority wins" coincide in the database tests
    above. Here the input order is the reverse of the priority, and then the
    priority is reversed with the mapping unchanged."""
    tied = {"gold": Decimal("0.1"), "midcap_150": Decimal("0.1"), "nifty_50": Decimal("0.1")}
    assert pick_winner(tied, priority=("nifty_50", "midcap_150", "gold")) == "nifty_50"
    assert pick_winner(tied, priority=("gold", "midcap_150", "nifty_50")) == "gold"


def test_pick_winner_on_bare_returns() -> None:
    priority = ("nifty_50", "midcap_150", "gold")
    assert pick_winner({"nifty_50": Decimal("0.05"), "gold": Decimal("0.2")}, priority) == "gold"
    assert pick_winner({"nifty_50": Decimal("0.05"), "gold": None}, priority) == "nifty_50"
    assert pick_winner({"nifty_50": None, "gold": None}, priority) is None
    assert pick_winner({}, priority) is None
    assert pick_winner({"nifty_50": Decimal("-0.01")}, priority) is None
    assert pick_winner({"nifty_50": Decimal("0"), "gold": Decimal("-0.5")}, priority) == "nifty_50"


def test_pick_winner_refuses_a_leg_missing_from_the_priority() -> None:
    """A leg with no place in the tie-break has no defined rank."""
    with pytest.raises(ValueError):
        pick_winner({"nifty_50": Decimal("0.1"), "silver": Decimal("0.2")}, ("nifty_50",))


# ----------------------------------------------------- insufficient history --


async def test_a_leg_with_252_points_is_ineligible_not_zero(db_session: AsyncSession) -> None:
    """Midcap has 252 points (one short) and a +100% move across them. Nifty
    has 253 points and -5%. Gold is ineligible.

    Scored as zero, Midcap would beat Nifty's -5% and be held. Scored on what
    it has, its +100% would win. It is ineligible, so the only eligible leg is
    Nifty at -5%, and the answer is **cash**."""
    _, as_of = await setup_signal(
        db_session, nifty=levels(253, at={-1: "95"}), midcap=levels(253, at={-1: "200"})
    )
    # Remove Midcap's first point, leaving 252 as of `as_of`.
    point = await db_session.get(MarketSeriesPoint, {"series_key": MIDCAP, "trade_date": DAYS[0]})
    assert point is not None
    await db_session.delete(point)
    await db_session.flush()
    assert await chosen(db_session, as_of) is None


async def test_one_ineligible_leg_leaves_the_others_to_be_held(
    db_session: AsyncSession,
) -> None:
    """Gold: 253 candles, +100%. Nifty +5%, Midcap -10%. With all 253, gold
    wins. Delete gold's oldest candle, leaving 252: gold is ineligible, and
    Nifty is still held. So the boundary is 253 eligible and 252 not, and one
    ineligible leg does not send the entrant to cash."""
    ids, as_of = await setup_signal(
        db_session,
        nifty=levels(253, at={-1: "105"}),
        midcap=levels(253, at={-1: "90"}),
        gold=levels(253, at={-1: "200"}),
    )
    assert await chosen(db_session, as_of) == "gold"

    oldest = await db_session.get(
        CandleDaily, {"instrument_id": ids["gold"], "trade_date": DAYS[0]}
    )
    assert oldest is not None
    await db_session.delete(oldest)
    await db_session.flush()
    assert await chosen(db_session, as_of) == "nifty_50"


async def test_no_history_at_all_is_cash(db_session: AsyncSession) -> None:
    await make_proxies(db_session)
    assert await chosen(db_session, DAYS[252]) is None


# ------------------------------------------------------ proxy eligibility --


@pytest.mark.parametrize(
    "listing,expected",
    [
        (date(2026, 6, 1), "nifty_50"),  # listed after as_of: not in the universe
        (date(2025, 1, 1), "midcap_150"),  # listed before: eligible
        (None, "midcap_150"),  # unknown listing date: universe_at admits it
    ],
)
async def test_a_proxy_not_yet_listed_makes_its_leg_ineligible(
    db_session: AsyncSession, listing: date | None, expected: str
) -> None:
    """Midcap's index return (+50%) is the best, but MID150BEES's listing
    date is after `as_of` (2025-12-19), so the leg is never scored and never
    traded: Nifty (+10%) wins. The other two cases show the fixture
    discriminates: once the ETF is listed, Midcap wins."""
    await seed_series(db_session, NIFTY, levels(253, at={-1: "110"}))
    await seed_series(db_session, MIDCAP, levels(253, at={-1: "150"}))
    ids = await make_proxies(db_session, midcap_listing=listing)
    for name in ("nifty_50", "midcap_150", "gold"):
        await bars(db_session, ids[name], [252], "100")
    assert DAYS[252] == date(2025, 12, 19)
    assert await chosen(db_session, DAYS[252]) == expected


@pytest.mark.parametrize("bar_on_as_of,expected", [(False, "nifty_50"), (True, "midcap_150")])
async def test_a_proxy_with_no_bar_on_as_of_makes_its_leg_ineligible(
    db_session: AsyncSession, bar_on_as_of: bool, expected: str
) -> None:
    """The condition that bites on real data, where every ETF has a NULL
    `listing_date`. MID150BEES is in the universe, but its only bar is the day
    *before* `as_of`. It cannot be traded on the signal day, so Midcap's +50%
    is not ranked and Nifty's +10% wins. With a bar on `as_of`, Midcap wins."""
    await seed_series(db_session, NIFTY, levels(253, at={-1: "110"}))
    await seed_series(db_session, MIDCAP, levels(253, at={-1: "150"}))
    ids = await make_proxies(db_session)
    await bars(db_session, ids["nifty_50"], [252], "250")
    await bars(db_session, ids["midcap_150"], [252] if bar_on_as_of else [251], "200")
    await bars(db_session, ids["gold"], [252], "100")
    assert await chosen(db_session, DAYS[252]) == expected


async def test_the_proxy_is_found_by_isin_not_by_symbol(db_session: AsyncSession) -> None:
    """A decoy named `MID150BEES` with another ISIN, and the real ISIN under
    a different symbol (as after a rename). Midcap wins (+50%), and the pick
    is the real-ISIN instrument."""
    await seed_series(db_session, NIFTY, levels(253, at={-1: "110"}))
    await seed_series(db_session, MIDCAP, levels(253, at={-1: "150"}))
    nifty = await make_etf(db_session, symbol="NIFTYBEES", isin=NIFTYBEES_ISIN)
    decoy = await make_etf(db_session, symbol="MID150BEES", isin="INF000000001")
    real = await make_etf(db_session, symbol="RENAMEDMID", isin=MID150BEES_ISIN)
    for instrument_id in (nifty, decoy, real):
        await bars(db_session, instrument_id, [252], "200")
    pick = await ENTRANT.winner(PointInTimeData(db_session, DAYS[252]))
    assert pick is not None
    assert (pick.leg, pick.instrument_id) == ("midcap_150", real)


# ------------------------------------------------------- through run_backtest --


async def simulate(db_session: AsyncSession, start: int, end: int) -> BacktestRun:
    return await run_simulation(
        db_session, DUAL_MOMENTUM, start=DAYS[start], end=DAYS[end], rates=RATES
    )


def trades_of(run: BacktestRun, names: Mapping[int, str]) -> list[tuple[date, str, str, str]]:
    return [
        (fill.trade_date, names[fill.instrument_id], fill.side, fill.reason) for fill in run.fills
    ]


async def test_a_mid_month_change_waits_for_the_next_monthly_rebalance(
    db_session: AsyncSession,
) -> None:
    """**The cadence test, through `run_backtest`.**

    - Jan 1 (261): Nifty 110 (+10%), Midcap 90 (-10%). Nifty is chosen and
      NIFTYBEES is bought at Jan 2's open.
    - Jan 2 (262, a Friday) onward: Midcap 300 (+200%), now the better leg.
    - Feb 2 (283): the next monthly rebalance chooses Midcap. NIFTYBEES is
      sold and MID150BEES bought at Feb 3's open.

    Window Jan 1 to Feb 3. Monthly gives exactly three fills. A weekly cadence
    would rotate at Jan 6 (after Monday Jan 5's rebalance), and a daily one at
    Jan 5.
    """
    nifty = levels(285, at={i: "110" for i in range(261, 285)})
    midcap = levels(285, at={261: "90", **{i: "300" for i in range(262, 285)}})
    await seed_series(db_session, NIFTY, nifty)
    await seed_series(db_session, MIDCAP, midcap)
    ids = await make_proxies(db_session)
    window = range(261, 285)
    await bars(db_session, ids["nifty_50"], window, "250")
    await bars(db_session, ids["midcap_150"], window, "200")
    await bars(db_session, ids["gold"], window, "100")  # 24 candles: ineligible
    assert (DAYS[262], DAYS[283], DAYS[284]) == (
        date(2026, 1, 2),
        date(2026, 2, 2),
        date(2026, 2, 3),
    )

    run = await simulate(db_session, 261, 284)

    names = {ids["nifty_50"]: "NIFTYBEES", ids["midcap_150"]: "MID150BEES"}
    assert trades_of(run, names) == [
        (date(2026, 1, 2), "NIFTYBEES", OrderSide.BUY, FillReason.ENTRY),
        (date(2026, 2, 3), "NIFTYBEES", OrderSide.SELL, FillReason.REMOVAL),
        (date(2026, 2, 3), "MID150BEES", OrderSide.BUY, FillReason.ENTRY),
    ]
    assert run.declines == ()


async def test_weight_one_fills_on_entry_and_on_rotation(db_session: AsyncSession) -> None:
    """**Weight 1 actually fills** (catalogue A: assert the fill, not merely
    the absence of an error).

    Entry: equity ₹10,00,000 and NIFTYBEES closes at 250, so the don't-chase
    limit is 255.00 and the sizing denominator is 255 x 1.005 = 256.275.
    10,00,000 / 256.275 = 3902.06..., so **3902** shares. At weight 0.5 it
    would be 1951.

    Rotation: NIFTYBEES's whole 3902 is sold at Feb 3's open and its proceeds
    fund MID150BEES. Close 200 gives a denominator of 204 x 1.005 = 205.02.
    The book is about ₹9.98 lakh (₹10 lakh less about ₹2.5k of entry
    charges and slippage), so the target is about 4870 shares. It is
    asserted as a band derived from those bounds, and it must have filled
    with no decline.
    """
    nifty = levels(285, at={i: "110" for i in range(261, 285)})
    midcap = levels(285, at={261: "90", **{i: "300" for i in range(262, 285)}})
    await seed_series(db_session, NIFTY, nifty)
    await seed_series(db_session, MIDCAP, midcap)
    ids = await make_proxies(db_session)
    window = range(261, 285)
    await bars(db_session, ids["nifty_50"], window, "250")
    await bars(db_session, ids["midcap_150"], window, "200")
    await bars(db_session, ids["gold"], window, "100")

    run = await simulate(db_session, 261, 284)

    entry, removal, rotation = run.fills
    assert (entry.instrument_id, entry.side, entry.qty) == (
        ids["nifty_50"],
        OrderSide.BUY,
        Decimal("3902"),
    )
    assert (removal.instrument_id, removal.side, removal.qty) == (
        ids["nifty_50"],
        OrderSide.SELL,
        Decimal("3902"),
    )
    assert rotation.instrument_id == ids["midcap_150"]
    assert rotation.side == OrderSide.BUY
    # 9,95,000 / 205.02 = 4853.2 and 10,00,000 / 205.02 = 4877.6.
    assert Decimal("4853") <= rotation.qty <= Decimal("4877")
    assert run.declines == ()


@pytest.mark.parametrize(
    "nifty_open,bought",
    [("245.00", True), ("244.75", True), ("244.50", False), ("244.00", False)],
)
async def test_a_rotation_after_a_gap_down_is_declined_for_cash(
    db_session: AsyncSession, nifty_open: str, bought: bool
) -> None:
    """**The cost of weight 1, pinned where the margin runs out.** The setup
    matches the previous test, except NIFTYBEES opens below its 250 close on
    the rotation day (Feb 3).

    By hand: the new buy is sized at equity / (1.02 x 1.005), so it costs
    about 0.9773 of the book including slippage and charges. The book is
    about 0.977 NIFTYBEES and 0.023 cash. Selling at a gap-down g, with about
    0.15% of slippage and charges, leaves 1 - 0.977(g + 0.0015). That covers
    the buy only while g <= 0.0227 / 0.977 - 0.0015, about 2.17%. So a 2.0%
    gap (245.00) still rotates, and a 2.4% gap (244.00) is declined `CASH`,
    leaving the entrant in cash until the next monthly rebalance.

    The middle pair is the boundary itself, one quarter-rupee tick either
    side: 244.75 (a 2.1% gap) rotates and 244.50 (2.2%) does not. It was a
    review probe until it was added here, and `dual_momentum.py`'s
    docstring quotes it, so it is asserted rather than left as prose."""
    nifty = levels(285, at={i: "110" for i in range(261, 285)})
    midcap = levels(285, at={261: "90", **{i: "300" for i in range(262, 285)}})
    await seed_series(db_session, NIFTY, nifty)
    await seed_series(db_session, MIDCAP, midcap)
    ids = await make_proxies(db_session)
    window = range(261, 285)
    await bars(db_session, ids["nifty_50"], window, "250", opens={284: nifty_open})
    await bars(db_session, ids["midcap_150"], window, "200")
    await bars(db_session, ids["gold"], window, "100")

    run = await simulate(db_session, 261, 284)

    fills = [(f.instrument_id, f.side) for f in run.fills]
    declines = [(d.trade_date, d.instrument_id, d.reason) for d in run.declines]
    assert fills[:2] == [(ids["nifty_50"], OrderSide.BUY), (ids["nifty_50"], OrderSide.SELL)]
    if bought:
        assert fills[2:] == [(ids["midcap_150"], OrderSide.BUY)]
        assert declines == []
    else:
        assert fills[2:] == []
        assert declines == [(date(2026, 2, 3), ids["midcap_150"], DeclineReason.CASH)]


async def test_the_entrant_rotates_through_all_three_etfs_and_closes_trades(
    db_session: AsyncSession,
) -> None:
    """**End to end through the real backtester.** The entrant trades,
    closes round trips, and holds the winning ETF after each rotation. Task
    8's champion rule reads only that the book filled (`turnover > 0`), not
    closed round trips: a book that bought and held reports `trades == 0`
    and is still eligible (`test_champion.py`).

    Index levels (base 100 for all of 2025):
    - Nifty 110 from Jan 1: +10% at every rebalance.
    - Midcap 90 in January (-10% at Jan 1), 200 from Feb 2 (+100%).
    - GOLDBEES candles 100 every day until Mar 2, then 300 (+200%). Gold is
      exactly 0% at Jan 1 and Feb 2, so it is eligible but behind.

    Decisions: Jan 1 -> Nifty, Feb 2 -> Midcap, Mar 2 -> gold. Each fills
    at the next open. Window Jan 1 to Mar 4: five fills, two closed trades
    (NIFTYBEES, then MID150BEES), and GOLDBEES held at the end.
    """
    assert DAYS[MAR_2] == date(2026, 3, 2)
    nifty = levels(306, at={i: "110" for i in range(261, 306)})
    midcap = levels(
        306, at={**{i: "90" for i in range(261, 283)}, **{i: "200" for i in range(283, 306)}}
    )
    await seed_series(db_session, NIFTY, nifty)
    await seed_series(db_session, MIDCAP, midcap)
    ids = await make_proxies(db_session)
    window = range(261, 306)
    await bars(db_session, ids["nifty_50"], window, "250")
    await bars(db_session, ids["midcap_150"], window, "200")
    await bars(
        db_session,
        ids["gold"],
        range(306),
        ["100"] * 303 + ["300"] * 3,
    )

    run = await simulate(db_session, 261, 305)

    names = {
        ids["nifty_50"]: "NIFTYBEES",
        ids["midcap_150"]: "MID150BEES",
        ids["gold"]: "GOLDBEES",
    }
    assert trades_of(run, names) == [
        (date(2026, 1, 2), "NIFTYBEES", OrderSide.BUY, FillReason.ENTRY),
        (date(2026, 2, 3), "NIFTYBEES", OrderSide.SELL, FillReason.REMOVAL),
        (date(2026, 2, 3), "MID150BEES", OrderSide.BUY, FillReason.ENTRY),
        (date(2026, 3, 3), "MID150BEES", OrderSide.SELL, FillReason.REMOVAL),
        (date(2026, 3, 3), "GOLDBEES", OrderSide.BUY, FillReason.ENTRY),
    ]
    assert run.declines == ()
    assert run.result.trades == 2
    assert run.result.turnover > 0.0  # what the champion rule reads
    assert run.result.cost_drag > 0.0  # real charges were paid


# ------------------------------------------- ISIN successions (S-D) --


OLD_NIFTYBEES_ISIN = "INF732E01011"  # the fund before its 2019-12-20 transfer
FUND_SWITCH = date(2019, 12, 20)


def test_the_reviewed_file_carries_the_niftybees_transfer() -> None:
    """The fixture below stands in for this reviewed entry, so pin that it is
    there, as written: the old and new ISINs, the date, and no factor (the
    unit split went ex the day before, on the old listing)."""
    entries = [
        entry
        for entry in load_reviewed(REVIEWED_PATH)
        if entry.predecessor_isin == OLD_NIFTYBEES_ISIN
    ]
    assert [(e.successor_isin, e.effective_date, e.factor) for e in entries] == [
        (NIFTYBEES_ISIN, FUND_SWITCH, None)
    ]


async def test_niftybees_trades_before_2019_12_20_through_the_reviewed_succession(
    db_session: AsyncSession,
) -> None:
    """Before this milestone, NIFTYBEES was looked up by today's ISIN, which
    has no bar before 2019-12-20: the Nifty leg was ineligible and every month
    before 2020 was cash.

    Through the succession, the leg trades the old listing until the switch
    and the new one after it, and the backtester holds **one position**
    across the change: one entry in November 2019, under the chain head's id,
    no removal and no decline. Prices are flat at ₹100 and the index rises,
    so the Nifty leg wins every month with midcap and gold absent.
    """
    days = weekdays(date(2018, 11, 1), 320)
    assert FUND_SWITCH in days and days[-1] > date(2020, 1, 1)
    for i, day in enumerate(days):
        db_session.add(
            MarketSeriesPoint(
                series_key=NIFTY,
                trade_date=day,
                value=Decimal(10000 + 10 * i),
                source="test",
                updated_at=NOW,
            )
        )
    old = await make_etf(db_session, symbol="NIFTYBEES", isin=OLD_NIFTYBEES_ISIN)
    new = await make_etf(db_session, symbol="NIFTYBEES", isin=NIFTYBEES_ISIN)
    for day in days:
        db_session.add(
            CandleDaily(
                instrument_id=old if day < FUND_SWITCH else new,
                trade_date=day,
                open=Decimal(100),
                high=Decimal(100),
                low=Decimal(100),
                close=Decimal(100),
                prev_close=Decimal(100),
                volume=int(TURNOVER_PER_DAY / 100),
                turnover=TURNOVER_PER_DAY,
                source="test",
            )
        )
    db_session.add(
        InstrumentSuccession(
            predecessor_id=old,
            successor_id=new,
            effective_date=FUND_SWITCH,
            rule="manual",
            status="active",
            price_factor=None,
            evidence="fixture: the reviewed NIFTYBEES transfer",
            detected_at=NOW,
        )
    )
    await db_session.commit()

    before = await ENTRANT.winner(PointInTimeData(db_session, date(2019, 12, 2)))
    after = await ENTRANT.winner(PointInTimeData(db_session, date(2020, 1, 1)))
    assert before is not None and (before.leg, before.instrument_id) == ("nifty_50", old)
    assert after is not None and (after.leg, after.instrument_id) == ("nifty_50", new)

    run = await run_simulation(
        db_session, DUAL_MOMENTUM, start=date(2019, 11, 1), end=days[-1], rates=RATES
    )
    assert run.declines == ()
    assert {fill.instrument_id for fill in run.fills} == {new}
    assert (run.fills[0].trade_date, run.fills[0].reason) == (date(2019, 11, 4), FillReason.ENTRY)
    assert FillReason.REMOVAL not in {fill.reason for fill in run.fills}
    assert [f.reason for f in run.fills].count(FillReason.ENTRY) == 1
