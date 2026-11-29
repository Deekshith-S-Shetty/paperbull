"""`GLOBAL_BAR_CLOSE` / `bar_closed_before`, and the settled-bar backfill.

Expected values are hand-computed and restated as literals here, never read
back from the module under test.
"""

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.global_history import (
    GLOBAL_BAR_CLOSE,
    GlobalSummary,
    TickerSummary,
    backfill_global,
    bar_closed_before,
)
from paperbull.market_data.series import keys
from paperbull.market_data.series.repository import SeriesPoint, load_series, upsert_points
from paperbull.market_data.sources.protocols import IntradayCandle
from paperbull.platform.clock import FakeClock

_UTC_NOON = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)


def _candle(day: date, close: str) -> IntradayCandle:
    value = Decimal(close)
    return IntradayCandle(
        ts=datetime(day.year, day.month, day.day, tzinfo=UTC),
        open=value,
        high=value,
        low=value,
        close=value,
        volume=1000,
    )


# ------------------------------------------------------------ bar_closed_before --


def test_the_registry_covers_exactly_the_five_global_tickers() -> None:
    """A counted set does not extend -- assert the whole key set, not a count."""
    assert set(GLOBAL_BAR_CLOSE) == {"^GSPC", "^IXIC", "INR=X", "BZ=F", "^TNX"}


def test_us_ticker_closes_at_1600_new_york_not_a_minute_before() -> None:
    # Friday 2026-11-20, 16:00 America/New_York (EST, UTC-5) = 21:00 UTC.
    day = date(2026, 11, 20)
    assert bar_closed_before("^GSPC", day, datetime(2026, 11, 20, 20, 59, tzinfo=UTC)) is False
    assert bar_closed_before("^GSPC", day, datetime(2026, 11, 20, 21, 0, tzinfo=UTC)) is True


def test_usdinr_weekday_bar_closes_same_date_at_1700_new_york() -> None:
    # Friday 2026-11-20, 17:00 America/New_York (EST) = 22:00 UTC.
    day = date(2026, 11, 20)
    assert bar_closed_before("INR=X", day, datetime(2026, 11, 20, 21, 59, tzinfo=UTC)) is False
    assert bar_closed_before("INR=X", day, datetime(2026, 11, 20, 22, 0, tzinfo=UTC)) is True


def test_usdinr_weekend_bar_rolls_forward_to_the_next_mondays_close() -> None:
    """A weekend-dated bar (Pre-flight 3's 7 Saturdays / 6 Sundays) is still
    the in-progress bar for the week ahead -- it must not be treated as
    closed on its own weekend date, nor on the weekday before the next
    Monday's close."""
    saturday = date(2026, 11, 21)
    # One second before Monday's 22:00 UTC close: still open.
    assert bar_closed_before("INR=X", saturday, datetime(2026, 11, 23, 21, 59, tzinfo=UTC)) is False
    # Even well into the following Monday daytime, before the close hour.
    assert bar_closed_before("INR=X", saturday, datetime(2026, 11, 23, 10, 0, tzinfo=UTC)) is False
    assert bar_closed_before("INR=X", saturday, datetime(2026, 11, 23, 22, 0, tzinfo=UTC)) is True


def test_brent_weekend_bar_also_rolls_forward() -> None:
    sunday = date(2026, 11, 22)
    assert bar_closed_before("BZ=F", sunday, datetime(2026, 11, 23, 21, 59, tzinfo=UTC)) is False
    assert bar_closed_before("BZ=F", sunday, datetime(2026, 11, 23, 22, 0, tzinfo=UTC)) is True


# ------------------------------------------------------------------- backfill --


class FakeYahoo:
    def __init__(self, rows: dict[str, list[IntradayCandle]]) -> None:
        self._rows = rows
        self.calls: list[tuple[str, date, date]] = []

    async def daily_candles(self, symbol: str, start: date, end: date) -> list[IntradayCandle]:
        self.calls.append((symbol, start, end))
        return self._rows.get(symbol, [])


async def test_only_closed_bars_are_offered(db_session: AsyncSession) -> None:
    """An in-progress bar (dated today, 2026-11-30, a Monday -- not yet
    closed under `_UTC_NOON`) must never be offered, let alone written."""
    closed_day = date(2026, 11, 20)
    open_day = date(2026, 11, 30)
    yahoo = FakeYahoo({"^GSPC": [_candle(closed_day, "100.00"), _candle(open_day, "999.00")]})
    clock = FakeClock(_UTC_NOON)

    summary = await backfill_global(
        db_session, yahoo, start=date(2026, 11, 1), end=date(2026, 11, 30), clock=clock, write=True
    )

    assert summary.per_ticker["^GSPC"] == TickerSummary(offered=1, changed=0, max_diff=None)
    stored = await load_series(db_session, [keys.SP500], closed_day, open_day)
    rows = {row.trade_date: row.value for row in stored.get(keys.SP500, [])}
    assert rows == {closed_day: Decimal("100.000000")}


async def test_changed_rows_and_the_largest_difference_are_reported(
    db_session: AsyncSession,
) -> None:
    day_a, day_b = date(2026, 11, 18), date(2026, 11, 19)
    await upsert_points(
        db_session,
        [
            SeriesPoint(keys.SP500, day_a, Decimal("100.00")),
            SeriesPoint(keys.SP500, day_b, Decimal("200.00")),
        ],
        source="yfinance",
        clock=FakeClock(_UTC_NOON),
    )
    # day_a's new value matches what's stored (no change); day_b differs by 5.
    yahoo = FakeYahoo({"^GSPC": [_candle(day_a, "100.00"), _candle(day_b, "205.00")]})
    clock = FakeClock(_UTC_NOON)

    summary = await backfill_global(
        db_session, yahoo, start=day_a, end=day_b, clock=clock, write=True
    )

    assert summary.per_ticker["^GSPC"] == TickerSummary(
        offered=2, changed=1, max_diff=Decimal("5.00")
    )
    stored = await load_series(db_session, [keys.SP500], day_a, day_b)
    rows = {row.trade_date: row.value for row in stored.get(keys.SP500, [])}
    assert rows[day_b] == Decimal("205.000000")  # the new, settled value won


async def test_a_partial_nightly_snapshot_is_corrected_by_the_backfill(
    db_session: AsyncSession,
) -> None:
    """Ruling R-O: the backfill upserts (not insert-only) because the row it
    replaces is a partial snapshot from the *same* source, not a higher
    authority's data."""
    day = date(2026, 11, 16)
    await upsert_points(
        db_session,
        [SeriesPoint(keys.USDINR, day, Decimal("83.10"))],  # the partial snapshot
        source="yfinance",
        clock=FakeClock(_UTC_NOON),
    )
    yahoo = FakeYahoo({"INR=X": [_candle(day, "83.45")]})  # the settled bar

    await backfill_global(
        db_session, yahoo, start=day, end=day, clock=FakeClock(_UTC_NOON), write=True
    )

    stored = await load_series(db_session, [keys.USDINR], day, day)
    assert stored[keys.USDINR][0].value == Decimal("83.450000")


async def test_a_dry_run_reports_but_writes_nothing(db_session: AsyncSession) -> None:
    day = date(2026, 11, 18)
    yahoo = FakeYahoo({"^GSPC": [_candle(day, "100.00")]})

    summary = await backfill_global(
        db_session, yahoo, start=day, end=day, clock=FakeClock(_UTC_NOON), write=False
    )

    assert summary.per_ticker["^GSPC"].offered == 1
    stored = await load_series(db_session, [keys.SP500], day, day)
    assert stored == {}


async def test_end_is_widened_by_one_day_before_reaching_yfinance(
    db_session: AsyncSession,
) -> None:
    """`daily_candles` treats `end` as exclusive; the caller's own `end`
    would otherwise silently drop the last settled day."""
    start, end = date(2026, 11, 1), date(2026, 11, 20)
    yahoo = FakeYahoo({})

    await backfill_global(
        db_session, yahoo, start=start, end=end, clock=FakeClock(_UTC_NOON), write=True
    )

    assert all(call_end == end.replace(day=21) for _symbol, _start, call_end in yahoo.calls)


async def test_an_inverted_range_is_refused(db_session: AsyncSession) -> None:
    yahoo = FakeYahoo({})
    with pytest.raises(ValueError, match="after end"):
        await backfill_global(
            db_session,
            yahoo,
            start=date(2026, 11, 2),
            end=date(2026, 11, 1),
            clock=FakeClock(_UTC_NOON),
            write=True,
        )


async def test_no_closed_bars_reports_an_empty_but_honest_summary(
    db_session: AsyncSession,
) -> None:
    yahoo = FakeYahoo({})
    summary = await backfill_global(
        db_session,
        yahoo,
        start=date(2026, 11, 1),
        end=date(2026, 11, 2),
        clock=FakeClock(_UTC_NOON),
        write=True,
    )
    assert summary == GlobalSummary(
        {ticker: TickerSummary(0, 0, None) for ticker in keys.GLOBAL_TICKERS}
    )
