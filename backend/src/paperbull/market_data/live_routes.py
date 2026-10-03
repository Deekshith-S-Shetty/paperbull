from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Annotated

from fastapi import APIRouter, Query
from pydantic import BaseModel

from paperbull.api.deps import AppSettings, Authed, ClockDep, DbSession, TickStoreDep
from paperbull.config import Settings
from paperbull.market_data.errors import InstrumentNotFound, InvalidRequest
from paperbull.market_data.instruments.service import InstrumentsService
from paperbull.market_data.last_known import last_known_quotes
from paperbull.market_data.live.store import FeedStatus, Quote
from paperbull.market_data.series import keys
from paperbull.market_data.series.repository import load_series
from paperbull.platform.clock import IST, Clock

router = APIRouter(tags=["live"])
MAX_QUOTE_IDS = 100
# Prices on the wire carry the same four decimals as the candle endpoints, so a
# client never has to guess whether "1257.5" and "1257.5000" are the same price.
# The tick frames on the WebSocket quantize with this too.
PRICE_QUANTUM = Decimal("0.0001")

MOOD_LABELS: dict[str, str] = {
    keys.NIFTY_50: "Nifty 50",
    keys.NIFTY_BANK: "Nifty Bank",
    keys.INDIA_VIX: "India VIX",
    keys.PCR_NIFTY: "Nifty put-call ratio",
    keys.FII_NET: "FII net (₹ cr)",
    keys.DII_NET: "DII net (₹ cr)",
    keys.SP500: "S&P 500",
    keys.USDINR: "USD/INR",
    keys.BRENT: "Brent crude",
}


class QuoteOut(BaseModel):
    instrument_id: int
    price: Decimal
    close: Decimal | None
    change_pct: Decimal | None
    volume: int | None
    ts: datetime
    source: str
    mode: str


class FeedOut(BaseModel):
    state: str
    source: str
    mode: str | None
    since: datetime | None
    detail: str
    market_open: bool | None
    delayed: bool
    upstox_token_expires_on: date | None
    upstox_token_days_left: int | None


class QuotesOut(BaseModel):
    quotes: list[QuoteOut]
    feed: FeedOut


class MoodPointOut(BaseModel):
    key: str
    label: str
    value: Decimal
    change_pct: Decimal | None
    trade_date: date


class MarketMoodOut(BaseModel):
    as_of: date | None
    points: list[MoodPointOut]


def _quote_out(quote: Quote) -> QuoteOut:
    return QuoteOut(
        instrument_id=quote.instrument_id,
        price=quote.last_price.quantize(PRICE_QUANTUM, rounding=ROUND_HALF_UP),
        close=None
        if quote.close_price is None
        else quote.close_price.quantize(PRICE_QUANTUM, rounding=ROUND_HALF_UP),
        change_pct=quote.change_pct,
        volume=quote.volume,
        ts=quote.ts,
        source=quote.source,
        mode=quote.mode,
    )


def feed_out(status: FeedStatus, settings: Settings, clock: Clock) -> FeedOut:
    expires = settings.upstox_token_expires_on
    days_left = (expires - clock.now().astimezone(IST).date()).days if expires else None
    state = status.state
    if state in ("live", "delayed") and status.since is not None:
        age = (clock.now() - status.since).total_seconds()
        if age > settings.stream_stale_after_seconds:
            # The streamer stopped writing: never show a frozen price as live.
            return FeedOut(
                state="stale",
                source=status.source,
                mode=status.mode,
                since=status.since,
                detail=f"no update for {int(age)}s",
                market_open=status.market_open,
                delayed=True,
                upstox_token_expires_on=expires,
                upstox_token_days_left=days_left,
            )
    return FeedOut(
        state=state,
        source=status.source,
        mode=status.mode,
        since=status.since,
        detail=status.detail,
        market_open=status.market_open,
        delayed=status.mode != "live",
        upstox_token_expires_on=expires,
        upstox_token_days_left=days_left,
    )


def _parse_ids(raw: str) -> list[int]:
    parts = [p for p in raw.split(",") if p.strip()]
    if not parts or len(parts) > MAX_QUOTE_IDS:
        raise InvalidRequest(f"Request between 1 and {MAX_QUOTE_IDS} instrument ids")
    try:
        ids = [int(p) for p in parts]
    except ValueError:
        raise InvalidRequest("instrument_ids must be integers") from None
    if any(i <= 0 for i in ids):
        raise InvalidRequest("instrument_ids must be positive")
    # Asking for the same id twice must not bill the caller two quotes, and the
    # interest set is a set anyway. dict.fromkeys keeps the caller's order.
    return list(dict.fromkeys(ids))


@router.get("/quotes")
async def get_quotes(
    db: DbSession,
    store: TickStoreDep,
    settings: AppSettings,
    clock: ClockDep,
    _: Authed,
    instrument_ids: Annotated[str, Query(min_length=1, max_length=1200)],
) -> QuotesOut:
    # `pb:interest` is a *shared* set: the streamer key-maps every member on
    # every poll. `_parse_ids` only checks positivity and count, so registering
    # its output let any authenticated client grow that set without bound with
    # fresh random ids. Only ids that name a real instrument are registered --
    # the single-quote route below already validated before registering.
    requested = _parse_ids(instrument_ids)
    known = await InstrumentsService(db, clock).existing_ids(requested)
    ids = [i for i in requested if i in known]
    if ids:
        await store.register_interest(ids)
    # A live tick where one exists, the last stored close otherwise -- a
    # user is looking at a closed market most of the time, and the tick
    # store alone would show nothing then.
    found = await last_known_quotes(
        db, store, ids, as_of=clock.now().astimezone(IST).date(), clock=clock
    )
    return QuotesOut(
        quotes=[_quote_out(found[i]) for i in ids if i in found],
        feed=feed_out(await store.status(), settings, clock),
    )


@router.get("/instruments/{instrument_id}/quote")
async def get_quote(
    instrument_id: int, db: DbSession, store: TickStoreDep, clock: ClockDep, _: Authed
) -> QuoteOut:
    if await InstrumentsService(db, clock).get(instrument_id) is None:
        raise InstrumentNotFound(f"No instrument with id {instrument_id}")
    await store.register_interest([instrument_id])
    found = await last_known_quotes(
        db, store, [instrument_id], as_of=clock.now().astimezone(IST).date(), clock=clock
    )
    quote = found.get(instrument_id)
    if quote is None:
        raise InstrumentNotFound(f"No price for instrument {instrument_id} yet")
    return _quote_out(quote)


@router.get("/market/feed")
async def get_feed(
    store: TickStoreDep, settings: AppSettings, clock: ClockDep, _: Authed
) -> FeedOut:
    return feed_out(await store.status(), settings, clock)


@router.get("/market/mood")
async def get_mood(db: DbSession, clock: ClockDep, _: Authed) -> MarketMoodOut:
    today = clock.now().astimezone(IST).date()
    series = await load_series(db, list(MOOD_LABELS), today - timedelta(days=365), today)
    points: list[MoodPointOut] = []
    for key, label in MOOD_LABELS.items():
        rows = series.get(key, [])
        if not rows:
            continue
        last = rows[-1]
        previous = rows[-2] if len(rows) > 1 else None
        change = None
        if previous is not None and previous.value != 0:
            change = ((last.value - previous.value) / previous.value * 100).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
        points.append(
            MoodPointOut(
                key=key,
                label=label,
                value=last.value,
                change_pct=change,
                trade_date=last.trade_date,
            )
        )
    return MarketMoodOut(as_of=max((p.trade_date for p in points), default=None), points=points)
