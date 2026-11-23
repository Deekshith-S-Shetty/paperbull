"""§5.7's `dual_momentum`: Nifty 50 vs Nifty Midcap 150, hold the winner, cash
if absolute momentum is negative.

The entrant is scored from a stitched rotation series, the way `nifty50_bh`
is scored from its own, so `select` returns `[]` -- and a `select` that
returns `[]` is indistinguishable from `nifty50_bh`'s. **Every test of the
decision therefore goes through the two public mechanics that are not
`select`:** `winner(data)`, the leg (or `None` for cash) chosen as of
`data.as_of`, and `stitched_curve(...)`, the curve each month's choice
earns. A test of "the winner" written against `select` would be vacuous.

**Constants are restated as literals here, never imported** (test
discipline catalogue B): the 252-session window, the 253 points it needs,
and the two series keys' string values. A test that imported
`TWELVE_MONTH_SESSIONS` would move with a `252 -> 365` mutation and see
nothing.

**Every expected figure is derived by hand from the fixture levels** stated
next to it, never read back from `dual_momentum.py`.

Fixture dates are consecutive weekdays from 2025-01-01. 2025 has 261 of
them (it starts on a Wednesday: 52 weeks plus one day), so index 261 is
2026-01-01 -- the first trading day of January 2026 -- and index 283 is
2026-02-02, the first of February. Both are asserted as literals where a
test depends on them.
"""

from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.series.models import MarketSeriesPoint
from paperbull.research.backtest import score_curve
from paperbull.research.entrants.dual_momentum import (
    DUAL_MOMENTUM,
    LEGS,
    DualMomentum,
    pick_winner,
)
from paperbull.research.factors import level_return
from paperbull.research.pit import PointInTimeData
from paperbull.research.strategy import Horizon, RebalanceSchedule

NOW = datetime(2026, 11, 1, 9, 0, tzinfo=UTC)

# `DUAL_MOMENTUM` is annotated `Strategy`, which has no `winner` or
# `stitched_curve`; the decision tests use a `DualMomentum` so they type-check
# as written. The class has no per-instance state, and the identity test
# below asserts the singleton *is* a `DualMomentum`.
ENTRANT = DualMomentum()

# The two keys' values, restated (catalogue B). `series/keys.py` derives them
# from the NSE index names; a test importing the constants would follow a
# wrong derivation.
NIFTY = "index:nifty_50"
MIDCAP = "index:nifty_midcap_150"


def weekdays(anchor: date, count: int) -> list[date]:
    days: list[date] = []
    day = anchor
    while len(days) < count:
        if day.weekday() < 5:
            days.append(day)
        day += timedelta(days=1)
    return days


DAYS = weekdays(date(2025, 1, 1), 300)
JAN_1 = 261  # 2026-01-01, the first trading day of January 2026
FEB_2 = 283  # 2026-02-02, the first trading day of February 2026


def levels(count: int, base: str = "100", at: Mapping[int, str] | None = None) -> list[str]:
    """`count` levels at `base`, with `at` overriding individual indices
    (negative indices count from the end, as in a list)."""
    out = [base] * count
    for index, value in (at or {}).items():
        out[index] = value
    return out


async def seed(db_session: AsyncSession, series_key: str, values: Sequence[str]) -> None:
    """`values[i]` on `DAYS[i]`."""
    for day, value in zip(DAYS, values, strict=False):
        db_session.add(
            MarketSeriesPoint(
                series_key=series_key,
                trade_date=day,
                value=Decimal(value),
                source="test",
                updated_at=NOW,
            )
        )
    await db_session.flush()


async def winner_after(db_session: AsyncSession, count: int) -> str | None:
    """The winner as of `DAYS[count - 1]`, the day the `count`-th point lands."""
    return await ENTRANT.winner(PointInTimeData(db_session, DAYS[count - 1]))


# ------------------------------------------------------------- identity --


def test_identity_matches_the_spec_s_row() -> None:
    """§5.7: `dual_momentum | ... | Long-term | Monthly: ...`. The legs are
    Nifty 50 and Nifty Midcap 150 **in that priority order** -- the order
    is the tie-break, so it is part of the identity -- and no third leg
    (the gold/liquid omission the module docstring names)."""
    assert DUAL_MOMENTUM.code == "dual_momentum"
    assert DUAL_MOMENTUM.horizon is Horizon.LONG_TERM
    assert DUAL_MOMENTUM.rebalance is RebalanceSchedule.MONTHLY
    assert LEGS == ("index:nifty_50", "index:nifty_midcap_150")
    assert isinstance(DUAL_MOMENTUM, DualMomentum)


async def test_select_emits_nothing_even_when_there_is_a_winner(
    db_session: AsyncSession,
) -> None:
    """An index is not tradeable, so `select` is always `[]` -- and this
    fixture has a real winner, so the test also shows `select` is not
    silently "the winner, or `[]` when cash"."""
    await seed(db_session, NIFTY, levels(253, at={-1: "120"}))
    await seed(db_session, MIDCAP, levels(253, at={-1: "110"}))
    data = PointInTimeData(db_session, DAYS[252])
    assert await ENTRANT.winner(data) == NIFTY
    assert await DUAL_MOMENTUM.select(data.as_of, data) == []


# --------------------------------------------------------- level_return --


def test_level_return_needs_253_levels_for_a_252_session_return() -> None:
    """The bridge `total_return` now delegates to, over bare levels. A
    252-session return is a ratio of two levels 252 steps apart, so it needs
    253 of them -- measured here at 252/253, not assumed."""
    values = [Decimal("100")] * 252 + [Decimal("110")]
    assert level_return(values, 252) == Decimal("0.1")
    assert level_return(values[1:], 252) is None
    assert level_return([Decimal("0"), *values[1:]], 252) is None  # a zero start


# ---------------------------------------------------------------- winner --


@pytest.mark.parametrize(
    "nifty_end,midcap_end,expected",
    [
        # Nifty +20%, Midcap +10% -> Nifty.
        ("120", "110", NIFTY),
        # Nifty +10%, Midcap +20% -> Midcap. With the first case, a
        # comparison inverted to "lowest wins" fails one of the two, and a
        # constant answer fails one of the two.
        ("110", "120", MIDCAP),
        # Nifty -10%, Midcap +5% -> Midcap: the cash rule looks at the
        # winner, not at whether *any* leg is negative.
        ("90", "105", MIDCAP),
    ],
)
async def test_the_highest_12_month_return_wins(
    db_session: AsyncSession, nifty_end: str, midcap_end: str, expected: str
) -> None:
    await seed(db_session, NIFTY, levels(253, at={-1: nifty_end}))
    await seed(db_session, MIDCAP, levels(253, at={-1: midcap_end}))
    assert await winner_after(db_session, 253) == expected


async def test_the_return_is_over_exactly_252_sessions(db_session: AsyncSession) -> None:
    """The window is the level 252 steps back, not 251, 253 or 126.

    254 points each. The level at -253 (252 steps back) is 100 for both, so
    the true 12-month returns are Nifty 110/100-1 = +10%, Midcap
    105/100-1 = +5% -> **Nifty**. Every neighbouring window gives Midcap:

    - 253 steps (start at -254): Nifty 110/200-1 = -45%, Midcap 105/50-1 = +110%
    - 251 steps (start at -252): Nifty 110/120-1 = -8.3%, Midcap +5%
    - 126 steps (start at -127): Nifty 110/200-1 = -45%, Midcap +5%
    """
    await seed(
        db_session,
        NIFTY,
        levels(254, at={-254: "200", -253: "100", -252: "120", -127: "200", -1: "110"}),
    )
    await seed(db_session, MIDCAP, levels(254, at={-254: "50", -253: "100", -1: "105"}))
    assert await winner_after(db_session, 254) == NIFTY


async def test_the_decision_is_fenced_at_as_of(db_session: AsyncSession) -> None:
    """A level after `as_of` cannot move the decision. As of the 253rd day
    Nifty +10% beats Midcap +5%; the 254th day's Midcap level of 1000 would
    make Midcap the winner if it were read."""
    await seed(db_session, NIFTY, levels(254, at={-2: "110", -1: "110"}))
    await seed(db_session, MIDCAP, levels(254, at={-2: "105", -1: "1000"}))
    assert await winner_after(db_session, 253) == NIFTY
    assert await winner_after(db_session, 254) == MIDCAP  # and it is read once it lands


async def test_all_legs_negative_is_cash_not_the_least_bad_leg(
    db_session: AsyncSession,
) -> None:
    """Nifty -5%, Midcap -10%. The least-bad leg is Nifty; the answer is
    cash. This is the test removing the absolute-momentum rule must fail."""
    await seed(db_session, NIFTY, levels(253, at={-1: "95"}))
    await seed(db_session, MIDCAP, levels(253, at={-1: "90"}))
    assert await winner_after(db_session, 253) is None


async def test_a_winner_at_exactly_zero_is_held_not_cash(db_session: AsyncSession) -> None:
    """§5.7: "cash if absolute momentum **negative**". Zero is not negative.

    The fixture sits *exactly* on the boundary: Nifty is 100 at both ends of
    its window, a 12-month return of exactly 0, and it is the winner
    because Midcap is -10%. A rule written as `<= 0` would go to cash here.
    The neighbour just below the boundary is the next test, so the pair sees
    both sides: Nifty at 99.99 (-0.01%) is cash.
    """
    await seed(db_session, NIFTY, levels(253))  # 100 -> 100: exactly 0
    await seed(db_session, MIDCAP, levels(253, at={-1: "90"}))
    assert await winner_after(db_session, 253) == NIFTY


async def test_a_winner_just_below_zero_is_cash(db_session: AsyncSession) -> None:
    await seed(db_session, NIFTY, levels(253, at={-1: "99.99"}))
    await seed(db_session, MIDCAP, levels(253, at={-1: "90"}))
    assert await winner_after(db_session, 253) is None


async def test_a_tie_goes_to_nifty_50(db_session: AsyncSession) -> None:
    """Both legs +10%. Nifty 50 is first in `LEGS`, so it wins the tie."""
    await seed(db_session, NIFTY, levels(253, at={-1: "110"}))
    await seed(db_session, MIDCAP, levels(253, at={-1: "110"}))
    assert await winner_after(db_session, 253) == NIFTY


def test_the_tie_break_is_the_priority_not_the_mapping_s_order() -> None:
    """Catalogue C: in the database test above, `winner` builds its returns
    in `LEGS` order, so "first inserted wins" and "highest priority wins"
    are the same order by construction and that test cannot tell them
    apart. Here the input order is controlled directly: the mapping lists
    Midcap **first**, and Nifty must still win; then the priority is
    reversed with the mapping unchanged, and Midcap must win. Neither
    insertion order nor key spelling can produce both answers."""
    tied = {MIDCAP: Decimal("0.1"), NIFTY: Decimal("0.1")}
    assert pick_winner(tied, priority=(NIFTY, MIDCAP)) == NIFTY
    assert pick_winner(tied, priority=(MIDCAP, NIFTY)) == MIDCAP


def test_pick_winner_on_bare_returns() -> None:
    """The pure rule, with each case written out: highest wins, `None` is
    ineligible, no eligible leg is cash, a negative winner is cash, zero is
    held."""
    priority = (NIFTY, MIDCAP)
    assert pick_winner({NIFTY: Decimal("0.05"), MIDCAP: Decimal("0.2")}, priority) == MIDCAP
    assert pick_winner({NIFTY: Decimal("0.05"), MIDCAP: None}, priority) == NIFTY
    assert pick_winner({NIFTY: None, MIDCAP: None}, priority) is None
    assert pick_winner({}, priority) is None
    assert pick_winner({NIFTY: Decimal("-0.01"), MIDCAP: None}, priority) is None
    assert pick_winner({NIFTY: Decimal("0"), MIDCAP: Decimal("-0.5")}, priority) == NIFTY


# ----------------------------------------------------- insufficient history --


async def test_a_leg_with_252_points_is_ineligible_not_zero(db_session: AsyncSession) -> None:
    """Midcap has 252 points -- one short of a 252-session return -- and a
    +100% move across them; Nifty has 253 and -5%.

    If the short leg were scored as **zero** it would beat Nifty's -5% and
    be held. If it were scored on what it has, its +100% would win. It is
    ineligible, so the only eligible leg is Nifty at -5%, and the answer
    is **cash**. (Ruling: one ineligible leg does not disqualify the other
    -- the next test shows a valid leg is still held.)"""
    await seed(db_session, NIFTY, levels(253, at={-1: "95"}))
    # Midcap starts one day later: DAYS[1]..DAYS[252].
    midcap = levels(252, at={-1: "200"})
    for day, value in zip(DAYS[1:253], midcap, strict=True):
        db_session.add(
            MarketSeriesPoint(
                series_key=MIDCAP,
                trade_date=day,
                value=Decimal(value),
                source="test",
                updated_at=NOW,
            )
        )
    await db_session.flush()
    assert await winner_after(db_session, 253) is None


async def test_one_ineligible_leg_leaves_the_other_to_be_held(
    db_session: AsyncSession,
) -> None:
    """Nifty 253 points, +5%; Midcap 252 points, +100% -> Nifty is held.
    The other side of the boundary, Midcap at 253 points with the same
    +100%, makes Midcap the winner -- so 253 is eligible and 252 is not."""
    await seed(db_session, NIFTY, levels(253, at={-1: "105"}))
    midcap = levels(253, at={-1: "200"})
    # 252 Midcap points as of DAYS[252]: start at DAYS[1].
    for day, value in zip(DAYS[1:253], midcap[1:], strict=True):
        db_session.add(
            MarketSeriesPoint(
                series_key=MIDCAP,
                trade_date=day,
                value=Decimal(value),
                source="test",
                updated_at=NOW,
            )
        )
    await db_session.flush()
    assert await winner_after(db_session, 253) == NIFTY

    # Add the missing first point: now 253 Midcap points, +100%.
    db_session.add(
        MarketSeriesPoint(
            series_key=MIDCAP,
            trade_date=DAYS[0],
            value=Decimal("100"),
            source="test",
            updated_at=NOW,
        )
    )
    await db_session.flush()
    assert await winner_after(db_session, 253) == MIDCAP


async def test_no_history_at_all_is_cash(db_session: AsyncSession) -> None:
    assert await winner_after(db_session, 253) is None


# --------------------------------------------------------------- cadence --


def test_rebalance_days_are_the_first_trading_day_of_each_month_in_the_window() -> None:
    """A window starting mid-month rebalances on its own first day, then on
    the first trading day of each later month -- the rule
    `backtest.py`'s `_rebalance_bucket` applies to a monthly entrant.
    2026-01-28 (Wed) .. 2026-03-04 (Wed): Feb 1 and Mar 1 2026 are Sundays,
    so the month starts are Feb 2 and Mar 2."""
    calendar = weekdays(date(2026, 1, 28), 26)
    assert calendar[-1] == date(2026, 3, 4)
    assert ENTRANT.rebalance_days(calendar) == [
        date(2026, 1, 28),
        date(2026, 2, 2),
        date(2026, 3, 2),
    ]


def _rotation_fixture() -> tuple[list[str], list[str]]:
    """Levels by index into `DAYS`, for the stitch tests.

    Warm-up: both legs 100 for indices 0..260 (all of 2025).

    - Jan 1 (261): Nifty 110 (+10% on its 12-month window, which starts at
      index 9 = 100), Midcap 90 (-10%). **Decision at Jan 1: Nifty.**
    - Jan 2 (262): Nifty 121 (+10% on the day). Flat after through Feb 2.
    - Feb 2 (283): Midcap 200. Nifty is 121 (+21% on a window starting at
      index 31 = 100), Midcap +100%. **Decision at Feb 2: Midcap.**
    - Feb 3 (284): Midcap 220 (+10% on the day), Nifty 60.5 (-50%).
    """
    nifty = ["100"] * 261 + ["110"] + ["121"] * 22 + ["60.5"]
    midcap = ["100"] * 261 + ["90"] * 22 + ["200", "220"]
    assert len(nifty) == len(midcap) == 285
    return nifty, midcap


async def test_each_month_s_choice_earns_the_returns_after_it_is_made(
    db_session: AsyncSession,
) -> None:
    """**The look-ahead test.** The leg chosen at a rebalance day's close
    earns from that close to the next rebalance, never the step *into* the
    day it was chosen on.

    Window: Jan 1 (261) .. Feb 3 (284), 24 points. By hand from
    `_rotation_fixture`, base 1:

    - Jan 1: 1 (the first point). Nifty chosen.
    - Jan 2: Nifty 110 -> 121 = x1.1 -> **1.1**; flat through Jan 30.
    - Feb 2: still holding Nifty (chosen Jan 1), 121 -> 121 -> **1.1**.
      Midcap chosen at the close.
    - Feb 3: Midcap 200 -> 220 = x1.1 -> **1.21**.

    The look-ahead stitch -- applying Feb 2's choice (Midcap) to the step
    *into* Feb 2 -- would give 1.1 x 200/90 = 2.444... on Feb 2. A stitch
    that never switches would give 1.1 x 60.5/121 = 0.55 on Feb 3.
    """
    nifty, midcap = _rotation_fixture()
    await seed(db_session, NIFTY, nifty)
    await seed(db_session, MIDCAP, midcap)
    assert (DAYS[JAN_1], DAYS[FEB_2]) == (date(2026, 1, 1), date(2026, 2, 2))

    curve = await ENTRANT.stitched_curve(db_session, end=DAYS[284], sessions=24)

    assert [day for day, _ in curve] == DAYS[261:285]
    expected = [Decimal("1")] + [Decimal("1.1")] * 22 + [Decimal("1.21")]
    assert [value for _, value in curve] == expected

    # Scored by the same function as every other entrant. 24 points span 23
    # return periods, so CAGR = 1.21 ** (252 / 23) - 1.
    scored = score_curve(curve)
    assert scored.cagr_after_costs == pytest.approx(1.21 ** (252 / 23) - 1, rel=1e-9)
    assert scored.trades == 0


async def test_a_mid_month_change_waits_for_the_next_month(db_session: AsyncSession) -> None:
    """**The cadence test.** Monthly means a better leg appearing mid-month
    is not switched into until the next month's first trading day.

    - Jan 1 (261): Nifty 110 (+10%), Midcap 90 (-10%). Nifty chosen.
    - Jan 2 (262, a Friday): Midcap 300 (+200%) -- now the better leg.
    - Jan 5 (263, Monday of the next ISO week): unchanged.
    - Jan 6 (264): Nifty 110 -> 99 (-10%), Midcap 300 -> 600 (x2).

    Window Jan 1 .. Jan 7 (261..265). Monthly holds Nifty all window:
    **1, 1, 1, 0.9, 0.9**. A daily cadence switches at Jan 2's close and a
    weekly one at Jan 5's; either gives 2 on Jan 6.
    """
    nifty = ["100"] * 261 + ["110"] * 3 + ["99"] * 2
    midcap = ["100"] * 261 + ["90"] + ["300"] * 2 + ["600"] * 2
    await seed(db_session, NIFTY, nifty)
    await seed(db_session, MIDCAP, midcap)

    curve = await ENTRANT.stitched_curve(db_session, end=DAYS[265], sessions=5)

    assert [day for day, _ in curve] == DAYS[261:266]
    assert [value for _, value in curve] == [
        Decimal("1"),
        Decimal("1"),
        Decimal("1"),
        Decimal("0.9"),
        Decimal("0.9"),
    ]


async def test_a_window_without_history_is_flat_cash(db_session: AsyncSession) -> None:
    """Ten points of each leg: no decision can be made, so the entrant sits
    in cash -- a flat curve, which `score_curve` reads as a 0% CAGR."""
    await seed(db_session, NIFTY, ["100", "150"] * 5)
    await seed(db_session, MIDCAP, ["100", "150"] * 5)
    curve = await ENTRANT.stitched_curve(db_session, end=DAYS[9], sessions=10)
    assert [value for _, value in curve] == [Decimal("1")] * 10
    assert score_curve(curve).cagr_after_costs == 0.0


async def test_a_held_leg_missing_a_level_is_refused(db_session: AsyncSession) -> None:
    """The calendar is Nifty 50's own dates, so a gap can only be in the
    other leg. `_rotation_fixture` holds Midcap from Feb 2; drop Midcap's
    Feb 3 level and the Feb 2 -> Feb 3 step has no level to earn. The stitch
    must refuse, naming the leg and the date, rather than treat the missing
    step as flat (which would silently be cash)."""
    nifty, midcap = _rotation_fixture()
    await seed(db_session, NIFTY, nifty)
    await seed(db_session, MIDCAP, midcap[:284])  # no Feb 3 Midcap level
    with pytest.raises(ValueError, match=r"index:nifty_midcap_150.*2026-02-03"):
        await ENTRANT.stitched_curve(db_session, end=DAYS[284], sessions=24)
