import asyncio
import contextlib
import json
import logging
from datetime import timedelta
from decimal import ROUND_HALF_UP
from typing import Any, Protocol
from uuid import UUID

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from redis.asyncio import Redis

from paperbull.accounts.service import AccountsService
from paperbull.api.deps import SESSION_COOKIE
from paperbull.config import Settings
from paperbull.market_data.live.store import TickStore
from paperbull.market_data.live_routes import MAX_QUOTE_IDS, PRICE_QUANTUM, feed_out
from paperbull.platform.clock import Clock
from paperbull.trading.events import ORDER_CHANNEL

log = logging.getLogger(__name__)
router = APIRouter()

UNAUTHENTICATED = 4401
POLL_TIMEOUT_SECONDS = 1.0


class SupportsWs(Protocol):
    """The slice of `WebSocket` the relay needs, so it can be driven by a fake."""

    async def receive_text(self) -> str: ...

    async def send_text(self, data: str) -> None: ...


class SupportsPubSub(Protocol):
    """The slice of `redis.asyncio.client.PubSub` the relay needs."""

    # The signature mirrors redis-py's, `timeout` included (ASYNC109 would have
    # us take a deadline instead, but we do not own this call's shape).
    async def get_message(
        self,
        ignore_subscribe_messages: bool = False,
        timeout: float = 0.0,  # noqa: ASYNC109
    ) -> dict[str, Any] | None: ...


def _instrument_ids(raw: list[Any]) -> set[int] | None:
    """Coerce a client's id list, or None if any entry is not a positive whole id.

    These ids go straight into the Redis interest set the streamer subscribes
    from, so nothing questionable is allowed through: no negatives, no zero, no
    truncated floats, and no `1e400` (which decodes to `inf` and makes `int()`
    raise OverflowError -- an ArithmeticError, not a ValueError).
    """
    ids: set[int] = set()
    for item in raw:
        if isinstance(item, bool):
            return None
        try:
            value = int(item)
        except (TypeError, ValueError, ArithmeticError):
            return None
        if value <= 0 or (isinstance(item, float) and value != item):
            return None
        ids.add(value)
    return ids


class TickRelay:
    """Forwards the ticks one client asked for, and keeps its interest alive.

    The relay owns the loop so it can be exercised with a fake socket and a
    fake pub/sub; the endpoint below only wires it to the real ones.
    """

    def __init__(
        self,
        store: TickStore,
        pubsub: SupportsPubSub,
        clock: Clock,
        settings: Settings,
        *,
        interest_refresh_seconds: float = 30.0,
    ) -> None:
        self.store = store
        self.pubsub = pubsub
        self.clock = clock
        self.settings = settings
        self.interest_refresh = timedelta(seconds=interest_refresh_seconds)
        self.subscribed: set[int] = set()
        self._last_frame_key: tuple[Any, ...] | None = None

    def apply(self, frame: dict[str, Any]) -> None:
        action = str(frame.get("action", ""))
        raw = frame.get("instrument_ids")
        # Bound the frame before materialising it, so a huge array costs nothing.
        if not isinstance(raw, list) or len(raw) > MAX_QUOTE_IDS:
            return
        ids = _instrument_ids(raw)
        if ids is None:
            log.info("ignoring websocket frame with unusable instrument ids")
            return
        if action == "subscribe":
            if len(self.subscribed | ids) > MAX_QUOTE_IDS:
                # A bounded set: this is what the streamer subscribes to upstream.
                log.info("ignoring subscribe beyond %d instruments", MAX_QUOTE_IDS)
                return
            self.subscribed |= ids
        elif action == "unsubscribe":
            self.subscribed -= ids

    def tick_frame(self, raw: str) -> dict[str, Any] | None:
        quote = TickStore.decode(raw)
        if quote.instrument_id not in self.subscribed:
            return None
        return {
            "type": "tick",
            "instrument_id": quote.instrument_id,
            "price": str(quote.last_price.quantize(PRICE_QUANTUM, rounding=ROUND_HALF_UP)),
            "change_pct": None if quote.change_pct is None else str(quote.change_pct),
            "ts": quote.ts.isoformat(),
            "mode": quote.mode,
            "source": quote.source,
        }

    async def send_data_status(self, socket: SupportsWs) -> None:
        """Send the feed badge whenever the *user-visible* badge changed.

        The frame's `type` is `data_status`, which is the name spec §8 fixes
        for this event (the fifth of `tick`, `order_update`, `fill`,
        `trigger_fired`, `data_status`). It is deliberately not `feed`, which
        is what four milestones of live-price work actually sent: the wire
        name and the spec line had never been owned by one task at the same
        time, and the spec is the authority. `pb:feed` (the Redis hash),
        `GET /market/feed` and `QuotesOut.feed` keep their own names -- they
        are different identifiers that merely share a word, and renaming them
        would be a data and HTTP-contract change rather than this one.

        Dedup on state, never on the stored status: `pb:feed` has no TTL, so a
        crashed streamer leaves the hash frozen at "live" forever and every
        heartbeat would read an identical FeedStatus. Only the rendered frame
        carries the staleness `feed_out` derives from the clock, so only the
        frame can tell us the badge has to go red.

        But the dedup key must not be the *whole* frame: once stale, `detail`
        embeds a recomputed age ("no update for 130s", then "160s", ...), so
        the full frame differs on every 30-second heartbeat and never
        settles. Key on the fields a client actually renders differently
        instead -- state, source, mode, delayed and market_open -- so a
        continuing outage sends exactly one "stale" frame, not one per
        heartbeat forever.
        """
        body = feed_out(await self.store.status(), self.settings, self.clock)
        frame = {"type": "data_status", **body.model_dump(mode="json")}
        key = (
            frame["state"],
            frame["source"],
            frame["mode"],
            frame["delayed"],
            frame["market_open"],
        )
        if key == self._last_frame_key:
            return
        self._last_frame_key = key
        await socket.send_text(json.dumps(frame))

    async def _read_client(self, socket: SupportsWs) -> None:
        while True:
            try:
                frame = json.loads(await socket.receive_text())
            except json.JSONDecodeError:
                log.info("ignoring malformed websocket frame")
                continue
            if not isinstance(frame, dict):
                continue
            self.apply(frame)
            await self.store.register_interest(sorted(self.subscribed))

    async def _pump_ticks(self, socket: SupportsWs) -> None:
        while True:
            message = await self.pubsub.get_message(
                ignore_subscribe_messages=True, timeout=POLL_TIMEOUT_SECONDS
            )
            if message is None or message.get("type") != "message":
                continue
            payload = message["data"]
            frame = self.tick_frame(payload.decode() if isinstance(payload, bytes) else payload)
            if frame is not None:
                await socket.send_text(json.dumps(frame))

    async def _heartbeat(self, socket: SupportsWs) -> None:
        while True:
            await asyncio.sleep(self.interest_refresh.total_seconds())
            if self.subscribed:
                await self.store.register_interest(sorted(self.subscribed))
            await self.send_data_status(socket)

    async def run(self, socket: SupportsWs, order_relay: "OrderRelay | None" = None) -> None:
        """Relay until the client goes away, then leave no task behind."""
        await self.send_data_status(socket)
        tasks = [
            asyncio.create_task(self._read_client(socket)),
            asyncio.create_task(self._pump_ticks(socket)),
            asyncio.create_task(self._heartbeat(socket)),
        ]
        if order_relay is not None:
            tasks.append(asyncio.create_task(order_relay.pump(socket)))
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                exc = task.exception()
                if exc is not None and not isinstance(exc, WebSocketDisconnect):
                    log.info("live websocket relay ended: %r", exc)
        finally:
            for task in tasks:
                task.cancel()
            for task in tasks:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task


class OrderRelay:
    """Relays order, fill and trigger events to the socket's own authenticated user.

    This filter is deliberately not `TickRelay.subscribed`, and deliberately
    not expressed in terms of it. `subscribed` is a set of *instrument ids*,
    bounded by `MAX_QUOTE_IDS`, built from the client's own `subscribe`
    frames -- an anonymous fact true for everyone watching a symbol. An
    order, fill or trigger has no instrument subscription to match: it
    belongs to exactly one trader, named by `user_id` in the payload
    (`trading/events.py`), and a user watching no instrument must still
    receive their own fills. Conflating the two filters is exactly the leak
    this milestone singles out, so this class carries its own state
    (`self.user_id`) and touches `TickRelay.subscribed` nowhere.
    """

    def __init__(self, user_id: UUID, pubsub: SupportsPubSub) -> None:
        self.user_id = user_id
        self.pubsub = pubsub

    def frame_for(self, raw: str) -> dict[str, Any] | None:
        """The event as the client should see it, or None if it is someone else's.

        Both sides of the comparison are plain `str`: the payload's
        `user_id` comes back from `json.loads` as a freshly allocated string
        every time (never the same object twice, even for the same value),
        so an `is` comparison here would never match anyone, delivering
        nothing while looking like a filter. `==` compares the values, which
        is the only comparison that can ever be true.

        A malformed payload is dropped, not raised: `pump` below has no
        per-message try/except, so letting `JSONDecodeError` escape here
        would end this task, and because it sits in `TickRelay.run`'s task
        list alongside the tick pump and heartbeat, one bad frame on
        `ORDER_CHANNEL` would tear down the *whole* connection for every
        reason, not just this one. Today's only writer (`trading/events.py`)
        always emits well-formed JSON, but a Redis channel is not a type
        contract, so this guards against whatever lands on it regardless.
        """
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            log.warning("ignoring malformed order-channel payload")
            return None
        if not isinstance(payload, dict):
            return None
        if payload.get("user_id") != str(self.user_id):
            return None
        return payload

    async def pump(self, socket: SupportsWs) -> None:
        while True:
            message = await self.pubsub.get_message(
                ignore_subscribe_messages=True, timeout=POLL_TIMEOUT_SECONDS
            )
            if message is None or message.get("type") != "message":
                continue
            payload = message["data"]
            frame = self.frame_for(payload.decode() if isinstance(payload, bytes) else payload)
            if frame is not None:
                await socket.send_text(json.dumps(frame))


async def _authenticate(websocket: WebSocket, clock: Clock, settings: Settings) -> UUID | None:
    """Resolve the session cookie to its owning user id, or None if there is none.

    The relay needs the user id itself (not just a yes/no) so `OrderRelay`
    can filter the order channel on it below -- the same session lookup
    that used to just gate the connection now also names who it belongs to.
    """
    token = websocket.cookies.get(SESSION_COOKIE)
    if not token:
        return None
    async with websocket.app.state.sessionmaker() as session:
        accounts = AccountsService(session, clock, timedelta(days=settings.session_ttl_days))
        context = await accounts.resolve_session(token)
        return None if context is None else context.user.id


@router.websocket("/ws")
async def live_ticks(websocket: WebSocket) -> None:
    state = websocket.app.state
    settings: Settings = state.settings
    clock: Clock = state.clock
    redis: Redis = state.redis

    # Authenticate before accepting: an anonymous client never gets a socket.
    user_id = await _authenticate(websocket, clock, settings)
    if user_id is None:
        await websocket.close(code=UNAUTHENTICATED)
        return

    await websocket.accept()
    store = TickStore(
        redis,
        clock,
        quote_ttl_seconds=settings.live_quote_ttl_seconds,
        interest_ttl_seconds=settings.live_interest_ttl_seconds,
    )
    pubsub = redis.pubsub()
    order_pubsub = redis.pubsub()
    try:
        await pubsub.subscribe(store.subscribe_channel())
        await order_pubsub.subscribe(ORDER_CHANNEL)
        order_relay = OrderRelay(user_id, order_pubsub)
        await TickRelay(store, pubsub, clock, settings).run(websocket, order_relay)
    finally:
        await pubsub.aclose()
        await order_pubsub.aclose()
        with contextlib.suppress(Exception):
            await websocket.close()
