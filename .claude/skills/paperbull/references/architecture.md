# Architecture: where things live

Verified 2026-12-08. Stack: Python 3.12 · uv · FastAPI · SQLAlchemy 2 async · Alembic · PostgreSQL + TimescaleDB · Redis · Celery + Beat (IST crontabs) · pytest + Hypothesis + testcontainers · ruff · `mypy --strict`. Frontend: React 19 · Vite · TS strict · TanStack Query 5 · Tailwind 4 · lightweight-charts · Vitest + RTL · Playwright.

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
| `sentiment/` | **The Market Mood Score** (M3b). Consumes `market_data`, never the reverse. Sub-package below. |
| `worker/` | Celery tasks and the Beat schedule (IST crontabs). |

### `market_data/`

| module | responsibility |
|---|---|
| `calendar/` | Trading calendar and holidays. |
| `candles/` | `candles_daily`, `candles_1m`, and `queries.py` — `Candle`, `apply_price_factors`, `average_daily_traded`. |
| `corporate_actions/` | Actions and `price_factors`. **Read its docstring before touching prices** — the factor is a reciprocal. `service.py`'s `link_instruments` runs three passes: exact ISIN match; a succession-aware re-link to the chain member a holder actually held on the ex-date (ISIN successions, gated `successions_live`); a third pass linking an orphaned ETF/SME action by issuer prefix, symbol and session (gated `extended_actions_live`). `history.py` (ISIN successions Task 3b): ingests NSE's `mf` (ETF) and `sme` corporate-action feeds, which the nightly sync never fetched before. `make corporate-actions-history [WRITE=1]`. |
| `instruments/` | `Instrument`, symbol-change history. `successions.py` (ISIN successions): the rule that decides which two listings are one company (same issuer, adjacent trading sessions, same 9-character ISIN prefix — never a price move), the reviewed file (`successions_reviewed.yaml`, the only route for a cross-prefix pair or an uncovered factor), `scan`/`store`/`detect_successions`, and the service functions `research` and `trading` read through (`successor_of`, `chain_members`, `active_successions`, `successions_into`). `make successions [WRITE=1]`. |
| `series/` | `market_series` — index levels, India VIX, FII/DII flows, PCR, global cues. `keys.py` holds the canonical series keys. `repository.py` has `upsert_points` (an authoritative source, which overwrites) and `insert_missing_points` (a gap-filler, which never overwrites). |
| `flow_history.py` | FII/DII history from Trendlyne's dated pages, insert-only with `source="trendlyne"`. It is both the one-off backfill (`make flow-history [START=… END=…] [WRITE=1]`) and the weekly gap-fill job `flow_gap_fill` (Saturday 10:30 IST), which refuses to write if Trendlyne and NSE stop agreeing. |
| `breadth.py` (M3b) | Market breadth for the mood score (Ruling R-H): advance/decline fraction, % above the 50-/200-DMA, new-highs-minus-lows. Computes from `candles_daily` and writes into `market_series` under `breadth:*` keys (`source="computed"`; a recompute is authoritative). Compares **PIT-normalised** closes (`y_d = close_d / C(d)`, `C(d)` the product of split/bonus `price_factor`s with `ex_date <= d`), never the raw `prev_close` column, because 264 of 268 split/bonus ex-dates carry an unadjusted `prev_close` that would score every split as a decline. |
| `pcr_history.py` (M3b) | One-off backfill for `pcr:nifty` before 2024-01-01 (`FO_UDIFF_FROM`), reading NSE's legacy F&O archive through Task 1's `parse_fo_pcr_legacy`/`fo_bhavcopy_legacy_url`. Insert-only (`insert_missing_points`, Ruling R-N) — never replaces a row the nightly UDiFF job wrote. `make pcr-history [START=… END=…] [WRITE=1]`. |
| `global_history.py` (M3b) | One-off backfill for `global:*` (S&P 500, Nasdaq, USD/INR, Brent, US 10Y) from `yfinance`, back to 2016-11. Upserts (Ruling R-O) — a settled bar replaces the nightly sync's partial snapshot from the same source, which also fixes the in-progress-bar defect the backfill found in that nightly job. Owns the per-ticker close-instant table (`bar_closed_before`) that `sentiment/mood/features.py` aligns every global cue against. `make global-history [START=… END=…] [WRITE=1]`. |
| `nse/` | NSE adapters: `urls.py`, `http.py`, `parsers.py`. |
| `upstox/`, `yf/`, `sources/`, `live/` | Broker and fallback adapters, the source router, the live streamer and `ReplaySource`. |
| `backfill.py` | `run_backfill` — the per-day historical driver. |
| `jobs.py` | The ingest jobs Beat and the backfill both call. |

### `trading/` — the live engine

Orders, fills, charges, exit plans, triggers, the cash ledger, snapshots, benchmark, watchlist, corporate-action application. Key files a researcher ends up reading: `charges.py` (`charge_breakdown`), `pricing.py` (`apply_slippage`, `align_to_tick`), `fills.py` (the quantization order the backtester must match), `enums.py` (`PortfolioKind`, `OrderSide`, `TriggerReason`), `sweeps.py` (scheduled trigger sweeps).

**ISIN successions** extended `corporate_actions.py` with `apply_due_successions`/`migrate_portfolio`/`dry_run_successions`: every portfolio (user or model, active or archived) holding a superseded instrument is migrated to its successor in place — quantity and cost rescaled by the switch's factor when one applies, pending orders cancelled, a consolidation's fraction paid as cash in lieu, watchlist entries moved. `validation.py` refuses a new order on a superseded listing. `_candidate_portfolios` no longer filters `kind = user` — this is also what admits model portfolios to the corporate-action applier generally, ahead of M3e.

### `research/` — added by M3a, extended by M3c

| module | responsibility |
|---|---|
| `numeric.py` | **The only `Decimal`↔`float` boundary.** `to_float`, `from_float`, and the scale constants. |
| `universe.py` | `universe_at(session, as_of)` — the survivorship-free, point-in-time tradeable universe. Excludes indices. |
| `index_universe.py` | `index_universe_at(...)` — point-in-time reconstruction of an index's membership, ranked by mean turnover over the **market's** last `lookback_days` sessions (the distinct `candles_daily.trade_date`s ≤ `as_of`), so a name that stopped trading drops out. One grouped query, not one per member. Does **not** use `average_daily_traded`, which the live engine shares. A declared approximation; see [phases.md](phases.md). |
| `pit.py` | `PointInTimeData` — the lookahead-safe accessor. `candles`, `candles_since`, `universe`, `index_universe`, `index_series`, all `async`, all fenced at `as_of`. Since ISIN successions, `candles`/`candles_since` stitch a chain's members (predecessor then successor) into one adjusted series, and `listing(isin)` resolves an ISIN to whichever chain member is trading at `as_of` — the one accessor that is deliberately hindsight-identity-only (never a price), because resolving "which listing did this ISIN mean" needs the reviewed file's later knowledge. |
| `chains.py` (ISIN successions) | `chain_at(session, instrument_id, as_of)` and `canonical_ids(session, ids, *, end)` — every accessor in `research` reads a succession chain through here, never `instrument_successions` directly (§2.2). Fenced at `effective_date <= as_of`; `chain_at` delegates so the AST lookahead fence in `pit.py` cannot see it, and its docstring names the one behavioural (Hypothesis) test that is its only cover. The backtester names a position by the chain's **head as of `end`** — a fact known only at the simulation's own `end`-dated price path, never fed back into a strategy. |
| `strategy.py` | §5.7's `Strategy` Protocol, `TargetPosition`, `Horizon`, `RebalanceSchedule`. Types only. |
| `factors.py` | Scoring primitives the entrants share: `level_return` (the single return body, over bare levels — `dual_momentum` scores index series with it), `total_return` (delegates to it, over candles), `realised_volatility`, `risk_adjusted_momentum`, `regression_slope_r2`, `average_true_range`. |
| `costs.py` | Bridges the engine's own `charge_breakdown` into a per-trade cost. **No rate tables of its own.** |
| `backtest.py` | `run_backtest`, `run_simulation`, `score_curve`, `BacktestResult`, `BacktestRun`. |
| `entrants/` | §5.7's Arena entrants, one module each. A replica's universe is a turnover-rank **band**: `universe_skip` + `universe_size` on the momentum replicas (`midcap150_mom50` is ranks 101–250). |
| `champion.py` | §5.7's champion rule as pure functions over `BacktestResult`s: `Entrant`, `Champion`, `choose_champion`, `BENCHMARK_CODES`. Takes results, never strategies. |

**Why `research/` is a separate package from `trading/`:** `trading/` is the live engine — locked, transactional, user-facing. Research is read-only and batch. Keeping them apart is also what lets `costs.py` *import* the engine's charge rules **without the engine ever importing research**. That one-way edge is load-bearing; do not invert it.

### `sentiment/` — the Market Mood Score, added by M3b

| module | responsibility |
|---|---|
| `mood/components.py` | The **closed** registry of 17 components (Ruling R-G): `key`, `label` pairs in a fixed `COMPONENTS` tuple, asserted whole in tests (a count would miss a dropped or substituted key). Macro news sentiment (M5) and sector mood (M4) are deliberately not in it — adding an 18th is a new method, a full refit, never an append. |
| `mood/features.py` | The sessions spine (`index:nifty_50`'s trade dates) and `assemble()`, which builds every component's per-session value or `None`. Owns the global-cue alignment call (`bar_closed_before`, from `market_data/global_history.py` — one definition, never re-derived). |
| `mood/percentiles.py` | `rolling_percentiles` — the causal, mid-rank percentile over the last 756 *non-missing* observations (Ruling R-B), never a future point. |
| `mood/fit.py` | The walk-forward fit (Ruling R-A, as amended): `walk_forward`, `fit_fold`, `FoldWeights`, `compose_fold`/`composite`, `COVERAGE_FLOOR`, `adjusted_percentile`. **The single composition core** — `score.py` imports from here rather than re-deriving the renormalised weighted mean or the sign flip. Target is negated forward-21-session realised volatility of `index:nifty_50`, fit on half-year folds (expanding window, embargo = label horizon). |
| `mood/score.py` | `compose`, `Regime`, `regime_of` — quantizes the composite to 2dp `ROUND_HALF_UP` *then* labels the regime (`< 35` risk_off, `35–65` neutral, `> 65` risk_on; Ruling R-M), and computes each component's signed contribution. |
| `mood/models.py`, `mood/repository.py` | ORM and storage for `mood_weights`/`market_mood_daily` (migration `0021`). `upsert_weights`/`upsert_days` take an injected `Clock`, chunk writes at 1,000 rows, and serialise every `Decimal` to a JSON string, never a float. |
| `mood/service.py` | `compute_mood` — the one orchestration both the nightly job and the history command call. Loads series through a bound `through`, computes breadth only over the window being written, refits every fold fresh in memory, composes, and writes. A **stored fold is a point-in-time record** (RULING 13): the nightly path (`refit=False`) scores with whatever is already stored and reports a disagreeing fresh refit as `stale_folds` rather than silently overwriting it; only an explicit refit (`refit=True`, the history command) rewrites a fold. |
| `mood/jobs.py` | `market_mood_sync`, the nightly job (R-K: 23:15 IST, retried 23:45). Fails retryably until the day's Nifty close and candles exist, and catches up to 30 missed sessions with the stored folds (RULING 15). |
| `mood/history.py` | `make mood-history [START=…] [END=…] [WRITE=1] [REFIT=1]`. With no START it refits every fold and rescores every day; with a START it rescores from there using the **stored** folds and never rewrites one (RULING 16); `REFIT=1` refuses a START. A dry run (no `WRITE`) opens its own `SET TRANSACTION READ ONLY`. |
| `routes.py` | `GET /market/mood` (moved here from `market_data/live_routes.py`, Ruling R-J, so `market_data` never imports `sentiment`). Same tile shape as before, plus a required-nullable `score` block. |

**Why `sentiment` is its own package:** §2.2 assigns the market mood score to it by name. It consumes `market_data` (series, breadth) and is in turn consumed by `api/`; nothing in `market_data` or `trading` imports it. `coverage-domain` added it as a fourth package at the same 90% floor rather than lowering the gate to admit it.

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
