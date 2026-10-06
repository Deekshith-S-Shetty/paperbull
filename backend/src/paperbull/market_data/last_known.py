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
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.calendar.domain import REGULAR_CLOSE
from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.live.store import Quote, TickStore
from paperbull.platform.clock import IST, Clock

EOD_SOURCE = "eod_close"

# A second, independent check on top of the streamer's own publish-time age
# guard (`StreamerConfig.stream_stale_after_seconds`, default 90s) -- this
# resolver's own docstring promises "the last price we can honestly show", so
# a tick that reached here somehow still labelled "live" well past that
# window (a bug upstream of here, or a stale entry from before that guard
# existed) must not be trusted at face value either. This constant mirrors
# that setting's default rather than reading the live setting itself: it is
# a coarse backstop, not the primary enforcement point, so it does not need
# to track a deployment's override of that value precisely.
STALE_LIVE_TICK_SECONDS = 90

# Without a bound this query scans and sorts every row ever recorded for an
# instrument -- on five years of history and a 100-row watchlist that is
# roughly 125k rows per request, versus 2.7ms unbounded on today's ~47k-row
# table. The bound also gives Timescale chunk exclusion on `candles_daily`'s
# time dimension.
#
# A year rather than a month, because spec Section 4.5 requires a suspended or
# delisted holding to stay "valued at last traded price", and such an
# instrument can easily go a month without a print. A tighter bound would
# blank those positions out entirely, which reads as missing data rather than
# as the frozen valuation the spec asks for. A year still excludes four fifths
# of a five-year table from the scan, and a close this old is labelled
# `delayed` carrying its own `ts` -- honest about its age rather than hidden.
MAX_CANDLE_AGE = timedelta(days=365)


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
    clock: Clock,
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
    # Defence in depth: the primary guard against a stale tick wearing a
    # "live" label lives at publish time (`live/streamer.py:_consume_feed`).
    # This drops one anyway, rather than trusting it, so a surviving stale
    # entry falls through to the candle fallback below instead of being
    # treated as "we have a price" -- strictly better than suppressing it,
    # since the caller still gets the last close, honestly labelled delayed.
    # A tick already labelled `delayed` is left alone: it never claimed to be
    # fresh, so there is nothing here to correct.
    now = clock.now()
    quotes = {
        instrument_id: quote
        for instrument_id, quote in quotes.items()
        if quote.mode != "live" or (now - quote.ts).total_seconds() <= STALE_LIVE_TICK_SECONDS
    }
    missing = [i for i in ids if i not in quotes]
    if not missing:
        return quotes

    # One query for every instrument that had no tick, however many that is:
    # `DISTINCT ON` is Postgres's "latest row per group", so a holdings or
    # watchlist screen costs one round trip rather than one per row. Bounded
    # to the last `MAX_CANDLE_AGE`: a close that old isn't worth showing, and
    # the bound keeps the scan from growing with the table's full history.
    rows = await session.execute(
        select(
            CandleDaily.instrument_id,
            CandleDaily.trade_date,
            CandleDaily.close,
            CandleDaily.prev_close,
            CandleDaily.volume,
        )
        .where(
            CandleDaily.instrument_id.in_(missing),
            CandleDaily.trade_date <= as_of,
            CandleDaily.trade_date >= as_of - MAX_CANDLE_AGE,
        )
        .order_by(CandleDaily.instrument_id, CandleDaily.trade_date.desc())
        .distinct(CandleDaily.instrument_id)
    )
    for instrument_id, trade_date, close, prev_close, volume in rows:
        quotes[instrument_id] = Quote(
            instrument_id=instrument_id,
            last_price=Decimal(close),
            # The candle's own previous close, so `Quote.change_pct` reports the
            # real day change exactly as it would for a live tick. A zero
            # previous close is not a real reference price (and the model
            # does not allow a genuine `None` here -- this guard is
            # defensive), so it serialises as null rather than asserting a
            # ₹0 close.
            close_price=None if not prev_close else Decimal(prev_close),
            volume=volume,
            ts=_close_instant(trade_date),
            source=EOD_SOURCE,
            mode="delayed",
        )
    return quotes
