"""Market sessions behind one interface, so the trading engine never asks the
NSE calendar directly.

Adding an asset class (crypto, say) is additive and touches nothing in
`trading/`: add a constant to `AssetClass`, write a `MarketSessions`
implementation for it (a 24/7 market answers True to `is_open` and
`is_trading_day` and returns whole-day `session_bounds`), register it in
`sessions_for`, and add its quantity and price rules to
`trading/validation.py`. Orders, fills, holdings and P&L need no changes:
quantity is already NUMERIC and instruments already carry an asset class.
"""

from datetime import date, datetime
from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.calendar.domain import TradingCalendar
from paperbull.market_data.calendar.repository import load_calendar
from paperbull.platform.errors import DomainError


class UnknownAssetClass(DomainError):
    """An instrument's `asset_class` has no registered `MarketSessions`.

    A `DomainError` (422), not a bare exception: `POST /orders` is the first
    caller that can reach this, and a config gap here is a client-fixable
    "PaperBull cannot trade this yet" -- not a 500.
    """

    code, status_code = "unknown_asset_class", 422


class AssetClass:
    NSE_EQUITY = "nse_equity"


class MarketSessions(Protocol):
    @property
    def asset_class(self) -> str: ...

    def is_open(self, at: datetime) -> bool: ...

    def is_trading_day(self, day: date) -> bool: ...

    def session_bounds(self, day: date) -> tuple[datetime, datetime] | None: ...

    def previous_trading_day(self, before: date) -> date: ...

    def next_session_close(self, at: datetime) -> datetime: ...


class NseSessions:
    """NSE cash market: 09:15-15:30 IST on calendar trading days."""

    def __init__(self, calendar: TradingCalendar) -> None:
        self._calendar = calendar

    @property
    def asset_class(self) -> str:
        return AssetClass.NSE_EQUITY

    def is_open(self, at: datetime) -> bool:
        return self._calendar.is_market_open(at)

    def is_trading_day(self, day: date) -> bool:
        return self._calendar.is_trading_day(day)

    def session_bounds(self, day: date) -> tuple[datetime, datetime] | None:
        session = self._calendar.session(day)
        if session is None:
            return None
        return (session.opens_at, session.closes_at)

    def previous_trading_day(self, before: date) -> date:
        return self._calendar.previous_trading_day(before)

    def next_session_close(self, at: datetime) -> datetime:
        return self._calendar.next_session_close(at)


async def sessions_for(asset_class: str, session: AsyncSession) -> MarketSessions:
    if asset_class == AssetClass.NSE_EQUITY:
        return NseSessions(await load_calendar(session))
    raise UnknownAssetClass(asset_class)
