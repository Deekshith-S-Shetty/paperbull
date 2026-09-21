from collections.abc import AsyncIterator, Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.live.store import Quote, TickStore
from paperbull.market_data.live.streamer import Streamer, StreamerConfig
from paperbull.market_data.live.ticks import Tick
from paperbull.market_data.sources.protocols import SourceUnavailable
from paperbull.market_data.sources.router import SourceRouter
from paperbull.market_data.upstox.feed_decode import FeedMessage
from paperbull.platform.clock import FakeClock

OPEN = datetime(2026, 9, 11, 5, 0, tzinfo=UTC)  # 10:30 IST, inside the session
CLOSED = datetime(2026, 9, 11, 13, 0, tzinfo=UTC)  # 18:30 IST


# No shared instrument factory exists yet in this test package (there is no
# tests/market_data/factories.py) -- this is the minimal local stand-in for
# the brief's `make_instrument` helper, scoped to this test module. It
# commits (rather than just flushes) because the streamer's `flush_once`
# reads through the separate `db_sessionmaker` connection, which only sees
# committed rows.
async def make_instrument(
    session: AsyncSession, *, symbol: str, isin: str, upstox_key: str | None = None
) -> Instrument:
    instrument = Instrument(
        isin=isin,
        symbol=symbol,
        name=symbol,
        series="EQ",
        symbol_as_of=date(2026, 9, 10),
        created_at=OPEN,
        updated_at=OPEN,
        upstox_key=upstox_key,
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


def tick(upstox_key: str, price: str, *, ts: datetime) -> Tick:
    return Tick(
        upstox_key=upstox_key,
        last_price=Decimal(price),
        close_price=Decimal("1274.0"),
        volume=None,
        ts=ts,
        source="upstox_ws",
    )


class FakeFeed:
    """Stands in for `UpstoxFeed`: same `stream(keys)` async-generator shape,

    no socket. Records the keys the caller asks for on its first `keys()`
    call (`initial_keys`) so tests can verify the subscription was seeded
    from the current interest set *before* any message arrives -- exactly
    what the real feed does (`subscribed = set(keys())` before its loop).
    """

    def __init__(self, messages: list[FeedMessage]) -> None:
        self._messages = messages
        self.initial_keys: set[str] = set()

    async def stream(self, keys: Callable[[], set[str]]) -> AsyncIterator[FeedMessage]:
        self.initial_keys = keys()
        for message in self._messages:
            yield message


async def no_sleep(_seconds: float) -> None:
    return None


def make_streamer(
    redis_client, clock, pollers, *, always_on=True, sessionmaker=None, feed=None
) -> Streamer:
    return Streamer(
        store=TickStore(redis_client, clock),
        sessionmaker=sessionmaker,
        clock=clock,
        poll_router=SourceRouter("quotes", pollers, clock),
        feed=feed,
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


async def test_poll_loop_survives_an_infrastructure_failure(redis_client, db_sessionmaker) -> None:
    """Degrade, don't die: an error inside poll_once (not from a source) must not

    stop the loop -- unlike a source failure (handled inside poll_once itself and
    reported as `stale`), this simulates Redis/DB breaking underneath poll_once,
    which used to propagate out of poll_loop and (via TaskGroup) kill the whole
    streamer. `flush_loop` already wraps `flush_once` the same way.
    """

    class BrokenStore(TickStore):
        async def interested(self) -> set[int]:
            raise RuntimeError("redis is down")

    clock = FakeClock(OPEN)
    poller = FakePoller(
        "upstox_rest", "live", [[quote(1, "1257.5", ts=OPEN, source="upstox_rest")]]
    )
    streamer = Streamer(
        store=BrokenStore(redis_client, clock),
        sessionmaker=db_sessionmaker,
        clock=clock,
        poll_router=SourceRouter("quotes", [poller], clock),
        config=StreamerConfig(poll_interval=0.01, flush_interval=0.01),
        sleep=no_sleep,
        always_on=True,
    )

    await streamer.poll_loop(iterations=3)  # must not raise


async def test_feed_seeds_its_initial_subscription_from_the_interest_set(
    redis_client, db_sessionmaker, db_session
) -> None:
    inst = await make_instrument(
        db_session, symbol="RELIANCE", isin="INE002A01018", upstox_key="NSE_EQ|INE002A01018"
    )
    clock = FakeClock(OPEN)
    fake_feed = FakeFeed([])
    streamer = make_streamer(redis_client, clock, [], sessionmaker=db_sessionmaker, feed=fake_feed)
    await TickStore(redis_client, clock).register_interest([inst.id])

    await streamer._consume_feed()

    assert fake_feed.initial_keys == {"NSE_EQ|INE002A01018"}


async def test_feed_ticks_are_published_and_mapped_to_instrument_ids(
    redis_client, db_sessionmaker, db_session
) -> None:
    inst = await make_instrument(
        db_session, symbol="RELIANCE", isin="INE002A01018", upstox_key="NSE_EQ|INE002A01018"
    )
    clock = FakeClock(OPEN)
    message = FeedMessage(
        kind="live", ticks=[tick("NSE_EQ|INE002A01018", "1257.5", ts=OPEN)], market_open=True
    )
    fake_feed = FakeFeed([message])
    streamer = make_streamer(redis_client, clock, [], sessionmaker=db_sessionmaker, feed=fake_feed)
    await TickStore(redis_client, clock).register_interest([inst.id])

    await streamer._consume_feed()

    stored = await TickStore(redis_client, clock).get(inst.id)
    assert stored is not None
    assert stored.last_price == Decimal("1257.5") and stored.source == "upstox_ws"
    assert streamer._feed_healthy is True


async def test_poll_stands_down_while_the_feed_is_healthy(
    redis_client, db_sessionmaker, db_session
) -> None:
    inst = await make_instrument(
        db_session, symbol="RELIANCE", isin="INE002A01018", upstox_key="NSE_EQ|INE002A01018"
    )
    clock = FakeClock(OPEN)
    message = FeedMessage(
        kind="live", ticks=[tick("NSE_EQ|INE002A01018", "1257.5", ts=OPEN)], market_open=True
    )
    fake_feed = FakeFeed([message])
    poller = FakePoller(
        "upstox_rest", "live", [[quote(inst.id, "1250", ts=OPEN, source="upstox_rest")]]
    )
    streamer = make_streamer(
        redis_client, clock, [poller], sessionmaker=db_sessionmaker, feed=fake_feed
    )
    await TickStore(redis_client, clock).register_interest([inst.id])

    await streamer._consume_feed()
    assert streamer._feed_healthy is True

    assert await streamer.poll_once() == ""
    assert poller.seen == []


async def test_feed_loop_clears_health_when_the_stream_ends(
    redis_client, db_sessionmaker, db_session
) -> None:
    inst = await make_instrument(
        db_session, symbol="RELIANCE", isin="INE002A01018", upstox_key="NSE_EQ|INE002A01018"
    )
    clock = FakeClock(OPEN)
    message = FeedMessage(
        kind="live", ticks=[tick("NSE_EQ|INE002A01018", "1257.5", ts=OPEN)], market_open=True
    )
    fake_feed = FakeFeed([message])
    poller = FakePoller(
        "upstox_rest", "live", [[quote(inst.id, "1250", ts=OPEN, source="upstox_rest")]]
    )
    streamer = make_streamer(
        redis_client, clock, [poller], sessionmaker=db_sessionmaker, feed=fake_feed
    )
    await TickStore(redis_client, clock).register_interest([inst.id])

    await streamer.feed_loop(iterations=1)  # the fake stream ends normally

    assert streamer._feed_healthy is False
    assert await streamer.poll_once() == "upstox_rest"
    assert poller.seen == [[inst.id]]


async def test_feed_market_closed_message_sets_status_off(
    redis_client, db_sessionmaker, db_session
) -> None:
    inst = await make_instrument(
        db_session, symbol="RELIANCE", isin="INE002A01018", upstox_key="NSE_EQ|INE002A01018"
    )
    clock = FakeClock(OPEN)
    fake_feed = FakeFeed([FeedMessage(kind="market_info", ticks=[], market_open=False)])
    streamer = make_streamer(redis_client, clock, [], sessionmaker=db_sessionmaker, feed=fake_feed)
    await TickStore(redis_client, clock).register_interest([inst.id])

    await streamer._consume_feed()

    status = await TickStore(redis_client, clock).status()
    assert status.state == "off" and status.market_open is False
    assert streamer._feed_healthy is False


async def test_feed_market_closed_message_does_not_kill_the_connection(
    redis_client, db_sessionmaker, db_session
) -> None:
    inst = await make_instrument(
        db_session, symbol="RELIANCE", isin="INE002A01018", upstox_key="NSE_EQ|INE002A01018"
    )
    clock = FakeClock(OPEN)
    fake_feed = FakeFeed(
        [
            FeedMessage(kind="market_info", ticks=[], market_open=False),
            FeedMessage(
                kind="live",
                ticks=[tick("NSE_EQ|INE002A01018", "1257.5", ts=OPEN)],
                market_open=True,
            ),
        ]
    )
    streamer = make_streamer(redis_client, clock, [], sessionmaker=db_sessionmaker, feed=fake_feed)
    await TickStore(redis_client, clock).register_interest([inst.id])

    await streamer._consume_feed()  # must process both messages, not stop at the first

    stored = await TickStore(redis_client, clock).get(inst.id)
    assert stored is not None and stored.last_price == Decimal("1257.5")
    status = await TickStore(redis_client, clock).status()
    assert status.state == "live"


class FailingFeed:
    """A feed that delivers one live message -- going `_feed_healthy = True`,

    the same as a real connection would -- and then dies. For exercising
    feed_loop's exception/backoff path *after* a healthy period, which is the
    scenario the ordering fix is actually about: a feed that never went
    healthy in the first place can't regress on when the flag is cleared.
    """

    def __init__(self, message: FeedMessage) -> None:
        self._message = message

    async def stream(self, keys: Callable[[], set[str]]) -> AsyncIterator[FeedMessage]:
        keys()
        yield self._message
        raise RuntimeError("boom")


async def test_feed_health_clears_before_the_backoff_sleep(
    redis_client, db_sessionmaker, db_session
) -> None:
    """The flag must drop the instant the feed dies, not after the backoff sleep --

    otherwise poll_once() keeps standing down for the whole backoff window (up to
    30s on later attempts) while the websocket is confirmed down, and nothing
    refreshes quotes even though the status correctly reads "stale".
    """
    inst = await make_instrument(
        db_session, symbol="RELIANCE", isin="INE002A01018", upstox_key="NSE_EQ|INE002A01018"
    )
    clock = FakeClock(OPEN)
    poller = FakePoller(
        "upstox_rest", "live", [[quote(inst.id, "1257.5", ts=OPEN, source="upstox_rest")]]
    )
    failing_feed = FailingFeed(
        FeedMessage(
            kind="live", ticks=[tick("NSE_EQ|INE002A01018", "1257.5", ts=OPEN)], market_open=True
        )
    )
    streamer = make_streamer(
        redis_client, clock, [poller], sessionmaker=db_sessionmaker, feed=failing_feed
    )
    await TickStore(redis_client, clock).register_interest([inst.id])

    checked_during_backoff = False

    async def sleep_during_backoff(_seconds: float) -> None:
        # This is the backoff sleep itself -- i.e. we are still *inside* the
        # feed_loop iteration that caught the exception, before it moves on.
        # If the flag were cleared only after this sleep (or only in a
        # finally that runs after it), it would still read True here.
        nonlocal checked_during_backoff
        assert streamer._feed_healthy is False
        assert await streamer.poll_once() == "upstox_rest"
        checked_during_backoff = True

    streamer.sleep = sleep_during_backoff

    await streamer.feed_loop(iterations=1)

    assert checked_during_backoff is True
