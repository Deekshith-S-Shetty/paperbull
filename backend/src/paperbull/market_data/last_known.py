"""The last price we can honestly show for an instrument.

The NSE cash market is open for six and a quarter hours on about 250 days a
year, so a user is usually looking at a closed market -- and the tick store
keeps a quote for only `live_quote_ttl_seconds`. Reading it alone therefore
shows nothing most of the time, which is why every screen needs this instead.

The trading engine already solved the single-instrument case in
`trading/pricing.py:reference_quote`; this is the batched form the screens
need, and it labels its fallback the same way: a stored close is `delayed`,
never `live`.
"""

from collections.abc import Sequence
from datetime import UTC, date, datetime
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.calendar.domain import REGULAR_CLOSE
from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.live.store import Quote, TickStore
from paperbull.platform.clock import IST

EOD_SOURCE = "eod_close"


def _close_instant(day: date) -> datetime:
    """The day's regular close, as a UTC instant.

    Cosmetic precision: this timestamp exists so a client can say "as of the
    1 Oct close" rather than implying the price is current. It deliberately
    uses the regular close rather than looking up a special session's own
    hours -- it labels a day, not a tick.
    """
    return datetime.combine(day, REGULAR_CLOSE, tzinfo=IST).astimezone(UTC)


async def last_known_quotes(
    session: AsyncSession,
    store: TickStore,
    instrument_ids: Sequence[int],
    *,
    as_of: date,
) -> dict[int, Quote]:
    """A live tick where we have one, the last stored close otherwise.

    An instrument with neither is absent from the result rather than present
    with a zero -- a missing price is not a zero price, and every caller has
    to render that difference.
    """
    ids = list(dict.fromkeys(instrument_ids))
    if not ids:
        return {}

    quotes = dict(await store.get_many(ids))
    missing = [i for i in ids if i not in quotes]
    if not missing:
        return quotes

    # One query for every instrument that had no tick, however many that is:
    # `DISTINCT ON` is Postgres's "latest row per group", so a holdings or
    # watchlist screen costs one round trip rather than one per row.
    rows = await session.execute(
        select(
            CandleDaily.instrument_id,
            CandleDaily.trade_date,
            CandleDaily.close,
            CandleDaily.prev_close,
            CandleDaily.volume,
        )
        .where(CandleDaily.instrument_id.in_(missing), CandleDaily.trade_date <= as_of)
        .order_by(CandleDaily.instrument_id, CandleDaily.trade_date.desc())
        .distinct(CandleDaily.instrument_id)
    )
    for instrument_id, trade_date, close, prev_close, volume in rows:
        quotes[instrument_id] = Quote(
            instrument_id=instrument_id,
            last_price=Decimal(close),
            # The candle's own previous close, so `Quote.change_pct` reports the
            # real day change exactly as it would for a live tick.
            close_price=None if prev_close is None else Decimal(prev_close),
            volume=volume,
            ts=_close_instant(trade_date),
            source=EOD_SOURCE,
            mode="delayed",
        )
    return quotes
