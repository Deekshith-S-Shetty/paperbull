import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import timedelta

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from paperbull.config import Settings
from paperbull.market_data.calendar.repository import load_calendar
from paperbull.market_data.candles.queries import write_minute_candles
from paperbull.market_data.live.aggregator import MinuteAggregator, minute_bucket
from paperbull.market_data.live.keymap import KeyMap, load_keymap
from paperbull.market_data.live.pollers import UpstoxPoller, YahooPoller
from paperbull.market_data.live.replay import ReplaySource
from paperbull.market_data.live.store import FeedStatus, Quote, TickStore
from paperbull.market_data.sources.protocols import LiveQuoteSource
from paperbull.market_data.sources.router import SourceRouter
from paperbull.market_data.upstox.client import UpstoxClient
from paperbull.market_data.upstox.feed import FeedConfig, UpstoxFeed
from paperbull.market_data.yf.adapter import YFinanceAdapter
from paperbull.platform.clock import IST, Clock, SystemClock

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class StreamerConfig:
    poll_interval: float = 3.0
    flush_interval: float = 60.0
    pre_open_grace: timedelta = timedelta(minutes=10)
    post_close_grace: timedelta = timedelta(minutes=10)
    backoff_seconds: tuple[float, ...] = (1.0, 2.0, 5.0, 15.0, 30.0)


@dataclass
class Streamer:
    store: TickStore
    sessionmaker: async_sessionmaker[AsyncSession]
    clock: Clock
    poll_router: SourceRouter[LiveQuoteSource]
    feed: UpstoxFeed | None = None
    config: StreamerConfig = field(default_factory=StreamerConfig)
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    always_on: bool = False
    _aggregator: MinuteAggregator = field(default_factory=MinuteAggregator)
    _feed_healthy: bool = False

    async def market_open(self) -> bool:
        if self.always_on:
            return True
        async with self.sessionmaker() as session:
            calendar = await load_calendar(session)
        now = self.clock.now()
        # The calendar is keyed by IST trading day; `session()` returns UTC boundaries.
        session_today = calendar.session(now.astimezone(IST).date())
        if session_today is None:
            return False
        return (
            session_today.opens_at - self.config.pre_open_grace
            <= now
            < session_today.closes_at + self.config.post_close_grace
        )

    async def _record(self, quotes: Sequence[Quote]) -> None:
        for quote in quotes:
            self._aggregator.add(quote)
        await self.store.publish(quotes)

    async def poll_once(self) -> str:
        if self._feed_healthy:
            return ""
        if not await self.market_open():
            await self.store.set_status(
                FeedStatus(
                    state="off",
                    source="",
                    mode=None,
                    since=self.clock.now(),
                    detail="market closed",
                    market_open=False,
                )
            )
            return ""
        ids = sorted(await self.store.interested())
        if not ids:
            await self.store.set_status(
                FeedStatus(
                    state="off",
                    source="",
                    mode=None,
                    since=self.clock.now(),
                    detail="no subscribers",
                    market_open=True,
                )
            )
            return ""
        try:
            name, quotes = await self.poll_router.run(lambda source: source.quotes(ids))
        except Exception as exc:  # every source failed
            log.warning("live poll failed: %s", exc)
            await self.store.set_status(
                FeedStatus(
                    state="stale",
                    source="",
                    mode=None,
                    since=self.clock.now(),
                    detail=str(exc)[:200],
                    market_open=True,
                )
            )
            return ""
        await self._record(quotes)
        mode = quotes[0].mode if quotes else "delayed"
        await self.store.set_status(
            FeedStatus(
                state="live" if mode == "live" else "delayed",
                source=name,
                mode=mode,
                since=self.clock.now(),
                detail=f"quotes={len(quotes)} watching={len(ids)}",
                market_open=True,
            )
        )
        return name

    async def poll_loop(self, *, iterations: int | None = None) -> None:
        done = 0
        while iterations is None or done < iterations:
            try:
                await self.poll_once()
            except Exception:
                # Degrade, don't die: a Redis/DB blip inside poll_once (market_open,
                # store.interested, store.set_status) must not take down the whole
                # process -- flush_loop and feed_loop keep running, and the next
                # tick tries again. `flush_loop` already makes this same choice.
                log.exception("live poll loop failed")
            done += 1
            await self.sleep(self.config.poll_interval)

    async def flush_once(self) -> int:
        rows = self._aggregator.drain(before=minute_bucket(self.clock.now()))
        if not rows:
            return 0
        async with self.sessionmaker() as session:
            return await write_minute_candles(session, rows, source="live")

    async def flush_loop(self, *, iterations: int | None = None) -> None:
        done = 0
        while iterations is None or done < iterations:
            try:
                await self.flush_once()
            except Exception:
                log.exception("minute-candle flush failed")
            done += 1
            await self.sleep(self.config.flush_interval)

    async def feed_loop(self, *, iterations: int | None = None) -> None:
        if self.feed is None:
            return
        attempt = 0
        done = 0
        while iterations is None or done < iterations:
            done += 1
            try:
                await self._consume_feed()
                attempt = 0
            except Exception as exc:
                # Clear this *before* the backoff sleep below, not after: while
                # it stays True, poll_once() keeps standing down, so the poller
                # covers nothing during a confirmed outage. The status is set
                # to "stale" either way, but the poller should still be
                # refreshing quotes through the backoff window, not just after
                # feed_loop's next iteration begins.
                self._feed_healthy = False
                log.warning("websocket feed dropped: %s", exc)
                await self.store.set_status(
                    FeedStatus(
                        state="stale",
                        source="upstox_ws",
                        mode=None,
                        since=self.clock.now(),
                        detail=f"reconnecting: {exc}"[:200],
                        market_open=None,
                    )
                )
                delay = self.config.backoff_seconds[
                    min(attempt, len(self.config.backoff_seconds) - 1)
                ]
                attempt += 1
                await self.sleep(delay)
            finally:
                # `_consume_feed` can also return normally -- a graceful
                # server-side close ends the underlying stream without
                # raising. Either way, once we are no longer inside it there
                # is no live feed delivering ticks, so the flag must not be
                # left `True`: that would keep `poll_once` standing down
                # forever with a status nobody is refreshing. (On the
                # exception path this repeats the clear above, which is a
                # no-op by then -- the point there is doing it before the
                # sleep, not skipping it here.)
                self._feed_healthy = False

    async def _consume_feed(self) -> None:
        assert self.feed is not None
        # `feed.stream()` calls `wanted_keys()` once, up front, to build its
        # *initial* subscription -- before the `async for` body below ever
        # runs. An empty cache here means an empty first subscription: no
        # ticks would ever arrive, the loop body would never execute, and
        # the cache would never be filled -- a deadlock the idle re-diff
        # cannot break either, since it re-reads this same empty cache. So
        # the cache must be seeded from the current interest set before the
        # stream is opened, not only from inside the loop.
        cached_ids = await self.store.interested()
        keymap_cache = await load_keymap(self.sessionmaker, sorted(cached_ids))

        def wanted_keys() -> set[str]:
            return set(keymap_cache.upstox_keys())

        async for message in self.feed.stream(wanted_keys):
            ids = await self.store.interested()
            if ids != cached_ids:
                keymap_cache = await load_keymap(self.sessionmaker, sorted(ids))
                cached_ids = ids
            by_key = keymap_cache.upstox_keys()
            if message.market_open is False:
                self._feed_healthy = False
                await self.store.set_status(
                    FeedStatus(
                        state="off",
                        source="upstox_ws",
                        mode="live",
                        since=self.clock.now(),
                        detail="exchange reports the segment closed",
                        market_open=False,
                    )
                )
                continue
            quotes = [
                Quote(
                    instrument_id=by_key[tick.upstox_key],
                    last_price=tick.last_price,
                    close_price=tick.close_price,
                    volume=tick.volume,
                    ts=tick.ts,
                    source=tick.source,
                    mode="live",
                )
                for tick in message.ticks
                if tick.upstox_key in by_key
            ]
            await self._record(quotes)
            self._feed_healthy = True
            await self.store.set_status(
                FeedStatus(
                    state="live",
                    source="upstox_ws",
                    mode="live",
                    since=self.clock.now(),
                    detail=f"subscribed={len(by_key)}",
                    market_open=True,
                )
            )

    async def run(self) -> None:
        async with asyncio.TaskGroup() as group:
            group.create_task(self.poll_loop())
            group.create_task(self.flush_loop())
            if self.feed is not None:
                group.create_task(self.feed_loop())


def build_streamer(
    settings: Settings,
    sessionmaker: async_sessionmaker[AsyncSession],
    redis: Redis,
    clock: Clock | None = None,
) -> Streamer | None:
    if settings.live_source == "off":
        return None
    clock = clock or SystemClock()
    store = TickStore(
        redis,
        clock,
        quote_ttl_seconds=settings.live_quote_ttl_seconds,
        interest_ttl_seconds=settings.live_interest_ttl_seconds,
    )

    async def keymap(ids: Sequence[int]) -> KeyMap:
        return await load_keymap(sessionmaker, ids)

    replay = ReplaySource(sessionmaker, clock)
    sources: list[LiveQuoteSource] = []
    feed: UpstoxFeed | None = None
    if settings.live_source == "auto":
        if settings.upstox_enabled:
            client = UpstoxClient(settings.upstox_access_token, base_url=settings.upstox_base_url)
            sources.append(UpstoxPoller(client, keymap, clock))
            feed = UpstoxFeed(FeedConfig(token=settings.upstox_access_token), clock=clock)
        sources.append(YahooPoller(YFinanceAdapter(clock=clock), keymap))
    sources.append(replay)

    return Streamer(
        store=store,
        sessionmaker=sessionmaker,
        clock=clock,
        poll_router=SourceRouter("live_quotes", sources, clock),
        feed=feed,
        config=StreamerConfig(poll_interval=settings.live_poll_interval_seconds),
        always_on=settings.live_source == "replay",
    )
