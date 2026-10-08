import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal

from redis.asyncio import Redis

from paperbull.market_data.live.ticks import Mode
from paperbull.platform.clock import Clock

LTP_KEY = "pb:ltp:{instrument_id}"
INTEREST_KEY = "pb:interest"
FEED_KEY = "pb:feed"
TICK_CHANNEL = "pb:ticks"

FeedState = Literal["live", "delayed", "stale", "off"]


@dataclass(frozen=True)
class Quote:
    instrument_id: int
    last_price: Decimal
    close_price: Decimal | None
    volume: int | None
    ts: datetime
    source: str
    mode: Mode

    @property
    def change_pct(self) -> Decimal | None:
        if self.close_price is None or self.close_price == 0:
            return None
        change = (self.last_price - self.close_price) / self.close_price * 100
        return change.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class FeedStatus:
    state: FeedState
    source: str
    mode: Mode | None
    since: datetime | None
    detail: str
    market_open: bool | None


def _text(value: Any) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


def _fields(raw: dict[Any, Any]) -> dict[str, str]:
    return {_text(key): _text(value) for key, value in raw.items()}


class TickStore:
    def __init__(
        self,
        redis: Redis,
        clock: Clock,
        *,
        quote_ttl_seconds: int = 900,
        interest_ttl_seconds: int = 300,
    ) -> None:
        self._redis = redis
        self._clock = clock
        self._quote_ttl = quote_ttl_seconds
        self._interest_ttl = interest_ttl_seconds

    @property
    def redis(self) -> Redis:
        """The underlying client, for callers that need Redis directly rather

        than through this store's own methods -- the tick hook
        (`watched_instruments`) and the watch-set refresh loop
        (`refresh_watch_set`) both need the same connection this store
        already holds. Exposed narrowly as a read-only property rather than
        left to `store._redis`, which is private-attribute access a
        reviewer should reject.
        """
        return self._redis

    def subscribe_channel(self) -> str:
        return TICK_CHANNEL

    @staticmethod
    def encode(quote: Quote) -> str:
        return json.dumps(
            {
                "instrument_id": quote.instrument_id,
                "price": str(quote.last_price),
                "close": None if quote.close_price is None else str(quote.close_price),
                "volume": quote.volume,
                "ts": quote.ts.isoformat(),
                "source": quote.source,
                "mode": quote.mode,
            }
        )

    @staticmethod
    def decode(raw: str) -> Quote:
        body = json.loads(raw)
        return Quote(
            instrument_id=int(body["instrument_id"]),
            last_price=Decimal(body["price"]),
            close_price=None if body["close"] is None else Decimal(body["close"]),
            volume=None if body["volume"] is None else int(body["volume"]),
            ts=datetime.fromisoformat(body["ts"]),
            source=body["source"],
            # Anything but an explicit "live" is reported as delayed: a corrupt
            # or forged payload must never reach a browser labelled live.
            mode="live" if body.get("mode") == "live" else "delayed",
        )

    async def publish(self, quotes: Sequence[Quote]) -> None:
        if not quotes:
            return
        async with self._redis.pipeline(transaction=False) as pipe:
            for quote in quotes:
                key = LTP_KEY.format(instrument_id=quote.instrument_id)
                pipe.hset(
                    key,
                    mapping={
                        "price": str(quote.last_price),
                        "close": "" if quote.close_price is None else str(quote.close_price),
                        "volume": "" if quote.volume is None else str(quote.volume),
                        "ts": quote.ts.isoformat(),
                        "source": quote.source,
                        "mode": quote.mode,
                    },
                )
                pipe.expire(key, self._quote_ttl)
                pipe.publish(TICK_CHANNEL, self.encode(quote))
            await pipe.execute()

    def _quote(self, instrument_id: int, fields: dict[str, str]) -> Quote | None:
        if not fields.get("price"):
            return None
        return Quote(
            instrument_id=instrument_id,
            last_price=Decimal(fields["price"]),
            close_price=Decimal(fields["close"]) if fields.get("close") else None,
            volume=int(fields["volume"]) if fields.get("volume") else None,
            ts=datetime.fromisoformat(fields["ts"]),
            source=fields.get("source", ""),
            mode="live" if fields.get("mode") == "live" else "delayed",
        )

    async def get(self, instrument_id: int) -> Quote | None:
        fields = _fields(await self._redis.hgetall(LTP_KEY.format(instrument_id=instrument_id)))
        return self._quote(instrument_id, fields)

    async def get_many(self, ids: Sequence[int]) -> dict[int, Quote]:
        if not ids:
            return {}
        async with self._redis.pipeline(transaction=False) as pipe:
            for instrument_id in ids:
                pipe.hgetall(LTP_KEY.format(instrument_id=instrument_id))
            raw = await pipe.execute()
        found: dict[int, Quote] = {}
        for instrument_id, fields in zip(ids, raw, strict=True):
            quote = self._quote(instrument_id, _fields(fields))
            if quote is not None:
                found[instrument_id] = quote
        return found

    async def register_interest(self, ids: Sequence[int]) -> None:
        if not ids:
            return
        now = self._clock.now().timestamp()
        await self._redis.zadd(INTEREST_KEY, {str(i): now for i in ids})

    async def interested(self) -> set[int]:
        cutoff = self._clock.now().timestamp() - self._interest_ttl
        await self._redis.zremrangebyscore(INTEREST_KEY, "-inf", cutoff)
        members = await self._redis.zrange(INTEREST_KEY, 0, -1)
        return {int(_text(member)) for member in members}

    async def set_status(self, status: FeedStatus) -> None:
        await self._redis.hset(
            FEED_KEY,
            mapping={
                "state": status.state,
                "source": status.source,
                "mode": status.mode or "",
                "since": status.since.isoformat() if status.since else "",
                "detail": status.detail,
                "market_open": "" if status.market_open is None else str(int(status.market_open)),
            },
        )

    async def status(self) -> FeedStatus:
        fields = _fields(await self._redis.hgetall(FEED_KEY))
        if not fields:
            return FeedStatus(
                state="off",
                source="",
                mode=None,
                since=None,
                detail="feed not running",
                market_open=None,
            )
        mode = fields.get("mode") or ""
        market_open = fields.get("market_open", "")
        state: FeedState = "off"
        for candidate in ("live", "delayed", "stale", "off"):
            if fields.get("state") == candidate:
                state = candidate
        return FeedStatus(
            state=state,
            source=fields.get("source", ""),
            mode="live" if mode == "live" else ("delayed" if mode == "delayed" else None),
            since=datetime.fromisoformat(fields["since"]).astimezone(UTC)
            if fields.get("since")
            else None,
            detail=fields.get("detail", ""),
            market_open=None if market_open == "" else market_open == "1",
        )
