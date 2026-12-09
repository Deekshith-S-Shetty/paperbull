"""§5.7's `mom_regime`: `nifty200_mom30`'s selection, fully to cash in Risk-off.

Every mood in this file is a real `market_mood_daily` row (`make_mood`),
never a stubbed reading (the M3b deferred note): the entrant reads the
regime through `PointInTimeData.mood()`, which reads the table.

**The price fixture.** Every instrument closes at `1000 x (1 +/- 0.005)`,
alternating by session, on one weekday calendar. Six- and twelve-month
returns span an even number of sessions, so every score is exactly zero and
the ranking is a tie broken by `instrument_id` (`momentum.py`): the order of
a selection is the order the instruments were created in, by construction.
The wobble keeps volatility away from zero (a zero-volatility series scores
`None`), and at 0.5 % an open is never 2 % over the previous close, so no
entry is declined `DONT_CHASE`.

**The quantity, by hand: 32 shares.** `_target_qty(equity, 0.033333,
close)` floors `equity x 0.033333 / (limit x 1.005)`, with `limit` the close
plus 2 % floored to the paise. At a 995 close the limit is 1014.90 and the
denominator 1019.9745; at 1005 it is 1025.10 and 1030.2255. With equity
anywhere in ₹990,000 .. ₹1,000,000 the quotient is 32.03 .. 32.68, so 32.
"""

from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.instruments.models import InstrumentSuccession
from paperbull.platform.clock import IST
from paperbull.research.backtest import FillReason, run_simulation
from paperbull.research.entrants.mom_regime import MOM_REGIME, MomRegime
from paperbull.research.entrants.momentum import NIFTY200_MOM30
from paperbull.research.pit import MoodUnavailable, PointInTimeData
from paperbull.research.strategy import Horizon, RebalanceSchedule, TargetPosition
from paperbull.sentiment.mood.models import MarketMoodDay
from paperbull.trading.enums import OrderSide
from tests.research.test_backtest import RATES
from tests.research.test_universe import make_instrument

#: `nifty200_mom30`'s quantized equal weight, 1/30 to six places. A literal,
#: never read back from `momentum.py`.
WEIGHT = Decimal("0.033333")

#: The half-year's first session in the main fixture: 2026-07-01, a Wednesday.
BUCKET_FIRST = date(2026, 7, 1)


def _weekdays(first: date, last: date, *, skip: frozenset[date] = frozenset()) -> list[date]:
    days: list[date] = []
    day = first
    while day <= last:
        if day.weekday() < 5 and day not in skip:
            days.append(day)
        day += timedelta(days=1)
    return days


#: One calendar for every instrument, Mon 2025-06-02 .. Fri 2026-07-24. 283
#: sessions up to `BUCKET_FIRST`, so a full-history instrument has its 253.
CALENDAR = _weekdays(date(2025, 6, 2), date(2026, 7, 24))


def _close(t: int) -> Decimal:
    return Decimal("1005.0000") if t % 2 == 0 else Decimal("995.0000")


async def _seed(db_session: AsyncSession, *, symbol: str, isin: str, days: list[date]) -> int:
    instrument = await make_instrument(db_session, symbol=symbol, isin=isin)
    for day in days:
        close = _close(CALENDAR.index(day)) if day in CALENDAR else Decimal("1000.0000")
        db_session.add(
            CandleDaily(
                instrument_id=instrument.id,
                trade_date=day,
                open=close,
                high=close,
                low=close,
                close=close,
                prev_close=close,
                volume=100_000,
                turnover=close * 100_000,
                source="test",
            )
        )
    await db_session.flush()
    return instrument.id


async def make_mood(db_session: AsyncSession, trade_date: date, regime: str | None) -> None:
    """A real `market_mood_daily` row, as the 23:15 IST job writes it.

    The score is one that `regime_of` labels `regime` (< 35 risk-off, > 65
    risk-on). `None` writes a NULL-score row, `all_unweighted`.
    """
    score = {"risk_off": "20.00", "neutral": "50.00", "risk_on": "70.00", None: None}[regime]
    db_session.add(
        MarketMoodDay(
            trade_date=trade_date,
            score=None if score is None else Decimal(score),
            regime=regime,
            components=[],
            weights_version=None,
            null_reason="all_unweighted" if regime is None else None,
            computed_at=datetime(
                trade_date.year, trade_date.month, trade_date.day, 23, 15, tzinfo=IST
            ),
        )
    )
    await db_session.flush()


class _Spy:
    """A semiannual inner entrant that records the accessor it was handed."""

    code = "spy"
    horizon = Horizon.POSITIONAL
    rebalance = RebalanceSchedule.SEMIANNUAL

    def __init__(self) -> None:
        self.calls: list[tuple[date, frozenset[int] | None]] = []

    async def select(self, as_of: date, data: PointInTimeData) -> list[TargetPosition]:
        self.calls.append((data.as_of, data.held))
        return [TargetPosition(instrument_id=99, weight=Decimal("0.5"))]


def test_it_reports_the_spec_s_identity() -> None:
    assert MOM_REGIME.code == "mom_regime"
    assert MOM_REGIME.horizon is Horizon.POSITIONAL
    assert MOM_REGIME.rebalance is RebalanceSchedule.WEEKLY
    assert isinstance(MOM_REGIME, MomRegime)


async def test_risk_off_selects_nothing_and_does_not_ask_the_replica(
    db_session: AsyncSession,
) -> None:
    """**The risk-off literal (R-C, the owner's "fully to cash").** In
    risk-off `select` returns `[]`: weight 0, not a scaled-down basket. The
    planner then removes every holding. The same fixture with a risk-on day
    in the same half-year selects the full basket, so the `[]` is the regime
    and not an empty universe."""
    aaa = await _seed(db_session, symbol="AAA", isin="INEAAA00001", days=CALENDAR)
    bbb = await _seed(db_session, symbol="BBB", isin="INEBBB00001", days=CALENDAR)
    await make_mood(db_session, date(2026, 7, 6), "risk_on")
    await make_mood(db_session, date(2026, 7, 13), "risk_off")
    await db_session.commit()

    on = PointInTimeData(db_session, date(2026, 7, 6), held=frozenset())
    assert await MOM_REGIME.select(on.as_of, on) == [
        TargetPosition(instrument_id=aaa, weight=WEIGHT),
        TargetPosition(instrument_id=bbb, weight=WEIGHT),
    ]
    off = PointInTimeData(db_session, date(2026, 7, 13), held=frozenset({aaa, bbb}))
    assert await MOM_REGIME.select(off.as_of, off) == []

    spy = _Spy()
    assert await MomRegime(inner=spy).select(off.as_of, off) == []
    assert spy.calls == []


async def test_neutral_and_risk_on_hand_the_replica_the_half_year_s_first_session(
    db_session: AsyncSession,
) -> None:
    """**The dated hand-off.** Outside risk-off the replica is asked at the
    first **market session** of the current half-year, never at `as_of` and
    never on 1 January or 1 July themselves: both are holidays in this
    fixture, so the sessions are Fri 2026-01-02 and Thu 2026-07-02. The
    rewound accessor carries no book, and the replica's answer is returned
    unchanged."""
    holidays = frozenset({date(2026, 1, 1), date(2026, 7, 1)})
    await _seed(
        db_session,
        symbol="CAL",
        isin="INECAL00001",
        days=_weekdays(date(2025, 12, 29), date(2026, 7, 10), skip=holidays),
    )
    await make_mood(db_session, date(2026, 6, 30), "neutral")
    await make_mood(db_session, date(2026, 7, 6), "risk_on")
    await db_session.commit()

    spy = _Spy()
    entrant = MomRegime(inner=spy)
    june = PointInTimeData(db_session, date(2026, 6, 30), held=frozenset({5}))
    assert await entrant.select(june.as_of, june) == [
        TargetPosition(instrument_id=99, weight=Decimal("0.5"))
    ]
    july = PointInTimeData(db_session, date(2026, 7, 6), held=frozenset({5}))
    await entrant.select(july.as_of, july)

    assert spy.calls == [(date(2026, 1, 2), None), (date(2026, 7, 2), None)]


async def test_two_weeks_in_one_half_year_hold_the_same_names_as_its_first_session(
    db_session: AsyncSession,
) -> None:
    """**The same-names test.** CCC reaches the 253 closes a momentum score
    needs only after the half-year's first session: it has 252 on 07-01 and
    255 on 07-06. Asked at 07-06 or 07-13, the replica itself would add it.
    `mom_regime` holds the 07-01 selection for the whole half-year, so both
    weeks return AAA and BBB, at `nifty200_mom30`'s own weight."""
    aaa = await _seed(db_session, symbol="AAA", isin="INEAAA00001", days=CALENDAR)
    bbb = await _seed(db_session, symbol="BBB", isin="INEBBB00001", days=CALENDAR)
    first = CALENDAR.index(BUCKET_FIRST) - 251
    ccc = await _seed(db_session, symbol="CCC", isin="INECCC00001", days=CALENDAR[first:])
    await make_mood(db_session, date(2026, 7, 6), "risk_on")
    await make_mood(db_session, date(2026, 7, 13), "neutral")
    await db_session.commit()

    # The fixture discriminates: the replica dated at a later week takes CCC.
    assert len([d for d in CALENDAR[first:] if d <= BUCKET_FIRST]) == 252
    later = PointInTimeData(db_session, date(2026, 7, 6))
    assert [p.instrument_id for p in await NIFTY200_MOM30.select(later.as_of, later)] == [
        aaa,
        bbb,
        ccc,
    ]

    expected = [
        TargetPosition(instrument_id=aaa, weight=WEIGHT),
        TargetPosition(instrument_id=bbb, weight=WEIGHT),
    ]
    for day in (date(2026, 7, 6), date(2026, 7, 13)):
        data = PointInTimeData(db_session, day, held=frozenset())
        assert await MOM_REGIME.select(data.as_of, data) == expected, day


@pytest.mark.parametrize(
    "rows",
    [
        pytest.param([], id="no-row"),
        pytest.param([(date(2026, 7, 3), "risk_on")], id="yesterday-only"),
        pytest.param([(date(2026, 7, 3), "risk_on"), (date(2026, 7, 6), None)], id="null-score"),
    ],
)
async def test_a_missing_mood_raises_and_is_never_read_as_neutral(
    db_session: AsyncSession, rows: list[tuple[date, str | None]]
) -> None:
    """No scored mood for `as_of` raises `MoodUnavailable`. Not neutral, not
    risk-on, not yesterday's regime: there is no stub (R-C). The replica is
    never asked."""
    await _seed(db_session, symbol="AAA", isin="INEAAA00001", days=CALENDAR)
    for day, regime in rows:
        await make_mood(db_session, day, regime)
    await db_session.commit()

    spy = _Spy()
    data = PointInTimeData(db_session, date(2026, 7, 6), held=frozenset())
    with pytest.raises(MoodUnavailable, match="2026-07-06"):
        await MomRegime(inner=spy).select(data.as_of, data)
    with pytest.raises(MoodUnavailable):
        await MOM_REGIME.select(data.as_of, data)
    assert spy.calls == []


async def test_risk_on_then_risk_off_then_risk_on_buys_sells_everything_and_buys_back(
    db_session: AsyncSession,
) -> None:
    """**The timing rule, through the backtester.** A rebalance signalled at
    Monday t's close reads **t's** mood (scored at 23:15 IST on t, before
    t+1's open) and fills at Tuesday's open. Each Monday's neighbours carry
    the opposite regime, so reading t-1 (the Friday) or t+1 (the Tuesday)
    gives a different fill list:

    | Monday | Fri before | Monday | Tue after | book after Tue |
    |---|---|---|---|---|
    | 07-06 | risk-off | **risk-on** | risk-off | AAA, BBB bought |
    | 07-13 | risk-on | **risk-off** | risk-on | everything sold |
    | 07-20 | risk-off | **risk-on** | risk-off | AAA, BBB bought back |

    The risk-off week sells each holding whole as a `REMOVAL` (Task 1's
    planner, `whole_position`), so the book is flat, not halved.

    **The half-year's first session (07-01) is risk-off** (review M1). The
    selection is dated there, but the regime is not: a read of the mood at
    the rewound session would put every week in cash and change the list.
    """
    aaa = await _seed(db_session, symbol="AAA", isin="INEAAA00001", days=CALENDAR)
    bbb = await _seed(db_session, symbol="BBB", isin="INEBBB00001", days=CALENDAR)
    moods = {
        BUCKET_FIRST: "risk_off",
        date(2026, 7, 3): "risk_off",
        date(2026, 7, 6): "risk_on",
        date(2026, 7, 7): "risk_off",
        date(2026, 7, 8): "neutral",
        date(2026, 7, 9): "neutral",
        date(2026, 7, 10): "risk_on",
        date(2026, 7, 13): "risk_off",
        date(2026, 7, 14): "risk_on",
        date(2026, 7, 15): "neutral",
        date(2026, 7, 16): "neutral",
        date(2026, 7, 17): "risk_off",
        date(2026, 7, 20): "risk_on",
        date(2026, 7, 21): "risk_off",
        date(2026, 7, 22): "neutral",
        date(2026, 7, 23): "neutral",
        date(2026, 7, 24): "neutral",
    }
    for day, regime in moods.items():
        await make_mood(db_session, day, regime)
    await db_session.commit()

    run = await run_simulation(
        db_session, MOM_REGIME, start=date(2026, 7, 6), end=date(2026, 7, 24), rates=RATES
    )

    assert run.declines == ()
    assert [(f.trade_date, f.instrument_id, f.side, f.qty, f.reason) for f in run.fills] == [
        (date(2026, 7, 7), aaa, OrderSide.BUY, Decimal(32), FillReason.ENTRY),
        (date(2026, 7, 7), bbb, OrderSide.BUY, Decimal(32), FillReason.ENTRY),
        (date(2026, 7, 14), aaa, OrderSide.SELL, Decimal(32), FillReason.REMOVAL),
        (date(2026, 7, 14), bbb, OrderSide.SELL, Decimal(32), FillReason.REMOVAL),
        (date(2026, 7, 21), aaa, OrderSide.BUY, Decimal(32), FillReason.ENTRY),
        (date(2026, 7, 21), bbb, OrderSide.BUY, Decimal(32), FillReason.ENTRY),
    ]


async def test_a_half_year_with_no_session_up_to_as_of_is_refused(
    db_session: AsyncSession,
) -> None:
    """The selection is taken at the half-year's first session, so a call
    before any session of the half-year has nothing to take it at. It raises
    rather than reaching into the previous half-year."""
    await _seed(
        db_session,
        symbol="AAA",
        isin="INEAAA00001",
        days=_weekdays(date(2026, 6, 1), date(2026, 6, 30)),
    )
    await make_mood(db_session, date(2026, 7, 1), "risk_on")
    await db_session.commit()

    spy = _Spy()
    data = PointInTimeData(db_session, date(2026, 7, 1), held=frozenset())
    with pytest.raises(ValueError, match="no market session between 2026-07-01 and 2026-07-01"):
        await MomRegime(inner=spy).select(data.as_of, data)
    assert spy.calls == []


async def test_a_basket_company_that_changes_isin_mid_half_year_is_named_by_its_new_listing(
    db_session: AsyncSession,
) -> None:
    """**Review I1, T2-R9.** The replica chose OLD at the half-year's first
    session (07-01). OLD continues as NEW from Wed 07-15. `mom_regime` holds
    the 07-01 basket all half-year, so without a mapping every week after
    the switch would target OLD, a listing that no longer trades: the live
    runner would decline it and sell the NEW holding the engine migrated.

    Before the switch the target is OLD, on the switch day and after it NEW,
    at the replica's weight.
    """
    switch = date(2026, 7, 15)
    old = await make_instrument(db_session, symbol="SPLITCO", isin="INESPLIT1011")
    new = await make_instrument(db_session, symbol="SPLITCO", isin="INESPLIT1029")
    days = _weekdays(date(2026, 6, 29), date(2026, 7, 24))
    for instrument, listed in (
        (old, [d for d in days if d < switch]),
        (new, [d for d in days if d >= switch]),
    ):
        for day in listed:
            db_session.add(
                CandleDaily(
                    instrument_id=instrument.id,
                    trade_date=day,
                    open=Decimal("1000"),
                    high=Decimal("1000"),
                    low=Decimal("1000"),
                    close=Decimal("1000"),
                    prev_close=Decimal("1000"),
                    volume=1000,
                    turnover=Decimal("1000000"),
                    source="test",
                )
            )
    db_session.add(
        InstrumentSuccession(
            predecessor_id=old.id,
            successor_id=new.id,
            effective_date=switch,
            rule="manual",
            status="active",
            price_factor=None,
            evidence="fixture",
            detected_at=datetime(2026, 11, 1, tzinfo=IST),
        )
    )
    mondays_and_switch = (date(2026, 7, 13), date(2026, 7, 14), switch, date(2026, 7, 20))
    for day in mondays_and_switch:
        await make_mood(db_session, day, "risk_on")
    await db_session.commit()

    class _ChoseOld(_Spy):
        async def select(self, as_of: date, data: PointInTimeData) -> list[TargetPosition]:
            self.calls.append((data.as_of, data.held))
            return [TargetPosition(instrument_id=old.id, weight=WEIGHT)]

    spy = _ChoseOld()
    entrant = MomRegime(inner=spy)
    named = []
    for day in mondays_and_switch:
        data = PointInTimeData(db_session, day, held=frozenset())
        named.append(await entrant.select(data.as_of, data))

    assert named == [
        [TargetPosition(instrument_id=old.id, weight=WEIGHT)],
        [TargetPosition(instrument_id=old.id, weight=WEIGHT)],
        [TargetPosition(instrument_id=new.id, weight=WEIGHT)],
        [TargetPosition(instrument_id=new.id, weight=WEIGHT)],
    ]
    assert [as_of for as_of, _ in spy.calls] == [BUCKET_FIRST] * 4
