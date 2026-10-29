"""Section 4.5's suspended/delisted state, end to end through the real ingest.

Every other test of this state hand-sets `inst.is_suspended = True` on a
fixture, which proves the guards work and proves nothing about whether
production can ever reach them -- and until this branch, it could not: item 33
of `docs/superpowers/notes/2026-10-17-m2d-deferred.md` records that nothing in
the codebase ever wrote the column. The two tests below start from an actual
`EQUITY_L.csv` payload over a mocked HTTP transport, run the real
`instruments_sync` job, and assert that the guards three milestones built
(`validation.py`, `fills.py`, `sweeps.py`, `triggers.py`) now fire for a reason
NSE can produce.

Each test asserts the frozen behaviour *and* the thawed behaviour from the same
fixture, with only the ingested payload differing between them. That is
deliberate: a test that only asserts the refusal cannot tell "refused because
suspended" apart from "refused because the fixture was never viable", and this
suite has been bitten by exactly that vacuity before. The thaw half doubles as
the proof that `sync_equity_master`'s clearing path releases a position rather
than stranding it.
"""

from collections.abc import AsyncIterator
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
import respx
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.calendar.domain import TradingCalendar
from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.jobs import JobDeps, sync_instruments
from paperbull.market_data.live.store import TickStore
from paperbull.market_data.nse.http import NseHttp
from paperbull.market_data.nse.urls import EQUITY_LIST_URL
from paperbull.market_data.sessions import NseSessions
from paperbull.platform.clock import FakeClock
from paperbull.trading.enums import OrderSide, OrderStatus, OrderType, TriggerReason, Validity
from paperbull.trading.errors import OrderRejected
from paperbull.trading.exit_plans import set_plan
from paperbull.trading.models import Order
from paperbull.trading.orders import place_order
from paperbull.trading.sweeps import fire_due_exit_dates
from paperbull.trading.validation import OrderRequest

from .test_ledger import make_portfolio
from .test_schema import make_holding

DEMO = Path(__file__).resolve().parents[2] / "data" / "demo"
# INFY, not 3IINFOLTD: a plain EQ-series line, so nothing about the refusals
# below can come from the trade-to-trade or SME warnings instead.
HELD_ISIN = "INE009A01021"
HELD_SYMBOL = "INFY"

MASTER_DAY = date(2026, 9, 18)  # a Friday; the day each EQUITY_L sync is dated
EXIT_SATURDAY = date(2026, 9, 19)  # no session of its own -- due on the Friday
SWEEP_TS = datetime(2026, 9, 18, 9, 50, tzinfo=UTC)  # 15:20 IST, §4.3's fire time
ORDER_TS = datetime(2026, 9, 18, 13, 0, tzinfo=UTC)  # 18:30 IST, after the close


def sessions() -> NseSessions:
    return NseSessions(TradingCalendar([]))


@pytest.fixture
async def deps(tmp_path: Path) -> AsyncIterator[JobDeps]:
    async with (
        NseHttp(tmp_path / "nse", min_interval=0.0) as http,
        NseHttp(tmp_path / "assets", min_interval=0.0) as assets,
    ):
        yield JobDeps(http=http, clock=FakeClock(SWEEP_TS), assets=assets, redis=None)


def master_csv(*, without: str | None = None) -> bytes:
    """The demo EQUITY_L.csv, optionally with one symbol's line withdrawn.

    Withdrawing a line is the whole signal: NSE titles this file "securities
    available for trading", so a symbol it stops carrying is one the exchange
    no longer admits to the equity segment.
    """
    lines = (DEMO / "EQUITY_L.csv").read_text().splitlines()
    if without is not None:
        lines = [line for line in lines if not line.startswith(f"{without},")]
    return ("\n".join(lines) + "\n").encode()


def serve(body: bytes) -> None:
    respx.get(EQUITY_LIST_URL).mock(return_value=httpx.Response(200, content=body))


async def ingest(session: AsyncSession, deps: JobDeps, *, without: str | None = None) -> str:
    serve(master_csv(without=without))
    detail = await sync_instruments(session, deps, MASTER_DAY)
    await session.commit()
    return detail


async def held_instrument(session: AsyncSession) -> Instrument:
    inst = await session.scalar(select(Instrument).where(Instrument.isin == HELD_ISIN))
    assert inst is not None, "the equity-master sync should have created it"
    return inst


async def seed_close(session: AsyncSession, instrument_id: int) -> None:
    """A close for MASTER_DAY, so neither refusal below can be "no price".

    `quote_order` rejects an order with no reference price *before* it ever
    reaches `validate()`'s suspension check (quoting.py), and
    `_current_price` returns `None` for an instrument with no bars at all,
    which would stop the exit-date sweep for a reason that has nothing to do
    with suspension. Both tests need this row or they pass for the wrong
    reason.
    """
    session.add(
        CandleDaily(
            instrument_id=instrument_id,
            trade_date=MASTER_DAY,
            open=Decimal("1240.00"),
            high=Decimal("1260.00"),
            low=Decimal("1235.00"),
            close=Decimal("1250.00"),
            prev_close=Decimal("1240.00"),
            volume=1_000_000,
            turnover=Decimal("1250000000"),
            source="nse_bhavcopy",
        )
    )
    await session.commit()


def sell_request(instrument_id: int) -> OrderRequest:
    return OrderRequest(
        instrument_id=instrument_id,
        side=OrderSide.SELL,
        type=OrderType.MARKET,
        qty=Decimal("100"),
        limit_price=None,
        validity=Validity.GTC,
    )


@respx.mock
async def test_an_ingested_suspension_refuses_an_order_and_lifting_it_accepts_one(
    db_session: AsyncSession, deps: JobDeps, redis_client: Redis
) -> None:
    detail = await ingest(db_session, deps)
    assert "created=3" in detail and "removed_from_master=0" in detail

    inst = await held_instrument(db_session)
    portfolio = await make_portfolio(db_session)
    await make_holding(db_session, portfolio.id, inst.id)
    await seed_close(db_session, inst.id)

    # The signal, as NSE emits it: INFY stops being carried by EQUITY_L.
    frozen_detail = await ingest(db_session, deps, without=HELD_SYMBOL)
    assert "removed_from_master=1" in frozen_detail and "unsuspended=0" in frozen_detail
    await db_session.refresh(inst)
    assert inst.is_suspended is True

    clock = FakeClock(ORDER_TS)
    store = TickStore(redis_client, clock)
    with pytest.raises(OrderRejected, match="is suspended from trading"):
        await place_order(
            db_session,
            clock,
            store,
            portfolio=portfolio,
            request=sell_request(inst.id),
            sessions=sessions(),
        )
    assert await db_session.scalar(select(Order).where(Order.portfolio_id == portfolio.id)) is None

    # NSE lists it again. The same request, the same fixture, the same clock.
    thawed_detail = await ingest(db_session, deps)
    assert "unsuspended=1" in thawed_detail
    await db_session.refresh(inst)
    assert inst.is_suspended is False

    placed = await place_order(
        db_session,
        clock,
        store,
        portfolio=portfolio,
        request=sell_request(inst.id),
        sessions=sessions(),
    )
    await db_session.commit()
    assert placed.order.status == OrderStatus.PENDING  # the market is shut, not the instrument


@respx.mock
async def test_an_ingested_suspension_freezes_a_holding_the_exit_date_sweep_would_sell(
    db_session: AsyncSession, deps: JobDeps, redis_client: Redis
) -> None:
    await ingest(db_session, deps)
    inst = await held_instrument(db_session)
    portfolio = await make_portfolio(db_session)
    holding = await make_holding(db_session, portfolio.id, inst.id)
    clock = FakeClock(SWEEP_TS)
    await set_plan(
        db_session,
        clock,
        redis_client,
        holding=holding,
        stop_loss=None,
        target=None,
        exit_date=EXIT_SATURDAY,
    )
    await seed_close(db_session, inst.id)

    await ingest(db_session, deps, without=HELD_SYMBOL)

    frozen = await fire_due_exit_dates(db_session, clock, sessions=sessions(), redis=redis_client)

    assert frozen == 0
    await db_session.refresh(holding)
    assert holding.qty == Decimal("100")  # §4.5: frozen, and not sellable
    assert (
        await db_session.scalar(
            select(Order).where(Order.trigger_reason == TriggerReason.EXIT_DATE)
        )
        is None
    )

    # The plan is still armed, so the thaw proves the sweep was genuinely due
    # and was skipped for the suspension -- not that it had nothing to do.
    await ingest(db_session, deps)

    fired = await fire_due_exit_dates(db_session, clock, sessions=sessions(), redis=redis_client)

    assert fired == 1
    await db_session.refresh(holding)
    assert holding.qty == Decimal("0")
    order = await db_session.scalar(
        select(Order).where(Order.trigger_reason == TriggerReason.EXIT_DATE)
    )
    assert order is not None and order.status == OrderStatus.FILLED
