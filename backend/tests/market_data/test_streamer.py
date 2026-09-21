from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.live.store import Quote, TickStore
from paperbull.market_data.live.streamer import Streamer, StreamerConfig
from paperbull.market_data.sources.protocols import SourceUnavailable
from paperbull.market_data.sources.router import SourceRouter
from paperbull.platform.clock import FakeClock

OPEN = datetime(2026, 9, 11, 5, 0, tzinfo=UTC)  # 10:30 IST, inside the session
CLOSED = datetime(2026, 9, 11, 13, 0, tzinfo=UTC)  # 18:30 IST


# No shared instrument factory exists yet in this test package (there is no
# tests/market_data/factories.py) -- this is the minimal local stand-in for
# the brief's `make_instrument` helper, scoped to this test module. It
# commits (rather than just flushes) because the streamer's `flush_once`
# reads through the separate `db_sessionmaker` connection, which only sees
# committed rows.
async def make_instrument(session: AsyncSession, *, symbol: str, isin: str) -> Instrument:
    instrument = Instrument(
        isin=isin,
        symbol=symbol,
        name=symbol,
        series="EQ",
        symbol_as_of=date(2026, 9, 10),
        created_at=OPEN,
        updated_at=OPEN,
    )
    session.add(instrument)
    await session.commit()
    return instrument


def quote(
    instrument_id: int, price: str, *, ts: datetime, source: str, mode: str = "live"
) -> Quote:
    return Quote(
        instrument_id=instrument_id,
        last_price=Decimal(price),
        close_price=Decimal("1274.0"),
        volume=None,
        ts=ts,
        source=source,
        mode=mode,  # type: ignore[arg-type]
    )


class FakePoller:
    def __init__(self, name: str, mode: str, answers: list[list[Quote] | Exception]) -> None:
        self.name = name
        self.mode = mode
        self.answers = answers
        self.seen: list[list[int]] = []

    async def quotes(self, instrument_ids):  # type: ignore[no-untyped-def]
        self.seen.append(list(instrument_ids))
        answer = self.answers[min(len(self.seen) - 1, len(self.answers) - 1)]
        if isinstance(answer, Exception):
            raise answer
        return answer


async def no_sleep(_seconds: float) -> None:
    return None


def make_streamer(redis_client, clock, pollers, *, always_on=True, sessionmaker=None) -> Streamer:
    return Streamer(
        store=TickStore(redis_client, clock),
        sessionmaker=sessionmaker,
        clock=clock,
        poll_router=SourceRouter("quotes", pollers, clock),
        config=StreamerConfig(poll_interval=0.01, flush_interval=0.01),
        sleep=no_sleep,
        always_on=always_on,
    )


async def test_poll_publishes_quotes_for_the_interest_set(redis_client, db_sessionmaker) -> None:
    clock = FakeClock(OPEN)
    poller = FakePoller(
        "upstox_rest", "live", [[quote(1, "1257.5", ts=OPEN, source="upstox_rest")]]
    )
    streamer = make_streamer(redis_client, clock, [poller], sessionmaker=db_sessionmaker)
    store = TickStore(redis_client, clock)
    await store.register_interest([1])

    assert await streamer.poll_once() == "upstox_rest"
    assert poller.seen == [[1]]
    stored = await store.get(1)
    assert stored is not None and stored.last_price == Decimal("1257.5")
    status = await store.status()
    assert status.state == "live" and status.source == "upstox_rest"


async def test_poll_skips_sources_when_nobody_is_watching(redis_client, db_sessionmaker) -> None:
    clock = FakeClock(OPEN)
    poller = FakePoller("upstox_rest", "live", [[]])
    streamer = make_streamer(redis_client, clock, [poller], sessionmaker=db_sessionmaker)
    assert await streamer.poll_once() == ""
    assert poller.seen == []


async def test_poll_falls_back_to_the_delayed_source(redis_client, db_sessionmaker) -> None:
    clock = FakeClock(OPEN)
    primary = FakePoller("upstox_rest", "live", [SourceUnavailable("no token")])
    backup = FakePoller(
        "yfinance", "delayed", [[quote(1, "1250", ts=OPEN, source="yfinance", mode="delayed")]]
    )
    streamer = make_streamer(redis_client, clock, [primary, backup], sessionmaker=db_sessionmaker)
    await TickStore(redis_client, clock).register_interest([1])

    assert await streamer.poll_once() == "yfinance"
    status = await TickStore(redis_client, clock).status()
    assert status.state == "delayed" and status.mode == "delayed"


async def test_all_sources_failing_marks_the_feed_stale(redis_client, db_sessionmaker) -> None:
    clock = FakeClock(OPEN)
    poller = FakePoller("upstox_rest", "live", [RuntimeError("boom")])
    streamer = make_streamer(redis_client, clock, [poller], sessionmaker=db_sessionmaker)
    await TickStore(redis_client, clock).register_interest([1])

    assert await streamer.poll_once() == ""
    status = await TickStore(redis_client, clock).status()
    assert status.state == "stale" and "boom" in status.detail


async def test_closed_market_parks_the_loop(redis_client, db_sessionmaker) -> None:
    clock = FakeClock(CLOSED)
    poller = FakePoller(
        "upstox_rest", "live", [[quote(1, "1257.5", ts=CLOSED, source="upstox_rest")]]
    )
    streamer = make_streamer(
        redis_client, clock, [poller], always_on=False, sessionmaker=db_sessionmaker
    )
    await TickStore(redis_client, clock).register_interest([1])

    assert await streamer.poll_once() == ""
    assert poller.seen == []
    status = await TickStore(redis_client, clock).status()
    assert status.state == "off" and status.market_open is False


async def test_flush_writes_completed_minutes(redis_client, db_sessionmaker, db_session) -> None:
    inst = await make_instrument(db_session, symbol="RELIANCE", isin="INE002A01018")
    clock = FakeClock(OPEN)
    poller = FakePoller(
        "upstox_rest", "live", [[quote(inst.id, "1257.5", ts=OPEN, source="upstox_rest")]]
    )
    streamer = make_streamer(redis_client, clock, [poller], sessionmaker=db_sessionmaker)
    await TickStore(redis_client, clock).register_interest([inst.id])
    await streamer.poll_once()

    assert await streamer.flush_once() == 0  # the minute is still in progress
    clock.advance(timedelta(minutes=2))
    assert await streamer.flush_once() == 1
    assert await streamer.flush_once() == 0


async def test_poll_loop_honours_the_iteration_bound(redis_client, db_sessionmaker) -> None:
    clock = FakeClock(OPEN)
    poller = FakePoller(
        "upstox_rest", "live", [[quote(1, "1257.5", ts=OPEN, source="upstox_rest")]]
    )
    streamer = make_streamer(redis_client, clock, [poller], sessionmaker=db_sessionmaker)
    await TickStore(redis_client, clock).register_interest([1])
    await streamer.poll_loop(iterations=3)
    assert len(poller.seen) == 3
