from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from paperbull.market_data.candles.models import CandleDaily, QuarantinedRow
from paperbull.market_data.indices import (
    _INDEX_ISIN,
    _INDEX_SERIES,
    NIFTY50_SYMBOL,
    NIFTY50_YAHOO,
    ensure_index_instrument,
    ingest_index_levels,
)
from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.live.keymap import InstrumentKey, KeyMap
from paperbull.market_data.sessions import AssetClass
from paperbull.market_data.sources.protocols import IntradayCandle
from paperbull.market_data.yf.adapter import yahoo_symbol
from paperbull.platform.clock import FakeClock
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


NOW = datetime(2026, 9, 10, 13, 15, tzinfo=UTC)  # 18:45 IST, the job's own hour
CLOCK = FakeClock(NOW)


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


def bad_candle(day: date, **overrides: str) -> IntradayCandle:
    """A bar with one or more fields deliberately outside §3.5's rules."""
    fields: dict[str, Decimal] = {
        "open": Decimal("24000"),
        "high": Decimal("24100"),
        "low": Decimal("23900"),
        "close": Decimal("24050"),
    }
    fields.update({name: Decimal(value) for name, value in overrides.items()})
    return IntradayCandle(ts=datetime(day.year, day.month, day.day, tzinfo=UTC), volume=0, **fields)


async def test_ingesting_the_index_writes_daily_candles(db_session) -> None:
    day = date(2026, 9, 10)
    adapter = FakeYFinance({NIFTY50_YAHOO: [candle(day, close="24850.15")]})
    index = await ensure_index_instrument(db_session)

    written = await ingest_index_levels(db_session, adapter, start=day, end=day, clock=CLOCK)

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
    await ingest_index_levels(db_session, first, start=day, end=day, clock=CLOCK)

    second = FakeYFinance({NIFTY50_YAHOO: [candle(day, close="24900.00")]})
    written = await ingest_index_levels(db_session, second, start=day, end=day, clock=CLOCK)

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
    # path's rate budget -- a standing project constraint is not to trigger
    # upstream rate limiting. Built from the persisted row's own
    # `asset_class`, the way `load_keymap` builds it.
    index = await ensure_index_instrument(db_session)
    keymap = KeyMap(
        {index.id: InstrumentKey(index.id, index.symbol, index.series, None, index.asset_class)}
    )

    assert keymap.yahoo_symbols() == {}


async def test_the_exclusion_survives_a_regex_clean_index_symbol() -> None:
    # The finding this pins (M2d whole-branch review, F8): until the fix
    # wave the exclusion above held only because "NIFTY 50" contains a
    # space, which `yahoo_symbol()`'s safe-symbol pattern refuses. Measured
    # on that code, `yahoo_symbol("NIFTY50", "IDX")` returns "NIFTY50.NS" --
    # so a rename of the display name, or a second index whose name happens
    # to be regex-clean, would have put the index straight into the
    # rate-limited polling loop with a ticker that does not exist.
    #
    # The symbol here is deliberately one the regex *accepts*, so the only
    # thing that can keep it out of the map is the asset class. Reverting
    # `yahoo_symbols()` to its pre-fix form makes this fail with
    # {"NIFTY50.NS": 1}.
    assert yahoo_symbol("NIFTY50", _INDEX_SERIES) == "NIFTY50.NS"
    keymap = KeyMap({1: InstrumentKey(1, "NIFTY50", _INDEX_SERIES, None, AssetClass.NSE_INDEX)})

    assert keymap.yahoo_symbols() == {}


async def test_an_equity_still_reaches_the_yahoo_keymap() -> None:
    # The other half of the same guard: excluding by asset class must not
    # have emptied the map for the instruments the poller exists to serve.
    keymap = KeyMap({7: InstrumentKey(7, "RELIANCE", "EQ", None, AssetClass.NSE_EQUITY)})

    assert keymap.yahoo_symbols() == {"RELIANCE.NS": 7}


async def test_an_equity_with_an_unusable_symbol_is_still_skipped() -> None:
    # The regex guard, which the asset-class exclusion above *replaces as
    # the index's exclusion* but does not make redundant: an equity whose
    # symbol `yahoo_symbol()` cannot build a ticker from is skipped rather
    # than turned into a nonsense key the poller would then request.
    #
    # Covered here because the index no longer reaches that branch: before
    # the fix wave, "NIFTY 50" was what exercised it, and the asset-class
    # check now short-circuits ahead of it. Without this test, deleting
    # `yahoo_symbols()`'s try/except would pass the whole suite.
    keymap = KeyMap(
        {
            7: InstrumentKey(7, "RELIANCE", "EQ", None, AssetClass.NSE_EQUITY),
            8: InstrumentKey(8, "BAD SYMBOL", "EQ", None, AssetClass.NSE_EQUITY),
        }
    )

    assert keymap.yahoo_symbols() == {"RELIANCE.NS": 7}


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

    await ingest_index_levels(db_session, adapter, start=day, end=day, clock=CLOCK)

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

    written = await ingest_index_levels(db_session, adapter, start=day1, end=day2, clock=CLOCK)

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
        db_session, adapter, start=date(2026, 9, 10), end=date(2026, 9, 10), clock=CLOCK
    )
    assert written == 0


# ---------------------------------------------------------------------------
# §3.5 validation on the index path (M2d whole-branch review, F1/F3).
#
# The measured finding: `ingest_index_levels` stored a bar with `high=1,
# low=999, close=0` and quarantined nothing, because it never applied the
# §3.5 checks the bhavcopy path applies. `trading/benchmark.py` then divided
# by that zero close and returned a 500. These pin the first half: the index
# goes through `candles/validation.py`'s own `rejection_reason` /
# `flag_reason`, not a second copy of them.


async def test_a_bar_that_fails_section_3_5_is_quarantined_not_stored(db_session) -> None:
    # The review's exact bar.
    day = date(2026, 9, 10)
    index = await ensure_index_instrument(db_session)
    adapter = FakeYFinance(
        {NIFTY50_YAHOO: [bad_candle(day, open="1", high="1", low="999", close="0")]}
    )

    written = await ingest_index_levels(db_session, adapter, start=day, end=day, clock=CLOCK)

    assert written == 0
    stored = await db_session.scalar(
        select(func.count()).select_from(CandleDaily).where(CandleDaily.instrument_id == index.id)
    )
    assert stored == 0
    row = await db_session.scalar(select(QuarantinedRow))
    assert row is not None
    assert (row.kind, row.isin, row.trade_date, row.source) == (
        "rejected",
        _INDEX_ISIN,
        day,
        "yfinance",
    )
    # The reason comes from `candles/validation.py`, unchanged -- not a
    # message this module invented for itself.
    assert row.reason == "close must be positive"
    assert row.created_at == NOW


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"close": "0"}, "close must be positive"),
        ({"high": "23000"}, "high below low"),
        ({"open": "25000"}, "open outside day range"),
        ({"close": "25000"}, "close outside day range"),
    ],
)
async def test_each_section_3_5_rule_reaches_the_index_path(
    db_session, overrides: dict[str, str], reason: str
) -> None:
    day = date(2026, 9, 10)
    adapter = FakeYFinance({NIFTY50_YAHOO: [bad_candle(day, **overrides)]})

    written = await ingest_index_levels(db_session, adapter, start=day, end=day, clock=CLOCK)

    assert written == 0
    row = await db_session.scalar(select(QuarantinedRow))
    assert row is not None and row.reason == reason


async def test_a_rejected_day_does_not_become_the_next_days_prev_close(db_session) -> None:
    # A level this run refused to store must not reappear as tomorrow's
    # `prev_close` -- that would launder the rejected figure back into
    # stored data through a column nobody is looking at.
    day1, day2 = date(2026, 9, 10), date(2026, 9, 11)
    index = await ensure_index_instrument(db_session)
    adapter = FakeYFinance(
        {
            NIFTY50_YAHOO: [
                bad_candle(day1, close="0"),
                candle(day2, close="24900.50"),
            ]
        }
    )

    written = await ingest_index_levels(db_session, adapter, start=day1, end=day2, clock=CLOCK)

    assert written == 1
    prev_close = await db_session.scalar(
        select(CandleDaily.prev_close).where(
            CandleDaily.instrument_id == index.id, CandleDaily.trade_date == day2
        )
    )
    # Its own close, the documented substitute for "no genuine prior close
    # at all" -- never the 0 the first bar was rejected for.
    assert prev_close == Decimal("24900.5000")


async def test_a_big_move_is_flagged_and_still_stored(db_session) -> None:
    # `flag_reason`'s own semantics, applied here rather than reimplemented:
    # a >20% move is good data that merely moved a lot, so it is written
    # *and* recorded. An index moving that far in a day is near-impossible,
    # which is exactly why it is worth a row somebody can find.
    day1, day2 = date(2026, 9, 10), date(2026, 9, 11)
    index = await ensure_index_instrument(db_session)
    adapter = FakeYFinance(
        {NIFTY50_YAHOO: [candle(day1, close="24000.00"), candle(day2, close="12000.00")]}
    )

    written = await ingest_index_levels(db_session, adapter, start=day1, end=day2, clock=CLOCK)

    assert written == 2
    stored = await db_session.scalar(
        select(CandleDaily.close).where(
            CandleDaily.instrument_id == index.id, CandleDaily.trade_date == day2
        )
    )
    assert stored == Decimal("12000.0000")
    row = await db_session.scalar(select(QuarantinedRow))
    assert row is not None and row.kind == "flagged" and row.trade_date == day2


async def test_re_ingesting_a_rejected_day_does_not_stack_quarantine_rows(db_session) -> None:
    # Spec 9.1: a retried run replaces the day's verdict rather than adding
    # a second copy of it, the same way the stored candle is upserted.
    day = date(2026, 9, 10)
    adapter = FakeYFinance({NIFTY50_YAHOO: [bad_candle(day, close="0")]})

    await ingest_index_levels(db_session, adapter, start=day, end=day, clock=CLOCK)
    await ingest_index_levels(db_session, adapter, start=day, end=day, clock=CLOCK)

    count = await db_session.scalar(select(func.count()).select_from(QuarantinedRow))
    assert count == 1


async def test_the_index_never_reclaims_another_sources_quarantine_rows(db_session) -> None:
    # The day's clear-down is scoped to the index's own placeholder ISIN, not
    # to (source, trade_date): "yfinance" is also `sync_global_cues`'s source
    # name, so a broader delete would reclaim rows this function never wrote.
    day = date(2026, 9, 10)
    db_session.add(
        QuarantinedRow(
            source="yfinance",
            trade_date=day,
            isin="INE002A01018",
            kind="rejected",
            reason="somebody else's row",
            payload={},
            created_at=NOW,
        )
    )
    await db_session.flush()
    adapter = FakeYFinance({NIFTY50_YAHOO: [candle(day, close="24000.00")]})

    await ingest_index_levels(db_session, adapter, start=day, end=day, clock=CLOCK)

    survivors = (await db_session.scalars(select(QuarantinedRow.isin))).all()
    assert list(survivors) == ["INE002A01018"]
