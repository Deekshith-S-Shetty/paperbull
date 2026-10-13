import asyncio
import logging
from collections import defaultdict
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from math import ceil

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from paperbull.config import Settings
from paperbull.market_data.candles.queries import write_minute_candles
from paperbull.market_data.live.aggregator import MinuteAggregator, minute_bucket
from paperbull.market_data.live.keymap import KeyMap, load_keymap
from paperbull.market_data.live.pollers import UpstoxPoller, YahooPoller
from paperbull.market_data.live.replay import ReplaySource
from paperbull.market_data.live.store import FeedStatus, Quote, TickStore
from paperbull.market_data.sessions import AssetClass, sessions_for
from paperbull.market_data.sources.protocols import IntradayCandle, LiveQuoteSource
from paperbull.market_data.sources.router import SourceRouter
from paperbull.market_data.throttle import Throttle, upstox_limits
from paperbull.market_data.upstox.client import UpstoxClient
from paperbull.market_data.upstox.feed import FeedConfig, UpstoxFeed
from paperbull.market_data.yf.adapter import YFinanceAdapter
from paperbull.platform.clock import IST, Clock, SystemClock
from paperbull.trading.exit_plans import refresh_watch_set, watched_instruments
from paperbull.trading.reconcile import reconcile_missed_triggers
from paperbull.trading.sweeps import fill_crossing_limits
from paperbull.trading.triggers import TRIGGER_CURSOR_KEY, evaluate_triggers_for

log = logging.getLogger(__name__)


class StreamerUnhealthy(RuntimeError):
    """A streamer loop has failed continuously and cannot recover on its own.

    Raised out of `run()` so the process exits non-zero and the supervisor
    restarts the container (spec §9.1). Catch-log-continue on its own turned a
    permanently broken Redis into an infinite log with a healthy-looking
    process that nothing would ever restart.
    """


@dataclass(frozen=True)
class StreamerConfig:
    poll_interval: float = 3.0
    flush_interval: float = 60.0
    max_keys_per_request: int = 500
    # The streamer's own tolerance for connecting early and lingering late --
    # not a business rule, so it lives here rather than in `MarketSessions`.
    # NSE runs a pre-open session from about 09:00 IST and closing-auction
    # prints land shortly after 15:30; without this buffer the poller would
    # start at exactly 09:15 and stop at exactly 15:30, missing both edges.
    pre_open_grace: timedelta = timedelta(minutes=10)
    post_close_grace: timedelta = timedelta(minutes=10)
    backoff_seconds: tuple[float, ...] = (1.0, 2.0, 5.0, 15.0, 30.0)
    # How long `feed_loop` waits before re-checking whether the market has
    # opened, while it is standing down. Costs nothing -- `market_open()` reads
    # the session calendar from Postgres, never the broker -- so this only
    # bounds how late the first connection of the day can be. A minute means the
    # socket is up within a minute of the pre-open grace window starting.
    closed_recheck_interval: float = 60.0
    # A websocket connection only counts as recovered once it has been
    # delivering this long. A server that accepts the handshake and closes it
    # again (rejected subscribe, flapping proxy, graceful server-side close)
    # must not reset the backoff every cycle -- that is a reconnect storm
    # against the broker. The frontend hook makes the same choice (STABLE_MS).
    feed_stable_after: timedelta = timedelta(seconds=60)
    # Consecutive-failure ceiling for `poll_loop` / `flush_loop`. 20 is ~1
    # minute at the 3 s poll interval and ~20 minutes at the 60 s flush
    # interval: far longer than any Redis/DB blip or deploy, short enough that
    # a permanently broken dependency restarts the process instead of logging
    # forever. One success resets the counter.
    max_consecutive_failures: int = 20
    # A tick older than this when it arrives is not a live observation, no
    # matter what the frame claims -- Upstox replays the last traded price
    # verbatim (genuine stale `ts` included) in its `initial_feed` snapshot on
    # every websocket reconnect. Reuses `Settings.stream_stale_after_seconds`
    # rather than inventing a second threshold: that setting already encodes
    # exactly this judgement at the feed-status level, so `build_streamer`
    # copies it in here the same way it copies `poll_interval`.
    stream_stale_after_seconds: float = 90.0
    # `feed_loop` gets its own, deliberately much larger ceiling. A websocket
    # outage is exactly what the Upstox-REST and Yahoo fallbacks cover: while
    # the stream is down `_feed_healthy` is False, so `poll_once` takes over and
    # the streamer keeps serving honest 🟡 delayed quotes. Exiting the process
    # after a handful of failed reconnects would throw those working quotes away
    # during routine broker maintenance -- so this loop must tolerate a far
    # longer outage than the loops whose failure means nothing is being produced
    # at all. 120 is ~1 hour at the 30 s backoff cap: long enough to ride out
    # maintenance, short enough that a permanently wedged connection (a revoked
    # token, say) is not retried silently for days.
    max_feed_failures: int = 120
    # How often the exit-plan watch set is rebuilt from Postgres, independent
    # of the one-off call `run()` makes at startup. `exit_plans.py`'s own
    # docstring names several ways the set can drift from Postgres without
    # the process ever restarting: a Redis eviction or flush, a crash
    # between the Postgres commit and the `sadd`, and a narrow TOCTOU in
    # `clear_plan` where a sibling holding's new plan can be wrongly
    # evicted. A wrongly-evicted instrument is silent -- that holding's
    # triggers simply never fire -- and a startup-only rebuild leaves that
    # true for a whole trading day. Five minutes bounds the harm window to
    # minutes instead, at the cost of one extra Postgres query per cycle.
    watch_refresh_interval: float = 300.0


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
    throttle: Throttle | None = None
    _aggregator: MinuteAggregator = field(default_factory=MinuteAggregator)
    _feed_healthy: bool = False

    async def market_open(self) -> bool:
        if self.always_on:
            return True
        async with self.sessionmaker() as session:
            sessions = await sessions_for(AssetClass.NSE_EQUITY, session)
        now = self.clock.now()
        # `session_bounds` is keyed by IST trading day and returns UTC bounds.
        bounds = sessions.session_bounds(now.astimezone(IST).date())
        if bounds is None:
            return False
        opens_at, closes_at = bounds
        return (
            opens_at - self.config.pre_open_grace <= now < closes_at + self.config.post_close_grace
        )

    def poll_interval_for(self, id_count: int) -> float:
        """How long to wait before the next poll cycle.

        A poll costs one Upstox request per batch of instrument keys, so a large
        interest set has to poll less often to stay inside the rate limits. The
        configured interval is the floor, never the ceiling.
        """
        if self.throttle is None:
            return self.config.poll_interval
        requests = max(1, ceil(id_count / self.config.max_keys_per_request))
        return max(self.config.poll_interval, self.throttle.sustainable_interval(requests))

    async def _record(self, quotes: Sequence[Quote]) -> None:
        for quote in quotes:
            self._aggregator.add(quote)
        await self.store.publish(quotes)
        # Triggers are evaluated on every tick (§4.3), but prices are the
        # primary product and must keep flowing no matter what happens to
        # this -- mirrors the "degrade, don't die" choice already made for
        # poll_loop/flush_loop (streamer.py:220's comment). This is a
        # second layer on top of evaluate_triggers_for's (and
        # fill_crossing_limits's) own try/except: it also catches a failure
        # in opening the session itself (or in anything else hooked here
        # later), so that failure cannot escape into `_consume_feed`'s
        # per-tick loop and force a full websocket reconnect over what is
        # really just a trigger-evaluation or limit-crossing hiccup.
        if self.sessionmaker is None:
            # `Streamer.sessionmaker` is required in production
            # (`build_streamer` always supplies one); this guard exists for
            # test configurations that construct a `Streamer` with none,
            # where there is nothing to evaluate triggers (or crossing
            # limits) against at all.
            return
        try:
            await evaluate_triggers_for(
                self.sessionmaker, self.clock, self.store.redis, quotes=quotes
            )
        except Exception:
            log.exception("tick-path trigger evaluation failed")

        # §4.2's other reason to care about this tick: a pending limit order
        # the session's open never resolved, still waiting for a price to
        # cross it (`fill_crossing_limits`, sweeps.py). `WATCH_KEY` covers
        # both reasons in one Redis set (exit_plans.py's module docstring),
        # so the *set* is shared -- but the reads of it are not. There are
        # two per tick batch, deliberately: `evaluate_triggers_for` above
        # does its own `watched_instruments` read inside itself
        # (triggers.py), after writing its cursor from the batch's own
        # latest timestamp -- which it has to do whether or not any quote in
        # the batch is watched, so it cannot be handed a pre-filtered batch.
        # This is the second read, and it gates only `fill_crossing_limits`
        # below, which has no watch-set check of its own and relies entirely
        # on this caller to narrow `quotes` before a session is ever opened
        # -- the same "no database work for an unwatched tick" promise
        # `evaluate_triggers_for` keeps internally, kept here instead of
        # inside the callee.
        #
        # Task 13's brief asked for one read serving both, and this is the
        # one place to say plainly that it is not what the code does:
        # carried, because collapsing them means reshaping
        # `evaluate_triggers_for` around a batch it must see unfiltered, and
        # the cost of not doing so is one extra `SMEMBERS` per poll interval
        # against local Redis.
        try:
            watched = await watched_instruments(self.store.redis)
        except Exception:
            log.exception("tick-path watch-set read for crossing limits failed")
            return
        relevant = [quote for quote in quotes if quote.instrument_id in watched]
        if not relevant:
            return
        try:
            await fill_crossing_limits(
                self.sessionmaker, self.clock, quotes=relevant, redis=self.store.redis
            )
        except Exception:
            log.exception("tick-path limit-crossing fill failed")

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

    def _note_failure(self, loop: str, failures: int, ceiling: int) -> int:
        """Count one consecutive failure; raise once `loop` is past saving."""
        failures += 1
        if failures >= ceiling:
            log.critical(
                "streamer loop failed %d times in a row, exiting for a restart",
                failures,
                extra={"loop": loop},
            )
            raise StreamerUnhealthy(f"{loop} failed {failures} times in a row")
        return failures

    async def poll_loop(self, *, iterations: int | None = None) -> None:
        done = 0
        failures = 0
        while iterations is None or done < iterations:
            interval = self.config.poll_interval
            try:
                await self.poll_once()
                if self.throttle is not None:
                    # Only paid for when a throttle is configured (the `auto`
                    # branch, where Upstox is in play): replay and test paths
                    # take the fixed `interval` above and cost no extra store
                    # round-trip. This call shares the same try/except as
                    # `poll_once` -- a Redis/DB blip here must degrade the
                    # same way a blip inside `poll_once` does, not crash the
                    # loop on the first occurrence and bypass the ceiling.
                    watching = len(await self.store.interested())
                    interval = self.poll_interval_for(watching)
            except Exception:
                # Degrade, don't die: a Redis/DB blip inside poll_once (market_open,
                # store.interested, store.set_status) must not take down the whole
                # process -- flush_loop and feed_loop keep running, and the next
                # tick tries again. `flush_loop` already makes this same choice.
                # But "don't die" is not "never die": a dependency that stays
                # broken is not something this process can recover from, so the
                # ceiling below turns it into a restart rather than an endless log.
                log.exception("live poll loop failed")
                failures = self._note_failure(
                    "poll_loop", failures, self.config.max_consecutive_failures
                )
            else:
                failures = 0
            done += 1
            await self.sleep(interval)

    async def flush_once(self) -> int:
        rows = self._aggregator.drain(before=minute_bucket(self.clock.now()))
        if not rows:
            return 0
        # The aggregator is fed by two producers -- `_consume_feed` (real
        # Upstox stream ticks) and `poll_once` (whatever the router picked:
        # upstox_rest, yfinance or replay) -- so the persisted `source` must be
        # the one that actually produced the bar. Writing a literal "live" here
        # stored replay's random walk and Yahoo's delayed 5-minute bars as if
        # they were real 1-minute prints.
        by_source: dict[str, list[tuple[int, IntradayCandle]]] = defaultdict(list)
        for instrument_id, candle, source in rows:
            by_source[source or "unknown"].append((instrument_id, candle))
        written = 0
        async with self.sessionmaker() as session:
            for source, group in sorted(by_source.items()):
                written += await write_minute_candles(session, group, source=source)
        return written

    async def flush_loop(self, *, iterations: int | None = None) -> None:
        done = 0
        failures = 0
        while iterations is None or done < iterations:
            try:
                await self.flush_once()
            except Exception:
                log.exception("minute-candle flush failed")
                failures = self._note_failure(
                    "flush_loop", failures, self.config.max_consecutive_failures
                )
            else:
                failures = 0
            done += 1
            await self.sleep(self.config.flush_interval)

    async def watch_refresh_once(self) -> int:
        """Rebuild the exit-plan watch set from Postgres. See `StreamerConfig.

        watch_refresh_interval` for why this runs on a loop rather than once.
        """
        if self.sessionmaker is None:
            return 0
        async with self.sessionmaker() as session:
            return await refresh_watch_set(session, self.store.redis)

    async def watch_refresh_loop(self, *, iterations: int | None = None) -> None:
        done = 0
        while iterations is None or done < iterations:
            try:
                await self.watch_refresh_once()
            except Exception:
                # Degrade, don't die -- and unlike poll_loop/flush_loop,
                # never die at all: this is trigger-adjacent work (override
                # #5, "do not let trigger work kill the price stream"), and
                # a watch set stuck at its last good state is stale, not
                # wrong -- the tick path still evaluates every instrument it
                # already knew about, it just will not learn of a *new*
                # plan until this recovers. That is strictly better than
                # raising `StreamerUnhealthy` and taking down a process
                # that may still be publishing prices perfectly well, which
                # is what reusing `_note_failure`'s ceiling here used to do.
                log.exception("exit-plan watch-set refresh failed")
            done += 1
            await self.sleep(self.config.watch_refresh_interval)

    async def feed_loop(self, *, iterations: int | None = None) -> None:
        if self.feed is None:
            return
        attempt = 0
        failures = 0
        done = 0
        while iterations is None or done < iterations:
            done += 1
            # Don't hold a broker socket open outside market hours. The feed was
            # previously connected around the clock, which meant ~17 3/4 hours a
            # day of a re-subscribing connection for a six-hour market -- the
            # kind of thing a broker may eventually curtail -- and it made the
            # status flap between live and closed all night as the stream
            # delivered nothing and then reconnected.
            #
            # Nothing is written to the status here on purpose: standing down
            # leaves `_feed_healthy` False, which is precisely the condition
            # `poll_once` requires before it writes the honest "market closed"
            # status itself. Two writers for one fact is how they come to
            # disagree.
            #
            # The backoff state is deliberately untouched: a closed market is
            # not a failed connection, so it must neither advance `attempt` nor
            # count toward `max_feed_failures`, and the recheck interval is
            # fixed rather than exponential -- waiting for the opening bell is
            # not a thing to back off from.
            if not await self.market_open():
                self._feed_healthy = False
                await self.sleep(self.config.closed_recheck_interval)
                continue

            started = self.clock.now()
            try:
                await self._consume_feed()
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

            # Both exits from `_consume_feed` -- raised and returned -- mean the
            # stream is gone and we are about to reconnect, so both are judged
            # the same way here: by how long the connection actually *delivered*,
            # never by how it ended. A server that accepts the handshake and
            # closes it again gracefully is exactly as broken as one that
            # errors, so a short cycle is a failed connection either way.
            #
            # Both the backoff and the failure ceiling hang off that single
            # test, and they must: the sleep used to live only in the `except`
            # branch (an unthrottled reconnect storm on a graceful close) while
            # `failures` was reset on every normal return -- so a permanently
            # flapping socket backed off correctly and yet never reached
            # `max_feed_failures`, and the process never exited.
            if self.clock.now() - started >= self.config.feed_stable_after:
                attempt = 0
                failures = 0
                delay = self.config.backoff_seconds[0]
            else:
                delay = self.config.backoff_seconds[
                    min(attempt, len(self.config.backoff_seconds) - 1)
                ]
                attempt += 1
                failures = self._note_failure("feed_loop", failures, self.config.max_feed_failures)
            await self.sleep(delay)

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

        # Upstox reports segment status in separate `market_info` frames, not
        # on every tick frame -- so a tick frame that carries no status of its
        # own (`market_open=None`) says nothing either way, and the *last*
        # frame that did say something must keep governing until a fresher
        # one arrives. Checking only the current frame misses exactly the
        # tick frame that follows a closed-segment notice.
        segment_open: bool | None = None
        async for message in self.feed.stream(wanted_keys):
            ids = await self.store.interested()
            if ids != cached_ids:
                keymap_cache = await load_keymap(self.sessionmaker, sorted(ids))
                cached_ids = ids
            by_key = keymap_cache.upstox_keys()
            if message.market_open is not None:
                segment_open = message.market_open
            if segment_open is False:
                self._feed_healthy = False
                await self.store.set_status(
                    FeedStatus(
                        state="off",
                        source="upstox_ws",
                        # Nothing is delivering, so there is no mode to report
                        # -- `mode="live"` here produced the self-contradicting
                        # `{"state": "off", "mode": "live", "delayed": false}`,
                        # since `feed_out` derives `delayed` from `mode`.
                        mode=None,
                        since=self.clock.now(),
                        detail="exchange reports the segment closed",
                        market_open=False,
                    )
                )
                continue
            now = self.clock.now()
            quotes = [
                Quote(
                    instrument_id=by_key[tick.upstox_key],
                    last_price=tick.last_price,
                    close_price=tick.close_price,
                    volume=tick.volume,
                    ts=tick.ts,
                    source=tick.source,
                    # Demoted, never dropped: Upstox replays the last traded
                    # price verbatim (genuine stale ts included) on every
                    # reconnect, and `reference_quote` maps a live tick
                    # straight onto `Fill.data_quality` -- a stale reconnect
                    # replay must not be written into the ledger as live. An
                    # illiquid stock's last trade can legitimately be minutes
                    # old during an open market, so the tick is still
                    # published, just honestly labelled.
                    mode="live"
                    if (now - tick.ts).total_seconds() <= self.config.stream_stale_after_seconds
                    else "delayed",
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

    async def _reconcile_on_startup(self) -> None:
        """Replay any trigger that fired while this streamer was down, before

        the tick/poll loops start producing new ones (spec section 4.3's
        restart-replay requirement). Guarded on `sessionmaker` exactly like
        `watch_refresh_once`, and wrapped the same way `_record` wraps
        `evaluate_triggers_for`: a streamer that refuses to start because
        this failed delivers no prices at all, which is worse than a late
        trigger -- "degrade, don't die" (see this file's own comment at
        `poll_loop`, line ~260).

        Deliberately separate from `watch_refresh_loop`: that loop already
        performs its own "once at startup" rebuild on its first iteration
        (see the comment in `run()` below), so calling `refresh_watch_set`
        again here would duplicate it rather than complement it -- this
        method only owns the reconciliation half of startup.

        Reads `TRIGGER_CURSOR_KEY` for `since` rather than leaving it
        `None` on every restart: the tick path (`evaluate_triggers_for`)
        writes that key once per non-empty batch, so a normal restart can
        floor at the real evaluation gap instead of always re-walking the
        whole session from its open. The key is passed through raw,
        untrimmed -- `reconcile_missed_triggers` itself is what floors a
        stale cursor at today's session start, not this call site, since
        that is also exactly where the no-cursor-at-all case is already
        handled, and a stale cursor must get no more trust than a missing
        one.
        """
        if self.sessionmaker is None:
            return
        try:
            raw_cursor = await self.store.redis.get(TRIGGER_CURSOR_KEY)
            since = datetime.fromisoformat(raw_cursor.decode()) if raw_cursor is not None else None
            async with self.sessionmaker() as session:
                sessions = await sessions_for(AssetClass.NSE_EQUITY, session)
                fired = await reconcile_missed_triggers(
                    session, self.clock, sessions=sessions, redis=self.store.redis, since=since
                )
            if fired:
                log.info("startup reconciliation fired %d missed trigger(s)", fired)
        except Exception:
            log.exception("startup trigger reconciliation failed")

    async def run(self) -> None:
        await self._reconcile_on_startup()
        try:
            async with asyncio.TaskGroup() as group:
                group.create_task(self.poll_loop())
                group.create_task(self.flush_loop())
                # watch_refresh_loop's body runs once before its first sleep,
                # exactly like poll_loop/flush_loop -- so starting this task
                # is both the "once at startup" rebuild (a flushed Redis must
                # not leave every trigger silently dead from process start)
                # and the periodic one (see StreamerConfig.watch_refresh_interval).
                # One mechanism for both, rather than a standalone startup
                # call plus a separate loop that duplicates it ten lines later.
                group.create_task(self.watch_refresh_loop())
                if self.feed is not None:
                    group.create_task(self.feed_loop())
        except* StreamerUnhealthy as group_error:
            # TaskGroup wraps whatever a child raised. Unwrap it so the caller
            # (`__main__`) sees a plain StreamerUnhealthy and can exit non-zero
            # without having to reason about exception groups.
            raise StreamerUnhealthy(str(group_error.exceptions[0])) from group_error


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

    throttle = Throttle(upstox_limits(settings), clock)
    sources: list[LiveQuoteSource] = []
    feed: UpstoxFeed | None = None
    if settings.live_source == "auto":
        if settings.upstox_enabled:
            client = UpstoxClient(
                settings.upstox_access_token,
                base_url=settings.upstox_base_url,
                throttle=throttle,
                clock=clock,
            )
            sources.append(UpstoxPoller(client, keymap, clock))
            feed = UpstoxFeed(FeedConfig(token=settings.upstox_access_token), clock=clock)
        sources.append(YahooPoller(YFinanceAdapter(clock=clock), keymap))
    else:
        # `replay` synthesises a random walk from the last stored daily candle.
        # It belongs to offline development and the e2e suite only: under the
        # default `auto` it used to sit at the end of the production chain, so
        # three yfinance failures opened that breaker and the streamer published
        # invented prices during market hours. With everything down the honest
        # answer is a stale feed, so `auto` builds no replay source at all.
        sources.append(ReplaySource(sessionmaker, clock))

    return Streamer(
        store=store,
        sessionmaker=sessionmaker,
        clock=clock,
        poll_router=SourceRouter("live_quotes", sources, clock),
        feed=feed,
        config=StreamerConfig(
            poll_interval=settings.live_poll_interval_seconds,
            stream_stale_after_seconds=settings.stream_stale_after_seconds,
        ),
        always_on=settings.live_source == "replay",
        throttle=throttle if settings.live_source == "auto" else None,
    )
