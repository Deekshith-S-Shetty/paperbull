from datetime import UTC, date, datetime

import pytest

from paperbull.market_data.calendar.domain import CalendarDay, TradingCalendar
from paperbull.market_data.sessions import (
    AssetClass,
    MarketSessions,
    NseSessions,
    UnknownAssetClass,
    sessions_for,
)


def nse() -> NseSessions:
    # 2026-09-28 is a Monday; make the 29th a holiday to prove the calendar is used.
    return NseSessions(
        TradingCalendar([CalendarDay(date(2026, 9, 29), False, note="Test holiday")])
    )


def test_nse_sessions_satisfies_the_protocol() -> None:
    sessions: MarketSessions = nse()
    assert sessions.asset_class == AssetClass.NSE_EQUITY


def test_open_only_inside_the_session() -> None:
    sessions = nse()
    assert sessions.is_open(datetime(2026, 9, 28, 5, 0, tzinfo=UTC)) is True  # 10:30 IST
    assert sessions.is_open(datetime(2026, 9, 28, 3, 0, tzinfo=UTC)) is False  # 08:30 IST
    assert sessions.is_open(datetime(2026, 9, 28, 11, 0, tzinfo=UTC)) is False  # 16:30 IST


def test_holidays_and_weekends_are_not_trading_days() -> None:
    sessions = nse()
    assert sessions.is_trading_day(date(2026, 9, 28)) is True
    assert sessions.is_trading_day(date(2026, 9, 29)) is False  # holiday override
    assert sessions.is_trading_day(date(2026, 9, 27)) is False  # Sunday


def test_session_bounds_are_utc_and_none_on_a_closed_day() -> None:
    sessions = nse()
    bounds = sessions.session_bounds(date(2026, 9, 28))
    assert bounds == (
        datetime(2026, 9, 28, 3, 45, tzinfo=UTC),  # 09:15 IST
        datetime(2026, 9, 28, 10, 0, tzinfo=UTC),  # 15:30 IST
    )
    assert sessions.session_bounds(date(2026, 9, 29)) is None


def test_previous_trading_day_skips_the_holiday() -> None:
    assert nse().previous_trading_day(date(2026, 9, 30)) == date(2026, 9, 28)


async def test_sessions_for_builds_nse_from_the_database(db_session) -> None:
    sessions = await sessions_for(AssetClass.NSE_EQUITY, db_session)
    assert sessions.asset_class == AssetClass.NSE_EQUITY


async def test_sessions_for_rejects_an_unknown_asset_class(db_session) -> None:
    with pytest.raises(UnknownAssetClass, match="crypto"):
        await sessions_for("crypto", db_session)


async def test_an_index_trades_on_the_same_session_as_equity(db_session) -> None:
    # The index's levels are published across the equity session, so it
    # reuses those bounds rather than declaring its own -- but it goes
    # through `sessions_for` like everything else, so a third asset class
    # (crypto, with 24/7 bounds) has a place to be added.
    sessions = await sessions_for(AssetClass.NSE_INDEX, db_session)
    equity = await sessions_for(AssetClass.NSE_EQUITY, db_session)
    assert sessions.session_bounds(date(2026, 9, 11)) == equity.session_bounds(date(2026, 9, 11))
