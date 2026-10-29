import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from redis.asyncio import Redis
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.calendar.repository import load_calendar
from paperbull.market_data.calendar.sync import parse_holiday_master, upsert_holidays
from paperbull.market_data.candles.ingest import ingest_day, update_delivery
from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.corporate_actions.service import CorporateActionsService
from paperbull.market_data.instruments.service import InstrumentsService
from paperbull.market_data.nse.http import NotPublished, NseHttp
from paperbull.market_data.nse.parsers import (
    DeliveryRow,
    parse_delivery,
    parse_equity_list_with_errors,
    parse_fii_dii,
    parse_fo_pcr,
    parse_index_close,
)
from paperbull.market_data.nse.urls import (
    EQUITY_LIST_URL,
    FII_DII_URL,
    HOLIDAY_MASTER_URL,
    corporate_actions_url,
    delivery_url,
    fo_bhavcopy_url,
    index_close_url,
)
from paperbull.market_data.series import keys
from paperbull.market_data.series.repository import SeriesPoint, upsert_points
from paperbull.market_data.sources.nse_bhavcopy import NseBhavcopySource
from paperbull.market_data.sources.protocols import BhavcopySource
from paperbull.market_data.sources.router import SourceRouter
from paperbull.market_data.surveillance import ASM_URL, GSM_URL, parse_asm, parse_gsm
from paperbull.market_data.upstox.instruments import UPSTOX_NSE_INSTRUMENTS_URL, parse_instruments
from paperbull.market_data.yf.adapter import YFinanceAdapter
from paperbull.platform.clock import Clock
from paperbull.platform.jobs.runner import SkipJob

log = logging.getLogger("paperbull.jobs")

EOD_SOURCE = "nse_bhavcopy"


@dataclass(frozen=True)
class JobDeps:
    http: NseHttp
    clock: Clock
    assets: NseHttp
    yahoo: YFinanceAdapter | None = None
    # Only `_session_open_fills` and `_exit_date_triggers` (worker/tasks.py)
    # need this -- `fire_trigger` clears the plan it fires and needs the
    # watch set to do it. Optional, not required, because every other job
    # here (calendar sync, corporate actions, ...) never touches it, and
    # `run_backfill`'s own `JobDeps` construction (market_data/backfill.py)
    # has no Redis client to offer. `run_scheduled` always supplies a real
    # one; the two callers that need it assert so before use.
    redis: Redis | None = None


MarketJob = Callable[[AsyncSession, JobDeps, date], Awaitable[str]]


async def sync_calendar(session: AsyncSession, deps: JobDeps, day: date) -> str:
    data = await deps.http.get_json(HOLIDAY_MASTER_URL)
    if not isinstance(data, dict):
        raise ValueError("unexpected holiday-master payload")
    days = parse_holiday_master(data)
    if not days:
        # `parse_holiday_master` returns [] for any payload missing the "CM"
        # key, so zero parsed days means the upstream shape changed -- the NSE
        # holiday master is never empty. `upsert_holidays` no longer *destroys*
        # the year on this input, but returning "holidays=0" would still record
        # a succeeded run and show green on /system/status; the operator would
        # then find out when a trade is attempted on a holiday. Failing gets it
        # retried on the next schedule tick and shows red now. (Same guard as
        # `sync_instrument_details` applies to ASM/GSM.)
        #
        # A payload that parses fine but adds nothing new is a different case
        # and stays a success: the count below is the number of holidays in the
        # payload, not the number newly inserted, so it is non-zero whenever
        # the endpoint answered with real data.
        raise RuntimeError("holiday master parsed to zero days; upstream shape probably changed")
    count = await upsert_holidays(session, days, as_of_year=day.year)
    return f"holidays={count}"


async def sync_instruments(session: AsyncSession, deps: JobDeps, day: date) -> str:
    text = (await deps.http.get_bytes(EQUITY_LIST_URL, cache=False)).decode("utf-8-sig")
    listings, malformed = parse_equity_list_with_errors(text)
    if not listings:
        # `sync_equity_master` clears `in_equity_master` for every ISIN absent
        # from `listings` and -- since §4.5's suspended flag now rides that
        # same clear -- freezes every one of them: not sellable, no trigger,
        # no queued fill. That is the right semantic for a real master and a
        # product-wide outage for a broken fetch. `parse_equity_list_with_errors`
        # returns [] for any payload whose header it does not recognise (an
        # HTML interstitial, a truncated body), and EQUITY_L.csv is never
        # empty -- ~2,600 rows in practice -- so zero listings means the
        # response changed, not that NSE delisted the market. Failing keeps
        # every existing flag, shows red on /system/status now, and lets the
        # next Beat tick retry. Same guard, same reasoning, as `sync_calendar`
        # and `sync_instrument_details` above.
        raise RuntimeError(
            "equity master parsed to zero listings; refusing to clear the master "
            f"(skipped_malformed={len(malformed)})"
        )
    result = await InstrumentsService(session, deps.clock).sync_equity_master(listings, day)
    linked = await CorporateActionsService(session, deps.clock).link_instruments()
    return (
        f"created={result.created} updated={result.updated} "
        f"symbol_changes={result.symbol_changes} "
        f"removed_from_master={result.removed_from_master} "
        f"unsuspended={result.unsuspended} "
        f"skipped_malformed={len(malformed)} linked_actions={linked}"
    )


async def sync_corporate_actions(session: AsyncSession, deps: JobDeps, day: date) -> str:
    records = await deps.http.get_json(
        corporate_actions_url(day - timedelta(days=30), day + timedelta(days=90))
    )
    if not isinstance(records, list):
        raise ValueError("unexpected corporate actions payload")
    count = await CorporateActionsService(session, deps.clock).upsert_from_nse(records)
    return f"actions={count}"


async def _ingest(session: AsyncSession, deps: JobDeps, day: date, *, missing_is_skip: bool) -> str:
    router: SourceRouter[BhavcopySource] = SourceRouter(
        "daily_candles", [NseBhavcopySource(deps.http)], deps.clock, quiet=(NotPublished,)
    )
    try:
        source_name, parsed = await router.run(lambda source: source.daily_candles(day))
    except NotPublished:
        if missing_is_skip:
            raise SkipJob(f"no bhavcopy published for {day}") from None
        raise
    try:
        raw: bytes | None = await deps.http.get_bytes(delivery_url(day), cache=True)
    except NotPublished:
        raw = None
    delivery: dict[tuple[str, str], DeliveryRow] = (
        parse_delivery(raw.decode("utf-8-sig")) if raw is not None else {}
    )
    result = await ingest_day(session, deps.clock, day, parsed, delivery, EOD_SOURCE)
    await CorporateActionsService(session, deps.clock).link_instruments()
    return f"{result.summary()} delivery_rows={len(delivery)} source={source_name}"


async def eod_ingest(session: AsyncSession, deps: JobDeps, day: date) -> str:
    calendar = await load_calendar(session)
    if not calendar.is_trading_day(day):
        raise SkipJob(f"{day} is not a trading day")
    return await _ingest(session, deps, day, missing_is_skip=False)


async def backfill_day(session: AsyncSession, deps: JobDeps, day: date) -> str:
    if day.weekday() >= 5:
        raise SkipJob(f"{day} is a weekend")
    return await _ingest(session, deps, day, missing_is_skip=True)


async def delivery_backfill(session: AsyncSession, deps: JobDeps, day: date) -> str:
    calendar = await load_calendar(session)
    if not calendar.is_trading_day(day):
        raise SkipJob(f"{day} is not a trading day")
    stored = await session.scalar(
        select(func.count()).select_from(CandleDaily).where(CandleDaily.trade_date == day)
    )
    if not stored:
        # Not a terminal SkipJob: the day is a trading day, so candles are
        # expected eventually. If this run beats eod_ingest to it (e.g. an
        # earlier scheduled tick, or eod_ingest still retrying), raising a
        # plain exception records the run as failed rather than skipped, so
        # the next Beat tick for this job retries instead of giving up on
        # delivery data for this day forever.
        raise RuntimeError(f"no candles stored for {day} yet")
    try:
        raw = await deps.http.get_bytes(delivery_url(day), cache=True)
    except NotPublished:
        raise SkipJob(f"no delivery file published for {day}") from None
    delivery = parse_delivery(raw.decode("utf-8-sig"))
    updated = await update_delivery(session, day, delivery)
    return f"delivery_updated={updated}"


async def sync_instrument_details(session: AsyncSession, deps: JobDeps, day: date) -> str:
    universe = parse_instruments(
        await deps.assets.get_bytes(UPSTOX_NSE_INSTRUMENTS_URL, cache=False)
    )
    flags = parse_asm(await deps.http.get_json(ASM_URL)) + parse_gsm(
        await deps.http.get_json(GSM_URL)
    )
    if not flags:
        # `apply_surveillance` clears every flag not present in `flags` -- the
        # right semantic, but only if the empty list is real. `parse_asm` and
        # `parse_gsm` both return [] for any unexpected shape, and NSE always
        # has *something* under ASM/GSM, so zero flags from both reports means
        # the response changed, not that surveillance was lifted market-wide.
        # Failing (rather than clearing) keeps the existing flags, surfaces the
        # break on /system/status, and lets the next Beat tick retry -- good
        # data is never overwritten by failed data.
        raise RuntimeError("ASM and GSM both parsed to zero flags; refusing to clear surveillance")
    instruments = InstrumentsService(session, deps.clock)
    matched = await instruments.apply_upstox(universe)
    flagged, cleared = await instruments.apply_surveillance(flags, day)
    return f"upstox_matched={matched} flagged={flagged} cleared={cleared}"


async def sync_market_series(session: AsyncSession, deps: JobDeps, day: date) -> str:
    try:
        text = (await deps.http.get_bytes(index_close_url(day), cache=True)).decode("utf-8-sig")
    except NotPublished:
        raise SkipJob(f"no index close file for {day}") from None

    points: list[SeriesPoint] = []
    for row in parse_index_close(text):
        key = keys.TRACKED_INDICES.get(row.name)
        if key is None:
            continue
        points.append(SeriesPoint(key, row.day, row.close, row.open, row.high, row.low))

    pcr: Decimal | None = None
    try:
        pcr = parse_fo_pcr(await deps.http.get_bytes(fo_bhavcopy_url(day), cache=True))
    except NotPublished:
        pcr = None  # derivatives file lags occasionally; indices are still worth writing
    if pcr is not None:
        points.append(SeriesPoint(keys.PCR_NIFTY, day, pcr))

    written = await upsert_points(session, points, source="nse", clock=deps.clock)
    indices = sum(
        1 for p in points if p.series_key.startswith("index:") or p.series_key == keys.INDIA_VIX
    )
    return f"indices={indices} pcr={pcr if pcr is not None else 'unavailable'} written={written}"


async def sync_market_flows(session: AsyncSession, deps: JobDeps, day: date) -> str:
    payload = await deps.http.get_json(FII_DII_URL)
    rows = parse_fii_dii(payload)
    if not rows:
        raise SkipJob("fii/dii payload had no usable rows")
    mapping = {"fii": keys.FII_NET, "dii": keys.DII_NET}
    points = [SeriesPoint(mapping[r.category], r.day, r.net_value) for r in rows]
    await upsert_points(session, points, source="nse", clock=deps.clock)
    detail = " ".join(f"{r.category}={r.net_value}" for r in sorted(rows, key=lambda r: r.category))
    return f"{detail} as_of={rows[0].day}"


async def sync_global_cues(session: AsyncSession, deps: JobDeps, day: date) -> str:
    if deps.yahoo is None:
        return "skipped=yfinance unavailable"
    points: list[SeriesPoint] = []
    for ticker, key in keys.GLOBAL_TICKERS.items():
        try:
            candles = await deps.yahoo.daily_candles(
                ticker, day - timedelta(days=7), day + timedelta(days=1)
            )
        except Exception:
            # One flaky ticker must not sink the whole job -- the return
            # value already reports a partial count (cues=N/5), so this
            # ticker is simply missing for today rather than failing the run.
            log.warning("global cue fetch failed for %s", ticker, exc_info=True)
            continue
        if not candles:
            continue
        last = candles[-1]
        points.append(SeriesPoint(key, last.ts.date(), last.close, last.open, last.high, last.low))
    written = await upsert_points(session, points, source="yfinance", clock=deps.clock)
    return f"cues={written}/{len(keys.GLOBAL_TICKERS)}"
