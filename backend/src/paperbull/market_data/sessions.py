"""Market sessions behind one interface, so the trading engine never asks the
NSE calendar directly.

Adding an asset class (crypto, say) is additive, and the order lifecycle
itself needs no changes: `orders.py`, `fills.py`, `holdings.py` and
`ledger.py` carry no asset-class branch at all, quantity is already
NUMERIC(18,8), sessions arrive as a `MarketSessions` parameter, and
instruments already carry an asset class. The four touch points are:

1. a constant in `AssetClass`;
2. a `MarketSessions` implementation (a 24/7 market answers True to `is_open`
   and `is_trading_day`, returns whole-day `session_bounds`, and takes
   `next_session_close` to the next midnight);
3. registration in `sessions_for`;
4. quantity and price rules in `trading/validation.py` -- note that an asset
   class missing from its `_QUANTITY_RULES` table is rejected outright, so a
   fractional instrument cannot silently inherit whole-share semantics.

**Charges are the one place the seam is absent rather than present.**
`charge_rates` is keyed on `effective_from` alone (uniquely), `rates_for`
takes only a date, and every `ChargeRates` field is an NSE-equity concept
(`stt_pct`, `stamp_duty_pct`, `dp_charge`, ...). Nothing today can reach it
with a non-equity instrument, because validation rejects an unknown asset
class first -- but a per-asset-class fee schedule needs a schema change, as
`effective_from` would have to become a composite key with the asset class.
Build that before the first non-equity fill, or it will be charged securities
transaction tax and a depository fee.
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
    NSE_INDEX = "nse_index"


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
    if asset_class in (AssetClass.NSE_EQUITY, AssetClass.NSE_INDEX):
        # An index's levels are published across the same hours as the cash
        # market that prices it, so it shares NseSessions rather than
        # declaring a second set of bounds. A third asset class (crypto,
        # 24/7) gets its own branch here returning its own MarketSessions
        # implementation -- not a special case bolted onto this one.
        return NseSessions(await load_calendar(session))
    raise UnknownAssetClass(asset_class)
