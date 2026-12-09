import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from redis.asyncio import Redis
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.config import get_settings
from paperbull.market_data.calendar.repository import load_calendar
from paperbull.market_data.calendar.sync import parse_holiday_master, upsert_holidays
from paperbull.market_data.candles.ingest import ingest_day, update_delivery
from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.corporate_actions.service import CorporateActionsService
from paperbull.market_data.global_history import bar_closed_before
from paperbull.market_data.instruments.service import InstrumentsService
from paperbull.market_data.instruments.successions import detect_successions
from paperbull.market_data.nse.http import NotPublished, NseHttp
from paperbull.market_data.nse.parsers import (
    DeliveryRow,
    parse_delivery,
    parse_equity_list_with_errors,
    parse_fii_dii,
    parse_fo_pcr_for,
    parse_index_close,
)
from paperbull.market_data.nse.urls import (
    EQUITY_LIST_URL,
    EXTENDED_ACTION_INDICES,
    FII_DII_URL,
    HOLIDAY_MASTER_URL,
    corporate_actions_url,
    delivery_url,
    fo_bhavcopy_url_for,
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


async def _detect_successions_if_live(session: AsyncSession, deps: JobDeps) -> int | str:
    """`detect_successions`, only once `settings.successions_live` is on.

    Off by default: the first real write of `instrument_successions` is the
    ISIN-successions milestone's Task 5 step (dry run, review, then write),
    not whichever nightly tick first ran after the wiring landed. With the
    table empty, `link_instruments`' pass 2 finds no chain and re-points
    nothing, so gating detection alone keeps both writes off.
    """
    if not get_settings().successions_live:
        return "off"
    return await detect_successions(session, clock=deps.clock)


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
    # Detection before re-linking, deliberately (Task 2, S-C): a succession
    # accepted by *this* run is immediately available to the re-link pass
    # below, on the same tick, rather than waiting for tomorrow's.
    detected = await _detect_successions_if_live(session, deps)
    linked = await CorporateActionsService(session, deps.clock).link_instruments()
    return (
        f"created={result.created} updated={result.updated} "
        f"symbol_changes={result.symbol_changes} "
        f"removed_from_master={result.removed_from_master} "
        f"unsuspended={result.unsuspended} "
        f"skipped_malformed={len(malformed)} successions={detected} "
        f"linked_actions={linked.exact} relinked={linked.relinked} "
        f"still_unlinked={linked.still_unlinked}"
    )


async def sync_corporate_actions(session: AsyncSession, deps: JobDeps, day: date) -> str:
    """NSE's corporate actions from 30 days back to 90 ahead: equities, then `mf` and `sme`.

    The ETF (`mf`) and SME (`sme`) feeds (ISIN-successions Task 3b) are
    fetched only once `settings.extended_actions_live` is on, after the
    reviewed first write of their history. **Each is a separate, sequential
    request through the same paced `NseHttp`**: never concurrent.

    **A failed `mf` or `sme` fetch does not fail the job.** Equities is the
    feed the 08:45 applier has always depended on, and a new feed's outage
    must not hold it back. The failure is logged and named in the job's
    detail (`mf=failed`), and the next morning's window, which overlaps this
    one by 119 days, fetches it again.

    **It ends by running `link_instruments`** (fix wave W-R2), so every row
    it stored is linked as the 08:00 job would link it, before 08:45, even
    when the 08:00 job fails. The detail ends `relinked=N`: pass 2's work,
    which is now only what arrived new, not the daily re-sends.
    """
    start, end = day - timedelta(days=30), day + timedelta(days=90)
    service = CorporateActionsService(session, deps.clock)
    records = await deps.http.get_json(corporate_actions_url(start, end))
    if not isinstance(records, list):
        raise ValueError("unexpected corporate actions payload")
    parts = [f"actions={await service.upsert_from_nse(records)}"]
    live = get_settings().extended_actions_live
    for index in EXTENDED_ACTION_INDICES:
        if not live:
            parts.append(f"{index}=off")
            continue
        try:
            extra = await deps.http.get_json(corporate_actions_url(start, end, index))
            if not isinstance(extra, list):
                raise ValueError(f"unexpected {index} corporate actions payload")
        except Exception:
            log.warning("corporate actions: %s feed failed; equities kept", index, exc_info=True)
            parts.append(f"{index}=failed")
            continue
        parts.append(f"{index}={await service.upsert_from_nse(extra)}")
    # Fix wave W-R2: link in the same transaction as the upserts. A row that
    # arrives today filed under a superseded predecessor's ISIN is exactly
    # linked to that predecessor by the upsert; pass 2 moves it to the
    # listing a holder holds. Left to the 08:00 `instruments_sync`, the 08:45
    # sweep depended on that job having run, and on 2026-11-27 it had not.
    linked = await service.link_instruments()
    parts.append(f"relinked={linked.relinked}")
    return " ".join(parts)


async def _ingest(
    session: AsyncSession,
    deps: JobDeps,
    day: date,
    *,
    missing_is_skip: bool,
    detect: bool = False,
) -> str:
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
    detail = f"{result.summary()} delivery_rows={len(delivery)} source={source_name}"
    if not detect:
        # `backfill_day` (T2-R2): re-linking still runs below against
        # whatever is already in `instrument_successions`, but growing that
        # table during a historical backfill is not this call's moment.
        linked = await CorporateActionsService(session, deps.clock).link_instruments()
        return f"{detail} relinked={linked.relinked}"
    # Detection *after* the day's candles exist (S-E), never before (I-2):
    # a switch whose successor's first bar is *today's* can only be seen
    # once today's candle is written. Detecting before `ingest_day` (the
    # first-shipped version of this job) meant the evening tick saw exactly
    # what the morning's `sync_instruments` already saw -- a same-day switch
    # was invisible until tomorrow's 08:00, one tick later than S-E intends.
    detected = await _detect_successions_if_live(session, deps)
    linked = await CorporateActionsService(session, deps.clock).link_instruments()
    return f"{detail} relinked={linked.relinked} successions={detected}"


async def eod_ingest(session: AsyncSession, deps: JobDeps, day: date) -> str:
    calendar = await load_calendar(session)
    if not calendar.is_trading_day(day):
        raise SkipJob(f"{day} is not a trading day")
    return await _ingest(session, deps, day, missing_is_skip=False, detect=True)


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


def _file_day(parsed: date, file_day: date) -> date | None:
    """The day an index-close row belongs to: always the file's own day.

    `ind_close_all_DDMMYYYY.csv` is one day's file, so every row in it is for
    that day. NSE published three files (2023-04-06, 04-10 and 04-11) with
    `Index Date` written month-first (`04-06-2023`), which the day-first
    parser read as 4 June, 4 October and 4 November. Those rows were stored
    under the wrong dates: two of them on a weekend, which the mood history
    then scored as sessions. A row whose date is the file's day with day and
    month swapped is that same day in the other layout, and is kept as the
    file's day. Any other mismatch is refused, never stored under a date the
    file is not for.
    """
    if parsed == file_day:
        return parsed
    try:
        swapped = date(parsed.year, parsed.day, parsed.month)
    except ValueError:
        return None
    return file_day if swapped == file_day else None


async def sync_market_series(session: AsyncSession, deps: JobDeps, day: date) -> str:
    """NSE's own index close file, plus the Nifty put-call ratio, into `market_series`.

    **An unpublished file on a trading day fails (retryable); it never skips**
    (M3b fix wave, RULING 14). `SkipJob` is terminal, so a run that fires
    before NSE publishes -- the beat replays every missed entry the moment
    the owner's machine wakes, and a 09:10 wake-up runs this job for "today"
    hours before the evening file exists -- used to record `skipped` and
    turn the 19:00 and 21:30 ticks into no-ops. Measured on 2026-12-02: no
    `index:nifty_50`/`india_vix` row for the day, and `market_mood_sync`
    failed three times with nothing that could ever supply the close. The
    calendar decides which case this is, the same gate `eod_ingest` and
    `delivery_backfill` use: a weekend or holiday is still `SkipJob` (no
    file will ever come), a trading day raises so `run_job` records
    `failed` and an evening tick can claim it again. The calendar is only
    consulted on `NotPublished`, so a file NSE did publish is written
    whatever the calendar says. `market_series_backfill_day` keeps the old
    `NotPublished` -> `SkipJob` conversion (`missing_is_skip=True`), because
    a ten-year backfill cannot assume the calendar is seeded that far back
    -- the same split `eod_ingest`/`backfill_day` make through `_ingest`.

    **A non-positive index level is refused here rather than written.**
    `parse_index_close` accepts any syntactically valid `Decimal`, zero and
    negatives included, and this job applied no bar validation at all -- so a
    published `0.000000` reached the snapshots chart as `close=0.0000,
    indexed=0.0000` and `-24000.000000` as `indexed=-100.0000`, measured over
    HTTP. "A crash to zero would read as a real loss that never happened"
    (`trading/benchmark.py`) is the standard, and no index NSE publishes --
    India VIX included -- can be zero or below, so such a row carries no
    figure worth keeping and the day is better left as the gap a missing
    level already renders as. (Non-finite values cannot arrive: the parser's
    `_optional_decimal` rejects them before this point.)

    Refusing it **here** rather than only at the read does two things a read
    guard cannot. It protects every consumer of the series, the Dashboard's
    Market Mood tile (`sentiment.routes.get_mood`, moved there in M3b Task 8)
    included, which would otherwise show "Nifty 50: 0" and a -100% day. And
    because `upsert_points`
    overwrites on `(series_key, trade_date)` with no notion of a good row it
    should not replace, it stops a re-run over a corrupt body *replacing* a
    correct level already stored -- spec §3.5's "good data is never
    overwritten by failed data". (`NseHttp`'s on-disk cache makes the
    `market-series-retry-2130` tick re-read the 19:00 bytes when they are
    still cached, so that particular retry is usually the same body; a
    backfill, a pruned or invalidated cache entry, or a fresh container is
    not.) `benchmark_series` stays defensive at the read for the rows written
    before this guard existed; its docstring says why that is not the same
    rule in two places.

    **Scoped to index levels, and scoped by where the check sits.**
    `market_series` deliberately mixes shapes in one column: `FII_NET` and
    `DII_NET` are net flows that are negative on every selling day,
    `PCR_NIFTY` is a ratio, and the `global:` cues include a bond yield. A
    positivity rule for the *table* would blank the market flows outright --
    a worse defect than the one being fixed. So the check sits inside the
    loop over `parse_index_close`, which reads NSE's index close file and
    nothing else; the flows are written by `sync_market_flows` and never pass
    through here.

    A refused row is **skipped and counted on the job line**, not written to
    `quarantined_rows`. That table has exactly one writer
    (`candles/ingest.ingest_day`), whose re-run idempotency is a
    delete-by-`(source, trade_date)` before its insert, and `/system/status`
    reports its two counters as bhavcopy rows; a second writer here would
    need its own copy of that idempotency for the evening retry and would
    change what those counters mean. The job line is this job family's
    existing surface for exactly this, and `run_job` already records it
    against the run.

    **A file whose tracked index rows are *all* refused fails, retryably**
    (M3e Task 2 review, M3; T2-R11). It used to record success with
    `indices=0 rejected=N`, and success is terminal: no evening tick
    retried the day, and the 23:15 mood job then failed every night for want
    of `index:nifty_50`, while this job's own record said the day was done.
    It now raises before anything is written, like an unpublished file on a
    trading day (RULING 14), so `run_job` records `failed` and the failure is
    where the cause is. Nothing stored is touched: `upsert_points` is never
    called. A file with *some* rows refused still writes the rest and
    succeeds with `rejected=N`, because one unusable row is not a reason to
    lose the day. A file with no tracked index rows at all (`rejected=0`) is
    unchanged. The backfill path raises too: a file whose every row is
    refused is a defect in the file, not a gap in the calendar.
    """
    return await _sync_market_series(session, deps, day, missing_is_skip=False)


async def _sync_market_series(
    session: AsyncSession, deps: JobDeps, day: date, *, missing_is_skip: bool
) -> str:
    try:
        text = (await deps.http.get_bytes(index_close_url(day), cache=True)).decode("utf-8-sig")
    except NotPublished:
        if missing_is_skip or not (await load_calendar(session)).is_trading_day(day):
            raise SkipJob(f"no index close file for {day}") from None
        raise RuntimeError(
            f"no index close file published for {day} yet (a trading day; retryable)"
        ) from None

    points: list[SeriesPoint] = []
    rejected = 0
    for row in parse_index_close(text):
        key = keys.TRACKED_INDICES.get(row.name)
        if key is None:
            continue
        if row.close <= 0:
            rejected += 1
            log.warning(
                "refusing %s for %s: published index level %s is not positive",
                key,
                row.day,
                row.close,
            )
            continue
        row_day = _file_day(row.day, day)
        if row_day is None:
            rejected += 1
            log.warning(
                "refusing %s from the %s index file: its row is dated %s",
                key,
                day,
                row.day,
            )
            continue
        points.append(SeriesPoint(key, row_day, row.close, row.open, row.high, row.low))
    if not points and rejected:
        raise RuntimeError(
            f"every tracked index row in the {day} index close file was refused "
            f"(rejected={rejected}); nothing stored (retryable)"
        )

    # "No F&O file published today" and "the file parsed, but no PCR came out
    # of it" used to both collapse into `pcr=unavailable` here -- so when
    # `parse_fo_pcr` stopped matching either bhavcopy format (the UDiFF
    # cutover left its filter reading a dead legacy instrument code), every
    # run still reported `succeeded` with that same unavailable, indistinguishable
    # from an ordinary derivatives-lag day, and the gap went unnoticed for two
    # months. The two are kept apart below: a genuinely unpublished file is a
    # quiet non-event (`pcr=not_published`), but a file NSE did publish
    # yielding no Nifty PCR is a parser defect (`pcr=no_pcr_in_file`) and
    # worth a warning, even though -- per this job's own rule above -- neither
    # one fails the run.
    pcr: Decimal | None = None
    try:
        fo_bytes = await deps.http.get_bytes(fo_bhavcopy_url_for(day), cache=True)
    except NotPublished:
        # Derivatives file lags occasionally; indices are still worth writing.
        pcr_detail = "not_published"
    else:
        pcr = parse_fo_pcr_for(day, fo_bytes)
        if pcr is None:
            pcr_detail = "no_pcr_in_file"
            log.warning("F&O bhavcopy for %s fetched but yielded no Nifty PCR", day)
        else:
            pcr_detail = str(pcr)
            points.append(SeriesPoint(keys.PCR_NIFTY, day, pcr))

    written = await upsert_points(session, points, source="nse", clock=deps.clock)
    indices = sum(
        1 for p in points if p.series_key.startswith("index:") or p.series_key == keys.INDIA_VIX
    )
    return f"indices={indices} rejected={rejected} pcr={pcr_detail} written={written}"


async def market_series_backfill_day(session: AsyncSession, deps: JobDeps, day: date) -> str:
    """`sync_market_series`, with the same weekday-only guard `backfill_day` uses.

    Mirrors `backfill_day` deliberately rather than `eod_ingest`'s or
    `delivery_backfill`'s `calendar.is_trading_day(day)`: a ten-year backfill
    window cannot assume the holiday calendar is seeded that far back, so the
    cheap `day.weekday() >= 5` check -- not the calendar -- is what skips a
    weekend without an HTTP call. A weekday holiday still costs one request,
    turned into `SkipJob` by `missing_is_skip=True` -- exactly the
    allowance `backfill_day` makes for a weekday bhavcopy that never gets
    published.

    The scheduled `sync_market_series` no longer makes that conversion on a
    trading day (RULING 14): it fails retryably instead, so a morning run
    cannot claim the day. The backfill keeps it, because without a seeded
    calendar every unpublished weekday holiday would otherwise land as
    `failed`.
    """
    if day.weekday() >= 5:
        raise SkipJob(f"{day} is a weekend")
    return await _sync_market_series(session, deps, day, missing_is_skip=True)


async def sync_market_flows(session: AsyncSession, deps: JobDeps, day: date) -> str:
    """NSE's FII/DII net flows into `market_series`, dated by the payload.

    **A payload older than a trading `day` fails (retryable) after writing
    what it has** (RULING 14 -- `sync_market_series`'s defect in a
    different shape). NSE's endpoint serves only the latest posted day, so
    a run before the evening post gets *yesterday's* figures, and recording
    that as `succeeded` claimed the day. Measured on 2026-12-02: the 09:10
    wake-up run stored `as_of=2026-12-01` under trading date 2026-12-02,
    the 19:45 and 22:00 ticks were no-ops, and 2026-12-02's flows were
    never fetched (only Saturday's `flow-gap-fill-weekly` could recover
    them). The rows are still written first -- `upsert_points` commits on
    its own, and yesterday's figures are real, which also refills yesterday
    if its own runs failed -- and then the run raises so a later tick
    fetches again. On a weekend or holiday the latest payload *is* the
    answer (no post is coming), so that still succeeds.
    """
    payload = await deps.http.get_json(FII_DII_URL)
    rows = parse_fii_dii(payload)
    if not rows:
        raise SkipJob("fii/dii payload had no usable rows")
    mapping = {"fii": keys.FII_NET, "dii": keys.DII_NET}
    points = [SeriesPoint(mapping[r.category], r.day, r.net_value) for r in rows]
    await upsert_points(session, points, source="nse", clock=deps.clock)
    detail = " ".join(f"{r.category}={r.net_value}" for r in sorted(rows, key=lambda r: r.category))
    as_of = min(r.day for r in rows)
    if as_of < day and (await load_calendar(session)).is_trading_day(day):
        raise RuntimeError(
            f"fii/dii for {day} not posted yet ({detail} as_of={as_of} written; retryable)"
        )
    return f"{detail} as_of={rows[0].day}"


async def sync_global_cues(session: AsyncSession, deps: JobDeps, day: date) -> str:
    """Settled S&P 500, Nasdaq, USD/INR, Brent and US 10Y bars into `market_series`.

    **Writes only bars that have closed, never one still in progress**
    (Pre-flight 3 / Ruling R-O, `market_data/global_history.py`). The old
    version took `candles[-1]` from the 7-day window unconditionally --
    measured, that stored the Monday 2026-11-16 `global:usdinr` row with
    `updated_at` 07:27 IST Monday, carrying only about two hours of that
    week's trading, and nothing ever revised it. `INR=X` and `BZ=F` can be
    *dated* on a weekend while still representing the in-progress bar for
    the week ahead (`global_history.GLOBAL_BAR_CLOSE`'s module docstring
    explains the mechanism); `bar_closed_before` is what keeps such a bar
    out until its real close instant has passed.

    **Writes every closed bar in the window, not only the newest.** A
    partial snapshot a past run stored for date *d* (its bar had not closed
    yet) is corrected the next time this job's window reaches *d* again --
    which it does for six more nights, since the window looks back seven
    days -- rather than only on the one night *d* itself closes. `upsert_points`
    makes re-writing an already-correct day harmless.

    One flaky ticker still cannot sink the whole run: `cues=N/5` counts how
    many of the five tickers wrote at least one closed bar tonight, so a
    network hiccup on one ticker is simply absent from that count rather
    than failing the job.

    **`bar_closed_before`'s lookup sits inside the same guard as the fetch**
    (T2-R4). `GLOBAL_TICKERS` (this module) and `GLOBAL_BAR_CLOSE`
    (`global_history.py`) are maintained in two different files and today
    hold exactly the same five keys (tested), so the `KeyError` this would
    otherwise raise for an unlisted ticker cannot fire yet -- but a future
    editor who adds a ticker to one registry and forgets the other should
    get "that one ticker is missing tonight", the same failure mode every
    other per-ticker problem here already gets, not a job-wide crash.
    """
    if deps.yahoo is None:
        return "skipped=yfinance unavailable"
    now = deps.clock.now()
    points: list[SeriesPoint] = []
    closed_tickers = 0
    for ticker, key in keys.GLOBAL_TICKERS.items():
        try:
            candles = await deps.yahoo.daily_candles(
                ticker, day - timedelta(days=7), day + timedelta(days=1)
            )
            closed = [c for c in candles if bar_closed_before(ticker, c.ts.date(), now)]
        except Exception:
            # One flaky ticker must not sink the whole job -- the return
            # value already reports a partial count (cues=N/5), so this
            # ticker is simply missing for today rather than failing the run.
            log.warning("global cue fetch failed for %s", ticker, exc_info=True)
            continue
        if not closed:
            continue
        closed_tickers += 1
        points.extend(SeriesPoint(key, c.ts.date(), c.close, c.open, c.high, c.low) for c in closed)
    written = await upsert_points(session, points, source="yfinance", clock=deps.clock)
    return f"cues={closed_tickers}/{len(keys.GLOBAL_TICKERS)} rows={written}"
