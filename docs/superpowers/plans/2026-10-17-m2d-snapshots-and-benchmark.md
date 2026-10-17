# M2d Snapshots and Benchmark Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Record a daily portfolio snapshot after each close, ingest the Nifty 50 as a benchmark series, draw the equity curve against it on Dashboard and Portfolio, push order and fill events over the existing WebSocket, and filter Orders by trigger reason.

**Architecture:** The Nifty 50 becomes an `instruments` row with a new `nse_index` asset class and its levels land in `candles_daily`, reusing the ingestion, gap-detection and chart machinery rather than duplicating it — which makes the asset-class dimension load-bearing for the first time, and is the guard the whole milestone turns on: an index must never be buyable. Snapshots are computed after the bhavcopy lands (~18:45 IST) so every figure matches the close NSE published. Live order and fill events reuse the proven `TICK_CHANNEL` pub/sub pattern on a **user-scoped** channel, because unlike a tick, an order belongs to exactly one person.

**Tech Stack:** Python 3.12, uv, FastAPI, SQLAlchemy 2 async, Alembic, PostgreSQL + TimescaleDB, Redis, Celery + Beat (IST crontabs), pytest + Hypothesis + testcontainers, ruff, `mypy --strict`. React 19, Vite, TypeScript strict, TanStack Query 5, Tailwind 4, lightweight-charts, Vitest + RTL, Playwright. API types are generated into `frontend/src/api/schema.ts` by `make api-types`.

**Spec:** `docs/superpowers/specs/2026-09-14-paperbull-design.md` — §4.5 (portfolio accounting and snapshots), §4.7 (invariants), §7 (data model: `portfolio_snapshots` is portfolio_id, date, total_value, cash, invested, realised_pnl, unrealised_pnl), §8 (`GET portfolios/{id}/snapshots`; `WS /ws` server events `tick`, `order_update`, `fill`, `trigger_fired`, `data_status`), and the Dashboard and Portfolio screens.

**Prior milestones:** M2a built the trading engine, M2b the fill and trigger engine, M2c the five screens. What M2d finishes is named in `docs/superpowers/notes/2026-09-29-m2a-deferred.md` (the two unstruck items) and `docs/superpowers/notes/2026-10-07-m2b-deferred.md`.

**How to read this plan:** the test bodies below are prescriptive about the
**assertions and the figures** — those are the requirement, and they are
exact. They deliberately elide fixture construction (`...`), because every
test file here already has helpers for it (`make_portfolio`,
`make_instrument`, `make_holding`, `quote()`, and the socket mock in
`frontend/src/test/socketMock.ts`) and inventing a second set would be worse
than reusing the first. **Read the neighbouring test file before writing
any test, and use its helpers.** Where a task says "read the existing X and
follow it", that is a requirement too: in M2b, ten task briefs cited things
that did not exist and every implementer quietly adapted rather than
reporting it — if something in this plan is wrong or missing, say so in the
task report rather than working around it.

## Global Constraints

- Money and quantities are `Decimal` end to end with explicit `ROUND_HALF_UP`. No `float` in any money path, and **no money arithmetic that is stored or sent may be computed in TypeScript** — including percentage returns and benchmark normalisation.
- **Cash is derived by summing `cash_ledger`, never stored.** A snapshot's `cash` column is a *record of what the derivation returned that evening*, never a source the engine reads back.
- **An index is not tradeable.** It must not appear in instrument search, the order ticket, holdings, or the watchlist, and `place_order` must refuse it. The asset-class dimension is the mechanism; a guard that lives only in the UI is not a guard.
- **Order, fill and trigger events are per-user.** A socket must receive only events for portfolios its authenticated user owns. Ticks are filtered by instrument subscription; these are filtered by ownership, and conflating the two leaks one user's trading to another.
- Live data status stays honest: green only while a real-time stream delivers, amber on any fallback, red when stale, grey when the market is closed. A delayed or synthetic price must never be presented or stored as live.
- The Upstox broker token lives only in server environment variables — never sent to the browser, never logged, never in an exception message.
- Lock order is globally **portfolio → holding → order**, in every writer.
- Celery `timezone="Asia/Kolkata"` governs crontab interpretation; **every crontab in this project is written in IST**. `enable_utc` affects only message timestamps.
- Do not trigger upstream rate limiting. The Nifty ingestion is one symbol once a day; it must not be put on the per-instrument polling path.
- §4.7's invariants hold: cash never negative, `holding qty = Σ buy fills − Σ sell fills`, ledger sums to derived cash.
- Keep the implementation open to extending to other asset classes (crypto). M2d is the first time a second asset class exists, so where a dispatch is needed, add a dispatch rather than a special case.

---

## File Structure

**Backend — new**
- `backend/alembic/versions/0017_portfolio_snapshots.py` — the table.
- `backend/src/paperbull/trading/snapshots.py` — computing and writing one portfolio's snapshot. Owns the valuation, nothing else.
- `backend/src/paperbull/trading/benchmark.py` — reading the Nifty series and normalising it against a portfolio's own curve.
- `backend/src/paperbull/market_data/indices.py` — seeding the index instrument and ingesting `^NSEI` daily levels.
- `backend/src/paperbull/trading/events.py` — the per-user event channel: publishing from the engine, and the payload shapes.
- `backend/tests/alembic/test_migrations.py` — the down/up round-trip harness M2b recommended before `0017` exists.

**Backend — modified**
- `market_data/sessions.py` — `AssetClass.NSE_INDEX`, and the `sessions_for` branch for it.
- `trading/validation.py` — refuse an order on a non-equity instrument.
- `trading/models.py` — the `PortfolioSnapshot` model.
- `trading/routes.py` — `GET /portfolios/{id}/snapshots`, the `trigger_reason` filter on orders, and the asset-class exclusion in instrument search.
- `trading/orders.py`, `trading/fills.py`, `trading/triggers.py` — publish events after commit, never before.
- `market_data/ws.py` — relay the three new event types, filtered by ownership.
- `worker/celery_app.py`, `worker/tasks.py` — the snapshot and index-ingestion schedules.

**Frontend — new**
- `frontend/src/components/EquityCurve.tsx` — the chart, portfolio against benchmark.
- `frontend/src/lib/useLiveOrders.ts` — the socket hook for order/fill events.

**Frontend — modified**
- `pages/DashboardPage.tsx`, `pages/PortfolioPage.tsx` — replace the two "arrives next milestone" placeholders.
- `pages/OrdersPage.tsx` — the trigger-reason filter.
- `components/OrderTicket.tsx` — M2b's carried F1 and F2.
- `api/schema.ts`, `api/openapi.json` — regenerated.

---

## Task 1: A second asset class, and an index nobody can buy

This is first because every later task depends on the index existing, and because the guard is the milestone's one security-shaped requirement.

**Files:**
- Modify: `backend/src/paperbull/market_data/sessions.py:51-53` (`AssetClass`), `:99-102` (`sessions_for`)
- Modify: `backend/src/paperbull/trading/validation.py`
- Test: `backend/tests/market_data/test_sessions.py`, `backend/tests/trading/test_validation.py`

**Interfaces:**
- Consumes: `AssetClass.NSE_EQUITY`, `sessions_for(asset_class, session) -> MarketSessions`, `UnknownAssetClass`
- Produces: `AssetClass.NSE_INDEX = "nse_index"`; `sessions_for` returns `NseSessions` for it; `validate_order` raises `OrderRejected` for any instrument whose `asset_class != AssetClass.NSE_EQUITY`

- [ ] **Step 1: Write the failing tests**

```python
async def test_an_index_trades_on_the_same_session_as_equity(db_session) -> None:
    # The index's levels are published across the equity session, so it
    # reuses those bounds rather than declaring its own -- but it goes
    # through `sessions_for` like everything else, so a third asset class
    # (crypto, with 24/7 bounds) has a place to be added.
    sessions = await sessions_for(AssetClass.NSE_INDEX, db_session)
    equity = await sessions_for(AssetClass.NSE_EQUITY, db_session)
    assert sessions.session_bounds(date(2026, 9, 11)) == equity.session_bounds(date(2026, 9, 11))


async def test_an_order_on_an_index_is_refused(db_session) -> None:
    index = await make_instrument(db_session, symbol="NIFTY 50", asset_class=AssetClass.NSE_INDEX)
    with pytest.raises(OrderRejected, match="cannot be traded"):
        await validate_order(db_session, request=buy(index.id, qty="1"), portfolio=..., quote=...)
```

- [ ] **Step 2: Run them and watch them fail**

`uv run pytest tests/market_data/test_sessions.py tests/trading/test_validation.py -v` — the first fails with `UnknownAssetClass`, the second passes an order it should refuse.

- [ ] **Step 3: Implement**

Add `NSE_INDEX = "nse_index"` to `AssetClass`, a branch in `sessions_for` returning the same `NseSessions` the equity branch builds, and the refusal in `validate_order`. The refusal belongs in validation, not in the route: every order path goes through it, and §4.5's "not sellable" precedent puts facts about an instrument where the engine reads them.

- [ ] **Step 4: Prove the guard is load-bearing**

Delete the validation branch and confirm the second test fails. Then confirm no other path can place one: grep every `Order(` construction and check each reaches `validate_order` first. Write down what you found in the task report — if a path exists that bypasses validation, that is a finding, not a detail.

- [ ] **Step 5: Commit**

```bash
git add backend/src/paperbull/market_data/sessions.py backend/src/paperbull/trading/validation.py backend/tests/market_data/test_sessions.py backend/tests/trading/test_validation.py
git commit -m "feat(market-data): a second asset class, and an index no order can reach"
```

---

## Task 2: The migration round-trip harness, before 0017 exists

`docs/superpowers/notes/2026-10-07-m2b-deferred.md` recommends this **before the next migration is written**, because `0016` shipped a downgrade its own upgrade could not re-enter and nothing in the suite could see it. Writing the harness now means `0017` is the first migration it guards rather than the second one it would have caught.

**Files:**
- Create: `backend/tests/alembic/test_migrations.py`
- Test: itself

**Interfaces:**
- Consumes: the existing testcontainers Postgres fixture and whatever `conftest.py` exposes for a raw database URL — read `backend/tests/conftest.py` and use what is there; do not add a second container fixture.
- Produces: a test that runs `upgrade head` → `downgrade <previous>` → `upgrade head` and fails if any leg does.

- [ ] **Step 1: Write the test**

Parametrise over every revision so a new migration is covered the day it lands, rather than only the newest:

```python
@pytest.mark.parametrize("revision", all_revisions())
async def test_every_migration_can_be_downgraded_and_re_upgraded(revision, pg_url) -> None:
    """0016 passed its own upgrade and failed the one after a downgrade.

    The failure was `Key (exit_plan_id)=(1) is not present in table
    "exit_plans"` -- a downgrade that drops a table while leaving the
    column referencing it populated. Nothing in the suite ran a
    downgrade, so a migration only had to work forwards.
    """
    run_alembic("upgrade", revision, pg_url)
    seed_minimal_rows(pg_url, revision)   # a downgrade with no data cannot fail
    run_alembic("downgrade", "-1", pg_url)
    run_alembic("upgrade", revision, pg_url)
```

The seeding is what makes this a test rather than a smoke check: `0016`'s defect was invisible on an empty database. Seed the minimum that exercises the revision's own foreign keys.

- [ ] **Step 2: Run it against the current head and watch it pass**

`uv run pytest tests/alembic/test_migrations.py -v`. All revisions must pass — `0016`'s fix already landed.

- [ ] **Step 3: Prove it would have caught 0016**

Temporarily revert `0016`'s downgrade fix (the statement added in `a441d23`), run the test, and confirm it fails with the original error. Restore it. **Record the exact error in the task report** — this is the one test in the milestone whose value is entirely in what it would have caught.

- [ ] **Step 4: Commit**

```bash
git add backend/tests/alembic/test_migrations.py
git commit -m "test(db): every migration must survive a downgrade and a re-upgrade"
```

---

## Task 3: Migration 0017, portfolio_snapshots

**Files:**
- Create: `backend/alembic/versions/0017_portfolio_snapshots.py`
- Modify: `backend/src/paperbull/trading/models.py`
- Test: `backend/tests/trading/test_schema.py`

**Interfaces:**
- Produces: `PortfolioSnapshot` with `portfolio_id`, `snapshot_date`, `total_value`, `cash`, `invested`, `realised_pnl`, `unrealised_pnl`, and a **unique (portfolio_id, snapshot_date)** so a re-run replaces rather than duplicates.

- [ ] **Step 1: Write the failing test**

```python
async def test_a_portfolio_has_one_snapshot_per_day(db_session) -> None:
    portfolio = await make_portfolio(db_session)
    await db_session.execute(insert(PortfolioSnapshot).values(**snapshot_row(portfolio.id, DAY)))
    await db_session.commit()
    with pytest.raises(IntegrityError):
        await db_session.execute(insert(PortfolioSnapshot).values(**snapshot_row(portfolio.id, DAY)))
        await db_session.flush()
```

- [ ] **Step 2: Run it, watch it fail** — the table does not exist.

- [ ] **Step 3: Write the migration**

Every money column is `NUMERIC(18, 4)` — never `FLOAT`. `portfolio_id` carries `ON DELETE CASCADE`: a deleted portfolio's snapshots describe nothing. **Write the downgrade to be re-upgradeable** and let Task 2's harness prove it: drop the table and nothing else, since nothing references it.

Declare the unique constraint **in the ORM metadata as well as the migration**. M2b's note records that `exit_plans`' metadata declared neither its unique constraint nor its partial index, harmless only because the tests run real migrations.

- [ ] **Step 4: Run the test and Task 2's harness**

`uv run pytest tests/trading/test_schema.py tests/alembic/test_migrations.py -v` — the new revision must pass the round trip on its first day.

- [ ] **Step 5: Commit**

```bash
git add backend/alembic/versions/0017_portfolio_snapshots.py backend/src/paperbull/trading/models.py backend/tests/trading/test_schema.py
git commit -m "feat(db): portfolio_snapshots, one row per portfolio per trading day"
```

---

## Task 4: The Nifty 50 instrument and its daily levels

**Files:**
- Create: `backend/src/paperbull/market_data/indices.py`
- Test: `backend/tests/market_data/test_indices.py`

**Interfaces:**
- Consumes: `YFinanceAdapter.daily_candles(symbol, start, end) -> list[IntradayCandle]` (`market_data/yf/adapter.py:123`), `AssetClass.NSE_INDEX` (Task 1), `CandleDaily`
- Produces: `NIFTY50_SYMBOL = "NIFTY 50"`, `NIFTY50_YAHOO = "^NSEI"`, `async def ensure_index_instrument(session) -> Instrument`, `async def ingest_index_levels(session, adapter, *, start, end) -> int`

- [ ] **Step 1: Write the failing tests**

```python
async def test_ingesting_the_index_writes_daily_candles(db_session) -> None:
    adapter = FakeYFinance({"^NSEI": [candle(date(2026, 9, 10), close="24850.15")]})
    index = await ensure_index_instrument(db_session)
    written = await ingest_index_levels(db_session, adapter, start=..., end=...)
    assert written == 1
    stored = await db_session.scalar(select(CandleDaily.close).where(...))
    assert stored == Decimal("24850.1500")   # Decimal, not float


async def test_ingesting_twice_does_not_duplicate_a_day(db_session) -> None:
    # The job re-runs on a retry (§9.1: idempotent re-runs), so the second
    # pass must update the row rather than add one.
    ...


async def test_the_index_instrument_is_not_equity(db_session) -> None:
    index = await ensure_index_instrument(db_session)
    assert index.asset_class == AssetClass.NSE_INDEX
```

- [ ] **Step 2: Run them, watch them fail.**

- [ ] **Step 3: Implement**

`ensure_index_instrument` is an upsert on symbol, so it is safe on every job run. `ingest_index_levels` fetches one symbol and writes `candles_daily` rows with the same upsert the equity path uses — read `market_data/candles/` and reuse it rather than writing a second insert.

The index has no `isin` and no `series`; whatever those columns require, give them something honest rather than a borrowed equity value, and say in a comment why. **It must not enter the keymap**: `yahoo_symbols()` builds `SYMBOL.NS` from symbol and series (`live/keymap.py:33-40`), and the index must never reach the per-instrument polling path, both because `^NSEI` would not resolve and because that path is rate-limited.

- [ ] **Step 4: Prove the Decimal path**

Mutate the close conversion to `float` and confirm a test fails on the quantisation. Money and index levels are both `Decimal` here.

- [ ] **Step 5: Commit**

```bash
git add backend/src/paperbull/market_data/indices.py backend/tests/market_data/test_indices.py
git commit -m "feat(market-data): the Nifty 50 as an index instrument with daily levels"
```

---

## Task 5: Computing one portfolio's snapshot

**Files:**
- Create: `backend/src/paperbull/trading/snapshots.py`
- Test: `backend/tests/trading/test_snapshots.py`

**Interfaces:**
- Consumes: `ledger.balance(session, portfolio_id) -> Decimal` (`trading/ledger.py:37`) for one portfolio, and `ledger.balances(session, portfolio_ids) -> dict[int, Decimal]` (`:47`) if the job in Task 6 ends up wanting them batched; `Holding`, `CandleDaily`, `Fill`, `MarketSessions`, `Clock`
- Produces: `async def write_snapshot(session, clock, *, portfolio_id, day, sessions) -> PortfolioSnapshot | None`

- [ ] **Step 1: Write the failing tests**

The arithmetic is the whole task, so the tests state it as figures:

```python
async def test_a_snapshot_values_holdings_at_the_days_official_close(db_session) -> None:
    # 10 shares bought at 1,200, closing at 1,250: invested 12,000,
    # total_value 12,500 + cash, unrealised 500.
    ...
    assert snap.invested == Decimal("12000.0000")
    assert snap.unrealised_pnl == Decimal("500.0000")
    assert snap.total_value == snap.cash + Decimal("12500.0000")


async def test_cash_in_a_snapshot_is_the_derived_balance(db_session) -> None:
    # Not a stored figure: the snapshot records what summing `cash_ledger`
    # returned, and a probe that sums the ledger independently must agree.
    ...


async def test_a_day_with_no_close_writes_no_snapshot(db_session) -> None:
    # A holiday the scheduler fired on, or an instrument with no candle:
    # better no row than a row valued at a stale price.
    assert await write_snapshot(...) is None


async def test_writing_twice_replaces_rather_than_duplicates(db_session) -> None:
    ...
```

- [ ] **Step 2: Run them, watch them fail.**

- [ ] **Step 3: Implement**

Value each holding at that day's `CandleDaily.close` for its instrument. **Refuse rather than reach for a fallback**: if a holding has no close for the day, write no snapshot and log which instrument was missing. A snapshot valued off a stale price is worse than a gap in the curve, and §4.5's suspended-holding rule ("valued at last traded price") is about the *holdings screen*, not about a historical series — do not reuse it here.

`invested` is Σ (qty × avg_cost); `unrealised_pnl` is Σ (qty × (close − avg_cost)); `realised_pnl` comes from the same place the portfolio screen gets it — find it and reuse it rather than recomputing, so the two can never disagree.

Every figure quantises with explicit `ROUND_HALF_UP`.

- [ ] **Step 4: Mutate each figure**

Four mutations, one per column: swap `close` for `avg_cost` in the valuation, drop a holding from the sum, use `ROUND_DOWN`, and let the missing-close case fall through to a stale price. Each must fail a named test. **A green suite is not evidence** — M2b shipped four mutations that passed 705 tests.

- [ ] **Step 5: Commit**

```bash
git add backend/src/paperbull/trading/snapshots.py backend/tests/trading/test_snapshots.py
git commit -m "feat(trading): value a portfolio at the day's official close"
```

---

## Task 6: The snapshot and index-ingestion schedules

**Files:**
- Modify: `backend/src/paperbull/worker/celery_app.py`, `backend/src/paperbull/worker/tasks.py`
- Test: `backend/tests/worker/test_worker.py`

**Interfaces:**
- Consumes: `write_snapshot` (Task 5), `ingest_index_levels` (Task 4), `JobDeps`
- Produces: a `snapshot-portfolios` beat entry and an `index-levels` entry, both **IST**

- [ ] **Step 1: Write the failing tests**

```python
def test_the_snapshot_job_runs_after_the_bhavcopy() -> None:
    """18:45 IST, after the ~18:30 bhavcopy lands (spec section 3.2).

    Asserted as IST because `timezone="Asia/Kolkata"` governs crontab
    interpretation -- an M2b crontab was written as if it were UTC and
    fired 5 1/2 hours early, and no test could see it.
    """
    entry = beat_schedule["snapshot-portfolios"]["schedule"]
    assert (entry.hour, entry.minute) == ({18}, {45})
```

Then a test that the job snapshots every active portfolio, and one that it is idempotent on a second run.

- [ ] **Step 2: Run them, watch them fail.**

- [ ] **Step 3: Implement**

`crontab(minute=45, hour=18)` for snapshots, in IST. The index ingestion runs before it — the benchmark needs the day's level for the same day the snapshot covers, so schedule it earlier in the evening and have the snapshot job not depend on its success (a missing benchmark point must not cost a portfolio its snapshot).

Both jobs iterate portfolios one at a time, committing per portfolio, so one failure cannot cost the others their row — the shape `fill_at_session_open` uses, and the reason M2b gives for it.

- [ ] **Step 4: Verify the hour against Celery's own behaviour**

Do not take the schedule on trust: construct the crontab and assert what instant it next fires at, in IST. Record it in the report.

- [ ] **Step 5: Commit**

```bash
git add backend/src/paperbull/worker/celery_app.py backend/src/paperbull/worker/tasks.py backend/tests/worker/test_worker.py
git commit -m "feat(worker): snapshot every portfolio at 18:45 IST, after the bhavcopy"
```

---

## Task 7: The snapshots route, and the benchmark beside it

**Files:**
- Create: `backend/src/paperbull/trading/benchmark.py`
- Modify: `backend/src/paperbull/trading/routes.py`
- Test: `backend/tests/trading/test_benchmark.py`, `backend/tests/trading/test_routes.py`

**Interfaces:**
- Produces: `GET /portfolios/{id}/snapshots?from=&to=` returning `{ points: [{date, total_value, cash, invested, realised_pnl, unrealised_pnl}], benchmark: [{date, close, indexed}] }`
- Produces: `async def benchmark_series(session, *, start, end) -> list[BenchmarkPoint]`

- [ ] **Step 1: Write the failing tests**

The normalisation is the part worth pinning, and **it happens on the server** because it is arithmetic that gets sent:

```python
async def test_the_benchmark_is_indexed_to_the_first_point(db_session) -> None:
    # Both series start at 100 so the chart compares shapes rather than
    # a four-figure index level against a six-figure portfolio value.
    # Computed here, not in TypeScript (Global Constraints).
    points = await benchmark_series(db_session, start=..., end=...)
    assert points[0].indexed == Decimal("100.0000")
    assert points[1].indexed == Decimal("100.4000")  # 24,949 from 24,850


async def test_a_benchmark_gap_is_a_gap_not_a_zero(db_session) -> None:
    # A missing index level must not render as a crash to zero.
    ...
```

Plus a route test that another user's portfolio returns 404, matching the other portfolio routes.

- [ ] **Step 2: Run them, watch them fail.**

- [ ] **Step 3: Implement**

`benchmark_series` reads `candles_daily` for the index instrument. Indexing is `close / first_close × 100`, quantised `ROUND_HALF_UP`. A day with no level is **omitted**, and the response says so by its absence — never a zero, never a carried-forward value presented as that day's.

- [ ] **Step 4: Regenerate the API types**

`make api-types` from the repo root, then `make api-types-check`.

- [ ] **Step 5: Commit**

```bash
git add backend/src/paperbull/trading/benchmark.py backend/src/paperbull/trading/routes.py backend/tests/trading/test_benchmark.py backend/tests/trading/test_routes.py frontend/src/api/
git commit -m "feat(api): a portfolio's snapshot series, indexed against the Nifty 50"
```

---

## Task 8: Per-user order and fill events

**Files:**
- Create: `backend/src/paperbull/trading/events.py`
- Modify: `backend/src/paperbull/trading/orders.py`, `fills.py`, `triggers.py`
- Test: `backend/tests/trading/test_events.py`

**Interfaces:**
- Consumes: the `TICK_CHANNEL` pattern in `market_data/live/store.py:116-134`
- Produces: `ORDER_CHANNEL`, `async def publish_order_update(redis, *, user_id, order) -> None`, `publish_fill`, `publish_trigger_fired`

- [ ] **Step 1: Write the failing tests**

```python
async def test_an_event_carries_the_owning_user(redis_client) -> None:
    # The whole security boundary: a subscriber has to be able to tell
    # whose event this is without consulting the database.
    await publish_order_update(redis_client, user_id=7, order=order)
    assert json.loads(received)["user_id"] == 7


async def test_a_publish_failure_does_not_fail_the_order(db_session, redis_client) -> None:
    """A Redis fault after the commit must not report a placed order as failed.

    Identical to `place_order`'s watch-set `sadd` (M2b): raising does not
    deliver the event, the order is committed either way, and a trader who
    re-submits on a 500 doubles a buy.
    """
    ...
```

- [ ] **Step 2: Run them, watch them fail.**

- [ ] **Step 3: Implement**

Publish **strictly after the commit**, never before — the Redis-after-Postgres discipline `exit_plans.py` documents. Swallow `RedisError` with a warning: the event is a convenience, the order is the fact.

Payloads carry no money the client recomputes — send the server's own quantised strings, as the existing order responses do.

- [ ] **Step 4: Prove the publish is post-commit**

Inject a failure between the commit and the publish and confirm the order survives. Then delete each publish call and confirm a test fails — M2b shipped a tick hook whose entire production wiring could be deleted with a green suite.

- [ ] **Step 5: Commit**

```bash
git add backend/src/paperbull/trading/events.py backend/src/paperbull/trading/orders.py backend/src/paperbull/trading/fills.py backend/src/paperbull/trading/triggers.py backend/tests/trading/test_events.py
git commit -m "feat(trading): publish order, fill and trigger events to their owner"
```

---

## Task 9: Relaying the events to the right socket

**Files:**
- Modify: `backend/src/paperbull/market_data/ws.py`
- Test: `backend/tests/market_data/test_ws.py`

**Interfaces:**
- Consumes: `ORDER_CHANNEL` (Task 8), the existing `_authenticate` (`ws.py:209-216`) which already establishes the socket's user
- Produces: `order_update`, `fill` and `trigger_fired` frames on the existing `/ws`

- [ ] **Step 1: Write the failing tests**

The first one is the milestone's most important test:

```python
async def test_a_socket_never_receives_another_users_order(...) -> None:
    """Ticks are filtered by instrument subscription; these are filtered by
    ownership. Conflating the two leaks one user's trading to another."""
    socket = connected_as(user_id=7)
    await publish_order_update(redis, user_id=8, order=...)
    await publish_order_update(redis, user_id=7, order=...)
    assert [f["type"] for f in socket.sent] == ["order_update"]
    assert all(f["order"]["id"] != other_users_order.id for f in socket.sent)


async def test_an_order_event_needs_no_instrument_subscription(...) -> None:
    # A user watching nothing still gets their own fills.
    ...
```

- [ ] **Step 2: Run them, watch them fail.**

- [ ] **Step 3: Implement**

Subscribe to the order channel alongside the tick channel and dispatch on the frame's `user_id`. **Do not route these through `self.subscribed`** — that set is instrument ids and bounded by `MAX_QUOTE_IDS`; an order event has no instrument subscription to match.

- [ ] **Step 4: Mutate the ownership check**

Remove the `user_id` comparison and confirm the leak test fails. Then weaken it (`!=` to `is not`, or a string/int mismatch that silently never matches) and confirm something still fails — a comparison that never matches would deliver nothing and could pass a test that only checks the positive case.

- [ ] **Step 5: Commit**

```bash
git add backend/src/paperbull/market_data/ws.py backend/tests/market_data/test_ws.py
git commit -m "feat(market-data): relay order and fill events to their owner only"
```

---

## Task 10: The equity curve

**Files:**
- Create: `frontend/src/components/EquityCurve.tsx`
- Test: `frontend/src/components/EquityCurve.test.tsx`

**Interfaces:**
- Consumes: the snapshots response (Task 7), `lightweight-charts` as already used — read the existing chart component and follow it
- Produces: `<EquityCurve portfolioId={number} />`

- [ ] **Step 1: Write the failing tests**

```tsx
it("draws the portfolio and the benchmark as two series", async () => { ... });

it("renders money from the server's strings without arithmetic", async () => {
  // Global Constraints: no money arithmetic in TypeScript. The server
  // sends `indexed` already computed; this asserts the component does
  // not divide, multiply or percentage anything itself.
});

it("shows a benchmark gap as a gap", async () => { ... });

it("says so plainly when there are no snapshots yet", async () => {
  // A new portfolio has no history. An empty chart reads as broken --
  // the same reasoning the placeholder this replaces was written with.
});
```

- [ ] **Step 2: Run them, watch them fail.**

- [ ] **Step 3: Implement.** Format money with the existing `formatMoney`; do no arithmetic.

- [ ] **Step 4: Mutate** — swap the two series, drop the empty state, and confirm each fails a named test.

- [ ] **Step 5: Commit**

---

## Task 11: The placeholder comes out, and Portfolio gains the curve it never had

**Files:**
- Modify: `frontend/src/pages/DashboardPage.tsx:185-191`, `frontend/src/pages/PortfolioPage.tsx`
- Modify: `frontend/src/lib/orderCopy.ts:21`, `frontend/src/pages/DashboardPage.test.tsx:100`
- Test: `frontend/src/pages/DashboardPage.test.tsx`, `PortfolioPage.test.tsx`

**The two screens are not symmetric, and the plan originally said they were.**
Only the Dashboard carries a placeholder (`DashboardPage.tsx:185-191`, "The
equity curve and the comparison against Nifty 50 arrive with the next
milestone"). `PortfolioPage.tsx` has **no such text and no curve at all** —
the spec's Portfolio screen calls for one ("holdings with inline-editable
exit plans and days left; closed trades with realised P&L and charges;
equity curve; reset"), so that is an addition, not a replacement. Verified
by grep before writing this task.

- [ ] **Step 1: Write the failing tests** — the Dashboard renders an `EquityCurve` where the placeholder was; the Portfolio page renders one too; and the Dashboard no longer contains the phrase "next milestone".

- [ ] **Step 2: Run them, watch them fail.** The Portfolio test fails because nothing is there; the Dashboard test fails on the sentence.

- [ ] **Step 3: Replace the Dashboard placeholder and add the Portfolio curve.**

- [ ] **Step 4: Two stale comments M2b left behind, both naming this milestone**

Neither is user-visible, and both become false the moment Task 10 lands:

- `frontend/src/lib/orderCopy.ts:21` — "or the Nifty benchmark: those really do arrive in the next milestone". That file exists *because* M2b found the same sentence duplicated across surfaces that went stale together, so leaving a stale claim in it would be the exact mistake it was created to prevent.
- `frontend/src/pages/DashboardPage.test.tsx:100` — the same reasoning in a test comment.

Correct both to name what is still deferred rather than what has now shipped.

- [ ] **Step 5: Grep `frontend/src` for "next milestone"** and list in the report what remains and why each is still true. Market Mood, today's top picks and the Track record page are later milestones and their copy is correct. **M2b shipped five surfaces denying what it had just built**, which is why this step is a step and not an assumption.

- [ ] **Step 6: Commit**

---

## Task 12: Live order updates on screen

**Files:**
- Create: `frontend/src/lib/useLiveOrders.ts`
- Modify: `frontend/src/pages/OrdersPage.tsx`
- Test: `frontend/src/lib/useLiveOrders.test.ts`

**Interfaces:**
- Consumes: the socket client in `frontend/src/lib/useLiveTicks.ts` and the mock in `frontend/src/test/socketMock.ts` — follow both
- Produces: `useLiveOrders(portfolioId)`, invalidating the orders and fills queries on an event

- [ ] **Step 1: Write the failing tests** — an `order_update` invalidates the orders query; a `fill` invalidates orders, fills and holdings; an event for another portfolio invalidates nothing.
- [ ] **Step 2: Run them, watch them fail.**
- [ ] **Step 3: Implement.** Invalidate rather than patching the cache by hand: the server owns the figures, and a client-side merge would be the money arithmetic the constraints forbid.
- [ ] **Step 4: Mutate** — drop the portfolio check and confirm the third test fails.
- [ ] **Step 5: Commit**

---

## Task 13: Filter Orders by trigger reason

**Files:**
- Modify: `backend/src/paperbull/trading/routes.py`, `frontend/src/pages/OrdersPage.tsx:25`
- Test: `backend/tests/trading/test_routes.py`, `frontend/src/pages/OrdersPage.test.tsx`

**Interfaces:**
- Consumes: `trigger_reason` on `orders` (M2b), the existing `status` filter at `OrdersPage.tsx:25` — follow its shape exactly
- Produces: `GET /portfolios/{id}/orders?trigger_reason=`

- [ ] **Step 1: Write the failing tests** — filtering by `stop_loss` returns only those; an unknown value is a 422, not an empty list; the two filters compose.
- [ ] **Step 2: Run them, watch them fail.**
- [ ] **Step 3: Implement**, then `make api-types`.
- [ ] **Step 4: Mutate** — make the filter a no-op and confirm the first test fails.
- [ ] **Step 5: Commit**

---

## Task 14: M2b's carried UI findings

From `docs/superpowers/notes/2026-10-07-m2b-deferred.md`, the section "Found by the fix wave's re-review". All three are in `OrderTicket.tsx`; read that section for the measured evidence.

**Files:**
- Modify: `frontend/src/components/OrderTicket.tsx`
- Test: `frontend/src/components/OrderTicket.test.tsx`

- [ ] **Step 1: F1 — make the render consume the boolean it already computes.** The PUT gate reads `showPlanInputs` while the render re-derives the same condition; they are equivalent today, but dropping `!askKeepOrReplace` from the gate widens it past the render **with the whole suite green**. That is the shape of the defect M2b's fix wave closed. The note names the one-line fix.
- [ ] **Step 2: Pin it** — apply that mutation and confirm a test now fails.
- [ ] **Step 3: F2 — cover buy + a real holding + `fills_now`.** Dropping the `side === "sell"` clause makes a buy of 20 against a holding of 10 announce "This order sells your whole position" and hide the inputs. No live defect; nothing stops the clause disappearing.
- [ ] **Step 4: F3 — the keep/replace copy over-claims in two states**: before a quantity is typed, and on a whole-position sell that will not fill now. The gate is right; the sentence states a retention rule that does not apply yet. Fix the comment table above it too — its sell rows omit the `fills_now` condition the code checks.
- [ ] **Step 5: Commit**

---

## Task 15: Property-test the cash guards §4.7 never reached

`docs/superpowers/notes/2026-10-07-m2b-deferred.md` records a measurement
worth acting on: **deleting either `_refuse_if_it_overdraws` leaves
`tests/trading/test_invariants.py` green.** Each is pinned by a single unit
test, and the Hypothesis suite — the thing §4.7 says enforces the
invariants — reaches one of the five fill paths. "Cash never goes negative"
is the first invariant in the spec and the one with the worst consequence,
and it is the one the property suite does not actually test.

This is M2b's carried work rather than M2d's own, included because M2d adds
a reader of those figures (snapshots) and a curve that would display a
negative balance as fact.

**Files:**
- Modify: `backend/tests/trading/test_invariants.py`
- Test: itself

**Interfaces:**
- Consumes: the existing Hypothesis state machine and its action set — read it first; M2b's Ruling 40 added `SET_PLAN` and `EXIT_DATE_SWEEP` actions as a probe and found no falsifying example, so the shape to follow exists.

- [ ] **Step 1: Reproduce the gap.** Delete one `_refuse_if_it_overdraws` call and run `tests/trading/test_invariants.py`. Confirm green. Restore it, delete the other, confirm green again. **Record both results** — this is the premise, and if the suite now catches them the task is already done and should say so.

- [ ] **Step 2: Add the actions that reach them.** The buy guard needs a buy large enough to overdraw; the sell guard needs the case M2b documented — a one-share ₹2.00 position whose sale proceeds the flat ₹15.34 DP charge dwarfs, so a *sell* can overdraw. That asymmetry is why the sell guard exists and is the harder half to generate.

- [ ] **Step 3: Run with both guards deleted in turn** and confirm each now produces a falsifying example.

- [ ] **Step 4: Run 400 examples three times** with the guards restored and confirm no falsifying example, reporting the counts the run reached (M2b's probe reported ~85 plans, ~25 trigger fires, ~40 exit-date fires — a run that generates no overdraw attempt proves nothing, so report the attempts).

- [ ] **Step 5: Commit**

```bash
git add backend/tests/trading/test_invariants.py
git commit -m "test(trading): property-test the cash guards, not just their callers"
```

---

## Task 16: Browser round trip, docs and the gate

**Files:**
- Create: `frontend/e2e/equity-curve.spec.ts`
- Modify: `README.md`, `docs/superpowers/notes/2026-09-29-m2a-deferred.md`, `docs/superpowers/notes/2026-10-07-m2b-deferred.md`
- Create: `docs/superpowers/notes/2026-10-17-m2d-deferred.md`

- [ ] **Step 1: The browser round trip.** Seed two days of snapshots and index levels, then assert the Dashboard draws both series. Use `login(page)` from `e2e/helpers.ts`. **M2b's note records that both of its Playwright runs landed after midnight IST and only ever took the market-closed branch** — if this spec has an open/closed branch, measure which one it got and say so, rather than assuming.
- [ ] **Step 2: Strike what M2d closed in M2a's note.** Lines 45-46 are the last two unstruck items: `portfolio_snapshots` and the Nifty benchmark (Tasks 3-7), and the WebSocket events (Tasks 8-9). Follow the `~~...~~` plus "**Closed in M2d** (Task N)" convention already in that file. Two correctness items are still unstruck and stay so: IST as the hard-coded day boundary, and the charge path's missing asset-class dimension — **Task 1 makes the second one live rather than theoretical**, since a second asset class now exists. Say that explicitly.
- [ ] **Step 3: Strike what M2d closed in M2b's note** — F1, F2, F3 (Task 14), the migration round-trip recommendation (Task 2), and the §4.7 Hypothesis gap (Task 15). Leave the rest; several are still open.
- [ ] **Step 4: M2d's own deferred note.** Every §4.5 and §8 requirement not built, with its reason. Carry forward anything still open from M2b's note, and record the fills-now e2e branch if it is still unexercised in a browser.
- [ ] **Step 5: README** — snapshots, the benchmark, and that order and fill events are pushed live.
- [ ] **Step 6: The gate.** `make check` from the repo root (**run the legs individually — `make e2e` depends on `up`, which would touch a running dev stack**). Report: backend test count, line coverage for `paperbull.trading` and `paperbull.market_data` **separately** (both ≥ 90 %), frontend test count, e2e count. Then walk §4.5, §4.7 and §8's WebSocket line item against the code and state, item by item, whether it holds and what the evidence is. **Any §4.5 or §8 requirement that is neither implemented nor in a deferred note is a gate failure.**
- [ ] **Step 7: Commit** — `git add` named paths only, never `docs/superpowers/notes` wholesale.

---

## Definition of done

1. `make check` passes: ruff, `mypy --strict`, the backend suite with ≥ 90 % line coverage on `paperbull.trading` and `paperbull.market_data`, `tsc --noEmit`, Vitest, Playwright.
2. A snapshot is written for every active portfolio after the bhavcopy lands, valued at the day's **official close**, and a day with no close writes **no row** rather than a row off a stale price.
3. A snapshot's `cash` equals the independently derived `cash_ledger` sum. Cash is still never stored as a source of truth.
4. Re-running the snapshot job replaces the day's row rather than duplicating it.
5. The Nifty 50 exists as an instrument with `asset_class = nse_index`, its levels in `candles_daily`, and **no order can reach it** — proven by a test, not by its absence from the UI.
6. The index never enters the keymap or the per-instrument polling path.
7. The equity curve draws portfolio against benchmark, both indexed server-side, with **no money arithmetic in TypeScript**.
8. A benchmark gap renders as a gap, never as a zero or a carried-forward value.
9. **A socket receives order, fill and trigger events only for portfolios its authenticated user owns**, proven by a test that publishes another user's event and asserts nothing arrives.
10. An order event reaches its owner with no instrument subscription.
11. A Redis fault publishing an event never fails the order, and never reports a committed order as failed.
12. Orders filters by trigger reason, composing with the status filter; an unknown value is a 422.
13. Neither Dashboard nor Portfolio still says the equity curve arrives next milestone, and every remaining "next milestone" claim in the frontend is still true.
14. Every migration survives `upgrade` → `downgrade` → `upgrade` **with rows present**, `0017` included.
15. Every §4.5 and §8 requirement is either implemented or named in `2026-10-17-m2d-deferred.md`. Silence is a gate failure.
