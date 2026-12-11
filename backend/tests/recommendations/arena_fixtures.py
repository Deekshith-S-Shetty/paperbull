"""Shared fixtures for the model-portfolio runner tests (M3e Task 6).

Every figure a test asserts is derived by hand in that test, from the
literals here: a ₹10,00,000 book, the seeded charge rates, §4.2's slippage
(0.05 % + 10 % of the order's share of 20-day turnover) and §5.5's +2 %
don't-chase limit sized with §4.1's 0.5 % buffer.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.sessions import AssetClass
from paperbull.platform.clock import IST, FakeClock
from paperbull.recommendations.arena.launch import launch_models
from paperbull.recommendations.arena.registry import EntrantSpec
from paperbull.research.pit import PointInTimeData
from paperbull.research.strategy import Horizon, RebalanceSchedule, TargetPosition

NOW = datetime(2026, 1, 1, 3, 0, tzinfo=UTC)
#: ₹1,000 crore a day: §4.2's impact term is then a clean fraction.
BIG_TURNOVER = Decimal("10000000000.00")

_seq = iter(range(1, 100_000))


def weekdays(anchor: date, count: int) -> list[date]:
    days: list[date] = []
    day = anchor
    while len(days) < count:
        if day.weekday() < 5:
            days.append(day)
        day += timedelta(days=1)
    return days


def ist(day: date, hh: int, mm: int) -> datetime:
    return datetime.combine(day, time(hh, mm), tzinfo=IST).astimezone(UTC)


def night_of(day: date) -> FakeClock:
    """23:50 IST on `day`: the nightly runner's own slot (R-I)."""
    return FakeClock(ist(day, 23, 50))


async def make_instrument(db: AsyncSession, symbol: str | None = None, **extra: object) -> int:
    n = next(_seq)
    inst = Instrument(
        isin=f"INE{n:06d}T06",
        symbol=symbol or f"T6S{n}",
        name=symbol or f"T6S{n}",
        series="EQ",
        symbol_as_of=date(2025, 1, 1),
        created_at=NOW,
        updated_at=NOW,
        **({"asset_class": AssetClass.NSE_EQUITY} | extra),
    )
    db.add(inst)
    await db.flush()
    return inst.id


async def make_bar(
    db: AsyncSession,
    instrument_id: int,
    day: date,
    *,
    close: str,
    open_: str | None = None,
    turnover: Decimal = BIG_TURNOVER,
) -> None:
    last = Decimal(close)
    first = Decimal(open_) if open_ is not None else last
    db.add(
        CandleDaily(
            instrument_id=instrument_id,
            trade_date=day,
            open=first,
            high=max(first, last),
            low=min(first, last),
            close=last,
            prev_close=last,
            volume=int(turnover / last),
            turnover=turnover,
            source="test",
        )
    )
    await db.flush()


Picks = Callable[[date, PointInTimeData], Awaitable[Sequence[TargetPosition]]]


class Scripted:
    """A strategy whose `select` is supplied per test, and which records what
    it was asked: the dates it ran on and the book it was shown."""

    def __init__(
        self,
        picks: Picks,
        *,
        code: str = "scripted",
        rebalance: RebalanceSchedule = RebalanceSchedule.DAILY,
    ) -> None:
        self.code = code
        self.horizon = Horizon.POSITIONAL
        self.rebalance = rebalance
        self._picks = picks
        self.calls: list[date] = []
        self.books: list[frozenset[int] | None] = []

    async def select(self, as_of: date, data: PointInTimeData) -> list[TargetPosition]:
        self.calls.append(as_of)
        self.books.append(data.held)
        return list(await self._picks(as_of, data))


def by_day(table: dict[date, list[TargetPosition]]) -> Picks:
    async def picks(as_of: date, data: PointInTimeData) -> Sequence[TargetPosition]:
        return table.get(as_of, [])

    return picks


def spec_for(strategy: Scripted, *, needs_mood: bool = False) -> EntrantSpec:
    return EntrantSpec(
        code=strategy.code,
        name=strategy.code,
        description="test",
        factory=lambda: strategy,
        is_benchmark=False,
        needs_mood=needs_mood,
    )


async def launch(db: AsyncSession, specs: Sequence[EntrantSpec], on: date) -> dict[str, int]:
    """Launch at 10:00 IST on `on`, committed, returning code -> portfolio id."""
    report = await launch_models(db, FakeClock(ist(on, 10, 0)), write=True, entrants=specs)
    await db.commit()
    return {m.code: m.portfolio_id for m in report.models if m.portfolio_id is not None}


def w(instrument_id: int, weight: str) -> TargetPosition:
    return TargetPosition(instrument_id=instrument_id, weight=Decimal(weight))
