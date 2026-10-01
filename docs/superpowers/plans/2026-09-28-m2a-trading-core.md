# PaperBull M2a — Paper-Trading Core Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A paper-trading engine you can drive through the API: create a portfolio with ₹10L of virtual cash, place market and limit orders against live prices, have them validated and filled with realistic NSE delivery charges and slippage, and see holdings, average cost, realised P&L and a cash ledger that always reconciles.

**Architecture:** A new `trading` module owns portfolios, orders, fills, holdings and the cash ledger; it reads prices from the existing `market_data` live tick store and daily candles, and never writes to `market_data` tables. Money is `Decimal`/`NUMERIC` throughout and cash balance is *derived* from an append-only `cash_ledger` rather than stored, so the spec's invariants are checkable rather than assumed. Charges come from a versioned `charge_rates` table (effective-dated) so a rate change is a data change, not a code change. Quantity is `NUMERIC(18,8)` and instruments carry an `asset_class`, with market-session logic behind a provider interface — the seams that let a future crypto asset class in without migrating orders, fills and P&L.

**Tech Stack:** Python 3.12, FastAPI, SQLAlchemy 2 async, Alembic, PostgreSQL + TimescaleDB, Redis, pytest + Hypothesis + testcontainers, ruff + mypy --strict.

**Spec:** `docs/superpowers/specs/2026-09-14-paperbull-design.md` — §4 (paper trading engine) is what this plan implements, with §7 (data model), §8.2 (API), §9.2 (security) and §9.3 (testing) binding. §4.6 model portfolios, §5 recommendations and the Strategy Arena are **out of scope** (M3).

## What M2a deliberately does NOT include

These are real parts of the spec's M2, split into the following plans so each milestone merges working software:

- **M2b (next):** exit plans (stop-loss / target / exit date), tick-driven trigger evaluation, streamer-restart reconciliation, market orders placed while closed filling at the next session open, `portfolio_snapshots`, and the `order_update` / `fill` / `trigger_fired` WebSocket events.
- **M2c:** the five screens — Dashboard, stock page + order ticket, Portfolio, Orders, Watchlist.

An order placed while the market is closed is accepted and left `pending` in M2a; **nothing fills it until M2b** adds the session-open hook. Every task below states this where it matters, and the API documents it.

## Global Constraints

- Python `>=3.12,<3.13`; `uv`; `uv run mypy` (strict) and `uv run ruff check .` + `uv run ruff format --check .` must pass.
- `make check` passes; **≥ 90 % line coverage on `paperbull.trading` and `paperbull.market_data`** (the gate currently covers `market_data` only — this plan extends it).
- Money, prices, quantities and charges: `NUMERIC` / `Decimal`, never floats. API responses serialise them as JSON strings; the frontend converts with `Number()` for display only.
- Store UTC, display IST (`Asia/Kolkata`). All "now" comes from the injected `Clock`; never `datetime.now()` / `date.today()` in domain or job code.
- Modules never query another module's tables directly. `trading` reads market data through `market_data`'s public functions (`load_candles`, `TickStore`), never by joining its tables.
- NSE regular session 09:15–15:30 IST Mon–Fri except exchange holidays; the trading calendar decides which days those are, and untimed special sessions count as trading days.
- **Cash is never negative** (§4.7). Holding qty = Σ buy fill qty − Σ sell fill qty. The ledger sums to the derived cash balance. No order fills twice; no holding closes twice.
- No shorting: sell quantity ≤ current holding quantity. Partial fills are not supported (all-or-nothing).
- Every HTTP endpoint requires an authenticated session, and every portfolio/order/holding route enforces an ownership check (§9.2).
- Error envelope: `{"error": {"code": str, "message": str, "request_id": str}}`. API prefix `/api/v1`.
- Tests never reach the network; Postgres and Redis on localhost are infrastructure, provided by testcontainers.
- Commit messages end with:
  ```
  Co-Authored-By: Claude Opus 5 <noreply@anthropic.com>
  Claude-Session: https://claude.ai/code/session_01Akw4MgAtd8Q7iq58aWWMTy
  ```
  (substitute the model that actually wrote the commit, keeping the session line.)

## Verified facts (checked 2026-09-28)

**NSE equity-delivery charges.** Cross-checked two public broker pages. Where they disagreed I resolved it rather than picking one:

| Charge | Rate to implement | Evidence |
|---|---|---|
| Brokerage | **₹0** | Zerodha equity delivery: "Zero Brokerage". Upstox charges ₹20/order — modelling a zero-brokerage discount broker matches the spec's §4.4 table. Stored as a rate, so a ₹20 broker is one row change. |
| STT | **0.1 % on buy and 0.1 % on sell** | Both sources agree; statutory. |
| Exchange transaction charge | **0.00297 %** of turnover | Upstox states 0.00297 % for NSE. |
| NSE IPFT | **0.0001 %** of turnover (₹10/crore) | Zerodha quotes a combined 0.00307 %; Upstox quotes 0.00297 % transaction plus a separate IPFT line. 0.00297 + 0.0001 = 0.00307, which reconciles the two exactly. Implement them as **two components** so the total matches Zerodha's headline figure and either can be adjusted alone. |
| SEBI turnover fee | **₹10 per crore** = 0.0001 % | Both sources agree. |
| Stamp duty | **0.015 % on the buy side only**, i.e. ₹1500/crore | Both sources agree; buy side only. |
| GST | **18 %** on (brokerage + exchange transaction charge + IPFT + SEBI fee) | Zerodha: "18% on (brokerage + SEBI charges + transaction charges)". Upstox adds demat and IPFT to the base. DP charge below is stored GST-inclusive, so GST is *not* applied to it a second time. |
| DP charge (sell only) | **₹15.34 per scrip per sell day**, composed of ₹3.50 depository + ₹9.50 broker + ₹2.34 GST | Zerodha: "₹15.34 per scrip — ₹3.5 CDSL + ₹9.5 Zerodha + ₹2.34 GST", charged when stocks are sold. Upstox charges ₹20; ₹15.34 matches the spec's "≈ ₹15". Levied once per instrument per day on which any sell fills, not per order. |

Caveats to carry in the plan, not to paper over: Upstox's page timestamps its transaction charge as effective to 2026-02-28, which has passed, so the 0.00297 % figure may be stale; the two sources still reconcile to Zerodha's current 0.00307 % total, which is why both components are stored. The `charge_rates` table is effective-dated precisely so a correction is a new row.

**Tick size.** Not derived from a rule. Each instrument already carries its own `tick_size_paise` from the Upstox instrument dump (`Instrument.tick_size_paise`, with a `tick_size_rupees` property), populated by the `instrument_details_sync` job. Limit-price alignment validates against that stored value, and an instrument with no known tick size skips the check rather than guessing.

**Circuit bands.** We do not currently ingest circuit limits from any source, so §4.1's "within circuit band when known" and §4.2's circuit-lock fill rules **cannot** be implemented here. M2a records this: the validation is skipped, and `docs/superpowers/notes/` gets a deferred item to source circuit bands (the NSE bhavcopy does not carry them; Upstox's full-mode feed does, which is an M2b/M3 option).

## What already exists (on `main`, after M1b)

`Clock`/`FakeClock` and `IST` (`platform/clock.py`); `Base`/`make_engine`/`make_sessionmaker` (`platform/db.py`); the job runner (`platform/jobs/runner.py`) with `run_job`/`SkipJob`; auth with argon2id, session cookies, CSRF and ownership-ready `SessionContext` (`accounts/`); API dependency aliases `DbSession`, `AppSettings`, `ClockDep`, `Authed`, `TickStoreDep` (`api/deps.py`); the error envelope and `DomainError` subclasses (`api/errors.py`, `market_data/errors.py` — `InstrumentNotFound`, `InvalidDateRange`, `InvalidRequest`); `Instrument` with `isin`, `symbol`, `series`, `upstox_key`, `tick_size_paise`/`tick_size_rupees`, `is_suspended`, `surveillance`, `is_t2t`, `is_sme` (`market_data/instruments/models.py`); `InstrumentsService` with `get`, `search`, `existing_ids`; `CandleDaily` with `open/high/low/close/volume/turnover/delivery_pct` and `CandleMinute` (`market_data/candles/models.py`); `load_candles` and `load_minute_candles` (`market_data/candles/queries.py`); the live tick store `TickStore` with `Quote{instrument_id, last_price, close_price, volume, ts, source, mode}`, `get`, `get_many`, `register_interest`, `status` (`market_data/live/store.py`); `TradingCalendar` with `is_trading_day`, `session`, `is_market_open`, `next_trading_day`, `previous_trading_day`, `next_session_open` and `load_calendar(session)` (`market_data/calendar/`); the streamer and its pollers (`market_data/live/`); `UpstoxClient` with lazy connection, batched `ltp()` and `candles()` (`market_data/upstox/client.py`); migrations up to **0010**, so this plan starts at **0011**.

## File Structure

```
backend/
├── alembic/versions/
│   ├── 0011_asset_class.py                  # instruments.asset_class (T2)
│   ├── 0012_portfolios_cash_ledger.py       # portfolios, cash_ledger (T3)
│   ├── 0013_charge_rates.py                 # charge_rates + seeded row (T4)
│   └── 0014_orders_fills_holdings.py        # orders, fills, holdings (T5)
├── src/paperbull/
│   ├── market_data/
│   │   ├── upstox/client.py                 # MODIFY: throttle + Retry-After (T1)
│   │   ├── throttle.py                      # NEW: token-bucket rate limiter (T1)
│   │   ├── instruments/models.py            # MODIFY: asset_class (T2)
│   │   ├── sessions.py                      # NEW: MarketSessions protocol + NseSessions (T2)
│   │   └── live/streamer.py                 # MODIFY: sessions seam, adaptive poll (T1, T2)
│   └── trading/
│       ├── __init__.py
│       ├── models.py                        # Portfolio, CashLedgerEntry, Order, Fill, Holding
│       ├── enums.py                         # OrderSide/Type/Status/Validity, LedgerType, DataQuality
│       ├── errors.py                        # OrderRejected, PortfolioNotFound, NotYourPortfolio, …
│       ├── charges.py                       # ChargeRates, charge_breakdown()
│       ├── charge_repository.py             # effective-dated rate lookup
│       ├── ledger.py                        # append entries, derive balance, reserve/release
│       ├── pricing.py                       # slippage, fill price, ADTV/ADV
│       ├── validation.py                    # order validation rules
│       ├── portfolios.py                    # create / get / list / reset
│       ├── orders.py                        # place, cancel, expire
│       ├── fills.py                         # execute a fill: ledger + holding + P&L
│       ├── holdings.py                      # holdings queries, average cost, unrealised P&L
│       └── routes.py                        # /portfolios, /orders, /holdings
└── tests/
    ├── trading/                             # mirrors the above, plus test_invariants.py (Hypothesis)
    └── api/test_trading_api.py
```

---

### Task 1: Upstox rate-limit guard

Comes first because it protects a live token that is already configured and streaming. Nothing else in M2a depends on it, so a reviewer can judge it alone.

**Files:**
- Create: `backend/src/paperbull/market_data/throttle.py`, `backend/tests/market_data/test_throttle.py`
- Modify: `backend/src/paperbull/market_data/upstox/client.py`, `backend/src/paperbull/market_data/live/streamer.py`, `backend/src/paperbull/config.py`, `.env.example`
- Modify test: `backend/tests/market_data/test_upstox_client.py`, `backend/tests/market_data/test_streamer.py`

**Interfaces:**
- Produces `paperbull.market_data.throttle`:
  - `@dataclass(frozen=True) class RateLimit: requests: int; per_seconds: float`
  - `class Throttle`: `Throttle(limits: Sequence[RateLimit], clock: Clock, *, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep)`
    - `async def acquire(self) -> None` — returns as soon as one more request fits inside **every** window; otherwise sleeps until the oldest recorded request falls out of the tightest window, then records the new request.
    - `def sustainable_interval(self, requests_per_cycle: int) -> float` — the seconds a caller must leave between cycles for `requests_per_cycle` requests per cycle to stay inside every window: `max(requests_per_cycle * limit.per_seconds / limit.requests)`.
    - `def in_flight_window(self) -> dict[float, int]` — requests currently counted, keyed by window length; for tests and `/system/status` later.
  - `def upstox_limits(settings: Settings) -> list[RateLimit]` — builds the three configured windows.
- Produces on `Settings`: `upstox_rate_per_second: int = 10`, `upstox_rate_per_minute: int = 120`, `upstox_rate_per_half_hour: int = 800`.
- Modifies `UpstoxClient.__init__` to accept `throttle: Throttle | None = None` and `max_retries: int = 2`; every request calls `await throttle.acquire()` first, and a `429` is retried after the response's `Retry-After` (seconds, capped at 60) instead of raising immediately — only after `max_retries` does it raise `UpstoxError("upstox rate limit reached")`.
- Modifies `Streamer` to add `StreamerConfig.seconds_per_request` is **not** needed — instead `Streamer.poll_interval_for(id_count: int) -> float` returns `max(self.config.poll_interval, self._throttle.sustainable_interval(requests))` where `requests = ceil(id_count / max_keys_per_request)`, and `poll_loop` waits that long instead of a fixed interval. `Streamer` gains `throttle: Throttle | None = None`; with `None` it keeps the fixed interval (replay and test paths cost no Upstox requests).

**Why these defaults:** Upstox does not publish its limits at a stable URL (their rate-limit page 404s as of 2026-09-28), so these are deliberately conservative and configurable rather than tuned to numbers we cannot verify. 10/s, 120/min and 800/30min sit below the figures commonly cited for the platform while leaving headroom for the historical-candle calls M3 will add. Raise them in `.env` once the real limits are known.

- [ ] **Step 1: Write the failing throttle tests**

`backend/tests/market_data/test_throttle.py`:
```python
from datetime import UTC, datetime, timedelta

import pytest

from paperbull.market_data.throttle import RateLimit, Throttle
from paperbull.platform.clock import FakeClock

START = datetime(2026, 9, 28, 4, 0, tzinfo=UTC)


class AdvancingSleep:
    """Stands in for asyncio.sleep: advances the fake clock instead of waiting."""

    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self.slept: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.clock.advance(timedelta(seconds=seconds))


async def test_requests_inside_the_limit_do_not_sleep() -> None:
    clock = FakeClock(START)
    sleep = AdvancingSleep(clock)
    throttle = Throttle([RateLimit(requests=3, per_seconds=1.0)], clock, sleep=sleep)
    for _ in range(3):
        await throttle.acquire()
    assert sleep.slept == []


async def test_the_fourth_request_waits_for_the_window_to_roll() -> None:
    clock = FakeClock(START)
    sleep = AdvancingSleep(clock)
    throttle = Throttle([RateLimit(requests=3, per_seconds=1.0)], clock, sleep=sleep)
    for _ in range(3):
        await throttle.acquire()
    await throttle.acquire()
    assert sleep.slept == [pytest.approx(1.0)]
    # The window has rolled, so the three old hits are gone and only the new one counts.
    assert throttle.in_flight_window() == {1.0: 1}


async def test_the_tightest_window_governs() -> None:
    clock = FakeClock(START)
    sleep = AdvancingSleep(clock)
    throttle = Throttle(
        [RateLimit(requests=10, per_seconds=1.0), RateLimit(requests=4, per_seconds=60.0)],
        clock,
        sleep=sleep,
    )
    for _ in range(4):
        await throttle.acquire()
    await throttle.acquire()
    # The per-second window had room; the per-minute window is what made us wait.
    assert sleep.slept == [pytest.approx(60.0)]


def test_sustainable_interval_is_set_by_the_most_restrictive_window() -> None:
    throttle = Throttle(
        [
            RateLimit(requests=10, per_seconds=1.0),
            RateLimit(requests=120, per_seconds=60.0),
            RateLimit(requests=800, per_seconds=1800.0),
        ],
        FakeClock(START),
    )
    # Six requests per cycle: 0.6s by the second-window, 3s by the minute-window,
    # 13.5s by the half-hour window — the half-hour window wins.
    assert throttle.sustainable_interval(6) == pytest.approx(13.5)
    assert throttle.sustainable_interval(1) == pytest.approx(2.25)


def test_sustainable_interval_of_zero_requests_is_zero() -> None:
    throttle = Throttle([RateLimit(requests=10, per_seconds=1.0)], FakeClock(START))
    assert throttle.sustainable_interval(0) == 0.0
```

- [ ] **Step 2: Run to verify failure**

Run: `cd backend && uv run pytest tests/market_data/test_throttle.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'paperbull.market_data.throttle'`.

- [ ] **Step 3: Implement the throttle**

`backend/src/paperbull/market_data/throttle.py`:
```python
import asyncio
from collections import deque
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass

from paperbull.config import Settings
from paperbull.platform.clock import Clock


@dataclass(frozen=True)
class RateLimit:
    """At most `requests` calls in any `per_seconds` sliding window."""

    requests: int
    per_seconds: float


class Throttle:
    """Sliding-window rate limiter for an outbound API.

    Deliberately client-side and conservative: the upstream limits are not
    published at a stable URL, so we stay well inside plausible ones rather
    than discovering them through 429s.
    """

    def __init__(
        self,
        limits: Sequence[RateLimit],
        clock: Clock,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._limits = list(limits)
        self._clock = clock
        self._sleep = sleep
        self._hits: dict[float, deque[float]] = {
            limit.per_seconds: deque() for limit in self._limits
        }

    def _prune(self, now: float) -> None:
        for limit in self._limits:
            hits = self._hits[limit.per_seconds]
            while hits and now - hits[0] >= limit.per_seconds:
                hits.popleft()

    def _wait_for(self, now: float) -> float:
        """Seconds until one more request fits in every window (0 if it already does)."""
        wait = 0.0
        for limit in self._limits:
            hits = self._hits[limit.per_seconds]
            if len(hits) >= limit.requests:
                wait = max(wait, limit.per_seconds - (now - hits[0]))
        return wait

    async def acquire(self) -> None:
        while True:
            now = self._clock.now().timestamp()
            self._prune(now)
            wait = self._wait_for(now)
            if wait <= 0:
                for limit in self._limits:
                    self._hits[limit.per_seconds].append(now)
                return
            await self._sleep(wait)

    def sustainable_interval(self, requests_per_cycle: int) -> float:
        if requests_per_cycle <= 0:
            return 0.0
        return max(
            requests_per_cycle * limit.per_seconds / limit.requests for limit in self._limits
        )

    def in_flight_window(self) -> dict[float, int]:
        self._prune(self._clock.now().timestamp())
        return {window: len(hits) for window, hits in self._hits.items()}


def upstox_limits(settings: Settings) -> list[RateLimit]:
    return [
        RateLimit(requests=settings.upstox_rate_per_second, per_seconds=1.0),
        RateLimit(requests=settings.upstox_rate_per_minute, per_seconds=60.0),
        RateLimit(requests=settings.upstox_rate_per_half_hour, per_seconds=1800.0),
    ]
```

Add to `Settings` in `backend/src/paperbull/config.py`:
```python
    upstox_rate_per_second: int = 10
    upstox_rate_per_minute: int = 120
    upstox_rate_per_half_hour: int = 800
```
and to `.env.example`, under the existing Upstox block:
```dotenv
# Client-side Upstox rate limits. Conservative by default because Upstox does not
# publish its limits at a stable URL; raise once you know the real numbers.
PAPERBULL_UPSTOX_RATE_PER_SECOND=10
PAPERBULL_UPSTOX_RATE_PER_MINUTE=120
PAPERBULL_UPSTOX_RATE_PER_HALF_HOUR=800
```

- [ ] **Step 4: Run the throttle tests**

Run: `cd backend && uv run pytest tests/market_data/test_throttle.py -v`
Expected: 5 passed.

- [ ] **Step 5: Write the failing client tests**

Append to `backend/tests/market_data/test_upstox_client.py`:
```python
async def test_every_request_passes_through_the_throttle() -> None:
    clock = FakeClock(datetime(2026, 9, 28, 4, 0, tzinfo=UTC))
    throttle = Throttle([RateLimit(requests=1, per_seconds=1.0)], clock, sleep=AdvancingSleep(clock))
    with respx.mock:
        respx.get(f"{BASE}/v3/market-quote/ltp").mock(
            return_value=httpx.Response(200, json={"status": "success", "data": {}})
        )
        async with UpstoxClient("token", throttle=throttle) as client:
            await client.ltp([RELIANCE])
            await client.ltp([INFY])
    # Two requests, one per second allowed: the second had to wait.
    assert throttle.in_flight_window() == {1.0: 1}


@respx.mock
async def test_a_429_is_retried_after_retry_after_then_succeeds() -> None:
    clock = FakeClock(datetime(2026, 9, 28, 4, 0, tzinfo=UTC))
    sleep = AdvancingSleep(clock)
    route = respx.get(f"{BASE}/v3/market-quote/ltp")
    route.side_effect = [
        httpx.Response(429, headers={"Retry-After": "3"}, json={"status": "error"}),
        httpx.Response(200, json={"status": "success", "data": {}}),
    ]
    async with UpstoxClient("token", clock=clock, sleep=sleep) as client:
        assert await client.ltp([RELIANCE]) == {}
    assert sleep.slept == [pytest.approx(3.0)]
    assert route.call_count == 2


@respx.mock
async def test_a_persistent_429_raises_after_the_retry_budget() -> None:
    clock = FakeClock(datetime(2026, 9, 28, 4, 0, tzinfo=UTC))
    respx.get(f"{BASE}/v3/market-quote/ltp").mock(
        return_value=httpx.Response(429, headers={"Retry-After": "1"}, json={"status": "error"})
    )
    async with UpstoxClient("token", clock=clock, sleep=AdvancingSleep(clock), max_retries=2) as client:
        with pytest.raises(UpstoxError, match="rate limit"):
            await client.ltp([RELIANCE])


@respx.mock
async def test_a_missing_or_absurd_retry_after_is_capped() -> None:
    clock = FakeClock(datetime(2026, 9, 28, 4, 0, tzinfo=UTC))
    sleep = AdvancingSleep(clock)
    route = respx.get(f"{BASE}/v3/market-quote/ltp")
    route.side_effect = [
        httpx.Response(429, headers={"Retry-After": "99999"}, json={"status": "error"}),
        httpx.Response(200, json={"status": "success", "data": {}}),
    ]
    async with UpstoxClient("token", clock=clock, sleep=sleep) as client:
        await client.ltp([RELIANCE])
    assert sleep.slept == [pytest.approx(60.0)]
```
Import `AdvancingSleep` from `tests.market_data.test_throttle`, plus `Throttle`, `RateLimit` and `FakeClock`.

- [ ] **Step 6: Run to verify failure**

Run: `cd backend && uv run pytest tests/market_data/test_upstox_client.py -v`
Expected: FAIL — `UpstoxClient()` takes no `throttle` / `clock` / `sleep` / `max_retries` arguments.

- [ ] **Step 7: Wire the client**

In `backend/src/paperbull/market_data/upstox/client.py`, extend the constructor and the request path:
```python
    def __init__(
        self,
        token: str,
        *,
        base_url: str = "https://api.upstox.com",
        max_keys_per_request: int = 500,
        throttle: Throttle | None = None,
        clock: Clock | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        max_retries: int = 2,
    ) -> None:
        ...
        self._throttle = throttle
        self._clock = clock
        self._sleep = sleep
        self._max_retries = max_retries
```
and replace the body of `_get` so it throttles, then retries a 429:
```python
_MAX_RETRY_AFTER = 60.0


def _retry_after(response: httpx.Response) -> float:
    raw = response.headers.get("Retry-After", "")
    try:
        seconds = float(raw)
    except ValueError:
        seconds = 1.0
    return min(max(seconds, 0.0), _MAX_RETRY_AFTER)


    async def _get(self, path: str, params: dict[str, str] | None = None) -> Any:
        if not self.enabled:
            raise SourceUnavailable("upstox token not configured")
        for attempt in range(self._max_retries + 1):
            if self._throttle is not None:
                await self._throttle.acquire()
            response = await self._client_or_create().get(f"{self._base_url}{path}", params=params)
            if response.status_code == 429:
                if attempt == self._max_retries:
                    raise UpstoxError("upstox rate limit reached")
                await self._sleep(_retry_after(response))
                continue
            if response.status_code in (401, 403):
                raise UpstoxError(_message(response.json()))
            response.raise_for_status()
            payload = response.json()
            if isinstance(payload, dict) and payload.get("status") == "error":
                raise UpstoxError(_message(payload))
            return payload
        raise UpstoxError("upstox rate limit reached")  # unreachable; satisfies the type checker
```
Use whatever the file already calls its lazy-client accessor (added in M1b so the streamer could hold a long-lived client); do not rename it.

- [ ] **Step 8: Write the failing streamer test**

Append to `backend/tests/market_data/test_streamer.py`:
```python
async def test_poll_interval_scales_with_the_interest_set(redis_client, db_sessionmaker) -> None:
    clock = FakeClock(OPEN)
    throttle = Throttle(
        [RateLimit(requests=120, per_seconds=60.0), RateLimit(requests=800, per_seconds=1800.0)],
        clock,
    )
    streamer = make_streamer(redis_client, clock, [FakePoller("upstox_rest", "live", [[]])],
                             sessionmaker=db_sessionmaker, throttle=throttle)
    # One request's worth of instruments stays on the configured floor.
    assert streamer.poll_interval_for(10) == pytest.approx(streamer.config.poll_interval)
    # 2,668 instruments is six batched requests per cycle, which the half-hour
    # window only sustains every 13.5s — well above the 0.01s test floor.
    assert streamer.poll_interval_for(2668) == pytest.approx(13.5)


async def test_without_a_throttle_the_interval_is_the_configured_one(redis_client, db_sessionmaker) -> None:
    streamer = make_streamer(redis_client, FakeClock(OPEN), [FakePoller("upstox_rest", "live", [[]])],
                             sessionmaker=db_sessionmaker)
    assert streamer.poll_interval_for(5000) == pytest.approx(streamer.config.poll_interval)
```
Extend the module's `make_streamer` helper with a `throttle=None` keyword that it passes through.

- [ ] **Step 9: Run to verify failure**

Run: `cd backend && uv run pytest tests/market_data/test_streamer.py -v`
Expected: FAIL — `Streamer` has no `poll_interval_for` and `make_streamer` rejects `throttle`.

- [ ] **Step 10: Wire the streamer**

Add to `Streamer` (dataclass field `throttle: Throttle | None = None`, and `max_keys_per_request: int = 500` on `StreamerConfig`):
```python
    def poll_interval_for(self, id_count: int) -> float:
        """How long to wait before the next poll cycle.

        A poll costs one Upstox request per batch of instrument keys, so a large
        interest set has to poll less often to stay inside the rate limits. The
        configured interval is the floor, never the ceiling.
        """
        if self.throttle is None:
            return self.config.poll_interval
        requests = max(1, ceil(id_count / self.config.max_keys_per_request))
        return max(self.config.poll_interval, self.throttle.sustainable_interval(requests))
```
and in `poll_loop`, replace `await self.sleep(self.config.poll_interval)` with a wait based on the set size the cycle just served:
```python
            watching = len(await self.store.interested())
            await self.sleep(self.poll_interval_for(watching))
```
In `build_streamer`, construct the throttle from settings and pass it both to the `UpstoxClient` and to the `Streamer` (only on the `auto` branch, where Upstox is in play):
```python
    throttle = Throttle(upstox_limits(settings), clock)
    ...
            client = UpstoxClient(
                settings.upstox_access_token,
                base_url=settings.upstox_base_url,
                throttle=throttle,
                clock=clock,
            )
    ...
    return Streamer(..., throttle=throttle if settings.live_source == "auto" else None)
```

- [ ] **Step 11: Run the suite and the gate**

Run: `cd backend && uv run pytest tests -q && uv run mypy && uv run ruff check . && uv run ruff format --check .`
Expected: all green, with the new throttle, client and streamer tests passing.

- [ ] **Step 12: Commit**

```bash
git add backend/src/paperbull/market_data/throttle.py backend/src/paperbull/market_data/upstox/client.py backend/src/paperbull/market_data/live/streamer.py backend/src/paperbull/config.py backend/tests/market_data .env.example
git commit -m "feat(market_data): throttle Upstox requests and scale polling with the interest set"
```

---

### Task 2: Asset-class and market-session seams

The two places NSE assumptions would otherwise harden into the trading schema. No crypto code — seams only.

**Files:**
- Create: `backend/alembic/versions/0011_asset_class.py`, `backend/src/paperbull/market_data/sessions.py`, `backend/tests/market_data/test_sessions.py`
- Modify: `backend/src/paperbull/market_data/instruments/models.py`, `backend/src/paperbull/market_data/live/streamer.py`, `backend/src/paperbull/market_data/routes.py`
- Modify test: `backend/tests/market_data/test_streamer.py`

**Interfaces:**
- Produces:
  - `instruments.asset_class` — `String(16)`, not null, server default `'nse_equity'`, indexed. `Instrument.asset_class: Mapped[str]`.
  - `paperbull.market_data.sessions`:
    - `class AssetClass: NSE_EQUITY = "nse_equity"` — a namespace of constants, not an enum, so adding one is additive.
    - `class MarketSessions(Protocol)`: `@property asset_class(self) -> str`; `def is_open(self, at: datetime) -> bool`; `def is_trading_day(self, day: date) -> bool`; `def session_bounds(self, day: date) -> tuple[datetime, datetime] | None` (UTC); `def previous_trading_day(self, before: date) -> date`.
    - `class NseSessions`: wraps a `TradingCalendar`; `NseSessions(calendar: TradingCalendar)`.
    - `async def sessions_for(asset_class: str, session: AsyncSession) -> MarketSessions` — `nse_equity` loads the calendar and returns `NseSessions`; anything else raises `UnknownAssetClass(asset_class)`.
    - `class UnknownAssetClass(Exception)`.
  - `InstrumentOut` gains `asset_class: str`.
- The `Streamer` asks a `MarketSessions` whether the market is open instead of calling `TradingCalendar` itself: `Streamer.sessions: MarketSessions | None` (None keeps the `always_on` behaviour tests rely on).

**Adding an asset class later** (documented in `sessions.py`'s module docstring, not implemented): add a constant to `AssetClass`, add a `MarketSessions` implementation (crypto: always open, every day a trading day), register it in `sessions_for`, and add its quantity/price validation rules to `trading/validation.py`. No schema change, no changes to orders, fills, holdings or P&L.

- [ ] **Step 1: Write the migration**

`backend/alembic/versions/0011_asset_class.py`:
```python
"""instruments.asset_class

Revision ID: 0011
Revises: 0010
"""

import sqlalchemy as sa
from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "instruments",
        sa.Column(
            "asset_class",
            sa.String(16),
            nullable=False,
            server_default=sa.text("'nse_equity'"),
        ),
    )
    op.create_index("ix_instruments_asset_class", "instruments", ["asset_class"])


def downgrade() -> None:
    op.drop_index("ix_instruments_asset_class", table_name="instruments")
    op.drop_column("instruments", "asset_class")
```

- [ ] **Step 2: Write the failing tests**

`backend/tests/market_data/test_sessions.py`:
```python
from datetime import UTC, date, datetime

import pytest

from paperbull.market_data.calendar.domain import CalendarDay, TradingCalendar
from paperbull.market_data.sessions import (
    AssetClass,
    MarketSessions,
    NseSessions,
    UnknownAssetClass,
    sessions_for,
)


def nse() -> NseSessions:
    # 2026-09-28 is a Monday; make the 29th a holiday to prove the calendar is used.
    return NseSessions(TradingCalendar([CalendarDay(date(2026, 9, 29), False, note="Test holiday")]))


def test_nse_sessions_satisfies_the_protocol() -> None:
    sessions: MarketSessions = nse()
    assert sessions.asset_class == AssetClass.NSE_EQUITY


def test_open_only_inside_the_session() -> None:
    sessions = nse()
    assert sessions.is_open(datetime(2026, 9, 28, 5, 0, tzinfo=UTC)) is True  # 10:30 IST
    assert sessions.is_open(datetime(2026, 9, 28, 3, 0, tzinfo=UTC)) is False  # 08:30 IST
    assert sessions.is_open(datetime(2026, 9, 28, 11, 0, tzinfo=UTC)) is False  # 16:30 IST


def test_holidays_and_weekends_are_not_trading_days() -> None:
    sessions = nse()
    assert sessions.is_trading_day(date(2026, 9, 28)) is True
    assert sessions.is_trading_day(date(2026, 9, 29)) is False  # holiday override
    assert sessions.is_trading_day(date(2026, 9, 27)) is False  # Sunday


def test_session_bounds_are_utc_and_none_on_a_closed_day() -> None:
    sessions = nse()
    bounds = sessions.session_bounds(date(2026, 9, 28))
    assert bounds == (
        datetime(2026, 9, 28, 3, 45, tzinfo=UTC),   # 09:15 IST
        datetime(2026, 9, 28, 10, 0, tzinfo=UTC),   # 15:30 IST
    )
    assert sessions.session_bounds(date(2026, 9, 29)) is None


def test_previous_trading_day_skips_the_holiday() -> None:
    assert nse().previous_trading_day(date(2026, 9, 30)) == date(2026, 9, 28)


async def test_sessions_for_builds_nse_from_the_database(db_session) -> None:
    sessions = await sessions_for(AssetClass.NSE_EQUITY, db_session)
    assert sessions.asset_class == AssetClass.NSE_EQUITY


async def test_sessions_for_rejects_an_unknown_asset_class(db_session) -> None:
    with pytest.raises(UnknownAssetClass, match="crypto"):
        await sessions_for("crypto", db_session)
```

- [ ] **Step 3: Run to verify failure**

Run: `cd backend && uv run pytest tests/market_data/test_sessions.py -v`
Expected: FAIL — `paperbull.market_data.sessions` missing.

- [ ] **Step 4: Implement the seam**

`backend/src/paperbull/market_data/sessions.py`:
```python
"""Market sessions behind one interface, so the trading engine never asks the
NSE calendar directly.

Adding an asset class (crypto, say) is additive and touches nothing in
`trading/`: add a constant to `AssetClass`, write a `MarketSessions`
implementation for it (a 24/7 market answers True to `is_open` and
`is_trading_day` and returns whole-day `session_bounds`), register it in
`sessions_for`, and add its quantity and price rules to
`trading/validation.py`. Orders, fills, holdings and P&L need no changes:
quantity is already NUMERIC and instruments already carry an asset class.
"""

from datetime import UTC, date, datetime, time, timedelta
from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.calendar.domain import TradingCalendar
from paperbull.market_data.calendar.repository import load_calendar


class UnknownAssetClass(Exception):
    pass


class AssetClass:
    NSE_EQUITY = "nse_equity"


class MarketSessions(Protocol):
    @property
    def asset_class(self) -> str: ...

    def is_open(self, at: datetime) -> bool: ...

    def is_trading_day(self, day: date) -> bool: ...

    def session_bounds(self, day: date) -> tuple[datetime, datetime] | None: ...

    def previous_trading_day(self, before: date) -> date: ...


class NseSessions:
    """NSE cash market: 09:15–15:30 IST on calendar trading days."""

    def __init__(self, calendar: TradingCalendar) -> None:
        self._calendar = calendar

    @property
    def asset_class(self) -> str:
        return AssetClass.NSE_EQUITY

    def is_open(self, at: datetime) -> bool:
        return self._calendar.is_market_open(at)

    def is_trading_day(self, day: date) -> bool:
        return self._calendar.is_trading_day(day)

    def session_bounds(self, day: date) -> tuple[datetime, datetime] | None:
        session = self._calendar.session(day)
        if session is None:
            return None
        return (session.opens_at, session.closes_at)

    def previous_trading_day(self, before: date) -> date:
        return self._calendar.previous_trading_day(before)


async def sessions_for(asset_class: str, session: AsyncSession) -> MarketSessions:
    if asset_class == AssetClass.NSE_EQUITY:
        return NseSessions(await load_calendar(session))
    raise UnknownAssetClass(asset_class)
```
Add to `Instrument`:
```python
    asset_class: Mapped[str] = mapped_column(
        String(16), default=AssetClass.NSE_EQUITY, server_default=text("'nse_equity'"), index=True
    )
```
(import `text` from `sqlalchemy` and `AssetClass` from `paperbull.market_data.sessions`; if that import would cycle, define the literal `"nse_equity"` in the model and assert equality with `AssetClass.NSE_EQUITY` in a test instead — say which you did in your report.)

Add `asset_class: str` to `InstrumentOut` in `backend/src/paperbull/market_data/routes.py` and to the `_instrument_out` helper, then run `make api-types`.

- [ ] **Step 5: Route the streamer through the seam**

In `backend/src/paperbull/market_data/live/streamer.py`, replace the direct calendar use in `market_open()`:
```python
    async def market_open(self) -> bool:
        if self.always_on:
            return True
        async with self.sessionmaker() as session:
            sessions = await sessions_for(AssetClass.NSE_EQUITY, session)
        return sessions.is_open(self.clock.now())
```
The existing tests for closed-market behaviour must keep passing unchanged — this is a refactor behind the same behaviour, so if any test needs editing, that is a signal you changed behaviour by accident.

- [ ] **Step 6: Run migration and tests**

Run: `cd backend && uv run alembic upgrade head && uv run pytest tests -q && uv run mypy && uv run ruff check . && uv run ruff format --check .`
Expected: migration applies; all green. Confirm the column: `docker compose exec -T postgres psql -U paperbull -d paperbull -c "\d instruments" | grep asset_class`.

- [ ] **Step 7: Commit**

```bash
git add backend/alembic/versions/0011_asset_class.py backend/src/paperbull/market_data backend/tests/market_data frontend/src/api
git commit -m "feat(market_data): add an asset class and put market sessions behind an interface"
```

---

### Task 3: Portfolios and the cash ledger

**Files:**
- Create: `backend/alembic/versions/0012_portfolios_cash_ledger.py`, `backend/src/paperbull/trading/__init__.py`, `enums.py`, `errors.py`, `models.py`, `ledger.py`, `portfolios.py`, `backend/tests/trading/__init__.py`, `backend/tests/trading/test_ledger.py`, `backend/tests/trading/test_portfolios.py`
- Modify: `backend/pyproject.toml` (coverage gate covers `paperbull.trading` too), `Makefile` (`coverage-market-data` → also gate `trading`)

**Interfaces:**
- Produces `paperbull.trading.enums` (plain string constants, not DB enums, so adding a value is additive):
  - `class OrderSide: BUY = "buy"; SELL = "sell"`
  - `class OrderType: MARKET = "market"; LIMIT = "limit"`
  - `class OrderStatus: PENDING = "pending"; FILLED = "filled"; CANCELLED = "cancelled"; REJECTED = "rejected"; EXPIRED = "expired"`
  - `class Validity: DAY = "DAY"; GTC = "GTC"`
  - `class LedgerType: INITIAL = "initial"; BUY = "buy"; SELL = "sell"; CHARGES = "charges"; DIVIDEND = "dividend"; RESERVE = "reserve"; RELEASE = "release"; RESET = "reset"`
  - `class DataQuality: LIVE = "live"; DELAYED = "delayed"; RECONCILED = "reconciled"`
  - `class PortfolioKind: USER = "user"; MODEL = "model"`
  - `class PortfolioStatus: ACTIVE = "active"; ARCHIVED = "archived"`
- Produces `paperbull.trading.errors` (all `DomainError` subclasses, so the existing envelope handles them):
  - `PortfolioNotFound` → `portfolio_not_found`, 404
  - `NotYourPortfolio` → `forbidden`, 403
  - `OrderRejected` → `order_rejected`, 422
  - `OrderNotFound` → `order_not_found`, 404
  - `OrderNotCancellable` → `order_not_cancellable`, 409
  - `OrderNotFillable` → `order_not_fillable`, 409 — an order that is not `pending`, or a sell with nothing held. Distinct from `OrderRejected` (which is a user-facing validation failure at placement) because this signals an engine-state problem, not bad input.
- Produces `paperbull.trading.models`: `Portfolio`, `CashLedgerEntry` (the order/fill/holding models arrive in Task 5).
- Produces `paperbull.trading.ledger`:
  - `async def append(session, *, portfolio_id: int, amount: Decimal, kind: str, clock: Clock, ref_type: str | None = None, ref_id: int | None = None) -> CashLedgerEntry`
  - `async def balance(session, portfolio_id: int) -> Decimal` — `SUM(amount)`, `Decimal("0.00")` when empty, quantized to paise. **This is available cash: reserves are negative entries already inside the sum.**
  - `async def reserve(session, *, portfolio_id, amount, clock, ref_type, ref_id) -> CashLedgerEntry` and `async def release(...)` — thin wrappers that enforce the sign (`reserve` stores `-abs(amount)`, `release` stores `+abs(amount)`).
- Produces `paperbull.trading.portfolios`:
  - `STARTING_CAPITAL = Decimal("1000000.00")` (₹10 lakh)
  - `async def create_portfolio(session, clock, *, user_id: UUID, name: str, starting_capital: Decimal = STARTING_CAPITAL) -> Portfolio` — inserts the row and its `initial` ledger entry in one transaction.
  - `async def get_portfolio(session, portfolio_id: int, *, user_id: UUID) -> Portfolio` — raises `PortfolioNotFound` when absent, `NotYourPortfolio` when it belongs to someone else. **Every route uses this rather than a bare query** (§9.2).
  - `async def list_portfolios(session, user_id: UUID) -> list[Portfolio]` — active first, newest first.
  - `async def reset_portfolio(session, clock, portfolio: Portfolio) -> Portfolio` — archives the given portfolio (read-only thereafter) and returns a fresh one with the same name and starting capital, per §4.5.

- [ ] **Step 1: Write the migration**

`backend/alembic/versions/0012_portfolios_cash_ledger.py`:
```python
"""portfolios and cash_ledger

Revision ID: 0012
Revises: 0011
"""

import sqlalchemy as sa
from alembic import op

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "portfolios",
        sa.Column("id", sa.Integer(), sa.Identity(), primary_key=True),
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=True),
        sa.Column("kind", sa.String(8), nullable=False),
        sa.Column("strategy_code", sa.String(32), nullable=True),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("starting_capital", sa.Numeric(18, 2), nullable=False),
        sa.Column("status", sa.String(8), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("kind IN ('user','model')", name="ck_portfolios_kind"),
        sa.CheckConstraint("status IN ('active','archived')", name="ck_portfolios_status"),
        sa.CheckConstraint(
            "(kind = 'user' AND user_id IS NOT NULL) OR (kind = 'model' AND strategy_code IS NOT NULL)",
            name="ck_portfolios_owner",
        ),
    )
    op.create_index("ix_portfolios_user", "portfolios", ["user_id", "status"])

    op.create_table(
        "cash_ledger",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column(
            "portfolio_id",
            sa.Integer(),
            sa.ForeignKey("portfolios.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("amount", sa.Numeric(18, 2), nullable=False),
        sa.Column("type", sa.String(16), nullable=False),
        sa.Column("ref_type", sa.String(16), nullable=True),
        sa.Column("ref_id", sa.BigInteger(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_cash_ledger_portfolio", "cash_ledger", ["portfolio_id", "id"])


def downgrade() -> None:
    op.drop_index("ix_cash_ledger_portfolio", table_name="cash_ledger")
    op.drop_table("cash_ledger")
    op.drop_index("ix_portfolios_user", table_name="portfolios")
    op.drop_table("portfolios")
```
The `ck_portfolios_owner` check is what keeps a model portfolio (M3) from being ownerless *and* strategy-less; it is the only forward-looking thing in this migration.

- [ ] **Step 2: Write the failing tests**

`backend/tests/trading/test_ledger.py`:
```python
from datetime import UTC, datetime
from decimal import Decimal

from paperbull.trading import ledger
from paperbull.trading.enums import LedgerType
from paperbull.trading.portfolios import STARTING_CAPITAL, create_portfolio
from paperbull.platform.clock import FakeClock

NOW = datetime(2026, 9, 28, 4, 0, tzinfo=UTC)


async def make_portfolio(db_session, email: str = "a@example.com"):
    """A signed-up user with one funded portfolio. Shared by the trading tests."""
    from datetime import timedelta

    from paperbull.accounts.service import AccountsService

    clock = FakeClock(NOW)
    accounts = AccountsService(db_session, clock, timedelta(days=14))
    user = await accounts.signup(email, "long enough pw")
    return await create_portfolio(db_session, clock, user_id=user.id, name="Practice")


async def test_a_new_portfolio_starts_with_ten_lakh(db_session) -> None:
    portfolio = await make_portfolio(db_session)
    assert await ledger.balance(db_session, portfolio.id) == STARTING_CAPITAL


async def test_balance_is_the_sum_of_entries(db_session) -> None:
    portfolio = await make_portfolio(db_session)
    clock = FakeClock(NOW)
    await ledger.append(
        db_session, portfolio_id=portfolio.id, amount=Decimal("-125000.00"),
        kind=LedgerType.BUY, clock=clock,
    )
    await ledger.append(
        db_session, portfolio_id=portfolio.id, amount=Decimal("-148.43"),
        kind=LedgerType.CHARGES, clock=clock,
    )
    assert await ledger.balance(db_session, portfolio.id) == Decimal("874851.57")


async def test_reserve_and_release_are_sign_safe(db_session) -> None:
    portfolio = await make_portfolio(db_session)
    clock = FakeClock(NOW)
    # Both called with a positive amount; the helpers own the sign.
    await ledger.reserve(
        db_session, portfolio_id=portfolio.id, amount=Decimal("125148.43"),
        clock=clock, ref_type="order", ref_id=1,
    )
    assert await ledger.balance(db_session, portfolio.id) == Decimal("874851.57")
    await ledger.release(
        db_session, portfolio_id=portfolio.id, amount=Decimal("125148.43"),
        clock=clock, ref_type="order", ref_id=1,
    )
    assert await ledger.balance(db_session, portfolio.id) == STARTING_CAPITAL


async def test_balance_of_an_empty_portfolio_is_zero_not_none(db_session) -> None:
    assert await ledger.balance(db_session, 999_999) == Decimal("0.00")
```

`backend/tests/trading/test_portfolios.py`:
```python
import pytest

from paperbull.trading.enums import PortfolioStatus
from paperbull.trading.errors import NotYourPortfolio, PortfolioNotFound
from paperbull.trading.portfolios import (
    STARTING_CAPITAL,
    get_portfolio,
    list_portfolios,
    reset_portfolio,
)
from paperbull.trading import ledger

from .test_ledger import NOW, make_portfolio
from paperbull.platform.clock import FakeClock


async def test_get_portfolio_enforces_ownership(db_session) -> None:
    mine = await make_portfolio(db_session, "mine@example.com")
    theirs = await make_portfolio(db_session, "theirs@example.com")

    assert (await get_portfolio(db_session, mine.id, user_id=mine.user_id)).id == mine.id
    with pytest.raises(NotYourPortfolio):
        await get_portfolio(db_session, theirs.id, user_id=mine.user_id)
    with pytest.raises(PortfolioNotFound):
        await get_portfolio(db_session, 999_999, user_id=mine.user_id)


async def test_reset_archives_the_old_portfolio_and_funds_a_new_one(db_session) -> None:
    clock = FakeClock(NOW)
    original = await make_portfolio(db_session)
    await ledger.append(
        db_session, portfolio_id=original.id, amount=Decimal("-500000.00"),
        kind="buy", clock=clock,
    )

    fresh = await reset_portfolio(db_session, clock, original)

    assert fresh.id != original.id
    assert fresh.name == original.name
    assert original.status == PortfolioStatus.ARCHIVED
    assert await ledger.balance(db_session, fresh.id) == STARTING_CAPITAL
    # The archived portfolio keeps its history rather than being deleted.
    assert await ledger.balance(db_session, original.id) == Decimal("500000.00")


async def test_list_returns_active_before_archived(db_session) -> None:
    clock = FakeClock(NOW)
    original = await make_portfolio(db_session)
    fresh = await reset_portfolio(db_session, clock, original)
    listed = await list_portfolios(db_session, original.user_id)
    assert [p.id for p in listed] == [fresh.id, original.id]
```
(add `from decimal import Decimal` where the tests use it.)

- [ ] **Step 3: Run to verify failure**

Run: `cd backend && uv run pytest tests/trading -v`
Expected: FAIL — `paperbull.trading` does not exist.

- [ ] **Step 4: Implement enums, errors and models**

`backend/src/paperbull/trading/__init__.py`: empty.

`backend/src/paperbull/trading/enums.py`: the eight constant classes listed in Interfaces above, each a bare class of `str` class attributes with a one-line docstring.

`backend/src/paperbull/trading/errors.py`:
```python
from paperbull.platform.errors import DomainError


class PortfolioNotFound(DomainError):
    code, status_code = "portfolio_not_found", 404


class NotYourPortfolio(DomainError):
    code, status_code = "forbidden", 403


class OrderRejected(DomainError):
    code, status_code = "order_rejected", 422


class OrderNotFound(DomainError):
    code, status_code = "order_not_found", 404


class OrderNotCancellable(DomainError):
    code, status_code = "order_not_cancellable", 409


class OrderNotFillable(DomainError):
    code, status_code = "order_not_fillable", 409
```

`backend/src/paperbull/trading/models.py`:
```python
from datetime import datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import BigInteger, DateTime, ForeignKey, Identity, Integer, Numeric, String, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from paperbull.platform.db import Base


class Portfolio(Base):
    __tablename__ = "portfolios"

    id: Mapped[int] = mapped_column(Integer, Identity(), primary_key=True)
    user_id: Mapped[UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=True
    )
    kind: Mapped[str] = mapped_column(String(8))
    strategy_code: Mapped[str | None] = mapped_column(String(32), nullable=True)
    name: Mapped[str] = mapped_column(Text)
    starting_capital: Mapped[Decimal] = mapped_column(Numeric(18, 2))
    status: Mapped[str] = mapped_column(String(8))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class CashLedgerEntry(Base):
    __tablename__ = "cash_ledger"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    portfolio_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("portfolios.id", ondelete="CASCADE")
    )
    amount: Mapped[Decimal] = mapped_column(Numeric(18, 2))
    type: Mapped[str] = mapped_column(String(16))
    ref_type: Mapped[str | None] = mapped_column(String(16), nullable=True)
    ref_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
```

- [ ] **Step 5: Implement the ledger**

`backend/src/paperbull/trading/ledger.py`:
```python
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.platform.clock import Clock
from paperbull.trading.enums import LedgerType
from paperbull.trading.models import CashLedgerEntry

_PAISE = Decimal("0.01")


async def append(
    session: AsyncSession,
    *,
    portfolio_id: int,
    amount: Decimal,
    kind: str,
    clock: Clock,
    ref_type: str | None = None,
    ref_id: int | None = None,
) -> CashLedgerEntry:
    entry = CashLedgerEntry(
        portfolio_id=portfolio_id,
        amount=amount.quantize(_PAISE),
        type=kind,
        ref_type=ref_type,
        ref_id=ref_id,
        created_at=clock.now(),
    )
    session.add(entry)
    await session.flush()
    return entry


async def balance(session: AsyncSession, portfolio_id: int) -> Decimal:
    """Available cash: every entry summed, reserves included as negatives."""
    total = await session.scalar(
        select(func.coalesce(func.sum(CashLedgerEntry.amount), 0)).where(
            CashLedgerEntry.portfolio_id == portfolio_id
        )
    )
    return Decimal(total or 0).quantize(_PAISE)


async def reserve(
    session: AsyncSession,
    *,
    portfolio_id: int,
    amount: Decimal,
    clock: Clock,
    ref_type: str,
    ref_id: int,
) -> CashLedgerEntry:
    return await append(
        session,
        portfolio_id=portfolio_id,
        amount=-abs(amount),
        kind=LedgerType.RESERVE,
        clock=clock,
        ref_type=ref_type,
        ref_id=ref_id,
    )


async def release(
    session: AsyncSession,
    *,
    portfolio_id: int,
    amount: Decimal,
    clock: Clock,
    ref_type: str,
    ref_id: int,
) -> CashLedgerEntry:
    return await append(
        session,
        portfolio_id=portfolio_id,
        amount=abs(amount),
        kind=LedgerType.RELEASE,
        clock=clock,
        ref_type=ref_type,
        ref_id=ref_id,
    )
```

- [ ] **Step 6: Implement the portfolio service**

`backend/src/paperbull/trading/portfolios.py`:
```python
from decimal import Decimal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.platform.clock import Clock
from paperbull.trading import ledger
from paperbull.trading.enums import LedgerType, PortfolioKind, PortfolioStatus
from paperbull.trading.errors import NotYourPortfolio, PortfolioNotFound
from paperbull.trading.models import Portfolio

STARTING_CAPITAL = Decimal("1000000.00")  # ₹10 lakh, per spec §4.5


async def create_portfolio(
    session: AsyncSession,
    clock: Clock,
    *,
    user_id: UUID,
    name: str,
    starting_capital: Decimal = STARTING_CAPITAL,
) -> Portfolio:
    portfolio = Portfolio(
        user_id=user_id,
        kind=PortfolioKind.USER,
        strategy_code=None,
        name=name,
        starting_capital=starting_capital,
        status=PortfolioStatus.ACTIVE,
        created_at=clock.now(),
    )
    session.add(portfolio)
    await session.flush()
    await ledger.append(
        session,
        portfolio_id=portfolio.id,
        amount=starting_capital,
        kind=LedgerType.INITIAL,
        clock=clock,
    )
    await session.commit()
    return portfolio


async def get_portfolio(session: AsyncSession, portfolio_id: int, *, user_id: UUID) -> Portfolio:
    portfolio = await session.get(Portfolio, portfolio_id)
    if portfolio is None:
        raise PortfolioNotFound(f"No portfolio with id {portfolio_id}")
    if portfolio.user_id != user_id:
        raise NotYourPortfolio("This portfolio belongs to another account")
    return portfolio


async def list_portfolios(session: AsyncSession, user_id: UUID) -> list[Portfolio]:
    rows = await session.scalars(
        select(Portfolio)
        .where(Portfolio.user_id == user_id)
        .order_by(
            (Portfolio.status != PortfolioStatus.ACTIVE),  # active first
            Portfolio.created_at.desc(),
        )
    )
    return list(rows)


async def reset_portfolio(session: AsyncSession, clock: Clock, portfolio: Portfolio) -> Portfolio:
    """Archive this portfolio read-only and hand back a freshly funded one (§4.5)."""
    portfolio.status = PortfolioStatus.ARCHIVED
    await session.flush()
    fresh = await create_portfolio(
        session,
        clock,
        user_id=portfolio.user_id,  # type: ignore[arg-type]  # user portfolios always have one
        name=portfolio.name,
        starting_capital=portfolio.starting_capital,
    )
    return fresh
```
Note the `reset` ledger type exists in the enum for M2b's snapshot/audit trail; `reset_portfolio` does not write one because the archived portfolio's balance is left intact by design (the test asserts this).

- [ ] **Step 7: Extend the coverage gate to `trading`**

In `Makefile`, rename the target and widen it (keep `check`'s dependency list in step):
```makefile
coverage-domain:
	cd backend && uv run pytest --cov=paperbull.market_data --cov=paperbull.trading \
	  --cov-report=term-missing --cov-fail-under=90
```
Update `check:` to depend on `coverage-domain` instead of `coverage-market-data`, and grep for any other reference to the old name.

- [ ] **Step 8: Run migration, tests and the gate**

Run: `cd backend && uv run alembic upgrade head && uv run pytest tests/trading -v && uv run pytest tests -q && uv run mypy && uv run ruff check . && uv run ruff format --check .`
Expected: migration applies; 8 new tests pass; suite green.

- [ ] **Step 9: Commit**

```bash
git add backend/alembic/versions/0012_portfolios_cash_ledger.py backend/src/paperbull/trading backend/tests/trading Makefile
git commit -m "feat(trading): add portfolios and a derived-balance cash ledger"
```

---

### Task 4: Charge rates and the charge calculator

**Files:**
- Create: `backend/alembic/versions/0013_charge_rates.py`, `backend/src/paperbull/trading/charges.py`, `backend/src/paperbull/trading/charge_repository.py`, `backend/tests/trading/test_charges.py`
- Modify: `backend/src/paperbull/trading/models.py`

**Interfaces:**
- Produces `ChargeRate` model on `charge_rates` — `id`, `effective_from` (Date, unique), `rates` (JSONB), `created_at`.
- Produces `paperbull.trading.charges`:
  - `@dataclass(frozen=True) class ChargeRates`: `brokerage_pct: Decimal`, `brokerage_flat: Decimal`, `stt_pct: Decimal`, `exchange_txn_pct: Decimal`, `ipft_pct: Decimal`, `sebi_pct: Decimal`, `stamp_duty_pct: Decimal`, `gst_pct: Decimal`, `dp_charge: Decimal`; `@classmethod from_json(cls, raw: dict[str, str]) -> ChargeRates`; `def to_json(self) -> dict[str, str]`. All percentages are **fractions of turnover** (0.001 = 0.1 %), stored as strings so JSON never sees a float.
  - `@dataclass(frozen=True) class ChargeBreakdown`: `brokerage`, `stt`, `exchange_txn`, `ipft`, `sebi`, `stamp_duty`, `gst`, `dp`, `total` — all `Decimal` at paise precision; `def to_json(self) -> dict[str, str]`.
  - `def charge_breakdown(*, side: str, turnover: Decimal, rates: ChargeRates, dp_applies: bool) -> ChargeBreakdown`
- Produces `paperbull.trading.charge_repository`:
  - `async def rates_for(session, on: date) -> ChargeRates` — the newest row whose `effective_from <= on`; raises `LookupError` when none applies (a fresh database always has the seeded row, so this only fires if someone back-dates a query before the seed).

**The arithmetic, fixed so that the parts always add up to the total:** each component is computed from turnover at full precision then quantized to paise with `ROUND_HALF_UP`; GST is charged on the **quantized** brokerage + exchange + IPFT + SEBI components; `total` is the sum of the quantized components. This makes a stored breakdown auditable — what the UI shows adds to what the ledger deducted. STT applies to both sides; stamp duty to buys only; the DP charge to sells only, and only when `dp_applies` (it is levied once per instrument per day, which the caller decides in Task 9).

- [ ] **Step 1: Write the migration with the verified rates seeded**

`backend/alembic/versions/0013_charge_rates.py`:
```python
"""charge_rates, seeded with rates verified 2026-09-28

Revision ID: 0013
Revises: 0012
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None

# Verified 2026-09-28 against two public broker charge pages. Zerodha quotes a
# combined 0.00307% NSE transaction charge; Upstox splits it into 0.00297%
# transaction + a separate IPFT line. 0.00297 + 0.0001 = 0.00307, so both
# components are stored and the total matches either presentation.
_RATES = {
    "brokerage_pct": "0",
    "brokerage_flat": "0",
    "stt_pct": "0.001",
    "exchange_txn_pct": "0.0000297",
    "ipft_pct": "0.000001",
    "sebi_pct": "0.000001",
    "stamp_duty_pct": "0.00015",
    "gst_pct": "0.18",
    "dp_charge": "15.34",
}


def upgrade() -> None:
    op.create_table(
        "charge_rates",
        sa.Column("id", sa.Integer(), sa.Identity(), primary_key=True),
        sa.Column("effective_from", sa.Date(), nullable=False, unique=True),
        sa.Column("rates", JSONB(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.execute(
        sa.text(
            "INSERT INTO charge_rates (effective_from, rates, created_at) "
            "VALUES (:day, :rates, now())"
        ).bindparams(
            sa.bindparam("day", "2020-01-01"),
            sa.bindparam("rates", _RATES, type_=JSONB()),
        )
    )


def downgrade() -> None:
    op.drop_table("charge_rates")
```
The seeded row is effective from `2020-01-01`, not today, so that a backfilled or back-dated fill still finds rates. If a rate changes, add a new row with the real effective date — never edit this one.

- [ ] **Step 2: Write the failing tests**

`backend/tests/trading/test_charges.py`:
```python
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from paperbull.trading.charge_repository import rates_for
from paperbull.trading.charges import ChargeRates, charge_breakdown
from paperbull.trading.enums import OrderSide

# The seeded, verified rates.
RATES = ChargeRates.from_json(
    {
        "brokerage_pct": "0",
        "brokerage_flat": "0",
        "stt_pct": "0.001",
        "exchange_txn_pct": "0.0000297",
        "ipft_pct": "0.000001",
        "sebi_pct": "0.000001",
        "stamp_duty_pct": "0.00015",
        "gst_pct": "0.18",
        "dp_charge": "15.34",
    }
)


def test_buy_of_100_at_1250_matches_the_golden_breakdown() -> None:
    # Turnover ₹125,000. Worked by hand from the verified rates:
    #   STT      0.1%      → 125.00
    #   exchange 0.00297%  →   3.71   (3.7125)
    #   IPFT     0.0001%   →   0.13   (0.125)
    #   SEBI     0.0001%   →   0.13   (0.125)
    #   stamp    0.015%    →  18.75   (buy side only)
    #   GST      18% of (0 + 3.71 + 0.13 + 0.13 = 3.97) → 0.71
    #   DP                 →   0.00   (sells only)
    charges = charge_breakdown(
        side=OrderSide.BUY, turnover=Decimal("125000.00"), rates=RATES, dp_applies=False
    )
    assert charges.brokerage == Decimal("0.00")
    assert charges.stt == Decimal("125.00")
    assert charges.exchange_txn == Decimal("3.71")
    assert charges.ipft == Decimal("0.13")
    assert charges.sebi == Decimal("0.13")
    assert charges.stamp_duty == Decimal("18.75")
    assert charges.gst == Decimal("0.71")
    assert charges.dp == Decimal("0.00")
    assert charges.total == Decimal("148.43")


def test_sell_of_100_at_1300_matches_the_golden_breakdown() -> None:
    # Turnover ₹130,000. No stamp duty on a sell; DP charge applies.
    #   STT 130.00 | exchange 3.86 | IPFT 0.13 | SEBI 0.13
    #   GST 18% of (0 + 3.86 + 0.13 + 0.13 = 4.12) → 0.74 | DP 15.34
    charges = charge_breakdown(
        side=OrderSide.SELL, turnover=Decimal("130000.00"), rates=RATES, dp_applies=True
    )
    assert charges.stamp_duty == Decimal("0.00")
    assert charges.stt == Decimal("130.00")
    assert charges.exchange_txn == Decimal("3.86")
    assert charges.gst == Decimal("0.74")
    assert charges.dp == Decimal("15.34")
    assert charges.total == Decimal("150.20")


def test_the_parts_always_add_up_to_the_total() -> None:
    for turnover in ("1.00", "999.99", "123456.78", "98765432.10"):
        charges = charge_breakdown(
            side=OrderSide.SELL, turnover=Decimal(turnover), rates=RATES, dp_applies=True
        )
        parts = (
            charges.brokerage + charges.stt + charges.exchange_txn + charges.ipft
            + charges.sebi + charges.stamp_duty + charges.gst + charges.dp
        )
        assert parts == charges.total, turnover


def test_dp_is_not_charged_when_it_does_not_apply() -> None:
    charges = charge_breakdown(
        side=OrderSide.SELL, turnover=Decimal("130000.00"), rates=RATES, dp_applies=False
    )
    assert charges.dp == Decimal("0.00")
    assert charges.total == Decimal("134.86")


def test_a_flat_brokerage_broker_is_one_rate_change() -> None:
    # Proves the rates are data, not code: a ₹20/order broker needs no code change.
    flat = ChargeRates.from_json({**RATES.to_json(), "brokerage_flat": "20"})
    charges = charge_breakdown(
        side=OrderSide.BUY, turnover=Decimal("125000.00"), rates=flat, dp_applies=False
    )
    assert charges.brokerage == Decimal("20.00")
    # GST now includes the brokerage: 18% of (20 + 3.71 + 0.13 + 0.13 = 23.97) = 4.31
    assert charges.gst == Decimal("4.31")


def test_rates_round_trip_through_json() -> None:
    assert ChargeRates.from_json(RATES.to_json()) == RATES


async def test_rates_for_reads_the_seeded_row(db_session) -> None:
    rates = await rates_for(db_session, date(2026, 9, 28))
    assert rates.stt_pct == Decimal("0.001")
    assert rates.dp_charge == Decimal("15.34")


async def test_a_later_row_supersedes_an_earlier_one(db_session) -> None:
    from paperbull.trading.models import ChargeRate

    db_session.add(
        ChargeRate(
            effective_from=date(2026, 10, 1),
            rates={**RATES.to_json(), "stt_pct": "0.002"},
            created_at=datetime(2026, 9, 28, tzinfo=UTC),
        )
    )
    await db_session.flush()
    assert (await rates_for(db_session, date(2026, 9, 30))).stt_pct == Decimal("0.001")
    assert (await rates_for(db_session, date(2026, 10, 2))).stt_pct == Decimal("0.002")


async def test_no_applicable_rates_raises(db_session) -> None:
    with pytest.raises(LookupError):
        await rates_for(db_session, date(2019, 1, 1))
```

- [ ] **Step 3: Run to verify failure**

Run: `cd backend && uv run pytest tests/trading/test_charges.py -v`
Expected: FAIL — `paperbull.trading.charges` missing.

- [ ] **Step 4: Implement the calculator**

`backend/src/paperbull/trading/charges.py`:
```python
from dataclasses import dataclass, fields
from decimal import ROUND_HALF_UP, Decimal

from paperbull.trading.enums import OrderSide

_PAISE = Decimal("0.01")


def _paise(value: Decimal) -> Decimal:
    return value.quantize(_PAISE, rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class ChargeRates:
    """Rates as fractions of turnover (0.001 = 0.1%); money fields in rupees."""

    brokerage_pct: Decimal
    brokerage_flat: Decimal
    stt_pct: Decimal
    exchange_txn_pct: Decimal
    ipft_pct: Decimal
    sebi_pct: Decimal
    stamp_duty_pct: Decimal
    gst_pct: Decimal
    dp_charge: Decimal

    @classmethod
    def from_json(cls, raw: dict[str, str]) -> "ChargeRates":
        return cls(**{f.name: Decimal(str(raw[f.name])) for f in fields(cls)})

    def to_json(self) -> dict[str, str]:
        return {f.name: str(getattr(self, f.name)) for f in fields(self)}


@dataclass(frozen=True)
class ChargeBreakdown:
    brokerage: Decimal
    stt: Decimal
    exchange_txn: Decimal
    ipft: Decimal
    sebi: Decimal
    stamp_duty: Decimal
    gst: Decimal
    dp: Decimal
    total: Decimal

    def to_json(self) -> dict[str, str]:
        return {f.name: str(getattr(self, f.name)) for f in fields(self)}


def charge_breakdown(
    *, side: str, turnover: Decimal, rates: ChargeRates, dp_applies: bool
) -> ChargeBreakdown:
    """NSE delivery charges for one fill.

    Every component is quantized to paise before the total is summed, so a
    stored breakdown always adds up to the amount deducted from the ledger.
    GST is charged on the quantized brokerage, exchange, IPFT and SEBI
    components; the DP charge is already GST-inclusive.
    """
    is_buy = side == OrderSide.BUY
    brokerage = _paise(rates.brokerage_flat + turnover * rates.brokerage_pct)
    stt = _paise(turnover * rates.stt_pct)
    exchange_txn = _paise(turnover * rates.exchange_txn_pct)
    ipft = _paise(turnover * rates.ipft_pct)
    sebi = _paise(turnover * rates.sebi_pct)
    stamp_duty = _paise(turnover * rates.stamp_duty_pct) if is_buy else Decimal("0.00")
    gst = _paise((brokerage + exchange_txn + ipft + sebi) * rates.gst_pct)
    dp = _paise(rates.dp_charge) if (not is_buy and dp_applies) else Decimal("0.00")
    total = brokerage + stt + exchange_txn + ipft + sebi + stamp_duty + gst + dp
    return ChargeBreakdown(
        brokerage=brokerage,
        stt=stt,
        exchange_txn=exchange_txn,
        ipft=ipft,
        sebi=sebi,
        stamp_duty=stamp_duty,
        gst=gst,
        dp=dp,
        total=total,
    )
```

`backend/src/paperbull/trading/charge_repository.py`:
```python
from datetime import date

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.trading.charges import ChargeRates
from paperbull.trading.models import ChargeRate


async def rates_for(session: AsyncSession, on: date) -> ChargeRates:
    row = await session.scalar(
        select(ChargeRate)
        .where(ChargeRate.effective_from <= on)
        .order_by(ChargeRate.effective_from.desc())
        .limit(1)
    )
    if row is None:
        raise LookupError(f"no charge rates effective on {on}")
    return ChargeRates.from_json(row.rates)
```

Add to `backend/src/paperbull/trading/models.py`:
```python
class ChargeRate(Base):
    __tablename__ = "charge_rates"

    id: Mapped[int] = mapped_column(Integer, Identity(), primary_key=True)
    effective_from: Mapped[date] = mapped_column(Date, unique=True)
    rates: Mapped[dict[str, str]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
```
(import `Date` from `sqlalchemy`, `JSONB` from `sqlalchemy.dialects.postgresql`, `date` from `datetime`.)

- [ ] **Step 5: Run the tests**

Run: `cd backend && uv run alembic upgrade head && uv run pytest tests/trading/test_charges.py -v && uv run mypy && uv run ruff check . && uv run ruff format --check .`
Expected: 9 passed; mypy/ruff clean.

- [ ] **Step 6: Commit**

```bash
git add backend/alembic/versions/0013_charge_rates.py backend/src/paperbull/trading backend/tests/trading/test_charges.py
git commit -m "feat(trading): add effective-dated charge rates and an auditable charge calculator"
```

---

### Task 5: Orders, fills and holdings schema

**Files:**
- Create: `backend/alembic/versions/0014_orders_fills_holdings.py`, `backend/tests/trading/test_schema.py`
- Modify: `backend/src/paperbull/trading/models.py`

**Interfaces:**
- Produces `Order`, `Fill`, `Holding` models. The two constraints that make §4.7's "no order filled twice, no holding closed twice" structural rather than hopeful:
  - `fills.order_id` is **UNIQUE** — partial fills are unsupported, so one fill per order, enforced by the database.
  - `holdings (portfolio_id, instrument_id)` is **UNIQUE** — one row per instrument per portfolio, updated in place under `SELECT … FOR UPDATE`.
- `orders.reserved_amount` records exactly what a pending buy took out of the ledger, so releasing it on cancel or fill is exact rather than recomputed from a price that has since moved.
- `orders.exit_plan_id` and `orders.recommendation_id` are nullable `BigInteger` with **no foreign key yet** — M2b creates `exit_plans` and M3 creates `recommendations`, and each adds its FK then. They exist now so the API shape and the fill path do not change later.
- `holdings.realised_pnl` accumulates and the row **survives quantity reaching zero** (qty 0, avg_cost 0), so closed-trade history is not lost. M2b's snapshots and M2c's closed-trades table both read it.

- [ ] **Step 1: Write the migration**

`backend/alembic/versions/0014_orders_fills_holdings.py`:
```python
"""orders, fills and holdings

Revision ID: 0014
Revises: 0013
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "orders",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column(
            "portfolio_id",
            sa.Integer(),
            sa.ForeignKey("portfolios.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "instrument_id",
            sa.Integer(),
            sa.ForeignKey("instruments.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("side", sa.String(4), nullable=False),
        sa.Column("type", sa.String(6), nullable=False),
        sa.Column("qty", sa.Numeric(18, 8), nullable=False),
        sa.Column("limit_price", sa.Numeric(14, 4), nullable=True),
        sa.Column("validity", sa.String(3), nullable=False),
        sa.Column("status", sa.String(10), nullable=False),
        sa.Column("reserved_amount", sa.Numeric(18, 2), nullable=True),
        sa.Column("trigger_reason", sa.String(16), nullable=True),
        # No FKs yet: exit_plans arrives in M2b, recommendations in M3.
        sa.Column("exit_plan_id", sa.BigInteger(), nullable=True),
        sa.Column("recommendation_id", sa.BigInteger(), nullable=True),
        sa.Column("rejection_reason", sa.Text(), nullable=True),
        sa.Column("placed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("side IN ('buy','sell')", name="ck_orders_side"),
        sa.CheckConstraint("type IN ('market','limit')", name="ck_orders_type"),
        sa.CheckConstraint(
            "status IN ('pending','filled','cancelled','rejected','expired')",
            name="ck_orders_status",
        ),
        sa.CheckConstraint("validity IN ('DAY','GTC')", name="ck_orders_validity"),
        sa.CheckConstraint("qty > 0", name="ck_orders_qty_positive"),
        sa.CheckConstraint(
            "(type = 'limit' AND limit_price IS NOT NULL) OR (type = 'market' AND limit_price IS NULL)",
            name="ck_orders_limit_price",
        ),
    )
    op.create_index("ix_orders_portfolio", "orders", ["portfolio_id", "status"])
    op.create_index("ix_orders_open", "orders", ["status", "instrument_id"])

    op.create_table(
        "fills",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column(
            "order_id",
            sa.BigInteger(),
            sa.ForeignKey("orders.id", ondelete="CASCADE"),
            nullable=False,
            unique=True,  # all-or-nothing: one fill per order, enforced here
        ),
        sa.Column("qty", sa.Numeric(18, 8), nullable=False),
        sa.Column("price", sa.Numeric(14, 4), nullable=False),
        sa.Column("charges", JSONB(), nullable=False),
        sa.Column("charges_total", sa.Numeric(18, 2), nullable=False),
        sa.Column("data_quality", sa.String(10), nullable=False),
        sa.Column("filled_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "data_quality IN ('live','delayed','reconciled')", name="ck_fills_data_quality"
        ),
    )

    op.create_table(
        "holdings",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column(
            "portfolio_id",
            sa.Integer(),
            sa.ForeignKey("portfolios.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "instrument_id",
            sa.Integer(),
            sa.ForeignKey("instruments.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("qty", sa.Numeric(18, 8), nullable=False),
        sa.Column("avg_cost", sa.Numeric(14, 4), nullable=False),
        sa.Column("realised_pnl", sa.Numeric(18, 2), nullable=False, server_default=sa.text("0")),
        sa.Column("opened_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("portfolio_id", "instrument_id", name="uq_holdings_portfolio_instrument"),
        sa.CheckConstraint("qty >= 0", name="ck_holdings_qty_non_negative"),
    )


def downgrade() -> None:
    op.drop_table("holdings")
    op.drop_table("fills")
    op.drop_index("ix_orders_open", table_name="orders")
    op.drop_index("ix_orders_portfolio", table_name="orders")
    op.drop_table("orders")
```

- [ ] **Step 2: Write the failing tests**

`backend/tests/trading/test_schema.py` — these assert the *database* enforces the invariants, not that Python remembers to:
```python
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy.exc import IntegrityError

from paperbull.trading.enums import DataQuality, OrderSide, OrderStatus, OrderType, Validity
from paperbull.trading.models import Fill, Holding, Order

from .test_ledger import NOW, make_portfolio

async def make_instrument(db_session, symbol: str = "RELIANCE", isin: str = "INE002A01018"):
    from paperbull.market_data.instruments.models import Instrument

    inst = Instrument(
        isin=isin, symbol=symbol, name=f"{symbol} Ltd", series="EQ",
        symbol_as_of=NOW.date(), created_at=NOW, updated_at=NOW,
        tick_size_paise=5, asset_class="nse_equity",
    )
    db_session.add(inst)
    await db_session.flush()
    return inst


async def place_raw(db_session, portfolio_id: int, instrument_id: int) -> Order:
    order = Order(
        portfolio_id=portfolio_id, instrument_id=instrument_id, side=OrderSide.BUY,
        type=OrderType.MARKET, qty=Decimal("100"), limit_price=None,
        validity=Validity.DAY, status=OrderStatus.PENDING, placed_at=NOW,
    )
    db_session.add(order)
    await db_session.flush()
    return order


async def test_an_order_cannot_be_filled_twice(db_session) -> None:
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    order = await place_raw(db_session, portfolio.id, inst.id)

    def fill() -> Fill:
        return Fill(
            order_id=order.id, qty=Decimal("100"), price=Decimal("1250.0000"),
            charges={}, charges_total=Decimal("148.43"),
            data_quality=DataQuality.LIVE, filled_at=NOW,
        )

    db_session.add(fill())
    await db_session.flush()
    db_session.add(fill())
    with pytest.raises(IntegrityError):
        await db_session.flush()


async def test_one_holding_row_per_instrument_per_portfolio(db_session) -> None:
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)

    def holding() -> Holding:
        return Holding(
            portfolio_id=portfolio.id, instrument_id=inst.id, qty=Decimal("100"),
            avg_cost=Decimal("1250.0000"), realised_pnl=Decimal("0.00"),
            opened_at=NOW, updated_at=NOW,
        )

    db_session.add(holding())
    await db_session.flush()
    db_session.add(holding())
    with pytest.raises(IntegrityError):
        await db_session.flush()


async def test_a_market_order_may_not_carry_a_limit_price(db_session) -> None:
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    db_session.add(
        Order(
            portfolio_id=portfolio.id, instrument_id=inst.id, side=OrderSide.BUY,
            type=OrderType.MARKET, qty=Decimal("1"), limit_price=Decimal("1250.0000"),
            validity=Validity.DAY, status=OrderStatus.PENDING, placed_at=NOW,
        )
    )
    with pytest.raises(IntegrityError):
        await db_session.flush()


async def test_a_holding_cannot_go_negative(db_session) -> None:
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    db_session.add(
        Holding(
            portfolio_id=portfolio.id, instrument_id=inst.id, qty=Decimal("-1"),
            avg_cost=Decimal("0.0000"), realised_pnl=Decimal("0.00"),
            opened_at=NOW, updated_at=NOW,
        )
    )
    with pytest.raises(IntegrityError):
        await db_session.flush()
```

- [ ] **Step 3: Run to verify failure**

Run: `cd backend && uv run pytest tests/trading/test_schema.py -v`
Expected: FAIL — `Order`, `Fill`, `Holding` do not exist.

- [ ] **Step 4: Add the models**

Append to `backend/src/paperbull/trading/models.py`:
```python
class Order(Base):
    __tablename__ = "orders"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    portfolio_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("portfolios.id", ondelete="CASCADE")
    )
    instrument_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("instruments.id", ondelete="RESTRICT")
    )
    side: Mapped[str] = mapped_column(String(4))
    type: Mapped[str] = mapped_column(String(6))
    qty: Mapped[Decimal] = mapped_column(Numeric(18, 8))
    limit_price: Mapped[Decimal | None] = mapped_column(Numeric(14, 4), nullable=True)
    validity: Mapped[str] = mapped_column(String(3))
    status: Mapped[str] = mapped_column(String(10))
    reserved_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 2), nullable=True)
    trigger_reason: Mapped[str | None] = mapped_column(String(16), nullable=True)
    exit_plan_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    recommendation_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    rejection_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    placed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Fill(Base):
    __tablename__ = "fills"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    order_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("orders.id", ondelete="CASCADE"), unique=True
    )
    qty: Mapped[Decimal] = mapped_column(Numeric(18, 8))
    price: Mapped[Decimal] = mapped_column(Numeric(14, 4))
    charges: Mapped[dict[str, str]] = mapped_column(JSONB)
    charges_total: Mapped[Decimal] = mapped_column(Numeric(18, 2))
    data_quality: Mapped[str] = mapped_column(String(10))
    filled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Holding(Base):
    __tablename__ = "holdings"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    portfolio_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("portfolios.id", ondelete="CASCADE")
    )
    instrument_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("instruments.id", ondelete="RESTRICT")
    )
    qty: Mapped[Decimal] = mapped_column(Numeric(18, 8))
    avg_cost: Mapped[Decimal] = mapped_column(Numeric(14, 4))
    realised_pnl: Mapped[Decimal] = mapped_column(Numeric(18, 2), default=Decimal("0.00"))
    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
```

- [ ] **Step 5: Run migration and tests**

Run: `cd backend && uv run alembic upgrade head && uv run pytest tests/trading/test_schema.py -v && uv run mypy && uv run ruff check . && uv run ruff format --check .`
Expected: 4 passed. Also verify the downgrade round-trips: `uv run alembic downgrade -1 && uv run alembic upgrade head`.

- [ ] **Step 6: Commit**

```bash
git add backend/alembic/versions/0014_orders_fills_holdings.py backend/src/paperbull/trading/models.py backend/tests/trading/test_schema.py
git commit -m "feat(trading): add orders, fills and holdings with database-enforced invariants"
```

---

### Task 6: Fill pricing — reference price, slippage and tick alignment

**Files:**
- Create: `backend/src/paperbull/trading/pricing.py`, `backend/tests/trading/test_pricing.py`
- Modify: `backend/src/paperbull/market_data/candles/queries.py`, `backend/tests/market_data/test_candle_queries.py`

**Interfaces:**
- Produces in `market_data/candles/queries.py` (the trading module must not query market-data tables itself):
  - `@dataclass(frozen=True) class AverageDailyTraded: turnover: Decimal; volume: int; days: int`
  - `async def average_daily_traded(session, instrument_id: int, as_of: date, *, days: int = 20) -> AverageDailyTraded | None` — mean turnover (₹) and mean volume (shares) over the most recent `days` stored daily candles at or before `as_of`; `None` when there are no candles at all. `days` is the *requested* window; the returned `days` is how many were actually found, so a newly listed stock is honest rather than silently averaged over fewer.
- Produces `paperbull.trading.pricing`:
  - `SLIPPAGE_BASE = Decimal("0.0005")`, `SLIPPAGE_IMPACT = Decimal("0.10")`, `SLIPPAGE_CAP = Decimal("0.03")`, `LARGE_ORDER_ADV_SHARE = Decimal("0.10")`
  - `def slippage_fraction(order_value: Decimal, adtv: Decimal | None) -> Decimal` — `0.05 % + 10 % × (order_value / ADTV)`, capped at 3 %; with unknown or zero ADTV it returns the base only (§4.2).
  - `def align_to_tick(price: Decimal, tick: Decimal | None, *, direction: str) -> Decimal` — `direction` is `"up"` or `"down"`; with no known tick it quantizes to paise.
  - `def apply_slippage(*, side: str, reference: Decimal, fraction: Decimal, tick: Decimal | None) -> Decimal` — a buy pays `reference × (1 + fraction)` rounded **up** to the tick, a sell receives `reference × (1 − fraction)` rounded **down**. Pessimistic in both directions, matching the spec's conservative stance.
  - `@dataclass(frozen=True) class ReferenceQuote: price: Decimal; data_quality: str; source: str`
  - `async def reference_quote(session, store: TickStore, instrument_id: int, *, as_of: date) -> ReferenceQuote | None` — the live tick store first (`mode="live"` → `DataQuality.LIVE`, `"delayed"` → `DataQuality.DELAYED`), otherwise the latest stored daily close (`DataQuality.DELAYED`, source `"eod_close"`); `None` when the instrument has no price at all, which the caller turns into a rejection.
  - `def is_large_order(qty: Decimal, adv: int | None) -> bool` — qty above 10 % of average daily volume (§4.2's warning).
- Limit orders get **no** slippage: the caller passes `fraction=Decimal(0)`.

- [ ] **Step 1: Write the failing market-data query test**

Append to `backend/tests/market_data/test_candle_queries.py`:
```python
async def test_average_daily_traded_over_the_last_twenty_candles(db_session) -> None:
    inst = await make_instrument(db_session, symbol="RELIANCE", isin="INE002A01018")
    # 25 candles: the newest 20 average to a known number, the oldest 5 must be ignored.
    for offset in range(25):
        await make_candle(
            db_session,
            inst.id,
            date(2026, 9, 28) - timedelta(days=offset),
            close="1250",
            volume=1_000_000 if offset < 20 else 9_999_999,
            turnover="1250000000",
        )
    stats = await average_daily_traded(db_session, inst.id, date(2026, 9, 28))
    assert stats is not None
    assert stats.days == 20
    assert stats.volume == 1_000_000
    assert stats.turnover == Decimal("1250000000.00")


async def test_average_daily_traded_reports_a_short_window_honestly(db_session) -> None:
    inst = await make_instrument(db_session, symbol="NEWCO", isin="INE999Z01011")
    await make_candle(db_session, inst.id, date(2026, 9, 28), close="100", volume=500, turnover="50000")
    stats = await average_daily_traded(db_session, inst.id, date(2026, 9, 28))
    assert stats is not None and stats.days == 1


async def test_average_daily_traded_is_none_without_candles(db_session) -> None:
    inst = await make_instrument(db_session, symbol="EMPTY", isin="INE888Z01011")
    assert await average_daily_traded(db_session, inst.id, date(2026, 9, 28)) is None
```
Adapt `make_instrument` / `make_candle` to the helpers that file already defines; if its `make_candle` has no `turnover` or `volume` keyword, extend it rather than adding a second helper, and say so in your report.

- [ ] **Step 2: Write the failing pricing tests**

`backend/tests/trading/test_pricing.py`:
```python
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from paperbull.market_data.live.store import Quote, TickStore
from paperbull.trading.enums import DataQuality, OrderSide
from paperbull.trading.pricing import (
    align_to_tick,
    apply_slippage,
    is_large_order,
    reference_quote,
    slippage_fraction,
)
from paperbull.platform.clock import FakeClock

NOW = datetime(2026, 9, 28, 5, 0, tzinfo=UTC)
TICK = Decimal("0.05")


def test_slippage_is_base_plus_impact_capped_at_three_percent() -> None:
    # Base only when the order is a rounding error against daily turnover.
    assert slippage_fraction(Decimal("10000"), Decimal("1000000000")) == pytest.approx(
        Decimal("0.000500"), abs=Decimal("0.000001")
    )
    # 1% of ADTV → 0.05% + 10% × 0.01 = 0.15%
    assert slippage_fraction(Decimal("10000000"), Decimal("1000000000")) == Decimal("0.0015")
    # A monstrous order is capped, not unbounded.
    assert slippage_fraction(Decimal("10000000000"), Decimal("1000000000")) == Decimal("0.03")


def test_unknown_or_zero_adtv_falls_back_to_the_base_rate() -> None:
    assert slippage_fraction(Decimal("10000"), None) == Decimal("0.0005")
    assert slippage_fraction(Decimal("10000"), Decimal("0")) == Decimal("0.0005")


def test_alignment_rounds_away_from_the_trader() -> None:
    assert align_to_tick(Decimal("1250.031"), TICK, direction="up") == Decimal("1250.05")
    assert align_to_tick(Decimal("1250.031"), TICK, direction="down") == Decimal("1250.00")
    # Already on a tick: unchanged in both directions.
    assert align_to_tick(Decimal("1250.05"), TICK, direction="up") == Decimal("1250.05")
    assert align_to_tick(Decimal("1250.05"), TICK, direction="down") == Decimal("1250.05")
    # No known tick: paise.
    assert align_to_tick(Decimal("1250.0349"), None, direction="up") == Decimal("1250.04")


def test_a_buy_pays_up_and_a_sell_receives_down() -> None:
    buy = apply_slippage(
        side=OrderSide.BUY, reference=Decimal("1250.00"), fraction=Decimal("0.001"), tick=TICK
    )
    sell = apply_slippage(
        side=OrderSide.SELL, reference=Decimal("1250.00"), fraction=Decimal("0.001"), tick=TICK
    )
    # 1250 × 1.001 = 1251.25, already a multiple of 5 paise, so alignment is a no-op.
    assert buy == Decimal("1251.25")
    assert sell == Decimal("1248.75")  # 1250 × 0.999, also already on a tick
    assert buy > Decimal("1250.00") > sell


def test_a_limit_order_has_no_slippage() -> None:
    assert apply_slippage(
        side=OrderSide.BUY, reference=Decimal("1250.00"), fraction=Decimal(0), tick=TICK
    ) == Decimal("1250.00")


def test_large_order_warning_threshold() -> None:
    assert is_large_order(Decimal("100000"), 1_000_000) is False  # exactly 10% is not "over"
    assert is_large_order(Decimal("100001"), 1_000_000) is True
    assert is_large_order(Decimal("100000"), None) is False  # unknown volume never warns


async def test_reference_quote_prefers_a_live_tick(db_session, redis_client) -> None:
    from .test_schema import make_instrument

    clock = FakeClock(NOW)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await store.publish(
        [
            Quote(
                instrument_id=inst.id, last_price=Decimal("1262.50"), close_price=Decimal("1250.00"),
                volume=None, ts=NOW, source="upstox_ws", mode="live",
            )
        ]
    )
    quote = await reference_quote(db_session, store, inst.id, as_of=date(2026, 9, 28))
    assert quote is not None
    assert quote.price == Decimal("1262.50")
    assert quote.data_quality == DataQuality.LIVE
    assert quote.source == "upstox_ws"


async def test_reference_quote_marks_a_delayed_tick_delayed(db_session, redis_client) -> None:
    from .test_schema import make_instrument

    clock = FakeClock(NOW)
    inst = await make_instrument(db_session, symbol="INFY", isin="INE009A01021")
    store = TickStore(redis_client, clock)
    await store.publish(
        [
            Quote(
                instrument_id=inst.id, last_price=Decimal("1037.70"), close_price=None,
                volume=None, ts=NOW, source="yfinance", mode="delayed",
            )
        ]
    )
    quote = await reference_quote(db_session, store, inst.id, as_of=date(2026, 9, 28))
    assert quote is not None and quote.data_quality == DataQuality.DELAYED


async def test_reference_quote_falls_back_to_the_last_close(db_session, redis_client) -> None:
    from .test_schema import make_instrument

    inst = await make_instrument(db_session, symbol="TCS", isin="INE467B01029")
    # A candle but no tick.
    from paperbull.market_data.candles.models import CandleDaily

    db_session.add(
        CandleDaily(
            instrument_id=inst.id, trade_date=date(2026, 9, 25), open=Decimal("3000"),
            high=Decimal("3050"), low=Decimal("2990"), close=Decimal("3020"),
            prev_close=Decimal("3000"), volume=1000, turnover=Decimal("3020000"), source="nse_bhavcopy",
        )
    )
    await db_session.flush()

    store = TickStore(redis_client, FakeClock(NOW))
    quote = await reference_quote(db_session, store, inst.id, as_of=date(2026, 9, 28))
    assert quote is not None
    assert quote.price == Decimal("3020.0000")
    assert quote.data_quality == DataQuality.DELAYED
    assert quote.source == "eod_close"


async def test_reference_quote_is_none_when_there_is_no_price_at_all(db_session, redis_client) -> None:
    from .test_schema import make_instrument

    inst = await make_instrument(db_session, symbol="GHOST", isin="INE777Z01011")
    store = TickStore(redis_client, FakeClock(NOW))
    assert await reference_quote(db_session, store, inst.id, as_of=date(2026, 9, 28)) is None
```

- [ ] **Step 3: Run to verify failure**

Run: `cd backend && uv run pytest tests/trading/test_pricing.py tests/market_data/test_candle_queries.py -v`
Expected: FAIL — `average_daily_traded` and `paperbull.trading.pricing` missing.

- [ ] **Step 4: Implement the market-data query**

Append to `backend/src/paperbull/market_data/candles/queries.py`:
```python
@dataclass(frozen=True)
class AverageDailyTraded:
    """Mean turnover (rupees) and volume (shares) over the candles actually found."""

    turnover: Decimal
    volume: int
    days: int


async def average_daily_traded(
    session: AsyncSession, instrument_id: int, as_of: date, *, days: int = 20
) -> AverageDailyTraded | None:
    recent = (
        select(CandleDaily.turnover, CandleDaily.volume)
        .where(CandleDaily.instrument_id == instrument_id, CandleDaily.trade_date <= as_of)
        .order_by(CandleDaily.trade_date.desc())
        .limit(days)
        .subquery()
    )
    row = (
        await session.execute(
            select(
                func.avg(recent.c.turnover),
                func.avg(recent.c.volume),
                func.count(),
            )
        )
    ).one()
    turnover, volume, found = row
    if not found:
        return None
    return AverageDailyTraded(
        turnover=Decimal(turnover or 0).quantize(Decimal("0.01")),
        volume=int(volume or 0),
        days=int(found),
    )
```

- [ ] **Step 5: Implement pricing**

`backend/src/paperbull/trading/pricing.py`:
```python
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.live.store import TickStore
from paperbull.trading.enums import DataQuality, OrderSide

SLIPPAGE_BASE = Decimal("0.0005")       # 0.05%
SLIPPAGE_IMPACT = Decimal("0.10")       # 10% of the order's share of daily turnover
SLIPPAGE_CAP = Decimal("0.03")          # 3%
LARGE_ORDER_ADV_SHARE = Decimal("0.10")  # warn above 10% of average daily volume
_PAISE = Decimal("0.01")
_PRICE = Decimal("0.0001")


def slippage_fraction(order_value: Decimal, adtv: Decimal | None) -> Decimal:
    """Spec §4.2: 0.05% + 10% × (order value / 20-day average traded value), capped at 3%."""
    if adtv is None or adtv <= 0:
        return SLIPPAGE_BASE
    impact = SLIPPAGE_IMPACT * (order_value / adtv)
    return min(SLIPPAGE_BASE + impact, SLIPPAGE_CAP)


def align_to_tick(price: Decimal, tick: Decimal | None, *, direction: str) -> Decimal:
    rounding = ROUND_CEILING if direction == "up" else ROUND_FLOOR
    if tick is None or tick <= 0:
        return price.quantize(_PAISE, rounding=rounding)
    steps = (price / tick).quantize(Decimal("1"), rounding=rounding)
    return (steps * tick).quantize(_PAISE)


def apply_slippage(
    *, side: str, reference: Decimal, fraction: Decimal, tick: Decimal | None
) -> Decimal:
    """Slippage always works against the trader, and tick alignment does too."""
    if side == OrderSide.BUY:
        return align_to_tick(reference * (Decimal(1) + fraction), tick, direction="up")
    return align_to_tick(reference * (Decimal(1) - fraction), tick, direction="down")


def is_large_order(qty: Decimal, adv: int | None) -> bool:
    if not adv:
        return False
    return qty > LARGE_ORDER_ADV_SHARE * Decimal(adv)


@dataclass(frozen=True)
class ReferenceQuote:
    price: Decimal
    data_quality: str
    source: str


async def reference_quote(
    session: AsyncSession, store: TickStore, instrument_id: int, *, as_of: date
) -> ReferenceQuote | None:
    """The price a fill should be based on: a live tick if we have one, else the last close."""
    quote = await store.get(instrument_id)
    if quote is not None:
        quality = DataQuality.LIVE if quote.mode == "live" else DataQuality.DELAYED
        return ReferenceQuote(
            price=quote.last_price.quantize(_PRICE, rounding=ROUND_HALF_UP),
            data_quality=quality,
            source=quote.source,
        )
    close = await session.scalar(
        select(CandleDaily.close)
        .where(CandleDaily.instrument_id == instrument_id, CandleDaily.trade_date <= as_of)
        .order_by(CandleDaily.trade_date.desc())
        .limit(1)
    )
    if close is None:
        return None
    return ReferenceQuote(
        price=Decimal(close).quantize(_PRICE),
        data_quality=DataQuality.DELAYED,
        source="eod_close",
    )
```
`reference_quote` reads `CandleDaily` directly, which is the one place `trading` touches a `market_data` model. That is deliberate and narrow: it is a single-column read of a public, stable table, and routing it through another query helper would add indirection for no gain. Note it in the module docstring so the next reader knows it is considered rather than accidental.

- [ ] **Step 6: Run the tests**

Run: `cd backend && uv run pytest tests/trading/test_pricing.py tests/market_data/test_candle_queries.py -v && uv run mypy && uv run ruff check . && uv run ruff format --check .`
Expected: 13 passed; mypy/ruff clean.

- [ ] **Step 7: Commit**

```bash
git add backend/src/paperbull/trading/pricing.py backend/src/paperbull/market_data/candles/queries.py backend/tests/trading/test_pricing.py backend/tests/market_data/test_candle_queries.py
git commit -m "feat(trading): price fills from live ticks with volume-aware slippage and tick alignment"
```

---

### Task 7: Order validation

**Files:**
- Create: `backend/src/paperbull/trading/validation.py`, `backend/tests/trading/test_validation.py`

**Interfaces:**
- Produces `paperbull.trading.validation`:
  - `CASH_BUFFER = Decimal("0.005")` — the slippage buffer §4.1 requires on top of the estimated price when checking cash.
  - `@dataclass(frozen=True) class OrderRequest`: `instrument_id: int`, `side: str`, `type: str`, `qty: Decimal`, `limit_price: Decimal | None`, `validity: str`
  - `@dataclass(frozen=True) class OrderContext`: `instrument: Instrument`, `market_open: bool`, `holding_qty: Decimal`, `available_cash: Decimal`, `estimated_price: Decimal`, `estimated_charges: Decimal`, `adv_20d: int | None`
  - `def cash_required(qty: Decimal, price: Decimal, charges: Decimal) -> Decimal` — `qty × price × (1 + CASH_BUFFER) + charges`, quantized to paise.
  - `def validate(request: OrderRequest, ctx: OrderContext) -> list[str]` — raises `OrderRejected` on the first hard failure with a message a user can act on; otherwise returns warnings (possibly empty). Warnings never block.
- **Asset-class dispatch is the crypto seam here:** quantity rules live in `_QUANTITY_RULES: dict[str, Callable[[Decimal], str | None]]` keyed by `instrument.asset_class`, and an asset class with no entry is rejected outright rather than silently validated as equity. `nse_equity` requires a whole number ≥ 1; a future crypto entry allows fractions above a minimum.

**Rules, all from §4.1 and §4.2:**

| Check | Behaviour |
|---|---|
| Unknown asset class | Reject — "PaperBull cannot trade `<asset_class>` yet" |
| Quantity (nse_equity) | Reject unless a whole number ≥ 1 |
| Suspended instrument | Reject |
| Sell quantity | Reject when above the current holding (no shorting) |
| Buy cash | Reject when `available_cash` < `cash_required(...)`, naming the shortfall |
| Limit price | Reject when ≤ 0, or not a multiple of the instrument's tick size when one is known |
| Market order with a limit price, or limit order without one | Reject (the schema also forbids it; this gives a readable message first) |
| Validity | Reject anything but `DAY` / `GTC` |
| T2T / SME / surveillance flag | **Warn** |
| Order above 10 % of 20-day average volume | **Warn** |
| Market closed | **Warn** — order is accepted and stays pending |

Circuit-band validation is **not** implemented: we ingest no circuit data (see the plan's Verified facts). Task 12 records it as a deferred item.

- [ ] **Step 1: Write the failing tests**

`backend/tests/trading/test_validation.py`:
```python
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from paperbull.market_data.instruments.models import Instrument
from paperbull.trading.enums import OrderSide, OrderType, Validity
from paperbull.trading.errors import OrderRejected
from paperbull.trading.validation import OrderContext, OrderRequest, cash_required, validate

NOW = datetime(2026, 9, 28, 5, 0, tzinfo=UTC)


def instrument(**overrides: object) -> Instrument:
    defaults: dict[str, object] = dict(
        id=1, isin="INE002A01018", symbol="RELIANCE", name="Reliance Industries Ltd",
        series="EQ", symbol_as_of=NOW.date(), created_at=NOW, updated_at=NOW,
        tick_size_paise=5, asset_class="nse_equity", is_suspended=False, surveillance=None,
    )
    return Instrument(**{**defaults, **overrides})


def context(**overrides: object) -> OrderContext:
    defaults: dict[str, object] = dict(
        instrument=instrument(), market_open=True, holding_qty=Decimal("0"),
        available_cash=Decimal("1000000.00"), estimated_price=Decimal("1250.00"),
        estimated_charges=Decimal("148.43"), adv_20d=1_000_000,
    )
    return OrderContext(**{**defaults, **overrides})


def buy(**overrides: object) -> OrderRequest:
    defaults: dict[str, object] = dict(
        instrument_id=1, side=OrderSide.BUY, type=OrderType.MARKET,
        qty=Decimal("100"), limit_price=None, validity=Validity.DAY,
    )
    return OrderRequest(**{**defaults, **overrides})


def test_a_clean_market_buy_has_no_warnings() -> None:
    assert validate(buy(), context()) == []


def test_cash_required_includes_the_buffer_and_charges() -> None:
    # 100 × 1250 × 1.005 + 148.43
    assert cash_required(Decimal("100"), Decimal("1250.00"), Decimal("148.43")) == Decimal("125773.43")


def test_a_buy_beyond_available_cash_is_rejected() -> None:
    with pytest.raises(OrderRejected, match="cash"):
        validate(buy(qty=Decimal("1000")), context(available_cash=Decimal("100000.00")))


def test_fractional_quantity_is_rejected_for_equities() -> None:
    with pytest.raises(OrderRejected, match="whole"):
        validate(buy(qty=Decimal("0.5")), context())


def test_zero_or_negative_quantity_is_rejected() -> None:
    for qty in (Decimal("0"), Decimal("-5")):
        with pytest.raises(OrderRejected):
            validate(buy(qty=qty), context())


def test_an_unknown_asset_class_is_rejected_rather_than_assumed_equity() -> None:
    with pytest.raises(OrderRejected, match="cannot trade"):
        validate(buy(), context(instrument=instrument(asset_class="crypto")))


def test_a_suspended_instrument_is_rejected() -> None:
    with pytest.raises(OrderRejected, match="suspended"):
        validate(buy(), context(instrument=instrument(is_suspended=True)))


def test_selling_more_than_held_is_rejected() -> None:
    sell = buy(side=OrderSide.SELL, qty=Decimal("10"))
    with pytest.raises(OrderRejected, match="hold"):
        validate(sell, context(holding_qty=Decimal("5")))


def test_selling_exactly_the_holding_is_allowed() -> None:
    sell = buy(side=OrderSide.SELL, qty=Decimal("5"))
    assert validate(sell, context(holding_qty=Decimal("5"))) == []


def test_a_limit_price_off_tick_is_rejected() -> None:
    order = buy(type=OrderType.LIMIT, limit_price=Decimal("1250.03"))
    with pytest.raises(OrderRejected, match="tick"):
        validate(order, context())


def test_a_limit_price_on_tick_is_accepted() -> None:
    order = buy(type=OrderType.LIMIT, limit_price=Decimal("1250.05"))
    assert validate(order, context()) == []


def test_an_unknown_tick_size_skips_the_alignment_check() -> None:
    order = buy(type=OrderType.LIMIT, limit_price=Decimal("1250.03"))
    assert validate(order, context(instrument=instrument(tick_size_paise=None))) == []


def test_mismatched_type_and_limit_price_are_rejected() -> None:
    with pytest.raises(OrderRejected, match="limit price"):
        validate(buy(type=OrderType.MARKET, limit_price=Decimal("1250.00")), context())
    with pytest.raises(OrderRejected, match="limit price"):
        validate(buy(type=OrderType.LIMIT, limit_price=None), context())


def test_an_unknown_validity_is_rejected() -> None:
    with pytest.raises(OrderRejected, match="validity"):
        validate(buy(validity="IOC"), context())


def test_surveillance_and_t2t_warn_but_do_not_block() -> None:
    warnings = validate(buy(), context(instrument=instrument(series="BE", surveillance="ASM Stage I")))
    assert any("trade-to-trade" in w.lower() for w in warnings)
    assert any("ASM Stage I" in w for w in warnings)


def test_a_large_order_warns() -> None:
    warnings = validate(buy(qty=Decimal("200000")), context(available_cash=Decimal("999999999.00")))
    assert any("average daily volume" in w for w in warnings)


def test_a_closed_market_warns_that_the_order_stays_pending() -> None:
    warnings = validate(buy(), context(market_open=False))
    assert any("pending" in w.lower() for w in warnings)
```

- [ ] **Step 2: Run to verify failure**

Run: `cd backend && uv run pytest tests/trading/test_validation.py -v`
Expected: FAIL — `paperbull.trading.validation` missing.

- [ ] **Step 3: Implement validation**

`backend/src/paperbull/trading/validation.py`:
```python
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal

from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.sessions import AssetClass
from paperbull.trading.enums import OrderSide, OrderType, Validity
from paperbull.trading.errors import OrderRejected
from paperbull.trading.pricing import LARGE_ORDER_ADV_SHARE, is_large_order

CASH_BUFFER = Decimal("0.005")  # §4.1 slippage buffer on the cash check
_PAISE = Decimal("0.01")


@dataclass(frozen=True)
class OrderRequest:
    instrument_id: int
    side: str
    type: str
    qty: Decimal
    limit_price: Decimal | None
    validity: str


@dataclass(frozen=True)
class OrderContext:
    instrument: Instrument
    market_open: bool
    holding_qty: Decimal
    available_cash: Decimal
    estimated_price: Decimal
    estimated_charges: Decimal
    adv_20d: int | None


def _equity_quantity_problem(qty: Decimal) -> str | None:
    if qty <= 0:
        return "Quantity must be at least 1 share."
    if qty != qty.to_integral_value():
        return "NSE equities trade in whole shares — use a whole number."
    return None


# Quantity rules per asset class. A class absent from this map is rejected rather
# than validated as equity, which is what keeps a future crypto instrument from
# inheriting share semantics by accident.
_QUANTITY_RULES: dict[str, Callable[[Decimal], str | None]] = {
    AssetClass.NSE_EQUITY: _equity_quantity_problem,
}


def cash_required(qty: Decimal, price: Decimal, charges: Decimal) -> Decimal:
    return (qty * price * (Decimal(1) + CASH_BUFFER) + charges).quantize(_PAISE)


def validate(request: OrderRequest, ctx: OrderContext) -> list[str]:
    """Raise OrderRejected on anything that must not be placed; return warnings."""
    instrument = ctx.instrument

    rule = _QUANTITY_RULES.get(instrument.asset_class)
    if rule is None:
        raise OrderRejected(f"PaperBull cannot trade {instrument.asset_class} yet.")
    problem = rule(request.qty)
    if problem is not None:
        raise OrderRejected(problem)

    if request.validity not in (Validity.DAY, Validity.GTC):
        raise OrderRejected(f"Unsupported validity {request.validity!r} — use DAY or GTC.")

    if request.type == OrderType.MARKET and request.limit_price is not None:
        raise OrderRejected("A market order cannot carry a limit price.")
    if request.type == OrderType.LIMIT and request.limit_price is None:
        raise OrderRejected("A limit order needs a limit price.")

    if instrument.is_suspended:
        raise OrderRejected(f"{instrument.symbol} is suspended from trading.")

    if request.type == OrderType.LIMIT:
        limit = request.limit_price
        assert limit is not None  # guarded above
        if limit <= 0:
            raise OrderRejected("Limit price must be greater than zero.")
        tick = instrument.tick_size_rupees
        if tick is not None and tick > 0 and (limit % tick) != 0:
            raise OrderRejected(
                f"Limit price must be a multiple of the ₹{tick} tick size for {instrument.symbol}."
            )

    if request.side == OrderSide.SELL and request.qty > ctx.holding_qty:
        raise OrderRejected(
            f"You hold {ctx.holding_qty:g} {instrument.symbol}; short selling is not supported."
        )

    if request.side == OrderSide.BUY:
        needed = cash_required(request.qty, ctx.estimated_price, ctx.estimated_charges)
        if ctx.available_cash < needed:
            short = (needed - ctx.available_cash).quantize(_PAISE)
            raise OrderRejected(
                f"Not enough cash: ₹{needed} needed, ₹{ctx.available_cash} available "
                f"(short by ₹{short})."
            )

    warnings: list[str] = []
    if instrument.is_t2t:
        warnings.append(
            f"{instrument.symbol} is in the trade-to-trade segment: intraday exits are not allowed."
        )
    if instrument.is_sme:
        warnings.append(f"{instrument.symbol} is an SME listing and can be thinly traded.")
    if instrument.surveillance:
        warnings.append(
            f"{instrument.symbol} is under {instrument.surveillance} surveillance."
        )
    if is_large_order(request.qty, ctx.adv_20d):
        share = LARGE_ORDER_ADV_SHARE * 100
        warnings.append(
            f"This order is more than {share:g}% of the 20-day average daily volume; "
            "a real fill would move the price."
        )
    if not ctx.market_open:
        warnings.append(
            "The market is closed — this order stays pending until the next session opens."
        )
    return warnings
```

- [ ] **Step 4: Run the tests**

Run: `cd backend && uv run pytest tests/trading/test_validation.py -v && uv run mypy && uv run ruff check . && uv run ruff format --check .`
Expected: 17 passed; mypy/ruff clean.

- [ ] **Step 5: Commit**

```bash
git add backend/src/paperbull/trading/validation.py backend/tests/trading/test_validation.py
git commit -m "feat(trading): validate orders with per-asset-class quantity rules"
```

---

### Task 8: Executing a fill — ledger, holding and realised P&L

Comes before placement because placement calls it, and a task must be testable on its own.

**Files:**
- Create: `backend/src/paperbull/trading/fills.py`, `backend/src/paperbull/trading/holdings.py`, `backend/tests/trading/test_fills.py`

**Interfaces:**
- Produces `paperbull.trading.holdings`:
  - `async def holding_for(session, *, portfolio_id: int, instrument_id: int, for_update: bool = False) -> Holding | None` — `for_update` issues `SELECT … FOR UPDATE`, which this task and M2b's triggers rely on to serialise concurrent sells.
  - `async def holding_qty(session, *, portfolio_id: int, instrument_id: int) -> Decimal` — `Decimal("0")` when there is no row.
  - `async def list_holdings(session, portfolio_id: int) -> list[Holding]` — quantity above zero only, newest first.
- Produces `paperbull.trading.fills`:
  - `async def dp_charge_applies(session, *, portfolio_id: int, instrument_id: int, on: date) -> bool` — `True` when no sell has already filled for this instrument in this portfolio on `on`. The DP charge is levied once per scrip per settlement day, not per order.
  - `async def execute_fill(session, clock, *, order: Order, price: Decimal, data_quality: str, rates: ChargeRates) -> Fill` — the single place a fill is created. It locks the holding row, computes charges, writes the ledger entries, updates the holding and marks the order filled.

**Accounting rules, stated so a reviewer judges the definition rather than guessing it:**

- **Average cost excludes charges.** `avg_cost` is the weighted mean of fill prices; charges are visible separately in the ledger and in each fill's stored breakdown. This matches §4.5's separate "realised P&L, unrealised P&L, cumulative charges".
- **`realised_pnl` is net of the sell's own charges:** `(price − avg_cost) × qty − sell charges`. Buy-side charges are not retro-attributed to a later sell; they appear in the ledger on the day they were paid. Documented in the module docstring.
- **A buy releases its reservation before spending.** For a pending order that reserved cash, the reservation is released and the actual spend recorded, so the two never double-count. A fill-on-placement never reserved anything, so there is nothing to release.
- **Ledger entries per fill:** a buy writes `buy` (−turnover) and `charges` (−total); a sell writes `sell` (+turnover) and `charges` (−total). Sell proceeds are available immediately (§4.5 — T+1 is not simulated).
- **Selling the whole holding keeps the row** with `qty = 0`, `avg_cost = 0` and the accumulated `realised_pnl`, so closed-trade history survives.
- `execute_fill` refuses an order that is not `pending`, which together with the unique constraint on `fills.order_id` is what makes "no order filled twice" true rather than hoped for.

- [ ] **Step 1: Write the failing tests**

`backend/tests/trading/test_fills.py`:
```python
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from paperbull.platform.clock import FakeClock
from paperbull.trading import holdings as holdings_module
from paperbull.trading import ledger
from paperbull.trading.charges import ChargeRates
from paperbull.trading.enums import DataQuality, LedgerType, OrderSide, OrderStatus, OrderType, Validity
from paperbull.trading.errors import OrderNotFillable
from paperbull.trading.fills import dp_charge_applies, execute_fill
from paperbull.trading.models import Order
from paperbull.trading.portfolios import STARTING_CAPITAL

from .test_charges import RATES
from .test_ledger import make_portfolio
from .test_schema import make_instrument

NOW = datetime(2026, 9, 28, 5, 0, tzinfo=UTC)
TODAY = date(2026, 9, 28)


async def pending_order(
    db_session, portfolio_id: int, instrument_id: int, *, side: str, qty: str, price: str
) -> Order:
    order = Order(
        portfolio_id=portfolio_id, instrument_id=instrument_id, side=side,
        type=OrderType.MARKET, qty=Decimal(qty), limit_price=None,
        validity=Validity.DAY, status=OrderStatus.PENDING, placed_at=NOW,
    )
    db_session.add(order)
    await db_session.flush()
    return order


async def test_a_buy_fill_writes_the_ledger_and_opens_a_holding(db_session) -> None:
    clock = FakeClock(NOW)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    order = await pending_order(
        db_session, portfolio.id, inst.id, side=OrderSide.BUY, qty="100", price="1250"
    )

    fill = await execute_fill(
        db_session, clock, order=order, price=Decimal("1250.0000"),
        data_quality=DataQuality.LIVE, rates=RATES,
    )

    assert order.status == OrderStatus.FILLED
    assert fill.qty == Decimal("100")
    assert fill.charges_total == Decimal("148.43")  # the golden buy breakdown
    assert fill.data_quality == DataQuality.LIVE

    holding = await holdings_module.holding_for(
        db_session, portfolio_id=portfolio.id, instrument_id=inst.id
    )
    assert holding is not None
    assert holding.qty == Decimal("100")
    assert holding.avg_cost == Decimal("1250.0000")  # charges are not in the cost basis
    assert await ledger.balance(db_session, portfolio.id) == (
        STARTING_CAPITAL - Decimal("125000.00") - Decimal("148.43")
    )


async def test_a_second_buy_averages_the_cost(db_session) -> None:
    clock = FakeClock(NOW)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    for price in ("1200.0000", "1300.0000"):
        order = await pending_order(
            db_session, portfolio.id, inst.id, side=OrderSide.BUY, qty="100", price=price
        )
        await execute_fill(
            db_session, clock, order=order, price=Decimal(price),
            data_quality=DataQuality.LIVE, rates=RATES,
        )

    holding = await holdings_module.holding_for(
        db_session, portfolio_id=portfolio.id, instrument_id=inst.id
    )
    assert holding is not None
    assert holding.qty == Decimal("200")
    assert holding.avg_cost == Decimal("1250.0000")


async def test_a_sell_realises_pnl_net_of_its_charges(db_session) -> None:
    clock = FakeClock(NOW)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    buy = await pending_order(
        db_session, portfolio.id, inst.id, side=OrderSide.BUY, qty="100", price="1250"
    )
    await execute_fill(
        db_session, clock, order=buy, price=Decimal("1250.0000"),
        data_quality=DataQuality.LIVE, rates=RATES,
    )
    sell = await pending_order(
        db_session, portfolio.id, inst.id, side=OrderSide.SELL, qty="100", price="1300"
    )
    fill = await execute_fill(
        db_session, clock, order=sell, price=Decimal("1300.0000"),
        data_quality=DataQuality.LIVE, rates=RATES,
    )

    assert fill.charges_total == Decimal("150.20")  # the golden sell breakdown
    holding = await holdings_module.holding_for(
        db_session, portfolio_id=portfolio.id, instrument_id=inst.id
    )
    assert holding is not None
    # Gross gain ₹5,000 on 100 shares, less the sell's ₹150.20 of charges.
    assert holding.realised_pnl == Decimal("4849.80")
    # The row survives at zero so the closed trade is still visible.
    assert holding.qty == Decimal("0")
    assert holding.avg_cost == Decimal("0.0000")


async def test_a_pending_buys_reservation_is_released_not_double_counted(db_session) -> None:
    clock = FakeClock(NOW)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    order = await pending_order(
        db_session, portfolio.id, inst.id, side=OrderSide.BUY, qty="100", price="1250"
    )
    order.reserved_amount = Decimal("125773.43")
    await ledger.reserve(
        db_session, portfolio_id=portfolio.id, amount=order.reserved_amount,
        clock=clock, ref_type="order", ref_id=order.id,
    )

    await execute_fill(
        db_session, clock, order=order, price=Decimal("1250.0000"),
        data_quality=DataQuality.LIVE, rates=RATES,
    )

    # Only the real spend remains; the reservation was released.
    assert await ledger.balance(db_session, portfolio.id) == (
        STARTING_CAPITAL - Decimal("125000.00") - Decimal("148.43")
    )
    assert order.reserved_amount is None


async def test_the_dp_charge_is_once_per_scrip_per_day(db_session) -> None:
    clock = FakeClock(NOW)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    buy = await pending_order(
        db_session, portfolio.id, inst.id, side=OrderSide.BUY, qty="200", price="1250"
    )
    await execute_fill(
        db_session, clock, order=buy, price=Decimal("1250.0000"),
        data_quality=DataQuality.LIVE, rates=RATES,
    )
    assert await dp_charge_applies(
        db_session, portfolio_id=portfolio.id, instrument_id=inst.id, on=TODAY
    ) is True

    first = await pending_order(
        db_session, portfolio.id, inst.id, side=OrderSide.SELL, qty="100", price="1300"
    )
    first_fill = await execute_fill(
        db_session, clock, order=first, price=Decimal("1300.0000"),
        data_quality=DataQuality.LIVE, rates=RATES,
    )
    second = await pending_order(
        db_session, portfolio.id, inst.id, side=OrderSide.SELL, qty="100", price="1310"
    )
    second_fill = await execute_fill(
        db_session, clock, order=second, price=Decimal("1310.0000"),
        data_quality=DataQuality.LIVE, rates=RATES,
    )

    assert Decimal(first_fill.charges["dp"]) == Decimal("15.34")
    assert Decimal(second_fill.charges["dp"]) == Decimal("0.00")


async def test_an_order_that_is_not_pending_cannot_fill(db_session) -> None:
    clock = FakeClock(NOW)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    order = await pending_order(
        db_session, portfolio.id, inst.id, side=OrderSide.BUY, qty="1", price="1250"
    )
    await execute_fill(
        db_session, clock, order=order, price=Decimal("1250.0000"),
        data_quality=DataQuality.LIVE, rates=RATES,
    )
    with pytest.raises(OrderNotFillable):
        await execute_fill(
            db_session, clock, order=order, price=Decimal("1250.0000"),
            data_quality=DataQuality.LIVE, rates=RATES,
        )


async def test_charges_are_stored_as_a_readable_breakdown(db_session) -> None:
    clock = FakeClock(NOW)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    order = await pending_order(
        db_session, portfolio.id, inst.id, side=OrderSide.BUY, qty="100", price="1250"
    )
    fill = await execute_fill(
        db_session, clock, order=order, price=Decimal("1250.0000"),
        data_quality=DataQuality.LIVE, rates=RATES,
    )
    assert set(fill.charges) == {
        "brokerage", "stt", "exchange_txn", "ipft", "sebi", "stamp_duty", "gst", "dp", "total",
    }
    assert Decimal(fill.charges["total"]) == fill.charges_total
```

- [ ] **Step 2: Run to verify failure**

Run: `cd backend && uv run pytest tests/trading/test_fills.py -v`
Expected: FAIL — `paperbull.trading.fills` missing.

- [ ] **Step 3: Implement the holdings queries**

`backend/src/paperbull/trading/holdings.py`:
```python
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.trading.models import Holding


async def holding_for(
    session: AsyncSession, *, portfolio_id: int, instrument_id: int, for_update: bool = False
) -> Holding | None:
    statement = select(Holding).where(
        Holding.portfolio_id == portfolio_id, Holding.instrument_id == instrument_id
    )
    if for_update:
        statement = statement.with_for_update()
    return await session.scalar(statement)


async def holding_qty(session: AsyncSession, *, portfolio_id: int, instrument_id: int) -> Decimal:
    holding = await holding_for(session, portfolio_id=portfolio_id, instrument_id=instrument_id)
    return holding.qty if holding is not None else Decimal("0")


async def list_holdings(session: AsyncSession, portfolio_id: int) -> list[Holding]:
    rows = await session.scalars(
        select(Holding)
        .where(Holding.portfolio_id == portfolio_id, Holding.qty > 0)
        .order_by(Holding.opened_at.desc())
    )
    return list(rows)
```

- [ ] **Step 4: Implement fill execution**

`backend/src/paperbull/trading/fills.py`:
```python
"""Creating a fill: the one place cash, holdings and P&L move together.

Accounting choices, stated rather than implied:

* `avg_cost` is the weighted mean of fill *prices*. Charges are not folded into
  the cost basis; they live in the ledger and in each fill's stored breakdown,
  matching the spec's separate realised P&L / unrealised P&L / cumulative
  charges.
* `realised_pnl` accumulates `(price - avg_cost) * qty` for each sell, minus
  that sell's own charges. Buy-side charges are not retro-attributed to a later
  sell; they were already deducted from cash on the day they were paid.
* A holding row survives quantity reaching zero (qty 0, avg_cost 0) so closed
  trades remain visible.
"""

from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.platform.clock import IST, Clock
from paperbull.trading import holdings as holdings_module
from paperbull.trading import ledger
from paperbull.trading.charges import ChargeRates, charge_breakdown
from paperbull.trading.enums import LedgerType, OrderSide, OrderStatus
from paperbull.trading.errors import OrderNotFillable
from paperbull.trading.models import Fill, Holding, Order

_PAISE = Decimal("0.01")
_PRICE = Decimal("0.0001")


async def dp_charge_applies(
    session: AsyncSession, *, portfolio_id: int, instrument_id: int, on: date
) -> bool:
    """The depository charge is once per scrip per day on which a sell fills."""
    already = await session.scalar(
        select(
            exists().where(
                Fill.order_id == Order.id,
                Order.portfolio_id == portfolio_id,
                Order.instrument_id == instrument_id,
                Order.side == OrderSide.SELL,
                Fill.filled_at >= _start_of_day_utc(on),
                Fill.filled_at < _start_of_day_utc(on) + _ONE_DAY,
            )
        )
    )
    return not bool(already)


async def execute_fill(
    session: AsyncSession,
    clock: Clock,
    *,
    order: Order,
    price: Decimal,
    data_quality: str,
    rates: ChargeRates,
) -> Fill:
    if order.status != OrderStatus.PENDING:
        raise OrderNotFillable(f"Order {order.id} is {order.status} and cannot fill.")

    now = clock.now()
    today = now.astimezone(IST).date()
    price = price.quantize(_PRICE, rounding=ROUND_HALF_UP)
    turnover = (order.qty * price).quantize(_PAISE)

    dp_applies = order.side == OrderSide.SELL and await dp_charge_applies(
        session, portfolio_id=order.portfolio_id, instrument_id=order.instrument_id, on=today
    )
    charges = charge_breakdown(
        side=order.side, turnover=turnover, rates=rates, dp_applies=dp_applies
    )

    holding = await holdings_module.holding_for(
        session,
        portfolio_id=order.portfolio_id,
        instrument_id=order.instrument_id,
        for_update=True,
    )

    if order.side == OrderSide.BUY:
        if order.reserved_amount:
            await ledger.release(
                session,
                portfolio_id=order.portfolio_id,
                amount=order.reserved_amount,
                clock=clock,
                ref_type="order",
                ref_id=order.id,
            )
            order.reserved_amount = None
        await ledger.append(
            session,
            portfolio_id=order.portfolio_id,
            amount=-turnover,
            kind=LedgerType.BUY,
            clock=clock,
            ref_type="order",
            ref_id=order.id,
        )
        if holding is None:
            holding = Holding(
                portfolio_id=order.portfolio_id,
                instrument_id=order.instrument_id,
                qty=order.qty,
                avg_cost=price,
                realised_pnl=Decimal("0.00"),
                opened_at=now,
                updated_at=now,
            )
            session.add(holding)
        else:
            new_qty = holding.qty + order.qty
            cost = holding.qty * holding.avg_cost + turnover
            holding.avg_cost = (cost / new_qty).quantize(_PRICE, rounding=ROUND_HALF_UP)
            holding.qty = new_qty
            holding.updated_at = now
    else:
        if holding is None:
            raise OrderNotFillable(
                f"Nothing held of instrument {order.instrument_id} to sell."
            )
        await ledger.append(
            session,
            portfolio_id=order.portfolio_id,
            amount=turnover,
            kind=LedgerType.SELL,
            clock=clock,
            ref_type="order",
            ref_id=order.id,
        )
        gross = ((price - holding.avg_cost) * order.qty).quantize(_PAISE)
        holding.realised_pnl = (holding.realised_pnl + gross - charges.total).quantize(_PAISE)
        holding.qty = holding.qty - order.qty
        if holding.qty == 0:
            holding.avg_cost = Decimal("0.0000")
        holding.updated_at = now

    await ledger.append(
        session,
        portfolio_id=order.portfolio_id,
        amount=-charges.total,
        kind=LedgerType.CHARGES,
        clock=clock,
        ref_type="order",
        ref_id=order.id,
    )

    fill = Fill(
        order_id=order.id,
        qty=order.qty,
        price=price,
        charges=charges.to_json(),
        charges_total=charges.total,
        data_quality=data_quality,
        filled_at=now,
    )
    session.add(fill)
    order.status = OrderStatus.FILLED
    await session.flush()
    return fill
```
The DP-window query needs the IST day translated into UTC bounds. Put these
directly under the imports, with `from datetime import UTC, date, datetime, time, timedelta`
at the top of the module:
```python
_ONE_DAY = timedelta(days=1)


def _start_of_day_utc(day: date) -> datetime:
    """Midnight IST on `day`, as a UTC instant — the boundary a trading day uses."""
    return datetime.combine(day, time.min, tzinfo=IST).astimezone(UTC)
```

- [ ] **Step 5: Run the tests**

Run: `cd backend && uv run pytest tests/trading/test_fills.py -v && uv run mypy && uv run ruff check . && uv run ruff format --check .`
Expected: 7 passed; mypy/ruff clean.

- [ ] **Step 6: Commit**

```bash
git add backend/src/paperbull/trading/fills.py backend/src/paperbull/trading/holdings.py backend/tests/trading/test_fills.py
git commit -m "feat(trading): execute fills against the ledger, holdings and realised P&L"
```

---

### Task 9: Placing and cancelling orders

**Files:**
- Create: `backend/src/paperbull/trading/orders.py`, `backend/tests/trading/test_orders.py`

**Interfaces:**
- Consumes: `execute_fill` and the holdings queries from Task 8; `validate` / `cash_required` (Task 7); `reference_quote` / `slippage_fraction` / `apply_slippage` (Task 6); `rates_for` / `charge_breakdown` (Task 4); `ledger` (Task 3); `MarketSessions` (Task 2).
- Produces `paperbull.trading.orders`:
  - `@dataclass(frozen=True) class PlacedOrder: order: Order; warnings: list[str]; fill: Fill | None`
  - `async def place_order(session, clock, store: TickStore, *, portfolio: Portfolio, request: OrderRequest, sessions: MarketSessions) -> PlacedOrder`
  - `async def cancel_order(session, clock, *, order: Order) -> Order` — only a `pending` order; releases `reserved_amount`; raises `OrderNotCancellable` otherwise.
  - `async def expire_due_orders(session, clock) -> int` — moves `pending` orders past `expires_at` to `expired`, releasing reserves. **M2b schedules this**; M2a ships it tested so validity is not a promise the code cannot keep.

**Placement decides immediately whether the order fills**, per §4.2:

| Order | Market open | Action |
|---|---|---|
| Market | yes | Fill now at reference ± slippage |
| Market | no | `pending`, reserve cash (a buy), `expires_at` set |
| Limit buy | yes, reference ≤ limit | Fill now **at the reference price**, not the limit (the spec's "at LTP") |
| Limit sell | yes, reference ≥ limit | Fill now at the reference price |
| Limit | not crossed, or market closed | `pending`, reserve cash (a buy) |

`expires_at`: `DAY` → that day's session close from `sessions.session_bounds` (or the next trading day's close when placed after hours); `GTC` → `clock.now() + 30 days`.

Cash reservation uses `cash_required(...)` so a pending buy cannot be double-spent, and the exact reserved figure is stored on the order.

- [ ] **Step 1: Write the failing tests**

`backend/tests/trading/test_orders.py`:
```python
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from paperbull.market_data.calendar.domain import TradingCalendar
from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.live.store import Quote, TickStore
from paperbull.market_data.sessions import NseSessions
from paperbull.platform.clock import FakeClock
from paperbull.trading import ledger
from paperbull.trading.enums import (
    LedgerType, OrderSide, OrderStatus, OrderType, Validity,
)
from paperbull.trading.errors import OrderNotCancellable, OrderRejected
from paperbull.trading.orders import cancel_order, expire_due_orders, place_order
from paperbull.trading.portfolios import STARTING_CAPITAL
from paperbull.trading.validation import OrderRequest

from .test_ledger import make_portfolio
from .test_schema import make_instrument

OPEN = datetime(2026, 9, 28, 5, 0, tzinfo=UTC)    # Monday 10:30 IST
CLOSED = datetime(2026, 9, 28, 13, 0, tzinfo=UTC)  # Monday 18:30 IST


def sessions() -> NseSessions:
    return NseSessions(TradingCalendar([]))


async def seed_price(db_session, store: TickStore, inst, price: str = "1250.00") -> None:
    await store.publish(
        [
            Quote(
                instrument_id=inst.id, last_price=Decimal(price), close_price=Decimal(price),
                volume=None, ts=OPEN, source="upstox_ws", mode="live",
            )
        ]
    )
    db_session.add(
        CandleDaily(
            instrument_id=inst.id, trade_date=date(2026, 9, 25), open=Decimal(price),
            high=Decimal(price), low=Decimal(price), close=Decimal(price),
            prev_close=Decimal(price), volume=1_000_000,
            turnover=Decimal("1250000000"), source="nse_bhavcopy",
        )
    )
    await db_session.flush()


def market_buy(inst, qty: str = "100") -> OrderRequest:
    return OrderRequest(
        instrument_id=inst.id, side=OrderSide.BUY, type=OrderType.MARKET,
        qty=Decimal(qty), limit_price=None, validity=Validity.DAY,
    )


async def test_a_market_buy_fills_immediately_while_open(db_session, redis_client) -> None:
    clock = FakeClock(OPEN)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await seed_price(db_session, store, inst)

    placed = await place_order(
        db_session, clock, store, portfolio=portfolio,
        request=market_buy(inst), sessions=sessions(),
    )

    assert placed.order.status == OrderStatus.FILLED
    assert placed.fill is not None
    # 0.05% slippage on 1250 is 1250.625, rounded up to the 5-paise tick.
    assert placed.fill.price == Decimal("1250.6500")
    assert placed.warnings == []


async def test_a_market_buy_while_closed_stays_pending_and_reserves_cash(
    db_session, redis_client
) -> None:
    clock = FakeClock(CLOSED)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await seed_price(db_session, store, inst)

    placed = await place_order(
        db_session, clock, store, portfolio=portfolio,
        request=market_buy(inst), sessions=sessions(),
    )

    assert placed.order.status == OrderStatus.PENDING
    assert placed.fill is None
    assert any("pending" in w.lower() for w in placed.warnings)
    assert placed.order.reserved_amount is not None
    # The reservation left the ledger, so the cash is no longer available.
    assert await ledger.balance(db_session, portfolio.id) == (
        STARTING_CAPITAL - placed.order.reserved_amount
    )


async def test_a_limit_buy_below_the_market_stays_pending(db_session, redis_client) -> None:
    clock = FakeClock(OPEN)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await seed_price(db_session, store, inst, "1250.00")

    request = OrderRequest(
        instrument_id=inst.id, side=OrderSide.BUY, type=OrderType.LIMIT,
        qty=Decimal("10"), limit_price=Decimal("1200.00"), validity=Validity.DAY,
    )
    placed = await place_order(
        db_session, clock, store, portfolio=portfolio, request=request, sessions=sessions()
    )
    assert placed.order.status == OrderStatus.PENDING
    assert placed.fill is None


async def test_a_limit_buy_above_the_market_fills_at_the_market_price(
    db_session, redis_client
) -> None:
    clock = FakeClock(OPEN)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await seed_price(db_session, store, inst, "1250.00")

    request = OrderRequest(
        instrument_id=inst.id, side=OrderSide.BUY, type=OrderType.LIMIT,
        qty=Decimal("10"), limit_price=Decimal("1300.00"), validity=Validity.DAY,
    )
    placed = await place_order(
        db_session, clock, store, portfolio=portfolio, request=request, sessions=sessions()
    )
    assert placed.order.status == OrderStatus.FILLED
    assert placed.fill is not None
    # Limit orders have no slippage and fill at the reference price, not the limit.
    assert placed.fill.price == Decimal("1250.0000")


async def test_an_instrument_with_no_price_is_rejected(db_session, redis_client) -> None:
    clock = FakeClock(OPEN)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session, symbol="GHOST", isin="INE777Z01011")
    store = TickStore(redis_client, clock)

    with pytest.raises(OrderRejected, match="price"):
        await place_order(
            db_session, clock, store, portfolio=portfolio,
            request=market_buy(inst), sessions=sessions(),
        )


async def test_day_and_gtc_expiry_are_set(db_session, redis_client) -> None:
    clock = FakeClock(OPEN)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await seed_price(db_session, store, inst, "1250.00")

    day = await place_order(
        db_session, clock, store, portfolio=portfolio,
        request=OrderRequest(
            instrument_id=inst.id, side=OrderSide.BUY, type=OrderType.LIMIT,
            qty=Decimal("1"), limit_price=Decimal("1000.00"), validity=Validity.DAY,
        ),
        sessions=sessions(),
    )
    gtc = await place_order(
        db_session, clock, store, portfolio=portfolio,
        request=OrderRequest(
            instrument_id=inst.id, side=OrderSide.BUY, type=OrderType.LIMIT,
            qty=Decimal("1"), limit_price=Decimal("1000.00"), validity=Validity.GTC,
        ),
        sessions=sessions(),
    )
    assert day.order.expires_at == datetime(2026, 9, 28, 10, 0, tzinfo=UTC)  # 15:30 IST
    assert gtc.order.expires_at == OPEN + timedelta(days=30)


async def test_cancelling_a_pending_order_releases_its_reservation(
    db_session, redis_client
) -> None:
    clock = FakeClock(OPEN)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await seed_price(db_session, store, inst, "1250.00")

    placed = await place_order(
        db_session, clock, store, portfolio=portfolio,
        request=OrderRequest(
            instrument_id=inst.id, side=OrderSide.BUY, type=OrderType.LIMIT,
            qty=Decimal("10"), limit_price=Decimal("1000.00"), validity=Validity.DAY,
        ),
        sessions=sessions(),
    )
    assert await ledger.balance(db_session, portfolio.id) < STARTING_CAPITAL

    cancelled = await cancel_order(db_session, clock, order=placed.order)
    assert cancelled.status == OrderStatus.CANCELLED
    assert await ledger.balance(db_session, portfolio.id) == STARTING_CAPITAL


async def test_cancelling_a_filled_order_is_refused(db_session, redis_client) -> None:
    clock = FakeClock(OPEN)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await seed_price(db_session, store, inst, "1250.00")
    placed = await place_order(
        db_session, clock, store, portfolio=portfolio,
        request=market_buy(inst, "1"), sessions=sessions(),
    )
    with pytest.raises(OrderNotCancellable):
        await cancel_order(db_session, clock, order=placed.order)


async def test_expiry_releases_reserves_and_marks_orders_expired(
    db_session, redis_client
) -> None:
    clock = FakeClock(OPEN)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await seed_price(db_session, store, inst, "1250.00")
    placed = await place_order(
        db_session, clock, store, portfolio=portfolio,
        request=OrderRequest(
            instrument_id=inst.id, side=OrderSide.BUY, type=OrderType.LIMIT,
            qty=Decimal("10"), limit_price=Decimal("1000.00"), validity=Validity.DAY,
        ),
        sessions=sessions(),
    )

    clock.set(datetime(2026, 9, 28, 11, 0, tzinfo=UTC))  # after 15:30 IST
    assert await expire_due_orders(db_session, clock) == 1
    await db_session.refresh(placed.order)
    assert placed.order.status == OrderStatus.EXPIRED
    assert await ledger.balance(db_session, portfolio.id) == STARTING_CAPITAL
```

- [ ] **Step 2: Run to verify failure**

Run: `cd backend && uv run pytest tests/trading/test_orders.py -v`
Expected: FAIL — `paperbull.trading.orders` missing.

- [ ] **Step 3: Implement placement**

`backend/src/paperbull/trading/orders.py`:
```python
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.candles.queries import average_daily_traded
from paperbull.market_data.instruments.service import InstrumentsService
from paperbull.market_data.live.store import TickStore
from paperbull.market_data.sessions import MarketSessions
from paperbull.platform.clock import IST, Clock
from paperbull.trading import fills as fills_module
from paperbull.trading import holdings as holdings_module
from paperbull.trading import ledger
from paperbull.trading.charge_repository import rates_for
from paperbull.trading.charges import charge_breakdown
from paperbull.trading.enums import OrderSide, OrderStatus, OrderType, Validity
from paperbull.trading.errors import OrderNotCancellable, OrderRejected
from paperbull.trading.models import Fill, Order, Portfolio
from paperbull.trading.pricing import apply_slippage, reference_quote, slippage_fraction
from paperbull.trading.validation import OrderContext, OrderRequest, cash_required, validate

GTC_DAYS = 30


@dataclass(frozen=True)
class PlacedOrder:
    order: Order
    warnings: list[str]
    fill: Fill | None


def _crossed(side: str, reference: Decimal, limit: Decimal) -> bool:
    return reference <= limit if side == OrderSide.BUY else reference >= limit


def _expires_at(clock: Clock, sessions: MarketSessions, validity: str) -> datetime:
    now = clock.now()
    if validity == Validity.GTC:
        return now + timedelta(days=GTC_DAYS)
    today = now.astimezone(IST).date()
    bounds = sessions.session_bounds(today)
    if bounds is not None and now < bounds[1]:
        return bounds[1]
    # Placed after the close (or on a holiday): expires at the next session's close.
    probe = today
    for _ in range(367):
        probe = probe + timedelta(days=1)
        bounds = sessions.session_bounds(probe)
        if bounds is not None:
            return bounds[1]
    raise OrderRejected("No trading session found in the next year for a DAY order.")


async def place_order(
    session: AsyncSession,
    clock: Clock,
    store: TickStore,
    *,
    portfolio: Portfolio,
    request: OrderRequest,
    sessions: MarketSessions,
) -> PlacedOrder:
    now = clock.now()
    as_of = now.astimezone(IST).date()

    instrument = await InstrumentsService(session, clock).get(request.instrument_id)
    if instrument is None:
        raise OrderRejected(f"No instrument with id {request.instrument_id}")

    quote = await reference_quote(session, store, instrument.id, as_of=as_of)
    if quote is None:
        raise OrderRejected(f"No price available for {instrument.symbol} yet.")

    traded = await average_daily_traded(session, instrument.id, as_of)
    adtv = traded.turnover if traded else None
    adv = traded.volume if traded else None

    is_market = request.type == OrderType.MARKET
    order_value = request.qty * quote.price
    fraction = slippage_fraction(order_value, adtv) if is_market else Decimal(0)
    estimated_price = apply_slippage(
        side=request.side,
        reference=quote.price,
        fraction=fraction,
        tick=instrument.tick_size_rupees,
    )

    rates = await rates_for(session, as_of)
    estimated_charges = charge_breakdown(
        side=request.side,
        turnover=request.qty * estimated_price,
        rates=rates,
        dp_applies=request.side == OrderSide.SELL,
    ).total

    held = await holdings_module.holding_qty(
        session, portfolio_id=portfolio.id, instrument_id=instrument.id
    )
    available = await ledger.balance(session, portfolio.id)
    market_open = sessions.is_open(now)

    warnings = validate(
        request,
        OrderContext(
            instrument=instrument,
            market_open=market_open,
            holding_qty=held,
            available_cash=available,
            estimated_price=estimated_price,
            estimated_charges=estimated_charges,
            adv_20d=adv,
        ),
    )

    fills_now = market_open and (
        is_market or _crossed(request.side, quote.price, request.limit_price or Decimal(0))
    )
    order = Order(
        portfolio_id=portfolio.id,
        instrument_id=instrument.id,
        side=request.side,
        type=request.type,
        qty=request.qty,
        limit_price=request.limit_price,
        validity=request.validity,
        status=OrderStatus.PENDING,
        placed_at=now,
        expires_at=_expires_at(clock, sessions, request.validity),
    )
    session.add(order)
    await session.flush()

    if fills_now:
        # A limit order fills at the reference price, not at its limit (§4.2).
        fill_price = estimated_price if is_market else quote.price
        fill = await fills_module.execute_fill(
            session,
            clock,
            order=order,
            price=fill_price,
            data_quality=quote.data_quality,
            rates=rates,
        )
        await session.commit()
        return PlacedOrder(order=order, warnings=warnings, fill=fill)

    if request.side == OrderSide.BUY:
        reserved = cash_required(request.qty, estimated_price, estimated_charges)
        order.reserved_amount = reserved
        await ledger.reserve(
            session,
            portfolio_id=portfolio.id,
            amount=reserved,
            clock=clock,
            ref_type="order",
            ref_id=order.id,
        )
    await session.commit()
    return PlacedOrder(order=order, warnings=warnings, fill=None)


async def cancel_order(session: AsyncSession, clock: Clock, *, order: Order) -> Order:
    if order.status != OrderStatus.PENDING:
        raise OrderNotCancellable(f"This order is {order.status} and can no longer be cancelled.")
    if order.reserved_amount:
        await ledger.release(
            session,
            portfolio_id=order.portfolio_id,
            amount=order.reserved_amount,
            clock=clock,
            ref_type="order",
            ref_id=order.id,
        )
        order.reserved_amount = None
    order.status = OrderStatus.CANCELLED
    await session.commit()
    return order


async def expire_due_orders(session: AsyncSession, clock: Clock) -> int:
    """Expire pending orders past their validity, releasing any reserved cash.

    M2b schedules this; it lives here so DAY and GTC mean something today.
    """
    now = clock.now()
    due = list(
        await session.scalars(
            select(Order)
            .where(Order.status == OrderStatus.PENDING, Order.expires_at <= now)
            .with_for_update()
        )
    )
    for order in due:
        if order.reserved_amount:
            await ledger.release(
                session,
                portfolio_id=order.portfolio_id,
                amount=order.reserved_amount,
                clock=clock,
                ref_type="order",
                ref_id=order.id,
            )
            order.reserved_amount = None
        order.status = OrderStatus.EXPIRED
    await session.commit()
    return len(due)
```
Drop the `update` import if ruff flags it as unused — only `select` is needed here.

- [ ] **Step 4: Run the tests**

Run: `cd backend && uv run pytest tests/trading -v && uv run mypy && uv run ruff check . && uv run ruff format --check .`
Expected: 9 new tests pass, and every earlier `tests/trading` test still passes.

- [ ] **Step 5: Commit**

```bash
git add backend/src/paperbull/trading/orders.py backend/tests/trading/test_orders.py
git commit -m "feat(trading): place, cancel and expire orders with cash reservations"
```

---

### Task 10: Property tests for the §4.7 invariants

**Files:**
- Create: `backend/tests/trading/test_invariants.py`
- Modify: `backend/pyproject.toml` (add `hypothesis` as a dev dependency if it is not already there — check first)

**Interfaces:** consumes everything from Tasks 3–9. Produces no application code; this task exists because the spec names four invariants and "we were careful" is not evidence.

**The four invariants (§4.7), each asserted after every generated action sequence:**

1. **Cash is never negative** — `ledger.balance(...) >= 0` at every step, not just at the end.
2. **Holding quantity equals fills** — `holding.qty == Σ buy fill qty − Σ sell fill qty` for each instrument.
3. **The ledger reconciles independently** — cash rebuilt from the fills (`starting capital − Σ buy turnover − Σ charges + Σ sell turnover`, plus any still-outstanding reservations) equals the ledger's own sum. Computing the expected figure from `fills` rather than from `cash_ledger` is what makes this a real check rather than a tautology.
4. **No order fills twice and no quantity goes negative** — every order has at most one fill, and no holding ends below zero.

**Hypothesis against an async database needs three specific settings**, and an implementer who omits them will fight the health checks rather than the invariants:
- `@settings(deadline=None, max_examples=25, suppress_health_check=[HealthCheck.function_scoped_fixture])` — the DB fixture is function-scoped and shared across examples by design.
- Each example creates its **own portfolio** inside the shared database, so examples cannot contaminate each other without needing a fresh container per example.
- Prices are fixed per example (the price path is M2b's problem, once triggers exist); what varies here is the *sequence of actions*.

- [ ] **Step 1: Write the property test**

`backend/tests/trading/test_invariants.py`:
```python
"""Spec §4.7: the four invariants the paper-trading engine must never break."""

from datetime import UTC, date, datetime
from decimal import Decimal

from uuid import uuid4

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import select

from paperbull.market_data.calendar.domain import TradingCalendar
from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.live.store import Quote, TickStore
from paperbull.market_data.sessions import NseSessions
from paperbull.platform.clock import FakeClock
from paperbull.trading import ledger
from paperbull.trading.enums import OrderSide, OrderStatus, OrderType, Validity
from paperbull.trading.errors import OrderRejected
from paperbull.trading.holdings import holding_for
from paperbull.trading.models import Fill, Order
from paperbull.trading.orders import place_order
from paperbull.trading.portfolios import STARTING_CAPITAL, create_portfolio
from paperbull.trading.validation import OrderRequest

from .test_schema import make_instrument

OPEN = datetime(2026, 9, 28, 5, 0, tzinfo=UTC)  # Monday 10:30 IST

# A buy or a sell of a modest, whole number of shares.
actions = st.lists(
    st.tuples(
        st.sampled_from([OrderSide.BUY, OrderSide.SELL]),
        st.integers(min_value=1, max_value=50),
    ),
    min_size=1,
    max_size=12,
)


async def _cash_rebuilt_from_fills(db_session, portfolio_id: int) -> Decimal:
    """Independent reconstruction of cash: never reads cash_ledger."""
    rows = (
        await db_session.execute(
            select(Order.side, Fill.qty, Fill.price, Fill.charges_total)
            .join(Fill, Fill.order_id == Order.id)
            .where(Order.portfolio_id == portfolio_id)
        )
    ).all()
    cash = STARTING_CAPITAL
    for side, qty, price, charges_total in rows:
        turnover = (Decimal(qty) * Decimal(price)).quantize(Decimal("0.01"))
        cash += turnover if side == OrderSide.SELL else -turnover
        cash -= Decimal(charges_total)
    outstanding = (
        await db_session.scalars(
            select(Order.reserved_amount).where(
                Order.portfolio_id == portfolio_id,
                Order.status == OrderStatus.PENDING,
                Order.reserved_amount.is_not(None),
            )
        )
    ).all()
    for reserved in outstanding:
        cash -= Decimal(reserved)
    return cash.quantize(Decimal("0.01"))


@settings(
    deadline=None,
    max_examples=25,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(sequence=actions)
async def test_invariants_hold_for_any_sequence_of_orders(
    db_session, redis_client, sequence: list[tuple[str, int]]
) -> None:
    clock = FakeClock(OPEN)
    from .test_ledger import make_portfolio  # local import keeps the strategy module-level

    # A fresh portfolio and instrument per example, with genuinely unique keys:
    # hashing the action sequence would collide across examples and trip the
    # unique constraints on users.email and instruments.isin.
    unique = uuid4().hex[:8].upper()
    user_portfolio = await make_portfolio(db_session, f"prop-{unique}@example.com")
    inst = await make_instrument(
        db_session,
        symbol=f"SYM{unique}",
        isin=f"INE{unique}A",  # exactly 12 characters, matching the isin column width
    )
    store = TickStore(redis_client, clock)
    await store.publish(
        [
            Quote(
                instrument_id=inst.id, last_price=Decimal("1250.00"),
                close_price=Decimal("1250.00"), volume=None, ts=OPEN,
                source="upstox_ws", mode="live",
            )
        ]
    )
    db_session.add(
        CandleDaily(
            instrument_id=inst.id, trade_date=date(2026, 9, 25), open=Decimal("1250"),
            high=Decimal("1250"), low=Decimal("1250"), close=Decimal("1250"),
            prev_close=Decimal("1250"), volume=1_000_000,
            turnover=Decimal("1250000000"), source="nse_bhavcopy",
        )
    )
    await db_session.flush()
    sessions = NseSessions(TradingCalendar([]))

    for side, qty in sequence:
        request = OrderRequest(
            instrument_id=inst.id, side=side, type=OrderType.MARKET,
            qty=Decimal(qty), limit_price=None, validity=Validity.DAY,
        )
        try:
            await place_order(
                db_session, clock, store, portfolio=user_portfolio,
                request=request, sessions=sessions,
            )
        except OrderRejected:
            # A rejection is a correct outcome (no cash, nothing held); the
            # invariants must hold just the same.
            pass

        # Invariant 1: cash is never negative, checked after every action.
        assert await ledger.balance(db_session, user_portfolio.id) >= 0

    # Invariant 2: the holding equals the fills that made it.
    bought = sold = Decimal("0")
    rows = (
        await db_session.execute(
            select(Order.side, Fill.qty)
            .join(Fill, Fill.order_id == Order.id)
            .where(Order.portfolio_id == user_portfolio.id)
        )
    ).all()
    for side, filled_qty in rows:
        if side == OrderSide.BUY:
            bought += Decimal(filled_qty)
        else:
            sold += Decimal(filled_qty)
    holding = await holding_for(
        db_session, portfolio_id=user_portfolio.id, instrument_id=inst.id
    )
    held = holding.qty if holding is not None else Decimal("0")
    assert held == bought - sold

    # Invariant 3: the ledger agrees with a reconstruction that never read it.
    assert await ledger.balance(db_session, user_portfolio.id) == await _cash_rebuilt_from_fills(
        db_session, user_portfolio.id
    )

    # Invariant 4: one fill per order at most, and nothing went negative.
    order_ids = (
        await db_session.scalars(
            select(Order.id).where(Order.portfolio_id == user_portfolio.id)
        )
    ).all()
    fill_order_ids = (
        await db_session.scalars(select(Fill.order_id).where(Fill.order_id.in_(order_ids)))
    ).all()
    assert len(fill_order_ids) == len(set(fill_order_ids))
    assert held >= 0
```

- [ ] **Step 2: Run it**

Run: `cd backend && uv run pytest tests/trading/test_invariants.py -v`
Expected: PASS. If `hypothesis` is missing, `uv add --dev hypothesis` first (the spec's §9.3 already calls for it).

If it **fails**, that is the point of the task: a failing example is a real engine bug, and Hypothesis prints the minimal sequence. Fix the engine, not the test — and note in your report what the shrunk counterexample was, because it belongs in the commit message.

- [ ] **Step 3: Prove the test can fail**

Temporarily break one invariant — for example, comment out the reservation release in `fills.execute_fill` — and confirm the property test fails with a shrunk counterexample. Restore it. Paste both outputs into your report: a property test that has never failed is not yet evidence.

- [ ] **Step 4: Commit**

```bash
git add backend/tests/trading/test_invariants.py backend/pyproject.toml backend/uv.lock
git commit -m "test(trading): property-test the four paper-trading invariants"
```

---

### Task 11: The trading API

**Files:**
- Create: `backend/src/paperbull/trading/routes.py`, `backend/tests/api/test_trading_api.py`
- Modify: `backend/src/paperbull/api/app.py`, `frontend/src/api/types.ts`

**Interfaces:**
- Produces, all under `/api/v1`, all requiring a session, all enforcing ownership through `get_portfolio`:
  - `POST /portfolios` — body `{name}` → 201 `PortfolioOut`
  - `GET /portfolios` → `list[PortfolioOut]`
  - `GET /portfolios/{portfolio_id}` → `PortfolioOut`
  - `POST /portfolios/{portfolio_id}/reset` → 201 `PortfolioOut` (the new one)
  - `GET /portfolios/{portfolio_id}/holdings` → `list[HoldingOut]`
  - `GET /portfolios/{portfolio_id}/orders?status=` → `list[OrderOut]`
  - `GET /portfolios/{portfolio_id}/fills` → `list[FillOut]`
  - `POST /orders` — body `OrderIn{portfolio_id, instrument_id, side, type, qty, limit_price, validity}` → 201 `PlaceOrderOut{order, fill, warnings}`
  - `POST /orders/{order_id}/cancel` → `OrderOut`
- Response models (every monetary field a `Decimal`, serialised as a JSON string):
  - `PortfolioOut{id, name, kind, status, starting_capital, cash, created_at}` — `cash` from `ledger.balance`.
  - `HoldingOut{instrument_id, symbol, qty, avg_cost, realised_pnl, last_price, market_value, unrealised_pnl, opened_at}` — `last_price` from the tick store (`None` when unknown), and `market_value`/`unrealised_pnl` `None` with it rather than silently zero.
  - `OrderOut{id, instrument_id, symbol, side, type, qty, limit_price, validity, status, reserved_amount, rejection_reason, placed_at, expires_at}`
  - `FillOut{order_id, qty, price, charges, charges_total, data_quality, filled_at}`
  - `PlaceOrderOut{order: OrderOut, fill: FillOut | None, warnings: list[str]}`
- `POST /orders` must **register interest** in the instrument with the tick store, exactly as the quote endpoints do — otherwise the streamer never subscribes to something the user just traded.
- The endpoint docstring states the M2a limitation plainly: an order that cannot fill now stays `pending`, and nothing fills it until the next milestone adds session-open and trigger evaluation.

- [ ] **Step 1: Write the failing tests**

`backend/tests/api/test_trading_api.py`:
```python
from decimal import Decimal

import pytest


async def create_portfolio(api) -> dict:
    response = await api.client.post("/api/v1/portfolios", json={"name": "Practice"})
    assert response.status_code == 201, response.text
    return response.json()


async def test_every_trading_route_needs_a_session(api) -> None:
    for method, path in [
        ("get", "/api/v1/portfolios"),
        ("post", "/api/v1/portfolios"),
        ("get", "/api/v1/portfolios/1"),
        ("get", "/api/v1/portfolios/1/holdings"),
        ("get", "/api/v1/portfolios/1/orders"),
        ("get", "/api/v1/portfolios/1/fills"),
        ("post", "/api/v1/orders"),
        ("post", "/api/v1/orders/1/cancel"),
    ]:
        response = await getattr(api.client, method)(path, json={})
        assert response.status_code == 401, f"{method} {path} was not protected"


async def test_a_new_portfolio_starts_with_ten_lakh(api) -> None:
    await signup(api.client, "a@example.com")
    body = await create_portfolio(api)
    assert body["cash"] == "1000000.00"
    assert body["starting_capital"] == "1000000.00"
    assert body["status"] == "active"


async def test_you_cannot_read_someone_elses_portfolio(api) -> None:
    await signup(api.client, "owner@example.com")
    mine = await create_portfolio(api)
    await api.client.post("/api/v1/auth/logout")
    await signup(api.client, "intruder@example.com")

    response = await api.client.get(f"/api/v1/portfolios/{mine['id']}")
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "forbidden"


async def test_placing_a_market_buy_fills_and_shows_up_in_holdings(api, db_session, redis_client) -> None:
    await signup(api.client, "a@example.com")
    portfolio = await create_portfolio(api)
    inst = await seed_tradeable_instrument(api, db_session, redis_client)

    response = await api.client.post(
        "/api/v1/orders",
        json={
            "portfolio_id": portfolio["id"],
            "instrument_id": inst.id,
            "side": "buy",
            "type": "market",
            "qty": "10",
            "validity": "DAY",
        },
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["order"]["status"] == "filled"
    assert body["fill"] is not None
    assert Decimal(body["fill"]["charges_total"]) > 0
    assert body["warnings"] == []

    holdings = (await api.client.get(f"/api/v1/portfolios/{portfolio['id']}/holdings")).json()
    assert len(holdings) == 1
    assert holdings[0]["qty"] == "10.00000000"
    assert holdings[0]["symbol"] == inst.symbol
    # A price is known, so market value and unrealised P&L are real numbers.
    assert holdings[0]["market_value"] is not None


async def test_an_unaffordable_order_is_rejected_with_a_usable_message(api, db_session, redis_client) -> None:
    await signup(api.client, "a@example.com")
    portfolio = await create_portfolio(api)
    inst = await seed_tradeable_instrument(api, db_session, redis_client)

    response = await api.client.post(
        "/api/v1/orders",
        json={
            "portfolio_id": portfolio["id"], "instrument_id": inst.id, "side": "buy",
            "type": "market", "qty": "100000", "validity": "DAY",
        },
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "order_rejected"
    assert "cash" in response.json()["error"]["message"]


async def test_placing_an_order_registers_interest_so_the_streamer_subscribes(
    api, db_session, redis_client
) -> None:
    from paperbull.market_data.live.store import TickStore

    await signup(api.client, "a@example.com")
    portfolio = await create_portfolio(api)
    inst = await seed_tradeable_instrument(api, db_session, redis_client)
    await api.client.post(
        "/api/v1/orders",
        json={
            "portfolio_id": portfolio["id"], "instrument_id": inst.id, "side": "buy",
            "type": "market", "qty": "1", "validity": "DAY",
        },
    )
    assert inst.id in await TickStore(redis_client, api.clock).interested()


async def test_a_pending_order_can_be_cancelled_and_returns_the_cash(
    api, db_session, redis_client
) -> None:
    await signup(api.client, "a@example.com")
    portfolio = await create_portfolio(api)
    inst = await seed_tradeable_instrument(api, db_session, redis_client)

    placed = (
        await api.client.post(
            "/api/v1/orders",
            json={
                "portfolio_id": portfolio["id"], "instrument_id": inst.id, "side": "buy",
                "type": "limit", "qty": "10", "limit_price": "1000.00", "validity": "DAY",
            },
        )
    ).json()
    assert placed["order"]["status"] == "pending"
    reserved = (await api.client.get(f"/api/v1/portfolios/{portfolio['id']}")).json()["cash"]
    assert Decimal(reserved) < Decimal("1000000.00")

    cancelled = await api.client.post(f"/api/v1/orders/{placed['order']['id']}/cancel")
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled"
    assert (await api.client.get(f"/api/v1/portfolios/{portfolio['id']}")).json()["cash"] == "1000000.00"


async def test_you_cannot_cancel_someone_elses_order(api, db_session, redis_client) -> None:
    await signup(api.client, "owner@example.com")
    portfolio = await create_portfolio(api)
    inst = await seed_tradeable_instrument(api, db_session, redis_client)
    placed = (
        await api.client.post(
            "/api/v1/orders",
            json={
                "portfolio_id": portfolio["id"], "instrument_id": inst.id, "side": "buy",
                "type": "limit", "qty": "1", "limit_price": "1000.00", "validity": "DAY",
            },
        )
    ).json()
    await api.client.post("/api/v1/auth/logout")
    await signup(api.client, "intruder@example.com")

    response = await api.client.post(f"/api/v1/orders/{placed['order']['id']}/cancel")
    assert response.status_code in (403, 404)


async def test_reset_archives_the_old_portfolio(api) -> None:
    await signup(api.client, "a@example.com")
    portfolio = await create_portfolio(api)
    fresh = await api.client.post(f"/api/v1/portfolios/{portfolio['id']}/reset")
    assert fresh.status_code == 201
    assert fresh.json()["id"] != portfolio["id"]
    old = (await api.client.get(f"/api/v1/portfolios/{portfolio['id']}")).json()
    assert old["status"] == "archived"
```
Add a module-level `seed_tradeable_instrument(api, db_session, redis_client)` helper that inserts an instrument (tick size 5 paise, `asset_class="nse_equity"`), publishes a live quote at ₹1,250 to the tick store using `api.clock`, and inserts one daily candle so `average_daily_traded` has something to average — the same shape the `tests/trading` helpers use. Reuse `signup` from the existing API tests.

**Note on the clock:** the API harness's `FakeClock` is set to a fixed instant. For a market order to fill, that instant must be inside a trading session — check what `tests/api/conftest.py` uses and, if it is outside 09:15–15:30 IST on a trading day, set the harness clock in these tests to one that is (and say so in your report), because otherwise every order correctly comes back `pending` and the fill assertions fail for the right reason in the wrong place.

- [ ] **Step 2: Run to verify failure**

Run: `cd backend && uv run pytest tests/api/test_trading_api.py -v`
Expected: FAIL — 404s for all the new routes.

- [ ] **Step 3: Implement the routes**

`backend/src/paperbull/trading/routes.py` — a router with the nine endpoints above. The shape to follow, with the rest built the same way:
```python
router = APIRouter(tags=["trading"])


class PortfolioOut(BaseModel):
    id: int
    name: str
    kind: str
    status: str
    starting_capital: Decimal
    cash: Decimal
    created_at: datetime


class OrderIn(BaseModel):
    portfolio_id: int
    instrument_id: int
    side: Literal["buy", "sell"]
    type: Literal["market", "limit"]
    qty: Decimal = Field(gt=0)
    limit_price: Decimal | None = None
    validity: Literal["DAY", "GTC"] = "DAY"


@router.post("/orders", status_code=201)
async def create_order(
    body: OrderIn,
    db: DbSession,
    clock: ClockDep,
    store: TickStoreDep,
    ctx: Authed,
) -> PlaceOrderOut:
    """Place an order.

    An order that cannot fill immediately is accepted and left pending. In this
    milestone nothing fills a pending order: session-open fills and stop-loss
    and target triggers arrive in the next one.
    """
    portfolio = await get_portfolio(db, body.portfolio_id, user_id=ctx.user_id)
    sessions = await sessions_for(AssetClass.NSE_EQUITY, db)
    await store.register_interest([body.instrument_id])
    placed = await place_order(
        db, clock, store,
        portfolio=portfolio,
        request=OrderRequest(
            instrument_id=body.instrument_id, side=body.side, type=body.type,
            qty=body.qty, limit_price=body.limit_price, validity=body.validity,
        ),
        sessions=sessions,
    )
    return PlaceOrderOut(
        order=await _order_out(db, placed.order),
        fill=_fill_out(placed.fill) if placed.fill else None,
        warnings=placed.warnings,
    )
```
`_order_out` joins the instrument for its symbol; `HoldingOut` reads `store.get_many(...)` once for every held instrument rather than per row. Cancel loads the order, then calls `get_portfolio(db, order.portfolio_id, user_id=ctx.user_id)` **before** touching it, so ownership is checked on the order's portfolio and not on a caller-supplied id.

Mount it in `backend/src/paperbull/api/app.py` next to the other routers: `api.include_router(trading_router)`.

- [ ] **Step 4: Run the tests and regenerate types**

Run: `cd backend && uv run pytest tests/api/test_trading_api.py -v && uv run mypy && uv run ruff check . && uv run ruff format --check .`
Expected: 9 passed.

Run: `make api-types`
Expected: `frontend/src/api/schema.ts` gains `PortfolioOut`, `HoldingOut`, `OrderOut`, `FillOut`, `PlaceOrderOut`, `OrderIn`. Add matching aliases to `frontend/src/api/types.ts` (`Portfolio`, `Holding`, `Order`, `Fill`, `PlacedOrder`) so M2c has them ready — types only, no components.

- [ ] **Step 5: Commit**

```bash
git add backend/src/paperbull/trading/routes.py backend/src/paperbull/api/app.py backend/tests/api/test_trading_api.py frontend/src/api
git commit -m "feat(api): expose portfolios, orders, fills and holdings"
```

---

### Task 12: Manual verification, docs and the gate

**Files:**
- Modify: `README.md`, `docs/superpowers/notes/2026-09-18-m1a-review-followups.md`
- Create: `docs/superpowers/notes/2026-09-29-m2a-deferred.md`

- [ ] **Step 1: Drive the engine by hand against the running stack**

With the stack up (`docker compose up -d`) and a logged-in session, place a real order through the API and check the arithmetic end to end. Use the `demo@paperbull.app` account that already exists, or sign up a fresh one.

```bash
# 1. Log in and keep the cookie jar + CSRF token
curl -s -c /tmp/pb.jar -X POST http://localhost:8000/api/v1/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"email":"demo@paperbull.app","password":"paperbull-dev-2026"}'

# 2. Create a portfolio (CSRF header required on mutations)
curl -s -b /tmp/pb.jar -X POST http://localhost:8000/api/v1/portfolios \
  -H 'Content-Type: application/json' -H "X-CSRF-Token: <token from step 1>" \
  -d '{"name":"Hand check"}'

# 3. Find an instrument and place a market buy
curl -s -b /tmp/pb.jar 'http://localhost:8000/api/v1/instruments?search=RELIANCE&limit=1'
curl -s -b /tmp/pb.jar -X POST http://localhost:8000/api/v1/orders \
  -H 'Content-Type: application/json' -H "X-CSRF-Token: <token>" \
  -d '{"portfolio_id":1,"instrument_id":<id>,"side":"buy","type":"market","qty":"10","validity":"DAY"}'

# 4. Check the money moved correctly
curl -s -b /tmp/pb.jar http://localhost:8000/api/v1/portfolios/1
curl -s -b /tmp/pb.jar http://localhost:8000/api/v1/portfolios/1/holdings
```
Confirm by hand, and paste the numbers into your report: cash fell by turnover + charges; `avg_cost` equals the fill price; the charge breakdown's parts add to its total; and `market_value` uses the live price. **Outside market hours the order will be `pending` rather than `filled` — that is correct**, and the right thing to note rather than "fix".

- [ ] **Step 2: Document the engine in the README**

Add a "Paper trading" section after the live-data one covering: ₹10 lakh of virtual cash per portfolio; which order types work (market and limit, delivery only, all-or-nothing); that charges model a zero-brokerage discount broker and where the rates live (`charge_rates`, effective-dated, with the verified figures and their sources); how slippage is derived; that a pending order does not yet fill on its own, with a pointer to the next milestone; and the reset behaviour. Include the worked example from Task 4's golden test so a reader can check the maths themselves.

- [ ] **Step 3: Record what M2a deliberately left**

`docs/superpowers/notes/2026-09-29-m2a-deferred.md`:
```markdown
# M2a deferred items

## Blocked on data we do not ingest
- **Circuit bands.** §4.1 wants limit prices validated against the circuit band
  and §4.2 wants buys blocked at the upper circuit. We ingest no circuit data:
  the NSE cash bhavcopy does not carry it, and Upstox's full-mode websocket feed
  does. Sourcing it is an M2b/M3 decision. Until then the validation is skipped
  and no order is circuit-locked.

## Next milestone (M2b)
- Session-open fills for orders placed while the market was closed.
- Exit plans, tick-driven stop-loss/target/exit-date triggers, and
  streamer-restart reconciliation.
- Scheduling `expire_due_orders` on Celery Beat (the function exists and is
  tested; nothing calls it yet).
- `portfolio_snapshots` and the Nifty 50 benchmark comparison.
- `order_update` / `fill` / `trigger_fired` WebSocket events.

## Carried from M1b
- Cross-process source health on the status page.
- WebSocket-relay instrument-id validation (the `/quotes` route now validates
  ids against `instruments`; the relay still does not).
- A mixed-source minute bar is labelled by whichever producer set its close.
```
Then delete the two entries from the M1b follow-ups note that this file now owns, so there is one list per open item rather than two.

- [ ] **Step 4: Full gate**

Run: `make check`
Expected: green, with `paperbull.trading` and `paperbull.market_data` both at or above 90 % line coverage. Record the numbers (backend tests, coverage for each package, frontend tests, e2e) in your report.

- [ ] **Step 5: Commit**

```bash
git add README.md docs/superpowers/notes
git commit -m "docs: document the paper-trading engine and record M2a's deferred items"
```

---

## Definition of done

1. `make check` passes: ruff, `mypy --strict`, the backend suite, ≥ 90 % coverage on both `paperbull.trading` and `paperbull.market_data`, the frontend suite and the e2e specs.
2. The property test in Task 10 passes, and has been **demonstrated to fail** when an invariant is deliberately broken.
3. Through the API: create a portfolio with ₹10 lakh, place a market buy during market hours, and see cash fall by turnover plus charges, a holding appear at the fill price, and the charge breakdown's parts sum to its total.
4. A limit order away from the market is accepted, reserves cash, and returns that cash exactly on cancel.
5. A sell of the whole holding leaves the row at zero quantity with the realised P&L intact.
6. With no Upstox token configured, every one of the above still works off delayed or end-of-day prices — the engine never requires a live feed.
7. Upstox requests pass through the throttle, and a large interest set polls less often rather than faster.
8. The three deferred-item lists are merged into one, and the README explains the charges with a worked example.

