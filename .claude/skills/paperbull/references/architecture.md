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
| `instruments/` | `Instrument`, symbol-change history. `models.py` has `EQUITY_SHARES` (M3e Ruling 6b): the shared clause set for "a tradeable equity share, not a fund or DVR" — `asset_class = nse_equity`, ISIN `LIKE 'INE%'`, series not SM/ST. `market_data/breadth.py` and `research/index_universe.py` both filter through this one definition rather than restating it; `research/universe.py`'s `universe_at` takes it as an opt-in flag (`equity_shares_only=False` default) so `dual_momentum`, which deliberately trades ETFs, is unaffected. `successions.py` (ISIN successions): the rule that decides which two listings are one company (same issuer, adjacent trading sessions, same 9-character ISIN prefix — never a price move), the reviewed file (`successions_reviewed.yaml`, the only route for a cross-prefix pair or an uncovered factor), `scan`/`store`/`detect_successions`, and the service functions `research` and `trading` read through (`successor_of`, `chain_members`, `active_successions`, `successions_into`). `make successions [WRITE=1]`. |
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
| `backtest.py` | `run_backtest`, `run_simulation`, `score_curve`, `BacktestResult`, `BacktestRun`. **Imports `vectorbt` unconditionally at module scope** — see constraints.md's "Module-level heavy imports" before adding anything here to an `api/`/`worker/` startup path. |
| `curve_stats.py` (M3e) | `CurveStats(volatility, recovery_days, recovered, calendar_returns)` and `curve_statistics(curve)` — recovery from the single **deepest** drawdown's own peak (not the latest one), calendar-year returns with partial-year flags. Also a **`vectorbt`-free** `cagr`/`max_drawdown`/`sharpe` (M3e Task 8), proved equivalent to `score_curve`/`_statistics` by a dedicated test — the module Arena's API process reads instead of `backtest.py`. |
| `entrants/` | §5.7's Arena entrants, one module each. A replica's universe is a turnover-rank **band**: `universe_skip` + `universe_size` on the momentum replicas (`midcap150_mom50` is ranks 101–250). `mom_regime.py` (M3e): `nifty200_mom30`'s selection scaled fully to cash in Risk-off mood, weekly cadence, reads `PointInTimeData.mood()`/`.rewind()`. |
| `champion.py` | §5.7's champion rule as pure functions over `BacktestResult`s: `Entrant`, `Champion` (`.traded: bool`, M3e — reported, no longer gates eligibility), `choose_champion`, `BENCHMARK_CODES`. Takes results, never strategies. |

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

### `recommendations/arena/` — model portfolios and the Arena leaderboard, added by M3e

| module | responsibility |
|---|---|
| `registry.py` | `EntrantSpec(code, name, description, factory, is_benchmark, needs_mood)` and `ENTRANTS` — §5.7's six replicas plus `mom_regime`, as data. `factory` is each entrant's own **class**, never a module-level singleton, so every call (a backtest cycle, a model-portfolio run) constructs a fresh, stateless instance even for `clenow_momentum`. |
| `backtests.py` | `run_cycle(session_factory, *, end, windows, clock, write) -> CycleReport` — the semiannual backtest cycle. Two transactions per (entrant, window): a `SET TRANSACTION READ ONLY` simulation, always rolled back, then one further transaction (only if `write`) that upserts `strategies` and every `strategy_backtests` row and evaluates the champion. `nifty50_bh` is scored via `curve_stats.score_curve` over its index series, never `run_simulation`. `RANKING_WINDOW_CHOICES` (R-D) lives here. `make arena-backtest [WRITE=1] [WINDOW=oos\|extended\|both] [END=...]`. |
| `runner.py` | `run_models`/`run_next_session` — the nightly job. One transaction per (model portfolio, unprocessed session): re-point/rescale earlier signals across a succession or corporate action, fill sells then buys at the session's open through the engine's own `execute_fill` (reconciled), signal on a rebalance day via `plan_rebalance`, snapshot, record the run, commit. Stamps fills at the fill session's **09:15 IST**, not the wall clock (T6-R1) — DP and the applier's ex-date fence both read that timestamp. A due action not yet applied, or a missing mood, stops only that portfolio, retryably; a catch-up crossing an already-applied action is `ArenaNeedsReplay`, non-retryable (T6-R14 — no replay tool exists; archive and relaunch is the only recovery). |
| `launch.py` | `launch_models`/`preview_first_rebalance` — creates the six ₹10L `kind='model'` portfolios (none for `nifty50_bh`), refusing a duplicate (the partial unique index on `portfolios`, migration `0023`). `make arena-launch [WRITE=1]`, owner-gated (O5). |
| `live.py` | Re-exports `live_data.py`/`live_stats.py`'s names at their pre-split path (Task 8's vectorbt split) for backward compatibility; the live-results orchestration Task 7 built (`live_result`, `live_results`, `benchmark_live`, `live_declines`). |
| `live_data.py` (M3e Task 8) | The pure DB-querying half of `live.py`, hoisted unchanged so the API process can import it without `vectorbt`: `whole_months`, `paisa`, `return_since`, `launch_date`, `booked_curve`, `cost_by_day`, `cumulative_costs`, `holds_cash`, `active_model_portfolios`, `gross_curve`. Since Task 11 it also holds a model portfolio's **reach** — `listing_on`, `open_holdings`, `touched` (`held \| traded`, the one definition the runner's guards and the sweep share), `first_unbooked_sessions` and `hold_backs` (the 08:45 sweep's `hold_back`) — so the 08:45 job never imports the runner. |
| `live_stats.py` (M3e Task 8) | A **`vectorbt`-free** scorer (`LiveRowStats`, `live_row_stats`, `benchmark_row_stats`) over `research/curve_stats.py`'s figures, proved equivalent to `live.py`'s real, `vectorbt`-backed `live_result`/`benchmark_live` — cost drag included — on identical books. |
| `champions.py` | `evaluate(session, clock, *, basis, write, ...) -> list[ChampionRow]` — the champion evaluation, called from both the semiannual cycle's end-of-write step and the monthly job. Refuses `write=True` while `settings.arena_ranking_window` is unset (R-D). `make arena-champions [WRITE=1] [BASIS=walk_forward\|live_monthly]`. |
| `models.py`, `repository.py` | ORM (`Strategy`, `StrategyBacktest`, `StrategyChampion`, `ModelSignal`, `ArenaModelRun` — migration `0023`) and plain reads/upserts. With `live_data.py`, `live_stats.py` and `routes.py`, the modules in this package that do **not** import `research.backtest` (measured with `vectorbt` blocked, 2026-12-13), which is why the API router and the 08:45 job can use them directly; `RATIO_SCALE = Decimal("0.0000000001")`, matching `research/champion.py`'s `_PLACES`. |
| `routes.py` | `GET /arena` (`horizon=`, `ranking=`, `mode=backtest\|live`) and `GET /arena/strategies/{code}`. Every ratio is `Ratio`-typed (`Annotated[Decimal, PlainSerializer(...)]`), never a bare `Decimal` — Pydantic's default encoding drops to scientific notation below `RATIO_SCALE`'s precision (`"0E-10"`), which a real, genuinely-zero `turnover`/`cost_drag` hits. Readable by any logged-in user, no ownership check (R-N) — aggregate figures belong to nobody, and `/portfolios/{id}` still refuses a model portfolio. |

**Why this package needs its own vectorbt discipline.** `research/champion.py`
and most of this package's own modules reach `research.backtest` (which
`import vectorbt`s unconditionally at module scope) within a hop or two —
see constraints.md's "Module-level heavy imports." Five modules here
don't: `models.py`, `repository.py`, `live_data.py`, `live_stats.py` and
`routes.py`. The router and the 08:45 corporate-actions job build on those
directly rather than importing the rest of the package at load time;
`registry`, `live`, `champions`, `backtests`, `launch` and `runner` need
`vectorbt` and are imported only inside flag-gated job bodies.

**Why `recommendations/arena/` is under `recommendations/`, not its own top-level package:** §2.2 names `recommendations/` as the package for Arena *and* for M3d's recommendation engine, which will sit beside it as a sibling sub-package. It may import `research`, `trading`, `sentiment` and `market_data`; only `api/` and `worker/` import it (R-M).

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

**The Arena leaderboard (M3e), at `/track-record`:** `pages/TrackRecordPage.tsx`
owns the one query (`["arena", ranking, mode]`) and the Default/Max-return
and Backtest/Live toggles; `components/ArenaLeaderboard.tsx` is the flat
table (rank, strategy, horizon, CAGR, drawdown, recovery, cost drag, the
constraint badge, the champion marker — every one read from the server's
own fields, never recomputed client-side); `components/ArenaCurves.tsx` is
the `lightweight-charts` equity-curve overlay, indexed to the server's own
shared base date. `api/arena.ts` is the typed client. Ratio fields
(`cagr`/`max_drawdown`/`cost_drag`/`return_since_launch`) render as
percentages via `lib/money.ts`'s `formatPctFromFraction` — a pure string
decimal-shift over the `Ratio` type's fixed 10-fractional-digit scale,
never `Number()`/float (T9-R1, superseded in the Task 9 review's fix
round). `sharpe`/`turnover` are not percentages and stay on `formatRatio`.
