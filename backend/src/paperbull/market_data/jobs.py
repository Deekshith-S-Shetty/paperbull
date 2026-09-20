from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, timedelta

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
)
from paperbull.market_data.nse.urls import (
    EQUITY_LIST_URL,
    HOLIDAY_MASTER_URL,
    corporate_actions_url,
    delivery_url,
)
from paperbull.market_data.sources.nse_bhavcopy import NseBhavcopySource
from paperbull.market_data.sources.protocols import BhavcopySource
from paperbull.market_data.sources.router import SourceRouter
from paperbull.market_data.surveillance import ASM_URL, GSM_URL, parse_asm, parse_gsm
from paperbull.market_data.upstox.instruments import UPSTOX_NSE_INSTRUMENTS_URL, parse_instruments
from paperbull.platform.clock import Clock
from paperbull.platform.jobs.runner import SkipJob

EOD_SOURCE = "nse_bhavcopy"


@dataclass(frozen=True)
class JobDeps:
    http: NseHttp
    clock: Clock
    assets: NseHttp


MarketJob = Callable[[AsyncSession, JobDeps, date], Awaitable[str]]


async def sync_calendar(session: AsyncSession, deps: JobDeps, day: date) -> str:
    data = await deps.http.get_json(HOLIDAY_MASTER_URL)
    if not isinstance(data, dict):
        raise ValueError("unexpected holiday-master payload")
    count = await upsert_holidays(session, parse_holiday_master(data), as_of_year=day.year)
    return f"holidays={count}"


async def sync_instruments(session: AsyncSession, deps: JobDeps, day: date) -> str:
    text = (await deps.http.get_bytes(EQUITY_LIST_URL, cache=False)).decode("utf-8-sig")
    listings, malformed = parse_equity_list_with_errors(text)
    result = await InstrumentsService(session, deps.clock).sync_equity_master(listings, day)
    linked = await CorporateActionsService(session, deps.clock).link_instruments()
    return (
        f"created={result.created} updated={result.updated} "
        f"symbol_changes={result.symbol_changes} "
        f"removed_from_master={result.removed_from_master} "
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
    instruments = InstrumentsService(session, deps.clock)
    matched = await instruments.apply_upstox(universe)
    flags = parse_asm(await deps.http.get_json(ASM_URL)) + parse_gsm(
        await deps.http.get_json(GSM_URL)
    )
    flagged, cleared = await instruments.apply_surveillance(flags, day)
    return f"upstox_matched={matched} flagged={flagged} cleared={cleared}"
