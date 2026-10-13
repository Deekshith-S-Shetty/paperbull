import logging
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.config import Settings
from paperbull.market_data.calendar.domain import TradingCalendar
from paperbull.market_data.candles.models import CandleMinute
from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.live import streamer as streamer_module
from paperbull.market_data.live.pollers import UpstoxPoller, YahooPoller
from paperbull.market_data.live.replay import ReplaySource
from paperbull.market_data.live.store import Quote, TickStore
from paperbull.market_data.live.streamer import (
    Streamer,
    StreamerConfig,
    StreamerUnhealthy,
    build_streamer,
)
from paperbull.market_data.live.ticks import Tick
from paperbull.market_data.sessions import NseSessions
from paperbull.market_data.sources.protocols import SourceUnavailable
from paperbull.market_data.sources.router import SourceRouter
from paperbull.market_data.throttle import RateLimit, Throttle
from paperbull.market_data.upstox.feed_decode import FeedMessage
from paperbull.platform.clock import FakeClock
from paperbull.trading.enums import OrderSide, OrderStatus, OrderType, Validity
from paperbull.trading.exit_plans import set_plan, watched_instruments
from paperbull.trading.models import ExitPlan, Fill, Order
from paperbull.trading.orders import place_order
from paperbull.trading.triggers import TRIGGER_CURSOR_KEY
from paperbull.trading.validation import OrderRequest
from tests.trading.test_ledger import make_portfolio
from tests.trading.test_schema import make_holding
from tests.trading.test_schema import make_instrument as make_trading_instrument

OPEN = datetime(2026, 9, 11, 5, 0, tzinfo=UTC)  # 10:30 IST, inside the session
CLOSED = datetime(2026, 9, 11, 13, 0, tzinfo=UTC)  # 18:30 IST
# The clock `set_plan` stamps its rows with and judges an exit date against.
# Shared, because no plan seeded in this file carries an exit date -- the
# tick path reads stop-loss and target only -- and several tests build their
# own `clock` only after the plan exists.
PLAN_CLOCK = FakeClock(OPEN)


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
    redis_client, clock, pollers, *, always_on=True, sessionmaker=None, feed=None, throttle=None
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
        throttle=throttle,
    )


async def test_poll_publishes_quotes_for_the_interest_set(redis_client, db_sessionmaker) -> None:
    clock = FakeClock(OPEN)
    poller = FakePoller(
        "upstox_rest",
        "delayed",
        [[quote(1, "1257.5", ts=OPEN, source="upstox_rest", mode="delayed")]],
    )
    streamer = make_streamer(redis_client, clock, [poller], sessionmaker=db_sessionmaker)
    store = TickStore(redis_client, clock)
    await store.register_interest([1])

    assert await streamer.poll_once() == "upstox_rest"
    assert poller.seen == [[1]]
    stored = await store.get(1)
    assert stored is not None and stored.last_price == Decimal("1257.5")
    status = await store.status()
    assert status.state == "delayed" and status.source == "upstox_rest"


async def test_poll_skips_sources_when_nobody_is_watching(redis_client, db_sessionmaker) -> None:
    clock = FakeClock(OPEN)
    poller = FakePoller("upstox_rest", "delayed", [[]])
    streamer = make_streamer(redis_client, clock, [poller], sessionmaker=db_sessionmaker)
    assert await streamer.poll_once() == ""
    assert poller.seen == []


async def test_poll_falls_back_to_the_delayed_source(redis_client, db_sessionmaker) -> None:
    clock = FakeClock(OPEN)
    primary = FakePoller("upstox_rest", "delayed", [SourceUnavailable("no token")])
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
    poller = FakePoller("upstox_rest", "delayed", [RuntimeError("boom")])
    streamer = make_streamer(redis_client, clock, [poller], sessionmaker=db_sessionmaker)
    await TickStore(redis_client, clock).register_interest([1])

    assert await streamer.poll_once() == ""
    status = await TickStore(redis_client, clock).status()
    assert status.state == "stale" and "boom" in status.detail


async def test_closed_market_parks_the_loop(redis_client, db_sessionmaker) -> None:
    clock = FakeClock(CLOSED)
    poller = FakePoller(
        "upstox_rest",
        "delayed",
        [[quote(1, "1257.5", ts=CLOSED, source="upstox_rest", mode="delayed")]],
    )
    streamer = make_streamer(
        redis_client, clock, [poller], always_on=False, sessionmaker=db_sessionmaker
    )
    await TickStore(redis_client, clock).register_interest([1])

    assert await streamer.poll_once() == ""
    assert poller.seen == []
    status = await TickStore(redis_client, clock).status()
    assert status.state == "off" and status.market_open is False


PRE_OPEN_GRACE_INSIDE = datetime(2026, 9, 11, 3, 40, tzinfo=UTC)  # 09:10 IST
PRE_OPEN_GRACE_OUTSIDE = datetime(2026, 9, 11, 3, 30, tzinfo=UTC)  # 09:00 IST
POST_CLOSE_GRACE_INSIDE = datetime(2026, 9, 11, 10, 5, tzinfo=UTC)  # 15:35 IST
POST_CLOSE_GRACE_OUTSIDE = datetime(2026, 9, 11, 10, 15, tzinfo=UTC)  # 15:45 IST
NON_TRADING_DAY_DAYTIME = datetime(2026, 9, 12, 5, 0, tzinfo=UTC)  # Saturday, 10:30 IST


async def test_market_open_true_inside_the_pre_open_grace(redis_client, db_sessionmaker) -> None:
    """The streamer's own tolerance for connecting early -- not a business rule
    `MarketSessions.is_open` should answer -- so this pins `market_open()`,
    not `sessions.py`. Regular session opens 09:15 IST (03:45 UTC); the
    default 10-minute grace makes 09:10 IST count as open so the pre-open
    session's first ticks are not missed.
    """
    streamer = make_streamer(
        redis_client,
        FakeClock(PRE_OPEN_GRACE_INSIDE),
        [],
        always_on=False,
        sessionmaker=db_sessionmaker,
    )
    assert await streamer.market_open() is True


async def test_market_open_false_outside_the_pre_open_grace(redis_client, db_sessionmaker) -> None:
    streamer = make_streamer(
        redis_client,
        FakeClock(PRE_OPEN_GRACE_OUTSIDE),
        [],
        always_on=False,
        sessionmaker=db_sessionmaker,
    )
    assert await streamer.market_open() is False


async def test_market_open_true_inside_the_post_close_grace(redis_client, db_sessionmaker) -> None:
    """Closing-auction prints land shortly after 15:30 IST; the default
    10-minute grace keeps the poller subscribed past the bell to catch them.
    """
    streamer = make_streamer(
        redis_client,
        FakeClock(POST_CLOSE_GRACE_INSIDE),
        [],
        always_on=False,
        sessionmaker=db_sessionmaker,
    )
    assert await streamer.market_open() is True


async def test_market_open_false_outside_the_post_close_grace(
    redis_client, db_sessionmaker
) -> None:
    streamer = make_streamer(
        redis_client,
        FakeClock(POST_CLOSE_GRACE_OUTSIDE),
        [],
        always_on=False,
        sessionmaker=db_sessionmaker,
    )
    assert await streamer.market_open() is False


async def test_market_open_false_on_a_non_trading_day_despite_daytime_hours(
    redis_client, db_sessionmaker
) -> None:
    """A weekend/holiday has no session at all, so no grace window applies
    regardless of the clock time -- `session_bounds` returns None and
    `market_open` must not crash trying to widen a bound that doesn't exist.
    """
    streamer = make_streamer(
        redis_client,
        FakeClock(NON_TRADING_DAY_DAYTIME),
        [],
        always_on=False,
        sessionmaker=db_sessionmaker,
    )
    assert await streamer.market_open() is False


async def test_flush_writes_completed_minutes(redis_client, db_sessionmaker, db_session) -> None:
    inst = await make_instrument(db_session, symbol="RELIANCE", isin="INE002A01018")
    clock = FakeClock(OPEN)
    poller = FakePoller(
        "upstox_rest",
        "delayed",
        [[quote(inst.id, "1257.5", ts=OPEN, source="upstox_rest", mode="delayed")]],
    )
    streamer = make_streamer(redis_client, clock, [poller], sessionmaker=db_sessionmaker)
    await TickStore(redis_client, clock).register_interest([inst.id])
    await streamer.poll_once()

    assert await streamer.flush_once() == 0  # the minute is still in progress
    clock.advance(timedelta(minutes=2))
    assert await streamer.flush_once() == 1
    assert await streamer.flush_once() == 0


async def test_flush_records_the_producer_that_made_the_bar(
    redis_client, db_sessionmaker, db_session
) -> None:
    """A replay tick must be stored as `source="replay"`, never as "live".

    `flush_once` used to hardcode source="live" for every bar, so replay's
    random walk and Yahoo's delayed 5-minute bars were persisted as if they
    were real 1-minute market prints. The `source` column is the only record
    of what actually produced a candle.
    """
    inst = await make_instrument(db_session, symbol="RELIANCE", isin="INE002A01018")
    clock = FakeClock(OPEN)
    poller = FakePoller(
        "replay", "delayed", [[quote(inst.id, "1257.5", ts=OPEN, source="replay", mode="delayed")]]
    )
    streamer = make_streamer(redis_client, clock, [poller], sessionmaker=db_sessionmaker)
    await TickStore(redis_client, clock).register_interest([inst.id])

    assert await streamer.poll_once() == "replay"
    clock.advance(timedelta(minutes=2))
    assert await streamer.flush_once() == 1

    async with db_sessionmaker() as session:
        stored = (await session.scalars(select(CandleMinute))).all()
    assert [row.source for row in stored] == ["replay"]


async def test_flush_splits_a_mixed_batch_by_producer(
    redis_client, db_sessionmaker, db_session
) -> None:
    """Two producers inside one flush window keep their own labels."""
    live = await make_instrument(db_session, symbol="RELIANCE", isin="INE002A01018")
    delayed = await make_instrument(db_session, symbol="INFY", isin="INE009A01021")
    clock = FakeClock(OPEN)
    streamer = make_streamer(redis_client, clock, [], sessionmaker=db_sessionmaker)

    await streamer._record(
        [
            quote(live.id, "1257.5", ts=OPEN, source="upstox_ws"),
            quote(delayed.id, "1499.0", ts=OPEN, source="yfinance", mode="delayed"),
        ]
    )
    clock.advance(timedelta(minutes=2))
    assert await streamer.flush_once() == 2

    async with db_sessionmaker() as session:
        stored = (await session.scalars(select(CandleMinute))).all()
    assert {row.instrument_id: row.source for row in stored} == {
        live.id: "upstox_ws",
        delayed.id: "yfinance",
    }


async def test_poll_loop_honours_the_iteration_bound(redis_client, db_sessionmaker) -> None:
    clock = FakeClock(OPEN)
    poller = FakePoller(
        "upstox_rest",
        "delayed",
        [[quote(1, "1257.5", ts=OPEN, source="upstox_rest", mode="delayed")]],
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
        "upstox_rest",
        "delayed",
        [[quote(1, "1257.5", ts=OPEN, source="upstox_rest", mode="delayed")]],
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


async def test_poll_loop_tolerates_a_failure_on_the_interval_path(
    redis_client, db_sessionmaker
) -> None:
    """`poll_loop`'s throttle-aware interval calculation calls `store.interested()`

    a second time, after `poll_once()` has already returned successfully, to size
    the next wait. That call must share `poll_once`'s try/except -- a Redis blip
    there must degrade the same way a blip inside `poll_once` does (this
    iteration counts as a failure, the loop keeps going) rather than escape as an
    unhandled exception and bypass the consecutive-failure ceiling entirely.
    """

    class FlakyIntervalStore(TickStore):
        calls = 0

        async def interested(self) -> set[int]:
            FlakyIntervalStore.calls += 1
            # The first call each iteration is poll_once()'s own lookup
            # (empty interest set, so it short-circuits cleanly); the second
            # is the interval calculation this fix added, which fails every
            # time -- so every iteration is a failure.
            if FlakyIntervalStore.calls % 2 == 1:
                return set()
            raise RuntimeError("redis blip computing the poll interval")

    clock = FakeClock(OPEN)
    throttle = Throttle([RateLimit(requests=120, per_seconds=60.0)], clock)
    streamer = Streamer(
        store=FlakyIntervalStore(redis_client, clock),
        sessionmaker=db_sessionmaker,
        clock=clock,
        poll_router=SourceRouter("quotes", [], clock),
        config=StreamerConfig(poll_interval=0.01, max_consecutive_failures=3),
        sleep=no_sleep,
        always_on=True,
        throttle=throttle,
    )

    # If the interval call escaped the try/except, this would raise a bare
    # RuntimeError on the very first iteration instead of StreamerUnhealthy
    # after the ceiling is reached.
    with pytest.raises(StreamerUnhealthy):
        await streamer.poll_loop(iterations=10)
    assert FlakyIntervalStore.calls == 6  # 3 failing iterations x 2 calls each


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
        "upstox_rest",
        "delayed",
        [[quote(inst.id, "1250", ts=OPEN, source="upstox_rest", mode="delayed")]],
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
        "upstox_rest",
        "delayed",
        [[quote(inst.id, "1250", ts=OPEN, source="upstox_rest", mode="delayed")]],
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


async def test_feed_market_closed_message_reports_mode_none_not_live(
    redis_client, db_sessionmaker, db_session
) -> None:
    """`feed_out` derives `delayed = status.mode != "live"`, so writing

    `mode="live"` into a closed-segment status produces the self-contradicting
    `{"state": "off", "mode": "live", "market_open": false, "delayed": false}`
    -- nothing is delivering, so the mode must be unknown, not live.
    """
    inst = await make_instrument(
        db_session, symbol="RELIANCE", isin="INE002A01018", upstox_key="NSE_EQ|INE002A01018"
    )
    clock = FakeClock(OPEN)
    fake_feed = FakeFeed([FeedMessage(kind="market_info", ticks=[], market_open=False)])
    streamer = make_streamer(redis_client, clock, [], sessionmaker=db_sessionmaker, feed=fake_feed)
    await TickStore(redis_client, clock).register_interest([inst.id])

    await streamer._consume_feed()

    status = await TickStore(redis_client, clock).status()
    assert status.state == "off"
    assert status.mode is None


async def test_feed_demotes_a_stale_replayed_tick_instead_of_publishing_it_live(
    redis_client, db_sessionmaker, db_session
) -> None:
    """Upstox replays the last traded price in its `initial_feed` snapshot on

    every websocket reconnect, with that trade's genuine (possibly stale) ts.
    Publishing it verbatim as `mode="live"` lies about freshness, and
    `reference_quote` maps a live tick straight onto `Fill.data_quality` --
    so a two-day-old reconnect replay can be written into the ledger as live.
    The tick must still be published (demoted, not dropped): an illiquid
    stock's last trade can legitimately be minutes old during an open market.
    """
    inst = await make_instrument(
        db_session, symbol="RELIANCE", isin="INE002A01018", upstox_key="NSE_EQ|INE002A01018"
    )
    clock = FakeClock(OPEN)
    stale_ts = OPEN - timedelta(seconds=200)  # older than the default 90s threshold
    message = FeedMessage(
        kind="initial", ticks=[tick("NSE_EQ|INE002A01018", "1257.5", ts=stale_ts)], market_open=True
    )
    fake_feed = FakeFeed([message])
    streamer = make_streamer(redis_client, clock, [], sessionmaker=db_sessionmaker, feed=fake_feed)
    await TickStore(redis_client, clock).register_interest([inst.id])

    await streamer._consume_feed()

    stored = await TickStore(redis_client, clock).get(inst.id)
    assert stored is not None
    # Demoted, not dropped: the price is real, just not live.
    assert stored.last_price == Decimal("1257.5")
    assert stored.mode == "delayed"


async def test_feed_publishes_a_fresh_tick_as_live(
    redis_client, db_sessionmaker, db_session
) -> None:
    """The companion to the demotion test above: a tick within the staleness

    window is still published live -- the age guard must not demote
    everything indiscriminately.
    """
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
    assert stored is not None and stored.mode == "live"


async def test_feed_keeps_suppressing_ticks_after_a_closed_segment_until_told_otherwise(
    redis_client, db_sessionmaker, db_session
) -> None:
    """Upstox reports segment status in separate `market_info` frames, not on

    every tick frame -- the guard that checks `message.market_open is False`
    on the *current* frame alone misses a tick frame that carries no market
    info of its own, which arrives right after the segment closes. The closed
    status must stay remembered until a frame says otherwise.
    """
    inst = await make_instrument(
        db_session, symbol="RELIANCE", isin="INE002A01018", upstox_key="NSE_EQ|INE002A01018"
    )
    clock = FakeClock(OPEN)
    fake_feed = FakeFeed(
        [
            FeedMessage(kind="market_info", ticks=[], market_open=False),
            # This frame says nothing about the segment (`market_open=None`),
            # so the earlier "closed" signal must still govern it.
            FeedMessage(
                kind="live",
                ticks=[tick("NSE_EQ|INE002A01018", "1257.5", ts=OPEN)],
                market_open=None,
            ),
        ]
    )
    streamer = make_streamer(redis_client, clock, [], sessionmaker=db_sessionmaker, feed=fake_feed)
    await TickStore(redis_client, clock).register_interest([inst.id])

    await streamer._consume_feed()

    stored = await TickStore(redis_client, clock).get(inst.id)
    assert stored is None  # the tick must be suppressed, not published
    status = await TickStore(redis_client, clock).status()
    assert status.state == "off"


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
        "upstox_rest",
        "delayed",
        [[quote(inst.id, "1257.5", ts=OPEN, source="upstox_rest", mode="delayed")]],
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


class EndlessFeed:
    """A stream that ends normally (a graceful server-side close) every cycle."""

    def __init__(self) -> None:
        self.opened = 0

    async def stream(self, keys: Callable[[], set[str]]) -> AsyncIterator[FeedMessage]:
        self.opened += 1
        keys()
        return
        yield  # pragma: no cover - makes this an async generator


async def test_normal_stream_end_still_backs_off(redis_client, db_sessionmaker) -> None:
    """Three immediate normal returns must produce escalating sleeps.

    The backoff sleep used to live only in feed_loop's `except` branch, and a
    normal return reset `attempt` to 0 -- so a server that closes the
    connection gracefully sent the streamer straight back into the next
    connection with no delay at all: an unthrottled reconnect storm against
    the broker API. The frontend hook already fixed this (its STABLE_MS rule);
    this is the backend half.
    """
    clock = FakeClock(OPEN)
    feed = EndlessFeed()
    streamer = make_streamer(redis_client, clock, [], sessionmaker=db_sessionmaker, feed=feed)
    slept: list[float] = []
    streamer.sleep = lambda seconds: _record_sleep(slept, seconds)

    await streamer.feed_loop(iterations=3)

    assert feed.opened == 3
    assert slept == [1.0, 2.0, 5.0]  # escalating, never zero


async def test_backoff_resets_only_after_a_stable_connection(redis_client, db_sessionmaker) -> None:
    """A connection that actually delivered for a while may reset the backoff."""

    class SlowFeed:
        async def stream(self, keys: Callable[[], set[str]]) -> AsyncIterator[FeedMessage]:
            keys()
            clock.advance(timedelta(minutes=5))  # a long, healthy session
            return
            yield  # pragma: no cover

    clock = FakeClock(OPEN)
    streamer = make_streamer(redis_client, clock, [], sessionmaker=db_sessionmaker, feed=SlowFeed())
    slept: list[float] = []
    streamer.sleep = lambda seconds: _record_sleep(slept, seconds)

    await streamer.feed_loop(iterations=3)

    assert slept == [1.0, 1.0, 1.0]  # stayed at the floor, never escalated


async def _record_sleep(into: list[float], seconds: float) -> None:
    into.append(seconds)


async def test_poll_loop_exits_after_too_many_consecutive_failures(
    redis_client, db_sessionmaker
) -> None:
    """A permanently broken dependency must end the process, not log forever.

    Catch-log-continue alone meant a dead Redis produced an infinite log and a
    live-looking container the supervisor never restarted (spec §9.1). One
    success resets the counter, so a blip still degrades rather than dying.
    """

    class BrokenStore(TickStore):
        async def interested(self) -> set[int]:
            raise RuntimeError("redis is down")

    clock = FakeClock(OPEN)
    streamer = Streamer(
        store=BrokenStore(redis_client, clock),
        sessionmaker=db_sessionmaker,
        clock=clock,
        poll_router=SourceRouter("quotes", [], clock),
        config=StreamerConfig(poll_interval=0.01, max_consecutive_failures=3),
        sleep=no_sleep,
        always_on=True,
    )

    with pytest.raises(StreamerUnhealthy):
        await streamer.poll_loop(iterations=10)


async def test_one_success_resets_the_failure_counter(redis_client, db_sessionmaker) -> None:
    clock = FakeClock(OPEN)

    class FlakyStore(TickStore):
        calls = 0

        async def interested(self) -> set[int]:
            FlakyStore.calls += 1
            if FlakyStore.calls % 2 == 0:
                return set()
            raise RuntimeError("redis blip")

    streamer = Streamer(
        store=FlakyStore(redis_client, clock),
        sessionmaker=db_sessionmaker,
        clock=clock,
        poll_router=SourceRouter("quotes", [], clock),
        config=StreamerConfig(poll_interval=0.01, max_consecutive_failures=3),
        sleep=no_sleep,
        always_on=True,
    )

    await streamer.poll_loop(iterations=10)  # alternating failures never reach the ceiling


async def test_flush_loop_exits_after_too_many_consecutive_failures(
    redis_client, db_sessionmaker
) -> None:
    clock = FakeClock(OPEN)
    streamer = make_streamer(redis_client, clock, [], sessionmaker=db_sessionmaker)
    streamer.config = StreamerConfig(flush_interval=0.01, max_consecutive_failures=3)

    async def broken_flush() -> int:
        raise RuntimeError("database is down")

    streamer.flush_once = broken_flush  # type: ignore[method-assign]

    with pytest.raises(StreamerUnhealthy):
        await streamer.flush_loop(iterations=10)


async def test_auto_builds_no_replay_source(db_sessionmaker, redis_client) -> None:
    """Under the documented default, invented prices must not be in the chain.

    `replay` used to be appended unconditionally, so three yfinance failures
    opened that breaker and the streamer published a random walk during market
    hours. With everything down the honest answer is a stale feed.
    """
    auto = build_streamer(
        Settings(live_source="auto", upstox_access_token=""),
        db_sessionmaker,
        redis_client,
        clock=FakeClock(OPEN),
    )
    assert auto is not None
    assert [s.name for s in auto.poll_router.sources] == ["yfinance"]
    assert not any(isinstance(s, ReplaySource) for s in auto.poll_router.sources)

    replay = build_streamer(
        Settings(live_source="replay", upstox_access_token=""),
        db_sessionmaker,
        redis_client,
        clock=FakeClock(OPEN),
    )
    assert replay is not None
    assert [s.name for s in replay.poll_router.sources] == ["replay"]


def test_rest_polling_is_never_labelled_live() -> None:
    """Spec §3.1/§3.3: 🟢 is the Upstox *stream*; REST polling is a fallback."""
    assert UpstoxPoller.mode == "delayed"
    assert YahooPoller.mode == "delayed"
    assert ReplaySource.mode == "delayed"


async def test_feed_loop_exits_when_the_socket_flaps_forever(redis_client, db_sessionmaker) -> None:
    """A socket that keeps accepting the handshake and closing must trip the ceiling.

    The backoff correctly refuses to treat a short cycle as recovery, but
    `failures` used to reset on any normal return -- so a permanently flapping
    connection escalated its sleeps and yet never reached `max_feed_failures`,
    and the process never exited for a restart. A short cycle is a failed
    connection whether it raised or returned.
    """
    clock = FakeClock(OPEN)
    feed = EndlessFeed()
    streamer = make_streamer(redis_client, clock, [], sessionmaker=db_sessionmaker, feed=feed)
    streamer.config = StreamerConfig(max_feed_failures=3)

    with pytest.raises(StreamerUnhealthy):
        await streamer.feed_loop(iterations=10)

    assert feed.opened == 3  # stopped at the ceiling, not at the iteration bound


async def test_a_stable_connection_resets_the_feed_failure_count(
    redis_client, db_sessionmaker
) -> None:
    """A connection that actually delivered clears the ceiling, so outages recover."""

    class StableThenGone:
        opened = 0

        async def stream(self, keys: Callable[[], set[str]]) -> AsyncIterator[FeedMessage]:
            StableThenGone.opened += 1
            keys()
            clock.advance(timedelta(minutes=5))  # delivered for a long, healthy session
            return
            yield  # pragma: no cover

    clock = FakeClock(OPEN)
    streamer = make_streamer(
        redis_client, clock, [], sessionmaker=db_sessionmaker, feed=StableThenGone()
    )
    streamer.config = StreamerConfig(max_feed_failures=3)

    await streamer.feed_loop(iterations=10)  # never trips the ceiling

    assert StableThenGone.opened == 10


async def test_poll_interval_scales_with_the_interest_set(redis_client, db_sessionmaker) -> None:
    clock = FakeClock(OPEN)
    throttle = Throttle(
        [RateLimit(requests=120, per_seconds=60.0), RateLimit(requests=800, per_seconds=1800.0)],
        clock,
    )
    # Built directly (not via `make_streamer`'s 0.01s test-speed floor): a
    # single request under this throttle needs 2.25s of spacing (the
    # half-hour window's 1800/800), so testing the floor branch honestly
    # needs a floor above that -- the real default, 3.0s, is what production
    # actually uses.
    streamer = Streamer(
        store=TickStore(redis_client, clock),
        sessionmaker=db_sessionmaker,
        clock=clock,
        poll_router=SourceRouter("quotes", [FakePoller("upstox_rest", "live", [[]])], clock),
        throttle=throttle,
    )
    # One request's worth of instruments stays on the configured floor.
    assert streamer.poll_interval_for(10) == pytest.approx(streamer.config.poll_interval)
    # 2,668 instruments is six batched requests per cycle, which the half-hour
    # window only sustains every 13.5s -- above the 3.0s default floor.
    assert streamer.poll_interval_for(2668) == pytest.approx(13.5)


async def test_without_a_throttle_the_interval_is_the_configured_one(
    redis_client, db_sessionmaker
) -> None:
    streamer = make_streamer(
        redis_client,
        FakeClock(OPEN),
        [FakePoller("upstox_rest", "live", [[]])],
        sessionmaker=db_sessionmaker,
    )
    assert streamer.poll_interval_for(5000) == pytest.approx(streamer.config.poll_interval)


async def test_feed_loop_does_not_open_a_socket_outside_market_hours(
    redis_client, db_sessionmaker
) -> None:
    """The socket used to be held open around the clock: ~17 3/4 hours a day of a
    re-subscribing broker connection for a six-hour market, and a status that
    flapped between live and closed all night. `feed_loop` now stands down, so
    `stream()` is never entered at all.
    """
    clock = FakeClock(CLOSED)
    fake_feed = FakeFeed(
        [
            FeedMessage(
                kind="live",
                ticks=[tick("NSE_EQ|INE002A01018", "1257.5", ts=CLOSED)],
                market_open=True,
            )
        ]
    )
    poller = FakePoller("upstox_rest", "delayed", [])
    streamer = make_streamer(
        redis_client,
        clock,
        [poller],
        always_on=False,
        sessionmaker=db_sessionmaker,
        feed=fake_feed,
    )
    await TickStore(redis_client, clock).register_interest([1])

    slept: list[float] = []

    async def record_sleep(seconds: float) -> None:
        slept.append(seconds)

    streamer.sleep = record_sleep

    await streamer.feed_loop(iterations=3)

    # `stream()` was never called, so the keys it would have subscribed with
    # were never even requested -- this is the assertion that no connection was
    # attempted, not merely that no tick was recorded.
    assert fake_feed.initial_keys == set()
    assert streamer._feed_healthy is False
    # Every iteration waited the fixed recheck interval. A closed market is not a
    # failed connection, so none of these may be a backoff value.
    assert slept == [streamer.config.closed_recheck_interval] * 3
    assert all(s not in streamer.config.backoff_seconds for s in slept)


async def test_feed_loop_connects_once_the_market_opens(redis_client, db_sessionmaker) -> None:
    """The cost of gating: one connection per trading day rather than one per
    process. The clock crosses into the pre-open grace window between
    iterations, and the socket comes up on the next recheck.
    """
    clock = FakeClock(CLOSED)

    # Counts `stream()` entries. `FakeFeed.initial_keys` cannot answer this --
    # it starts as an empty set, so "is not None" is true before any connection
    # and asserting on it would pin nothing.
    class CountingFeed(FakeFeed):
        def __init__(self) -> None:
            super().__init__([])
            self.streams = 0

        async def stream(self, keys: Callable[[], set[str]]) -> AsyncIterator[FeedMessage]:
            self.streams += 1
            async for message in super().stream(keys):
                yield message

    fake_feed = CountingFeed()
    streamer = make_streamer(
        redis_client,
        clock,
        [FakePoller("upstox_rest", "delayed", [])],
        always_on=False,
        sessionmaker=db_sessionmaker,
        feed=fake_feed,
    )

    async def open_the_market(_seconds: float) -> None:
        clock.set(OPEN)

    streamer.sleep = open_the_market

    await streamer.feed_loop(iterations=1)
    # The gate held on the closed clock, and the sleep that followed moved time
    # into the session.
    assert fake_feed.streams == 0

    await streamer.feed_loop(iterations=1)
    assert fake_feed.streams == 1


async def test_closed_market_does_not_consume_the_feed_s_failure_budget(
    redis_client, db_sessionmaker
) -> None:
    """Standing down must not count as a failed connection, or an overnight run
    would exhaust `max_feed_failures` and exit the process before the market
    ever opened.
    """
    clock = FakeClock(CLOSED)
    streamer = make_streamer(
        redis_client,
        clock,
        [FakePoller("upstox_rest", "delayed", [])],
        always_on=False,
        sessionmaker=db_sessionmaker,
        feed=FakeFeed([]),
    )
    streamer.config = replace(streamer.config, max_feed_failures=2)

    # Three times the ceiling, and it neither raises nor exits.
    await streamer.feed_loop(iterations=6)


# --- _record's trigger hook (Task 12) ---------------------------------------


async def test_a_tick_for_an_unwatched_instrument_costs_no_database_work(redis_client) -> None:
    # The hot path: almost every tick is for an instrument nobody has a plan
    # on. A sessionmaker that counts its own calls -- rather than one that
    # merely raises -- is what keeps this test honest: production code
    # swallows-and-logs a failure in `evaluate_triggers_for` (prices must
    # keep flowing regardless), so a bare raise here would get caught the
    # same way a real bug's raise would, and the test would pass either way.
    # Only a side effect recorded *before* any exception can tell a
    # regression (every tick opens a session) apart from correct behaviour.
    calls = 0

    def counting_sessionmaker():
        nonlocal calls
        calls += 1
        raise AssertionError("the tick path opened a database session for an unwatched tick")

    clock = FakeClock(OPEN)
    streamer = make_streamer(redis_client, clock, [], sessionmaker=counting_sessionmaker)

    await streamer._record([quote(1, "1250", ts=OPEN, source="upstox_ws")])

    assert calls == 0


async def test_a_tick_for_a_watched_instrument_evaluates_its_plan(
    redis_client, db_session, db_sessionmaker
) -> None:
    portfolio = await make_portfolio(db_session)
    inst = await make_trading_instrument(db_session)
    holding = await make_holding(db_session, portfolio.id, inst.id)  # qty=100
    await set_plan(
        db_session,
        PLAN_CLOCK,
        redis_client,
        holding=holding,
        stop_loss=Decimal("1200.00"),
        target=None,
        exit_date=None,
    )
    await db_session.commit()  # make it visible to db_sessionmaker's connection
    assert inst.id in await watched_instruments(redis_client)

    clock = FakeClock(OPEN)
    streamer = make_streamer(redis_client, clock, [], sessionmaker=db_sessionmaker)

    await streamer._record([quote(inst.id, "1199", ts=OPEN, source="upstox_ws")])

    order = await db_session.scalar(select(Order).where(Order.trigger_reason.is_not(None)))
    assert order is not None and order.status == OrderStatus.FILLED


async def test_a_failing_trigger_evaluation_does_not_stop_the_publish(
    redis_client, db_session
) -> None:
    # `store.publish` must have already happened, and `_record` must not
    # raise, even though the sessionmaker it hands to evaluate_triggers_for
    # is broken -- a Postgres blip on the trigger side must never take the
    # price stream down with it.
    portfolio = await make_portfolio(db_session)
    inst = await make_trading_instrument(db_session)
    holding = await make_holding(db_session, portfolio.id, inst.id)
    await set_plan(
        db_session,
        PLAN_CLOCK,
        redis_client,
        holding=holding,
        stop_loss=Decimal("1200.00"),
        target=None,
        exit_date=None,
    )
    await db_session.commit()

    def broken_sessionmaker():
        raise RuntimeError("database is down")

    clock = FakeClock(OPEN)
    streamer = make_streamer(redis_client, clock, [], sessionmaker=broken_sessionmaker)

    await streamer._record([quote(inst.id, "1199", ts=OPEN, source="upstox_ws")])  # must not raise

    stored = await TickStore(redis_client, clock).get(inst.id)
    assert stored is not None and stored.last_price == Decimal("1199")


async def test_a_tick_is_a_no_op_without_a_sessionmaker(redis_client) -> None:
    # `Streamer.sessionmaker` is required in production, but a test
    # configuration can construct one with none -- `_record` must no-op
    # cleanly rather than call `None()`.
    clock = FakeClock(OPEN)
    streamer = make_streamer(redis_client, clock, [], sessionmaker=None)

    await streamer._record([quote(1, "1250", ts=OPEN, source="upstox_ws")])  # must not raise


# --- _record's crossing-limit hook (Task 13) --------------------------------
#
# `_record` is the feature's entire production wiring: `place_order` adds a
# pending limit order's instrument to the watch set, and this hook is the only
# thing in production that reads the set for that purpose. Until fix round 1
# nothing tested it -- deleting the whole block (the watch-set read, the
# `relevant` filter, the call and its guard) left the suite green, so the
# feature could have shipped inert with every limit order silently never
# filling intraday.


async def test_a_tick_for_a_watched_instrument_fills_its_crossing_limit_order(
    redis_client, db_session, db_sessionmaker
) -> None:
    """End to end through the real hook, not a spy: a pending limit order the

    market comes to fills because a tick arrived, with no sweep called by
    hand anywhere.
    """
    portfolio = await make_portfolio(db_session)
    inst = await make_trading_instrument(db_session)
    clock = FakeClock(OPEN)
    store = TickStore(redis_client, clock)
    # A reference price so `place_order` can quote a mid-session order; 1250
    # is above the 1200 limit below, so the order stays pending.
    await store.publish([quote(inst.id, "1250", ts=OPEN, source="upstox_ws")])

    placed = await place_order(
        db_session,
        clock,
        store,
        portfolio=portfolio,
        request=OrderRequest(
            instrument_id=inst.id,
            side=OrderSide.BUY,
            type=OrderType.LIMIT,
            qty=Decimal("10"),
            limit_price=Decimal("1200.0000"),
            validity=Validity.DAY,
        ),
        sessions=NseSessions(TradingCalendar([])),
    )
    assert placed.order.status == OrderStatus.PENDING
    await db_session.commit()  # make it visible to db_sessionmaker's connection
    assert inst.id in await watched_instruments(redis_client)  # the premise

    streamer = make_streamer(redis_client, clock, [], sessionmaker=db_sessionmaker)
    await streamer._record([quote(inst.id, "1199.50", ts=OPEN, source="upstox_ws")])

    await db_session.refresh(placed.order)
    assert placed.order.status == OrderStatus.FILLED


async def test_the_tick_path_hands_the_crossing_limit_fill_only_watched_quotes(
    redis_client, db_session, db_sessionmaker, monkeypatch
) -> None:
    """The filter itself, which the end-to-end test above cannot measure.

    Inverted, it would pass an unwatched instrument's quotes down and drop
    the watched one's -- so this asserts both halves of what `relevant`
    selects, from a single batch carrying one of each.
    """
    portfolio = await make_portfolio(db_session)
    watched_inst = await make_trading_instrument(db_session)
    other = await make_instrument(db_session, symbol="OTHER", isin="INE000000099")
    clock = FakeClock(OPEN)
    holding = await make_holding(db_session, portfolio.id, watched_inst.id)
    await set_plan(
        db_session,
        PLAN_CLOCK,
        redis_client,
        holding=holding,
        stop_loss=None,
        target=Decimal("9999.00"),  # unreachable, so the trigger pass does nothing
        exit_date=None,
    )
    await db_session.commit()
    assert await watched_instruments(redis_client) == {watched_inst.id}

    seen: list[list[int]] = []

    async def _spy(sessionmaker, clock_, *, quotes, redis):
        seen.append([q.instrument_id for q in quotes])
        return 0

    monkeypatch.setattr(streamer_module, "fill_crossing_limits", _spy)
    streamer = make_streamer(redis_client, clock, [], sessionmaker=db_sessionmaker)

    await streamer._record(
        [
            quote(other.id, "500", ts=OPEN, source="upstox_ws"),
            quote(watched_inst.id, "1199", ts=OPEN, source="upstox_ws"),
        ]
    )
    assert seen == [[watched_inst.id]]

    # A batch with nothing watched in it must not reach the sweep at all --
    # the "no database work for an unwatched tick" promise the comment in
    # `_record` makes on `fill_crossing_limits`'s behalf.
    await streamer._record([quote(other.id, "500", ts=OPEN, source="upstox_ws")])
    assert seen == [[watched_inst.id]]


# --- _record's ordering: triggers before crossing limits --------------------


async def test_a_stop_sells_before_a_crossing_limit_buy_adds_to_the_position(
    redis_client, db_session, db_sessionmaker
) -> None:
    """`_record` evaluates triggers before it fills crossing limits, and that

    order is a guarantee rather than an accident of how the function reads.
    The session-open twin of it is pinned
    (`test_a_gapped_stop_sells_before_a_queued_buy_adds_to_the_position`,
    test_sweeps.py); this path was not, and swapping the two calls in
    `_record` left 299 tests green.

    One tick at 1,199 resolves both instructions on the same instrument: it
    is at or below the stop (1,200), and at or below the pending limit buy's
    price (1,200). The trader's protective instruction has to win -- a stop
    must sell the position it was set for before an order placed earlier,
    when that price was not yet reached, adds to it.

    Both halves are asserted because each fails on its own. The holding's
    final quantity is the outcome the trader sees: triggers first sells the
    10 held shares and then buys 5, leaving 5 held with no plan; limits
    first buys 5 into a position of 10 and then stops out all 15, leaving
    the trader flat -- a different outcome, reached by a rule nobody chose.
    The `Fill.id` comparison is the ordering itself, pinned the same way its
    session-open twin is: both fills share one `FakeClock` instant, so
    `filled_at` would be a tie, while `id` reflects the real INSERT order.
    """
    portfolio = await make_portfolio(db_session)
    inst = await make_trading_instrument(db_session)
    clock = FakeClock(OPEN)
    store = TickStore(redis_client, clock)
    holding = await make_holding(db_session, portfolio.id, inst.id)
    holding.qty = Decimal("10")  # a position small enough to read the arithmetic off
    await set_plan(
        db_session,
        PLAN_CLOCK,
        redis_client,
        holding=holding,
        stop_loss=Decimal("1200.00"),
        target=None,
        exit_date=None,
    )
    # 1250 is above the 1200 limit below, so `place_order` leaves the buy
    # pending rather than filling it on placement.
    await store.publish([quote(inst.id, "1250", ts=OPEN, source="upstox_ws")])
    placed = await place_order(
        db_session,
        clock,
        store,
        portfolio=portfolio,
        request=OrderRequest(
            instrument_id=inst.id,
            side=OrderSide.BUY,
            type=OrderType.LIMIT,
            qty=Decimal("5"),
            limit_price=Decimal("1200.0000"),
            validity=Validity.DAY,
        ),
        sessions=NseSessions(TradingCalendar([])),
    )
    assert placed.order.status == OrderStatus.PENDING  # the premise
    await db_session.commit()  # make both visible to db_sessionmaker's connection

    streamer = make_streamer(redis_client, clock, [], sessionmaker=db_sessionmaker)
    await streamer._record([quote(inst.id, "1199", ts=OPEN, source="upstox_ws")])

    trigger_order = await db_session.scalar(select(Order).where(Order.trigger_reason.is_not(None)))
    assert trigger_order is not None and trigger_order.status == OrderStatus.FILLED
    await db_session.refresh(placed.order)
    assert placed.order.status == OrderStatus.FILLED

    trigger_fill = await db_session.scalar(select(Fill).where(Fill.order_id == trigger_order.id))
    limit_fill = await db_session.scalar(select(Fill).where(Fill.order_id == placed.order.id))
    assert trigger_fill is not None and limit_fill is not None
    assert trigger_fill.id < limit_fill.id

    await db_session.refresh(holding)
    assert holding.qty == Decimal("5")  # the 10 held were stopped out, then 5 bought


# --- watch_refresh_loop (Task 12) -------------------------------------------


async def test_watch_refresh_loop_rebuilds_the_watch_set_from_postgres(
    redis_client, db_session, db_sessionmaker
) -> None:
    # Models every drift mode exit_plans.py's own docstring names (a Redis
    # flush, a crash between the Postgres commit and the `sadd`, the
    # clear_plan TOCTOU): a plan exists in Postgres, committed, with
    # nothing in Redis to say so -- exactly what a startup-only rebuild
    # leaves broken for the rest of the trading day.
    portfolio = await make_portfolio(db_session)
    inst = await make_trading_instrument(db_session)
    holding = await make_holding(db_session, portfolio.id, inst.id)
    db_session.add(
        ExitPlan(
            holding_id=holding.id,
            stop_loss=Decimal("1200.00"),
            target=None,
            exit_date=None,
            created_at=OPEN,
            updated_at=OPEN,
        )
    )
    await db_session.commit()
    assert await watched_instruments(redis_client) == set()

    clock = FakeClock(OPEN)
    streamer = make_streamer(redis_client, clock, [], sessionmaker=db_sessionmaker)

    await streamer.watch_refresh_loop(iterations=1)

    assert inst.id in await watched_instruments(redis_client)


async def test_watch_refresh_loop_runs_once_per_iteration(redis_client, db_sessionmaker) -> None:
    clock = FakeClock(OPEN)
    streamer = make_streamer(redis_client, clock, [], sessionmaker=db_sessionmaker)
    calls = 0
    real_once = streamer.watch_refresh_once

    async def counting_once() -> int:
        nonlocal calls
        calls += 1
        return await real_once()

    streamer.watch_refresh_once = counting_once  # type: ignore[method-assign]

    await streamer.watch_refresh_loop(iterations=3)

    assert calls == 3


async def test_watch_refresh_loop_is_a_no_op_without_a_sessionmaker(redis_client) -> None:
    clock = FakeClock(OPEN)
    streamer = make_streamer(redis_client, clock, [], sessionmaker=None)

    await streamer.watch_refresh_loop(iterations=1)  # must not raise


async def test_watch_refresh_loop_survives_a_postgres_blip(redis_client, db_sessionmaker) -> None:
    # Unlike poll_loop/flush_loop, this loop must never raise
    # StreamerUnhealthy at all -- it is trigger-adjacent work (override #5),
    # and prices are the primary product. A permanently broken watch-set
    # refresh leaves the watch set stale, not wrong, and must not take down
    # a process that may still be publishing prices perfectly well. Ten
    # iterations, all failing, well past `max_consecutive_failures` (3) --
    # if this loop still used `_note_failure`'s ceiling, it would have
    # raised by the third.
    clock = FakeClock(OPEN)
    streamer = make_streamer(redis_client, clock, [], sessionmaker=db_sessionmaker)
    streamer.config = replace(streamer.config, max_consecutive_failures=3)

    calls = 0

    async def broken_once() -> int:
        nonlocal calls
        calls += 1
        raise RuntimeError("database is down")

    streamer.watch_refresh_once = broken_once  # type: ignore[method-assign]

    await streamer.watch_refresh_loop(iterations=10)  # must not raise

    assert calls == 10  # every iteration ran; none were skipped by a raise


async def test_run_wires_watch_refresh_loop_into_the_task_group(
    redis_client, db_sessionmaker
) -> None:
    # Pins the wiring itself: deleting `group.create_task(self.watch_refresh_loop())`
    # from `run()` passes every other test in this file, because nothing
    # else calls `run()` at all -- `watch_refresh_loop` is otherwise only
    # ever exercised directly, with its own `iterations` bound. The other
    # three loops are stubbed to return immediately (rather than given an
    # `iterations` bound, which `run()` does not accept) so the real
    # `TaskGroup` completes normally instead of running forever -- `feed`
    # is left `None` (`make_streamer`'s default), so `feed_loop` is never
    # even scheduled and needs no stub.
    clock = FakeClock(OPEN)
    streamer = make_streamer(redis_client, clock, [], sessionmaker=db_sessionmaker)
    called = False

    async def fake_poll_loop(*, iterations: int | None = None) -> None:
        return None

    async def fake_flush_loop(*, iterations: int | None = None) -> None:
        return None

    async def fake_watch_refresh_loop(*, iterations: int | None = None) -> None:
        nonlocal called
        called = True

    streamer.poll_loop = fake_poll_loop  # type: ignore[method-assign]
    streamer.flush_loop = fake_flush_loop  # type: ignore[method-assign]
    streamer.watch_refresh_loop = fake_watch_refresh_loop  # type: ignore[method-assign]

    await streamer.run()

    assert called is True


# --- _reconcile_on_startup (Task 14) ----------------------------------------


async def test_reconcile_on_startup_fires_a_trigger_missed_while_down(
    redis_client, db_session, db_sessionmaker
) -> None:
    # The scenario this method exists for: a stop-loss candle printed while
    # the streamer was down, and restart must not leave it silently unfired.
    portfolio = await make_portfolio(db_session)
    inst = await make_trading_instrument(db_session)
    holding = await make_holding(db_session, portfolio.id, inst.id)
    await set_plan(
        db_session,
        PLAN_CLOCK,
        redis_client,
        holding=holding,
        stop_loss=Decimal("1200.00"),
        target=None,
        exit_date=None,
    )
    db_session.add(
        CandleMinute(
            instrument_id=inst.id,
            ts=OPEN,
            open=Decimal("1240.00"),
            high=Decimal("1245.00"),
            low=Decimal("1190.00"),
            close=Decimal("1190.00"),
            volume=100,
            source="upstox_ws",
        )
    )
    await db_session.commit()

    clock = FakeClock(OPEN + timedelta(minutes=5))
    streamer = make_streamer(redis_client, clock, [], sessionmaker=db_sessionmaker)

    await streamer._reconcile_on_startup()

    order = await db_session.scalar(select(Order).where(Order.trigger_reason.is_not(None)))
    assert order is not None and order.status == OrderStatus.FILLED


async def test_reconcile_on_startup_is_a_no_op_without_a_sessionmaker(redis_client) -> None:
    # `Streamer.sessionmaker` is required in production, but a test
    # configuration can construct one with none -- this must no-op cleanly
    # rather than call `None()`, exactly like `watch_refresh_once` above.
    clock = FakeClock(OPEN)
    streamer = make_streamer(redis_client, clock, [], sessionmaker=None)

    await streamer._reconcile_on_startup()  # must not raise


async def test_reconcile_on_startup_survives_a_failure_and_logs(redis_client, caplog) -> None:
    # Degrade, don't die: a streamer that refuses to start because startup
    # reconciliation failed delivers no prices at all, which is worse than a
    # late trigger -- so a blip here must be swallowed and logged, not raised.
    def broken_sessionmaker():
        raise RuntimeError("database is down")

    clock = FakeClock(OPEN)
    streamer = make_streamer(redis_client, clock, [], sessionmaker=broken_sessionmaker)

    with caplog.at_level(logging.ERROR):
        await streamer._reconcile_on_startup()  # must not raise

    assert any("startup trigger reconciliation failed" in r.message for r in caplog.records)


# --- fix round 1: reads TRIGGER_CURSOR_KEY instead of always since=None ----


async def test_reconcile_on_startup_reads_the_cursor_and_narrows_the_walk(
    redis_client, db_session, db_sessionmaker
) -> None:
    # Pairs with test_reconcile_on_startup_fires_a_trigger_missed_while_down
    # above, which uses this exact candle with *no* cursor in Redis and it
    # fires. The only difference here is a cursor landing just after the
    # candle, which must make the walk skip it -- if this method forgot to
    # read TRIGGER_CURSOR_KEY (or read the wrong key), it would fire just
    # like that other test does.
    portfolio = await make_portfolio(db_session)
    inst = await make_trading_instrument(db_session)
    holding = await make_holding(db_session, portfolio.id, inst.id)
    await set_plan(
        db_session,
        PLAN_CLOCK,
        redis_client,
        holding=holding,
        stop_loss=Decimal("1200.00"),
        target=None,
        exit_date=None,
    )
    db_session.add(
        CandleMinute(
            instrument_id=inst.id,
            ts=OPEN,
            open=Decimal("1240.00"),
            high=Decimal("1245.00"),
            low=Decimal("1190.00"),
            close=Decimal("1190.00"),
            volume=100,
            source="upstox_ws",
        )
    )
    await db_session.commit()
    await redis_client.set(TRIGGER_CURSOR_KEY, (OPEN + timedelta(minutes=1)).isoformat())

    clock = FakeClock(OPEN + timedelta(minutes=5))
    streamer = make_streamer(redis_client, clock, [], sessionmaker=db_sessionmaker)

    await streamer._reconcile_on_startup()

    assert await db_session.scalar(select(Order).where(Order.trigger_reason.is_not(None))) is None


async def test_reconcile_on_startup_clamps_a_stale_cursor_from_an_earlier_session(
    redis_client, db_session, db_sessionmaker
) -> None:
    # A cursor is only ever as fresh as the last tick evaluated -- a
    # streamer that crashed and stayed down across a session boundary
    # restarts with yesterday's cursor still sitting in Redis. That must
    # not widen today's walk back into a stale candle any more than a
    # missing cursor would. Clamping itself is reconcile.py's own job and
    # has its own direct unit tests; this pins that the streamer hands the
    # raw, unclamped cursor straight through rather than attempting (and
    # risking getting wrong) any pre-flooring of its own.
    portfolio = await make_portfolio(db_session)
    inst = await make_trading_instrument(db_session)
    holding = await make_holding(db_session, portfolio.id, inst.id)
    await set_plan(
        db_session,
        PLAN_CLOCK,
        redis_client,
        holding=holding,
        stop_loss=Decimal("1050.00"),
        target=None,
        exit_date=None,
    )
    stale_day = OPEN - timedelta(days=1)  # yesterday, Thursday
    db_session.add(
        CandleMinute(
            instrument_id=inst.id,
            ts=stale_day,
            open=Decimal("1100.00"),
            high=Decimal("1100.00"),
            low=Decimal("1000.00"),
            close=Decimal("1050.00"),
            volume=100,
            source="upstox_ws",
        )
    )
    await db_session.commit()
    await redis_client.set(TRIGGER_CURSOR_KEY, stale_day.isoformat())  # stale, from yesterday

    clock = FakeClock(OPEN + timedelta(minutes=5))
    streamer = make_streamer(redis_client, clock, [], sessionmaker=db_sessionmaker)

    await streamer._reconcile_on_startup()

    assert await db_session.scalar(select(Order).where(Order.trigger_reason.is_not(None))) is None
