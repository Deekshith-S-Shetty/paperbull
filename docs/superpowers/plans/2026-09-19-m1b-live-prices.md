# PaperBull M1b — Live Prices, Market Series and M1a Gap Closure

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Live NSE prices during market hours (Upstox WebSocket, with automatic fallback to polling and then to delayed yfinance quotes), 1-minute candles, a replayable offline tick source, the market-mood series M3 needs, an honest live/delayed/stale badge — and every gap recorded after the M1a review closed.

**Architecture:** Every data capability sits behind a protocol (`BhavcopySource`, `HistoricalSource`, `LiveQuoteSource`) resolved by a `SourceRouter` with a per-capability circuit breaker, so adapters (NSE archives, Upstox REST, Upstox WebSocket, yfinance, replay) are interchangeable. A separate `streamer` process owns the live feed: it reads the "interest set" from Redis, subscribes through the router, publishes ticks to Redis (latest price hash + pub/sub channel), aggregates 1-minute candles into a TimescaleDB hypertable, and maintains a feed-status record. The API relays ticks to browsers over `/api/v1/ws`. Market-mood series land through ordinary EOD jobs.

**Tech Stack:** Python 3.12, FastAPI (WebSocket), SQLAlchemy 2 async, Alembic, TimescaleDB 2.30, Redis, Celery, httpx + respx, `websockets`, `protobuf` (+ `grpcio-tools` to generate), `yfinance`; React 19, TanStack Query 5, Vitest, Playwright.

**Spec:** `docs/superpowers/specs/2026-09-14-paperbull-design.md` (§3.1 source adapters and router, §3.3 live prices, §3.4–3.6, §6.2 market mood inputs, §7 data model, §8.1–8.2, §9, §10 M1). Gap list closed by this plan: `docs/superpowers/notes/2026-09-18-m1a-review-followups.md`.

## Global Constraints

- Python `>=3.12,<3.13`; `uv`; `ruff` + `mypy --strict` must pass. Frontend TypeScript strict; `npm run typecheck` must pass.
- Free / open-source libraries only; paid APIs and hosting are acceptable infrastructure costs.
- Time: store UTC, display IST (`Asia/Kolkata`). All "now" comes from the injected `Clock`; never call `datetime.now()`/`date.today()` in domain or job code.
- Money and prices: `NUMERIC` / `Decimal`, never floats. API responses serialise `Decimal` as JSON strings; the frontend converts with `Number()` only for display/charting.
- Modules never query another module's tables directly (sub-packages and top-level modules inside `market_data` may share its tables).
- NSE regular session 09:15–15:30 IST Mon–Fri except exchange holidays; untimed special sessions (Muhurat) count as trading days for jobs.
- Data-source etiquette: browser-like `User-Agent` + `Referer: https://www.nseindia.com/` for NSE, ≥ 0.5 s between NSE requests, every dated archive cached on disk, 404 means "not published".
- **Upstox is optional at runtime.** With `PAPERBULL_UPSTOX_ACCESS_TOKEN` empty, every Upstox adapter reports itself unavailable and the router falls through to yfinance/replay; no job, process or test may fail because the token is absent. Tests never call Upstox or yfinance over the network.
- Live data status is honest: 🟢 live only while a real-time source is delivering, 🟡 delayed on any fallback source, 🔴 stale when no source has produced a tick for more than `stream_stale_after_seconds` during a session.
- Jobs are idempotent, keyed by `(job_name, trading_date)` in `job_runs`; succeeded/skipped runs are never re-run; failed runs are retried by the next schedule tick.
- Validation rules from §3.5 continue to apply to every new price row: reject non-positive prices, high < low, open/close outside [low, high]; quarantine rather than abort; good data is never overwritten by failed data.
- Security: every HTTP endpoint and the WebSocket require an authenticated session; the Upstox token lives only in server environment variables and is never sent to the browser or logged.
- Error response shape: `{"error": {"code": str, "message": str, "request_id": str}}`. API prefix `/api/v1`.
- `make check` passes; ≥ 90 % line coverage on `paperbull.market_data`.
- Commit messages end with:
  ```
  Co-Authored-By: Claude Opus 5 <noreply@anthropic.com>
  Claude-Session: https://claude.ai/code/session_01Akw4MgAtd8Q7iq58aWWMTy
  ```

## Verified external facts (checked 2026-09-19 against live endpoints)

| Resource | Detail |
|---|---|
| Upstox instruments | `https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz` — 79,886 rows; NSE_EQ/EQ = 2,668. Row shape: `{"segment":"NSE_EQ","name":"RELIANCE INDUSTRIES LTD","exchange":"NSE","isin":"INE002A01018","instrument_type":"EQ","instrument_key":"NSE_EQ|INE002A01018","lot_size":1,"freeze_quantity":100000.0,"exchange_token":"2885","tick_size":10.0,"trading_symbol":"RELIANCE","short_name":"Reliance Industries","qty_multiplier":1.0,"security_type":"NORMAL","cas_eligible":true}`. **`instrument_key` is `NSE_EQ|<ISIN>`** — a direct join to our ISIN key. `tick_size` is in paise (RELIANCE 10.0 → ₹0.10). Indices appear as `NSE_INDEX|Nifty 50` with `segment: "NSE_INDEX"`. Refreshed daily ~06:00 IST. |
| Upstox market feed V3 | Authorize/connect: `WSS /feed/market-data-feed` with headers `Authorization: Bearer <token>`, `Accept: */*`. Payloads are **protobuf**, schema at `https://assets.upstox.com/feed/market-data-feed/v3/MarketDataFeed.proto` (messages `FeedResponse{type, feeds<map>, currentTs, marketInfo}`, `Feed{ltpc|fullFeed|firstLevelWithGreeks, requestMode}`, `LTPC{ltp, ltt, ltq, cp}`, enum `Type{initial_feed, live_feed, market_info}`). Subscription frames are **binary** JSON: `{"guid": "...", "method": "sub"\|"change_mode"\|"unsub", "data": {"mode": "ltpc"\|"full"\|"full_d30"\|"option_greeks", "instrumentKeys": ["NSE_EQ|INE002A01018"]}}`. Limits: LTPC 5,000 keys (2,000 combined with other modes). First message is `market_info`, then a snapshot, then live ticks. |
| NSE indices + India VIX | `https://nsearchives.nseindia.com/content/indices/ind_close_all_{DDMMYYYY}.csv` — one file with every index **and India VIX**. Header: `Index Name,Index Date,Open Index Value,High Index Value,Low Index Value,Closing Index Value,Points Change,Change(%),Volume,Turnover (Rs. Cr.),P/E,P/B,Div Yield`; rows `Nifty 50,11-09-2026,23270.3,…` and `India VIX,11-09-2026,11.795,12.565,11.0225,12.29,0.49,4.15,-,-,-,-,-` (`-` means "not applicable"). |
| NSE F&O bhavcopy (put-call ratio) | `https://nsearchives.nseindia.com/content/fo/BhavCopy_NSE_FO_0_0_0_{YYYYMMDD}_F_0000.csv.zip` — same UDiFF columns as the cash file plus `OptnTp` (CE/PE) and `OpnIntrst`. Nifty PCR for 2026-09-11 from this file: CE OI 328,505,295, PE OI 330,545,225 → 1.0062. |
| NSE FII/DII cash flows | `https://www.nseindia.com/api/fiidiiTradeReact` → `[{"buyValue":"17310.04","category":"DII","date":"18-Sep-2026","netValue":"1019.69","sellValue":"16290.35"}, {"category":"FII/FPI", …}]`. **Latest day only** — there is no history endpoint, so the series builds up from the day this job first runs. |
| Global cues | `yfinance` tickers `^GSPC` (S&P 500), `^IXIC` (Nasdaq), `INR=X` (USD/INR), `BZ=F` (Brent), `^TNX` (US 10-year). |
| Library versions available | protobuf 7.36.2, grpcio-tools 1.84.0, websockets 17.1, yfinance 1.7.0. |

## What already exists (M1a, on `main`)

`NseHttp` (polite, cached, `NotPublished`/`NseBlocked`/`UnexpectedContent`), NSE URL helpers and parsers, `InstrumentsService` (ISIN-keyed, `symbol_as_of` rule), corporate actions with price factors, `candles_daily` hypertable + `ingest_day` + `quarantined_rows`, `load_candles`/`apply_price_factors`, `data_freshness`, `job_runs` + `run_job`/`SkipJob`, `JobDeps{http, clock}` + `MarketJob` signature `(session, deps, day) -> str`, Celery app with 7 Beat entries and `JOBS` registry, `run_scheduled`, backfill + demo-seed CLIs, API (`/instruments`, `/instruments/{id}`, `/instruments/{id}/candles`, `/system/status`) with OpenAPI export, and the frontend (generated types, `marketDataApi`, global 401 handling, header `StockSearch`, `StockPage` + `PriceChart`, `SystemStatusPage`, `renderApp`/`renderWithProviders`).

## File Structure

```
backend/
├── data/upstox/MarketDataFeed.proto            # committed upstream schema
├── alembic/versions/
│   ├── 0008_instrument_enrichment.py           # upstox_key, tick_size_paise, flags (Task 3)
│   ├── 0009_candles_1m.py                      # 1-minute hypertable (Task 10)
│   └── 0010_market_series.py                   # market_series (Task 13)
├── src/paperbull/market_data/
│   ├── sources/{__init__,protocols,router,nse_bhavcopy}.py   # capabilities + circuit breaker (T4)
│   ├── upstox/{__init__,instruments,client,feed_decode,feed,feed_pb2}.py  # T3, T5, T7, T8
│   ├── yf/{__init__,adapter,live}.py           # yfinance delayed quotes/history (T6)
│   ├── live/
│   │   ├── {__init__,ticks,store}.py           # Tick/Quote + Redis store (T7, T9)
│   │   ├── aggregator.py                       # ticks → 1-minute candles (T10)
│   │   ├── replay.py                           # offline/e2e tick source (T11)
│   │   ├── {keymap,pollers,streamer,__main__}.py  # the streamer process (T12)
│   │   └── seed.py                             # demo-seed quotes (T17)
│   ├── series/{__init__,keys,models,repository}.py  # indices, VIX, PCR, flows, cues (T13)
│   ├── surveillance.py                         # ASM/GSM lists → instrument flags (T3)
│   ├── live_routes.py                          # /quotes, /market/feed, /market/mood (T14)
│   ├── ws.py                                   # /api/v1/ws tick relay (T14)
│   ├── jobs.py                                 # MODIFY: router wiring, delivery_backfill, drift alarm, series jobs
│   ├── backfill.py                             # MODIFY: job key (start,end) (T1)
│   ├── corporate_actions/parser.py             # MODIFY: split exclusion guard (T1)
│   ├── calendar/sync.py                        # MODIFY: un-mark cancelled holidays (T1)
│   ├── candles/{models,ingest,queries,validation}.py  # MODIFY: 1m model + writes, rounding
│   ├── nse/{urls,parsers,http}.py              # MODIFY: index/F&O/FII-DII URLs + parsers, cache key
│   └── routes.py                               # MODIFY: interval=1d|1m, instrument fields
└── tests/… (mirroring the above)

frontend/
├── src/api/{marketData.ts,types.ts}            # MODIFY: quotes, feed, mood
├── src/lib/useLiveTicks.ts                     # WebSocket hook (T15)
├── src/components/{DataStatusBadge,LivePrice,MarketMood}.tsx   # T15
├── src/test/socketMock.ts                      # FakeSocket test double (T15)
├── src/layout/AppShell.tsx                     # MODIFY: TokenBanner
├── src/pages/{StockPage,DashboardPage}.tsx     # MODIFY: live price, market mood
└── e2e/live-prices.spec.ts                     # replay-driven e2e (T17)
```

---

### Task 1: Close the M1a data-correctness gaps

**Files:**
- Modify: `backend/src/paperbull/market_data/backfill.py`, `backend/src/paperbull/market_data/corporate_actions/parser.py`, `backend/src/paperbull/market_data/calendar/sync.py`, `backend/src/paperbull/market_data/candles/ingest.py`, `backend/src/paperbull/market_data/jobs.py`, `backend/src/paperbull/worker/celery_app.py`, `backend/src/paperbull/worker/tasks.py`
- Test: `backend/tests/market_data/test_backfill_and_demo.py`, `backend/tests/market_data/test_corporate_actions.py`, `backend/tests/market_data/test_calendar_sync.py`, `backend/tests/market_data/test_candles_ingest.py`, `backend/tests/market_data/test_jobs.py`, `backend/tests/worker/test_worker.py`

**Interfaces:**
- Consumes: `run_job`, `SkipJob`, `JobDeps`, `MarketJob`, `ingest_day`, `parse_subject`, `upsert_holidays`, `parse_holiday_master` (M1a).
- Produces:
  - `run_backfill` keys the corporate-action job by the **whole window**: `f"{window_start:%Y%m%d}-{window_end:%Y%m%d}"` recorded via `trading_date=window_start` **and** `job_name=f"corporate_actions_backfill_{window_end:%Y%m%d}"` (see Step 3 for the exact form).
  - `parse_subject` returns `OTHER` for capital-reduction-style subjects (`_NOT_A_SPLIT` guard).
  - `upsert_holidays(session, days, *, as_of_year: int | None = None) -> int` — when a year is given, non-trading override rows in that year that are absent from `days` are deleted (a cancelled holiday becomes a normal trading day again).
  - `MALFORMED_ALARM_RATIO = Decimal("0.2")`; `ingest_day` raises `FormatDrift` (new, in `candles/ingest.py`) when malformed + rejected rows exceed that share of the file, so the job fails loudly instead of succeeding with an empty day.
  - New job `delivery_backfill(session, deps, day) -> str` in `jobs.py`, registered as Celery task `paperbull.delivery_backfill` with Beat entry `delivery-backfill-2015` (20:15 IST daily) — fetches only the delivery file for `day` and updates delivery columns for candles already stored.

- [ ] **Step 1: Write the failing tests**

Append to `backend/tests/market_data/test_backfill_and_demo.py`:
```python
@respx.mock
async def test_corporate_action_window_is_part_of_the_job_key(
    sm: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    from paperbull.market_data.nse.urls import corporate_actions_url

    narrow = respx.get(corporate_actions_url(date(2019, 3, 1), date(2019, 6, 30))).mock(
        return_value=httpx.Response(200, json=[])
    )
    wide = respx.get(corporate_actions_url(date(2019, 3, 1), date(2019, 12, 31))).mock(
        return_value=httpx.Response(200, json=[])
    )
    respx.get(bhavcopy_url(date(2019, 3, 1))).mock(return_value=httpx.Response(404))
    respx.get(bhavcopy_url(date(2019, 6, 28))).mock(return_value=httpx.Response(404))
    respx.get(url__regex=r".*sec_bhavdata_full.*").mock(return_value=httpx.Response(404))
    respx.get(EQUITY_LIST_URL).mock(return_value=httpx.Response(200, content=b"SYMBOL,NAME OF COMPANY, SERIES, DATE OF LISTING, PAID UP VALUE, MARKET LOT, ISIN NUMBER, FACE VALUE\n"))

    async with NseHttp(tmp_path, min_interval=0.0) as http:
        await run_backfill(sm, CLOCK, http, date(2019, 3, 1), date(2019, 6, 30), include_reference_data=True)
        await run_backfill(sm, CLOCK, http, date(2019, 3, 1), date(2019, 12, 31), include_reference_data=True)

    assert narrow.called and wide.called
```
(Import `EQUITY_LIST_URL` at the top of the file alongside the existing URL imports.)

Append to `backend/tests/market_data/test_corporate_actions.py`'s `test_parse_subject` parameter list:
```python
        ("Reduction Of Capital From Rs 10/- Per Share To Rs 5/- Per Share", ParsedAction(ActionKind.OTHER, None, None)),
        ("Capital Reduction From Rs 10/- Per Share To Re 1/- Per Share", ParsedAction(ActionKind.OTHER, None, None)),
        ("Sub-Division of Equity Shares From Rs 10/- Per Share To Rs 2/- Per Share", ParsedAction(ActionKind.SPLIT, Decimal("0.2"), None)),
```

Append to `backend/tests/market_data/test_calendar_sync.py`:
```python
async def test_cancelled_holiday_is_removed(db_session: AsyncSession) -> None:
    stale = CalendarDay(date(2026, 4, 14), False, note="Cancelled holiday")
    await upsert_days(db_session, [stale])
    days = parse_holiday_master(json.loads(FIXTURE.read_text()))
    await upsert_holidays(db_session, days, as_of_year=2026)
    await db_session.commit()
    assert await db_session.get(CalendarRow, date(2026, 4, 14)) is None
    assert await db_session.get(CalendarRow, date(2026, 1, 26)) is not None


async def test_special_sessions_survive_year_cleanup(db_session: AsyncSession) -> None:
    muhurat = CalendarDay(date(2026, 11, 8), True, time(18, 0), time(19, 0), "Muhurat")
    await upsert_days(db_session, [muhurat])
    await upsert_holidays(db_session, parse_holiday_master(json.loads(FIXTURE.read_text())), as_of_year=2026)
    await db_session.commit()
    row = await db_session.get(CalendarRow, date(2026, 11, 8))
    assert row is not None and row.is_trading
```

Append to `backend/tests/market_data/test_candles_ingest.py`:
```python
async def test_mostly_malformed_file_raises_format_drift(db_session: AsyncSession) -> None:
    from paperbull.market_data.candles.ingest import FormatDrift

    good = parsed().rows[:1]
    junk = [MalformedRow({"ISIN": f"X{i}"}, "missing column: TckrSymb") for i in range(9)]
    with pytest.raises(FormatDrift, match="90"):
        await ingest_day(db_session, CLOCK, DAY, ParsedBhavcopy(good, junk), {}, "nse_bhavcopy")
```

Append to `backend/tests/market_data/test_jobs.py`:
```python
@respx.mock
async def test_delivery_backfill_fills_missing_delivery(db_session: AsyncSession, deps: JobDeps) -> None:
    from paperbull.market_data.jobs import delivery_backfill

    respx.get(bhavcopy_url(DAY)).mock(
        return_value=httpx.Response(200, content=zipped(DEMO / "BhavCopy_NSE_CM_0_0_0_20260911_F_0000.csv"))
    )
    respx.get(delivery_url(DAY)).mock(return_value=httpx.Response(404))
    await eod_ingest(db_session, deps, DAY)
    respx.get(delivery_url(DAY)).mock(
        return_value=httpx.Response(200, content=(FIX / "sec_bhavdata_full_11092026.csv").read_bytes())
    )
    assert await delivery_backfill(db_session, deps, DAY) == "delivery_updated=3"
    row = await db_session.scalar(
        select(CandleDaily)
        .join(Instrument, Instrument.id == CandleDaily.instrument_id)
        .where(Instrument.symbol == "RELIANCE")
    )
    assert row is not None and row.delivery_pct == Decimal("54.50")


async def test_delivery_backfill_skips_when_nothing_stored(db_session: AsyncSession, deps: JobDeps) -> None:
    from paperbull.market_data.jobs import delivery_backfill

    with pytest.raises(SkipJob, match="no candles"):
        await delivery_backfill(db_session, deps, DAY)
```
(Add `from paperbull.market_data.candles.models import CandleDaily`, `from paperbull.market_data.instruments.models import Instrument`, `from decimal import Decimal` and `from sqlalchemy import select` to that file's imports if not already present. `delivery_updated=3` reflects the three delivery rows in the fixture that match stored candles — AAKAAR is in the delivery fixture and in the demo bhavcopy, 3IINFOLTD has `-` values, so count only rows whose delivery values are not None.)

Append to `backend/tests/worker/test_worker.py`'s schedule test expectations: `JOBS` must now contain `delivery_backfill`, and `BEAT_SCHEDULE["delivery-backfill-2015"]["schedule"].hour == {20}`.

- [ ] **Step 2: Run to verify failure**

Run: `cd backend && uv run pytest tests/market_data tests/worker -k "window_is_part or Reduction or cancelled_holiday or special_sessions_survive or format_drift or delivery_backfill or registered_task" -v`
Expected: failures — `FormatDrift`/`delivery_backfill` missing, calendar rows still present, split cases misclassified, only one corporate-action route called.

- [ ] **Step 3: Backfill job key**

In `backend/src/paperbull/market_data/backfill.py`, inside `run_backfill`'s reference-data block, replace the corporate-action `run_job(...)` call with:
```python
            await run_job(
                sm,
                clock,
                f"corporate_actions_backfill_{window[1]:%Y%m%d}",
                window[0],
                partial(_actions_range, deps=deps, start=window[0], end=window[1]),
            )
```
so both ends of the window take part in the job identity.

- [ ] **Step 4: Split-subject guard**

In `backend/src/paperbull/market_data/corporate_actions/parser.py` add, next to the other patterns:
```python
_NOT_A_SPLIT = re.compile(r"reduction\s+of\s+capital|capital\s+reduction|buy\s*back", re.IGNORECASE)
```
and inside `parse_subject`, before the `_SPLIT` branch:
```python
    if _NOT_A_SPLIT.search(subject):
        return ParsedAction(ActionKind.OTHER, None, None)
```

- [ ] **Step 5: Calendar cleanup**

In `backend/src/paperbull/market_data/calendar/sync.py` change `upsert_holidays` to:
```python
async def upsert_holidays(
    session: AsyncSession, days: Sequence[CalendarDay], *, as_of_year: int | None = None
) -> int:
    if as_of_year is not None:
        keep = [d.day for d in days]
        stmt = delete(CalendarRow).where(
            CalendarRow.is_trading.is_(False),
            CalendarRow.day >= date(as_of_year, 1, 1),
            CalendarRow.day <= date(as_of_year, 12, 31),
        )
        if keep:
            stmt = stmt.where(CalendarRow.day.not_in(keep))
        await session.execute(stmt)
    if not days:
        return 0
    ...  # existing insert/on-conflict body unchanged
```
adding `from datetime import date` and `from sqlalchemy import delete` to the imports. In `market_data/jobs.py::sync_calendar`, pass the year being synced:
```python
    count = await upsert_holidays(session, parse_holiday_master(data), as_of_year=day.year)
```

- [ ] **Step 6: Format-drift alarm**

In `backend/src/paperbull/market_data/candles/ingest.py` add near the top:
```python
MALFORMED_ALARM_RATIO = Decimal("0.2")


class FormatDrift(Exception):
    pass
```
and, immediately before the `for chunk in batched(candles, _BATCH):` loop:
```python
    considered = len(candles) + len(quarantine)
    if considered and Decimal(len(quarantine)) / Decimal(considered) > MALFORMED_ALARM_RATIO:
        share = (Decimal(len(quarantine)) * 100 / Decimal(considered)).quantize(Decimal("1"))
        raise FormatDrift(
            f"{share}% of rows for {day} were unusable ({len(quarantine)}/{considered}) —"
            " the NSE file format may have changed"
        )
```
The raise happens before any write, so a drifted file leaves the day untouched and the job is recorded `failed` for a human to see on System status.

- [ ] **Step 7: Delivery backfill job**

In `backend/src/paperbull/market_data/jobs.py` add:
```python
async def delivery_backfill(session: AsyncSession, deps: JobDeps, day: date) -> str:
    stored = await session.scalar(
        select(func.count()).select_from(CandleDaily).where(CandleDaily.trade_date == day)
    )
    if not stored:
        raise SkipJob(f"no candles stored for {day}")
    try:
        raw = await deps.http.get_bytes(delivery_url(day), cache=True)
    except NotPublished:
        raise SkipJob(f"no delivery file published for {day}") from None
    delivery = parse_delivery(raw.decode("utf-8-sig"))
    updated = await update_delivery(session, day, delivery)
    return f"delivery_updated={updated}"
```
with imports `from sqlalchemy import func, select`, `from paperbull.market_data.candles.models import CandleDaily` and `from paperbull.market_data.candles.ingest import update_delivery`.

Add `update_delivery` to `backend/src/paperbull/market_data/candles/ingest.py`:
```python
async def update_delivery(
    session: AsyncSession, day: date, delivery: Mapping[tuple[str, str], DeliveryRow]
) -> int:
    rows = [row for row in delivery.values() if row.delivery_qty is not None]
    if not rows:
        return 0
    instruments = await session.execute(
        select(Instrument.id, Instrument.symbol, Instrument.series).where(
            Instrument.symbol.in_([row.symbol for row in rows])
        )
    )
    ids = {(symbol, series): instrument_id for instrument_id, symbol, series in instruments.all()}
    updated = 0
    for row in rows:
        instrument_id = ids.get((row.symbol, row.series))
        if instrument_id is None:
            continue
        result = cast(
            "CursorResult[Any]",
            await session.execute(
                update(CandleDaily)
                .where(CandleDaily.instrument_id == instrument_id, CandleDaily.trade_date == day)
                .values(delivery_qty=row.delivery_qty, delivery_pct=row.delivery_pct)
            ),
        )
        updated += result.rowcount or 0
    return updated
```
adding the needed imports (`select`, `update`, `cast`, `Any`, `CursorResult`, `Instrument`).

- [ ] **Step 8: Register the new job**

In `backend/src/paperbull/worker/tasks.py` add `delivery_backfill` to `JOBS` and a task:
```python
@celery_app.task(name="paperbull.delivery_backfill")
def delivery_backfill_task() -> str:
    return _run("delivery_backfill")
```
In `backend/src/paperbull/worker/celery_app.py` add to `BEAT_SCHEDULE`:
```python
    "delivery-backfill-2015": {
        "task": "paperbull.delivery_backfill",
        "schedule": crontab(minute=15, hour=20),
    },
```

- [ ] **Step 9: Run tests**

Run: `cd backend && uv run pytest tests/market_data tests/worker -v && uv run mypy && uv run ruff check . && uv run ruff format --check .`
Expected: all pass (new: 1 backfill, 3 parser cases, 2 calendar, 1 drift, 2 delivery, schedule assertions).

- [ ] **Step 10: Commit**

```bash
git add backend/src/paperbull backend/tests
git commit -m "fix(market_data): close M1a data-correctness gaps (backfill key, split guard, calendar cleanup, drift alarm, delivery backfill)"
```

---

### Task 2: Close the M1a API and frontend gaps

**Files:**
- Modify: `backend/src/paperbull/market_data/routes.py`, `backend/src/paperbull/api/system_routes.py`, `backend/tests/api/test_market_data_api.py`, `backend/src/paperbull/config.py`, `docker-compose.yml`, `.env.example`, `frontend/src/api/auth.ts`, `frontend/src/pages/StockPage.tsx`, `frontend/src/pages/StockPage.test.tsx`, `frontend/src/components/StockSearch.tsx`, `frontend/src/components/StockSearch.test.tsx`, `frontend/playwright.config.ts`, `frontend/src/api/openapi.json`, `frontend/src/api/schema.ts`

**Interfaces:**
- Consumes: `CandlesOut`, `InstrumentOut`, `marketDataApi`, `renderApp` (M1a).
- Produces:
  - `GET /instruments/{id}/candles?interval=1d` — `interval: Literal["1d"]` query parameter (default `"1d"`), echoed in `CandlesOut.interval`; any other value is rejected by FastAPI validation (422 `validation_error`). M1b Task 10 adds `"1m"`.
  - `Settings.cache_dir` is overridable by `PAPERBULL_CACHE_DIR` in compose and `.env.example`; new Make target `cache-prune` deletes cached NSE archive files older than 400 days.
  - Frontend: `auth.ts` types alias the generated schema; `StockPage` renders an `role="alert"` when the candles request fails; `StockSearch` input carries `aria-autocomplete="list"` and the "No matches" row has `role="presentation"`; Playwright reuses an existing server only outside CI.

- [ ] **Step 1: Write the failing tests**

Append to `backend/tests/api/test_market_data_api.py`:
```python
async def test_candles_interval_defaults_to_daily(api: ApiHarness) -> None:
    reliance_id = await _seeded(api)
    body = (await api.client.get(f"/api/v1/instruments/{reliance_id}/candles")).json()
    assert body["interval"] == "1d"


async def test_candles_rejects_unknown_interval(api: ApiHarness) -> None:
    reliance_id = await _seeded(api)
    resp = await api.client.get(
        f"/api/v1/instruments/{reliance_id}/candles", params={"interval": "1h"}
    )
    assert resp.status_code == 422 and resp.json()["error"]["code"] == "validation_error"
```

Append to `frontend/src/pages/StockPage.test.tsx` (inside the existing `describe`):
```tsx
  it("surfaces a candles fetch failure", async () => {
    mockFetch({
      "GET /api/v1/auth/me": me,
      "GET /api/v1/instruments/7": () => ({ status: 200, body: reliance }),
      "GET /api/v1/instruments/7/candles?from=2025-09-15&to=2026-09-15": () => ({
        status: 503,
        body: { error: { code: "internal_error", message: "Price history is unavailable", request_id: "r" } },
      }),
    });
    renderApp("/stocks/7");
    expect(await screen.findByRole("alert")).toHaveTextContent("Price history is unavailable");
  });
```

Append to `frontend/src/components/StockSearch.test.tsx`:
```tsx
  it("marks the combobox as a list autocomplete", () => {
    mockFetch({});
    renderSearch();
    expect(screen.getByRole("combobox", { name: "Search stocks" })).toHaveAttribute(
      "aria-autocomplete",
      "list",
    );
  });
```

- [ ] **Step 2: Run to verify failure**

Run: `cd backend && uv run pytest tests/api/test_market_data_api.py -k interval -v` and `cd ../frontend && npm test`
Expected: backend 422/interval assertions fail (no such field); frontend alert and aria assertions fail.

- [ ] **Step 3: Backend interval parameter**

In `backend/src/paperbull/market_data/routes.py`: add `from typing import Annotated, Literal`, add `interval: Literal["1d"]` to `CandlesOut` (after `adjusted`), and add the query parameter to `get_candles`:
```python
    interval: Annotated[Literal["1d"], Query()] = "1d",
```
passing `interval=interval` into the returned `CandlesOut(...)`.

- [ ] **Step 4: Cache directory and pruning**

In `docker-compose.yml`, add `PAPERBULL_CACHE_DIR: /app/var/cache` to the `environment:` blocks of the `api` and `worker` services (the `nsecache` volume already mounts there). Add to `.env.example`:
```dotenv
# Where downloaded NSE archive files are cached
PAPERBULL_CACHE_DIR=backend/var/cache
```
Add to the root `Makefile` (and `.PHONY`):
```makefile
cache-prune:
	find backend/var/cache -type f -mtime +400 -print -delete
```

- [ ] **Step 5: Frontend polish**

`frontend/src/api/auth.ts` — replace the hand-written interfaces with aliases of the generated schema:
```ts
import type { components } from "./schema";

export type User = components["schemas"]["UserOut"];
export type AuthResponse = components["schemas"]["AuthOut"];
```
(keep the `authApi` object unchanged).

`frontend/src/pages/StockPage.tsx` — after the instrument error guard, add:
```tsx
  if (candles.isError) return <p role="alert">{(candles.error as Error).message}</p>;
```

`frontend/src/components/StockSearch.tsx` — add `aria-autocomplete="list"` to the input, and `role="presentation"` to the "No matches" `<li>`.

`frontend/playwright.config.ts` — replace both `reuseExistingServer: true` occurrences with `reuseExistingServer: !process.env.CI`.

- [ ] **Step 6: Regenerate API types, run tests**

Run: `make api-types && cd backend && uv run pytest tests/api -v && cd ../frontend && npm test && npm run typecheck && npm run build`
Expected: all pass; `frontend/src/api/openapi.json` and `schema.ts` pick up the `interval` field.

- [ ] **Step 7: Commit**

```bash
git add backend frontend docker-compose.yml .env.example Makefile
git commit -m "fix: candles interval param, cache dir config, frontend error and a11y gaps"
```

---

### Task 3: Instrument enrichment — Upstox keys, tick size, surveillance flags

**Files:**
- Create: `backend/src/paperbull/market_data/upstox/__init__.py`, `backend/src/paperbull/market_data/upstox/instruments.py`, `backend/src/paperbull/market_data/surveillance.py`, `backend/alembic/versions/0008_instrument_enrichment.py`, `backend/tests/fixtures/upstox/nse_instruments.json`, `backend/tests/fixtures/nse/report_asm.json`, `backend/tests/fixtures/nse/report_gsm.json`, `backend/tests/market_data/test_instrument_enrichment.py`
- Modify: `backend/src/paperbull/market_data/instruments/models.py`, `backend/src/paperbull/market_data/instruments/service.py`, `backend/src/paperbull/market_data/nse/http.py` (optional headers), `backend/src/paperbull/market_data/jobs.py` (`JobDeps.assets`, new job), `backend/src/paperbull/worker/runtime.py`, `backend/src/paperbull/worker/tasks.py`, `backend/src/paperbull/worker/celery_app.py`, `backend/src/paperbull/market_data/backfill.py`, `backend/src/paperbull/market_data/routes.py` (expose new fields), `backend/alembic/env.py` is unchanged (same models module), `backend/tests/market_data/test_jobs.py` (deps fixture)

**Interfaces:**
- Consumes: `InstrumentsService`, `Instrument`, `NseHttp`, `JobDeps`, `MarketJob`, `run_job` (M1a).
- Produces:
  - `Instrument` gains `upstox_key: str | None` (unique), `tick_size_paise: int | None`, `exchange_token: str | None`, `short_name: str | None`, `is_suspended: bool`, `surveillance: str | None`, `surveillance_as_of: date | None`; property `tick_size_rupees: Decimal | None` (`paise / 100`).
  - `paperbull.market_data.upstox.instruments`: `UPSTOX_NSE_INSTRUMENTS_URL = "https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz"`; `@dataclass(frozen=True) class UpstoxInstrument: isin: str; instrument_key: str; trading_symbol: str; name: str; short_name: str | None; tick_size_paise: int; lot_size: int | None; exchange_token: str | None`; `@dataclass(frozen=True) class UpstoxUniverse: equities: dict[str, UpstoxInstrument]; indices: dict[str, str]`; `parse_instruments(gzipped: bytes) -> UpstoxUniverse` (equities keyed by ISIN for `segment == "NSE_EQ" and instrument_type == "EQ"`; indices map `trading_symbol.upper() -> instrument_key` for `segment == "NSE_INDEX"`).
  - `paperbull.market_data.surveillance`: `ASM_URL = "https://www.nseindia.com/api/reportASM"`, `GSM_URL = "https://www.nseindia.com/api/reportGSM"`; `@dataclass(frozen=True) class SurveillanceFlag: isin: str; symbol: str; stage: str`; `parse_asm(payload: Any) -> list[SurveillanceFlag]` (stages `"ASM Stage I"` etc. from `asmSurvIndicator`, both `longterm` and `shortterm`); `parse_gsm(payload: Any) -> list[SurveillanceFlag]` (stage `"GSM {gsmStage}"`).
  - `InstrumentsService.apply_upstox(universe: UpstoxUniverse) -> int` (rows matched by ISIN; only fills/updates the Upstox-sourced columns) and `.apply_surveillance(flags: Sequence[SurveillanceFlag], as_of: date) -> tuple[int, int]` → `(flagged, cleared)`; instruments whose ISIN is no longer flagged have `surveillance` cleared.
  - `NseHttp(..., headers: Mapping[str, str] | None = None)` — when given, replaces the default NSE headers (used for the Upstox CDN, which should not receive an NSE referer).
  - `JobDeps` gains `assets: NseHttp` (a second client with neutral headers for non-NSE downloads).
  - New job `sync_instrument_details(session, deps, day) -> str` → `"upstox_matched=2668 flagged=219 cleared=4"`, Celery task `paperbull.instrument_details_sync`, Beat entry `instrument-details-daily` at 08:20 IST.
  - `InstrumentOut` gains `tick_size` (string Decimal in rupees, nullable), `surveillance` (nullable), `is_suspended`.

- [ ] **Step 1: Add fixtures (trimmed real payloads)**

`backend/tests/fixtures/upstox/nse_instruments.json` — this is the *uncompressed* JSON; the test gzips it:
```json
[
  {"segment":"NSE_EQ","name":"RELIANCE INDUSTRIES LTD","exchange":"NSE","isin":"INE002A01018","instrument_type":"EQ","instrument_key":"NSE_EQ|INE002A01018","lot_size":1,"freeze_quantity":100000.0,"exchange_token":"2885","tick_size":10.0,"trading_symbol":"RELIANCE","short_name":"Reliance Industries","qty_multiplier":1.0,"security_type":"NORMAL","cas_eligible":true},
  {"segment":"NSE_EQ","name":"INFOSYS LIMITED","exchange":"NSE","isin":"INE009A01021","instrument_type":"EQ","instrument_key":"NSE_EQ|INE009A01021","lot_size":1,"freeze_quantity":100000.0,"exchange_token":"1594","tick_size":5.0,"trading_symbol":"INFY","short_name":"Infosys","qty_multiplier":1.0,"security_type":"NORMAL"},
  {"segment":"NSE_EQ","name":"3I INFOTECH LIMITED","exchange":"NSE","isin":"INE748C01038","instrument_type":"EQ","instrument_key":"NSE_EQ|INE748C01038","lot_size":1,"exchange_token":"6240","tick_size":1.0,"trading_symbol":"3IINFOLTD","qty_multiplier":1.0,"security_type":"NORMAL"},
  {"segment":"NSE_INDEX","name":"Nifty 50","exchange":"NSE","instrument_type":"INDEX","instrument_key":"NSE_INDEX|Nifty 50","trading_symbol":"NIFTY 50","tick_size":5.0,"qty_multiplier":1.0},
  {"segment":"NSE_INDEX","name":"India VIX","exchange":"NSE","instrument_type":"INDEX","instrument_key":"NSE_INDEX|India VIX","trading_symbol":"INDIA VIX","tick_size":5.0,"qty_multiplier":1.0},
  {"segment":"NSE_FO","name":"NIFTY 22SEP26 24000 CE","exchange":"NSE","instrument_type":"CE","instrument_key":"NSE_FO|57153","lot_size":75,"exchange_token":"57153","tick_size":5.0,"trading_symbol":"NIFTY2692224000CE","qty_multiplier":1.0}
]
```

`backend/tests/fixtures/nse/report_asm.json`:
```json
{
  "longterm": {"data": [
    {"asmSurvIndicator":"Stage I","asmTime":"18-Sep-2026","companyName":"3i Infotech Limited","isin":"INE748C01038","series":null,"survCode":"LTASM - I (13)","survDesc":"Long Term Additional Surveillance Measure (LTASM) - Stage I","symbol":"3IINFOLTD","srno":1}
  ]},
  "shortterm": {"data": [
    {"asmSurvIndicator":"Stage II","asmTime":"18-Sep-2026","companyName":"Aakaar Medical Technologies Limited","isin":"INE1GYP01013","series":null,"survCode":"STASM - II (2)","survDesc":"Short Term Additional Surveillance Measure (STASM) - Stage II","symbol":"AAKAAR","srno":1}
  ]}
}
```

`backend/tests/fixtures/nse/report_gsm.json`:
```json
[
  {"companyName":"AGS Transact Technologies Limited","gsmStage":"LXII","gsmTime":"18-Sep-2026 08:07:02","isin":"INE583L01014","survCode":"IBC - Receipt & GSM 0 (62)","survDesc":"Insolvency and Bankruptcy Code (IBC) - Receipt of Disclosure or Recommenced scrip and GSM stage 0","symbol":"AGSTRA","srno":1}
]
```

- [ ] **Step 2: Write the failing tests**

`backend/tests/market_data/test_instrument_enrichment.py`:
```python
import gzip
import json
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
import respx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.instruments.service import InstrumentsService
from paperbull.market_data.nse.parsers import parse_equity_list
from paperbull.market_data.surveillance import ASM_URL, GSM_URL, parse_asm, parse_gsm
from paperbull.market_data.upstox.instruments import (
    UPSTOX_NSE_INSTRUMENTS_URL,
    parse_instruments,
)
from paperbull.platform.clock import FakeClock

BACKEND = Path(__file__).resolve().parents[2]
DEMO = BACKEND / "data" / "demo"
FIX = BACKEND / "tests" / "fixtures"
CLOCK = FakeClock(datetime(2026, 9, 19, 3, 0, tzinfo=UTC))
TODAY = date(2026, 9, 19)


def universe_bytes() -> bytes:
    return gzip.compress((FIX / "upstox" / "nse_instruments.json").read_bytes())


def test_parse_instruments_splits_equities_and_indices() -> None:
    universe = parse_instruments(universe_bytes())
    assert set(universe.equities) == {"INE002A01018", "INE009A01021", "INE748C01038"}
    reliance = universe.equities["INE002A01018"]
    assert reliance.instrument_key == "NSE_EQ|INE002A01018"
    assert reliance.trading_symbol == "RELIANCE"
    assert reliance.tick_size_paise == 10
    assert reliance.lot_size == 1
    assert reliance.exchange_token == "2885"
    assert reliance.short_name == "Reliance Industries"
    assert universe.equities["INE748C01038"].short_name is None
    assert universe.indices["NIFTY 50"] == "NSE_INDEX|Nifty 50"
    assert universe.indices["INDIA VIX"] == "NSE_INDEX|India VIX"


def test_parse_surveillance_payloads() -> None:
    asm = parse_asm(json.loads((FIX / "nse" / "report_asm.json").read_text()))
    assert {(f.isin, f.stage) for f in asm} == {
        ("INE748C01038", "ASM Stage I"),
        ("INE1GYP01013", "ASM Stage II"),
    }
    gsm = parse_gsm(json.loads((FIX / "nse" / "report_gsm.json").read_text()))
    assert gsm == [__import__("paperbull.market_data.surveillance", fromlist=["SurveillanceFlag"]).SurveillanceFlag("INE583L01014", "AGSTRA", "GSM LXII")]


@pytest.fixture
async def seeded(db_session: AsyncSession) -> InstrumentsService:
    svc = InstrumentsService(db_session, CLOCK)
    await svc.sync_equity_master(parse_equity_list((DEMO / "EQUITY_L.csv").read_text()), TODAY)
    await db_session.flush()
    return svc


async def test_apply_upstox_fills_trading_fields(
    seeded: InstrumentsService, db_session: AsyncSession
) -> None:
    matched = await seeded.apply_upstox(parse_instruments(universe_bytes()))
    await db_session.commit()
    assert matched == 3
    reliance = (await seeded.by_isins(["INE002A01018"]))["INE002A01018"]
    assert reliance.upstox_key == "NSE_EQ|INE002A01018"
    assert reliance.tick_size_paise == 10
    assert reliance.tick_size_rupees == Decimal("0.10")
    assert reliance.exchange_token == "2885"
    assert reliance.short_name == "Reliance Industries"


async def test_apply_surveillance_sets_and_clears(
    seeded: InstrumentsService, db_session: AsyncSession
) -> None:
    asm = parse_asm(json.loads((FIX / "nse" / "report_asm.json").read_text()))
    flagged, cleared = await seeded.apply_surveillance(asm, TODAY)
    await db_session.commit()
    assert (flagged, cleared) == (1, 0)  # only 3IINFOLTD exists in the demo master
    three_i = (await seeded.by_isins(["INE748C01038"]))["INE748C01038"]
    assert three_i.surveillance == "ASM Stage I" and three_i.surveillance_as_of == TODAY

    flagged, cleared = await seeded.apply_surveillance([], date(2026, 9, 20))
    await db_session.commit()
    assert (flagged, cleared) == (0, 1)
    three_i = (await seeded.by_isins(["INE748C01038"]))["INE748C01038"]
    assert three_i.surveillance is None


@respx.mock
async def test_sync_instrument_details_job(db_session: AsyncSession, deps_with_assets) -> None:  # type: ignore[no-untyped-def]
    from paperbull.market_data.jobs import sync_instrument_details

    svc = InstrumentsService(db_session, CLOCK)
    await svc.sync_equity_master(parse_equity_list((DEMO / "EQUITY_L.csv").read_text()), TODAY)
    await db_session.flush()

    respx.get(UPSTOX_NSE_INSTRUMENTS_URL).mock(return_value=httpx.Response(200, content=universe_bytes()))
    respx.get(ASM_URL).mock(return_value=httpx.Response(200, json=json.loads((FIX / "nse" / "report_asm.json").read_text())))
    respx.get(GSM_URL).mock(return_value=httpx.Response(200, json=json.loads((FIX / "nse" / "report_gsm.json").read_text())))

    detail = await sync_instrument_details(db_session, deps_with_assets, TODAY)
    assert detail == "upstox_matched=3 flagged=1 cleared=0"
    stored = await db_session.scalar(select(Instrument).where(Instrument.symbol == "INFY"))
    assert stored is not None and stored.upstox_key == "NSE_EQ|INE009A01021"
```

Add a shared fixture to `backend/tests/market_data/conftest.py` (create the file if it does not exist):
```python
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from paperbull.market_data.jobs import JobDeps
from paperbull.market_data.nse.http import NseHttp
from paperbull.platform.clock import FakeClock


@pytest.fixture
async def deps_with_assets(tmp_path: Path) -> AsyncIterator[JobDeps]:
    clock = FakeClock(datetime(2026, 9, 19, 3, 0, tzinfo=UTC))
    async with (
        NseHttp(tmp_path / "nse", min_interval=0.0) as http,
        NseHttp(tmp_path / "assets", min_interval=0.0, headers={"User-Agent": "PaperBull/1.0", "Accept": "*/*"}) as assets,
    ):
        yield JobDeps(http=http, clock=clock, assets=assets)
```

- [ ] **Step 3: Run to verify failure**

Run: `cd backend && uv run pytest tests/market_data/test_instrument_enrichment.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'paperbull.market_data.upstox'`.

- [ ] **Step 4: Parsers**

`backend/src/paperbull/market_data/upstox/__init__.py`: empty.

`backend/src/paperbull/market_data/upstox/instruments.py`:
```python
import gzip
import json
from dataclasses import dataclass
from typing import Any

UPSTOX_NSE_INSTRUMENTS_URL = "https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz"


@dataclass(frozen=True)
class UpstoxInstrument:
    isin: str
    instrument_key: str
    trading_symbol: str
    name: str
    short_name: str | None
    tick_size_paise: int
    lot_size: int | None
    exchange_token: str | None


@dataclass(frozen=True)
class UpstoxUniverse:
    equities: dict[str, UpstoxInstrument]
    indices: dict[str, str]


def parse_instruments(gzipped: bytes) -> UpstoxUniverse:
    rows: list[dict[str, Any]] = json.loads(gzip.decompress(gzipped))
    equities: dict[str, UpstoxInstrument] = {}
    indices: dict[str, str] = {}
    for row in rows:
        segment = row.get("segment")
        if segment == "NSE_EQ" and row.get("instrument_type") == "EQ":
            isin = str(row.get("isin") or "")
            if not isin:
                continue
            equities[isin] = UpstoxInstrument(
                isin=isin,
                instrument_key=str(row["instrument_key"]),
                trading_symbol=str(row["trading_symbol"]),
                name=str(row.get("name") or row["trading_symbol"]),
                short_name=str(row["short_name"]) if row.get("short_name") else None,
                tick_size_paise=int(float(row.get("tick_size") or 0)),
                lot_size=int(row["lot_size"]) if row.get("lot_size") is not None else None,
                exchange_token=str(row["exchange_token"]) if row.get("exchange_token") else None,
            )
        elif segment == "NSE_INDEX":
            indices[str(row["trading_symbol"]).upper()] = str(row["instrument_key"])
    return UpstoxUniverse(equities, indices)
```

`backend/src/paperbull/market_data/surveillance.py`:
```python
from dataclasses import dataclass
from typing import Any

ASM_URL = "https://www.nseindia.com/api/reportASM"
GSM_URL = "https://www.nseindia.com/api/reportGSM"


@dataclass(frozen=True)
class SurveillanceFlag:
    isin: str
    symbol: str
    stage: str


def _flag(row: dict[str, Any], stage: str) -> SurveillanceFlag | None:
    isin = str(row.get("isin") or "").strip()
    if not isin:
        return None
    return SurveillanceFlag(isin, str(row.get("symbol") or "").strip(), stage)


def parse_asm(payload: Any) -> list[SurveillanceFlag]:
    flags: list[SurveillanceFlag] = []
    if not isinstance(payload, dict):
        return flags
    for section in ("longterm", "shortterm"):
        block = payload.get(section) or {}
        for row in block.get("data", []) if isinstance(block, dict) else []:
            indicator = str(row.get("asmSurvIndicator") or "").strip() or "flagged"
            flag = _flag(row, f"ASM {indicator}")
            if flag is not None:
                flags.append(flag)
    return flags


def parse_gsm(payload: Any) -> list[SurveillanceFlag]:
    rows = payload.get("data", []) if isinstance(payload, dict) else payload
    flags: list[SurveillanceFlag] = []
    for row in rows if isinstance(rows, list) else []:
        stage = str(row.get("gsmStage") or "").strip() or "flagged"
        flag = _flag(row, f"GSM {stage}")
        if flag is not None:
            flags.append(flag)
    return flags
```

- [ ] **Step 5: Model, migration, service**

Add to `Instrument` in `backend/src/paperbull/market_data/instruments/models.py`:
```python
    upstox_key: Mapped[str | None] = mapped_column(String(64), nullable=True, unique=True)
    tick_size_paise: Mapped[int | None] = mapped_column(Integer, nullable=True)
    exchange_token: Mapped[str | None] = mapped_column(String(16), nullable=True)
    short_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_suspended: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    surveillance: Mapped[str | None] = mapped_column(String(32), nullable=True)
    surveillance_as_of: Mapped[date | None] = mapped_column(Date, nullable=True)
```
and the property:
```python
    @property
    def tick_size_rupees(self) -> Decimal | None:
        if self.tick_size_paise is None:
            return None
        return (Decimal(self.tick_size_paise) / Decimal(100)).quantize(Decimal("0.01"))
```

`backend/alembic/versions/0008_instrument_enrichment.py`:
```python
"""instrument enrichment

Revision ID: 0008
Revises: 0007
"""

import sqlalchemy as sa
from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("instruments", sa.Column("upstox_key", sa.String(64), nullable=True))
    op.add_column("instruments", sa.Column("tick_size_paise", sa.Integer(), nullable=True))
    op.add_column("instruments", sa.Column("exchange_token", sa.String(16), nullable=True))
    op.add_column("instruments", sa.Column("short_name", sa.Text(), nullable=True))
    op.add_column(
        "instruments",
        sa.Column("is_suspended", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column("instruments", sa.Column("surveillance", sa.String(32), nullable=True))
    op.add_column("instruments", sa.Column("surveillance_as_of", sa.Date(), nullable=True))
    op.create_unique_constraint("uq_instruments_upstox_key", "instruments", ["upstox_key"])


def downgrade() -> None:
    op.drop_constraint("uq_instruments_upstox_key", "instruments", type_="unique")
    for column in (
        "surveillance_as_of",
        "surveillance",
        "is_suspended",
        "short_name",
        "exchange_token",
        "tick_size_paise",
        "upstox_key",
    ):
        op.drop_column("instruments", column)
```

Add to `InstrumentsService` in `backend/src/paperbull/market_data/instruments/service.py`:
```python
    async def apply_upstox(self, universe: "UpstoxUniverse") -> int:
        now = self._clock.now()
        existing = await self.by_isins(list(universe.equities))
        matched = 0
        for isin, upstox in universe.equities.items():
            inst = existing.get(isin)
            if inst is None:
                continue
            matched += 1
            changed = False
            for field, value in (
                ("upstox_key", upstox.instrument_key),
                ("tick_size_paise", upstox.tick_size_paise),
                ("exchange_token", upstox.exchange_token),
                ("short_name", upstox.short_name),
            ):
                if getattr(inst, field) != value:
                    setattr(inst, field, value)
                    changed = True
            if inst.market_lot is None and upstox.lot_size is not None:
                inst.market_lot = upstox.lot_size
                changed = True
            if changed:
                inst.updated_at = now
        await self._db.flush()
        return matched

    async def apply_surveillance(
        self, flags: Sequence["SurveillanceFlag"], as_of: date
    ) -> tuple[int, int]:
        now = self._clock.now()
        by_isin = {flag.isin: flag for flag in flags}
        existing = await self.by_isins(list(by_isin))
        flagged = 0
        for isin, flag in by_isin.items():
            inst = existing.get(isin)
            if inst is None:
                continue
            flagged += 1
            inst.surveillance = flag.stage
            inst.surveillance_as_of = as_of
            inst.updated_at = now
        cleared = cast(
            "CursorResult[Any]",
            await self._db.execute(
                update(Instrument)
                .where(Instrument.surveillance.is_not(None), Instrument.isin.not_in(list(by_isin) or [""]))
                .values(surveillance=None, surveillance_as_of=None, updated_at=now)
            ),
        )
        await self._db.flush()
        return flagged, cleared.rowcount or 0
```
with imports `from paperbull.market_data.surveillance import SurveillanceFlag` and `from paperbull.market_data.upstox.instruments import UpstoxUniverse` (plain imports, not `TYPE_CHECKING` — they are cheap and keep the annotations concrete).

- [ ] **Step 6: Neutral-header HTTP client and `JobDeps.assets`**

In `backend/src/paperbull/market_data/nse/http.py`, accept optional headers:
```python
    def __init__(
        self,
        cache_dir: Path,
        *,
        min_interval: float = 0.5,
        max_attempts: int = 3,
        headers: Mapping[str, str] | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        ...
        self._headers = dict(headers) if headers is not None else dict(_HEADERS)
```
and use `headers=self._headers` when constructing the `httpx.AsyncClient` in `__aenter__` (add `from collections.abc import Mapping`).

In `backend/src/paperbull/market_data/jobs.py` extend `JobDeps`:
```python
@dataclass(frozen=True)
class JobDeps:
    http: NseHttp
    clock: Clock
    assets: NseHttp
```
Update the three construction sites to build the second client with neutral headers:
- `backend/src/paperbull/worker/runtime.py` and `backend/src/paperbull/market_data/backfill.py`: wrap both clients in one `async with`:
```python
        async with (
            NseHttp(settings.cache_dir, min_interval=settings.nse_min_interval_seconds) as http,
            NseHttp(
                settings.cache_dir / "assets",
                min_interval=settings.nse_min_interval_seconds,
                headers={"User-Agent": "PaperBull/1.0 (+market data sync)", "Accept": "*/*"},
            ) as assets,
        ):
            deps = JobDeps(http=http, clock=clock, assets=assets)
```
- `backend/tests/market_data/test_jobs.py`'s `deps` fixture: construct the same pair (reuse the shared `deps_with_assets` fixture from `tests/market_data/conftest.py` by renaming the local fixture usage, or build both clients inline).

- [ ] **Step 7: The job, task and schedule**

Add to `backend/src/paperbull/market_data/jobs.py`:
```python
async def sync_instrument_details(session: AsyncSession, deps: JobDeps, day: date) -> str:
    universe = parse_instruments(await deps.assets.get_bytes(UPSTOX_NSE_INSTRUMENTS_URL, cache=False))
    instruments = InstrumentsService(session, deps.clock)
    matched = await instruments.apply_upstox(universe)
    flags = parse_asm(await deps.http.get_json(ASM_URL)) + parse_gsm(await deps.http.get_json(GSM_URL))
    flagged, cleared = await instruments.apply_surveillance(flags, day)
    return f"upstox_matched={matched} flagged={flagged} cleared={cleared}"
```
with the matching imports. Register it in `backend/src/paperbull/worker/tasks.py` (`JOBS["instrument_details_sync"] = sync_instrument_details` plus a `paperbull.instrument_details_sync` task) and add the Beat entry:
```python
    "instrument-details-daily": {
        "task": "paperbull.instrument_details_sync",
        "schedule": crontab(minute=20, hour=8),
    },
```

- [ ] **Step 8: Expose the new fields on the API**

In `backend/src/paperbull/market_data/routes.py` add to `InstrumentOut`:
```python
    tick_size: Decimal | None
    surveillance: str | None
    is_suspended: bool
```
and build it explicitly in both endpoints (replacing `InstrumentOut.model_validate(inst)`) with a helper:
```python
def _instrument_out(inst: Instrument) -> InstrumentOut:
    return InstrumentOut(
        id=inst.id,
        isin=inst.isin,
        symbol=inst.symbol,
        name=inst.name,
        series=inst.series,
        is_sme=inst.is_sme,
        is_t2t=inst.is_t2t,
        in_equity_master=inst.in_equity_master,
        last_traded_on=inst.last_traded_on,
        tick_size=inst.tick_size_rupees,
        surveillance=inst.surveillance,
        is_suspended=inst.is_suspended,
    )
```
(import `Instrument`; update the existing exact-JSON assertions in `backend/tests/api/test_market_data_api.py` to include `"tick_size": null, "surveillance": null, "is_suspended": false` for the demo-seeded instrument.)

- [ ] **Step 9: Run tests and the gate**

Run: `cd backend && uv run pytest tests -v && uv run mypy && uv run ruff check . && uv run ruff format --check .` then `cd .. && make api-types`
Expected: all pass; `schema.ts` regenerates with the new fields.

- [ ] **Step 10: Commit**

```bash
git add backend frontend/src/api docs
git commit -m "feat(market_data): enrich instruments with Upstox keys, tick size and surveillance flags"
```

---

### Task 4: Source protocols and the circuit-breaking router

**Files:**
- Create: `backend/src/paperbull/market_data/sources/__init__.py`, `backend/src/paperbull/market_data/sources/protocols.py`, `backend/src/paperbull/market_data/sources/router.py`, `backend/src/paperbull/market_data/sources/nse_bhavcopy.py`, `backend/tests/market_data/test_source_router.py`
- Modify: `backend/src/paperbull/market_data/jobs.py` (EOD ingest goes through the router), `backend/src/paperbull/api/system_routes.py` (expose source health), `backend/tests/api/test_system_api.py`

**Interfaces:**
- Consumes: `NseHttp`, `NotPublished`, `parse_bhavcopy`, `Clock`, `JobDeps` (M1a/Task 3).
- Produces:
  - `sources/protocols.py`:
    - `@dataclass(frozen=True) class SourceStatus: capability: str; source: str; state: Literal["ready", "open"]; failures: int; last_error: str | None; opened_at: datetime | None`
    - `class SourceUnavailable(Exception)` — raise from an adapter that cannot serve right now (missing credentials, disabled); it counts as a failure but is not logged as an error.
    - `class BhavcopySource(Protocol)`: `name: str`; `async def daily_candles(self, day: date) -> ParsedBhavcopy`
    - `class LiveQuoteSource(Protocol)`: `name: str`; `mode: Literal["live", "delayed"]`; `async def quotes(self, instrument_ids: Sequence[int]) -> list[Quote]` — **instrument-id space, not broker keys**: every polling source (Upstox REST, yfinance, replay) is adapted to this one signature in Task 12, so the streamer never juggles key formats. (`Quote` arrives in Task 9; for this task the protocol module imports it lazily under `TYPE_CHECKING`.)
    - `class HistoricalSource(Protocol)`: `name: str`; `async def candles(self, upstox_key: str, interval: str, start: date, end: date) -> list[IntradayCandle]` (`IntradayCandle` defined here: `@dataclass(frozen=True) class IntradayCandle: ts: datetime; open: Decimal; high: Decimal; low: Decimal; close: Decimal; volume: int`)
  - `sources/router.py`: `class SourceRouter(Generic[S])` with `__init__(self, capability: str, sources: Sequence[S], clock: Clock, *, failure_threshold: int = 3, reset_after: timedelta = timedelta(seconds=60))`, `async def run(self, call: Callable[[S], Awaitable[T]]) -> tuple[str, T]` (returns the winning source's name), `def statuses(self) -> list[SourceStatus]`, `def mark_success(self, name: str) -> None`. Behaviour: try sources in order, skipping ones whose breaker is open and not yet due for a probe; a failure increments that source's counter and opens the breaker at the threshold; a success closes it; if every source fails, re-raise the **last** exception.
  - `sources/nse_bhavcopy.py`: `class NseBhavcopySource` (`name = "nse_bhavcopy"`) wrapping `http.get_bytes(bhavcopy_url(day), cache=True)` + `parse_bhavcopy`, translating `NotPublished` into `NotPublished` (unchanged — the caller decides skip vs fail).
  - `SystemStatusOut` gains `sources: list[SourceStatusOut]` (capability, source, state, failures, last_error), fed by a process-wide registry `paperbull.market_data.sources.router.registry() -> list[SourceStatus]` that routers register themselves with on construction.

- [ ] **Step 1: Write the failing tests**

`backend/tests/market_data/test_source_router.py`:
```python
from datetime import UTC, datetime, timedelta

import pytest

from paperbull.market_data.sources.protocols import SourceUnavailable
from paperbull.market_data.sources.router import SourceRouter
from paperbull.platform.clock import FakeClock


class FakeSource:
    def __init__(self, name: str, answers: list[str | Exception]) -> None:
        self.name = name
        self.answers = answers
        self.calls = 0

    async def fetch(self) -> str:
        self.calls += 1
        answer = self.answers[min(self.calls - 1, len(self.answers) - 1)]
        if isinstance(answer, Exception):
            raise answer
        return answer


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(datetime(2026, 9, 19, 4, 0, tzinfo=UTC))


async def test_first_healthy_source_wins(clock: FakeClock) -> None:
    primary, backup = FakeSource("a", ["A"]), FakeSource("b", ["B"])
    router = SourceRouter("quotes", [primary, backup], clock)
    assert await router.run(lambda s: s.fetch()) == ("a", "A")
    assert backup.calls == 0


async def test_falls_through_and_opens_the_breaker(clock: FakeClock) -> None:
    primary = FakeSource("a", [RuntimeError("boom")])
    backup = FakeSource("b", ["B"])
    router = SourceRouter("quotes", [primary, backup], clock, failure_threshold=2)
    assert await router.run(lambda s: s.fetch()) == ("b", "B")
    assert await router.run(lambda s: s.fetch()) == ("b", "B")
    assert primary.calls == 2
    assert [s.state for s in router.statuses()] == ["open", "ready"]

    await router.run(lambda s: s.fetch())
    assert primary.calls == 2  # skipped while the breaker is open


async def test_breaker_probes_again_after_the_reset_window(clock: FakeClock) -> None:
    primary = FakeSource("a", [RuntimeError("boom"), "A"])
    backup = FakeSource("b", ["B"])
    router = SourceRouter("quotes", [primary, backup], clock, failure_threshold=1,
                          reset_after=timedelta(seconds=60))
    await router.run(lambda s: s.fetch())
    clock.advance(timedelta(seconds=61))
    assert await router.run(lambda s: s.fetch()) == ("a", "A")
    assert [s.state for s in router.statuses()] == ["ready", "ready"]


async def test_unavailable_source_counts_as_failure_without_error_text(clock: FakeClock) -> None:
    primary = FakeSource("a", [SourceUnavailable("no token")])
    backup = FakeSource("b", ["B"])
    router = SourceRouter("quotes", [primary, backup], clock)
    assert await router.run(lambda s: s.fetch()) == ("b", "B")
    assert router.statuses()[0].last_error == "unavailable: no token"


async def test_last_error_is_raised_when_every_source_fails(clock: FakeClock) -> None:
    router = SourceRouter(
        "quotes",
        [FakeSource("a", [RuntimeError("first")]), FakeSource("b", [ValueError("second")])],
        clock,
    )
    with pytest.raises(ValueError, match="second"):
        await router.run(lambda s: s.fetch())
```

Append to `backend/tests/api/test_system_api.py`:
```python
async def test_system_status_lists_source_health(api: ApiHarness) -> None:
    await signup(api.client, "a@example.com")
    body = (await api.client.get("/api/v1/system/status")).json()
    assert isinstance(body["sources"], list)
    assert all({"capability", "source", "state"} <= set(entry) for entry in body["sources"])
```

- [ ] **Step 2: Run to verify failure**

Run: `cd backend && uv run pytest tests/market_data/test_source_router.py tests/api/test_system_api.py -v`
Expected: FAIL — `paperbull.market_data.sources` missing; `sources` key absent from the status payload.

- [ ] **Step 3: Protocols**

`backend/src/paperbull/market_data/sources/__init__.py`: empty.

`backend/src/paperbull/market_data/sources/protocols.py`:
```python
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Literal, Protocol

from paperbull.market_data.nse.parsers import ParsedBhavcopy

if TYPE_CHECKING:  # Quote lands in Task 9; quoting the annotation keeps this module import-cycle free
    from paperbull.market_data.live.store import Quote


class SourceUnavailable(Exception):
    pass


@dataclass(frozen=True)
class SourceStatus:
    capability: str
    source: str
    state: Literal["ready", "open"]
    failures: int
    last_error: str | None
    opened_at: datetime | None


@dataclass(frozen=True)
class IntradayCandle:
    ts: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int


class BhavcopySource(Protocol):
    name: str

    async def daily_candles(self, day: date) -> ParsedBhavcopy: ...


class LiveQuoteSource(Protocol):
    name: str
    mode: Literal["live", "delayed"]

    async def quotes(self, instrument_ids: Sequence[int]) -> "list[Quote]": ...


class HistoricalSource(Protocol):
    name: str

    async def candles(
        self, upstox_key: str, interval: str, start: date, end: date
    ) -> list[IntradayCandle]: ...
```

- [ ] **Step 4: Router with breakers and a process registry**

`backend/src/paperbull/market_data/sources/router.py`:
```python
import logging
import weakref
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Protocol, TypeVar

from paperbull.market_data.sources.protocols import SourceStatus, SourceUnavailable
from paperbull.platform.clock import Clock

log = logging.getLogger("paperbull.sources")

# Weak, so a short-lived router (one EOD job run) disappears from /system/status
# when it is garbage-collected; the long-lived streamer router stays visible.
_REGISTRY: "weakref.WeakSet[SourceRouter[Any]]" = weakref.WeakSet()


class _Named(Protocol):
    name: str


S = TypeVar("S", bound=_Named)
T = TypeVar("T")


@dataclass
class _Breaker:
    failures: int = 0
    opened_at: datetime | None = None
    last_error: str | None = None


@dataclass(eq=False)
class SourceRouter[S: _Named]:
    capability: str
    sources: Sequence[S]
    clock: Clock
    failure_threshold: int = 3
    reset_after: timedelta = timedelta(seconds=60)
    _breakers: dict[str, _Breaker] = field(default_factory=dict, init=False)

    def __post_init__(self) -> None:
        self._breakers = {source.name: _Breaker() for source in self.sources}
        _REGISTRY.add(self)

    def _ready(self, name: str) -> bool:
        breaker = self._breakers[name]
        if breaker.opened_at is None:
            return True
        return self.clock.now() - breaker.opened_at >= self.reset_after

    def mark_success(self, name: str) -> None:
        self._breakers[name] = _Breaker()

    def _mark_failure(self, name: str, error: str) -> None:
        breaker = self._breakers[name]
        breaker.failures += 1
        breaker.last_error = error
        if breaker.failures >= self.failure_threshold:
            breaker.opened_at = self.clock.now()

    async def run(self, call: Callable[[S], Awaitable[T]]) -> tuple[str, T]:
        last: Exception | None = None
        for source in self.sources:
            if not self._ready(source.name):
                continue
            try:
                result = await call(source)
            except SourceUnavailable as exc:
                self._mark_failure(source.name, f"unavailable: {exc}")
                last = exc
            except Exception as exc:
                self._mark_failure(source.name, f"{type(exc).__name__}: {exc}")
                log.warning(
                    "source failed",
                    extra={"capability": self.capability, "source": source.name},
                )
                last = exc
            else:
                self.mark_success(source.name)
                return source.name, result
        if last is None:
            raise RuntimeError(f"no sources configured for {self.capability}")
        raise last

    def statuses(self) -> list[SourceStatus]:
        out: list[SourceStatus] = []
        for source in self.sources:
            breaker = self._breakers[source.name]
            open_now = breaker.opened_at is not None and not self._ready(source.name)
            out.append(
                SourceStatus(
                    capability=self.capability,
                    source=source.name,
                    state="open" if open_now else "ready",
                    failures=breaker.failures,
                    last_error=breaker.last_error,
                    opened_at=breaker.opened_at,
                )
            )
        return out


def registry() -> list[SourceStatus]:
    return sorted(
        (status for router in list(_REGISTRY) for status in router.statuses()),
        key=lambda status: (status.capability, status.source),
    )
```
(A `WeakSet` needs its members hashable: keep `SourceRouter` a normal `dataclass` with `eq=False` so identity hashing applies — add `eq=False` to the decorator.)
If the generic `dataclass` + PEP 695 syntax fights mypy, fall back to a plain class with an explicit `__init__` and `Generic[S]` — keep the public surface identical and note the change.

- [ ] **Step 5: NSE bhavcopy source and EOD wiring**

`backend/src/paperbull/market_data/sources/nse_bhavcopy.py`:
```python
from datetime import date

from paperbull.market_data.nse.http import NseHttp
from paperbull.market_data.nse.parsers import ParsedBhavcopy, parse_bhavcopy
from paperbull.market_data.nse.urls import bhavcopy_url


class NseBhavcopySource:
    name = "nse_bhavcopy"

    def __init__(self, http: NseHttp) -> None:
        self._http = http

    async def daily_candles(self, day: date) -> ParsedBhavcopy:
        return parse_bhavcopy(day, await self._http.get_bytes(bhavcopy_url(day), cache=True))
```

In `backend/src/paperbull/market_data/jobs.py::_ingest`, replace the direct fetch/parse pair with the router:
```python
    router: SourceRouter[BhavcopySource] = SourceRouter(
        "daily_candles", [NseBhavcopySource(deps.http)], deps.clock
    )
    try:
        source_name, parsed = await router.run(lambda source: source.daily_candles(day))
    except NotPublished:
        if missing_is_skip:
            raise SkipJob(f"no bhavcopy published for {day}") from None
        raise
```
and include the winner in the detail string: `f"{result.summary()} delivery_rows={len(delivery)} source={source_name}"`. Update the exact-string assertions in `backend/tests/market_data/test_jobs.py` (`… delivery_rows=4 source=nse_bhavcopy`) and in `backend/tests/market_data/test_backfill_and_demo.py` if they assert full detail strings.

- [ ] **Step 6: Surface source health on `/system/status`**

In `backend/src/paperbull/api/system_routes.py` add:
```python
class SourceStatusOut(BaseModel):
    capability: str
    source: str
    state: str
    failures: int
    last_error: str | None
```
add `sources: list[SourceStatusOut]` to `SystemStatusOut`, and fill it from `registry()`:
```python
        sources=[
            SourceStatusOut(
                capability=s.capability,
                source=s.source,
                state=s.state,
                failures=s.failures,
                last_error=s.last_error,
            )
            for s in registry()
        ],
```

- [ ] **Step 7: Run tests and regenerate types**

Run: `cd backend && uv run pytest tests -v && uv run mypy && uv run ruff check . && uv run ruff format --check . && cd .. && make api-types`
Expected: all pass.

- [ ] **Step 8: Commit**

```bash
git add backend frontend/src/api
git commit -m "feat(market_data): add source protocols and a circuit-breaking router"
```

---

### Task 5: Upstox REST client — LTP quotes and historical candles

**Files:**
- Create: `backend/src/paperbull/market_data/upstox/client.py`, `backend/tests/market_data/test_upstox_client.py`
- Modify: `backend/src/paperbull/config.py`, `.env.example`, `docker-compose.yml`

**Interfaces:**
- Consumes: `SourceUnavailable`, `IntradayCandle` (Task 4).
- Produces:
  - `Settings.upstox_access_token: str = ""`, `Settings.upstox_base_url: str = "https://api.upstox.com"`, property `upstox_enabled: bool` (token non-empty), `Settings.upstox_token_expires_on: date | None = None` (used only for the expiry banner).
  - `paperbull.market_data.upstox.client`:
    - `@dataclass(frozen=True) class UpstoxQuote: instrument_key: str; last_price: Decimal; close_price: Decimal | None; volume: int | None`
    - `class UpstoxError(Exception)`
    - `class UpstoxClient` async context manager: `UpstoxClient(token: str, *, base_url: str = "https://api.upstox.com", max_keys_per_request: int = 500, sleep=asyncio.sleep)`; `property enabled: bool`; `async def ltp(self, keys: Sequence[str]) -> dict[str, UpstoxQuote]` → `GET {base}/v3/market-quote/ltp?instrument_key=a,b` in batches, results keyed by **`instrument_token` from the response body** (the response's own dict keys use a different spelling such as `NSE_EQ:RELIANCE`); `async def candles(self, upstox_key: str, interval: str, start: date, end: date) -> list[IntradayCandle]` → `GET {base}/v3/historical-candle/{key}/{unit}/{n}/{to}/{from}` where `interval` is `"1m"` → `("minutes", 1)`, `"1d"` → `("days", 1)`; candle rows arrive newest-first as `[ts, open, high, low, close, volume, oi]` and are returned oldest-first as `IntradayCandle`.
    - Every method raises `SourceUnavailable("upstox token not configured")` when the token is empty; HTTP 401/403 raise `UpstoxError` with the body's `errors[0].message` when present.

- [ ] **Step 1: Write the failing tests**

`backend/tests/market_data/test_upstox_client.py`:
```python
from datetime import UTC, date, datetime
from decimal import Decimal

import httpx
import pytest
import respx

from paperbull.market_data.sources.protocols import SourceUnavailable
from paperbull.market_data.upstox.client import UpstoxClient, UpstoxError

BASE = "https://api.upstox.com"
RELIANCE = "NSE_EQ|INE002A01018"
INFY = "NSE_EQ|INE009A01021"


async def test_disabled_client_reports_unavailable() -> None:
    async with UpstoxClient("") as client:
        assert client.enabled is False
        with pytest.raises(SourceUnavailable, match="token"):
            await client.ltp([RELIANCE])


@respx.mock
async def test_ltp_batches_and_keys_by_instrument_token() -> None:
    route = respx.get(f"{BASE}/v3/market-quote/ltp").mock(
        return_value=httpx.Response(
            200,
            json={
                "status": "success",
                "data": {
                    "NSE_EQ:RELIANCE": {
                        "last_price": 1257.5,
                        "instrument_token": RELIANCE,
                        "ltq": 12,
                        "volume": 8777736,
                        "cp": 1274.0,
                    },
                    "NSE_EQ:INFY": {
                        "last_price": 1037.7,
                        "instrument_token": INFY,
                        "ltq": 3,
                        "volume": 6168088,
                        "cp": 1036.5,
                    },
                },
            },
        )
    )
    async with UpstoxClient("token") as client:
        quotes = await client.ltp([RELIANCE, INFY])
    assert set(quotes) == {RELIANCE, INFY}
    assert quotes[RELIANCE].last_price == Decimal("1257.5")
    assert quotes[RELIANCE].close_price == Decimal("1274.0")
    assert quotes[RELIANCE].volume == 8777736
    sent = route.calls[0].request
    assert sent.url.params["instrument_key"] == f"{RELIANCE},{INFY}"
    assert sent.headers["Authorization"] == "Bearer token"
    assert sent.headers["Accept"] == "application/json"


@respx.mock
async def test_ltp_splits_large_requests() -> None:
    route = respx.get(f"{BASE}/v3/market-quote/ltp").mock(
        return_value=httpx.Response(200, json={"status": "success", "data": {}})
    )
    async with UpstoxClient("token", max_keys_per_request=2) as client:
        await client.ltp([RELIANCE, INFY, "NSE_EQ|INE748C01038"])
    assert route.call_count == 2


@respx.mock
async def test_candles_are_returned_oldest_first() -> None:
    respx.get(
        f"{BASE}/v3/historical-candle/{RELIANCE}/minutes/1/2026-09-11/2026-09-11"
    ).mock(
        return_value=httpx.Response(
            200,
            json={
                "status": "success",
                "data": {
                    "candles": [
                        ["2026-09-11T15:29:00+05:30", 1258.0, 1258.5, 1257.0, 1257.5, 12000, 0],
                        ["2026-09-11T09:15:00+05:30", 1267.0, 1267.4, 1265.0, 1266.0, 30000, 0],
                    ]
                },
            },
        )
    )
    async with UpstoxClient("token") as client:
        candles = await client.candles(RELIANCE, "1m", date(2026, 9, 11), date(2026, 9, 11))
    assert [c.ts for c in candles] == [
        datetime(2026, 9, 11, 3, 45, tzinfo=UTC),
        datetime(2026, 9, 11, 9, 59, tzinfo=UTC),
    ]
    assert candles[0].open == Decimal("1267.0") and candles[0].volume == 30000
    assert candles[-1].close == Decimal("1257.5")


@respx.mock
async def test_auth_failure_raises_upstox_error() -> None:
    respx.get(f"{BASE}/v3/market-quote/ltp").mock(
        return_value=httpx.Response(
            401, json={"status": "error", "errors": [{"message": "Invalid token", "errorCode": "UDAPI100050"}]}
        )
    )
    async with UpstoxClient("token") as client:
        with pytest.raises(UpstoxError, match="Invalid token"):
            await client.ltp([RELIANCE])
```

- [ ] **Step 2: Run to verify failure**

Run: `cd backend && uv run pytest tests/market_data/test_upstox_client.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'paperbull.market_data.upstox.client'`.

- [ ] **Step 3: Settings**

Add to `Settings` in `backend/src/paperbull/config.py`:
```python
    upstox_access_token: str = ""
    upstox_base_url: str = "https://api.upstox.com"
    upstox_token_expires_on: date | None = None
```
and the property:
```python
    @property
    def upstox_enabled(self) -> bool:
        return bool(self.upstox_access_token)
```
(import `from datetime import date`). Add to `.env.example`:
```dotenv
# Upstox Analytics Token (read-only, 1-year validity). Leave empty to run without live prices.
PAPERBULL_UPSTOX_ACCESS_TOKEN=
# Optional: when the token expires, for the in-app reminder banner (YYYY-MM-DD)
PAPERBULL_UPSTOX_TOKEN_EXPIRES_ON=
```
and pass `PAPERBULL_UPSTOX_ACCESS_TOKEN: ${PAPERBULL_UPSTOX_ACCESS_TOKEN:-}` plus `PAPERBULL_UPSTOX_TOKEN_EXPIRES_ON: ${PAPERBULL_UPSTOX_TOKEN_EXPIRES_ON:-}` to the `api`, `worker` and (Task 12) `streamer` services in `docker-compose.yml`.

- [ ] **Step 4: Implement the client**

`backend/src/paperbull/market_data/upstox/client.py`:
```python
import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from itertools import batched
from types import TracebackType
from typing import Any, Self

import httpx

from paperbull.market_data.sources.protocols import IntradayCandle, SourceUnavailable

_UNITS: dict[str, tuple[str, int]] = {"1m": ("minutes", 1), "1d": ("days", 1)}


class UpstoxError(Exception):
    pass


@dataclass(frozen=True)
class UpstoxQuote:
    instrument_key: str
    last_price: Decimal
    close_price: Decimal | None
    volume: int | None


def _decimal(value: Any) -> Decimal:
    return Decimal(str(value))


def _message(payload: Any) -> str:
    errors = payload.get("errors") if isinstance(payload, dict) else None
    if isinstance(errors, list) and errors and isinstance(errors[0], dict):
        return str(errors[0].get("message") or errors[0])
    return "upstox request failed"


class UpstoxClient:
    def __init__(
        self,
        token: str,
        *,
        base_url: str = "https://api.upstox.com",
        max_keys_per_request: int = 500,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._token = token
        self._base_url = base_url.rstrip("/")
        self._max_keys = max_keys_per_request
        self._sleep = sleep
        self._client: httpx.AsyncClient | None = None

    @property
    def enabled(self) -> bool:
        return bool(self._token)

    async def __aenter__(self) -> Self:
        self._client = httpx.AsyncClient(
            timeout=15.0,
            headers={
                "Authorization": f"Bearer {self._token}",
                "Accept": "application/json",
            },
        )
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if self._client is not None:
            await self._client.aclose()

    async def _get(self, path: str, params: dict[str, str] | None = None) -> Any:
        if not self.enabled:
            raise SourceUnavailable("upstox token not configured")
        assert self._client is not None, "use UpstoxClient as an async context manager"
        response = await self._client.get(f"{self._base_url}{path}", params=params)
        if response.status_code in (401, 403):
            raise UpstoxError(_message(response.json()))
        if response.status_code == 429:
            raise UpstoxError("upstox rate limit reached")
        response.raise_for_status()
        payload = response.json()
        if isinstance(payload, dict) and payload.get("status") == "error":
            raise UpstoxError(_message(payload))
        return payload

    async def ltp(self, keys: Sequence[str]) -> dict[str, UpstoxQuote]:
        if not self.enabled:
            raise SourceUnavailable("upstox token not configured")
        quotes: dict[str, UpstoxQuote] = {}
        for chunk in batched(keys, self._max_keys):
            payload = await self._get(
                "/v3/market-quote/ltp", {"instrument_key": ",".join(chunk)}
            )
            data = payload.get("data", {}) if isinstance(payload, dict) else {}
            for entry in data.values():
                key = str(entry.get("instrument_token") or "")
                if not key:
                    continue
                quotes[key] = UpstoxQuote(
                    instrument_key=key,
                    last_price=_decimal(entry["last_price"]),
                    close_price=_decimal(entry["cp"]) if entry.get("cp") is not None else None,
                    volume=int(entry["volume"]) if entry.get("volume") is not None else None,
                )
        return quotes

    async def candles(
        self, upstox_key: str, interval: str, start: date, end: date
    ) -> list[IntradayCandle]:
        unit, size = _UNITS[interval]
        payload = await self._get(
            f"/v3/historical-candle/{upstox_key}/{unit}/{size}/{end:%Y-%m-%d}/{start:%Y-%m-%d}"
        )
        rows = payload.get("data", {}).get("candles", []) if isinstance(payload, dict) else []
        candles = [
            IntradayCandle(
                ts=datetime.fromisoformat(str(row[0])).astimezone(UTC),
                open=_decimal(row[1]),
                high=_decimal(row[2]),
                low=_decimal(row[3]),
                close=_decimal(row[4]),
                volume=int(row[5]),
            )
            for row in rows
        ]
        return sorted(candles, key=lambda candle: candle.ts)
```

- [ ] **Step 5: Run tests**

Run: `cd backend && uv run pytest tests/market_data/test_upstox_client.py -v && uv run mypy && uv run ruff check . && uv run ruff format --check .`
Expected: 5 passed; mypy/ruff clean.

- [ ] **Step 6: Commit**

```bash
git add backend/src/paperbull/market_data/upstox/client.py backend/src/paperbull/config.py backend/tests/market_data/test_upstox_client.py .env.example docker-compose.yml
git commit -m "feat(market_data): add Upstox REST client for quotes and historical candles"
```

---

### Task 6: yfinance fallback adapter (delayed quotes and daily history)

**Files:**
- Create: `backend/src/paperbull/market_data/yf/__init__.py`, `backend/src/paperbull/market_data/yf/adapter.py`, `backend/tests/market_data/test_yfinance_adapter.py`
- Modify: `backend/pyproject.toml` + `backend/uv.lock` (add `yfinance>=1.7`)

**Interfaces:**
- Consumes: `IntradayCandle`, `SourceUnavailable` (Task 4).
- Produces:
  - `paperbull.market_data.yf.adapter`:
    - `def yahoo_symbol(symbol: str, series: str) -> str` — NSE symbols map to `"<SYMBOL>.NS"`; symbols containing characters Yahoo rejects (anything outside `A-Z0-9&-`) raise `SourceUnavailable`.
    - `@dataclass(frozen=True) class DelayedQuote: symbol: str; last_price: Decimal; close_price: Decimal | None; as_of: datetime`
    - `class YFinanceAdapter`: `YFinanceAdapter(*, download: Callable[..., Any] | None = None, clock: Clock)`; `name = "yfinance"`; `mode = "delayed"`; `async def quotes_for_symbols(self, symbols: Sequence[str]) -> dict[str, DelayedQuote]` (runs the blocking yfinance call in `asyncio.to_thread`); `async def daily_candles(self, symbol: str, start: date, end: date) -> list[IntradayCandle]`.
    - The adapter never imports `yfinance` at module import time — it imports inside the worker function so the dependency stays optional and tests can inject a fake `download`.

- [ ] **Step 1: Add the dependency**

Run: `cd backend && uv add "yfinance>=1.7"`

- [ ] **Step 2: Write the failing tests**

`backend/tests/market_data/test_yfinance_adapter.py`:
```python
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest

from paperbull.market_data.sources.protocols import SourceUnavailable
from paperbull.market_data.yf.adapter import YFinanceAdapter, yahoo_symbol
from paperbull.platform.clock import FakeClock

CLOCK = FakeClock(datetime(2026, 9, 11, 9, 0, tzinfo=UTC))


def test_yahoo_symbol_mapping() -> None:
    assert yahoo_symbol("RELIANCE", "EQ") == "RELIANCE.NS"
    assert yahoo_symbol("M&M", "EQ") == "M&M.NS"
    with pytest.raises(SourceUnavailable):
        yahoo_symbol("BAD SYMBOL!", "EQ")


class FakeDownload:
    """Stands in for yfinance.download: returns rows keyed by symbol."""

    def __init__(self, rows: dict[str, list[tuple[str, float, float, float, float, int]]]) -> None:
        self.rows = rows
        self.calls: list[dict[str, Any]] = []

    def __call__(self, tickers: Any, **kwargs: Any) -> Any:
        self.calls.append({"tickers": tickers, **kwargs})
        return self.rows


async def test_quotes_use_the_last_row_per_symbol() -> None:
    download = FakeDownload(
        {
            "RELIANCE.NS": [
                ("2026-09-11T09:15:00+05:30", 1267.0, 1267.4, 1265.0, 1266.0, 30000),
                ("2026-09-11T09:20:00+05:30", 1266.0, 1266.5, 1260.0, 1261.25, 12000),
            ]
        }
    )
    adapter = YFinanceAdapter(download=download, clock=CLOCK)
    quotes = await adapter.quotes_for_symbols(["RELIANCE.NS"])
    assert quotes["RELIANCE.NS"].last_price == Decimal("1261.25")
    assert quotes["RELIANCE.NS"].as_of == datetime(2026, 9, 11, 3, 50, tzinfo=UTC)
    assert adapter.mode == "delayed" and adapter.name == "yfinance"


async def test_daily_candles_are_oldest_first() -> None:
    download = FakeDownload(
        {
            "INFY.NS": [
                ("2026-09-10", 1039.6, 1046.6, 1027.3, 1036.5, 8998529),
                ("2026-09-11", 1032.0, 1047.3, 1029.7, 1037.7, 6168088),
            ]
        }
    )
    adapter = YFinanceAdapter(download=download, clock=CLOCK)
    candles = await adapter.daily_candles("INFY.NS", date(2026, 9, 10), date(2026, 9, 11))
    assert [c.close for c in candles] == [Decimal("1036.5"), Decimal("1037.7")]
    assert candles[0].ts == datetime(2026, 9, 10, 0, 0, tzinfo=UTC)


async def test_empty_response_is_not_an_error() -> None:
    adapter = YFinanceAdapter(download=FakeDownload({}), clock=CLOCK)
    assert await adapter.quotes_for_symbols(["RELIANCE.NS"]) == {}
```

- [ ] **Step 3: Run to verify failure**

Run: `cd backend && uv run pytest tests/market_data/test_yfinance_adapter.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'paperbull.market_data.yf'`.

- [ ] **Step 4: Implement the adapter**

`backend/src/paperbull/market_data/yf/__init__.py`: empty.

`backend/src/paperbull/market_data/yf/adapter.py`:
```python
import asyncio
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, Literal

from paperbull.market_data.sources.protocols import IntradayCandle, SourceUnavailable
from paperbull.platform.clock import Clock

_SAFE_SYMBOL = re.compile(r"^[A-Z0-9&-]{1,20}$")
Row = tuple[str, float, float, float, float, int]


@dataclass(frozen=True)
class DelayedQuote:
    symbol: str
    last_price: Decimal
    close_price: Decimal | None
    as_of: datetime


def yahoo_symbol(symbol: str, series: str) -> str:
    if not _SAFE_SYMBOL.match(symbol):
        raise SourceUnavailable(f"symbol not usable on yfinance: {symbol!r}")
    return f"{symbol}.NS"


def _ts(raw: str) -> datetime:
    parsed = datetime.fromisoformat(raw)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _decimal(value: float) -> Decimal:
    return Decimal(str(value))


class YFinanceAdapter:
    name = "yfinance"
    mode: Literal["delayed"] = "delayed"

    def __init__(self, *, clock: Clock, download: Callable[..., Any] | None = None) -> None:
        self._clock = clock
        self._download = download

    def _rows(self, tickers: Sequence[str], **kwargs: Any) -> dict[str, list[Row]]:
        download = self._download
        if download is None:  # pragma: no cover - exercised only with the real library
            from paperbull.market_data.yf.live import download_rows

            download = download_rows
        result = download(list(tickers), **kwargs)
        return result if isinstance(result, dict) else {}

    async def quotes_for_symbols(self, symbols: Sequence[str]) -> dict[str, DelayedQuote]:
        rows = await asyncio.to_thread(self._rows, symbols, period="1d", interval="5m")
        quotes: dict[str, DelayedQuote] = {}
        for symbol, candles in rows.items():
            if not candles:
                continue
            ts, _open, _high, _low, close, _volume = candles[-1]
            first_close = candles[0][4]
            quotes[symbol] = DelayedQuote(
                symbol=symbol,
                last_price=_decimal(close),
                close_price=_decimal(first_close),
                as_of=_ts(ts),
            )
        return quotes

    async def daily_candles(self, symbol: str, start: date, end: date) -> list[IntradayCandle]:
        rows = await asyncio.to_thread(
            self._rows, [symbol], start=start.isoformat(), end=end.isoformat(), interval="1d"
        )
        candles = [
            IntradayCandle(
                ts=_ts(ts),
                open=_decimal(open_),
                high=_decimal(high),
                low=_decimal(low),
                close=_decimal(close),
                volume=int(volume),
            )
            for ts, open_, high, low, close, volume in rows.get(symbol, [])
        ]
        return sorted(candles, key=lambda candle: candle.ts)
```

`backend/src/paperbull/market_data/yf/live.py` — the only module that touches the real library:
```python
from typing import Any

Row = tuple[str, float, float, float, float, int]


def download_rows(tickers: list[str], **kwargs: Any) -> dict[str, list[Row]]:
    import yfinance  # imported lazily: the dependency is optional at runtime

    frame = yfinance.download(
        tickers=tickers, group_by="ticker", progress=False, auto_adjust=False, **kwargs
    )
    if frame is None or frame.empty:
        return {}
    rows: dict[str, list[Row]] = {}
    for ticker in tickers:
        part = frame[ticker] if len(tickers) > 1 else frame
        rows[ticker] = [
            (
                index.isoformat(),
                float(record["Open"]),
                float(record["High"]),
                float(record["Low"]),
                float(record["Close"]),
                int(record["Volume"]),
            )
            for index, record in part.dropna().iterrows()
        ]
    return rows
```
Add `[[tool.mypy.overrides]] module = ["yfinance.*"]` with `ignore_missing_imports = true` to `backend/pyproject.toml`.

- [ ] **Step 5: Run tests**

Run: `cd backend && uv run pytest tests/market_data/test_yfinance_adapter.py -v && uv run mypy && uv run ruff check . && uv run ruff format --check .`
Expected: 4 passed; mypy/ruff clean.

- [ ] **Step 6: One live sanity check (network, optional)**

Run: `cd backend && uv run python -c "
from paperbull.market_data.yf.live import download_rows
rows = download_rows(['RELIANCE.NS'], period='5d', interval='1d')
print(len(rows['RELIANCE.NS']), rows['RELIANCE.NS'][-1])"`
Expected: about 5 rows with a recent date. If the network or Yahoo is unavailable, note it in the report — the unit tests are the gate.

- [ ] **Step 7: Commit**

```bash
git add backend/pyproject.toml backend/uv.lock backend/src/paperbull/market_data/yf backend/tests/market_data/test_yfinance_adapter.py
git commit -m "feat(market_data): add yfinance delayed-quote and daily-history adapter"
```

---

### Task 7: Upstox feed protobuf decoding

**Files:**
- Create: `backend/data/upstox/MarketDataFeed.proto`, `backend/src/paperbull/market_data/upstox/feed_pb2.py` (generated, committed), `backend/src/paperbull/market_data/upstox/feed_decode.py`, `backend/src/paperbull/market_data/live/__init__.py`, `backend/src/paperbull/market_data/live/ticks.py`, `backend/tests/market_data/test_feed_decode.py`
- Modify: `backend/pyproject.toml` + `backend/uv.lock` (add `protobuf>=7.36`, dev `grpcio-tools>=1.84`), `Makefile` (`proto` target)

**Interfaces:**
- Produces:
  - `paperbull.market_data.live.ticks`: `@dataclass(frozen=True) class Tick: upstox_key: str; last_price: Decimal; close_price: Decimal | None; volume: int | None; ts: datetime; source: str` and `Mode = Literal["live", "delayed"]`.
  - `paperbull.market_data.upstox.feed_decode`: `decode_feed(payload: bytes, *, source: str) -> FeedMessage` where `@dataclass(frozen=True) class FeedMessage: kind: Literal["initial", "live", "market_info"]; ticks: list[Tick]; market_open: bool | None` — `market_open` is `True` when `marketInfo.segmentStatus["NSE_EQ"] == NORMAL_OPEN`, `False` for any other explicit status, `None` when the message carries no market info. `LTPC.ltt` is epoch milliseconds → tick `ts` in UTC; `cp` is the previous close; full-feed messages take `fullFeed.marketFF.ltpc` (and `indexFF.ltpc` for indices) plus `fullFeed.marketFF.vtt` as volume.
  - `make proto` regenerates `feed_pb2.py` from the committed `.proto`.

- [ ] **Step 1: Commit the upstream schema and generate the module**

Save the official schema (already fetched during planning; re-download if missing) to `backend/data/upstox/MarketDataFeed.proto`:
```bash
curl -fsS https://assets.upstox.com/feed/market-data-feed/v3/MarketDataFeed.proto \
  -o backend/data/upstox/MarketDataFeed.proto
```
It defines `LTPC{ltp,ltt,ltq,cp,iep}`, `MarketLevel`, `MarketOHLC`, `Quote`, `OptionGreeks`, `OHLC`, `enum Type{initial_feed,live_feed,market_info}`, `MarketFullFeed{ltpc,marketLevel,optionGreeks,marketOHLC,atp,vtt,…}`, `IndexFullFeed{ltpc,marketOHLC}`, `FullFeed{marketFF|indexFF}`, `FirstLevelWithGreeks`, `Feed{ltpc|fullFeed|firstLevelWithGreeks, requestMode}`, `enum RequestMode{ltpc,full_d5,option_greeks,full_d30}`, `enum MarketStatus{…NORMAL_OPEN…}`, `StatusInfo`, `MarketInfo{segmentStatus,…}`, `FeedResponse{type,feeds,currentTs,marketInfo}`.

Add the dependencies and a Make target:
```bash
cd backend && uv add "protobuf>=7.36" && uv add --dev "grpcio-tools>=1.84"
```
`Makefile` (add to `.PHONY`):
```makefile
proto:
	cd backend && uv run python -m grpc_tools.protoc -I data/upstox \
	  --python_out=src/paperbull/market_data/upstox \
	  --pyi_out=src/paperbull/market_data/upstox \
	  data/upstox/MarketDataFeed.proto
	cd backend && mv src/paperbull/market_data/upstox/MarketDataFeed_pb2.py src/paperbull/market_data/upstox/feed_pb2.py
	cd backend && mv src/paperbull/market_data/upstox/MarketDataFeed_pb2.pyi src/paperbull/market_data/upstox/feed_pb2.pyi
```
Run `make proto` and commit the generated `feed_pb2.py` + `feed_pb2.pyi`. Add to `backend/pyproject.toml`:
```toml
[[tool.mypy.overrides]]
module = ["paperbull.market_data.upstox.feed_pb2"]
ignore_errors = true
```
and to `[tool.ruff]`: `extend-exclude = ["src/paperbull/market_data/upstox/feed_pb2.py", "src/paperbull/market_data/upstox/feed_pb2.pyi"]`.

- [ ] **Step 2: Write the failing tests**

`backend/tests/market_data/test_feed_decode.py`:
```python
from datetime import UTC, datetime
from decimal import Decimal

from paperbull.market_data.upstox import feed_pb2
from paperbull.market_data.upstox.feed_decode import decode_feed

RELIANCE = "NSE_EQ|INE002A01018"
TS_MS = 1789455900000  # 2026-09-11T09:45:00Z


def ltpc_payload() -> bytes:
    response = feed_pb2.FeedResponse()
    response.type = feed_pb2.live_feed
    feed = response.feeds[RELIANCE]
    feed.ltpc.ltp = 1257.5
    feed.ltpc.ltt = TS_MS
    feed.ltpc.ltq = 12
    feed.ltpc.cp = 1274.0
    response.currentTs = TS_MS
    return response.SerializeToString()


def full_payload() -> bytes:
    response = feed_pb2.FeedResponse()
    response.type = feed_pb2.initial_feed
    feed = response.feeds[RELIANCE]
    feed.fullFeed.marketFF.ltpc.ltp = 1266.0
    feed.fullFeed.marketFF.ltpc.ltt = TS_MS
    feed.fullFeed.marketFF.ltpc.cp = 1274.0
    feed.fullFeed.marketFF.vtt = 8777736
    return response.SerializeToString()


def market_info_payload(status: "feed_pb2.MarketStatus.ValueType") -> bytes:
    response = feed_pb2.FeedResponse()
    response.type = feed_pb2.market_info
    response.marketInfo.segmentStatus["NSE_EQ"] = status
    return response.SerializeToString()


def test_decodes_ltpc_ticks() -> None:
    message = decode_feed(ltpc_payload(), source="upstox_ws")
    assert message.kind == "live"
    assert message.market_open is None
    [tick] = message.ticks
    assert tick.upstox_key == RELIANCE
    assert tick.last_price == Decimal("1257.5")
    assert tick.close_price == Decimal("1274")
    assert tick.ts == datetime(2026, 9, 11, 9, 45, tzinfo=UTC)
    assert tick.source == "upstox_ws"


def test_decodes_full_feed_with_volume() -> None:
    message = decode_feed(full_payload(), source="upstox_ws")
    assert message.kind == "initial"
    [tick] = message.ticks
    assert tick.last_price == Decimal("1266") and tick.volume == 8777736


def test_market_info_reports_session_state() -> None:
    assert decode_feed(market_info_payload(feed_pb2.NORMAL_OPEN), source="upstox_ws").market_open is True
    closed = decode_feed(market_info_payload(feed_pb2.NORMAL_CLOSE), source="upstox_ws")
    assert closed.market_open is False and closed.ticks == []
```

- [ ] **Step 3: Run to verify failure**

Run: `cd backend && uv run pytest tests/market_data/test_feed_decode.py -v`
Expected: FAIL — `paperbull.market_data.upstox.feed_decode` missing.

- [ ] **Step 4: Implement ticks and the decoder**

`backend/src/paperbull/market_data/live/__init__.py`: empty.

`backend/src/paperbull/market_data/live/ticks.py`:
```python
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Literal

Mode = Literal["live", "delayed"]


@dataclass(frozen=True)
class Tick:
    upstox_key: str
    last_price: Decimal
    close_price: Decimal | None
    volume: int | None
    ts: datetime
    source: str
```

`backend/src/paperbull/market_data/upstox/feed_decode.py`:
```python
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal

from paperbull.market_data.live.ticks import Tick
from paperbull.market_data.upstox import feed_pb2

_KINDS: dict[int, Literal["initial", "live", "market_info"]] = {
    feed_pb2.initial_feed: "initial",
    feed_pb2.live_feed: "live",
    feed_pb2.market_info: "market_info",
}


@dataclass(frozen=True)
class FeedMessage:
    kind: Literal["initial", "live", "market_info"]
    ticks: list[Tick]
    market_open: bool | None


def _decimal(value: float) -> Decimal:
    return Decimal(str(value))


def _tick(key: str, ltpc: Any, volume: int | None, source: str) -> Tick | None:
    if not ltpc.ltp:
        return None
    ts = datetime.fromtimestamp(ltpc.ltt / 1000, UTC) if ltpc.ltt else datetime.now(UTC)
    return Tick(
        upstox_key=key,
        last_price=_decimal(ltpc.ltp),
        close_price=_decimal(ltpc.cp) if ltpc.cp else None,
        volume=volume,
        ts=ts,
        source=source,
    )


def decode_feed(payload: bytes, *, source: str) -> FeedMessage:
    response = feed_pb2.FeedResponse()
    response.ParseFromString(payload)
    ticks: list[Tick] = []
    for key, feed in response.feeds.items():
        which = feed.WhichOneof("FeedUnion")
        if which == "ltpc":
            tick = _tick(key, feed.ltpc, None, source)
        elif which == "fullFeed":
            inner = feed.fullFeed.WhichOneof("FullFeedUnion")
            if inner == "marketFF":
                tick = _tick(key, feed.fullFeed.marketFF.ltpc, feed.fullFeed.marketFF.vtt or None, source)
            elif inner == "indexFF":
                tick = _tick(key, feed.fullFeed.indexFF.ltpc, None, source)
            else:
                tick = None
        elif which == "firstLevelWithGreeks":
            tick = _tick(key, feed.firstLevelWithGreeks.ltpc, feed.firstLevelWithGreeks.vtt or None, source)
        else:
            tick = None
        if tick is not None:
            ticks.append(tick)

    market_open: bool | None = None
    status = response.marketInfo.segmentStatus.get("NSE_EQ")
    if status is not None:
        market_open = status == feed_pb2.NORMAL_OPEN
    return FeedMessage(_KINDS.get(response.type, "live"), ticks, market_open)
```
`datetime.now(UTC)` appears once as a defensive default for a tick with no exchange timestamp; keep it — the streamer always has a clock but the decoder is pure and must not take one. If the project's "no wall clock" rule is enforced by review, change `_tick` to skip ticks without `ltt` instead, and note the choice in the report.

- [ ] **Step 5: Run tests**

Run: `cd backend && uv run pytest tests/market_data/test_feed_decode.py -v && uv run mypy && uv run ruff check . && uv run ruff format --check .`
Expected: 3 passed; mypy/ruff clean.

- [ ] **Step 6: Commit**

```bash
git add backend/data/upstox backend/src/paperbull/market_data/upstox backend/src/paperbull/market_data/live backend/pyproject.toml backend/uv.lock Makefile backend/tests/market_data/test_feed_decode.py
git commit -m "feat(market_data): decode Upstox protobuf market feed messages"
```

---

### Task 8: Upstox WebSocket feed client

**Files:**
- Create: `backend/src/paperbull/market_data/upstox/feed.py`, `backend/tests/market_data/test_upstox_feed.py`
- Modify: `backend/pyproject.toml` + `backend/uv.lock` (add `websockets>=17`)

**Interfaces:**
- Consumes: `decode_feed`, `FeedMessage`, `Tick` (Task 7); `SourceUnavailable` (Task 4); `Clock`.
- Produces `paperbull.market_data.upstox.feed`:
  - `FEED_URL = "wss://api.upstox.com/v3/feed/market-data-feed"`
  - `@dataclass(frozen=True) class FeedConfig: token: str; url: str = FEED_URL; mode: str = "ltpc"; max_keys: int = 2000`
  - `class UpstoxFeed`: `UpstoxFeed(config: FeedConfig, *, connect: Callable[..., Any] | None = None, clock: Clock, guid: Callable[[], str] = lambda: uuid4().hex)`; `name = "upstox_ws"`; `mode = "live"`;
    - `async def stream(self, keys: Callable[[], set[str]]) -> AsyncIterator[FeedMessage]` — connects (raising `SourceUnavailable` when the token is empty), sends the initial `sub` frame for `keys()` as **binary JSON**, then yields decoded messages; every 5 iterations (or when the socket is idle) it diffs `keys()` against the live subscription and sends `sub`/`unsub` frames for the difference; subscriptions are chunked at `max_keys`.
    - `subscription_frame(method: str, mode: str, keys: Sequence[str], guid: str) -> bytes` — module-level, pure, returns the encoded JSON body.
  - Reconnection is the caller's job: `stream` raises `ConnectionClosed`-derived errors upward; the streamer (Task 12) wraps it with backoff.

- [ ] **Step 1: Add the dependency**

Run: `cd backend && uv add "websockets>=17"`

- [ ] **Step 2: Write the failing tests**

`backend/tests/market_data/test_upstox_feed.py`:
```python
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest

from paperbull.market_data.sources.protocols import SourceUnavailable
from paperbull.market_data.upstox.feed import FeedConfig, UpstoxFeed, subscription_frame
from paperbull.platform.clock import FakeClock
from tests.market_data.test_feed_decode import full_payload, ltpc_payload, market_info_payload
from paperbull.market_data.upstox import feed_pb2

CLOCK = FakeClock(datetime(2026, 9, 11, 9, 45, tzinfo=UTC))
RELIANCE = "NSE_EQ|INE002A01018"
INFY = "NSE_EQ|INE009A01021"


class FakeSocket:
    def __init__(self, messages: list[bytes]) -> None:
        self.messages = messages
        self.sent: list[dict[str, Any]] = []
        self.closed = False

    async def send(self, payload: bytes) -> None:
        self.sent.append(json.loads(payload.decode()))

    def __aiter__(self) -> AsyncIterator[bytes]:
        async def gen() -> AsyncIterator[bytes]:
            for message in self.messages:
                yield message

        return gen()

    async def close(self) -> None:
        self.closed = True

    async def __aenter__(self) -> "FakeSocket":
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()


def fake_connect(socket: FakeSocket):  # type: ignore[no-untyped-def]
    def connect(url: str, **kwargs: Any) -> FakeSocket:
        socket.url = url  # type: ignore[attr-defined]
        socket.headers = kwargs.get("additional_headers")  # type: ignore[attr-defined]
        return socket

    return connect


def test_subscription_frame_is_binary_json() -> None:
    frame = subscription_frame("sub", "ltpc", [RELIANCE], "guid-1")
    assert isinstance(frame, bytes)
    assert json.loads(frame.decode()) == {
        "guid": "guid-1",
        "method": "sub",
        "data": {"mode": "ltpc", "instrumentKeys": [RELIANCE]},
    }


async def test_disabled_without_a_token() -> None:
    feed = UpstoxFeed(FeedConfig(token=""), clock=CLOCK)
    with pytest.raises(SourceUnavailable, match="token"):
        async for _ in feed.stream(lambda: {RELIANCE}):
            pass


async def test_subscribes_then_yields_decoded_messages() -> None:
    socket = FakeSocket([market_info_payload(feed_pb2.NORMAL_OPEN), ltpc_payload(), full_payload()])
    feed = UpstoxFeed(
        FeedConfig(token="tok"), connect=fake_connect(socket), clock=CLOCK, guid=lambda: "guid-1"
    )
    messages = [message async for message in feed.stream(lambda: {RELIANCE})]

    assert socket.headers["Authorization"] == "Bearer tok"
    assert socket.sent[0] == {
        "guid": "guid-1",
        "method": "sub",
        "data": {"mode": "ltpc", "instrumentKeys": [RELIANCE]},
    }
    assert [m.kind for m in messages] == ["market_info", "live", "initial"]
    assert messages[0].market_open is True
    assert messages[1].ticks[0].upstox_key == RELIANCE


async def test_subscription_follows_the_interest_set() -> None:
    socket = FakeSocket([ltpc_payload(), ltpc_payload()])
    wanted = {RELIANCE}

    def keys() -> set[str]:
        return set(wanted)

    feed = UpstoxFeed(
        FeedConfig(token="tok"), connect=fake_connect(socket), clock=CLOCK, guid=lambda: "guid-1"
    )
    stream = feed.stream(keys)
    await anext(stream)
    wanted.add(INFY)
    wanted.discard(RELIANCE)
    await anext(stream)
    await stream.aclose()

    methods = [(frame["method"], frame["data"]["instrumentKeys"]) for frame in socket.sent]
    assert methods[0] == ("sub", [RELIANCE])
    assert ("sub", [INFY]) in methods
    assert ("unsub", [RELIANCE]) in methods
```

- [ ] **Step 3: Run to verify failure**

Run: `cd backend && uv run pytest tests/market_data/test_upstox_feed.py -v`
Expected: FAIL — `paperbull.market_data.upstox.feed` missing.

- [ ] **Step 4: Implement the feed client**

`backend/src/paperbull/market_data/upstox/feed.py`:
```python
import json
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass
from itertools import batched
from typing import Any, Literal
from uuid import uuid4

from paperbull.market_data.sources.protocols import SourceUnavailable
from paperbull.market_data.upstox.feed_decode import FeedMessage, decode_feed
from paperbull.platform.clock import Clock

FEED_URL = "wss://api.upstox.com/v3/feed/market-data-feed"


@dataclass(frozen=True)
class FeedConfig:
    token: str
    url: str = FEED_URL
    mode: str = "ltpc"
    max_keys: int = 2000


def subscription_frame(method: str, mode: str, keys: Sequence[str], guid: str) -> bytes:
    body = {"guid": guid, "method": method, "data": {"mode": mode, "instrumentKeys": list(keys)}}
    return json.dumps(body).encode()


class UpstoxFeed:
    name = "upstox_ws"
    mode: Literal["live"] = "live"

    def __init__(
        self,
        config: FeedConfig,
        *,
        clock: Clock,
        connect: Callable[..., Any] | None = None,
        guid: Callable[[], str] = lambda: uuid4().hex,
    ) -> None:
        self._config = config
        self._clock = clock
        self._connect = connect
        self._guid = guid

    def _connector(self) -> Callable[..., Any]:
        if self._connect is not None:
            return self._connect
        from websockets.asyncio.client import connect  # imported lazily

        return connect

    async def _send(self, socket: Any, method: str, keys: Sequence[str]) -> None:
        for chunk in batched(sorted(keys), self._config.max_keys):
            await socket.send(subscription_frame(method, self._config.mode, list(chunk), self._guid()))

    async def stream(self, keys: Callable[[], set[str]]) -> AsyncIterator[FeedMessage]:
        if not self._config.token:
            raise SourceUnavailable("upstox token not configured")
        connector = self._connector()
        socket = connector(
            self._config.url,
            additional_headers={"Authorization": f"Bearer {self._config.token}", "Accept": "*/*"},
        )
        async with socket as live:
            subscribed = set(keys())
            if subscribed:
                await self._send(live, "sub", subscribed)
            async for payload in live:
                yield decode_feed(payload, source=self.name)
                wanted = keys()
                added, removed = wanted - subscribed, subscribed - wanted
                if added:
                    await self._send(live, "sub", added)
                if removed:
                    await self._send(live, "unsub", removed)
                subscribed = wanted
```

- [ ] **Step 5: Run tests**

Run: `cd backend && uv run pytest tests/market_data/test_upstox_feed.py -v && uv run mypy && uv run ruff check . && uv run ruff format --check .`
Expected: 4 passed; mypy/ruff clean. (If mypy objects to the untyped fake-connect helper in the test file, leave the test's `# type: ignore[no-untyped-def]` in place — tests are not type-checked by the project's mypy config, so prefer deleting the ignore if ruff flags it as unused.)

- [ ] **Step 6: Commit**

```bash
git add backend/pyproject.toml backend/uv.lock backend/src/paperbull/market_data/upstox/feed.py backend/tests/market_data/test_upstox_feed.py
git commit -m "feat(market_data): add Upstox websocket feed client with interest-set subscriptions"
```

---

### Task 9: Redis tick store — last price, interest set, feed status

**Files:**
- Create: `backend/src/paperbull/market_data/live/store.py`, `backend/tests/market_data/test_tick_store.py`
- Modify: `backend/src/paperbull/config.py`

**Interfaces:**
- Consumes: `Tick`, `Mode` (Task 7); `Clock`.
- Produces `paperbull.market_data.live.store`:
  - Key layout (all under the `pb:` namespace so a shared Redis stays legible):
    - `pb:ltp:{instrument_id}` — hash `{price, close, volume, ts, source, mode}`, TTL `quote_ttl_seconds` (default 900).
    - `pb:interest` — sorted set of `instrument_id`, score = unix seconds of the last request; members older than `interest_ttl_seconds` (default 300) are dropped on read.
    - `pb:feed` — hash `{state, source, mode, since, detail, market_open}`.
    - `pb:ticks` — pub/sub channel carrying one JSON tick per message.
  - `@dataclass(frozen=True) class Quote: instrument_id: int; last_price: Decimal; close_price: Decimal | None; volume: int | None; ts: datetime; source: str; mode: Mode` with `@property change_pct: Decimal | None` (`None` when `close_price` is missing or zero).
  - `@dataclass(frozen=True) class FeedStatus: state: Literal["live", "delayed", "stale", "off"]; source: str; mode: Mode | None; since: datetime | None; detail: str; market_open: bool | None`
  - `class TickStore`: `TickStore(redis: Redis, clock: Clock, *, quote_ttl_seconds: int = 900, interest_ttl_seconds: int = 300)`;
    - `async def publish(self, quotes: Sequence[Quote]) -> None` — pipeline of `HSET` + `EXPIRE` + `PUBLISH` per quote.
    - `async def get(self, instrument_id: int) -> Quote | None`, `async def get_many(self, ids: Sequence[int]) -> dict[int, Quote]`.
    - `async def register_interest(self, ids: Sequence[int]) -> None`, `async def interested(self) -> set[int]` (prunes expired members first).
    - `async def set_status(self, status: FeedStatus) -> None`, `async def status(self) -> FeedStatus` (returns `state="off"`, `source=""`, `detail="feed not running"` when the hash is missing).
    - `def subscribe_channel(self) -> str` → `"pb:ticks"`; `@staticmethod encode(quote) -> str` / `decode(raw: str) -> Quote` for the pub/sub payload.
  - `Settings.live_quote_ttl_seconds: int = 900`, `Settings.live_interest_ttl_seconds: int = 300`.

Tests use a real Redis via the existing `redis_client` fixture pattern in `backend/tests/conftest.py`; if that fixture does not exist yet, add one that returns `Redis.from_url(settings.redis_url)` against the compose Redis and `flushdb`s a dedicated test database (`redis://localhost:6379/15`) around each test.

- [ ] **Step 1: Write the failing tests**

`backend/tests/market_data/test_tick_store.py`:
```python
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from redis.asyncio import Redis

from paperbull.market_data.live.store import FeedStatus, Quote, TickStore
from paperbull.platform.clock import FakeClock

NOW = datetime(2026, 9, 11, 9, 45, tzinfo=UTC)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(NOW)


def quote(instrument_id: int = 1, price: str = "1257.5") -> Quote:
    return Quote(
        instrument_id=instrument_id,
        last_price=Decimal(price),
        close_price=Decimal("1274.0"),
        volume=8777736,
        ts=NOW,
        source="upstox_ws",
        mode="live",
    )


async def test_publish_then_get_round_trips(redis_client: Redis, clock: FakeClock) -> None:
    store = TickStore(redis_client, clock)
    await store.publish([quote()])
    stored = await store.get(1)
    assert stored == quote()
    assert stored is not None and stored.change_pct == Decimal("-1.30")


async def test_quotes_expire(redis_client: Redis, clock: FakeClock) -> None:
    store = TickStore(redis_client, clock, quote_ttl_seconds=60)
    await store.publish([quote()])
    assert await redis_client.ttl("pb:ltp:1") == 60


async def test_get_many_skips_missing(redis_client: Redis, clock: FakeClock) -> None:
    store = TickStore(redis_client, clock)
    await store.publish([quote(1), quote(2, "1037.7")])
    found = await store.get_many([1, 2, 3])
    assert set(found) == {1, 2}
    assert found[2].last_price == Decimal("1037.7")


async def test_interest_expires_by_score(redis_client: Redis, clock: FakeClock) -> None:
    store = TickStore(redis_client, clock, interest_ttl_seconds=300)
    await store.register_interest([1, 2])
    assert await store.interested() == {1, 2}
    clock.advance(timedelta(seconds=301))
    await store.register_interest([2])
    assert await store.interested() == {2}


async def test_status_defaults_to_off(redis_client: Redis, clock: FakeClock) -> None:
    store = TickStore(redis_client, clock)
    status = await store.status()
    assert status.state == "off" and status.mode is None and status.detail


async def test_status_round_trips(redis_client: Redis, clock: FakeClock) -> None:
    store = TickStore(redis_client, clock)
    await store.set_status(
        FeedStatus(
            state="live",
            source="upstox_ws",
            mode="live",
            since=NOW,
            detail="subscribed=42",
            market_open=True,
        )
    )
    assert await store.status() == FeedStatus(
        state="live", source="upstox_ws", mode="live", since=NOW, detail="subscribed=42", market_open=True
    )


async def test_ticks_are_published_to_subscribers(redis_client: Redis, clock: FakeClock) -> None:
    store = TickStore(redis_client, clock)
    pubsub = redis_client.pubsub()
    await pubsub.subscribe(store.subscribe_channel())
    await store.publish([quote()])
    message = None
    while message is None or message["type"] != "message":
        message = await pubsub.get_message(timeout=2.0)
        assert message is not None, "no tick received"
    await pubsub.aclose()
    assert TickStore.decode(message["data"].decode()) == quote()
```

- [ ] **Step 2: Run to verify failure**

Run: `cd backend && uv run pytest tests/market_data/test_tick_store.py -v`
Expected: FAIL — `paperbull.market_data.live.store` missing.

- [ ] **Step 3: Implement the store**

Add to `Settings`: `live_quote_ttl_seconds: int = 900` and `live_interest_ttl_seconds: int = 300`.

`backend/src/paperbull/market_data/live/store.py`:
```python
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
            mode=body["mode"],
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
                state="off", source="", mode=None, since=None, detail="feed not running", market_open=None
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
            since=datetime.fromisoformat(fields["since"]).astimezone(UTC) if fields.get("since") else None,
            detail=fields.get("detail", ""),
            market_open=None if market_open == "" else market_open == "1",
        )
```

- [ ] **Step 4: Run tests**

Run: `cd backend && uv run pytest tests/market_data/test_tick_store.py -v && uv run mypy && uv run ruff check . && uv run ruff format --check .`
Expected: 7 passed; mypy/ruff clean.

- [ ] **Step 5: Commit**

```bash
git add backend/src/paperbull/market_data/live/store.py backend/src/paperbull/config.py backend/tests/market_data/test_tick_store.py backend/tests/conftest.py
git commit -m "feat(market_data): add Redis tick store with interest set and feed status"
```

---

### Task 10: 1-minute candle hypertable and aggregator

**Files:**
- Create: `backend/alembic/versions/0009_candles_1m.py`, `backend/src/paperbull/market_data/live/aggregator.py`, `backend/tests/market_data/test_minute_candles.py`
- Modify: `backend/src/paperbull/market_data/candles/models.py`, `backend/src/paperbull/market_data/candles/queries.py`

**Interfaces:**
- Consumes: `Quote` (Task 9); `IntradayCandle` (Task 4).
- Produces:
  - `CandleMinute` ORM model on `candles_1m` — columns `instrument_id` (FK, PK), `ts` (`DateTime(timezone=True)`, PK), `open/high/low/close` `Numeric(14,4)`, `volume BigInteger`, `source String(16)`; TimescaleDB hypertable on `ts` with a 7-day chunk interval; index `(instrument_id, ts DESC)`.
  - `paperbull.market_data.live.aggregator`:
    - `def minute_bucket(ts: datetime) -> datetime` — floors to the minute in UTC.
    - `class MinuteAggregator`: `MinuteAggregator()`; `def add(self, quote: Quote) -> None`; `def drain(self, *, before: datetime) -> list[tuple[int, IntradayCandle]]` — returns and removes every bucket strictly before `before`, oldest first, so the caller flushes completed minutes only. Volume is the **difference** between the first and last cumulative `volume` seen in the bucket (Upstox `vtt` is day-cumulative), `0` when volume is unknown.
    - `async def write_minute_candles(session, rows: Sequence[tuple[int, IntradayCandle]], *, source: str) -> int` in `candles/queries.py` — chunked `INSERT … ON CONFLICT (instrument_id, ts) DO UPDATE`, returning rows written, reusing the existing chunking helper used by `write_candles`.
    - `async def load_minute_candles(session, instrument_id: int, start: datetime, end: datetime) -> list[CandleMinute]`.

- [ ] **Step 1: Write the migration**

`backend/alembic/versions/0009_candles_1m.py` (follow the style of the M1a candle migration, which is the one that calls `create_hypertable`):
```python
"""1-minute candles hypertable

Revision ID: 0009
Revises: 0008
"""

import sqlalchemy as sa
from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "candles_1m",
        sa.Column(
            "instrument_id",
            sa.Integer(),
            sa.ForeignKey("instruments.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("ts", sa.DateTime(timezone=True), primary_key=True),
        sa.Column("open", sa.Numeric(14, 4), nullable=False),
        sa.Column("high", sa.Numeric(14, 4), nullable=False),
        sa.Column("low", sa.Numeric(14, 4), nullable=False),
        sa.Column("close", sa.Numeric(14, 4), nullable=False),
        sa.Column("volume", sa.BigInteger(), nullable=False),
        sa.Column("source", sa.String(16), nullable=False),
    )
    op.execute(
        "SELECT create_hypertable('candles_1m', 'ts', chunk_time_interval => INTERVAL '7 days')"
    )
    op.create_index("ix_candles_1m_instrument_ts", "candles_1m", ["instrument_id", sa.text("ts DESC")])


def downgrade() -> None:
    op.drop_index("ix_candles_1m_instrument_ts", table_name="candles_1m")
    op.drop_table("candles_1m")
```

- [ ] **Step 2: Write the failing tests**

`backend/tests/market_data/test_minute_candles.py`:
```python
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.candles.queries import load_minute_candles, write_minute_candles
from paperbull.market_data.live.aggregator import MinuteAggregator, minute_bucket
from paperbull.market_data.live.store import Quote
from tests.market_data.factories import make_instrument  # existing M1a helper

T = datetime(2026, 9, 11, 9, 45, 12, tzinfo=UTC)


def quote(price: str, *, second: int, volume: int | None, instrument_id: int = 1) -> Quote:
    return Quote(
        instrument_id=instrument_id,
        last_price=Decimal(price),
        close_price=Decimal("1274.0"),
        volume=volume,
        ts=T.replace(second=second),
        source="upstox_ws",
        mode="live",
    )


def test_minute_bucket_floors_to_the_minute() -> None:
    assert minute_bucket(T) == datetime(2026, 9, 11, 9, 45, tzinfo=UTC)


def test_aggregator_builds_ohlc_and_interval_volume() -> None:
    agg = MinuteAggregator()
    for price, second, volume in [("1257.5", 1, 1000), ("1260.0", 20, 1400), ("1255.0", 40, 1500), ("1258.0", 55, 1800)]:
        agg.add(quote(price, second=second, volume=volume))
    rows = agg.drain(before=datetime(2026, 9, 11, 9, 46, tzinfo=UTC))
    assert len(rows) == 1
    instrument_id, candle = rows[0]
    assert instrument_id == 1
    assert candle.ts == datetime(2026, 9, 11, 9, 45, tzinfo=UTC)
    assert (candle.open, candle.high, candle.low, candle.close) == (
        Decimal("1257.5"), Decimal("1260.0"), Decimal("1255.0"), Decimal("1258.0")
    )
    assert candle.volume == 800  # 1800 - 1000, cumulative day volume


def test_drain_keeps_the_in_progress_minute() -> None:
    agg = MinuteAggregator()
    agg.add(quote("1257.5", second=10, volume=None))
    assert agg.drain(before=datetime(2026, 9, 11, 9, 45, tzinfo=UTC)) == []
    rows = agg.drain(before=datetime(2026, 9, 11, 9, 46, tzinfo=UTC))
    assert rows[0][1].volume == 0
    assert agg.drain(before=datetime(2026, 9, 11, 9, 46, tzinfo=UTC)) == []  # drained buckets are gone


async def test_minute_candles_round_trip(db_session: AsyncSession) -> None:
    inst = await make_instrument(db_session, symbol="RELIANCE", isin="INE002A01018")
    agg = MinuteAggregator()
    agg.add(quote("1257.5", second=1, volume=1000, instrument_id=inst.id))
    agg.add(quote("1258.0", second=55, volume=1800, instrument_id=inst.id))
    rows = agg.drain(before=datetime(2026, 9, 11, 9, 46, tzinfo=UTC))

    written = await write_minute_candles(db_session, rows, source="upstox_ws")
    assert written == 1
    # A second write of the same minute updates rather than duplicating.
    assert await write_minute_candles(db_session, rows, source="upstox_ws") == 1

    stored = await load_minute_candles(
        db_session, inst.id, datetime(2026, 9, 11, tzinfo=UTC), datetime(2026, 9, 12, tzinfo=UTC)
    )
    assert len(stored) == 1
    assert stored[0].close == Decimal("1258.0000") and stored[0].volume == 800
```

- [ ] **Step 3: Run to verify failure**

Run: `cd backend && uv run pytest tests/market_data/test_minute_candles.py -v`
Expected: FAIL — `paperbull.market_data.live.aggregator` missing.

- [ ] **Step 4: Implement the model, aggregator and queries**

Add to `backend/src/paperbull/market_data/candles/models.py`:
```python
class CandleMinute(Base):
    __tablename__ = "candles_1m"

    instrument_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("instruments.id", ondelete="CASCADE"), primary_key=True
    )
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    open: Mapped[Decimal] = mapped_column(Numeric(14, 4))
    high: Mapped[Decimal] = mapped_column(Numeric(14, 4))
    low: Mapped[Decimal] = mapped_column(Numeric(14, 4))
    close: Mapped[Decimal] = mapped_column(Numeric(14, 4))
    volume: Mapped[int] = mapped_column(BigInteger)
    source: Mapped[str] = mapped_column(String(16))
```

`backend/src/paperbull/market_data/live/aggregator.py`:
```python
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal

from paperbull.market_data.live.store import Quote
from paperbull.market_data.sources.protocols import IntradayCandle

MINUTE = timedelta(minutes=1)


def minute_bucket(ts: datetime) -> datetime:
    return ts.replace(second=0, microsecond=0)


@dataclass
class _Bucket:
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    first_volume: int | None = None
    last_volume: int | None = None

    def update(self, quote: Quote) -> None:
        self.high = max(self.high, quote.last_price)
        self.low = min(self.low, quote.last_price)
        self.close = quote.last_price
        if quote.volume is not None:
            if self.first_volume is None:
                self.first_volume = quote.volume
            self.last_volume = quote.volume

    @property
    def volume(self) -> int:
        if self.first_volume is None or self.last_volume is None:
            return 0
        return max(self.last_volume - self.first_volume, 0)


@dataclass
class MinuteAggregator:
    """Folds ticks into 1-minute OHLCV buckets keyed by (instrument_id, minute)."""

    _buckets: dict[tuple[int, datetime], _Bucket] = field(default_factory=dict)

    def add(self, quote: Quote) -> None:
        key = (quote.instrument_id, minute_bucket(quote.ts))
        bucket = self._buckets.get(key)
        if bucket is None:
            self._buckets[key] = bucket = _Bucket(
                open=quote.last_price,
                high=quote.last_price,
                low=quote.last_price,
                close=quote.last_price,
            )
            if quote.volume is not None:
                bucket.first_volume = bucket.last_volume = quote.volume
            return
        bucket.update(quote)

    def drain(self, *, before: datetime) -> list[tuple[int, IntradayCandle]]:
        ready = sorted(key for key in self._buckets if key[1] < before)
        rows: list[tuple[int, IntradayCandle]] = []
        for key in ready:
            bucket = self._buckets.pop(key)
            rows.append(
                (
                    key[0],
                    IntradayCandle(
                        ts=key[1],
                        open=bucket.open,
                        high=bucket.high,
                        low=bucket.low,
                        close=bucket.close,
                        volume=bucket.volume,
                    ),
                )
            )
        return rows
```

Add to `backend/src/paperbull/market_data/candles/queries.py` (mirroring the existing `write_candles` chunking — reuse its chunk size constant rather than inventing a second one):
```python
async def write_minute_candles(
    session: AsyncSession,
    rows: Sequence[tuple[int, IntradayCandle]],
    *,
    source: str,
) -> int:
    if not rows:
        return 0
    written = 0
    payload = [
        {
            "instrument_id": instrument_id,
            "ts": candle.ts,
            "open": candle.open,
            "high": candle.high,
            "low": candle.low,
            "close": candle.close,
            "volume": candle.volume,
            "source": source,
        }
        for instrument_id, candle in rows
    ]
    for chunk in batched(payload, CANDLE_CHUNK):
        statement = pg_insert(CandleMinute).values(list(chunk))
        statement = statement.on_conflict_do_update(
            index_elements=[CandleMinute.instrument_id, CandleMinute.ts],
            set_={
                "open": statement.excluded.open,
                "high": statement.excluded.high,
                "low": statement.excluded.low,
                "close": statement.excluded.close,
                "volume": statement.excluded.volume,
                "source": statement.excluded.source,
            },
        )
        await session.execute(statement)
        written += len(chunk)
    await session.commit()
    return written


async def load_minute_candles(
    session: AsyncSession, instrument_id: int, start: datetime, end: datetime
) -> list[CandleMinute]:
    result = await session.scalars(
        select(CandleMinute)
        .where(
            CandleMinute.instrument_id == instrument_id,
            CandleMinute.ts >= start,
            CandleMinute.ts < end,
        )
        .order_by(CandleMinute.ts)
    )
    return list(result)
```

- [ ] **Step 5: Run the migration and the tests**

Run: `make migrate && cd backend && uv run pytest tests/market_data/test_minute_candles.py -v && uv run mypy && uv run ruff check . && uv run ruff format --check .`
Expected: migration applies; 4 passed; mypy/ruff clean.

Verify the hypertable exists:
Run: `docker compose exec -T db psql -U paperbull -d paperbull -c "select hypertable_name from timescaledb_information.hypertables"`
Expected: both `candles_daily` and `candles_1m`.

- [ ] **Step 6: Commit**

```bash
git add backend/alembic/versions/0009_candles_1m.py backend/src/paperbull/market_data/candles backend/src/paperbull/market_data/live/aggregator.py backend/tests/market_data/test_minute_candles.py
git commit -m "feat(market_data): store 1-minute candles aggregated from live ticks"
```

---

### Task 11: ReplaySource — deterministic ticks with no network

**Files:**
- Create: `backend/src/paperbull/market_data/live/replay.py`, `backend/tests/market_data/test_replay_source.py`
- Modify: `backend/src/paperbull/config.py`

**Interfaces:**
- Consumes: `Quote` (Task 9), `Clock`, `CandleDaily`.
- Produces `paperbull.market_data.live.replay`:
  - `class ReplaySource`: `ReplaySource(sessionmaker, clock, *, speed: float = 1.0, seed: int = 20260911, sleep=asyncio.sleep)`; `name = "replay"`; `mode = "delayed"`;
    - `async def quotes(self, instrument_ids: Sequence[int]) -> list[Quote]` — reads each instrument's latest `candles_daily` row and emits a quote that random-walks from the previous tick (or from `close` on the first call) within the day's `[low, high]` band, using a seeded `random.Random` so a given seed replays identically.
    - `async def run(self, keys: Callable[[], set[int]], emit: Callable[[list[Quote]], Awaitable[None]], *, interval: float = 1.0, iterations: int | None = None) -> None` — the streamer's loop shape; `iterations=None` runs forever, a number bounds it for tests.
  - `Settings.live_source: Literal["auto", "replay", "off"] = "auto"` and `Settings.replay_speed: float = 1.0` — `replay` is what the e2e suite and offline development use; `off` disables the streamer entirely.
  - Replay quotes always carry `mode="delayed"` and `source="replay"`, so the UI never labels synthetic prices as live.

- [ ] **Step 1: Write the failing tests**

`backend/tests/market_data/test_replay_source.py`:
```python
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy.ext.asyncio import async_sessionmaker

from paperbull.market_data.live.replay import ReplaySource
from paperbull.market_data.live.store import Quote
from paperbull.platform.clock import FakeClock
from tests.market_data.factories import make_candle, make_instrument

NOW = datetime(2026, 9, 11, 9, 45, tzinfo=UTC)


async def test_quotes_stay_inside_the_days_range(db_sessionmaker: async_sessionmaker, db_session) -> None:
    inst = await make_instrument(db_session, symbol="RELIANCE", isin="INE002A01018")
    await make_candle(db_session, inst.id, "2026-09-10", open="1260", high="1275", low="1250", close="1266")
    source = ReplaySource(db_sessionmaker, FakeClock(NOW), seed=7)
    seen: list[Decimal] = []
    for _ in range(50):
        quotes = await source.quotes([inst.id])
        assert len(quotes) == 1
        seen.append(quotes[0].last_price)
    assert all(Decimal("1250") <= price <= Decimal("1275") for price in seen)
    assert len(set(seen)) > 1, "replay must actually move the price"


async def test_replay_is_deterministic_for_a_seed(db_sessionmaker, db_session) -> None:
    inst = await make_instrument(db_session, symbol="INFY", isin="INE009A01021")
    await make_candle(db_session, inst.id, "2026-09-10", open="1030", high="1046", low="1027", close="1036")
    first = [
        (await ReplaySource(db_sessionmaker, FakeClock(NOW), seed=42).quotes([inst.id]))[0].last_price
        for _ in range(3)
    ]
    second = [
        (await ReplaySource(db_sessionmaker, FakeClock(NOW), seed=42).quotes([inst.id]))[0].last_price
        for _ in range(3)
    ]
    assert first == second


async def test_quotes_are_labelled_delayed(db_sessionmaker, db_session) -> None:
    inst = await make_instrument(db_session, symbol="TCS", isin="INE467B01029")
    await make_candle(db_session, inst.id, "2026-09-10", open="3000", high="3050", low="2990", close="3020")
    [quote] = await ReplaySource(db_sessionmaker, FakeClock(NOW)).quotes([inst.id])
    assert quote.source == "replay" and quote.mode == "delayed"
    assert quote.close_price == Decimal("3020.0000") and quote.ts == NOW


async def test_unknown_instrument_yields_nothing(db_sessionmaker) -> None:
    assert await ReplaySource(db_sessionmaker, FakeClock(NOW)).quotes([999_999]) == []


async def test_run_emits_for_the_current_interest_set(db_sessionmaker, db_session) -> None:
    inst = await make_instrument(db_session, symbol="SBIN", isin="INE062A01020")
    await make_candle(db_session, inst.id, "2026-09-10", open="800", high="820", low="795", close="810")
    batches: list[list[Quote]] = []

    async def emit(quotes: list[Quote]) -> None:
        batches.append(quotes)

    async def no_sleep(_seconds: float) -> None:
        return None

    source = ReplaySource(db_sessionmaker, FakeClock(NOW), sleep=no_sleep)
    await source.run(lambda: {inst.id}, emit, interval=0.01, iterations=3)
    assert len(batches) == 3 and all(len(batch) == 1 for batch in batches)
```

- [ ] **Step 2: Run to verify failure**

Run: `cd backend && uv run pytest tests/market_data/test_replay_source.py -v`
Expected: FAIL — `paperbull.market_data.live.replay` missing.

- [ ] **Step 3: Implement**

Add to `Settings`:
```python
    live_source: Literal["auto", "replay", "off"] = "auto"
    replay_speed: float = 1.0
```

`backend/src/paperbull/market_data/live/replay.py`:
```python
import asyncio
import random
from collections.abc import Awaitable, Callable, Sequence
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.live.store import Quote
from paperbull.platform.clock import Clock

_CENT = Decimal("0.01")


class ReplaySource:
    """Synthesises ticks from the last stored daily candle.

    Used for offline development and the e2e suite: no network, no broker
    token, and a fixed seed replays the same path every run. Quotes are
    always marked delayed so the UI never presents them as a live feed.
    """

    name = "replay"
    mode: Literal["delayed"] = "delayed"

    def __init__(
        self,
        sessionmaker: async_sessionmaker,
        clock: Clock,
        *,
        speed: float = 1.0,
        seed: int = 20260911,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._sessionmaker = sessionmaker
        self._clock = clock
        self._speed = max(speed, 0.01)
        self._random = random.Random(seed)
        self._sleep = sleep
        self._last: dict[int, Decimal] = {}

    async def _latest(self, instrument_ids: Sequence[int]) -> dict[int, CandleDaily]:
        if not instrument_ids:
            return {}
        newest = (
            select(CandleDaily.instrument_id, func.max(CandleDaily.trade_date).label("trade_date"))
            .where(CandleDaily.instrument_id.in_(instrument_ids))
            .group_by(CandleDaily.instrument_id)
            .subquery()
        )
        async with self._sessionmaker() as session:
            rows = await session.scalars(
                select(CandleDaily).join(
                    newest,
                    (CandleDaily.instrument_id == newest.c.instrument_id)
                    & (CandleDaily.trade_date == newest.c.trade_date),
                )
            )
            return {row.instrument_id: row for row in rows}

    def _next_price(self, candle: CandleDaily) -> Decimal:
        previous = self._last.get(candle.instrument_id, candle.close)
        span = max(candle.high - candle.low, _CENT)
        step = Decimal(str(self._random.uniform(-0.15, 0.15))) * span
        price = (previous + step).quantize(_CENT, rounding=ROUND_HALF_UP)
        price = min(max(price, candle.low), candle.high)
        self._last[candle.instrument_id] = price
        return price

    async def quotes(self, instrument_ids: Sequence[int]) -> list[Quote]:
        candles = await self._latest(instrument_ids)
        now = self._clock.now()
        return [
            Quote(
                instrument_id=instrument_id,
                last_price=self._next_price(candle),
                close_price=candle.close,
                volume=None,
                ts=now,
                source=self.name,
                mode="delayed",
            )
            for instrument_id, candle in sorted(candles.items())
        ]

    async def run(
        self,
        keys: Callable[[], set[int]],
        emit: Callable[[list[Quote]], Awaitable[None]],
        *,
        interval: float = 1.0,
        iterations: int | None = None,
    ) -> None:
        done = 0
        while iterations is None or done < iterations:
            await emit(await self.quotes(sorted(keys())))
            done += 1
            if iterations is None or done < iterations:
                await self._sleep(interval / self._speed)
```

If `tests/market_data/factories.py` has no `db_sessionmaker` fixture or `make_candle` helper with these keyword arguments, add them to the existing factories module in the same style rather than inventing a parallel one — check the file first and adapt the test calls to the real signatures.

- [ ] **Step 4: Run tests**

Run: `cd backend && uv run pytest tests/market_data/test_replay_source.py -v && uv run mypy && uv run ruff check . && uv run ruff format --check .`
Expected: 5 passed; mypy/ruff clean.

- [ ] **Step 5: Commit**

```bash
git add backend/src/paperbull/market_data/live/replay.py backend/src/paperbull/config.py backend/tests/market_data/test_replay_source.py
git commit -m "feat(market_data): add deterministic replay tick source for offline runs"
```

---

### Task 12: The streamer process

**Files:**
- Create: `backend/src/paperbull/market_data/live/keymap.py`, `backend/src/paperbull/market_data/live/pollers.py`, `backend/src/paperbull/market_data/live/streamer.py`, `backend/src/paperbull/market_data/live/__main__.py`, `backend/tests/market_data/test_streamer.py`
- Modify: `docker-compose.yml`, `Makefile`, `backend/src/paperbull/config.py`

**Interfaces:**
- Consumes: `TickStore`, `Quote`, `FeedStatus` (Task 9); `MinuteAggregator`, `write_minute_candles` (Task 10); `ReplaySource` (Task 11); `UpstoxClient` (Task 5); `YFinanceAdapter`, `yahoo_symbol` (Task 6); `UpstoxFeed`, `FeedConfig` (Task 8); `SourceRouter`, `SourceUnavailable` (Task 4); `load_calendar` (M1a).
- Produces:
  - `live/keymap.py`: `@dataclass(frozen=True) class InstrumentKey: instrument_id: int; symbol: str; upstox_key: str | None`; `@dataclass(frozen=True) class KeyMap` with `by_id: dict[int, InstrumentKey]`, `def upstox_keys(self) -> list[str]`, `def id_for_upstox(self, key: str) -> int | None`, `def yahoo_symbols(self) -> dict[str, int]` (skips symbols `yahoo_symbol` rejects); `async def load_keymap(sessionmaker, ids: Sequence[int]) -> KeyMap`.
  - `live/pollers.py`: `class UpstoxPoller` and `class YahooPoller`, both satisfying `LiveQuoteSource` (`name`, `mode`, `async def quotes(self, instrument_ids) -> list[Quote]`), each resolving ids through an injected `Callable[[Sequence[int]], Awaitable[KeyMap]]`.
  - `live/streamer.py`:
    - `@dataclass(frozen=True) class StreamerConfig: poll_interval: float = 3.0; flush_interval: float = 60.0; pre_open_grace: timedelta = timedelta(minutes=10); post_close_grace: timedelta = timedelta(minutes=10); backoff_seconds: tuple[float, ...] = (1.0, 2.0, 5.0, 15.0, 30.0)`
    - `class Streamer`: `Streamer(*, store, sessionmaker, clock, poll_router, feed=None, config=StreamerConfig(), sleep=asyncio.sleep, always_on=False)` with `async def poll_once(self) -> str`, `async def poll_loop(self, *, iterations: int | None = None) -> None`, `async def feed_loop(self, *, iterations: int | None = None) -> None`, `async def flush_once(self) -> int`, `async def flush_loop(self, *, iterations: int | None = None) -> None`, `async def run(self) -> None` (TaskGroup over the three loops), and `async def market_open(self) -> bool` (calendar-gated; always `True` when `always_on`).
    - `def build_streamer(settings, sessionmaker, redis, clock) -> Streamer | None` — returns `None` when `settings.live_source == "off"`; assembles `[UpstoxPoller, YahooPoller, ReplaySource]` for `"auto"` (dropping Upstox when there is no token) and `[ReplaySource]` for `"replay"`, and attaches `UpstoxFeed` only when a token exists **and** `live_source == "auto"`.
  - `live/__main__.py`: `python -m paperbull.market_data.live` entrypoint — configures logging, builds the streamer, logs `"streamer disabled (PAPERBULL_LIVE_SOURCE=off)"` and exits 0 when it is `None`.
  - `Settings.live_poll_interval_seconds: float = 3.0`.
  - Compose service `streamer` and `make streamer`.

**Behaviour that the tests pin down:**
- The poll loop only asks sources for the **current** interest set; an empty set costs one Redis call and no source call.
- Outside market hours (and not `always_on`), the poll loop publishes nothing and writes `FeedStatus(state="off", …, market_open=False)`.
- A feed message with `market_open=False` flips the status to `off` without killing the connection.
- Every published quote is also fed to the aggregator; `flush_once` writes completed minutes only.
- The feed loop never raises out of `run()`: connection errors are caught, backed off, and reported as `state="stale"`.

- [ ] **Step 1: Write the failing tests**

`backend/tests/market_data/test_streamer.py`:
```python
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from paperbull.market_data.live.store import Quote, TickStore
from paperbull.market_data.live.streamer import Streamer, StreamerConfig
from paperbull.market_data.sources.protocols import SourceUnavailable
from paperbull.market_data.sources.router import SourceRouter
from paperbull.platform.clock import FakeClock

OPEN = datetime(2026, 9, 11, 5, 0, tzinfo=UTC)  # 10:30 IST, inside the session
CLOSED = datetime(2026, 9, 11, 13, 0, tzinfo=UTC)  # 18:30 IST


def quote(instrument_id: int, price: str, *, ts: datetime, source: str, mode: str = "live") -> Quote:
    return Quote(
        instrument_id=instrument_id,
        last_price=Decimal(price),
        close_price=Decimal("1274.0"),
        volume=None,
        ts=ts,
        source=source,
        mode=mode,  # type: ignore[arg-type]
    )


class FakePoller:
    def __init__(self, name: str, mode: str, answers: list[list[Quote] | Exception]) -> None:
        self.name = name
        self.mode = mode
        self.answers = answers
        self.seen: list[list[int]] = []

    async def quotes(self, instrument_ids):  # type: ignore[no-untyped-def]
        self.seen.append(list(instrument_ids))
        answer = self.answers[min(len(self.seen) - 1, len(self.answers) - 1)]
        if isinstance(answer, Exception):
            raise answer
        return answer


async def no_sleep(_seconds: float) -> None:
    return None


def make_streamer(redis_client, clock, pollers, *, always_on=True, sessionmaker=None) -> Streamer:
    return Streamer(
        store=TickStore(redis_client, clock),
        sessionmaker=sessionmaker,
        clock=clock,
        poll_router=SourceRouter("quotes", pollers, clock),
        config=StreamerConfig(poll_interval=0.01, flush_interval=0.01),
        sleep=no_sleep,
        always_on=always_on,
    )


async def test_poll_publishes_quotes_for_the_interest_set(redis_client, db_sessionmaker) -> None:
    clock = FakeClock(OPEN)
    poller = FakePoller("upstox_rest", "live", [[quote(1, "1257.5", ts=OPEN, source="upstox_rest")]])
    streamer = make_streamer(redis_client, clock, [poller], sessionmaker=db_sessionmaker)
    store = TickStore(redis_client, clock)
    await store.register_interest([1])

    assert await streamer.poll_once() == "upstox_rest"
    assert poller.seen == [[1]]
    stored = await store.get(1)
    assert stored is not None and stored.last_price == Decimal("1257.5")
    status = await store.status()
    assert status.state == "live" and status.source == "upstox_rest"


async def test_poll_skips_sources_when_nobody_is_watching(redis_client, db_sessionmaker) -> None:
    clock = FakeClock(OPEN)
    poller = FakePoller("upstox_rest", "live", [[]])
    streamer = make_streamer(redis_client, clock, [poller], sessionmaker=db_sessionmaker)
    assert await streamer.poll_once() == ""
    assert poller.seen == []


async def test_poll_falls_back_to_the_delayed_source(redis_client, db_sessionmaker) -> None:
    clock = FakeClock(OPEN)
    primary = FakePoller("upstox_rest", "live", [SourceUnavailable("no token")])
    backup = FakePoller("yfinance", "delayed", [[quote(1, "1250", ts=OPEN, source="yfinance", mode="delayed")]])
    streamer = make_streamer(redis_client, clock, [primary, backup], sessionmaker=db_sessionmaker)
    await TickStore(redis_client, clock).register_interest([1])

    assert await streamer.poll_once() == "yfinance"
    status = await TickStore(redis_client, clock).status()
    assert status.state == "delayed" and status.mode == "delayed"


async def test_all_sources_failing_marks_the_feed_stale(redis_client, db_sessionmaker) -> None:
    clock = FakeClock(OPEN)
    poller = FakePoller("upstox_rest", "live", [RuntimeError("boom")])
    streamer = make_streamer(redis_client, clock, [poller], sessionmaker=db_sessionmaker)
    await TickStore(redis_client, clock).register_interest([1])

    assert await streamer.poll_once() == ""
    status = await TickStore(redis_client, clock).status()
    assert status.state == "stale" and "boom" in status.detail


async def test_closed_market_parks_the_loop(redis_client, db_sessionmaker) -> None:
    clock = FakeClock(CLOSED)
    poller = FakePoller("upstox_rest", "live", [[quote(1, "1257.5", ts=CLOSED, source="upstox_rest")]])
    streamer = make_streamer(redis_client, clock, [poller], always_on=False, sessionmaker=db_sessionmaker)
    await TickStore(redis_client, clock).register_interest([1])

    assert await streamer.poll_once() == ""
    assert poller.seen == []
    status = await TickStore(redis_client, clock).status()
    assert status.state == "off" and status.market_open is False


async def test_flush_writes_completed_minutes(redis_client, db_sessionmaker, db_session) -> None:
    from tests.market_data.factories import make_instrument

    inst = await make_instrument(db_session, symbol="RELIANCE", isin="INE002A01018")
    clock = FakeClock(OPEN)
    poller = FakePoller(
        "upstox_rest", "live", [[quote(inst.id, "1257.5", ts=OPEN, source="upstox_rest")]]
    )
    streamer = make_streamer(redis_client, clock, [poller], sessionmaker=db_sessionmaker)
    await TickStore(redis_client, clock).register_interest([inst.id])
    await streamer.poll_once()

    assert await streamer.flush_once() == 0  # the minute is still in progress
    clock.advance(timedelta(minutes=2))
    assert await streamer.flush_once() == 1
    assert await streamer.flush_once() == 0


async def test_poll_loop_honours_the_iteration_bound(redis_client, db_sessionmaker) -> None:
    clock = FakeClock(OPEN)
    poller = FakePoller("upstox_rest", "live", [[quote(1, "1257.5", ts=OPEN, source="upstox_rest")]])
    streamer = make_streamer(redis_client, clock, [poller], sessionmaker=db_sessionmaker)
    await TickStore(redis_client, clock).register_interest([1])
    await streamer.poll_loop(iterations=3)
    assert len(poller.seen) == 3
```

- [ ] **Step 2: Run to verify failure**

Run: `cd backend && uv run pytest tests/market_data/test_streamer.py -v`
Expected: FAIL — `paperbull.market_data.live.streamer` missing.

- [ ] **Step 3: Key map**

`backend/src/paperbull/market_data/live/keymap.py`:
```python
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.sources.protocols import SourceUnavailable
from paperbull.market_data.yf.adapter import yahoo_symbol


@dataclass(frozen=True)
class InstrumentKey:
    instrument_id: int
    symbol: str
    series: str
    upstox_key: str | None


@dataclass(frozen=True)
class KeyMap:
    by_id: dict[int, InstrumentKey]

    def upstox_keys(self) -> dict[str, int]:
        return {k.upstox_key: i for i, k in self.by_id.items() if k.upstox_key}

    def id_for_upstox(self, key: str) -> int | None:
        for instrument_id, entry in self.by_id.items():
            if entry.upstox_key == key:
                return instrument_id
        return None

    def yahoo_symbols(self) -> dict[str, int]:
        found: dict[str, int] = {}
        for instrument_id, entry in self.by_id.items():
            try:
                found[yahoo_symbol(entry.symbol, entry.series)] = instrument_id
            except SourceUnavailable:
                continue
        return found


async def load_keymap(sessionmaker: async_sessionmaker, ids: Sequence[int]) -> KeyMap:
    if not ids:
        return KeyMap({})
    async with sessionmaker() as session:
        rows = await session.scalars(select(Instrument).where(Instrument.id.in_(ids)))
        return KeyMap(
            {
                row.id: InstrumentKey(row.id, row.symbol, row.series, row.upstox_key)
                for row in rows
            }
        )
```

- [ ] **Step 4: Pollers**

`backend/src/paperbull/market_data/live/pollers.py`:
```python
from collections.abc import Awaitable, Callable, Sequence
from typing import Literal

from paperbull.market_data.live.keymap import KeyMap
from paperbull.market_data.live.store import Quote
from paperbull.market_data.upstox.client import UpstoxClient
from paperbull.market_data.yf.adapter import YFinanceAdapter
from paperbull.platform.clock import Clock

KeyMapLoader = Callable[[Sequence[int]], Awaitable[KeyMap]]


class UpstoxPoller:
    """Upstox REST LTP polling — the fallback used when the websocket is down."""

    name = "upstox_rest"
    mode: Literal["live"] = "live"

    def __init__(self, client: UpstoxClient, keymap: KeyMapLoader, clock: Clock) -> None:
        self._client = client
        self._keymap = keymap
        self._clock = clock

    async def quotes(self, instrument_ids: Sequence[int]) -> list[Quote]:
        keymap = await self._keymap(instrument_ids)
        by_key = keymap.upstox_keys()
        if not by_key:
            return []
        found = await self._client.ltp(list(by_key))
        now = self._clock.now()
        return [
            Quote(
                instrument_id=by_key[key],
                last_price=raw.last_price,
                close_price=raw.close_price,
                volume=raw.volume,
                ts=now,
                source=self.name,
                mode=self.mode,
            )
            for key, raw in found.items()
            if key in by_key
        ]


class YahooPoller:
    """Delayed Yahoo quotes: correct enough to show a chart, never labelled live."""

    name = "yfinance"
    mode: Literal["delayed"] = "delayed"

    def __init__(self, adapter: YFinanceAdapter, keymap: KeyMapLoader) -> None:
        self._adapter = adapter
        self._keymap = keymap

    async def quotes(self, instrument_ids: Sequence[int]) -> list[Quote]:
        keymap = await self._keymap(instrument_ids)
        by_symbol = keymap.yahoo_symbols()
        if not by_symbol:
            return []
        found = await self._adapter.quotes_for_symbols(list(by_symbol))
        return [
            Quote(
                instrument_id=by_symbol[symbol],
                last_price=raw.last_price,
                close_price=raw.close_price,
                volume=None,
                ts=raw.as_of,
                source=self.name,
                mode=self.mode,
            )
            for symbol, raw in found.items()
            if symbol in by_symbol
        ]
```

- [ ] **Step 5: The streamer**

`backend/src/paperbull/market_data/live/streamer.py`:
```python
import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import timedelta

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import async_sessionmaker

from paperbull.config import Settings
from paperbull.market_data.calendar.repository import load_calendar
from paperbull.market_data.candles.queries import write_minute_candles
from paperbull.market_data.live.aggregator import MinuteAggregator, minute_bucket
from paperbull.market_data.live.keymap import KeyMap, load_keymap
from paperbull.market_data.live.pollers import UpstoxPoller, YahooPoller
from paperbull.market_data.live.replay import ReplaySource
from paperbull.market_data.live.store import FeedStatus, Quote, TickStore
from paperbull.market_data.sources.protocols import LiveQuoteSource
from paperbull.market_data.sources.router import SourceRouter
from paperbull.market_data.upstox.client import UpstoxClient
from paperbull.market_data.upstox.feed import FeedConfig, UpstoxFeed
from paperbull.market_data.yf.adapter import YFinanceAdapter
from paperbull.platform.clock import IST, Clock, SystemClock

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class StreamerConfig:
    poll_interval: float = 3.0
    flush_interval: float = 60.0
    pre_open_grace: timedelta = timedelta(minutes=10)
    post_close_grace: timedelta = timedelta(minutes=10)
    backoff_seconds: tuple[float, ...] = (1.0, 2.0, 5.0, 15.0, 30.0)


@dataclass
class Streamer:
    store: TickStore
    sessionmaker: async_sessionmaker
    clock: Clock
    poll_router: SourceRouter[LiveQuoteSource]
    feed: UpstoxFeed | None = None
    config: StreamerConfig = field(default_factory=StreamerConfig)
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    always_on: bool = False
    _aggregator: MinuteAggregator = field(default_factory=MinuteAggregator)
    _feed_healthy: bool = False

    async def market_open(self) -> bool:
        if self.always_on:
            return True
        async with self.sessionmaker() as session:
            calendar = await load_calendar(session)
        now = self.clock.now()
        # The calendar is keyed by IST trading day; `session()` returns UTC boundaries.
        session_today = calendar.session(now.astimezone(IST).date())
        if session_today is None:
            return False
        return (
            session_today.opens_at - self.config.pre_open_grace
            <= now
            < session_today.closes_at + self.config.post_close_grace
        )

    async def _record(self, quotes: Sequence[Quote]) -> None:
        for quote in quotes:
            self._aggregator.add(quote)
        await self.store.publish(quotes)

    async def poll_once(self) -> str:
        if self._feed_healthy:
            return ""
        if not await self.market_open():
            await self.store.set_status(
                FeedStatus(
                    state="off",
                    source="",
                    mode=None,
                    since=self.clock.now(),
                    detail="market closed",
                    market_open=False,
                )
            )
            return ""
        ids = sorted(await self.store.interested())
        if not ids:
            await self.store.set_status(
                FeedStatus(
                    state="off",
                    source="",
                    mode=None,
                    since=self.clock.now(),
                    detail="no subscribers",
                    market_open=True,
                )
            )
            return ""
        try:
            name, quotes = await self.poll_router.run(lambda source: source.quotes(ids))
        except Exception as exc:  # every source failed
            log.warning("live poll failed: %s", exc)
            await self.store.set_status(
                FeedStatus(
                    state="stale",
                    source="",
                    mode=None,
                    since=self.clock.now(),
                    detail=str(exc)[:200],
                    market_open=True,
                )
            )
            return ""
        await self._record(quotes)
        mode = quotes[0].mode if quotes else "delayed"
        await self.store.set_status(
            FeedStatus(
                state="live" if mode == "live" else "delayed",
                source=name,
                mode=mode,
                since=self.clock.now(),
                detail=f"quotes={len(quotes)} watching={len(ids)}",
                market_open=True,
            )
        )
        return name

    async def poll_loop(self, *, iterations: int | None = None) -> None:
        done = 0
        while iterations is None or done < iterations:
            await self.poll_once()
            done += 1
            await self.sleep(self.config.poll_interval)

    async def flush_once(self) -> int:
        rows = self._aggregator.drain(before=minute_bucket(self.clock.now()))
        if not rows:
            return 0
        async with self.sessionmaker() as session:
            return await write_minute_candles(session, rows, source="live")

    async def flush_loop(self, *, iterations: int | None = None) -> None:
        done = 0
        while iterations is None or done < iterations:
            try:
                await self.flush_once()
            except Exception:
                log.exception("minute-candle flush failed")
            done += 1
            await self.sleep(self.config.flush_interval)

    async def feed_loop(self, *, iterations: int | None = None) -> None:
        if self.feed is None:
            return
        attempt = 0
        done = 0
        while iterations is None or done < iterations:
            done += 1
            try:
                await self._consume_feed()
                attempt = 0
            except Exception as exc:
                self._feed_healthy = False
                log.warning("websocket feed dropped: %s", exc)
                await self.store.set_status(
                    FeedStatus(
                        state="stale",
                        source="upstox_ws",
                        mode=None,
                        since=self.clock.now(),
                        detail=f"reconnecting: {exc}"[:200],
                        market_open=None,
                    )
                )
                delay = self.config.backoff_seconds[min(attempt, len(self.config.backoff_seconds) - 1)]
                attempt += 1
                await self.sleep(delay)

    async def _consume_feed(self) -> None:
        assert self.feed is not None
        keymap_cache: KeyMap = KeyMap({})
        cached_ids: set[int] = set()

        def wanted_keys() -> set[str]:
            return set(keymap_cache.upstox_keys())

        async for message in self.feed.stream(wanted_keys):
            ids = await self.store.interested()
            if ids != cached_ids:
                keymap_cache = await load_keymap(self.sessionmaker, sorted(ids))
                cached_ids = ids
            by_key = keymap_cache.upstox_keys()
            if message.market_open is False:
                self._feed_healthy = False
                await self.store.set_status(
                    FeedStatus(
                        state="off",
                        source="upstox_ws",
                        mode="live",
                        since=self.clock.now(),
                        detail="exchange reports the segment closed",
                        market_open=False,
                    )
                )
                continue
            quotes = [
                Quote(
                    instrument_id=by_key[tick.upstox_key],
                    last_price=tick.last_price,
                    close_price=tick.close_price,
                    volume=tick.volume,
                    ts=tick.ts,
                    source=tick.source,
                    mode="live",
                )
                for tick in message.ticks
                if tick.upstox_key in by_key
            ]
            await self._record(quotes)
            self._feed_healthy = True
            await self.store.set_status(
                FeedStatus(
                    state="live",
                    source="upstox_ws",
                    mode="live",
                    since=self.clock.now(),
                    detail=f"subscribed={len(by_key)}",
                    market_open=True,
                )
            )

    async def run(self) -> None:
        async with asyncio.TaskGroup() as group:
            group.create_task(self.poll_loop())
            group.create_task(self.flush_loop())
            if self.feed is not None:
                group.create_task(self.feed_loop())


def build_streamer(
    settings: Settings,
    sessionmaker: async_sessionmaker,
    redis: Redis,
    clock: Clock | None = None,
) -> Streamer | None:
    if settings.live_source == "off":
        return None
    clock = clock or SystemClock()
    store = TickStore(
        redis,
        clock,
        quote_ttl_seconds=settings.live_quote_ttl_seconds,
        interest_ttl_seconds=settings.live_interest_ttl_seconds,
    )

    async def keymap(ids: Sequence[int]) -> KeyMap:
        return await load_keymap(sessionmaker, ids)

    replay = ReplaySource(sessionmaker, clock, speed=settings.replay_speed)
    sources: list[LiveQuoteSource] = []
    feed: UpstoxFeed | None = None
    if settings.live_source == "auto":
        if settings.upstox_enabled:
            client = UpstoxClient(settings.upstox_access_token, base_url=settings.upstox_base_url)
            sources.append(UpstoxPoller(client, keymap, clock))
            feed = UpstoxFeed(FeedConfig(token=settings.upstox_access_token), clock=clock)
        sources.append(YahooPoller(YFinanceAdapter(clock=clock), keymap))
    sources.append(replay)

    return Streamer(
        store=store,
        sessionmaker=sessionmaker,
        clock=clock,
        poll_router=SourceRouter("live_quotes", sources, clock),
        feed=feed,
        config=StreamerConfig(poll_interval=settings.live_poll_interval_seconds),
        always_on=settings.live_source == "replay",
    )
```

One note for the implementer: `UpstoxPoller` holds an `UpstoxClient`, which Task 5 built as an async context manager, but `build_streamer` is synchronous and the client must outlive it. Give `UpstoxClient` a lazy client instead — in `_get`, replace the `assert self._client is not None` with:
```python
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=15.0,
                headers={"Authorization": f"Bearer {self._token}", "Accept": "application/json"},
            )
```
and move the same construction out of `__aenter__` so both entry paths share it. Task 5's tests keep passing (they use `async with`), and the streamer gets a client created on first poll and released when the process exits.

`backend/src/paperbull/market_data/live/__main__.py`:
```python
import asyncio
import logging

from redis.asyncio import Redis

from paperbull.config import get_settings
from paperbull.market_data.live.streamer import build_streamer
from paperbull.platform.db import make_engine, make_sessionmaker
from paperbull.platform.logging import configure_logging

log = logging.getLogger(__name__)


async def amain() -> None:
    settings = get_settings()
    configure_logging(settings.log_level)
    engine = make_engine(settings.database_url)
    redis = Redis.from_url(settings.redis_url)
    try:
        streamer = build_streamer(settings, make_sessionmaker(engine), redis)
        if streamer is None:
            log.info("streamer disabled (PAPERBULL_LIVE_SOURCE=off)")
            return
        log.info("streamer starting (source=%s)", settings.live_source)
        await streamer.run()
    finally:
        await redis.aclose()
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(amain())
```

Add `live_poll_interval_seconds: float = 3.0` to `Settings`.

- [ ] **Step 6: Compose service and Make target**

`docker-compose.yml` — copy the `worker` service and change the command (same image, same env block plus the Upstox and live variables):
```yaml
  streamer:
    <<: *backend
    command: python -m paperbull.market_data.live
    depends_on:
      db: {condition: service_healthy}
      redis: {condition: service_started}
```
(if the compose file does not already use a `&backend` anchor, duplicate the `worker` service's `build`, `env` and `volumes` blocks verbatim instead of introducing one).

`Makefile`:
```makefile
streamer:
	docker compose up -d streamer && docker compose logs -f streamer
```

- [ ] **Step 7: Run tests**

Run: `cd backend && uv run pytest tests/market_data/test_streamer.py -v && uv run mypy && uv run ruff check . && uv run ruff format --check .`
Expected: 7 passed; mypy/ruff clean.

- [ ] **Step 8: Smoke test against the compose stack**

Run: `PAPERBULL_LIVE_SOURCE=replay docker compose up -d streamer && sleep 5 && docker compose logs --tail=20 streamer`
Expected: "streamer starting (source=replay)" and no traceback. Then:
Run: `docker compose exec -T redis redis-cli HGETALL pb:feed`
Expected: `state` = `off` with `detail` = `no subscribers` (nothing is watching yet — the API registers interest in Task 14).

- [ ] **Step 9: Commit**

```bash
git add backend/src/paperbull/market_data/live backend/src/paperbull/config.py backend/tests/market_data/test_streamer.py docker-compose.yml Makefile
git commit -m "feat(market_data): add the live streamer process with websocket, poll and replay sources"
```

---

### Task 13: Market series — indices, India VIX, put-call ratio, FII/DII, global cues

**Files:**
- Create: `backend/alembic/versions/0010_market_series.py`, `backend/src/paperbull/market_data/series/__init__.py`, `backend/src/paperbull/market_data/series/models.py`, `backend/src/paperbull/market_data/series/keys.py`, `backend/src/paperbull/market_data/series/repository.py`, `backend/tests/market_data/test_market_series.py`, `backend/tests/market_data/fixtures/ind_close_all_11092026.csv`, `backend/tests/market_data/fixtures/fiidii_20260918.json`
- Modify: `backend/src/paperbull/market_data/nse/urls.py`, `backend/src/paperbull/market_data/nse/parsers.py`, `backend/src/paperbull/market_data/jobs.py`, `backend/src/paperbull/worker/tasks.py`, `backend/src/paperbull/worker/celery_app.py`

**Interfaces:**
- Consumes: `NseHttp`, `NotPublished`, `JobDeps`, `SkipJob`, `YFinanceAdapter` (Task 6).
- Produces:
  - `series/models.py`: `class MarketSeriesPoint(Base)` on `market_series` — `series_key String(32)` PK, `trade_date Date` PK, `value Numeric(20,6)`, `open/high/low Numeric(18,4)` nullable, `source String(16)`, `updated_at DateTime(timezone=True)`.
  - `series/keys.py`: `NIFTY_50 = "index:nifty_50"`, `NIFTY_BANK`, `NIFTY_500`, `NIFTY_MIDCAP_150`, `NIFTY_SMALLCAP_250`, `INDIA_VIX = "india_vix"`, `PCR_NIFTY = "pcr:nifty"`, `FII_NET = "flow:fii_net"`, `DII_NET = "flow:dii_net"`, `SP500 = "global:sp500"`, `NASDAQ`, `USDINR`, `BRENT`, `UST10Y`; `TRACKED_INDICES: dict[str, str]` mapping the CSV's `Index Name` to a key; `GLOBAL_TICKERS: dict[str, str]` mapping a yfinance ticker to a key; `def index_key(name: str) -> str` (slug: lower-case, non-alphanumerics collapsed to `_`).
  - `series/repository.py`: `@dataclass(frozen=True) class SeriesPoint: series_key: str; trade_date: date; value: Decimal; open: Decimal | None = None; high: Decimal | None = None; low: Decimal | None = None`; `async def upsert_points(session, points: Sequence[SeriesPoint], *, source: str, clock: Clock) -> int`; `async def load_series(session, keys: Sequence[str], start: date, end: date) -> dict[str, list[MarketSeriesPoint]]`; `async def latest_points(session, keys: Sequence[str]) -> dict[str, MarketSeriesPoint]`.
  - `nse/urls.py`: `def index_close_url(day: date) -> str` → `{ARCHIVES}/content/indices/ind_close_all_{day:%d%m%Y}.csv`; `def fo_bhavcopy_url(day: date) -> str` → `{ARCHIVES}/content/fo/BhavCopy_NSE_FO_0_0_0_{day:%Y%m%d}_F_0000.csv.zip`; `FII_DII_URL = f"{WWW}/api/fiidiiTradeReact"`.
  - `nse/parsers.py`: `@dataclass(frozen=True) class IndexRow: name: str; day: date; open: Decimal | None; high: Decimal | None; low: Decimal | None; close: Decimal`; `def parse_index_close(text: str) -> list[IndexRow]` (treats `-` and `""` as missing; skips rows whose close will not parse); `def parse_fo_pcr(data: bytes, *, symbol: str = "NIFTY") -> Decimal | None` (sums `OpnIntrst` by `OptnTp` over `FinInstrmTp` starting with `OPTIDX`, returns `PE/CE` to 4 dp, `None` when CE OI is zero); `@dataclass(frozen=True) class FlowRow: category: str; day: date; net_value: Decimal`; `def parse_fii_dii(payload: object) -> list[FlowRow]` (`"FII/FPI"` → `fii`, `"DII"` → `dii`; dates are `%d-%b-%Y`).
  - `jobs.py`: `sync_market_series`, `sync_market_flows`, `sync_global_cues` (all `MarketJob`s). `JobDeps` gains `yahoo: YFinanceAdapter | None = None`.
  - Celery tasks `paperbull.market_series_sync`, `paperbull.market_flows_sync`, `paperbull.global_cues_sync`; Beat entries `market-series-1900` (19:00 IST), `market-series-retry-2130` (21:30), `market-flows-1945` (19:45), `market-flows-retry-2200` (22:00), `global-cues-0600` (06:00).

- [ ] **Step 1: Fixtures**

`backend/tests/market_data/fixtures/ind_close_all_11092026.csv` (real header, four rows — copy the header verbatim):
```csv
Index Name,Index Date,Open Index Value,High Index Value,Low Index Value,Closing Index Value,Points Change,Change(%),Volume,Turnover (Rs. Cr.),P/E,P/B,Div Yield
Nifty 50,11-09-2026,23270.30,23392.65,23205.40,23358.90,105.60,0.45,247365478,26451.33,22.31,3.62,1.28
Nifty Bank,11-09-2026,50120.55,50488.10,50011.25,50402.75,289.40,0.58,112893456,18220.11,14.02,2.85,1.02
India VIX,11-09-2026,11.7950,12.5650,11.0225,12.2900,0.49,4.15,-,-,-,-,-
Nifty Next 50,11-09-2026,64210.15,64533.90,64008.70,64488.25,275.10,0.43,88213445,7712.09,19.84,4.11,1.44
```

`backend/tests/market_data/fixtures/fiidii_20260918.json`:
```json
[
  {"category": "DII", "date": "18-Sep-2026", "buyValue": "17310.04", "sellValue": "16290.35", "netValue": "1019.69"},
  {"category": "FII/FPI", "date": "18-Sep-2026", "buyValue": "12044.19", "sellValue": "13512.77", "netValue": "-1468.58"}
]
```

- [ ] **Step 2: Write the failing tests**

`backend/tests/market_data/test_market_series.py`:
```python
import io
import json
import zipfile
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.nse.parsers import parse_fii_dii, parse_fo_pcr, parse_index_close
from paperbull.market_data.series import keys
from paperbull.market_data.series.repository import SeriesPoint, latest_points, load_series, upsert_points
from paperbull.platform.clock import FakeClock

FIXTURES = Path(__file__).parent / "fixtures"
CLOCK = FakeClock(datetime(2026, 9, 11, 13, 30, tzinfo=UTC))


def test_index_key_slugs_names() -> None:
    assert keys.index_key("Nifty 50") == "index:nifty_50"
    assert keys.index_key("Nifty Midcap 150") == "index:nifty_midcap_150"


def test_parse_index_close_reads_indices_and_vix() -> None:
    rows = parse_index_close((FIXTURES / "ind_close_all_11092026.csv").read_text())
    by_name = {row.name: row for row in rows}
    assert by_name["Nifty 50"].close == Decimal("23358.90")
    assert by_name["Nifty 50"].day == date(2026, 9, 11)
    vix = by_name["India VIX"]
    assert vix.close == Decimal("12.2900") and vix.high == Decimal("12.5650")


def test_parse_fo_pcr_divides_put_oi_by_call_oi() -> None:
    header = "TradDt,TckrSymb,FinInstrmTp,OptnTp,OpnIntrst\n"
    body = (
        "2026-09-11,NIFTY,OPTIDX,CE,328505295\n"
        "2026-09-11,NIFTY,OPTIDX,PE,330545225\n"
        "2026-09-11,RELIANCE,OPTSTK,PE,999999\n"
        "2026-09-11,NIFTY,FUTIDX,,120000\n"
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("BhavCopy_NSE_FO_0_0_0_20260911_F_0000.csv", header + body)
    assert parse_fo_pcr(buffer.getvalue()) == Decimal("1.0062")


def test_parse_fo_pcr_returns_none_without_call_oi() -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("x.csv", "TradDt,TckrSymb,FinInstrmTp,OptnTp,OpnIntrst\n")
    assert parse_fo_pcr(buffer.getvalue()) is None


def test_parse_fii_dii_reads_net_values() -> None:
    payload = json.loads((FIXTURES / "fiidii_20260918.json").read_text())
    rows = {row.category: row for row in parse_fii_dii(payload)}
    assert rows["fii"].net_value == Decimal("-1468.58")
    assert rows["dii"].net_value == Decimal("1019.69")
    assert rows["fii"].day == date(2026, 9, 18)


async def test_upsert_is_idempotent_and_updates(db_session: AsyncSession) -> None:
    point = SeriesPoint(keys.NIFTY_50, date(2026, 9, 11), Decimal("23358.90"), Decimal("23270.30"), Decimal("23392.65"), Decimal("23205.40"))
    assert await upsert_points(db_session, [point], source="nse", clock=CLOCK) == 1
    revised = SeriesPoint(keys.NIFTY_50, date(2026, 9, 11), Decimal("23360.00"))
    assert await upsert_points(db_session, [revised], source="nse", clock=CLOCK) == 1

    stored = await load_series(db_session, [keys.NIFTY_50], date(2026, 9, 1), date(2026, 9, 30))
    assert len(stored[keys.NIFTY_50]) == 1
    assert stored[keys.NIFTY_50][0].value == Decimal("23360.000000")


async def test_latest_points_returns_the_newest_row_per_key(db_session: AsyncSession) -> None:
    await upsert_points(
        db_session,
        [
            SeriesPoint(keys.INDIA_VIX, date(2026, 9, 10), Decimal("11.80")),
            SeriesPoint(keys.INDIA_VIX, date(2026, 9, 11), Decimal("12.29")),
            SeriesPoint(keys.FII_NET, date(2026, 9, 11), Decimal("-1468.58")),
        ],
        source="nse",
        clock=CLOCK,
    )
    latest = await latest_points(db_session, [keys.INDIA_VIX, keys.FII_NET, keys.PCR_NIFTY])
    assert latest[keys.INDIA_VIX].trade_date == date(2026, 9, 11)
    assert latest[keys.FII_NET].value == Decimal("-1468.580000")
    assert keys.PCR_NIFTY not in latest
```

Append to the existing `backend/tests/market_data/test_jobs.py` (it already has a `FakeHttp` and a `deps(...)` helper — reuse them; adapt the constructor calls to the real ones in that file):
```python
async def test_market_series_job_writes_indices_vix_and_pcr(db_session, fake_http) -> None:
    fake_http.bodies[index_close_url(date(2026, 9, 11))] = (
        FIXTURES / "ind_close_all_11092026.csv"
    ).read_bytes()
    fake_http.bodies[fo_bhavcopy_url(date(2026, 9, 11))] = fo_zip_bytes()

    detail = await sync_market_series(db_session, deps(fake_http), date(2026, 9, 11))
    assert "indices=" in detail and "pcr=" in detail

    latest = await latest_points(db_session, [keys.NIFTY_50, keys.INDIA_VIX, keys.PCR_NIFTY])
    assert latest[keys.NIFTY_50].value == Decimal("23358.900000")
    assert latest[keys.INDIA_VIX].value == Decimal("12.290000")
    assert latest[keys.PCR_NIFTY].value == Decimal("1.006200")


async def test_market_series_job_skips_when_nse_has_not_published(db_session, fake_http) -> None:
    fake_http.missing.add(index_close_url(date(2026, 9, 11)))
    with pytest.raises(SkipJob):
        await sync_market_series(db_session, deps(fake_http), date(2026, 9, 11))


async def test_flows_job_uses_the_payloads_own_date(db_session, fake_http) -> None:
    fake_http.json_bodies[FII_DII_URL] = json.loads((FIXTURES / "fiidii_20260918.json").read_text())
    detail = await sync_market_flows(db_session, deps(fake_http), date(2026, 9, 19))
    assert "fii=-1468.58" in detail
    latest = await latest_points(db_session, [keys.FII_NET])
    assert latest[keys.FII_NET].trade_date == date(2026, 9, 18)  # not the job's trading date


async def test_global_cues_job_is_a_no_op_without_yfinance(db_session, fake_http) -> None:
    detail = await sync_global_cues(db_session, deps(fake_http, yahoo=None), date(2026, 9, 11))
    assert detail == "skipped=yfinance unavailable"
```

- [ ] **Step 3: Run to verify failure**

Run: `cd backend && uv run pytest tests/market_data/test_market_series.py tests/market_data/test_jobs.py -v`
Expected: FAIL — `paperbull.market_data.series` missing.

- [ ] **Step 4: Migration**

`backend/alembic/versions/0010_market_series.py`:
```python
"""market series (indices, vix, pcr, flows, global cues)

Revision ID: 0010
Revises: 0009
"""

import sqlalchemy as sa
from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "market_series",
        sa.Column("series_key", sa.String(32), primary_key=True),
        sa.Column("trade_date", sa.Date(), primary_key=True),
        sa.Column("value", sa.Numeric(20, 6), nullable=False),
        sa.Column("open", sa.Numeric(18, 4), nullable=True),
        sa.Column("high", sa.Numeric(18, 4), nullable=True),
        sa.Column("low", sa.Numeric(18, 4), nullable=True),
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_market_series_date", "market_series", ["trade_date"])


def downgrade() -> None:
    op.drop_index("ix_market_series_date", table_name="market_series")
    op.drop_table("market_series")
```

- [ ] **Step 5: Keys, model and repository**

`backend/src/paperbull/market_data/series/__init__.py`: empty.

`backend/src/paperbull/market_data/series/keys.py`:
```python
import re

_SLUG = re.compile(r"[^a-z0-9]+")


def index_key(name: str) -> str:
    return "index:" + _SLUG.sub("_", name.strip().lower()).strip("_")


NIFTY_50 = index_key("Nifty 50")
NIFTY_BANK = index_key("Nifty Bank")
NIFTY_NEXT_50 = index_key("Nifty Next 50")
NIFTY_500 = index_key("Nifty 500")
NIFTY_MIDCAP_150 = index_key("Nifty Midcap 150")
NIFTY_SMALLCAP_250 = index_key("Nifty Smallcap 250")

INDIA_VIX = "india_vix"
PCR_NIFTY = "pcr:nifty"
FII_NET = "flow:fii_net"
DII_NET = "flow:dii_net"

SP500 = "global:sp500"
NASDAQ = "global:nasdaq"
USDINR = "global:usdinr"
BRENT = "global:brent"
UST10Y = "global:ust10y"

# Index names exactly as they appear in ind_close_all_DDMMYYYY.csv.
TRACKED_INDICES: dict[str, str] = {
    "Nifty 50": NIFTY_50,
    "Nifty Bank": NIFTY_BANK,
    "Nifty Next 50": NIFTY_NEXT_50,
    "Nifty 500": NIFTY_500,
    "Nifty Midcap 150": NIFTY_MIDCAP_150,
    "Nifty Smallcap 250": NIFTY_SMALLCAP_250,
    "India VIX": INDIA_VIX,
}

GLOBAL_TICKERS: dict[str, str] = {
    "^GSPC": SP500,
    "^IXIC": NASDAQ,
    "INR=X": USDINR,
    "BZ=F": BRENT,
    "^TNX": UST10Y,
}
```

`backend/src/paperbull/market_data/series/models.py`:
```python
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import Date, DateTime, Numeric, String
from sqlalchemy.orm import Mapped, mapped_column

from paperbull.platform.db import Base


class MarketSeriesPoint(Base):
    __tablename__ = "market_series"

    series_key: Mapped[str] = mapped_column(String(32), primary_key=True)
    trade_date: Mapped[date] = mapped_column(Date, primary_key=True)
    value: Mapped[Decimal] = mapped_column(Numeric(20, 6))
    open: Mapped[Decimal | None] = mapped_column(Numeric(18, 4), nullable=True)
    high: Mapped[Decimal | None] = mapped_column(Numeric(18, 4), nullable=True)
    low: Mapped[Decimal | None] = mapped_column(Numeric(18, 4), nullable=True)
    source: Mapped[str] = mapped_column(String(16))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
```

`backend/src/paperbull/market_data/series/repository.py`:
```python
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.series.models import MarketSeriesPoint
from paperbull.platform.clock import Clock


@dataclass(frozen=True)
class SeriesPoint:
    series_key: str
    trade_date: date
    value: Decimal
    open: Decimal | None = None
    high: Decimal | None = None
    low: Decimal | None = None


async def upsert_points(
    session: AsyncSession, points: Sequence[SeriesPoint], *, source: str, clock: Clock
) -> int:
    if not points:
        return 0
    now = clock.now()
    stmt = insert(MarketSeriesPoint).values(
        [
            {
                "series_key": p.series_key,
                "trade_date": p.trade_date,
                "value": p.value,
                "open": p.open,
                "high": p.high,
                "low": p.low,
                "source": source,
                "updated_at": now,
            }
            for p in points
        ]
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=[MarketSeriesPoint.series_key, MarketSeriesPoint.trade_date],
        set_={
            "value": stmt.excluded.value,
            "open": stmt.excluded.open,
            "high": stmt.excluded.high,
            "low": stmt.excluded.low,
            "source": stmt.excluded.source,
            "updated_at": stmt.excluded.updated_at,
        },
    )
    await session.execute(stmt)
    await session.commit()
    return len(points)


async def load_series(
    session: AsyncSession, series_keys: Sequence[str], start: date, end: date
) -> dict[str, list[MarketSeriesPoint]]:
    rows = await session.scalars(
        select(MarketSeriesPoint)
        .where(
            MarketSeriesPoint.series_key.in_(series_keys),
            MarketSeriesPoint.trade_date >= start,
            MarketSeriesPoint.trade_date <= end,
        )
        .order_by(MarketSeriesPoint.series_key, MarketSeriesPoint.trade_date)
    )
    grouped: dict[str, list[MarketSeriesPoint]] = {}
    for row in rows:
        grouped.setdefault(row.series_key, []).append(row)
    return grouped


async def latest_points(
    session: AsyncSession, series_keys: Sequence[str]
) -> dict[str, MarketSeriesPoint]:
    if not series_keys:
        return {}
    newest = (
        select(
            MarketSeriesPoint.series_key,
            func.max(MarketSeriesPoint.trade_date).label("trade_date"),
        )
        .where(MarketSeriesPoint.series_key.in_(series_keys))
        .group_by(MarketSeriesPoint.series_key)
        .subquery()
    )
    rows = await session.scalars(
        select(MarketSeriesPoint).join(
            newest,
            (MarketSeriesPoint.series_key == newest.c.series_key)
            & (MarketSeriesPoint.trade_date == newest.c.trade_date),
        )
    )
    return {row.series_key: row for row in rows}
```

- [ ] **Step 6: Parsers and URLs**

Add to `backend/src/paperbull/market_data/nse/urls.py`:
```python
FII_DII_URL = f"{WWW}/api/fiidiiTradeReact"


def index_close_url(day: date) -> str:
    return f"{ARCHIVES}/content/indices/ind_close_all_{day:%d%m%Y}.csv"


def fo_bhavcopy_url(day: date) -> str:
    return f"{ARCHIVES}/content/fo/BhavCopy_NSE_FO_0_0_0_{day:%Y%m%d}_F_0000.csv.zip"
```

Add to `backend/src/paperbull/market_data/nse/parsers.py` (reuse the module's existing `_decimal`/`_read_zip` helpers if they exist — check first and do not duplicate them):
```python
@dataclass(frozen=True)
class IndexRow:
    name: str
    day: date
    open: Decimal | None
    high: Decimal | None
    low: Decimal | None
    close: Decimal


@dataclass(frozen=True)
class FlowRow:
    category: str
    day: date
    net_value: Decimal


def _optional_decimal(raw: str | None) -> Decimal | None:
    text = (raw or "").strip()
    if text in ("", "-", "NA", "N/A"):
        return None
    try:
        return Decimal(text.replace(",", ""))
    except InvalidOperation:
        return None


def parse_index_close(text: str) -> list[IndexRow]:
    rows: list[IndexRow] = []
    for record in csv.DictReader(io.StringIO(text)):
        close = _optional_decimal(record.get("Closing Index Value"))
        name = (record.get("Index Name") or "").strip()
        raw_day = (record.get("Index Date") or "").strip()
        if close is None or not name or not raw_day:
            continue
        try:
            day = datetime.strptime(raw_day, "%d-%m-%Y").date()
        except ValueError:
            continue
        rows.append(
            IndexRow(
                name=name,
                day=day,
                open=_optional_decimal(record.get("Open Index Value")),
                high=_optional_decimal(record.get("High Index Value")),
                low=_optional_decimal(record.get("Low Index Value")),
                close=close,
            )
        )
    return rows


def parse_fo_pcr(data: bytes, *, symbol: str = "NIFTY") -> Decimal | None:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        name = next(n for n in archive.namelist() if n.lower().endswith(".csv"))
        text = archive.read(name).decode("utf-8-sig")
    call_oi = put_oi = Decimal(0)
    for record in csv.DictReader(io.StringIO(text)):
        if (record.get("TckrSymb") or "").strip() != symbol:
            continue
        if not (record.get("FinInstrmTp") or "").strip().startswith("OPTIDX"):
            continue
        oi = _optional_decimal(record.get("OpnIntrst")) or Decimal(0)
        option_type = (record.get("OptnTp") or "").strip().upper()
        if option_type == "CE":
            call_oi += oi
        elif option_type == "PE":
            put_oi += oi
    if call_oi == 0:
        return None
    return (put_oi / call_oi).quantize(Decimal("0.0001"))


def parse_fii_dii(payload: object) -> list[FlowRow]:
    if not isinstance(payload, list):
        raise ValueError("unexpected fii/dii payload")
    categories = {"FII/FPI": "fii", "FII": "fii", "DII": "dii"}
    rows: list[FlowRow] = []
    for entry in payload:
        if not isinstance(entry, dict):
            continue
        category = categories.get(str(entry.get("category", "")).strip())
        net = _optional_decimal(str(entry.get("netValue", "")))
        raw_day = str(entry.get("date", "")).strip()
        if category is None or net is None or not raw_day:
            continue
        try:
            day = datetime.strptime(raw_day, "%d-%b-%Y").date()
        except ValueError:
            continue
        rows.append(FlowRow(category=category, day=day, net_value=net))
    return rows
```

- [ ] **Step 7: Jobs**

In `backend/src/paperbull/market_data/jobs.py`, extend `JobDeps` (it already gained `assets` in Task 3):
```python
@dataclass(frozen=True)
class JobDeps:
    http: NseHttp
    clock: Clock
    assets: NseHttp
    yahoo: YFinanceAdapter | None = None
```
and add the three jobs:
```python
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
    indices = sum(1 for p in points if p.series_key.startswith("index:") or p.series_key == keys.INDIA_VIX)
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
        candles = await deps.yahoo.daily_candles(ticker, day - timedelta(days=7), day + timedelta(days=1))
        if not candles:
            continue
        last = candles[-1]
        points.append(
            SeriesPoint(key, last.ts.date(), last.close, last.open, last.high, last.low)
        )
    written = await upsert_points(session, points, source="yfinance", clock=deps.clock)
    return f"cues={written}/{len(keys.GLOBAL_TICKERS)}"
```
`sync_global_cues` never raises when Yahoo is down for one ticker — a missing cue is a gap, not a failed job; a total failure surfaces as `cues=0/5`.

In `backend/src/paperbull/worker/runtime.py`, build the adapter once and pass it in:
```python
            deps = JobDeps(http=http, clock=clock, assets=assets, yahoo=YFinanceAdapter(clock=clock))
```

- [ ] **Step 8: Celery wiring**

`backend/src/paperbull/worker/tasks.py` — add to `JOBS` and declare three tasks in the existing style:
```python
    "market_series_sync": sync_market_series,
    "market_flows_sync": sync_market_flows,
    "global_cues_sync": sync_global_cues,
```
```python
@celery_app.task(name="paperbull.market_series_sync")
def market_series_sync_task() -> str:
    return _run("market_series_sync")


@celery_app.task(name="paperbull.market_flows_sync")
def market_flows_sync_task() -> str:
    return _run("market_flows_sync")


@celery_app.task(name="paperbull.global_cues_sync")
def global_cues_sync_task() -> str:
    return _run("global_cues_sync")
```

`backend/src/paperbull/worker/celery_app.py` — add to `BEAT_SCHEDULE`:
```python
    "market-series-1900": {
        "task": "paperbull.market_series_sync",
        "schedule": crontab(minute=0, hour=19),
    },
    "market-series-retry-2130": {
        "task": "paperbull.market_series_sync",
        "schedule": crontab(minute=30, hour=21),
    },
    "market-flows-1945": {
        "task": "paperbull.market_flows_sync",
        "schedule": crontab(minute=45, hour=19),
    },
    "market-flows-retry-2200": {
        "task": "paperbull.market_flows_sync",
        "schedule": crontab(minute=0, hour=22),
    },
    "global-cues-0600": {
        "task": "paperbull.global_cues_sync",
        "schedule": crontab(minute=0, hour=6),
    },
```
Update the M1a test that asserts the number of Beat entries (it pins the count — find it with `grep -rn "BEAT_SCHEDULE" backend/tests`) to the new total, and keep its "every task name resolves to a registered Celery task" assertion passing.

- [ ] **Step 9: Run the migration and tests**

Run: `make migrate && cd backend && uv run pytest tests/market_data -v && uv run mypy && uv run ruff check . && uv run ruff format --check .`
Expected: all green.

- [ ] **Step 10: Live sanity check against NSE (network)**

Run: `cd backend && uv run python -c "
import asyncio
from datetime import date
from paperbull.config import get_settings
from paperbull.market_data.nse.http import NseHttp
from paperbull.market_data.nse.parsers import parse_index_close
from paperbull.market_data.nse.urls import index_close_url

async def main():
    s = get_settings()
    async with NseHttp(s.cache_dir, min_interval=s.nse_min_interval_seconds) as http:
        text = (await http.get_bytes(index_close_url(date(2026, 9, 18)), cache=True)).decode('utf-8-sig')
    rows = {r.name: r.close for r in parse_index_close(text)}
    print(rows.get('Nifty 50'), rows.get('India VIX'))
asyncio.run(main())"`
Expected: two numbers. If NSE has not published that date, try the previous trading day; if the archive is blocked from this network, note it and move on — the fixture tests are the gate.

- [ ] **Step 11: Commit**

```bash
git add backend/alembic/versions/0010_market_series.py backend/src/paperbull/market_data/series backend/src/paperbull/market_data/nse backend/src/paperbull/market_data/jobs.py backend/src/paperbull/worker backend/tests/market_data
git commit -m "feat(market_data): track indices, India VIX, PCR, FII/DII flows and global cues"
```

---

### Task 14: Live API — quotes, feed status, market mood, WebSocket relay

**Files:**
- Create: `backend/src/paperbull/market_data/live_routes.py`, `backend/src/paperbull/market_data/ws.py`, `backend/tests/api/test_live_api.py`, `backend/tests/api/test_live_ws.py`
- Modify: `backend/src/paperbull/api/app.py`, `backend/src/paperbull/api/deps.py`, `backend/src/paperbull/market_data/routes.py`

**Interfaces:**
- Consumes: `TickStore`, `Quote`, `FeedStatus` (Task 9); `latest_points`, `keys` (Task 13); `load_minute_candles` (Task 10); `AccountsService`, `SESSION_COOKIE`, `get_redis`, `get_clock` (M1a).
- Produces:
  - `deps.py`: `def get_tick_store(redis, clock, settings) -> TickStore` and `TickStoreDep = Annotated[TickStore, Depends(get_tick_store)]`.
  - `live_routes.py` (mounted under `/api/v1`, all endpoints require a session):
    - `GET /quotes?instrument_ids=1,2,3` → `QuotesOut{quotes: list[QuoteOut], feed: FeedOut}`; registers interest for every id requested (that is what tells the streamer to subscribe), caps the list at 100 ids, and returns only the ids that have a cached quote.
    - `GET /instruments/{instrument_id}/quote` → `QuoteOut` or 404 (`InstrumentNotFound`) — also registers interest.
    - `GET /market/feed` → `FeedOut{state, source, mode, since, detail, market_open, delayed, upstox_token_expires_on, upstox_token_days_left}` — `delayed` is `mode != "live"`; the two token fields are `None` unless `Settings.upstox_token_expires_on` is set, and `days_left` is computed against the IST date. **The token itself is never serialised.**
      **Staleness is decided here, not in Redis:** a stored status of `live`/`delayed` whose `since` is older than `Settings.stream_stale_after_seconds` (default 90) is reported as `stale` with `detail = "no update for Ns"`. That is what turns a crashed or killed streamer into a 🔴 badge instead of a price frozen behind a green one — the status hash simply stops being written.
    - `GET /market/mood` → `MarketMoodOut{as_of: date | None, points: list[MoodPointOut]}` where `MoodPointOut{key, label, value, change_pct, trade_date}`; built from `latest_points` over `[NIFTY_50, NIFTY_BANK, INDIA_VIX, PCR_NIFTY, FII_NET, DII_NET, SP500, USDINR, BRENT]`, with `change_pct` computed from the previous stored point of the same key (`None` when there is only one).
  - `ws.py`: `async def live_ticks(websocket: WebSocket) -> None` mounted at `/api/v1/ws`:
    - Authenticates from the `pb_session` cookie before `accept()`; on failure `await websocket.close(code=4401)` and return.
    - Accepts client frames `{"action": "subscribe", "instrument_ids": [1,2]}` and `{"action": "unsubscribe", …}`; the server keeps a per-connection id set, registers interest in Redis every `interest_refresh_seconds` (30) so the streamer keeps the subscription alive, and forwards matching ticks from the `pb:ticks` pub/sub channel as `{"type": "tick", "instrument_id": 1, "price": "1257.50", "change_pct": "-1.30", "ts": "…", "mode": "live", "source": "upstox_ws"}`.
    - Sends `{"type": "feed", …}` on connect and whenever the status hash changes (checked on the same 30 s tick).
    - `class TickRelay` holds the loop so it can be unit-tested without a real WebSocket: `TickRelay(store, pubsub, clock, *, interest_refresh_seconds: float = 30.0)` with `async def run(self, socket: SupportsWs, *, iterations: int | None = None)`.
  - `routes.py`: `interval` widens from `Literal["1d"]` (Task 2) to `Literal["1d", "1m"]`; `1m` serves from `candles_1m` with an IST-day interpretation of `from`/`to` and a 7-day cap (`InvalidDateRange("1-minute candles are limited to 7 days")`), returning the same `CandlesOut` shape with `trade_date` replaced by… — **no**: keep `CandleOut` as is for `1d` and add `MinuteCandleOut{ts, open, high, low, close, volume}` with `CandlesOut.candles: list[CandleOut] | list[MinuteCandleOut]`, so the generated TypeScript stays honest about which shape a caller gets.

- [ ] **Step 1: Write the failing HTTP tests**

`backend/tests/api/test_live_api.py` (use the existing `ApiHarness`/`signup` helpers from `tests/api/`):
```python
from datetime import UTC, date, datetime
from decimal import Decimal

from paperbull.market_data.live.store import FeedStatus, Quote, TickStore
from paperbull.market_data.series import keys
from paperbull.market_data.series.repository import SeriesPoint, upsert_points

NOW = datetime(2026, 9, 11, 9, 45, tzinfo=UTC)


def quote(instrument_id: int) -> Quote:
    return Quote(
        instrument_id=instrument_id,
        last_price=Decimal("1257.5"),
        close_price=Decimal("1274.0"),
        volume=8777736,
        ts=NOW,
        source="upstox_ws",
        mode="live",
    )


async def test_quotes_require_auth(api) -> None:
    assert (await api.client.get("/api/v1/quotes?instrument_ids=1")).status_code == 401


async def test_quotes_return_cached_prices_and_register_interest(api, redis_client) -> None:
    await signup(api.client, "a@example.com")
    store = TickStore(redis_client, api.clock)
    await store.publish([quote(1)])

    body = (await api.client.get("/api/v1/quotes?instrument_ids=1,2")).json()
    assert [q["instrument_id"] for q in body["quotes"]] == [1]
    assert body["quotes"][0]["price"] == "1257.5000"
    assert body["quotes"][0]["change_pct"] == "-1.30"
    assert body["feed"]["state"] == "off"  # nothing is streaming in tests
    assert await store.interested() == {1, 2}


async def test_quotes_reject_oversized_requests(api) -> None:
    await signup(api.client, "a@example.com")
    ids = ",".join(str(i) for i in range(1, 202))
    assert (await api.client.get(f"/api/v1/quotes?instrument_ids={ids}")).status_code == 422


async def test_feed_endpoint_reports_status_and_token_expiry(api, redis_client) -> None:
    await signup(api.client, "a@example.com")
    api.app.state.settings.upstox_token_expires_on = date(2026, 10, 1)
    await TickStore(redis_client, api.clock).set_status(
        FeedStatus("delayed", "yfinance", "delayed", NOW, "quotes=2", True)
    )
    body = (await api.client.get("/api/v1/market/feed")).json()
    assert body["state"] == "delayed" and body["delayed"] is True
    assert body["upstox_token_expires_on"] == "2026-10-01"
    assert body["upstox_token_days_left"] == 20
    assert "token" not in str(body).lower().replace("upstox_token_", "")


async def test_feed_reports_stale_when_the_streamer_stops_writing(api, redis_client) -> None:
    await signup(api.client, "a@example.com")
    stale_since = NOW - timedelta(seconds=200)
    await TickStore(redis_client, api.clock).set_status(
        FeedStatus("live", "upstox_ws", "live", stale_since, "subscribed=3", True)
    )
    api.clock.set(NOW)
    body = (await api.client.get("/api/v1/market/feed")).json()
    assert body["state"] == "stale" and body["delayed"] is True
    assert body["detail"] == "no update for 200s"


async def test_market_mood_returns_latest_points_with_change(api, db_session) -> None:
    await signup(api.client, "a@example.com")
    await upsert_points(
        db_session,
        [
            SeriesPoint(keys.NIFTY_50, date(2026, 9, 10), Decimal("23253.30")),
            SeriesPoint(keys.NIFTY_50, date(2026, 9, 11), Decimal("23358.90")),
            SeriesPoint(keys.INDIA_VIX, date(2026, 9, 11), Decimal("12.29")),
        ],
        source="nse",
        clock=api.clock,
    )
    body = (await api.client.get("/api/v1/market/mood")).json()
    points = {p["key"]: p for p in body["points"]}
    assert body["as_of"] == "2026-09-11"
    assert points[keys.NIFTY_50]["change_pct"] == "0.45"
    assert points[keys.INDIA_VIX]["change_pct"] is None
    assert points[keys.NIFTY_50]["label"] == "Nifty 50"


async def test_minute_candles_are_served_and_capped(api, db_session) -> None:
    await signup(api.client, "a@example.com")
    inst = await make_instrument(db_session, symbol="RELIANCE", isin="INE002A01018")
    response = await api.client.get(
        f"/api/v1/instruments/{inst.id}/candles?interval=1m&from=2026-09-11&to=2026-09-11"
    )
    assert response.status_code == 200 and response.json()["interval"] == "1m"

    too_wide = await api.client.get(
        f"/api/v1/instruments/{inst.id}/candles?interval=1m&from=2026-09-01&to=2026-09-30"
    )
    assert too_wide.status_code == 422
```

`backend/tests/api/test_live_ws.py`:
```python
import json

from paperbull.market_data.live.store import Quote, TickStore

from .test_live_api import NOW, quote


async def test_websocket_rejects_anonymous_clients(api) -> None:
    with pytest.raises(WebSocketDisconnect) as excinfo:
        with api.sync_client.websocket_connect("/api/v1/ws"):
            pass
    assert excinfo.value.code == 4401


async def test_websocket_streams_subscribed_ticks(api, redis_client) -> None:
    await signup(api.client, "a@example.com")
    with api.sync_client.websocket_connect("/api/v1/ws") as socket:
        assert json.loads(socket.receive_text())["type"] == "feed"
        socket.send_text(json.dumps({"action": "subscribe", "instrument_ids": [1]}))

        store = TickStore(redis_client, api.clock)
        await store.publish([quote(1), quote(2)])

        message = json.loads(socket.receive_text())
        assert message["type"] == "tick" and message["instrument_id"] == 1
        assert message["price"] == "1257.5"
        assert await store.interested() >= {1}
```
The WebSocket test needs Starlette's synchronous `TestClient` (async httpx clients cannot open WebSockets). Add a `sync_client` to `ApiHarness` built with `starlette.testclient.TestClient(app)`; if the async test session and the sync client fight over the event loop, mark this module `@pytest.mark.usefixtures(...)` and run the body in `anyio.to_thread.run_sync` — whichever the existing harness makes cleanest. If neither is workable inside 30 minutes, drop `test_websocket_streams_subscribed_ticks` to an integration test driven by the Playwright suite in Task 16 and keep `TickRelay` unit-tested directly (a fake socket object with `receive_text`/`send_text`), and say so in the report.

- [ ] **Step 2: Run to verify failure**

Run: `cd backend && uv run pytest tests/api/test_live_api.py tests/api/test_live_ws.py -v`
Expected: FAIL — 404s for the new routes.

- [ ] **Step 3: Dependency and error class**

Add to `backend/src/paperbull/market_data/errors.py`:
```python
class InvalidRequest(DomainError):
    code, status_code = "invalid_request", 422
```

Add to `backend/src/paperbull/api/deps.py`:
```python
def get_tick_store(
    redis: Annotated[Redis, Depends(get_redis)],
    clock: ClockDep,
    settings: AppSettings,
) -> TickStore:
    return TickStore(
        redis,
        clock,
        quote_ttl_seconds=settings.live_quote_ttl_seconds,
        interest_ttl_seconds=settings.live_interest_ttl_seconds,
    )


TickStoreDep = Annotated[TickStore, Depends(get_tick_store)]
```
and add `stream_stale_after_seconds: int = 90` to `Settings`.
(`ClockDep` is declared at the bottom of that module today — move the `ClockDep`/`Authed` aliases above `get_tick_store` rather than forward-referencing them.)

- [ ] **Step 4: HTTP routes**

`backend/src/paperbull/market_data/live_routes.py`:
```python
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Query
from pydantic import BaseModel

from paperbull.api.deps import AppSettings, Authed, ClockDep, DbSession, TickStoreDep
from paperbull.market_data.errors import InstrumentNotFound, InvalidRequest
from paperbull.market_data.instruments.service import InstrumentsService
from paperbull.market_data.live.store import Quote
from paperbull.market_data.series import keys
from paperbull.market_data.series.repository import load_series
from paperbull.platform.clock import IST

router = APIRouter(tags=["live"])
MAX_QUOTE_IDS = 100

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
        price=quote.last_price,
        close=quote.close_price,
        change_pct=quote.change_pct,
        volume=quote.volume,
        ts=quote.ts,
        source=quote.source,
        mode=quote.mode,
    )


def feed_out(status, settings, clock) -> FeedOut:  # type: ignore[no-untyped-def]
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
        return [int(p) for p in parts]
    except ValueError:
        raise InvalidRequest("instrument_ids must be integers") from None


@router.get("/quotes")
async def get_quotes(
    store: TickStoreDep,
    settings: AppSettings,
    clock: ClockDep,
    _: Authed,
    instrument_ids: Annotated[str, Query(min_length=1, max_length=1200)],
) -> QuotesOut:
    ids = _parse_ids(instrument_ids)
    await store.register_interest(ids)
    found = await store.get_many(ids)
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
    quote = await store.get(instrument_id)
    if quote is None:
        raise InstrumentNotFound(f"No live price for instrument {instrument_id} yet")
    return _quote_out(quote)


@router.get("/market/feed")
async def get_feed(
    store: TickStoreDep, settings: AppSettings, clock: ClockDep, _: Authed
) -> FeedOut:
    return feed_out(await store.status(), settings, clock)


@router.get("/market/mood")
async def get_mood(db: DbSession, clock: ClockDep, _: Authed) -> MarketMoodOut:
    today = clock.now().astimezone(IST).date()
    series = await load_series(db, list(MOOD_LABELS), today.replace(year=today.year - 1), today)
    points: list[MoodPointOut] = []
    for key, label in MOOD_LABELS.items():
        rows = series.get(key, [])
        if not rows:
            continue
        last = rows[-1]
        previous = rows[-2] if len(rows) > 1 else None
        change = None
        if previous is not None and previous.value != 0:
            change = ((last.value - previous.value) / previous.value * 100).quantize(Decimal("0.01"))
        points.append(
            MoodPointOut(
                key=key, label=label, value=last.value, change_pct=change, trade_date=last.trade_date
            )
        )
    return MarketMoodOut(
        as_of=max((p.trade_date for p in points), default=None), points=points
    )
```
`_quote_out` keeps `price` a `Decimal` so the JSON carries a string and no float rounding reaches the browser. The `feed_out` helper is deliberately module-level (not a method) because `ws.py` reuses it.

Give `feed_out` real annotations rather than the `# type: ignore` shown above — `(status: FeedStatus, settings: Settings, clock: Clock) -> FeedOut` — importing `FeedStatus`, `Settings` and `Clock` at the top; the ignore is there only to mark the line you must replace.

- [ ] **Step 5: WebSocket relay**

`backend/src/paperbull/market_data/ws.py`:
```python
import asyncio
import contextlib
import json
import logging
from dataclasses import dataclass, field
from datetime import timedelta

from fastapi import APIRouter, WebSocket
from redis.asyncio import Redis

from paperbull.accounts.service import AccountsService
from paperbull.api.deps import SESSION_COOKIE
from paperbull.market_data.live.store import FeedStatus, TickStore
from paperbull.market_data.live_routes import feed_out
from paperbull.platform.clock import Clock

log = logging.getLogger(__name__)
router = APIRouter()


@dataclass
class TickRelay:
    store: TickStore
    pubsub: object  # redis.asyncio.client.PubSub
    clock: Clock
    interest_refresh: timedelta = timedelta(seconds=30)
    subscribed: set[int] = field(default_factory=set)
    _last_status: FeedStatus | None = None

    def apply(self, frame: dict[str, object]) -> None:
        action = str(frame.get("action", ""))
        raw = frame.get("instrument_ids")
        ids = {int(i) for i in raw} if isinstance(raw, list) else set()
        if action == "subscribe":
            self.subscribed |= ids
        elif action == "unsubscribe":
            self.subscribed -= ids

    def tick_frame(self, raw: str) -> dict[str, object] | None:
        quote = TickStore.decode(raw)
        if quote.instrument_id not in self.subscribed:
            return None
        return {
            "type": "tick",
            "instrument_id": quote.instrument_id,
            "price": str(quote.last_price),
            "change_pct": None if quote.change_pct is None else str(quote.change_pct),
            "ts": quote.ts.isoformat(),
            "mode": quote.mode,
            "source": quote.source,
        }
```
and the endpoint, which wires a client-reader task, the pub/sub reader, and a 30-second heartbeat that refreshes interest and re-sends the feed status when it changes:
```python
@router.websocket("/ws")
async def live_ticks(websocket: WebSocket) -> None:
    app = websocket.app
    settings = app.state.settings
    clock: Clock = app.state.clock
    redis: Redis = app.state.redis

    token = websocket.cookies.get(SESSION_COOKIE)
    ctx = None
    if token:
        async with app.state.sessionmaker() as session:
            accounts = AccountsService(session, clock, timedelta(days=settings.session_ttl_days))
            ctx = await accounts.resolve_session(token)
    if ctx is None:
        await websocket.close(code=4401)
        return

    await websocket.accept()
    store = TickStore(
        redis,
        clock,
        quote_ttl_seconds=settings.live_quote_ttl_seconds,
        interest_ttl_seconds=settings.live_interest_ttl_seconds,
    )
    pubsub = redis.pubsub()
    await pubsub.subscribe(store.subscribe_channel())
    relay = TickRelay(store=store, pubsub=pubsub, clock=clock)

    async def send_feed() -> None:
        status = await store.status()
        if status != relay._last_status:
            relay._last_status = status
            await websocket.send_text(
                json.dumps({"type": "feed", **feed_out(status, settings, clock).model_dump(mode="json")})
            )

    async def read_client() -> None:
        while True:
            frame = json.loads(await websocket.receive_text())
            relay.apply(frame)
            await store.register_interest(sorted(relay.subscribed))

    async def pump_ticks() -> None:
        while True:
            message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
            if message is None:
                continue
            payload = message["data"]
            frame = relay.tick_frame(payload.decode() if isinstance(payload, bytes) else payload)
            if frame is not None:
                await websocket.send_text(json.dumps(frame))

    async def heartbeat() -> None:
        while True:
            await asyncio.sleep(relay.interest_refresh.total_seconds())
            if relay.subscribed:
                await store.register_interest(sorted(relay.subscribed))
            await send_feed()

    await send_feed()
    tasks = [asyncio.create_task(coro()) for coro in (read_client, pump_ticks, heartbeat)]
    try:
        done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            exc = task.exception()
            if exc is not None and not isinstance(exc, (asyncio.CancelledError,)):
                log.info("live websocket ended: %s", exc)
    finally:
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        await pubsub.aclose()
        with contextlib.suppress(Exception):
            await websocket.close()
```

- [ ] **Step 6: Minute candles on `/candles`**

In `backend/src/paperbull/market_data/routes.py`, widen the interval added in Task 2 and branch:
```python
MAX_MINUTE_RANGE_DAYS = 7


class MinuteCandleOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    ts: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int


class CandlesOut(BaseModel):
    instrument_id: int
    interval: Literal["1d", "1m"]
    adjusted: bool
    start: date
    end: date
    candles: list[CandleOut] | list[MinuteCandleOut]
```
and inside `get_candles`, after the existing range validation:
```python
    if interval == "1m":
        if (end - start).days > MAX_MINUTE_RANGE_DAYS:
            raise InvalidDateRange("1-minute candles are limited to 7 days")
        begin = datetime.combine(start, time.min, tzinfo=IST).astimezone(UTC)
        finish = datetime.combine(end + timedelta(days=1), time.min, tzinfo=IST).astimezone(UTC)
        minutes = await load_minute_candles(db, instrument_id, begin, finish)
        return CandlesOut(
            instrument_id=instrument_id,
            interval=interval,
            adjusted=False,  # intraday rows are raw prices; corporate actions apply to daily bars
            start=start,
            end=end,
            candles=[MinuteCandleOut.model_validate(c) for c in minutes],
        )
```

- [ ] **Step 7: Mount the routers**

In `backend/src/paperbull/api/app.py`:
```python
    api.include_router(live_router)
    api.include_router(ws_router)
```
(`ws_router` must be included on the `/api/v1` prefix router so the path is `/api/v1/ws`.)

- [ ] **Step 8: Run tests and regenerate the API types**

Run: `cd backend && uv run pytest tests -q && uv run mypy && uv run ruff check . && uv run ruff format --check .`
Expected: all green.

Run: `make api-types`
Expected: `frontend/src/api/schema.ts` and `frontend/src/api/openapi.json` pick up `QuoteOut`, `FeedOut`, `QuotesOut`, `MarketMoodOut`, `MinuteCandleOut`.

- [ ] **Step 9: Commit**

```bash
git add backend/src/paperbull/market_data/live_routes.py backend/src/paperbull/market_data/ws.py backend/src/paperbull/market_data/routes.py backend/src/paperbull/api backend/tests/api frontend/src/api
git commit -m "feat(api): serve live quotes, feed status, market mood and a tick websocket"
```

---

### Task 15: Frontend — live price, data-status badge, market mood, token banner

**Files:**
- Create: `frontend/src/lib/useLiveTicks.ts`, `frontend/src/lib/useLiveTicks.test.ts`, `frontend/src/components/DataStatusBadge.tsx`, `frontend/src/components/DataStatusBadge.test.tsx`, `frontend/src/components/LivePrice.tsx`, `frontend/src/components/LivePrice.test.tsx`, `frontend/src/components/MarketMood.tsx`, `frontend/src/components/MarketMood.test.tsx`, `frontend/src/test/socketMock.ts`
- Modify: `frontend/src/api/types.ts`, `frontend/src/api/marketData.ts`, `frontend/src/pages/StockPage.tsx`, `frontend/src/pages/StockPage.test.tsx`, `frontend/src/pages/DashboardPage.tsx`, `frontend/src/layout/AppShell.tsx`, `frontend/src/layout/AppShell.test.tsx`

**Interfaces:**
- Consumes: `GET /quotes`, `GET /market/feed`, `GET /market/mood`, `WS /api/v1/ws` (Task 14); the generated `components["schemas"]` types.
- Produces:
  - `api/types.ts`: `export type Quote = components["schemas"]["QuoteOut"]`, `FeedStatus = components["schemas"]["FeedOut"]`, `Quotes = components["schemas"]["QuotesOut"]`, `MarketMood = components["schemas"]["MarketMoodOut"]`, `MoodPoint = components["schemas"]["MoodPointOut"]`, `MinuteCandle = components["schemas"]["MinuteCandleOut"]`.
  - `api/marketData.ts`: `quotes(ids: number[])`, `feed()`, `mood()`.
  - `lib/useLiveTicks.ts`:
    - `export type LiveTick = { instrumentId: number; price: string; changePct: string | null; ts: string; mode: string; source: string }`
    - `export function useLiveTicks(instrumentIds: number[]): { ticks: Record<number, LiveTick>; feed: FeedStatus | null; connected: boolean }` — opens one WebSocket to `/api/v1/ws` (scheme derived from `window.location.protocol`), subscribes to the ids, reconnects with backoff `[1s, 2s, 5s, 10s, 30s]`, closes on unmount, and is a **no-op when `instrumentIds` is empty**.
    - `export function makeSocketUrl(location: { protocol: string; host: string }): string` — exported so the test can assert `wss:` on https.
  - `components/DataStatusBadge.tsx`: `DataStatusBadge({ feed }: { feed: FeedStatus | null })` — renders one pill with `role="status"`: 🟢 `Live` (state `live`), 🟡 `Delayed · <source>` (`delayed`), 🔴 `Stale — reconnecting` (`stale`), ⚪ `Market closed` (`off` with `market_open === false`), ⚪ `Not streaming` (any other `off`). Title attribute carries `feed.detail`.
  - `components/LivePrice.tsx`: `LivePrice({ instrumentId, fallbackClose, fallbackDate })` — seeds from `GET /quotes`, overlays WebSocket ticks, shows the price, the change vs previous close, a `DataStatusBadge`, and `As of <time>` in IST; when no quote exists it falls back to the passed EOD close with the label `Close on <date>`.
  - `components/MarketMood.tsx`: `MarketMood()` — a responsive strip of mood points for the dashboard; each tile shows label, value and signed change, green/red/slate.
  - `AppShell.tsx`: renders `<TokenBanner />` above `<main>` — an `role="alert"` bar shown only when `feed.upstox_token_days_left !== null && <= 30`, reading "Upstox data token expires in N days (YYYY-MM-DD). Generate a new Analytics Token and update PAPERBULL_UPSTOX_ACCESS_TOKEN." It is **dismissible per session** via `sessionStorage`.

- [ ] **Step 1: Socket test double**

`frontend/src/test/socketMock.ts`:
```ts
import { vi } from "vitest";

export class FakeSocket {
  static instances: FakeSocket[] = [];
  readyState = 0;
  sent: string[] = [];
  onopen: (() => void) | null = null;
  onmessage: ((event: { data: string }) => void) | null = null;
  onclose: (() => void) | null = null;
  onerror: (() => void) | null = null;

  constructor(public url: string) {
    FakeSocket.instances.push(this);
  }

  send(data: string) {
    this.sent.push(data);
  }

  close() {
    this.readyState = 3;
    this.onclose?.();
  }

  open() {
    this.readyState = 1;
    this.onopen?.();
  }

  emit(payload: unknown) {
    this.onmessage?.({ data: JSON.stringify(payload) });
  }
}

export function mockWebSocket() {
  FakeSocket.instances = [];
  vi.stubGlobal("WebSocket", FakeSocket as unknown as typeof WebSocket);
  return FakeSocket;
}
```

- [ ] **Step 2: Write the failing tests**

`frontend/src/lib/useLiveTicks.test.ts`:
```ts
import { act, renderHook, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { FakeSocket, mockWebSocket } from "../test/socketMock";
import { makeSocketUrl, useLiveTicks } from "./useLiveTicks";

afterEach(() => vi.unstubAllGlobals());

describe("useLiveTicks", () => {
  it("builds a wss url on https", () => {
    expect(makeSocketUrl({ protocol: "https:", host: "app.example" })).toBe("wss://app.example/api/v1/ws");
    expect(makeSocketUrl({ protocol: "http:", host: "localhost:5173" })).toBe("ws://localhost:5173/api/v1/ws");
  });

  it("subscribes to the requested instruments and records ticks", async () => {
    mockWebSocket();
    const { result } = renderHook(() => useLiveTicks([7]));
    const socket = FakeSocket.instances[0];
    act(() => socket.open());
    await waitFor(() => expect(result.current.connected).toBe(true));
    expect(JSON.parse(socket.sent[0])).toEqual({ action: "subscribe", instrument_ids: [7] });

    act(() => socket.emit({ type: "feed", state: "live", source: "upstox_ws", mode: "live", delayed: false, detail: "", market_open: true, since: null, upstox_token_expires_on: null, upstox_token_days_left: null }));
    act(() => socket.emit({ type: "tick", instrument_id: 7, price: "1257.50", change_pct: "-1.30", ts: "2026-09-11T09:45:00Z", mode: "live", source: "upstox_ws" }));

    await waitFor(() => expect(result.current.ticks[7]?.price).toBe("1257.50"));
    expect(result.current.feed?.state).toBe("live");
  });

  it("does not open a socket without instruments", () => {
    mockWebSocket();
    renderHook(() => useLiveTicks([]));
    expect(FakeSocket.instances).toHaveLength(0);
  });

  it("closes the socket on unmount", () => {
    mockWebSocket();
    const { unmount } = renderHook(() => useLiveTicks([7]));
    const socket = FakeSocket.instances[0];
    act(() => socket.open());
    unmount();
    expect(socket.readyState).toBe(3);
  });
});
```

`frontend/src/components/DataStatusBadge.test.tsx`:
```tsx
import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { DataStatusBadge } from "./DataStatusBadge";

const base = { source: "", mode: null, since: null, detail: "", market_open: null, delayed: true, upstox_token_expires_on: null, upstox_token_days_left: null };

describe("DataStatusBadge", () => {
  it("labels a live feed", () => {
    render(<DataStatusBadge feed={{ ...base, state: "live", source: "upstox_ws", mode: "live", delayed: false }} />);
    expect(screen.getByRole("status")).toHaveTextContent("Live");
  });

  it("names the source when delayed", () => {
    render(<DataStatusBadge feed={{ ...base, state: "delayed", source: "yfinance", mode: "delayed" }} />);
    expect(screen.getByRole("status")).toHaveTextContent("Delayed · yfinance");
  });

  it("distinguishes a closed market from a dead feed", () => {
    const { rerender } = render(<DataStatusBadge feed={{ ...base, state: "off", market_open: false }} />);
    expect(screen.getByRole("status")).toHaveTextContent("Market closed");
    rerender(<DataStatusBadge feed={{ ...base, state: "off" }} />);
    expect(screen.getByRole("status")).toHaveTextContent("Not streaming");
    rerender(<DataStatusBadge feed={{ ...base, state: "stale", detail: "reconnecting" }} />);
    expect(screen.getByRole("status")).toHaveTextContent("Stale");
  });

  it("renders nothing without a feed", () => {
    const { container } = render(<DataStatusBadge feed={null} />);
    expect(container).toBeEmptyDOMElement();
  });
});
```

`frontend/src/components/LivePrice.test.tsx`:
```tsx
import { act, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { mockFetch } from "../test/fetchMock";
import { renderWithProviders } from "../test/renderApp";
import { FakeSocket, mockWebSocket } from "../test/socketMock";
import { LivePrice } from "./LivePrice";

const feed = { state: "live", source: "upstox_ws", mode: "live", since: null, detail: "", market_open: true, delayed: false, upstox_token_expires_on: null, upstox_token_days_left: null };

afterEach(() => vi.unstubAllGlobals());

describe("LivePrice", () => {
  it("shows the seeded quote then updates from the socket", async () => {
    mockFetch({
      "GET /api/v1/quotes?instrument_ids=7": () => ({
        status: 200,
        body: { quotes: [{ instrument_id: 7, price: "1257.5000", close: "1274.0000", change_pct: "-1.30", volume: 100, ts: "2026-09-11T09:45:00Z", source: "upstox_ws", mode: "live" }], feed },
      }),
    });
    mockWebSocket();
    renderWithProviders(<LivePrice instrumentId={7} fallbackClose="1274.00" fallbackDate="2026-09-10" />);

    expect(await screen.findByTestId("live-price")).toHaveTextContent("₹1,257.50");
    expect(screen.getByTestId("live-change")).toHaveTextContent("-1.30%");

    const socket = FakeSocket.instances[0];
    act(() => socket.open());
    act(() => socket.emit({ type: "tick", instrument_id: 7, price: "1300.00", change_pct: "2.04", ts: "2026-09-11T09:46:00Z", mode: "live", source: "upstox_ws" }));
    await waitFor(() => expect(screen.getByTestId("live-price")).toHaveTextContent("₹1,300.00"));
  });

  it("falls back to the last close when nothing is streaming", async () => {
    mockFetch({
      "GET /api/v1/quotes?instrument_ids=7": () => ({
        status: 200,
        body: { quotes: [], feed: { ...feed, state: "off", mode: null, delayed: true, market_open: false } },
      }),
    });
    mockWebSocket();
    renderWithProviders(<LivePrice instrumentId={7} fallbackClose="1274.00" fallbackDate="2026-09-10" />);
    expect(await screen.findByTestId("live-price")).toHaveTextContent("₹1,274.00");
    expect(screen.getByText(/Close on 2026-09-10/)).toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent("Market closed");
  });
});
```

`frontend/src/components/MarketMood.test.tsx`:
```tsx
import { screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { mockFetch } from "../test/fetchMock";
import { renderWithProviders } from "../test/renderApp";
import { MarketMood } from "./MarketMood";

describe("MarketMood", () => {
  it("renders the latest points with direction", async () => {
    mockFetch({
      "GET /api/v1/market/mood": () => ({
        status: 200,
        body: {
          as_of: "2026-09-11",
          points: [
            { key: "index:nifty_50", label: "Nifty 50", value: "23358.900000", change_pct: "0.45", trade_date: "2026-09-11" },
            { key: "india_vix", label: "India VIX", value: "12.290000", change_pct: "-3.10", trade_date: "2026-09-11" },
          ],
        },
      }),
    });
    renderWithProviders(<MarketMood />);
    const nifty = await screen.findByTestId("mood-index:nifty_50");
    expect(nifty).toHaveTextContent("Nifty 50");
    expect(nifty).toHaveTextContent("23,358.90");
    expect(nifty).toHaveTextContent("+0.45%");
    expect(screen.getByTestId("mood-india_vix")).toHaveTextContent("-3.10%");
  });

  it("stays quiet when there is no data", async () => {
    mockFetch({ "GET /api/v1/market/mood": () => ({ status: 200, body: { as_of: null, points: [] } }) });
    const { container } = renderWithProviders(<MarketMood />);
    await screen.findByText("Market mood");
    expect(container).toHaveTextContent("No market data yet");
  });
});
```

Append to `frontend/src/layout/AppShell.test.tsx`:
```tsx
it("warns when the Upstox token is about to expire", async () => {
  mockFetch({
    "GET /api/v1/market/feed": () => ({
      status: 200,
      body: { state: "live", source: "upstox_ws", mode: "live", since: null, detail: "", market_open: true, delayed: false, upstox_token_expires_on: "2026-10-01", upstox_token_days_left: 12 },
    }),
    // plus whatever routes the existing AppShell tests already mock
  });
  renderWithProviders(<AppShell />);
  expect(await screen.findByRole("alert")).toHaveTextContent("expires in 12 days");
});
```

- [ ] **Step 3: Run to verify failure**

Run: `cd frontend && npm run test -- --run`
Expected: FAIL — the new modules do not exist.

- [ ] **Step 4: API layer**

Add to `frontend/src/api/types.ts`:
```ts
export type Quote = components["schemas"]["QuoteOut"];
export type Quotes = components["schemas"]["QuotesOut"];
export type FeedStatus = components["schemas"]["FeedOut"];
export type MarketMood = components["schemas"]["MarketMoodOut"];
export type MoodPoint = components["schemas"]["MoodPointOut"];
export type MinuteCandle = components["schemas"]["MinuteCandleOut"];
```
Add to `frontend/src/api/marketData.ts`:
```ts
  quotes: (ids: number[]) => apiFetch<Quotes>(`/quotes?instrument_ids=${ids.join(",")}`),
  feed: () => apiFetch<FeedStatus>("/market/feed"),
  mood: () => apiFetch<MarketMood>("/market/mood"),
```

- [ ] **Step 5: The socket hook**

`frontend/src/lib/useLiveTicks.ts`:
```ts
import { useEffect, useMemo, useRef, useState } from "react";
import type { FeedStatus } from "../api/types";

export type LiveTick = {
  instrumentId: number;
  price: string;
  changePct: string | null;
  ts: string;
  mode: string;
  source: string;
};

const BACKOFF_MS = [1000, 2000, 5000, 10000, 30000];

export function makeSocketUrl(location: { protocol: string; host: string }): string {
  const scheme = location.protocol === "https:" ? "wss:" : "ws:";
  return `${scheme}//${location.host}/api/v1/ws`;
}

export function useLiveTicks(instrumentIds: number[]) {
  const key = useMemo(() => [...instrumentIds].sort((a, b) => a - b).join(","), [instrumentIds]);
  const [ticks, setTicks] = useState<Record<number, LiveTick>>({});
  const [feed, setFeed] = useState<FeedStatus | null>(null);
  const [connected, setConnected] = useState(false);
  const attempt = useRef(0);

  useEffect(() => {
    if (!key) return;
    const ids = key.split(",").map(Number);
    let socket: WebSocket | null = null;
    let retry: ReturnType<typeof setTimeout> | undefined;
    let closed = false;

    const connect = () => {
      if (closed) return;
      socket = new WebSocket(makeSocketUrl(window.location));
      socket.onopen = () => {
        attempt.current = 0;
        setConnected(true);
        socket?.send(JSON.stringify({ action: "subscribe", instrument_ids: ids }));
      };
      socket.onmessage = (event) => {
        const payload = JSON.parse(event.data as string);
        if (payload.type === "tick") {
          setTicks((current) => ({
            ...current,
            [payload.instrument_id]: {
              instrumentId: payload.instrument_id,
              price: payload.price,
              changePct: payload.change_pct,
              ts: payload.ts,
              mode: payload.mode,
              source: payload.source,
            },
          }));
        } else if (payload.type === "feed") {
          setFeed(payload as FeedStatus);
        }
      };
      socket.onclose = () => {
        setConnected(false);
        if (closed) return;
        const delay = BACKOFF_MS[Math.min(attempt.current, BACKOFF_MS.length - 1)];
        attempt.current += 1;
        retry = setTimeout(connect, delay);
      };
      socket.onerror = () => socket?.close();
    };

    connect();
    return () => {
      closed = true;
      if (retry) clearTimeout(retry);
      socket?.close();
    };
  }, [key]);

  return { ticks, feed, connected };
}
```

- [ ] **Step 6: Badge, price, mood, banner**

`frontend/src/components/DataStatusBadge.tsx`:
```tsx
import type { FeedStatus } from "../api/types";

type Look = { dot: string; text: string; className: string };

function look(feed: FeedStatus): Look {
  if (feed.state === "live") return { dot: "🟢", text: "Live", className: "bg-emerald-50 text-emerald-700" };
  if (feed.state === "delayed")
    return { dot: "🟡", text: `Delayed · ${feed.source || "fallback"}`, className: "bg-amber-50 text-amber-800" };
  if (feed.state === "stale")
    return { dot: "🔴", text: "Stale — reconnecting", className: "bg-red-50 text-red-700" };
  if (feed.market_open === false)
    return { dot: "⚪", text: "Market closed", className: "bg-slate-100 text-slate-600" };
  return { dot: "⚪", text: "Not streaming", className: "bg-slate-100 text-slate-600" };
}

export function DataStatusBadge({ feed }: { feed: FeedStatus | null }) {
  if (!feed) return null;
  const { dot, text, className } = look(feed);
  return (
    <span role="status" title={feed.detail || undefined} className={`inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-xs ${className}`}>
      <span aria-hidden="true">{dot}</span>
      {text}
    </span>
  );
}
```

`frontend/src/components/LivePrice.tsx`:
```tsx
import { useQuery } from "@tanstack/react-query";
import { useMemo } from "react";
import { marketDataApi } from "../api/marketData";
import { formatInr } from "../lib/format";
import { useLiveTicks } from "../lib/useLiveTicks";
import { DataStatusBadge } from "./DataStatusBadge";

function istTime(iso: string): string {
  return new Date(iso).toLocaleTimeString("en-IN", { timeZone: "Asia/Kolkata", hour: "2-digit", minute: "2-digit" });
}

export function LivePrice({
  instrumentId,
  fallbackClose,
  fallbackDate,
}: {
  instrumentId: number;
  fallbackClose?: string | null;
  fallbackDate?: string | null;
}) {
  const ids = useMemo(() => [instrumentId], [instrumentId]);
  const seed = useQuery({
    queryKey: ["quotes", instrumentId],
    queryFn: () => marketDataApi.quotes(ids),
    refetchInterval: 30_000,
  });
  const { ticks, feed } = useLiveTicks(ids);

  const seeded = seed.data?.quotes.find((q) => q.instrument_id === instrumentId);
  const tick = ticks[instrumentId];
  const price = tick?.price ?? seeded?.price ?? fallbackClose ?? null;
  const changePct = tick?.changePct ?? seeded?.change_pct ?? null;
  const status = feed ?? seed.data?.feed ?? null;
  const changeNumber = changePct === null ? null : Number(changePct);
  const changeColor =
    changeNumber === null || changeNumber === 0
      ? "text-slate-600"
      : changeNumber > 0
        ? "text-emerald-700"
        : "text-red-700";

  return (
    <div className="flex flex-wrap items-baseline gap-3">
      <span data-testid="live-price" className="text-3xl font-semibold">
        {price === null ? "—" : formatInr(Number(price))}
      </span>
      {changePct !== null && (
        <span data-testid="live-change" className={changeColor}>
          {changeNumber !== null && changeNumber > 0 ? "+" : ""}
          {changePct}%
        </span>
      )}
      <DataStatusBadge feed={status} />
      <span className="text-xs text-slate-500">
        {tick || seeded
          ? `As of ${istTime(tick?.ts ?? seeded!.ts)} IST`
          : fallbackDate
            ? `Close on ${fallbackDate}`
            : ""}
      </span>
    </div>
  );
}
```

`frontend/src/components/MarketMood.tsx`:
```tsx
import { useQuery } from "@tanstack/react-query";
import { marketDataApi } from "../api/marketData";
import type { MoodPoint } from "../api/types";

function formatValue(point: MoodPoint): string {
  const value = Number(point.value);
  const fractionDigits = Math.abs(value) >= 1000 ? 2 : Math.abs(value) >= 10 ? 2 : 4;
  return value.toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: fractionDigits });
}

export function MarketMood() {
  const mood = useQuery({ queryKey: ["mood"], queryFn: () => marketDataApi.mood() });
  const points = mood.data?.points ?? [];

  return (
    <section className="space-y-2">
      <div className="flex items-baseline gap-2">
        <h2 className="text-lg font-semibold">Market mood</h2>
        {mood.data?.as_of && <span className="text-xs text-slate-500">as of {mood.data.as_of}</span>}
      </div>
      {points.length === 0 ? (
        <p className="text-sm text-slate-500">No market data yet — the daily jobs have not run.</p>
      ) : (
        <div className="grid grid-cols-2 gap-2 sm:grid-cols-3 lg:grid-cols-5">
          {points.map((point) => {
            const change = point.change_pct === null ? null : Number(point.change_pct);
            const color = change === null || change === 0 ? "text-slate-600" : change > 0 ? "text-emerald-700" : "text-red-700";
            return (
              <div key={point.key} data-testid={`mood-${point.key}`} className="rounded-lg border border-slate-200 bg-white p-3">
                <div className="text-xs text-slate-500">{point.label}</div>
                <div className="text-lg font-semibold">{formatValue(point)}</div>
                <div className={`text-xs ${color}`}>
                  {change === null ? "—" : `${change > 0 ? "+" : ""}${point.change_pct}%`}
                </div>
              </div>
            );
          })}
        </div>
      )}
    </section>
  );
}
```

In `frontend/src/layout/AppShell.tsx`, add above the `<main>` element:
```tsx
function TokenBanner() {
  const feed = useQuery({ queryKey: ["feed"], queryFn: () => marketDataApi.feed(), refetchInterval: 300_000 });
  const [dismissed, setDismissed] = useState(() => {
    try {
      return sessionStorage.getItem("pb_token_banner") === "dismissed";
    } catch {
      return false;
    }
  });
  const daysLeft = feed.data?.upstox_token_days_left ?? null;
  if (dismissed || daysLeft === null || daysLeft > 30) return null;
  return (
    <div role="alert" className="flex items-center justify-between gap-3 border-b border-amber-200 bg-amber-50 px-4 py-2 text-sm text-amber-900">
      <span>
        Upstox data token expires in {daysLeft} days ({feed.data?.upstox_token_expires_on}). Generate a new
        Analytics Token and update PAPERBULL_UPSTOX_ACCESS_TOKEN.
      </span>
      <button
        onClick={() => {
          try {
            sessionStorage.setItem("pb_token_banner", "dismissed");
          } catch {
            /* private mode: dismiss for this render only */
          }
          setDismissed(true);
        }}
        className="rounded border border-amber-300 px-2 py-0.5"
      >
        Dismiss
      </button>
    </div>
  );
}
```
and render `<TokenBanner />` immediately after the `<header>`.

- [ ] **Step 7: Wire the pages**

In `frontend/src/pages/StockPage.tsx`, replace the static price block (the `{last && (<div …>}` section) with:
```tsx
      <LivePrice
        instrumentId={id}
        fallbackClose={last ? String(last.close) : null}
        fallbackDate={last?.trade_date ?? null}
      />
```
keeping `last`/`prev` only for the chart. Delete the now-unused `formatChange` import if nothing else uses it, and update `StockPage.test.tsx` to mock `GET /api/v1/quotes?instrument_ids=<id>` alongside the existing candle routes (the `price-change` assertions move to `live-change`).

In `frontend/src/pages/DashboardPage.tsx`, render `<MarketMood />` at the top of the page.

- [ ] **Step 8: Run tests and checks**

Run: `cd frontend && npm run test -- --run && npm run lint && npx tsc --noEmit`
Expected: all green (28 existing + ~12 new tests).

- [ ] **Step 9: Commit**

```bash
git add frontend/src
git commit -m "feat(ui): show live prices, feed status, market mood and token expiry"
```

---

### Task 16: Close the remaining M1a review follow-ups

Everything in `docs/superpowers/notes/2026-09-18-m1a-review-followups.md` that Tasks 1–3 did not already cover, except the two items that genuinely belong to later milestones (recorded at the end of this task).

**Files:**
- Modify: `backend/src/paperbull/api/system_routes.py`, `backend/src/paperbull/config.py`, `backend/src/paperbull/market_data/nse/http.py`, `backend/src/paperbull/market_data/candles/validation.py`, `backend/src/paperbull/market_data/status.py`, `frontend/package.json`, `Makefile`
- Test: `backend/tests/market_data/test_candle_ingest.py`, `backend/tests/market_data/test_nse_http.py`, `backend/tests/api/test_system_api.py`, `backend/tests/market_data/test_status.py`

**Interfaces:**
- Produces:
  - `Settings.expose_job_errors: bool` — a property, `self.env != "prod"`; `JobRunOut.detail` is redacted to the exception class name when it is false.
  - `nse/http.py`: `def cache_key(url: str) -> str` — includes the query string (hashed) and never returns an empty stem.
  - `candles/validation.py`: both price and volume quantisation use `ROUND_HALF_UP`.
  - `data_freshness` already returns `rejected_last_7d`/`flagged_last_7d`; this task adds the missing test that they are non-zero when quarantined rows exist.
  - `make api-types` runs the pinned local `openapi-typescript` (a devDependency) instead of network `npx`.

- [ ] **Step 1: Write the failing tests**

Append to `backend/tests/market_data/test_candle_ingest.py`:
```python
async def test_ingest_writes_more_rows_than_one_chunk(db_session, clock) -> None:
    """The real bhavcopy is ~2,600 rows; the chunked INSERT path must be exercised."""
    rows = [
        make_bhavcopy_row(symbol=f"SYM{i:04d}", isin=f"INE{i:04d}A01011")
        for i in range(2_500)
    ]
    result = await ingest_day(db_session, clock, date(2026, 9, 11), rows, delivery={}, source="nse_bhavcopy")
    assert result.written == 2_500
    stored = await db_session.scalar(
        select(func.count()).select_from(CandleDaily).where(CandleDaily.trade_date == date(2026, 9, 11))
    )
    assert stored == 2_500
```
(adapt `make_bhavcopy_row`/`ingest_day` to the real helper names in that file — the point is a single ingest of >1,000 rows landing completely.)

Append to `backend/tests/market_data/test_nse_http.py`:
```python
def test_cache_key_separates_query_strings() -> None:
    base = "https://www.nseindia.com/api/corporates-corporateActions"
    assert cache_key(f"{base}?from_date=01-01-2026") != cache_key(f"{base}?from_date=01-02-2026")


def test_cache_key_is_never_empty() -> None:
    assert cache_key("https://nsearchives.nseindia.com/content/indices/").strip()
```

Append to `backend/tests/api/test_system_api.py`:
```python
async def test_job_errors_are_redacted_outside_dev(api) -> None:
    await signup(api.client, "a@example.com")
    api.app.state.settings.env = "prod"
    await record_failed_job(api.db, "instruments_sync", "NseBlocked: NSE refused the request (403) for https://…")

    body = (await api.client.get("/api/v1/system/status")).json()
    row = next(job for job in body["jobs"] if job["job_name"] == "instruments_sync")
    assert row["detail"] == "NseBlocked"
    assert "nseindia" not in row["detail"]
```

Append to `backend/tests/market_data/test_status.py`:
```python
async def test_data_freshness_counts_quarantined_rows(db_session, clock) -> None:
    await quarantine(db_session, clock, kind="rejected", count=3)
    await quarantine(db_session, clock, kind="flagged", count=2)
    fresh = await data_freshness(db_session, clock)
    assert fresh.rejected_last_7d == 3 and fresh.flagged_last_7d == 2
```

- [ ] **Step 2: Run to verify failure**

Run: `cd backend && uv run pytest tests/market_data/test_candle_ingest.py tests/market_data/test_nse_http.py tests/api/test_system_api.py tests/market_data/test_status.py -v`
Expected: FAIL on the four new tests (`cache_key` not exported; detail not redacted; helpers missing).

- [ ] **Step 3: Cache key**

In `backend/src/paperbull/market_data/nse/http.py`, replace the inline key derivation in `get_bytes` with:
```python
def cache_key(url: str) -> str:
    parsed = urlsplit(url)
    stem = Path(parsed.path).name or parsed.path.strip("/").replace("/", "_") or "root"
    if parsed.query:
        digest = hashlib.sha256(parsed.query.encode()).hexdigest()[:10]
        return f"{stem}.{digest}"
    return stem
```
and call it where the old expression was. Keep the on-disk layout otherwise identical so the existing cache stays valid for dated archive files.

- [ ] **Step 4: Redact job errors outside dev**

In `backend/src/paperbull/config.py`:
```python
    @property
    def expose_job_errors(self) -> bool:
        return self.env != "prod"
```
In `backend/src/paperbull/api/system_routes.py`:
```python
def _detail(detail: str, *, expose: bool) -> str:
    if expose or not detail:
        return detail
    head = detail.split(":", 1)[0].strip()
    # Keep the exception class (useful, non-identifying); drop URLs and payload text.
    return head if head and " " not in head else "error"
```
and build each `JobRunOut` with `detail=_detail(run.detail, expose=settings.expose_job_errors)` — the handler gains `settings: AppSettings`. Successful runs carry counters rather than exception text, and those are unaffected by the `" " not in head` guard (e.g. `written=2650 rejected=0 …` has spaces in the first segment → redacted to `"error"` only when `expose` is false **and** the job failed). To avoid mangling successful details, redact only when `run.status == "failed"`.

- [ ] **Step 5: Quantisation consistency**

In `backend/src/paperbull/market_data/candles/validation.py`, change the price quantiser from `ROUND_HALF_EVEN` to `ROUND_HALF_UP` so both money and volume round the same way, and update any test that pins a half-even result (`grep -rn "ROUND_HALF_EVEN" backend`). Add a one-line comment saying why: NSE publishes prices already rounded to paise, so this only affects derived values, and a single rule is easier to reason about.

- [ ] **Step 6: Pin the API type generator**

In `frontend/package.json`, add `"openapi-typescript": "7.9.1"` to `devDependencies` (run `npm install --save-dev openapi-typescript@7.9.1` so the lockfile updates). In the `Makefile`, change the `api-types` recipe from the pinned `npx` invocation to:
```makefile
	cd frontend && npm exec --no-install -- openapi-typescript ../backend/var/openapi.json -o src/api/schema.ts
```
so a warm `node_modules` needs no network. Keep `api-types-check` as it is.

- [ ] **Step 7: Run everything**

Run: `make check`
Expected: backend tests, mypy, ruff, frontend tests, lint, tsc and `api-types-check` all pass, with no network access needed for the type generation step.

- [ ] **Step 8: Update the follow-ups note**

Rewrite `docs/superpowers/notes/2026-09-18-m1a-review-followups.md` to keep only what is genuinely deferred, with a header line stating that everything else was closed in M1b:

```markdown
# M1a review follow-ups

Everything from the original list was closed during M1b (2026-09-19) except the
two items below, which depend on work that has not started yet.

## Deferred to M2
- **Widen `instruments` further:** `sector` and `eligible_for_recs` (spec §5.2).
  M1b added `tick_size_paise`, `upstox_key`, `exchange_token`, `short_name`,
  `is_suspended` and the ASM/GSM surveillance flags; the remaining two only
  matter once recommendations exist.
- **True-concurrency test for `run_job`** — meaningful only when M2 runs jobs in
  parallel.

## Deferred to M3
- **Set-based adjusted-price loading.** `load_candles` is one query per
  instrument and `apply_price_factors` is an O(candles × factors) Python loop;
  the Strategy Arena needs ~2,500 instruments × 10 years. Plan a factor CTE or a
  materialised adjustment table before backtesting lands.
```

- [ ] **Step 9: Commit**

```bash
git add backend frontend Makefile docs/superpowers/notes/2026-09-18-m1a-review-followups.md
git commit -m "fix: close the remaining M1a review follow-ups"
```

---

### Task 17: Replay-driven end-to-end test, docs and the final check

**Files:**
- Create: `frontend/e2e/live-prices.spec.ts`, `backend/src/paperbull/market_data/live/seed.py`
- Modify: `frontend/playwright.config.ts`, `Makefile`, `README.md`, `.env.example`, `docs/superpowers/specs/2026-09-14-paperbull-design.md` (status table only, if the spec carries one)

**Interfaces:**
- Consumes: `ReplaySource`, `TickStore`, `build_streamer` (Tasks 9–12); the demo seed from M1a.
- Produces:
  - `live/seed.py`: `async def seed_live_demo(settings, sessionmaker, redis, clock, *, ticks: int = 5) -> int` — runs `ReplaySource` for a few iterations over every instrument that has a daily candle, publishing through `TickStore` **and** marking the feed status `delayed/replay`, so a freshly seeded dev database shows prices without a running streamer. Wired into the existing `make demo-seed` target (the M1a `demo_seed` entrypoint calls it at the end).
  - `frontend/e2e/live-prices.spec.ts`: a Playwright spec that logs in, opens a seeded stock, and asserts a price and the "Delayed · replay" badge are visible; then asserts the badge's `title` is non-empty.
  - `README.md` gains a "Live market data" section: how the three sources relate, how to get an Upstox Analytics Token, what runs without one, the `PAPERBULL_LIVE_SOURCE` values, and how to run the streamer.

- [ ] **Step 1: Write the failing e2e spec**

`frontend/e2e/live-prices.spec.ts` (mirror the existing spec's login helper):
```ts
import { expect, test } from "@playwright/test";
import { login } from "./helpers";

test("a seeded stock shows a price and a data-source badge", async ({ page }) => {
  await login(page);
  await page.getByRole("combobox", { name: /search/i }).fill("RELIANCE");
  await page.getByRole("option", { name: /RELIANCE/ }).first().click();

  await expect(page.getByTestId("live-price")).toContainText("₹");
  const badge = page.getByRole("status");
  await expect(badge).toContainText(/Delayed · replay|Market closed|Not streaming/);
});
```

- [ ] **Step 2: Run to verify failure**

Run: `cd frontend && npx playwright test live-prices --reporter=line`
Expected: FAIL — no price is rendered because nothing seeds the tick store.

- [ ] **Step 3: Seed live prices with the demo data**

`backend/src/paperbull/market_data/live/seed.py`:
```python
import logging
from collections.abc import Sequence

from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from paperbull.config import Settings
from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.live.replay import ReplaySource
from paperbull.market_data.live.store import FeedStatus, TickStore
from paperbull.platform.clock import Clock

log = logging.getLogger(__name__)


async def _instruments_with_candles(sessionmaker: async_sessionmaker) -> Sequence[int]:
    async with sessionmaker() as session:
        rows = await session.scalars(select(CandleDaily.instrument_id).distinct())
        return list(rows)


async def seed_live_demo(
    settings: Settings,
    sessionmaker: async_sessionmaker,
    redis: Redis,
    clock: Clock,
    *,
    ticks: int = 5,
) -> int:
    ids = await _instruments_with_candles(sessionmaker)
    if not ids:
        return 0
    store = TickStore(
        redis,
        clock,
        quote_ttl_seconds=settings.live_quote_ttl_seconds,
        interest_ttl_seconds=settings.live_interest_ttl_seconds,
    )
    source = ReplaySource(sessionmaker, clock)
    published = 0
    for _ in range(ticks):
        quotes = await source.quotes(ids)
        await store.publish(quotes)
        published += len(quotes)
    await store.register_interest(ids)
    await store.set_status(
        FeedStatus(
            state="delayed",
            source="replay",
            mode="delayed",
            since=clock.now(),
            detail=f"seeded {len(ids)} instruments from the last daily close",
            market_open=None,
        )
    )
    log.info("seeded %d replay quotes for %d instruments", published, len(ids))
    return len(ids)
```
Call it at the end of the existing `demo_seed` entrypoint (`backend/src/paperbull/market_data/demo_seed.py`), opening a `Redis.from_url(settings.redis_url)` there and closing it in a `finally`.

- [ ] **Step 4: Run the e2e suite**

Run: `make e2e`
Expected: the M1a specs plus the new one pass (the target seeds the demo data, which now seeds quotes too).

- [ ] **Step 5: Documentation**

Add to `README.md`:
```markdown
## Live market data

PaperBull shows prices from three sources, in this order:

| Source | When it is used | Freshness | Needs |
|---|---|---|---|
| Upstox WebSocket (`upstox_ws`) | An Analytics Token is configured and the market is open | Live ticks | Free Upstox account |
| Upstox REST (`upstox_rest`) | The websocket is down or reconnecting | ~1 s polling | Same token |
| yfinance (`yfinance`) | No token, or Upstox is failing | 15-minute delayed | Nothing |
| Replay (`replay`) | Offline development and the e2e suite | Synthetic, from the last daily close | Nothing |

The badge next to every price says which one you are looking at — 🟢 Live,
🟡 Delayed, 🔴 Stale, ⚪ Market closed. **Nothing here needs a broker token**:
without one, PaperBull runs on NSE end-of-day archives plus delayed Yahoo quotes.

### Getting an Upstox Analytics Token (optional, free)

1. Sign in at <https://account.upstox.com/developer/apps> with your Upstox account.
2. Create an **Analytics Token** (read-only, valid one year — not an API app).
3. Put it in `.env` as `PAPERBULL_UPSTOX_ACCESS_TOKEN=…` and set
   `PAPERBULL_UPSTOX_TOKEN_EXPIRES_ON=YYYY-MM-DD` so the app can warn you a
   month before it lapses.
4. `docker compose up -d --force-recreate api worker streamer`.

The token is read only by the API, worker and streamer containers. It is never
sent to the browser and never written to a log.

### Running the streamer

```bash
make streamer                       # follow the logs
PAPERBULL_LIVE_SOURCE=replay make streamer   # synthetic ticks, no network
PAPERBULL_LIVE_SOURCE=off make up            # no streaming at all
```

`PAPERBULL_LIVE_SOURCE` is `auto` by default: Upstox if a token exists, else
yfinance, else replay.
```
and document `PAPERBULL_LIVE_SOURCE`, `PAPERBULL_REPLAY_SPEED`, `PAPERBULL_LIVE_POLL_INTERVAL_SECONDS`, `PAPERBULL_LIVE_QUOTE_TTL_SECONDS` and `PAPERBULL_LIVE_INTEREST_TTL_SECONDS` in `.env.example` with one-line comments.

- [ ] **Step 6: Full check**

Run: `make check && make e2e`
Expected: everything green. Record the final numbers (backend tests, coverage for `market_data`, frontend tests, e2e tests) in the completion report.

- [ ] **Step 7: Verify the honest-status rule end to end**

Run with **no** Upstox token configured:
```bash
PAPERBULL_UPSTOX_ACCESS_TOKEN= docker compose up -d --force-recreate api worker streamer
sleep 20 && docker compose logs --tail=30 streamer
docker compose exec -T redis redis-cli HGETALL pb:feed
```
Expected: no traceback; the feed hash reports `delayed`/`off` with a `yfinance` or `replay` source — never `live`. This is the "Upstox is optional at runtime" constraint from the header, checked rather than assumed.

- [ ] **Step 8: Commit**

```bash
git add backend/src/paperbull/market_data/live/seed.py backend/src/paperbull/market_data/demo_seed.py frontend/e2e README.md .env.example
git commit -m "test(e2e): seed replay quotes and cover the live price UI; document live data"
```

---

## Definition of done

M1b is finished when all of the following are true on the merge branch:

1. `make check` passes: backend pytest + `mypy --strict` + ruff, frontend vitest + lint + `tsc --noEmit`, and `api-types-check` with no network access.
2. `make e2e` passes, including `live-prices.spec.ts` driven by the replay source.
3. Coverage on `paperbull.market_data` is ≥ 90 %.
4. With `PAPERBULL_UPSTOX_ACCESS_TOKEN` empty: the API, worker and streamer all start, no job fails, and the UI shows 🟡/⚪ — never 🟢 (verified in Task 17, Step 7).
5. With a token configured during market hours: the stock page shows a moving price and a 🟢 Live badge, and `candles_1m` gains rows.
6. Killing the streamer flips the badge to 🔴 within `stream_stale_after_seconds`.
7. `docs/superpowers/notes/2026-09-18-m1a-review-followups.md` contains only the M2/M3 deferrals listed in Task 16.
8. Every Beat entry in `BEAT_SCHEDULE` resolves to a registered Celery task, and `/system/status` shows the new jobs after a manual run.

## Not in this milestone (deliberately)

- Order placement, portfolio and P&L — M2.
- Recommendations, scoring and the Strategy Arena — M3.
- Upstox historical intraday backfill for the whole universe: the client exists (Task 5) but no job calls it; `candles_1m` fills forward from live ticks only. Backfilling minute history for ~2,500 instruments is an M3 decision (volume, rate limits, storage).
- Sector and `eligible_for_recs` columns on `instruments` — M2, per Task 16's note.
