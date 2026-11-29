# Architecture: where things live

Verified 2026-11-22. Stack: Python 3.12 · uv · FastAPI · SQLAlchemy 2 async · Alembic · PostgreSQL + TimescaleDB · Redis · Celery + Beat (IST crontabs) · pytest + Hypothesis + testcontainers · ruff · `mypy --strict`. Frontend: React 19 · Vite · TS strict · TanStack Query 5 · Tailwind 4 · lightweight-charts · Vitest + RTL · Playwright.

---

## Backend packages — `backend/src/paperbull/`

| package | responsibility |
|---|---|
| `platform/` | Cross-cutting infrastructure. `platform/jobs/runner.py` holds `run_job`, the idempotent job wrapper every scheduled task goes through. |
| `accounts/` | Auth and users. |
| `api/` | FastAPI app and routes. OpenAPI is exported to the frontend — see "API types" below. |
| `market_data/` | Everything about prices and reference data. Sub-packages below. |
| `trading/` | **The live paper-trading engine.** Locked, transactional, user-facing. |
| `research/` | **Backtesting and strategies.** Read-only, batch, allowed to be slow. |
| `worker/` | Celery tasks and the Beat schedule (IST crontabs). |

### `market_data/`

| module | responsibility |
|---|---|
| `calendar/` | Trading calendar and holidays. |
| `candles/` | `candles_daily`, `candles_1m`, and `queries.py` — `Candle`, `apply_price_factors`, `average_daily_traded`. |
| `corporate_actions/` | Actions and `price_factors`. **Read its docstring before touching prices** — the factor is a reciprocal. |
| `instruments/` | `Instrument`, symbol-change history. |
| `series/` | `market_series` — index levels, India VIX, FII/DII flows, PCR, global cues. `keys.py` holds the canonical series keys. `repository.py` has `upsert_points` (an authoritative source, which overwrites) and `insert_missing_points` (a gap-filler, which never overwrites). |
| `flow_history.py` | FII/DII history from Trendlyne's dated pages, insert-only with `source="trendlyne"`. It is both the one-off backfill (`make flow-history [START=… END=…] [WRITE=1]`) and the weekly gap-fill job `flow_gap_fill` (Saturday 10:30 IST), which refuses to write if Trendlyne and NSE stop agreeing. |
| `nse/` | NSE adapters: `urls.py`, `http.py`, `parsers.py`. |
| `upstox/`, `yf/`, `sources/`, `live/` | Broker and fallback adapters, the source router, the live streamer and `ReplaySource`. |
| `backfill.py` | `run_backfill` — the per-day historical driver. |
| `jobs.py` | The ingest jobs Beat and the backfill both call. |

### `trading/` — the live engine

Orders, fills, charges, exit plans, triggers, the cash ledger, snapshots, benchmark, watchlist, corporate-action application. Key files a researcher ends up reading: `charges.py` (`charge_breakdown`), `pricing.py` (`apply_slippage`, `align_to_tick`), `fills.py` (the quantization order the backtester must match), `enums.py` (`PortfolioKind`, `OrderSide`, `TriggerReason`), `sweeps.py` (scheduled trigger sweeps).

### `research/` — added by M3a, extended by M3c

| module | responsibility |
|---|---|
| `numeric.py` | **The only `Decimal`↔`float` boundary.** `to_float`, `from_float`, and the scale constants. |
| `universe.py` | `universe_at(session, as_of)` — the survivorship-free, point-in-time tradeable universe. Excludes indices. |
| `index_universe.py` | `index_universe_at(...)` — point-in-time reconstruction of an index's membership, ranked by mean turnover over the **market's** last `lookback_days` sessions (the distinct `candles_daily.trade_date`s ≤ `as_of`), so a name that stopped trading drops out. One grouped query, not one per member. Does **not** use `average_daily_traded`, which the live engine shares. A declared approximation; see [phases.md](phases.md). |
| `pit.py` | `PointInTimeData` — the lookahead-safe accessor. `candles`, `candles_since`, `universe`, `index_universe`, `index_series`, all `async`, all fenced at `as_of`. |
| `strategy.py` | §5.7's `Strategy` Protocol, `TargetPosition`, `Horizon`, `RebalanceSchedule`. Types only. |
| `factors.py` | Scoring primitives the entrants share: `level_return` (the single return body, over bare levels — `dual_momentum` scores index series with it), `total_return` (delegates to it, over candles), `realised_volatility`, `risk_adjusted_momentum`, `regression_slope_r2`, `average_true_range`. |
| `costs.py` | Bridges the engine's own `charge_breakdown` into a per-trade cost. **No rate tables of its own.** |
| `backtest.py` | `run_backtest`, `run_simulation`, `score_curve`, `BacktestResult`, `BacktestRun`. |
| `entrants/` | §5.7's Arena entrants, one module each. A replica's universe is a turnover-rank **band**: `universe_skip` + `universe_size` on the momentum replicas (`midcap150_mom50` is ranks 101–250). |
| `champion.py` | §5.7's champion rule as pure functions over `BacktestResult`s: `Entrant`, `Champion`, `choose_champion`, `BENCHMARK_CODES`. Takes results, never strategies. |

**Why `research/` is a separate package from `trading/`:** `trading/` is the live engine — locked, transactional, user-facing. Research is read-only and batch. Keeping them apart is also what lets `costs.py` *import* the engine's charge rules **without the engine ever importing research**. That one-way edge is load-bearing; do not invert it.

---

## Two invariants that are easy to break

**1. An entrant reads data only through `PointInTimeData`.** It must never hold a raw `AsyncSession`. The reason is specific: `pit.py`'s lookahead guarantee is enforced by an **AST test that inspects `pit.py`'s own source**, so a query living in an entrant module is invisible to it. If an entrant needs a new kind of read, **add an accessor to `PointInTimeData`** — `index_universe` was added for exactly this reason.

That AST fence has a stated limit worth knowing: **a method issuing no `select(...)` of its own is invisible to the walk by construction.** `universe()` and `index_universe()` both delegate, so neither can ever be reported by it. Their point-in-time-ness is real but proven *behaviourally*, by their own tests. A third delegating accessor added without its own behavioural test would be covered by **nothing**, and the fence's silence would not say so.

**2. The backtester's cost model is the engine's own.** `costs.py` imports `charge_breakdown`, `apply_slippage` and `slippage_fraction` rather than restating rates, and reproduces `fills.py`'s quantization order exactly — **price to 4dp first, then turnover to 2dp**. A caller that multiplies a raw price by quantity and quantizes once at the end gets a different turnover and therefore a different charge.

One known divergence, documented rather than fixed: the engine's depository charge is **stateful** (first sell of the day), while `costs.py` rules `dp_applies = (side == SELL)` — exact only while no instrument sells twice in one day. Fixing it properly means making that rule stateful, which is `costs.py`'s own decision to make.

---

## Database

Migrations in `backend/alembic/versions/`, numbered. **Read the migration, not a docstring, for a column's real type** — see [constraints.md](constraints.md) for the one that cost four reviews.

---

## API types

The backend exports OpenAPI and the frontend generates TypeScript from it:

```bash
make api-types          # regenerate
make api-types-check    # fail if the committed output is stale
```

Generated into `frontend/src/api/schema.ts`. Never hand-edit it.

---

## Frontend — `frontend/src/`

`api/` (generated schema and client) · `auth/` · `components/` · `layout/` · `lib/` · `pages/` · `portfolio/` · `test/`. Tests are Vitest + RTL beside the code; Playwright specs live in `frontend/e2e/`.
