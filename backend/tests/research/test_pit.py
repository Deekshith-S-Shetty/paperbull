"""`PointInTimeData`: the contract is that the future cannot be reached.

Every fixture in this file deliberately contains rows **after** `AS_OF`. A
fixture whose candles all predate `as_of` cannot catch an off-by-one on the
upper bound -- the query would return the same thing whether the bound were
`<=`, `<`, or absent entirely -- so each test below states which row makes it
impossible to pass by luck.
"""

import inspect
import typing
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.corporate_actions.models import CorporateAction
from paperbull.market_data.corporate_actions.parser import ActionKind
from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.series.keys import NIFTY_50
from paperbull.market_data.series.models import MarketSeriesPoint
from paperbull.market_data.sessions import AssetClass
from paperbull.platform.clock import IST
from paperbull.research.pit import PointInTimeData, _AsOfClock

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
    and the expected length is the literal `min(offset, 60)`. That literal is
    what gives the property teeth: for every `offset` from 61 to 400 the
    answer must be exactly 60, and an accessor whose upper bound leaked would
    return 70. The `assert out` keeps it from being satisfied by returning
    nothing, and the two `>=` assertions on the raw table keep the fixture
    itself from going vacuous (`db_session` is shared across examples under
    `suppress_health_check`, so the seeding below runs once and every example
    re-checks it).
    """
    before = _weekdays(AS_OF, 60, step=-1)
    after = _weekdays(AS_OF + timedelta(days=1), 10, step=1)

    inst = (
        await db_session.scalars(select(Instrument).where(Instrument.isin == "INEPROP0001"))
    ).first()
    if inst is None:
        inst = await make_instrument(db_session, symbol="PROPCO", isin="INEPROP0001")
        for i, day in enumerate(before + after):
            await make_candle(db_session, inst.id, day, close=f"{300 + i}.1111")
        await db_session.commit()

    assert (
        await db_session.scalar(
            select(func.count())
            .select_from(CandleDaily)
            .where(CandleDaily.instrument_id == inst.id, CandleDaily.trade_date > AS_OF)
        )
        == 10
    ), "the fixture lost its future candles -- the property would be vacuous"
    assert (
        await db_session.scalar(
            select(func.count())
            .select_from(CandleDaily)
            .where(CandleDaily.instrument_id == inst.id, CandleDaily.trade_date <= AS_OF)
        )
        == 60
    )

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
    seeded_series = (
        await db_session.scalars(
            select(MarketSeriesPoint).where(MarketSeriesPoint.series_key == NIFTY_50)
        )
    ).first()
    if seeded_series is None:
        for i, day in enumerate(before + after):
            await make_series_point(db_session, NIFTY_50, day, value=f"{25000 + i}.123456")
        await db_session.commit()

    points = await pit.index_series(NIFTY_50, offset)
    assert points
    assert len(points) == min(offset, 60)
    assert max(p.trade_date for p in points) <= AS_OF
    assert points[-1].trade_date == AS_OF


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
    2026-12-01** -- after `as_of`. Task 2's `universe_at` excludes it; an
    accessor that passed the wrong date (today's, say) would include it.
    """
    listed = await make_instrument(db_session, symbol="OLDCO", isin="INEOLD00001")
    listed.listing_date = date(2020, 1, 1)
    future = await make_instrument(db_session, symbol="IPOCO", isin="INEIPO00001")
    future.listing_date = date(2026, 12, 1)
    await db_session.commit()

    members = await PointInTimeData(db_session, AS_OF).universe()
    ids = {m.instrument_id for m in members}
    assert listed.id in ids
    assert future.id not in ids, "an instrument that had not listed yet leaked into the universe"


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
    """The guarantee is structural, and this is the test that keeps it that way.

    Lookahead is not filtered out of the results here -- it is *inexpressible*,
    because no public method of `PointInTimeData` accepts a `date` (or a
    `datetime`) at all. The only date in the object arrives at construction.
    This test fails the moment someone adds an `end`, `until` or `as_of`
    parameter to an accessor, which is the change that would turn the
    guarantee back into a review checklist.
    """
    dated = (date, datetime, date | None, datetime | None)
    offenders: list[str] = []
    for name, member in inspect.getmembers(PointInTimeData, inspect.isfunction):
        if name.startswith("_"):
            continue
        hints = typing.get_type_hints(member)
        for param, annotation in hints.items():
            if param != "return" and annotation in dated:
                offenders.append(f"{name}({param}: {annotation})")
        # Defaults as well as annotations, because the global constraint names
        # a default argument specifically: `date.today()` evaluated once at
        # import time is the classic way a wall clock gets into a module
        # without any parameter ever looking temporal at the call site.
        for param_name, param in inspect.signature(member).parameters.items():
            if isinstance(param.default, date | datetime):
                offenders.append(f"{name}({param_name}={param.default!r})")
    assert offenders == [], f"an accessor can be handed a date: {offenders}"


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
    """`as_of` is read-only, so a caller cannot walk it forward mid-run.

    Without this, the structural claim above is only half true: every query
    would still derive its bound from `self._as_of`, but a caller could move
    `self._as_of` between two `select` calls and get a different answer out of
    the same object. `__slots__` is what closes the second half -- an
    arbitrary attribute cannot be attached either, so the date cannot be
    shadowed by a look-alike.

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
