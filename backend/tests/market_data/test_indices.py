from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.indices import (
    NIFTY50_SYMBOL,
    NIFTY50_YAHOO,
    ensure_index_instrument,
    ingest_index_levels,
)
from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.live.keymap import InstrumentKey, KeyMap
from paperbull.market_data.sessions import AssetClass
from paperbull.market_data.sources.protocols import IntradayCandle
from paperbull.trading.enums import OrderSide, OrderType, Validity
from paperbull.trading.errors import OrderRejected
from paperbull.trading.validation import OrderContext, OrderRequest, validate


class FakeYFinance:
    """Stands in for `YFinanceAdapter` (`market_data/yf/adapter.py`) in every

    test here -- this suite must never make a real network call, so nothing
    below talks to the real yfinance library or the real adapter class.
    """

    name = "yfinance"

    def __init__(self, by_symbol: dict[str, list[IntradayCandle]]) -> None:
        self._by_symbol = by_symbol

    async def daily_candles(self, symbol: str, start: date, end: date) -> list[IntradayCandle]:
        return list(self._by_symbol.get(symbol, []))


def candle(day: date, *, close: str, volume: int = 0) -> IntradayCandle:
    level = Decimal(close)
    return IntradayCandle(
        ts=datetime(day.year, day.month, day.day, tzinfo=UTC),
        open=level,
        high=level,
        low=level,
        close=level,
        volume=volume,
    )


async def test_ingesting_the_index_writes_daily_candles(db_session) -> None:
    day = date(2026, 9, 10)
    adapter = FakeYFinance({NIFTY50_YAHOO: [candle(day, close="24850.15")]})
    index = await ensure_index_instrument(db_session)

    written = await ingest_index_levels(db_session, adapter, start=day, end=day)

    assert written == 1
    stored = await db_session.scalar(
        select(CandleDaily.close).where(
            CandleDaily.instrument_id == index.id, CandleDaily.trade_date == day
        )
    )
    assert stored == Decimal("24850.1500")  # Decimal, not float


async def test_ingesting_twice_does_not_duplicate_a_day(db_session) -> None:
    # The job re-runs on a retry (spec 9.1: idempotent re-runs), so the
    # second pass must update the row rather than add one.
    day = date(2026, 9, 10)
    index = await ensure_index_instrument(db_session)

    first = FakeYFinance({NIFTY50_YAHOO: [candle(day, close="24850.15")]})
    await ingest_index_levels(db_session, first, start=day, end=day)

    second = FakeYFinance({NIFTY50_YAHOO: [candle(day, close="24900.00")]})
    written = await ingest_index_levels(db_session, second, start=day, end=day)

    assert written == 1
    count = await db_session.scalar(
        select(func.count()).select_from(CandleDaily).where(CandleDaily.instrument_id == index.id)
    )
    assert count == 1
    stored = await db_session.scalar(
        select(CandleDaily.close).where(
            CandleDaily.instrument_id == index.id, CandleDaily.trade_date == day
        )
    )
    assert stored == Decimal("24900.0000")  # the second run's value, not the first's


async def test_the_index_instrument_is_not_equity(db_session) -> None:
    index = await ensure_index_instrument(db_session)
    assert index.asset_class == AssetClass.NSE_INDEX


async def test_ensure_index_instrument_is_idempotent(db_session) -> None:
    # "safe on every job run" (task-4-brief.md) means calling it twice must
    # neither duplicate the row nor fail -- there is no unique constraint on
    # `symbol` to lean on, so this is the test that stands in for one.
    first = await ensure_index_instrument(db_session)
    second = await ensure_index_instrument(db_session)

    assert first.id == second.id
    count = await db_session.scalar(
        select(func.count()).select_from(Instrument).where(Instrument.symbol == NIFTY50_SYMBOL)
    )
    assert count == 1


async def test_the_index_is_excluded_from_the_yahoo_keymap(db_session) -> None:
    # The per-instrument live-polling path is rate-limited and keyed by
    # `KeyMap.yahoo_symbols()`, which builds `f"{symbol}.NS"` from an
    # instrument's symbol and series (market_data/live/keymap.py). `^NSEI`
    # would never resolve there, and the index must never compete for that
    # path's rate budget. The space in "NIFTY 50" is what keeps it out:
    # `yahoo_symbol()`'s safe-symbol pattern (market_data/yf/adapter.py) has
    # no entry for a space, so it raises `SourceUnavailable` -- caught and
    # skipped by `yahoo_symbols()` -- rather than building a nonsense key.
    index = await ensure_index_instrument(db_session)
    keymap = KeyMap({index.id: InstrumentKey(index.id, index.symbol, index.series, None)})

    assert keymap.yahoo_symbols() == {}


async def test_an_order_on_the_loaded_index_instrument_is_refused(db_session) -> None:
    # Carried item C2 (Task 1's review): changing validate()'s refusal from
    # `asset_class == AssetClass.NSE_INDEX` to `asset_class is ...` passed
    # the entire suite at the time, because the only existing coverage built
    # its instrument in memory with `instrument()` (test_validation.py),
    # where the asset_class string and the AssetClass constant are the same
    # interned object -- `==` and `is` could not be told apart there. This
    # task is the first that can persist an NSE_INDEX instrument to
    # Postgres, so this asserts the refusal against a genuinely reloaded
    # row: a value that round-tripped through the database is a distinct
    # string object from the module-level constant, so `is` fails where
    # `==` holds. Applying the `is` mutation to validate() makes this test
    # fail; see task-4-report.md for that result.
    await ensure_index_instrument(db_session)
    await db_session.commit()
    reloaded = await db_session.scalar(
        select(Instrument).where(Instrument.symbol == NIFTY50_SYMBOL)
    )
    assert reloaded is not None

    request = OrderRequest(
        instrument_id=reloaded.id,
        side=OrderSide.BUY,
        type=OrderType.MARKET,
        qty=Decimal("1"),
        limit_price=None,
        validity=Validity.DAY,
    )
    context = OrderContext(
        instrument=reloaded,
        market_open=True,
        holding_qty=Decimal("0"),
        available_cash=Decimal("1000000.00"),
        estimated_price=Decimal("24850.00"),
        estimated_charges=Decimal("0.00"),
        adv_20d=None,
    )
    with pytest.raises(OrderRejected, match="cannot be traded"):
        validate(request, context)


async def test_close_is_quantized_with_round_half_up(db_session) -> None:
    # Proves the explicit rounding mode, not merely the Decimal type: the
    # Decimal module's own context default is ROUND_HALF_EVEN, which would
    # round this exact-half value down to .1500 (0 is already even) -- only
    # an explicit ROUND_HALF_UP produces .1501. Removing that explicit
    # rounding from `indices._quantize` (e.g. routing the close through a
    # float round-trip instead) makes this test fail; see task-4-report.md.
    day = date(2026, 9, 10)
    adapter = FakeYFinance({NIFTY50_YAHOO: [candle(day, close="24850.15005")]})
    index = await ensure_index_instrument(db_session)

    await ingest_index_levels(db_session, adapter, start=day, end=day)

    stored = await db_session.scalar(
        select(CandleDaily.close).where(
            CandleDaily.instrument_id == index.id, CandleDaily.trade_date == day
        )
    )
    assert stored == Decimal("24850.1501")


async def test_prev_close_chains_across_consecutive_days(db_session) -> None:
    # candles_daily.prev_close is a bhavcopy concept the index has no
    # equivalent source for; this pins the honest substitute described in
    # indices.py: each day's prev_close is the close of the day before it.
    day1, day2 = date(2026, 9, 10), date(2026, 9, 11)
    adapter = FakeYFinance(
        {NIFTY50_YAHOO: [candle(day1, close="24850.15"), candle(day2, close="24900.50")]}
    )
    index = await ensure_index_instrument(db_session)

    written = await ingest_index_levels(db_session, adapter, start=day1, end=day2)

    assert written == 2
    prev_close_day2 = await db_session.scalar(
        select(CandleDaily.prev_close).where(
            CandleDaily.instrument_id == index.id, CandleDaily.trade_date == day2
        )
    )
    assert prev_close_day2 == Decimal("24850.1500")


async def test_ingesting_an_empty_window_writes_nothing(db_session) -> None:
    adapter = FakeYFinance({NIFTY50_YAHOO: []})
    written = await ingest_index_levels(
        db_session, adapter, start=date(2026, 9, 10), end=date(2026, 9, 10)
    )
    assert written == 0
