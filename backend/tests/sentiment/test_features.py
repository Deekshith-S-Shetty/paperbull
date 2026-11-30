"""Spine and feature assembly (Ruling R-G, Task 4).

Expected values are hand-computed literals, independent of `features.py`.
`Decimal.ln()` is the same primitive the module itself uses; computing the
expected literal with it is arithmetic, not "reading back from the code
under test" (`test-discipline.md`'s rule is about not deriving an expected
*behaviour* from the implementation, not about which calculator is used for
a log).
"""

from datetime import date
from decimal import Decimal

from paperbull.market_data.series import keys
from paperbull.market_data.series.models import MarketSeriesPoint
from paperbull.sentiment.mood.features import assemble, spine


def point(key: str, trade_date: date, value: str) -> MarketSeriesPoint:
    return MarketSeriesPoint(
        series_key=key,
        trade_date=trade_date,
        value=Decimal(value),
        open=None,
        high=None,
        low=None,
        source="test",
        updated_at=None,
    )


def test_spine_is_the_nifty_trade_dates_in_the_order_given() -> None:
    dates = [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)]
    series = {keys.NIFTY_50: [point(keys.NIFTY_50, d, "20000") for d in dates]}
    assert spine(series) == dates


def test_simple_per_day_lookups_and_a_missing_day() -> None:
    d0, d1 = date(2024, 1, 2), date(2024, 1, 3)
    series = {
        keys.INDIA_VIX: [point(keys.INDIA_VIX, d0, "14.50")],
        keys.FII_NET: [point(keys.FII_NET, d0, "-120.5"), point(keys.FII_NET, d1, "80.0")],
        keys.DII_NET: [point(keys.DII_NET, d0, "200.0")],
        keys.PCR_NIFTY: [point(keys.PCR_NIFTY, d0, "0.95")],
        keys.BREADTH_ADV_FRAC: [point(keys.BREADTH_ADV_FRAC, d0, "0.6")],
        keys.BREADTH_ABOVE_50: [point(keys.BREADTH_ABOVE_50, d0, "0.55")],
        keys.BREADTH_ABOVE_200: [point(keys.BREADTH_ABOVE_200, d0, "0.45")],
        keys.BREADTH_NH_NL: [point(keys.BREADTH_NH_NL, d0, "0.02")],
    }
    out = assemble(series, [d0, d1])

    assert out["vix_level"] == [Decimal("14.50"), None]
    assert out["fii_1d"] == [Decimal("-120.5"), Decimal("80.0")]
    assert out["dii_1d"] == [Decimal("200.0"), None]  # missing on d1, never 0
    assert out["pcr"] == [Decimal("0.95"), None]
    assert out["ad_fraction"] == [Decimal("0.6"), None]
    assert out["above_50dma"] == [Decimal("0.55"), None]
    assert out["above_200dma"] == [Decimal("0.45"), None]
    assert out["nh_nl"] == [Decimal("0.02"), None]


def test_vix_5d_counts_sessions_back_not_calendar_days() -> None:
    """Ten sessions with a real gap between index 4 and index 5 (an

    8-calendar-day holiday, as a long weekend plus a festival would make).
    `vix_5d` at index 5 must compare against index 0 (5 *sessions* back),
    which is 11 calendar days earlier -- not against "5 calendar days
    before session 5", a date (day offset 6) that has no session and no
    VIX value at all. A calendar-day implementation would therefore return
    `None` where the correct, session-indexed one returns a value.
    """
    base = date(2024, 1, 1)
    offsets = [0, 1, 2, 3, 4, 11, 12, 13, 14, 15]
    sessions = [base.fromordinal(base.toordinal() + o) for o in offsets]
    vix_values = ["10", "11", "12", "13", "14", "20", "21", "22", "23", "24"]
    series = {
        keys.INDIA_VIX: [
            point(keys.INDIA_VIX, d, v) for d, v in zip(sessions, vix_values, strict=True)
        ]
    }
    out = assemble(series, sessions)

    # Index 5 (offset 11) vs index 0 (offset 0): ln(20/10).
    assert out["vix_5d"][5] == (Decimal("20") / Decimal("10")).ln()
    # A calendar-day reading would look up offset 11 - 5 = offset 6, which
    # has no VIX value in this fixture -- so this fixture is only usable at
    # all if the two readings actually diverge, which they do here (one
    # produces a value, a calendar reading would produce None).
    assert out["vix_5d"][5] is not None


def test_fii_5d_and_dii_5d_need_all_five_days_present() -> None:
    base = date(2024, 2, 1)
    sessions = [base.fromordinal(base.toordinal() + i) for i in range(5)]

    complete = {
        keys.FII_NET: [
            point(keys.FII_NET, d, v)
            for d, v in zip(sessions, ["10", "20", "30", "40", "50"], strict=True)
        ]
    }
    out_complete = assemble(complete, sessions)
    assert out_complete["fii_5d"][4] == Decimal("150")

    # Same fixture, but the middle day (index 2) has no FII row at all.
    missing_middle = {
        keys.FII_NET: [
            point(keys.FII_NET, d, v)
            for d, v in zip(sessions, ["10", "20", "30", "40", "50"], strict=True)
            if d != sessions[2]
        ]
    }
    out_missing = assemble(missing_middle, sessions)
    assert out_missing["fii_5d"][4] is None  # never a four-day sum standing in

    # dii_5d is built the same way, independently of fii_5d -- pin it too,
    # or a defect in the dii branch alone has no test that could see it.
    dii_complete = {
        keys.DII_NET: [
            point(keys.DII_NET, d, v)
            for d, v in zip(sessions, ["5", "15", "25", "35", "45"], strict=True)
        ]
    }
    assert assemble(dii_complete, sessions)["dii_5d"][4] == Decimal("125")


def test_a_non_positive_ratio_input_is_missing_not_a_crash_or_a_fabricated_value() -> None:
    """`vix_5d` is a log ratio; VIX is economically always positive, but

    `_ln_ratio`'s guard exists for exactly this case, and an untested guard
    is not a guard anyone has actually seen fire.
    """
    base = date(2024, 3, 1)
    sessions = [base.fromordinal(base.toordinal() + i) for i in range(6)]
    series = {
        keys.INDIA_VIX: [
            point(keys.INDIA_VIX, d, v)
            for d, v in zip(sessions, ["15", "15", "15", "15", "15", "0"], strict=True)
        ]
    }
    out = assemble(series, sessions)
    assert out["vix_5d"][5] is None


def test_nifty_vs_200dma_needs_two_hundred_closes() -> None:
    base = date(2020, 1, 1)
    sessions_199 = [base.fromordinal(base.toordinal() + i) for i in range(199)]
    series_199 = {
        keys.NIFTY_50: [point(keys.NIFTY_50, d, str(100 + i)) for i, d in enumerate(sessions_199)]
    }
    out_199 = assemble(series_199, sessions_199)
    assert out_199["nifty_vs_200dma"][-1] is None

    sessions_200 = [base.fromordinal(base.toordinal() + i) for i in range(200)]
    series_200 = {
        keys.NIFTY_50: [point(keys.NIFTY_50, d, str(100 + i)) for i, d in enumerate(sessions_200)]
    }
    out_200 = assemble(series_200, sessions_200)
    # Hand-computed: closes 100..299, mean = 199.5, last close 299.
    # 299 / 199.5 - 1 = 0.498746867167919799498746867 at 28-digit Decimal
    # precision (the stdlib default, unchanged by this module).
    assert out_200["nifty_vs_200dma"][-1] == Decimal("0.498746867167919799498746867")


def test_global_alignment_a_bar_dated_t_is_not_usable_but_t_minus_one_is() -> None:
    """R-G's stated reduction for the US-hours tickers: for IST session t, a

    bar dated t never qualifies (its NY 16:00 close always lands after
    09:15 IST the next day), but a bar dated t-1 always does (its close
    lands before 09:15 IST on t). The fixture needs a bar dated exactly t
    to be a live trap, not a vacuous one -- so `global:sp500` carries one.
    """
    session_0 = date(2026, 1, 5)  # Monday
    session_1 = date(2026, 1, 6)  # Tuesday
    sessions = [session_0, session_1]
    series = {
        keys.SP500: [
            point(keys.SP500, date(2026, 1, 2), "100"),  # the prior Friday
            point(keys.SP500, session_0, "105"),
            point(keys.SP500, session_1, "110"),  # dated exactly session_1 -- must not be used
        ]
    }
    out = assemble(series, sessions)
    # Session 1's usable bar is the one dated session_0 (105), and the bar
    # before it in the series is the one dated 2026-01-02 (100).
    assert out["sp500_1d"][1] == (Decimal("105") / Decimal("100")).ln()


def test_global_five_session_change_uses_the_usable_bar_per_session() -> None:
    """Six sessions, one usable bar per session (each dated the calendar

    day before, which is always usable per the close-instant table), so
    `usdinr_5d`/`ust10y_5d` at the sixth session must read the bar usable
    5 *sessions* back (the first one), not the series row 5 slots back by
    coincidence of there being exactly one row per session here.
    """
    # Two Tue-Wed-Thu-Fri weeks with the weekend skipped, so every
    # session's "day before" (what this fixture uses for its one bar) is
    # also a weekday -- this test is about the 5-*session* lag, not about
    # INR=X/BZ=F's weekend-roll-forward rule, which Task 2 already owns and
    # tests.
    sessions = [
        date(2026, 3, 3),  # Tue
        date(2026, 3, 4),  # Wed
        date(2026, 3, 5),  # Thu
        date(2026, 3, 6),  # Fri
        date(2026, 3, 10),  # Tue
        date(2026, 3, 11),  # Wed
    ]
    bar_dates = [s.fromordinal(s.toordinal() - 1) for s in sessions]

    usdinr_values = ["83.00", "83.20", "83.40", "83.60", "83.80", "85.00"]
    series_fx = {
        keys.USDINR: [
            point(keys.USDINR, bd, v) for bd, v in zip(bar_dates, usdinr_values, strict=True)
        ]
    }
    out_fx = assemble(series_fx, sessions)
    assert out_fx["usdinr_5d"][5] == (Decimal("85.00") / Decimal("83.00")).ln()

    ust10y_values = ["4.00", "4.05", "4.10", "4.15", "4.20", "4.50"]
    series_yield = {
        keys.UST10Y: [
            point(keys.UST10Y, bd, v) for bd, v in zip(bar_dates, ust10y_values, strict=True)
        ]
    }
    out_yield = assemble(series_yield, sessions)
    # ust10y_5d is a yield *difference*, not a ratio: 4.50 - 4.00.
    assert out_yield["ust10y_5d"][5] == Decimal("0.50")


def test_weekend_dated_usdinr_bar_does_not_count_until_its_roll_forward_closes() -> None:
    """Review Finding 1: the other global-alignment fixtures either use a

    US-hours ticker (no weekend-roll-forward branch at all) or give
    `USDINR`/`BRENT` only weekday-dated bars (deliberately, to isolate the
    5-session lag from the roll-forward rule) -- so nothing in this suite
    previously called through `assemble()` with a real weekend-dated
    `INR=X`/`BZ=F` row. That left a specific regression invisible: hand-
    rolling the US-hours reduction ("usable bar's date < t") for `USDINR`
    too, which drops the weekend-roll-forward logic specifically, passed
    every other test in this file.

    The shape mirrors real `global:usdinr` data (module docstring of
    `market_data/global_history.py`): a Friday bar (2026-01-09, 100), then a
    Sunday-dated bar for the week ahead (2026-01-11, 106) that is still
    in-progress and closes only at the following Monday 17:00 New York.

    - For the **Monday** session (2026-01-12), that Sunday bar's close
      instant (2026-01-13, ~02:30-03:30 IST) is *after* 09:15 IST on
      2026-01-12 -- not yet closed, so it must not be used. The correct
      `usdinr_5d` is built from the Friday bar (100) and the anchor 5
      sessions back (2026-01-02, 90): `ln(100/90)`. The naive `trade_date <
      t` reduction would instead accept the Sunday bar (2026-01-11 < 2026-
      01-12) and produce `ln(106/90)` -- a different, specific, wrong
      number.
    - For the **Tuesday** session (2026-01-13), the Sunday bar (and the
      Monday bar dated 2026-01-12 itself) have *by then* closed, so
      `usdinr_5d` correctly picks up the Monday bar (110) as the newer one:
      `ln(110/90)`. This is the "must not count until Tuesday" half of the
      property -- a fixture that only checked Monday could not distinguish
      "excluded forever" from "excluded today, included tomorrow".

    No separate US-holiday case is added: `GLOBAL_BAR_CLOSE` gives the three
    US-hours tickers no roll-forward branch and no holiday-specific
    handling at all (`weekend_rolls_forward=False`) -- a holiday is simply a
    date with no stored bar, handled by the same "skip to the next row
    that exists" logic as any other gap, not a separate code path this
    scan could get wrong differently.
    """
    sessions = [
        date(2026, 1, 5),  # Mon
        date(2026, 1, 6),  # Tue
        date(2026, 1, 7),  # Wed
        date(2026, 1, 8),  # Thu
        date(2026, 1, 9),  # Fri
        date(2026, 1, 12),  # Mon -- the session under test
        date(2026, 1, 13),  # Tue -- the Sunday bar closes by now
    ]
    series = {
        keys.USDINR: [
            point(keys.USDINR, date(2026, 1, 2), "90"),  # anchor, 5 sessions before Mon 1/12
            point(keys.USDINR, date(2026, 1, 9), "100"),  # Friday
            point(keys.USDINR, date(2026, 1, 11), "106"),  # Sunday -- still in progress on 1/12
            point(keys.USDINR, date(2026, 1, 12), "110"),  # Monday's own bar
        ]
    }
    out = assemble(series, sessions)

    assert out["usdinr_5d"][5] == (Decimal("100") / Decimal("90")).ln()
    assert out["usdinr_5d"][6] == (Decimal("110") / Decimal("90")).ln()


def test_global_tickers_and_bar_close_table_agree() -> None:
    """`_GLOBAL_TICKER_BY_KEY` is built from `keys.GLOBAL_TICKERS`; this

    pins that every `market_series` key this module reads for a global cue
    has a ticker `bar_closed_before` can look up, so a registry drift
    raises here, in a test, rather than as a `KeyError` in production.
    """
    from paperbull.market_data.global_history import GLOBAL_BAR_CLOSE
    from paperbull.sentiment.mood.features import _GLOBAL_TICKER_BY_KEY

    for series_key, ticker in _GLOBAL_TICKER_BY_KEY.items():
        assert ticker in GLOBAL_BAR_CLOSE, (series_key, ticker)
