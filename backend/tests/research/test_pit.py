"""`PointInTimeData`: the contract is that the future cannot be reached.

Every fixture in this file deliberately contains rows **after** `AS_OF`. A
fixture whose candles all predate `as_of` cannot catch an off-by-one on the
upper bound -- the query would return the same thing whether the bound were
`<=`, `<`, or absent entirely -- so each test below states which row makes it
impossible to pass by luck.
"""

import ast
import inspect
import typing
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.corporate_actions.models import CorporateAction
from paperbull.market_data.corporate_actions.parser import ActionKind
from paperbull.market_data.corporate_actions.service import CorporateActionsService
from paperbull.market_data.instruments.models import Instrument, InstrumentSuccession
from paperbull.market_data.instruments.successions import ChainLink
from paperbull.market_data.series.keys import NIFTY_50
from paperbull.market_data.series.models import MarketSeriesPoint
from paperbull.market_data.sessions import AssetClass
from paperbull.platform.clock import IST, Clock
from paperbull.research import pit as pit_module
from paperbull.research.pit import MoodReading, PointInTimeData, Since, _AsOfClock
from paperbull.sentiment.mood.models import MarketMoodDay
from paperbull.sentiment.mood.score import Regime

NOW = datetime(2026, 11, 1, 9, 0, tzinfo=UTC)

# A Thursday, chosen so the surrounding weekdays below are genuinely
# consecutive trading days rather than a weekend in disguise.
AS_OF = date(2026, 10, 1)


# No shared instrument/candle factory exists in this test package (there is no
# tests/research/factories.py) -- these are minimal local stand-ins, matching
# the pattern already used by tests/research/test_universe.py and
# tests/market_data/test_candle_queries.py.
async def make_instrument(
    db_session: AsyncSession,
    *,
    symbol: str,
    isin: str,
    asset_class: str = AssetClass.NSE_EQUITY,
) -> Instrument:
    instrument = Instrument(
        isin=isin,
        symbol=symbol,
        name=symbol,
        series="EQ",
        symbol_as_of=date(2026, 1, 1),
        asset_class=asset_class,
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
    volume: int = 1000,
) -> CandleDaily:
    price = Decimal(close)
    candle = CandleDaily(
        instrument_id=instrument_id,
        trade_date=trade_date,
        open=price,
        high=price,
        low=price,
        close=price,
        prev_close=price,
        volume=volume,
        turnover=Decimal(volume) * price,
        source="test",
    )
    db_session.add(candle)
    await db_session.flush()
    return candle


async def make_action(
    db_session: AsyncSession,
    instrument: Instrument,
    *,
    ex_date: date,
    price_factor: str,
    kind: ActionKind = ActionKind.BONUS,
    subject: str = "Bonus 1:1",
) -> CorporateAction:
    action = CorporateAction(
        instrument_id=instrument.id,
        isin=instrument.isin,
        symbol=instrument.symbol,
        ex_date=ex_date,
        kind=kind.value,
        price_factor=Decimal(price_factor),
        subject=subject,
        created_at=NOW,
    )
    db_session.add(action)
    await db_session.flush()
    return action


async def make_series_point(
    db_session: AsyncSession, series_key: str, trade_date: date, *, value: str
) -> MarketSeriesPoint:
    point = MarketSeriesPoint(
        series_key=series_key,
        trade_date=trade_date,
        value=Decimal(value),
        source="test",
        updated_at=NOW,
    )
    db_session.add(point)
    await db_session.flush()
    return point


def _weekdays(anchor: date, count: int, *, step: int) -> list[date]:
    """`count` weekdays walking from `anchor` inclusive, returned chronologically.

    `step=-1` walks backwards. Weekends are skipped so the fixture dates read
    as real trading days; nothing in the query depends on that.
    """
    days: list[date] = []
    day = anchor
    while len(days) < count:
        if day.weekday() < 5:
            days.append(day)
        day += timedelta(days=step)
    return sorted(days)


# The fixture both Hypothesis properties run against: 60 weekdays ending on
# `AS_OF`, and 10 after it. Module constants rather than recomputed per
# example, because the expected answers below are derived from them and the
# two must not be able to drift apart.
_PROP_BEFORE = _weekdays(AS_OF, 60, step=-1)
_PROP_AFTER = _weekdays(AS_OF + timedelta(days=1), 10, step=1)
_PROP_ISIN = "INEPROP0001"


async def _seed_property_instrument(db_session: AsyncSession) -> Instrument:
    """Seed the property fixture once, idempotently.

    `db_session` is function-scoped, so under
    `suppress_health_check=[HealthCheck.function_scoped_fixture]` it is created
    once for the whole `@given` run and the rows persist between examples.
    Re-inserting would violate the primary key, so this checks first -- and the
    callers re-assert the row counts every example rather than trusting that
    this ran.
    """
    inst = (
        await db_session.scalars(select(Instrument).where(Instrument.isin == _PROP_ISIN))
    ).first()
    if inst is None:
        inst = await make_instrument(db_session, symbol="PROPCO", isin=_PROP_ISIN)
        for i, day in enumerate(_PROP_BEFORE + _PROP_AFTER):
            await make_candle(db_session, inst.id, day, close=f"{300 + i}.1111")
        await db_session.commit()
    return inst


async def _seed_property_series(db_session: AsyncSession) -> None:
    seeded = (
        await db_session.scalars(
            select(MarketSeriesPoint).where(MarketSeriesPoint.series_key == NIFTY_50)
        )
    ).first()
    if seeded is None:
        for i, day in enumerate(_PROP_BEFORE + _PROP_AFTER):
            await make_series_point(db_session, NIFTY_50, day, value=f"{25000 + i}.123456")
        await db_session.commit()


async def _count_candles(db_session: AsyncSession, instrument_id: int, *, after: bool) -> int:
    bound = CandleDaily.trade_date > AS_OF if after else CandleDaily.trade_date <= AS_OF
    return (
        await db_session.scalar(
            select(func.count())
            .select_from(CandleDaily)
            .where(CandleDaily.instrument_id == instrument_id, bound)
        )
    ) or 0


async def _count_series(db_session: AsyncSession, *, after: bool) -> int:
    bound = MarketSeriesPoint.trade_date > AS_OF if after else MarketSeriesPoint.trade_date <= AS_OF
    return (
        await db_session.scalar(
            select(func.count())
            .select_from(MarketSeriesPoint)
            .where(MarketSeriesPoint.series_key == NIFTY_50, bound)
        )
    ) or 0


# ---------------------------------------------------------------------------
# The whole contract, asserted directly
# ---------------------------------------------------------------------------


async def test_no_returned_candle_post_dates_as_of(db_session: AsyncSession) -> None:
    """The whole contract, asserted directly.

    **The rows that make passing-by-luck impossible are 2026-10-02 and
    2026-10-05**: they exist in `candles_daily`, the `lookback` asked for is
    larger than the whole fixture, and so an accessor with no upper bound (or
    a bound on the wrong column) would return six candles instead of four.
    The assertion on the raw table count below proves those two rows are
    really there, so this test cannot pass because the fixture was empty.
    """
    inst = await make_instrument(db_session, symbol="PITCO", isin="INEPIT00001")
    for day, close in (
        (date(2026, 9, 28), "101.1111"),
        (date(2026, 9, 29), "102.2222"),
        (date(2026, 9, 30), "103.3333"),
        (AS_OF, "104.4444"),
        (date(2026, 10, 2), "105.5555"),
        (date(2026, 10, 5), "106.6666"),
    ):
        await make_candle(db_session, inst.id, day, close=close)
    await db_session.commit()

    stored = await db_session.scalar(
        select(func.count())
        .select_from(CandleDaily)
        .where(CandleDaily.instrument_id == inst.id, CandleDaily.trade_date > AS_OF)
    )
    assert stored == 2, "the fixture must contain future candles or this test is vacuous"

    out = await PointInTimeData(db_session, AS_OF).candles(inst.id, 10)

    assert [c.trade_date for c in out] == [
        date(2026, 9, 28),
        date(2026, 9, 29),
        date(2026, 9, 30),
        AS_OF,
    ]
    assert all(c.trade_date <= AS_OF for c in out)


async def test_the_candle_on_as_of_itself_is_included(db_session: AsyncSession) -> None:
    """The upper bound is at-or-before, not strictly-before.

    **The row that makes passing-by-luck impossible is the candle dated
    2026-10-01, exactly `as_of`** -- without it, `<=` and `<` return the same
    three candles. **The row that stops this being caught for the wrong
    reason is 2026-09-28**: it keeps the `LIMIT 3` satisfiable under the
    sabotage, so the failure is the window having slid back a day and not
    merely the list having come up short.
    """
    inst = await make_instrument(db_session, symbol="EDGECO", isin="INEEDGE0001")
    for day, close in (
        (date(2026, 9, 28), "201.1111"),
        (date(2026, 9, 29), "202.2222"),
        (date(2026, 9, 30), "203.3333"),
        (AS_OF, "204.4444"),
        (date(2026, 10, 2), "205.5555"),
    ):
        await make_candle(db_session, inst.id, day, close=close)
    await db_session.commit()

    out = await PointInTimeData(db_session, AS_OF).candles(inst.id, 3)

    assert [c.trade_date for c in out] == [date(2026, 9, 29), date(2026, 9, 30), AS_OF]
    assert out[-1].close == Decimal("204.4444")


@pytest.mark.timeout(120)
@settings(
    deadline=None, max_examples=100, suppress_health_check=[HealthCheck.function_scoped_fixture]
)
@given(offset=st.integers(min_value=1, max_value=400))
async def test_nothing_after_as_of_is_ever_returned_for_any_lookback(
    db_session: AsyncSession, offset: int
) -> None:
    """A property, not an example.

    An accessor that leaks the future on one particular lookback length and
    not others is exactly the bug this class exists to prevent, and a single
    example would not find it.

    The fixture is **60 weekdays ending on `AS_OF` plus 10 weekdays after it**,
    in `candles_daily` and in `market_series` alike, and the expected length is
    the literal `min(offset, 60)`. That literal is what gives the property
    teeth: for every `offset` from 61 to 400 the answer must be exactly 60, and
    an accessor whose upper bound leaked would return 70. The `assert out`
    keeps it from being satisfied by returning nothing, and the **four `==`
    assertions on the raw tables** -- two per table, before and after `AS_OF`
    -- keep the fixture itself from going vacuous. `db_session` is shared
    across examples under `suppress_health_check`, so the seeding runs once
    and every example re-checks it.

    Both tables get the same guard deliberately. An earlier version asserted
    the counts for `candles_daily` only, and a vacuous `market_series` fixture
    combined with a dropped series bound passed -- latent shape 3, in the half
    of the test that was added last.
    """
    inst = await _seed_property_instrument(db_session)
    await _seed_property_series(db_session)

    assert await _count_candles(db_session, inst.id, after=True) == 10, (
        "the candle fixture lost its future rows -- the property would be vacuous"
    )
    assert await _count_candles(db_session, inst.id, after=False) == 60
    assert await _count_series(db_session, after=True) == 10, (
        "the series fixture lost its future rows -- the property would be vacuous"
    )
    assert await _count_series(db_session, after=False) == 60

    pit = PointInTimeData(db_session, AS_OF)
    out = await pit.candles(inst.id, offset)

    assert out, "an empty list satisfies 'nothing after as_of' trivially"
    assert len(out) == min(offset, 60)
    assert max(c.trade_date for c in out) <= AS_OF
    assert out[-1].trade_date == AS_OF
    assert [c.trade_date for c in out] == sorted(c.trade_date for c in out)

    # The same bound on the second table this class reads, driven by the same
    # `offset`, because `market_series` has its own `trade_date` filter and a
    # leak there would be just as invisible in a figure.
    points = await pit.index_series(NIFTY_50, offset)
    assert points, "an empty list satisfies 'nothing after as_of' trivially"
    assert len(points) == min(offset, 60)
    assert max(p.trade_date for p in points) <= AS_OF
    assert points[-1].trade_date == AS_OF


@pytest.mark.timeout(120)
@settings(
    deadline=None, max_examples=100, suppress_health_check=[HealthCheck.function_scoped_fixture]
)
@given(offset=st.integers(min_value=-120, max_value=120))
async def test_candles_since_never_reaches_past_as_of_for_any_since(
    db_session: AsyncSession, offset: int
) -> None:
    """`since` is a lower bound, and the property is that it cannot act as an
    upper one.

    `offset` sweeps `since` from 120 days **before** `AS_OF` to 120 days
    **after** it, so the three regimes the reviewer asked for are all covered
    by construction: well before the earliest candle (the full 60 come back),
    straddling the window (a prefix is trimmed), and past `AS_OF` entirely
    (nothing comes back, because the upper bound still applies).

    The assertion is an exact list of dates computed from the fixture literal
    -- `[d for d in BEFORE if d >= since]` -- not merely `max(...) <= AS_OF`,
    which a method returning `[]` would satisfy at every offset. The subset
    check is stated separately anyway because it is the invariant the module
    docstring claims, and it must hold even where the exact list is empty.
    """
    since = AS_OF + timedelta(days=offset)
    inst = await _seed_property_instrument(db_session)

    assert await _count_candles(db_session, inst.id, after=True) == 10, (
        "the fixture lost its future candles -- the property would be vacuous"
    )

    out = await PointInTimeData(db_session, AS_OF).candles_since(inst.id, Since(since))
    dates = [c.trade_date for c in out]

    assert dates == [day for day in _PROP_BEFORE if day >= since]
    assert set(dates) <= set(_PROP_BEFORE), "a candle outside the at-or-before window came back"
    assert all(day <= AS_OF for day in dates)
    assert all(day >= since for day in dates)


# ---------------------------------------------------------------------------
# Corporate actions: the adjustment, and the point-in-time half of it
# ---------------------------------------------------------------------------


async def test_prices_are_corporate_action_adjusted(db_session: AsyncSession) -> None:
    """A 1:1 bonus (`price_factor` 0.5) halves the pre-ex-date close.

    Reads the factor from `corporate_actions` and goes through
    `apply_price_factors` -- so if that function's reciprocal convention ever
    flips, this fails rather than silently doubling every historical price.

    **The row that makes passing-by-luck impossible is the 2026-09-24 candle
    at 1279.3333 against the 2026-09-25 factor of 0.5.** `1279.3333 * 0.5` is
    `639.66665` exactly, so the expected `639.6667`:

    - is not representable at 2dp or 3dp, which is the trap that made this
      project's 20th mutation unfireable (`Decimal` equality is value-based,
      so a fixture like `1280.00` would pass at any neighbouring scale);
    - pins `ROUND_HALF_UP` specifically -- `ROUND_HALF_EVEN` gives
      `639.6666`;
    - and is nowhere near the inverted answer `2558.6666`, so a reciprocal
      flip cannot survive it.

    The 2026-10-01 candle is the control: its `trade_date` is after the
    ex-date, so the market had already re-priced it and the factor must
    **not** be applied again. Its volume is 1500 rather than 1000 so that
    "unchanged" and "divided by 0.5" are different numbers on both candles.
    """
    inst = await make_instrument(db_session, symbol="BONUSCO", isin="INEBONUS001")
    await make_candle(db_session, inst.id, date(2026, 9, 24), close="1279.3333", volume=1000)
    await make_candle(db_session, inst.id, AS_OF, close="641.2345", volume=1500)
    await make_action(db_session, inst, ex_date=date(2026, 9, 25), price_factor="0.5")
    await db_session.commit()

    out = await PointInTimeData(db_session, AS_OF).candles(inst.id, 10)

    assert [c.trade_date for c in out] == [date(2026, 9, 24), AS_OF]
    assert out[0].close == Decimal("639.6667"), "the pre-ex-date close was not halved"
    assert out[0].open == Decimal("639.6667")
    assert out[0].high == Decimal("639.6667")
    assert out[0].low == Decimal("639.6667")
    assert out[0].volume == 2000, "a 1:1 bonus doubles the share count"
    assert out[1].close == Decimal("641.2345"), "an on-or-after-ex-date candle was re-adjusted"
    assert out[1].volume == 1500


async def test_a_factor_whose_ex_date_is_after_as_of_is_not_applied(
    db_session: AsyncSession,
) -> None:
    """Point-in-time applies to corporate actions too, and this is the subtle
    half: on 2026-10-01 a split with an ex-date of 2026-10-15 had not
    happened, so adjusting for it is lookahead wearing an accountant's hat.

    **The row that makes passing-by-luck impossible is the corporate action
    dated 2026-10-15 with a factor of 0.2** -- a factor of 1 would make the
    filter unobservable, and a factor on-or-before `as_of` would be legitimate
    to apply. The 2026-09-24 candle is strictly before that ex-date, so
    `apply_price_factors` *would* act on it the moment the ex-date filter went
    away: `1279.3333 * 0.2 == 255.8667`, five times too low.
    """
    inst = await make_instrument(db_session, symbol="SPLITCO", isin="INESPLIT001")
    await make_candle(db_session, inst.id, date(2026, 9, 24), close="1279.3333", volume=1000)
    await make_action(
        db_session,
        inst,
        ex_date=date(2026, 10, 15),
        price_factor="0.2",
        kind=ActionKind.SPLIT,
        subject="Face Value Split From Rs 10/- Per Share To Rs 2/- Per Share",
    )
    await db_session.commit()

    out = await PointInTimeData(db_session, AS_OF).candles(inst.id, 10)

    assert len(out) == 1
    assert out[0].close == Decimal("1279.3333"), "a split that had not happened yet was applied"
    assert out[0].volume == 1000


async def test_a_factor_whose_ex_date_is_exactly_as_of_is_applied(
    db_session: AsyncSession,
) -> None:
    """The boundary of the previous test, in the other direction.

    A bonus going ex **on** `as_of` has happened by `as_of`: the market opened
    that morning already trading ex-bonus, which is why
    `market_data/candles/queries.py::load_candles` fences its own factors at
    `ex_date <= today` and not `<`. So the pre-ex history must be restated.

    **The row that makes passing-by-luck impossible is the corporate action
    with `ex_date == AS_OF` paired with the 2026-09-30 candle**: the action
    survives the `ex_date <= as_of` fence only on the `<=`, and the candle is
    strictly before the ex-date so `apply_price_factors` can observe it. With
    the fence narrowed to `<` the factor vanishes and 2026-09-30 stays at
    1279.3333. The 2026-10-01 candle is the control for the other convention:
    it is *on* the ex-date, already ex-priced, and must come back untouched.
    """
    inst = await make_instrument(db_session, symbol="EXDAYCO", isin="INEEXDAY001")
    await make_candle(db_session, inst.id, date(2026, 9, 30), close="1279.3333", volume=1000)
    await make_candle(db_session, inst.id, AS_OF, close="641.2345", volume=1500)
    await make_action(db_session, inst, ex_date=AS_OF, price_factor="0.5")
    await db_session.commit()

    out = await PointInTimeData(db_session, AS_OF).candles(inst.id, 10)

    assert [c.trade_date for c in out] == [date(2026, 9, 30), AS_OF]
    assert out[0].close == Decimal("639.6667"), "a bonus going ex on as_of was treated as future"
    assert out[0].volume == 2000
    assert out[1].close == Decimal("641.2345")
    assert out[1].volume == 1500


async def test_a_dividend_does_not_adjust_a_price(db_session: AsyncSession) -> None:
    """`price_factors` selects only splits and bonuses, and this pins that we

    read it rather than the whole `corporate_actions` table. A dividend row
    carries no `price_factor` at all, and a query that forgot the `kind`
    filter would hit `None` rather than return a wrong number -- a crash is a
    failure too, but the assertion is on the price so the reason is legible.
    """
    inst = await make_instrument(db_session, symbol="DIVCO", isin="INEDIV00001")
    await make_candle(db_session, inst.id, date(2026, 9, 24), close="1279.3333")
    action = CorporateAction(
        instrument_id=inst.id,
        isin=inst.isin,
        symbol=inst.symbol,
        ex_date=date(2026, 9, 25),
        kind=ActionKind.DIVIDEND.value,
        price_factor=None,
        dividend_amount=Decimal("12.5000"),
        subject="Dividend Rs 12.50 Per Share",
        created_at=NOW,
    )
    db_session.add(action)
    await db_session.commit()

    out = await PointInTimeData(db_session, AS_OF).candles(inst.id, 10)
    assert out[0].close == Decimal("1279.3333")


# ---------------------------------------------------------------------------
# The universe, and the index series
# ---------------------------------------------------------------------------


async def test_the_universe_is_the_one_at_as_of(db_session: AsyncSession) -> None:
    """`universe()` takes its date from `as_of` and nowhere else.

    **The row that makes passing-by-luck impossible is IPOCO, listed
    2026-10-02 -- one day after `as_of`, and in the past relative to the wall
    clock.** That gap is the whole design of this fixture, and it has to stay:
    the substitutions worth catching here are `as_of` → `date.today()` and
    `as_of` → `as_of + 1 day`, and a listing date must fall *between* `as_of`
    and today for either to change the answer.

    An earlier version used 2026-12-01, which is after `as_of` **and** after
    today, so `universe_at(session, date.today())` excluded IPOCO just as
    `universe_at(session, AS_OF)` did and the test passed under exactly the
    substitution its own docstring named. Caught in review.

    `universe()` is also the one accessor whose point-in-time-ness is wholly
    delegated -- `universe_at` is Task 2's, and the AST fence below does not
    cover it because it issues no `select` here -- so this is the only guard
    on that hand-off.
    """
    listed = await make_instrument(db_session, symbol="OLDCO", isin="INEOLD00001")
    listed.listing_date = date(2020, 1, 1)
    future = await make_instrument(db_session, symbol="IPOCO", isin="INEIPO00001")
    future.listing_date = date(2026, 10, 2)
    await db_session.commit()

    assert AS_OF < future.listing_date < datetime.now(UTC).astimezone(IST).date(), (
        "IPOCO must list after as_of but before today, or a date.today() "
        "substitution passes this test"
    )

    members = await PointInTimeData(db_session, AS_OF).universe()
    ids = {m.instrument_id for m in members}
    assert listed.id in ids
    assert future.id not in ids, "an instrument that had not listed yet leaked into the universe"


async def test_the_index_universe_is_the_one_at_as_of(db_session: AsyncSession) -> None:
    """`index_universe()` hands `self._session`/`self._as_of` straight to
    `index_universe_at` (M3c Task 1) -- it issues no `select` of its own, so
    the AST fence below does not cover it, exactly as it does not cover
    `universe()` above. This is the one behavioural guard on that hand-off.

    **The row that makes passing-by-luck impossible is BBB's candle the day
    *after* `as_of`, with a turnover far larger than anything else in the
    fixture.** AAA's 20 sessions up to and including `as_of` out-turn BBB's
    over the same window; if the delegation leaked `as_of` -- substituted
    `date.today()`, forgot the argument, or read the session without the
    bound at all -- BBB's oversized future candle would win the ranking
    outright and either displace AAA from first place or widen the universe
    to include a session that had not happened yet. Either failure is a
    different symbol in first place, not merely a different count.
    """
    aaa = await make_instrument(db_session, symbol="AAA", isin="INEAAA00001")
    bbb = await make_instrument(db_session, symbol="BBB", isin="INEBBB00001")
    for offset in range(20):
        day = AS_OF - timedelta(days=offset)
        await make_candle(db_session, aaa.id, day, close="100", volume=500)
        await make_candle(db_session, bbb.id, day, close="100", volume=100)
    await make_candle(db_session, bbb.id, AS_OF + timedelta(days=1), close="100", volume=999_999)
    await db_session.commit()

    members = await PointInTimeData(db_session, AS_OF).index_universe(size=2)
    assert [m.symbol for m in members] == ["AAA", "BBB"]


async def test_the_listing_is_the_one_trading_at_as_of(db_session: AsyncSession) -> None:
    """`listing()` delegates to `chains.listing_at` and issues no `select`, so
    the AST fence below cannot see it. This is the behavioural guard on the
    hand-off, the third after `universe()` and `index_universe()`.

    **The row that makes passing-by-luck impossible is the succession dated
    2026-10-02**: one day after `as_of`, before today. Named by the new ISIN,
    the company traded as the old listing on `as_of`; a `date.today()`
    substitution, or `as_of + 1`, answers with the new one.
    """
    old = await make_instrument(db_session, symbol="ETFCO", isin="INFETFC01011")
    new = await make_instrument(db_session, symbol="ETFCO", isin="INFETFC02029")
    switch = date(2026, 10, 2)
    await make_candle(db_session, old.id, AS_OF, close="100")
    await make_candle(db_session, new.id, switch, close="100")
    db_session.add(
        InstrumentSuccession(
            predecessor_id=old.id,
            successor_id=new.id,
            effective_date=switch,
            rule="manual",
            status="active",
            price_factor=None,
            evidence="fixture",
            detected_at=datetime(2026, 11, 1, tzinfo=UTC),
        )
    )
    await db_session.commit()
    assert AS_OF < switch < datetime.now(UTC).astimezone(IST).date()

    assert await PointInTimeData(db_session, AS_OF).listing(new.isin) == old.id
    assert await PointInTimeData(db_session, switch).listing(new.isin) == new.id
    assert await PointInTimeData(db_session, switch).listing(old.isin) == new.id
    assert await PointInTimeData(db_session, AS_OF).listing("INFNOSUCH011") is None


async def test_a_succession_factor_is_fenced_in_pit_itself(db_session: AsyncSession) -> None:
    """`_price_factors`' succession clause carries its own `<= self._as_of`.

    `chain_at` already drops a link effective after `as_of`, so through the
    supported path this fence is redundant, and only a direct call can
    witness it (review finding 1, the same shape as `backtest.py`'s
    entry-day backstop test). Handed a chain whose second link is effective
    the day after `as_of`, with a reviewed factor of 0.2, `_price_factors`
    must return nothing; on `as_of` itself the factor is in force.
    """
    old = await make_instrument(db_session, symbol="FENCECO", isin="INEFENC01011")
    new = await make_instrument(db_session, symbol="FENCECO", isin="INEFENC01029")
    await db_session.commit()
    chain = (
        ChainLink(old.id, None, None),
        ChainLink(new.id, date(2026, 10, 2), Decimal("0.2")),
    )

    assert await PointInTimeData(db_session, AS_OF)._price_factors(chain) == []
    assert await PointInTimeData(db_session, date(2026, 10, 2))._price_factors(chain) == [
        (date(2026, 10, 2), Decimal("0.2"))
    ]


async def test_the_index_series_stops_at_as_of(db_session: AsyncSession) -> None:
    """`market_series` has its own `trade_date` bound and its own off-by-one.

    **The rows that make passing-by-luck impossible are 2026-10-02 and
    2026-10-05 (an unbounded read returns six points) and the point dated
    exactly 2026-10-01 (a `<` bound drops it and slides the window back onto
    2026-09-28).** The `lookback` of 3 is deliberately smaller than the
    at-or-before count so the slide is observable as a different window rather
    than a shorter list.
    """
    for day, value in (
        (date(2026, 9, 28), "25001.123456"),
        (date(2026, 9, 29), "25002.123456"),
        (date(2026, 9, 30), "25003.123456"),
        (AS_OF, "25004.123456"),
        (date(2026, 10, 2), "25005.123456"),
        (date(2026, 10, 5), "25006.123456"),
    ):
        await make_series_point(db_session, NIFTY_50, day, value=value)
    await db_session.commit()

    pit = PointInTimeData(db_session, AS_OF)

    windowed = await pit.index_series(NIFTY_50, 3)
    assert [p.trade_date for p in windowed] == [date(2026, 9, 29), date(2026, 9, 30), AS_OF]
    assert windowed[-1].value == Decimal("25004.123456")
    assert windowed[-1].series_key == NIFTY_50

    everything = await pit.index_series(NIFTY_50, 50)
    assert [p.trade_date for p in everything] == [
        date(2026, 9, 28),
        date(2026, 9, 29),
        date(2026, 9, 30),
        AS_OF,
    ]


async def test_an_unknown_series_key_is_empty_not_an_error(db_session: AsyncSession) -> None:
    """`market_series` holds non-index keys too (`india_vix`, `pcr:nifty`, the

    `global:` block), so this accessor does not police the key against a
    whitelist -- there is no single canonical set of them in `series/keys.py`
    and a whitelist would silently refuse any series added later. An unknown
    key is simply a series with no points.
    """
    await make_series_point(db_session, NIFTY_50, AS_OF, value="25004.123456")
    await db_session.commit()

    assert await PointInTimeData(db_session, AS_OF).index_series("index:nope", 10) == []


# ---------------------------------------------------------------------------
# The structural guarantee itself
# ---------------------------------------------------------------------------


def test_no_accessor_can_be_handed_a_date() -> None:
    """A **signature tripwire**, and this docstring is careful about what it is not.

    It catches the obvious regression -- someone adding an `end`, `until` or
    `as_of` parameter to an accessor -- cheaply, by reading annotations. It
    does **not** enforce the module's guarantee, and review proved that twice
    by writing methods that pass it:

    - `all_candles(self, instrument_id: int)` with no date bound at all,
      returning post-`as_of` rows. No parameter is dated, so nothing here
      objects.
    - `candles_until(self, instrument_id: int, end: str)` filtering on
      `date.fromisoformat(end)`. The bound arrives as a `str`.

    A later whole-branch review added a third and fourth of the same family,
    both of which pass this test for the same reason -- no parameter is dated:
    an unfenced `select(CandleDaily.close)` and an unfenced
    `select(CandleMinute)`. Those two also defeated the AST test, which is
    review finding F3; see
    `test_the_fence_matcher_sees_both_select_spellings_and_an_unknown_model`.

    `test_every_time_series_query_is_fenced_at_as_of` is what actually
    enforces the guarantee, by reading the queries rather than the signatures.
    Both are kept: this one names the offending parameter directly, which the
    AST test cannot, and it is the one that fires first on the most likely
    mistake.

    `Since` is allowed by identity, because a lower bound cannot extend a
    window whose far end is already `as_of`. Any *other* date-based `NewType`
    -- an `Until = NewType("Until", date)`, say -- is still rejected via
    `__supertype__`, so the exemption is for this one declared meaning and not
    for the technique.
    """
    dated = (date, datetime, date | None, datetime | None)
    offenders: list[str] = []
    for name, member in inspect.getmembers(PointInTimeData, inspect.isfunction):
        if name.startswith("_"):
            continue
        hints = typing.get_type_hints(member)
        for param, annotation in hints.items():
            if param == "return" or annotation is Since:
                continue
            # `__supertype__` is how a NewType reports what it wraps, so a
            # second date-based NewType cannot smuggle an upper bound past the
            # `Since` exemption.
            if annotation in dated or getattr(annotation, "__supertype__", None) in dated:
                offenders.append(f"{name}({param}: {annotation})")
        # Defaults as well as annotations, because the global constraint names
        # a default argument specifically: `date.today()` evaluated once at
        # import time is the classic way a wall clock gets into a module
        # without any parameter ever looking temporal at the call site.
        for param_name, parameter in inspect.signature(member).parameters.items():
            if isinstance(parameter.default, date | datetime):
                offenders.append(f"{name}({param_name}={parameter.default!r})")
    assert offenders == [], f"an accessor can be handed a date: {offenders}"


_TIME_SERIES_MODELS = frozenset({"CandleDaily", "MarketSeriesPoint"})
"""The models `pit.py` is **known** to select, and the completeness guard in
`test_every_time_series_query_is_fenced_at_as_of` requires the walk to find
*exactly* this set.

It is deliberately not used to filter the matchers below, and that distinction
is the whole of review finding F3. Filtering *to* this set made the guard
unable to notice a model it did not already know: an unfenced
`select(CandleMinute)` was removed from the walk's answer before the
comparison, so it passed -- while `candles_1m` is live (written by
`market_data/candles/queries.py:118`, read by `trading/opening.py`,
`trading/sweeps.py` and `trading/reconcile.py`). An unexpected model now fails
closed, and adding one to `pit.py` means adding it here in the same commit,
with the fence that justifies it.
"""


def _model_base(node: ast.expr) -> str | None:
    """The model a `select(...)` argument reads from, or `None`.

    **Both spellings count, and reading only the first is how an unfenced
    accessor stayed invisible to the test documented as the enforcement.**
    `select(CandleDaily)` is an `ast.Name`; `select(CandleDaily.close)` -- the
    **house idiom** for a single-column read, used at `trading/pricing.py`,
    `trading/opening.py:50`, `trading/sweeps.py:751` and
    `research/backtest.py:_trading_days` -- is an `ast.Attribute` whose
    `.value` is that name. They are the same query as far as lookahead goes.

    The leading-capital test is what separates a model from a local: `select`
    in this module is only ever handed an ORM class, and `select(rows)` is not
    a shape worth guessing at. It is a convention rather than a proof, and it
    is stated here rather than silently relied on.
    """
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
        node = node.value
    if isinstance(node, ast.Name) and node.id[:1].isupper():
        return node.id
    return None


def _selected_models(node: ast.AST) -> set[str]:
    """Every model this subtree passes to `select(...)`, filtered by nothing.

    Every argument, not only the first: `select(Instrument.id, CandleMinute.close)`
    is two reads, and the second is the one that matters.
    """
    return {
        base
        for call in ast.walk(node)
        if isinstance(call, ast.Call)
        and isinstance(call.func, ast.Name)
        and call.func.id == "select"
        for argument in call.args
        if (base := _model_base(argument)) is not None
    }


def _models_fenced_at_as_of(node: ast.AST) -> set[str]:
    """Models this subtree compares as `<Model>.<col> <= self._as_of`.

    Unfiltered for the same reason as `_selected_models`: a correctly fenced
    new model must be *recognised* as fenced, or the fence check would report
    it missing and the real completeness decision would be hidden behind a
    false positive.
    """
    fenced: set[str] = set()
    for compare in ast.walk(node):
        if not isinstance(compare, ast.Compare) or len(compare.ops) != 1:
            continue
        if not isinstance(compare.ops[0], ast.LtE):
            continue
        left, right = compare.left, compare.comparators[0]
        if not isinstance(left, ast.Attribute):
            continue
        model = _model_base(left)
        if model is None:
            continue
        if (
            isinstance(right, ast.Attribute)
            and right.attr == "_as_of"
            and isinstance(right.value, ast.Name)
            and right.value.id == "self"
        ):
            fenced.add(model)
    return fenced


def test_every_time_series_query_is_fenced_at_as_of() -> None:
    """**This is the test that actually enforces the guarantee.**

    It reads `pit.py`'s source rather than its signatures, and requires that
    any function selecting a model also compares that model's date column
    `<=` `self._as_of` in the same function. Both sabotages that defeated the
    signature tripwire are caught here: `all_candles` selects `CandleDaily`
    and fences nothing, and `candles_until` fences against
    `date.fromisoformat(end)` rather than `self._as_of`.

    **Two more sabotages used to defeat *this* test, and they are review
    finding F3 -- "a structural test whose matcher is narrower than the
    construct it polices", the eighth shape in this project's non-firing
    catalogue.** Both were measured at 0 of 20 pit tests firing:

    - an unfenced `select(CandleDaily.close)` accessor, invisible because the
      matcher required an `ast.Name` first argument while a column reference
      is an `ast.Attribute` -- and that is the *house* idiom for a
      single-column read, not an exotic spelling;
    - an unfenced `select(CandleMinute)` accessor, invisible because the
      completeness guard below compared against `_TIME_SERIES_MODELS` after
      the matcher had already filtered *to* it, so a third model was removed
      before it could be noticed.

    `_model_base` closes the first and the unfiltered matchers close the
    second; `test_the_fence_matcher_sees_both_select_spellings_and_an_unknown_model`
    is what keeps them closed, because `pit.py` itself contains neither
    spelling and so cannot witness its own matcher.

    It is a syntactic check and therefore has three honest limits, stated here
    so a future failure is diagnosed rather than deleted:

    - **It will fire on a legitimate refactor** -- hoisting the bound into a
      helper such as `self._fence(CandleDaily.trade_date)` is a real
      improvement that this test would reject. That is deliberate: it fails
      *closed*, so hiding the fence has to be argued for rather than slipped
      in. The fix in that case is to teach this test the new shape, in the
      same commit, not to drop it.
    - **It cannot see a bound that is semantically wrong but syntactically
      right** -- `<= self._as_of` on the wrong column, say. The example tests
      and the Hypothesis properties are what cover that; this one covers the
      bound's *existence*, which is what the two surviving sabotages attacked.
    - **A method that issues no `select(...)` of its own is invisible to this
      walk by construction, and two such methods now exist** -- `universe()`
      and `index_universe()` both delegate (to `universe_at` and
      `index_universe_at`), so `_selected_models` finds nothing in either and
      neither can ever be reported here, fenced or not. Their
      point-in-time-ness is real but is proven **behaviourally**, by
      `test_the_universe_is_the_one_at_as_of` and
      `test_the_index_universe_is_the_one_at_as_of`, each of which fails when
      `self._as_of` is swapped for a wall-clock date. So the guarantee is
      layered rather than absent -- but a third delegating accessor added
      without its own behavioural test would be covered by **nothing**, and
      this test's silence would not say so. It passing is not evidence about
      any delegating method.

      **A third and a fourth delegation now exist (ISIN successions, Task 3),
      each with its own behavioural test.** `listing()` delegates to
      `chains.listing_at`: `test_the_listing_is_the_one_trading_at_as_of`.
      And `candles`/`candles_since` take their *chain* from `chains.chain_at`
      before the fenced `select` this walk does see: the fence on the chain
      is covered by `test_chains.py`'s
      `test_truncating_every_row_after_as_of_changes_no_read`, not here.

      **A fifth (M3e Task 2): `mood()` delegates to `mood_on_or_before`**,
      which reads `market_mood_daily` on or before a date, so the exact-date
      check is in `mood()` and invisible here. Its covers are
      `test_mood_is_the_row_for_exactly_as_of_and_later_rows_change_nothing`
      and `test_mood_never_falls_back_to_yesterday`. `rewind()` issues its
      own fenced `select(CandleDaily.trade_date)`, which this walk does see.
    """
    tree = ast.parse(Path(inspect.getfile(pit_module)).read_text())
    unfenced: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        missing = _selected_models(node) - _models_fenced_at_as_of(node)
        if missing:
            unfenced.append(f"{node.name} selects {sorted(missing)} without `<= self._as_of`")
    assert unfenced == [], f"a time-series query is not fenced at as_of: {unfenced}"

    # The check is only as good as its ability to see the queries at all, so
    # pin that it found exactly the models it should -- no fewer (a renamed
    # model or a changed call shape would silently make this test vacuous,
    # shape 3) and **no more** (an unrecognised model must fail closed here
    # rather than be filtered out of the comparison, which is F3's second
    # half). Adding a model to `pit.py` means adding it to
    # `_TIME_SERIES_MODELS` in the same commit, with its fence.
    assert _selected_models(tree) == set(_TIME_SERIES_MODELS), (
        "the AST walk found a different set of selected models than expected: "
        "either it stopped seeing this module's queries, or `pit.py` acquired "
        "a model this test has never been told how to fence"
    )


def test_the_fence_matcher_sees_both_select_spellings_and_an_unknown_model() -> None:
    """The fence test's matcher, pinned against the two sabotages that beat it.

    **`pit.py` cannot witness this.** Every select in it is
    `select(<Model>)` on one of two known models, so the matcher could be
    narrowed back to an `ast.Name` first argument, or re-filtered to
    `_TIME_SERIES_MODELS`, and all 20 pit tests would still pass -- which is
    precisely how review finding F3 came to exist. The witness has to be
    source the matcher is pointed at, so it is written here.

    The two sabotaged accessors are reproduced verbatim from the review, plus
    a correctly fenced third so the matcher is pinned as discriminating and
    not merely permissive: a `_models_fenced_at_as_of` that returned every
    model it saw would satisfy the first two assertions and fail the last.
    """
    source = (
        "class Leaky:\n"
        "    async def latest_close(self, instrument_id: int) -> Decimal | None:\n"
        "        return await self._session.scalar(\n"
        "            select(CandleDaily.close)\n"
        "            .where(CandleDaily.instrument_id == instrument_id)\n"
        "            .order_by(CandleDaily.trade_date.desc())\n"
        "            .limit(1)\n"
        "        )\n"
        "\n"
        "    async def minute_bars(self, instrument_id: int) -> list[CandleMinute]:\n"
        "        return list(\n"
        "            (\n"
        "                await self._session.scalars(\n"
        "                    select(CandleMinute).where(\n"
        "                        CandleMinute.instrument_id == instrument_id\n"
        "                    )\n"
        "                )\n"
        "            ).all()\n"
        "        )\n"
        "\n"
        "    async def fenced_close(self, instrument_id: int) -> Decimal | None:\n"
        "        return await self._session.scalar(\n"
        "            select(CandleDaily.close).where(\n"
        "                CandleDaily.instrument_id == instrument_id,\n"
        "                CandleDaily.trade_date <= self._as_of,\n"
        "            )\n"
        "        )\n"
    )
    tree = ast.parse(source)
    functions = {
        node.name: node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
    }
    assert set(functions) == {"latest_close", "minute_bars", "fenced_close"}

    # 1. The `select(Model.column)` spelling is seen at all -- the matcher
    #    used to require an `ast.Name` and this returned an empty set.
    assert _selected_models(functions["latest_close"]) == {"CandleDaily"}
    assert _models_fenced_at_as_of(functions["latest_close"]) == set()

    # 2. A model outside `_TIME_SERIES_MODELS` is seen rather than filtered
    #    away -- `CandleMinute` is a real, live table.
    assert _selected_models(functions["minute_bars"]) == {"CandleMinute"}
    assert "CandleMinute" not in _TIME_SERIES_MODELS
    assert _models_fenced_at_as_of(functions["minute_bars"]) == set()

    # 3. ... and a genuine fence is still recognised, so the matcher
    #    discriminates instead of reporting everything unfenced.
    assert _selected_models(functions["fenced_close"]) == {"CandleDaily"}
    assert _models_fenced_at_as_of(functions["fenced_close"]) == {"CandleDaily"}

    # The fence test's own expression, so this pins what that test computes
    # and not merely what the two helpers return in isolation.
    unfenced = {
        name: sorted(_selected_models(node) - _models_fenced_at_as_of(node))
        for name, node in functions.items()
    }
    assert unfenced == {
        "latest_close": ["CandleDaily"],
        "minute_bars": ["CandleMinute"],
        "fenced_close": [],
    }


async def test_the_corporate_actions_service_is_built_with_an_as_of_clock(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The clock *wiring*, not the clock class.

    `test_the_internal_clock_is_pinned_to_as_of_in_both_ist_and_utc`
    constructs `_AsOfClock` directly and says nothing about whether
    `PointInTimeData` uses it. Review showed that gap is real: replacing
    `_AsOfClock(self._as_of)` with `SystemClock()` at its only call site
    passed every other test in this file. That is the one mechanism of the
    four whose entire justification is future-proofing, so pinning the class
    in isolation pinned the wrong half.

    This captures the clock `CorporateActionsService` is actually constructed
    with and asserts it reports `as_of`. The subclass keeps the real
    `price_factors` behaviour, so the rest of the call still works and the
    capture cannot be satisfied by a service that was never used.
    """
    captured: list[Clock] = []

    class CapturingService(CorporateActionsService):
        def __init__(self, session: AsyncSession, clock: Clock) -> None:
            captured.append(clock)
            super().__init__(session, clock)

    # `monkeypatch.setattr` with a string name raises `AttributeError` if the
    # attribute does not exist, so this still pins that `pit.py` holds its own
    # reference to the service -- the subclass is of the canonical class
    # rather than of `pit_module.CorporateActionsService`, which mypy cannot
    # read as a base through a re-export, and the two are the same object.
    monkeypatch.setattr(pit_module, "CorporateActionsService", CapturingService)

    inst = await make_instrument(db_session, symbol="CLOCKCO", isin="INECLOCK01")
    await make_candle(db_session, inst.id, date(2026, 9, 24), close="1279.3333")
    await db_session.commit()

    assert datetime.now(UTC).astimezone(IST).date() != AS_OF, (
        "AS_OF must not be today, or a SystemClock would satisfy this test"
    )

    await PointInTimeData(db_session, AS_OF).candles(inst.id, 10)

    assert len(captured) == 1, "the corporate-actions service was not constructed"
    assert captured[0].now().astimezone(IST).date() == AS_OF, (
        "the service was handed a clock that is not pinned to as_of"
    )


def test_the_internal_clock_is_pinned_to_as_of_in_both_ist_and_utc() -> None:
    """The module claims there is no wall-clock read in it; this is the evidence.

    `CorporateActionsService` requires a `Clock` that `price_factors` never
    reads, and `pit.py` hands it one frozen at `as_of` rather than a
    `SystemClock`, so that a future version of that method which *did* consult
    its clock still could not see past `as_of`. 15:30 IST is the closing bell
    and 10:00 UTC the same calendar day, so a consumer that forgets
    `.astimezone(IST)` cannot slip a day either way -- which is the part worth
    pinning, since the project judges trading-day boundaries in IST.
    """
    at = _AsOfClock(AS_OF).now()
    assert at.astimezone(IST).date() == AS_OF
    assert at.astimezone(UTC).date() == AS_OF
    assert (at.astimezone(IST).hour, at.astimezone(IST).minute) == (15, 30)


async def test_as_of_is_readable_and_cannot_be_reassigned(db_session: AsyncSession) -> None:
    """`as_of` is read-only through its public name, and that is the exact claim.

    Without it the structural guarantee is only half true: every query would
    still derive its bound from `self._as_of`, but a caller could move
    `self._as_of` between two `select` calls and get a different answer out of
    the same object. `__slots__` adds that an arbitrary attribute cannot be
    attached either, so the date cannot be shadowed by a look-alike.

    **What it is not: tamper-proof.** `__slots__` blocks *new* attributes, not
    reassignment of a declared one, so `pit._as_of = date(2030, 1, 1)`
    succeeds and `pit.as_of` then reports 2030 -- asserted below so the
    docstring and the behaviour cannot drift apart. That is the same
    convention-only privacy `_session` has, and the module docstring now says
    so for both rather than claiming more for one than the other.

    It has to stay *readable* as well as immutable: §5.7's
    `select(self, as_of: date, data: PointInTimeData)` hands a strategy a
    date alongside the accessor, and the only way for a backtester to
    guarantee those two agree is to pass `data.as_of` rather than tracking
    the loop variable separately.
    """
    pit = PointInTimeData(db_session, AS_OF)
    assert pit.as_of == AS_OF

    with pytest.raises(AttributeError):
        pit.as_of = date(2030, 1, 1)  # type: ignore[misc]
    with pytest.raises(AttributeError):
        pit.something_else = 1  # type: ignore[attr-defined]
    assert pit.as_of == AS_OF

    # The honest other half, pinned rather than described: the slot itself is
    # writable, so "immutable" would be an overclaim.
    pit._as_of = date(2030, 1, 1)
    assert pit.as_of == date(2030, 1, 1), (
        "a declared slot stopped being writable -- the module docstring's "
        "disclosure about `_as_of` and `_session` is now wrong in the "
        "generous direction and should be tightened"
    )


async def test_held_defaults_to_unknown_and_is_read_only(db_session: AsyncSession) -> None:
    """`held` is the entrant's own book, handed in by the caller (M3e R-B).

    **The default is `None`, "no book was given", never `frozenset()`, "the
    book is empty".** The two are different claims: `clenow_momentum` reads
    an empty book with its gate shut as "liquidate everything", so a caller
    that forgot to pass the book must not be read as one that holds nothing.
    That entrant raises on `None`
    (`test_select_without_the_book_raises` in `test_clenow_momentum.py`).

    Read-only through its public name, like `as_of`, and in `__slots__`.
    """
    unknown = PointInTimeData(db_session, AS_OF)
    assert unknown.held is None

    empty = PointInTimeData(db_session, AS_OF, held=frozenset())
    assert empty.held == frozenset()
    assert empty.held is not None

    book = PointInTimeData(db_session, AS_OF, held=frozenset({7, 9}))
    assert book.held == frozenset({7, 9})
    with pytest.raises(AttributeError):
        book.held = frozenset()  # type: ignore[misc]
    assert book.held == frozenset({7, 9})
    assert "_held" in PointInTimeData.__slots__


@pytest.mark.parametrize("lookback", [0, -1, -400])
async def test_a_non_positive_lookback_is_refused(db_session: AsyncSession, lookback: int) -> None:
    """A negative `LIMIT` is a database error and a zero one is a silent empty

    answer that reads as "no history", so both are refused at the boundary
    where the caller can still see what it asked for.
    """
    inst = await make_instrument(db_session, symbol="LIMCO", isin="INELIM00001")
    await make_candle(db_session, inst.id, date(2026, 9, 24), close="100.1111")
    await db_session.commit()

    pit = PointInTimeData(db_session, AS_OF)
    with pytest.raises(ValueError, match="lookback"):
        await pit.candles(inst.id, lookback)
    with pytest.raises(ValueError, match="lookback"):
        await pit.index_series(NIFTY_50, lookback)


async def test_an_instrument_with_no_history_is_empty_not_an_error(
    db_session: AsyncSession,
) -> None:
    """A strategy asking about something that had not listed yet gets nothing.

    This is the second, independent reason a pre-IPO instrument cannot
    contribute a price: Task 2's `listing_date` bound keeps it out of the
    universe, and there are no candles to find either way.
    """
    inst = await make_instrument(db_session, symbol="EMPTYCO", isin="INEEMPTY001")
    await make_candle(db_session, inst.id, date(2026, 10, 2), close="100.1111")
    await db_session.commit()

    assert await PointInTimeData(db_session, AS_OF).candles(inst.id, 10) == []


# ---------------------------------------------------------------------------
# `mood()` (M3e Task 2, R-C): the row for exactly `as_of`, never an earlier one
# ---------------------------------------------------------------------------


async def make_mood(
    db_session: AsyncSession,
    trade_date: date,
    *,
    score: str | None,
    regime: str | None,
    null_reason: str | None = None,
) -> MarketMoodDay:
    """A real `market_mood_daily` row, written as the 23:15 IST job writes it.

    Never a stubbed reading (the M3b deferred note): the accessor under test
    reads the table, so the fixture writes the table.
    """
    row = MarketMoodDay(
        trade_date=trade_date,
        score=None if score is None else Decimal(score),
        regime=regime,
        components=[],
        weights_version=None,
        null_reason=null_reason,
        computed_at=datetime(trade_date.year, trade_date.month, trade_date.day, 23, 15, tzinfo=IST),
    )
    db_session.add(row)
    await db_session.flush()
    return row


async def test_mood_is_the_row_for_exactly_as_of_and_later_rows_change_nothing(
    db_session: AsyncSession,
) -> None:
    """`mood()` delegates to `mood_on_or_before` and issues no `select` of its
    own, so the AST fence above cannot see it (the M3b deferred note). This is
    its behavioural cover.

    **The rows that make passing by luck impossible** sit on both sides of
    `as_of`, each with a different regime: 09-30 risk-off, 10-01 risk-on,
    10-02 neutral. 10-02 is after `as_of` and before today, so a delegation
    handed `date.today()` or `as_of + 1` reads 10-02 (neutral, 50.00), and one
    that dropped the exact-date check but kept `as_of` would still read
    10-01 here -- that case is the next test's.
    """
    await make_mood(db_session, date(2026, 9, 30), score="20.00", regime="risk_off")
    await make_mood(db_session, AS_OF, score="70.00", regime="risk_on")
    await db_session.commit()

    before = await PointInTimeData(db_session, AS_OF).mood()
    assert before == MoodReading(
        trade_date=date(2026, 10, 1), score=Decimal("70.00"), regime=Regime.RISK_ON
    )

    await make_mood(db_session, date(2026, 10, 2), score="50.00", regime="neutral")
    await db_session.commit()
    assert date(2026, 10, 2) < datetime.now(UTC).astimezone(IST).date(), (
        "the later row must be in the wall clock's past, or a date.today() "
        "substitution passes this test"
    )

    after = await PointInTimeData(db_session, AS_OF).mood()
    assert after == before


async def test_mood_never_falls_back_to_yesterday(db_session: AsyncSession) -> None:
    """**The yesterday-only test (R-C).** A row for `as_of - 1` and none for
    `as_of` is `None`, never yesterday's regime.

    In the nightly runner a fallback would read yesterday's regime before
    tonight's 23:15 job had run, while the backtest of the same night reads
    tonight's: the two would diverge with nothing to say so. A row after
    `as_of` (10-02) is present too, so neither neighbour can stand in.
    """
    await make_mood(db_session, date(2026, 9, 30), score="20.00", regime="risk_off")
    await make_mood(db_session, date(2026, 10, 2), score="70.00", regime="risk_on")
    await db_session.commit()

    assert await PointInTimeData(db_session, AS_OF).mood() is None


async def test_a_mood_row_with_no_score_reads_as_no_mood(db_session: AsyncSession) -> None:
    """A NULL-score row (`warming_up`, `all_unweighted`, ...) is a day the
    mood could not be computed: `None`, not a regime and not the scored row
    the day before."""
    await make_mood(db_session, date(2026, 9, 30), score="70.00", regime="risk_on")
    await make_mood(db_session, AS_OF, score=None, regime=None, null_reason="all_unweighted")
    await db_session.commit()

    assert await PointInTimeData(db_session, AS_OF).mood() is None


# ---------------------------------------------------------------------------
# `rewind()` (M3e Task 2, T2-R1): an accessor dated at an earlier session
# ---------------------------------------------------------------------------


async def test_rewind_dates_an_accessor_at_the_first_session_since_and_never_later(
    db_session: AsyncSession,
) -> None:
    """`rewind(Since(d))` is an accessor dated at the first market session in
    `[d, as_of]`: a date that has a daily candle, as the backtester's own
    calendar is (`_trading_days`).

    - `since` on a day with no candle (09-26, a Saturday, and 09-28, a
      fixture holiday) moves forward to the next session, 09-29;
    - a candle **after** `as_of` (10-02) is never a session it can land on,
      even when `since` is that day: `None`, not an accessor in the future;
    - `since == as_of` is `as_of` itself;
    - the rewound accessor carries **no book**. The book is what is held
      after `as_of`'s fills, which an earlier date has not seen.
    """
    inst = await make_instrument(db_session, symbol="SESSCO", isin="INESESS0001")
    for day in (date(2026, 9, 25), date(2026, 9, 29), date(2026, 9, 30), AS_OF, date(2026, 10, 2)):
        await make_candle(db_session, inst.id, day, close="100.0000")
    await db_session.commit()

    pit = PointInTimeData(db_session, AS_OF, held=frozenset({inst.id}))

    rewound = await pit.rewind(Since(date(2026, 9, 26)))
    assert rewound is not None
    assert rewound.as_of == date(2026, 9, 29)
    assert rewound.held is None
    assert [c.trade_date for c in await rewound.candles(inst.id, 10)] == [
        date(2026, 9, 25),
        date(2026, 9, 29),
    ]

    same = await pit.rewind(Since(AS_OF))
    assert same is not None and same.as_of == AS_OF

    assert await pit.rewind(Since(date(2026, 10, 2))) is None


async def test_the_current_listing_follows_successions_effective_by_as_of_and_no_later(
    db_session: AsyncSession,
) -> None:
    """`current_listing` delegates to `chain_at` and `member_on` and issues no
    `select`, so the AST fence cannot see it (T2-R9). This is its cover.

    OLD -> MID on 09-30 and MID -> NEW on 10-02, so on `as_of` (10-01) the
    company trades as MID. NEW's switch is after `as_of` and before today, so
    a fence handed `date.today()` or `as_of + 1` would answer NEW. 09-30 is
    the boundary: a succession effective on `as_of` has happened.
    """
    old = await make_instrument(db_session, symbol="CHAINCO", isin="INECHAIN1011")
    mid = await make_instrument(db_session, symbol="CHAINCO", isin="INECHAIN1029")
    new = await make_instrument(db_session, symbol="CHAINCO", isin="INECHAIN1037")
    alone = await make_instrument(db_session, symbol="ALONECO", isin="INEALONE0001")
    for predecessor, successor, effective in (
        (old, mid, date(2026, 9, 30)),
        (mid, new, date(2026, 10, 2)),
    ):
        db_session.add(
            InstrumentSuccession(
                predecessor_id=predecessor.id,
                successor_id=successor.id,
                effective_date=effective,
                rule="manual",
                status="active",
                price_factor=None,
                evidence="fixture",
                detected_at=datetime(2026, 11, 1, tzinfo=UTC),
            )
        )
    await db_session.commit()
    assert date(2026, 10, 2) < datetime.now(UTC).astimezone(IST).date()

    on_as_of = PointInTimeData(db_session, AS_OF)
    assert await on_as_of.current_listing(old.id) == mid.id
    assert await on_as_of.current_listing(mid.id) == mid.id
    assert await on_as_of.current_listing(alone.id) == alone.id

    the_day_before = PointInTimeData(db_session, date(2026, 9, 29))
    assert await the_day_before.current_listing(old.id) == old.id
    on_the_switch = PointInTimeData(db_session, date(2026, 9, 30))
    assert await on_the_switch.current_listing(old.id) == mid.id
    after = PointInTimeData(db_session, date(2026, 10, 2))
    assert await after.current_listing(old.id) == new.id
