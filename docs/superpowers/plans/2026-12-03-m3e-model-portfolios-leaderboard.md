# M3e Implementation Plan — entrant model portfolios and the Arena leaderboard

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking. The live ledger is `.superpowers/sdd/2026-12-03-m3e-model-portfolios-leaderboard/progress.md`.

> **Revised 2026-12-05 on the owner's decisions.**
> - The price-continuity repair (the first draft's "Phase A") is now its own milestone, `docs/superpowers/plans/2026-12-05-isin-successions.md`. **This plan starts only after that milestone is merged** (R-A).
> - Model portfolios launch once M3e is reviewed (R-G).
> - `mom_regime` goes fully to cash in Risk-off (R-C).
> - Of M3c's two beyond-spec champion rules, the worse-of-two drawdown gate is kept and "never traded → not champion" is reversed (R-F, Task 3).
> - **The ranking window is 2022-01-03 (owner, 2026-12-09)**, chosen on the succession milestone's clean figures; see R-D.

**Goal:** Every §5.7 entrant runs its own ₹10L model portfolio through the paper-trading engine (§4.6). Every entrant has a stored out-of-sample backtest. A champion is chosen and stored per horizon and ranking. The Track record page gains §8's Arena leaderboard: entrants ranked by CAGR after costs, with max drawdown, recovery time, cost drag, a constraint badge, the champion marker, the Default / Max-return toggle, and equity curves overlaid against Nifty 50. `mom_regime` joins as the seventh entrant.

**Architecture:**
- **`research`** gains:
  - `PointInTimeData.held`, the entrant's own book;
  - `PointInTimeData.mood()`;
  - a pure rebalance planner shared by the backtester and the live runner;
  - `mom_regime` and curve statistics;
  - the owner's amendment to `champion.py`.
- **A new `recommendations/arena/` package** (§2.2: *"`recommendations` | Strategy Arena (strategies, backtests, champions)"*) holds the entrant registry, the backtest cycle, the model-portfolio runner, live results, champion evaluation, storage and the `/arena` routes.
- **The frontend** replaces the Track record placeholder with a page whose first (and, until M3d, only) tab is the Arena leaderboard.

**Tech Stack:** Python 3.12, SQLAlchemy 2 async, Alembic, pytest + Hypothesis + testcontainers, ruff, `mypy --strict`; React 19, TanStack Query 5, lightweight-charts, Vitest + RTL, Playwright.

**Spec:** `docs/superpowers/specs/2026-09-14-paperbull-design.md`. Sections used:
- §4.6 (model portfolios, ₹10L, same engine) and §4.5 (accounting, snapshots);
- §4.3/§4.7 (reconciled fills, invariants);
- §5.4 (walk-forward, deciding metrics);
- §5.6 (`not_taken` with reason; live vs backtest kept separate);
- §5.7 in full (interface, entrants, metrics, champion rule, *"Every entrant runs its own live model portfolio (₹10L)"*, the leaderboard sentence);
- §7 (`portfolios`, `strategies`, `strategy_backtests`, `strategy_champions`);
- §8.1 Track record *"Arena leaderboard"* tab and Recommendations header;
- §8.2 (`GET arena?horizon=&ranking=&mode=`, `GET arena/strategies/{code}`);
- §9.2, §9.3, and §10's M3 row.

**Prior notes:**
- `docs/superpowers/plans/2026-12-05-isin-successions.md` and its ruling log, once merged;
- `docs/superpowers/notes/2026-11-22-m3c-rulings.md` (Rulings 4, 31, 38–54, 50, 51/53, 55–61) and `2026-11-24-m3c-deferred.md`;
- `2026-11-30-m3b-rulings.md` and `2026-12-02-m3b-deferred.md` (`mom_regime`, the wake-up herd);
- `2026-11-19-r1-measurement.md`.

---

## Global Constraints

Every task's requirements implicitly include this section.

- **Never run `make check`, `make e2e`, `make up` or `make backfill`.** Run the gate legs individually (Task 10 lists them).
- **Writes to `paperbull` are allowed; migrating it needs the owner's yes** (`CLAUDE.md`). **Applying `0023` is owner-gated (O1).** The live worker and beat mount `./backend` and reload on change, so a committed schedule entry is live at once. **No Celery Beat entry in this plan may be committed before `0023` is applied.**
- **Never touch Redis db 0 or 1, or ports 8000/5173.** Testcontainers are safe. Playwright run directly is isolated on 8001/5174, `paperbull_e2e` and Redis db 2/3.
- **Every correctness test runs on deterministic fixtures.** A figure from `paperbull` is a measurement, reported with its command and date.
- **Money is `Decimal`, `ROUND_HALF_UP`.** `research/numeric.py` is the only `Decimal`↔`float` boundary. Storing a `BacktestResult` ratio means `from_float(x, RATIO_SCALE)`, and reading it means `to_float`.
- **Lock order portfolio → holding → order.** Research never writes a row or takes a lock. Only `recommendations/arena/` and `trading/` write.
- **The clock is the injected `Clock`.** IST for trading days and every crontab.
- **No money arithmetic in TypeScript.** Every figure arrives as a string.
- **An index is not tradeable.** `nifty50_bh` gets no model portfolio (R-G).
- **An `instrument_id` is a listing, not a company** (the succession milestone's binding rule). Follow `instrument_successions`.

### The sabotage protocol

Commit first. Restore with `cp`, never `git checkout --`. `grep -c` the pattern and confirm the module imports. Name the failing test. **A sabotage may not fire: report why, never reshape a fixture until it fires.**

### How this plan specifies tests

Properties and traps, not fixtures. Literals where they are hand-computable.

---

## Pre-flight findings that bind this plan

Measured 2026-12-03/04 against `paperbull`. Every query ran inside `BEGIN READ ONLY` / `SET TRANSACTION READ ONLY`. The backtests ran through `run_simulation` in read-only transactions that were rolled back, with the scripts kept in the session scratchpad. `alembic_version` was `0021`, and the succession milestone adds `0022`.

### 1. The real-data figures are not usable until the succession milestone is merged

Splits that change ISIN cut price series in two. On 2018–2026 runs, frozen positions are 58.6 % of `nifty200_mom30`'s final equity and 75.3 % of `clenow_momentum`'s. The measurements and the repair live in `2026-12-05-isin-successions.md`. **Its Task 5 produces the clean ten-year, 2018 → and 2022 → figures this plan's ranking-window decision (R-D) waits on.**

### 2. Runtime of a real backtest: minutes, not hours

Measured on 2026-12-03, before the repair:

| entrant | window | wall time | `select` calls | queries |
|---|---|---|---|---|
| `nifty200_mom30` | 1 year | 4.3 s | 3 | 1,535 |
| `nifty200_mom30` | 10 years | 25.1 s | 21 | 9,856 |
| `clenow_momentum` (weekly, 500 names) | 1 year | 41.1 s | 53 | 53,933 |
| `clenow_momentum` | **10 years, measured, not extrapolated** | **478.4 s** (431.5 s in `select`, 0.82 s each) | 524 | 533,417 |
| `lowvol50` | 1 year | 5.9 s | — | — |
| `lowvol50` | 2018 → | 53.7 s | — | — |
| `midcap150_mom50` | 1 year | 2.3 s | — | — |
| `dual_momentum` | 1 year | 0.9 s | — | — |
| `nifty50_bh` | 1 year | 0.1 s | — | — |

A full cycle of every entrant over two windows is about 15 minutes, twice a year, and the nightly runner needs seconds. The succession milestone re-measures this on chains (its Task 5). **No caching, incremental walk-forward or compute decision is needed.**

### 3. What the shipped entrants produce on real data

The window is 2025-12-01 → 2026-12-03. Every entrant ran without error:
- `nifty200_mom30`: 30 names, weight sum 0.999990.
- `midcap150_mom50` and `lowvol50`: 50 names, weight sum 1.000000.
- `clenow_momentum`: 20 names, **0.487–0.603 invested** by design.
- `dual_momentum`: 1 ETF; its GOLDBEES fall from 146.53 to about 100 is real.
- `nifty50_bh`: scored by `score_curve`.

Universe sizes are 3,424 (2018), 3,753 (2022) and 4,759 (2026), and the top-200/250/500 bands are always full. `BELOW_ONE_SHARE` is real at ₹10L: 8 declines in `lowvol50`'s year.

### 4. The engine can hold a model portfolio but cannot fill one through the existing path

- **Schema:**
  - `portfolios.user_id` is nullable, and `ck_portfolios_owner` requires `strategy_code` for `kind = 'model'`;
  - `events.publish_*` is a no-op for `user_id is None`;
  - `get_portfolio` refuses every user, so no `/portfolios/...` route reaches a model portfolio;
  - `_snapshot_portfolios` snapshots every active portfolio;
  - §4.6/§5.7 give **₹10L**.
- **Corporate actions:** the succession milestone admits model portfolios (its S-G).
- **Filling:** `place_order` needs a `TickStore` quote and queues an after-hours market order for `fill_at_session_open` at 09:17. That sweep needs `opening_price` from `candles_1m`, or today's `CandleDaily.open`, which does not exist at 09:17. **`candles_1m` holds 8 rows in total (2 instruments, last 2026-10-28)**, and **the only after-hours market order ever placed (2026-09-30 15:52 IST) expired unfilled.** A rebalance placed as queued engine orders would never fill, and its buys would need cash its sells free.

### 5. Migrations

`0021` is applied and `0022` belongs to the succession milestone. **No migration creates `strategies`, `strategy_backtests` or `strategy_champions`** (`to_regclass` → NULL). This plan adds `0023`.

### 6. How often the mood regime flips, which decides `mom_regime`'s cadence

`market_mood_daily` is scored continuously from **2022-01-03** (no NULL after it). Changes into or out of `risk_off`:

| year | daily flips | weekly flips | monthly flips | risk-off weeks |
|---|---|---|---|---|
| 2022 | 20 | 12 | 6 | 17 |
| 2023 | 0 | 0 | 0 | 0 |
| 2024 | 8 | 6 | 2 | 6 |
| 2025 | 10 | 6 | 2 | 13 |
| 2026 | 15 | 5 | 3 | 27 |

---

## Rulings this plan makes

Each says what it costs if wrong. Task 10 copies every ruling, plus any the tasks add, into `docs/superpowers/notes/<date>-m3e-rulings.md`.

### R-A — M3e depends on the succession milestone being merged.

This plan starts only once `2026-12-05-isin-successions.md` is merged to `main` and its exit gate passed (frozen value ≤ 1 % for every M3c entrant). The runner (Task 6) re-points pending signals across a succession, using that milestone's `successor_of`. The backtest cycle (Task 5) relies on its chain reads, and every live model portfolio relies on its holding migration. **Cost if wrong:** none. Starting earlier would store contaminated figures and launch books that freeze.

### R-B — `select` sees the book through `PointInTimeData.held`, keeping §5.7's signature.

M3c Ruling 57 and the M3b note both say `select()` cannot see holdings. That makes `clenow_momentum`'s regime gate leak, and its `_held` singleton unsafe (Ruling 31). Rejected alternatives:
- **a third `select` parameter:** it departs further from §5.7 and touches every entrant;
- **a "resize only" marker on `TargetPosition`:** an unheld high-ranked name would consume risk-parity capacity that the current code gives to held names.

**Ruled:** `PointInTimeData(session, as_of, *, held: frozenset[int] | None = None)` holds the ids the entrant's own book holds after `as_of`'s fills. The backtester passes what *filled*, and the runner passes open holdings. `clenow_momentum` **raises on `None`**, drops `self._held` and becomes stateless. That closes Ruling 31. `test_known_limitation_a_refused_entry_is_bought_after_the_gate_shuts` is inverted and renamed.

**Cost if wrong:** `PointInTimeData` carries one piece of caller state. The AST fence is unaffected, and Task 1 pins the hand-off behaviourally.

### R-C — `mom_regime`: fully to cash in Risk-off (owner, 2026-12-05), a weekly cadence, and a mood read that never falls back.

- **Owner's decision:** "scaled to cash in Risk-off mood" means **weight 0**. In `risk_off`, `select` returns `[]` and the book goes to cash. Otherwise it returns `nifty200_mom30`'s selection as of the first market session of the current semiannual bucket.
- **Cadence: weekly** by default. A semiannual cadence reads the filter twice a year. A daily one liquidates 8–20 times a year. Weekly flips 0–12 times a year (Pre-flight 6). Task 2 measures weekly against monthly on clean data and keeps weekly unless monthly's cost drag is materially lower for the same protection. Weekly re-weighting of an equal-weight book is real turnover, and that is stated.
- **`PointInTimeData.mood()`** returns the `market_mood_daily` row for **exactly** `as_of`, scored, or `None`. It never returns an earlier row: in the nightly runner that would read yesterday's regime before tonight's 23:15 job and diverge from history. `None` raises `MoodUnavailable`, and there is no stub. Its windows start 2022-01-03.

**Cost if wrong:** with 27 risk-off weeks in 2026, full cash is a large share of this year's figure. The owner has accepted that reading.

### R-D — Out-of-sample, defined. **The ranking window is 2022-01-03 (owner's decision, 2026-12-09).**

> **Decided 2026-12-09.** `RANKING_WINDOW_START = 2022-01-03`. The owner chose
> it on the succession milestone's clean figures (rulings note, Task 5). All
> seven entrants, `mom_regime` included, compete on the same window. Projected
> champions on those figures: Positional → `clenow_momentum` (4.2 %, the only
> positional entrant within the 25 % drawdown), and Long-term → `lowvol50`
> (10.5 %, 14.6 % drawdown). **Cost:** the window excludes 2018's mid-cap fall
> and the 2020 crash, so drawdowns read milder than they can be. Under 2018
> onward, `lowvol50` (25.1 %) would have missed the limit and Long-term would
> have had no champion. The text below is kept as the reasoning that framed
> the choice.

No v1 entrant has a parameter fitted to data. The replicas follow published methodologies. `mom_regime`'s mood weights are fitted walk-forward by M3b, each fold effective only after its training window. So every session after an entrant's warm-up is out-of-sample, and §5.4's six-month test windows become the *cycle* at which the window extends (R-E). Two windows are stored per cycle (`strategy_backtests.window_kind`):

- **`oos`, the ranking window.** Its start is a single constant, `RANKING_WINDOW_START`. **The owner chooses it on the succession milestone's clean figures** (its Task 5):
  - **2022-01-03:** all seven entrants comparable; misses 2018's mid-cap fall and the 2020 crash;
  - **or 2018-01-01:** `mom_regime` excluded from the champion until its own window is comparable.
- **`extended`, display only:** whichever of the two the ranking window is not.

Until the owner decides, the code carries both. `make arena-champions WRITE=1` refuses while `settings.arena_ranking_window` is unset, and the dry run prints both outcomes.

**Cost if wrong:** the 2022 window can pass a strategy through the 25 % gate that its 2020 drawdown would fail. The 2018 window leaves one entrant unranked for now.

### R-E — The champion is re-evaluated twice a year on a refreshed backtest, and monthly on live results.

§5.7: *"re-evaluated after each walk-forward cycle and monthly on live results"*.
- **Cycle:** on the first session of January and July (M3b's fold boundaries), the backtest job re-runs every entrant to the latest session and evaluates (`basis = 'walk_forward'`).
- **Monthly:** on the first session of each month, live results are recomputed and the champion re-evaluated with the latest stored backtests (`basis = 'live_monthly'`).

`strategy_champions` is a history: one row per (horizon, ranking) per evaluation, `since` carried forward while the code is unchanged. A `None` champion is a NULL-code row with its reason (Ruling 60: Swing until M4). The incumbent for hysteresis is the latest row's code.

**Cost if wrong:** a backtest figure is up to six months stale between cycles. That is §5.7's own cadence, and `make arena-backtest` exists for an off-cycle refresh.

### R-F — The champion rule, amended by the owner (2026-12-05).

- **KEPT: the worse-of-two live drawdown gate** (M3c Rulings 45/52). Once ≥ 12 live months exist, the default view's gate reads the worse of backtest and live max drawdown. Its cost stands and is restated: a live drawdown never recovers, so one bad stretch removes an entrant from the default view permanently.
- **REVERSED: "never traded → not champion"** (M3c Rulings 38, 51, 53). A cash-sitter (backtest turnover 0) is **eligible**, per §5.7's literal text, so in a bear window it can beat an entrant that lost money. `has_traded` stays as a reported fact (`Champion.traded`), not a filter.
- **`nifty50_bh` stays excluded by code** (`BENCHMARK_CODES`, Ruling 50). **That exclusion is now load-bearing:** the benchmark's turnover 0 no longer keeps it out by itself, so a test must show it is excluded only by code.
- **M3c's ruling log records the opposite.** M3e's ruling log carries a superseded-by note for Rulings 38/51/53. Task 10 adds the in-place superseded-by block to `2026-11-22-m3c-rulings.md` and the M3c deferred note's item 2, as M3a's R1 carries one.

**What a champion with no picks means.**
- The Recommendations page *"shows the champion's current picks"* (§5.7), and a cash-sitting champion has none.
- **For M3d: show "The champion holds cash" (naming the strategy and since when), never an empty page or "no recommendations".**
- In M3e, the leaderboard row and the champion marker carry `holds_cash` (the champion's model portfolio has no open holding, or, before launch, its latest backtest selection was empty), and the UI says so.

**Cost if wrong:** a strategy that sat out a whole window ranks on a CAGR of 0. In a falling market that is the honest answer the owner chose.

### R-G — Live model portfolios: ₹10L each, launched when M3e is reviewed (owner, 2026-12-05), never backfilled.

- **One `kind = 'model'` portfolio per enabled, non-benchmark entrant.** There are six: `nifty200_mom30`, `midcap150_mom50`, `lowvol50`, `clenow_momentum`, `dual_momentum`, `mom_regime`. Each has `starting_capital = 1000000.00`, `user_id NULL` and an `initial` ledger entry. A partial unique index allows one active model portfolio per code.
- **Owner's decision:** the controller runs `make arena-launch WRITE=1` **as an owner-approved step once M3e's review is complete** (O5). The launch date is then recorded in the ruling log.
- **No backfill:** an engine history built after the fact is a backtest labelled live, and §5.6 forbids that.
- **The launch session is the first rebalance day**, as in the backtester's `_rebalance_bucket`.
- **`nifty50_bh` gets no model portfolio.** Its live row is the index series from the launch date. Live weighting (≥ 12 months) starts a year after launch.

**Cost if wrong:** ₹60L of virtual capital, which is cosmetic. The launch date fixes which market the first live year measures.

### R-H — How a model portfolio trades: one evening job, signal at the close, fill at the next session's daily open.

This mirrors `_Simulation.run`, because Pre-flight 4 rules out the intraday path. For each model portfolio and each unprocessed session D, in order:

1. **Fill** the signals whose `fill_date` is D, at D's `candles_daily.open`. Sells go first, then buys; within a side, ascending `instrument_id`. Fills go through the engine's own `execute_fill` under the portfolio lock, with `data_quality = RECONCILED` and the real clock's `filled_at`. Slippage, ADTV and the don't-chase test are the backtester's (`slipped_price`'s inputs, `_adtv_for`'s `as_of`), and charges are the engine's.
2. **Signal**, if D is a rebalance day: `select(D, PointInTimeData(session, D, held=open holdings))`, then the shared planner against equity at D's close (after step 1). It writes pending `model_signals` for the next session.
3. **Snapshot**, with `write_snapshot(day=D)`, an upsert that supersedes an earlier 18:45 row.
4. Record an `arena_model_runs` row and commit. There is one transaction per (portfolio, session).

**`model_signals` is §5.6's `not_taken` log**, with the six `DeclineReason`s and `held`. **A declined signal never creates an `Order`.**
- **Between signal and fill:** a split or bonus with `ex_date` in (signal_date, fill_date] rescales a pending signal (qty ÷ factor, limit × factor). A succession re-points it to the successor.
- A removal is resolved as the whole position at fill time.
- **The runner refuses a `TargetPosition` carrying target/stop/exit_date.** No shipped entrant sets one, and live exit plans for model portfolios belong to M4.

**Cost if wrong:** a model fill is never priced at the live open. It is priced at the bhavcopy's open, booked that evening and labelled reconciled.

### R-I — Schedule: 23:50 IST, a 07:15 catch-up, and the runner is ordered by data, not by clock.

- **`arena-models-2350`** runs after `market-mood-retry-2345`.
- **`arena-models-catchup-0715`** runs before `corporate-actions-daily` (07:30) and the 08:45 applier. Yesterday's session is then booked before today's corporate actions and successions land.
- **The runner catches up by construction:** each portfolio processes every session after its last `arena_model_runs` row, up to the latest session with equity candles. A due `needs_mood` entrant with no mood row stops that portfolio, retryably. The job's `trading_date` is only its `job_runs` key, so the M3b wake-up herd is harmless: a replayed tick processes what is unprocessed, and concurrent runs serialise on the portfolio lock plus the primary key.
- **`arena-backtest-semiannual`:** Jan 2 and Jul 2, 06:00 IST, idempotent on its unique key, skipping non-sessions.
- **`arena-champions-monthly`:** the 2nd, 06:30 IST.

**Cost if wrong:** a midnight-straddling run is caught at 07:15. A missing mood leaves `mom_regime` behind, visibly in `job_runs`.

### R-J — Live figures: no CAGR before twelve months; costs measured; dividends credited live only.

- **Under 12 live months:** the live view shows return since launch, unannualised, and CAGR as "—". §5.7's live weighting starts at 12 months too.
- **Live cost drag:** CAGR of the curve with every fill's charges and slippage added back, minus the curve's own CAGR. `model_signals.reference_open` gives slippage exactly, matching the backtester's gross-versus-net definition.
- **Dividends:** the engine credits them to model portfolios, and the backtester's price-only path does not. A live CAGR therefore exceeds its backtest by about the dividend yield. Within a mode the entrants compare fairly.

**Cost:** once live is weighted 50/50, high-yield books gain about a point. A backtester dividend change is deferred.

### R-K — Recovery time and curve statistics live beside `BacktestResult`.

**Departure from M3c Ruling 59** ("a new `BacktestResult` field"): `BacktestResult` is §5.4's eight metrics plus `trades`, it is constructed positionally across the suite, and the rule does not read recovery. So `research/curve_stats.py` adds `curve_statistics(curve) -> CurveStats(volatility, recovery_days, recovered, calendar_returns)`.
- **Recovery** is defined for the **maximum** drawdown: calendar days from the peak before its trough to the first close at or above that peak. If the peak is never regained, `recovered = False` and the days count to the window's end.
- **Volatility** is the annualised standard deviation of daily returns at `TRADING_DAYS_PER_YEAR`.
- **Calendar returns** are per calendar year, with partial years flagged.

**Cost if wrong:** a reader expecting trading days sees larger numbers. The unit is in the column name and the header.

### R-L — Storage.

`0023` is given in full in Task 4.
- `equity_curve` is stored inline as JSONB `[[date, "decimal-string"], …]` (§7's `equity_curve_ref` realised as the row).
- Ratios are stored as `NUMERIC(16,10)` through `from_float`, matching `champion._PLACES`.
- `strategies.horizon` stores `'benchmark'` for `nifty50_bh` (§5.7's slot), resolving the M3c deferred mismatch at the storage layer. The class keeps `LONG_TERM`.

The migration is tested on testcontainers, including the auto downgrade/upgrade. **Applying it is owner-gated (O1).**

### R-M — Where the code lives.

Everything Arena is in `recommendations/arena/` (§2.2). It may import `research`, `trading`, `sentiment` and `market_data`, and only `api/` and `worker/` import it. `coverage-domain` gains `recommendations` at 90, added to, never lowered. The `champion.py` amendment stays in `research/`.

### R-N — The Arena routes are readable by any logged-in user and expose no portfolio route.

§9.2's ownership check protects a user's own records. `/arena` serves aggregate model-portfolio figures that belong to nobody. `/portfolios/{id}` still refuses a model portfolio. **Cost if wrong:** in public mode every user sees model holdings, which is §5.7's "all outcomes are published".

---

## File Structure

| file | task | responsibility |
|---|---|---|
| `research/pit.py`, `entrants/clenow_momentum.py`, `backtest.py` (modify) | 1 | `held`; stateless clenow; `plan_rebalance`; public `rebalance_bucket` |
| `research/pit.py`, `entrants/mom_regime.py` (new) | 2 | `mood()`; `mom_regime` |
| `research/champion.py` (modify) | 3 | cash-sitters eligible; `Champion.traded` |
| `alembic/versions/0023_arena.py`; `recommendations/__init__.py`, `recommendations/arena/{__init__,models,repository}.py` (new) | 4 | storage |
| `research/curve_stats.py`; `recommendations/arena/{registry,backtests}.py` (new) | 5 | statistics; registry; the backtest cycle |
| `recommendations/arena/{launch,runner}.py` (new) | 6 | `make arena-launch`; the nightly runner |
| `recommendations/arena/{live,champions}.py` (new) | 7 | live results; champion evaluation |
| `recommendations/arena/routes.py` (new), `api/app.py` (modify) | 8 | `GET /arena`, `GET /arena/strategies/{code}` |
| `frontend/src/pages/TrackRecordPage.tsx`, `components/ArenaLeaderboard.tsx`, `components/ArenaCurves.tsx`, `api/arena.ts` (+ tests), `e2e/arena.spec.ts` | 9 | the tab |
| `worker/tasks.py`, `worker/celery_app.py`, `Makefile` (modify) | 4–7 | jobs, schedule, commands, `coverage-domain` |
| docs, skill files | 10 | ruling log, deferred note, superseded-by notes, gate |

Backend paths are under `backend/src/paperbull/` unless they start with `alembic/` (under `backend/`), `frontend/` or `Makefile`. Tests mirror the tree, with a new `tests/recommendations/`.

---

## Task 1: The book visible to `select`, a stateless `clenow_momentum`, and one rebalance planner

**Model: most capable (opus).** It changes the `Strategy` contract's data argument and extracts the rule that turns weights into orders, shared by the backtester and the live book.

**Files:**
- Modify: `backend/src/paperbull/research/pit.py`, `research/entrants/clenow_momentum.py`, `research/backtest.py`
- Test: `backend/tests/research/test_pit.py`, `test_clenow_momentum.py`, `test_backtest.py`, `test_rebalance_plan.py` (new)

**Interfaces:**
- Consumes: `_Simulation._rebalance(day, positions, equity)` (the body to extract), `_target_qty`, `_dont_chase_limit`, `_check_exit_shape`, `_Order`, `Decline`, `DeclineReason`, `FillReason`, `_rebalance_bucket`.
- Produces:
  - `PointInTimeData(session, as_of, *, held: frozenset[int] | None = None)`, with read-only `held` in `__slots__`.
  - `PlannedOrder(instrument_id, side, qty, reason, limit, reference_close, whole_position, liquidates)`.
  - `def plan_rebalance(*, day, targets, held: Mapping[int, Decimal], closes: Mapping[int, Decimal | None], equity) -> RebalancePlan(orders, declines)`. It is pure.
  - `def rebalance_bucket(day, schedule)`, the existing function renamed and exported.

**Properties:**
- **Equivalence:** `_rebalance` = `select` + `plan_rebalance`, and every existing backtest test passes unchanged. `test_r1_resize.py`'s turnover 1.0334943307 and cost drag 0.0020522604 are the oracle.
- `plan_rebalance` emits each shape with literal quantities: entry, top-up, trim, removal, no-op, `NO_SIGNAL_BAR` (`qty None`), and `BELOW_ONE_SHARE` with `held` both 0 and > 0.
- **`held` is what filled:** a spy strategy sees, on day d, the positions after d's fills.
- **Ruling 57 fixed:** the known-limitation test is inverted, asserting no entry after the gate shuts, and renamed `test_a_refused_entry_is_not_bought_after_the_gate_shuts`.
- **`clenow_momentum` with `held is None` raises.** Two calls with the same `PointInTimeData` give identical output, and `vars(instance)` is unchanged.
- Stateless entrants work with `held=None`.

**Traps:** a default of `frozenset()` instead of `None` is the silent failure (clenow with the gate shut would liquidate). `Decline.trade_date` stays the rebalance day for the two signal-time reasons. `_refuse_if_index` is async and stays in the caller.

- [ ] **Steps 1–4**, then `uv run pytest tests/research -q`.
- [ ] **Step 5: Commit**, then sabotage:

| sabotage | must fail |
|---|---|
| `held` from what `select` returned | the spy test, and the renamed Ruling 57 test |
| `held` default `frozenset()`, treated as no book | the `None`-raises test |
| a zero-target held name labelled `REMOVAL` | the BELOW_ONE_SHARE-with-held test (Ruling 23) |
| target denominator without `CASH_BUFFER` | `test_r1_resize.py`'s turnover literal |
| `NO_SIGNAL_BAR` dated on the fill day | the signal-day-decline test |

- [ ] **Step 6:** Commit. Message: why the book is passed in rather than remembered.

---

## Task 2: `PointInTimeData.mood()` and `mom_regime`

**Model: most capable (opus).** Its output includes a cadence decision made on a real-data measurement.

**Files:**
- Create: `backend/src/paperbull/research/entrants/mom_regime.py`
- Modify: `research/pit.py`
- Test: `backend/tests/research/test_pit.py`, `test_mom_regime.py` (new)

**Interfaces:**
- Consumes: `sentiment.mood.repository.mood_on_or_before(session, day) -> MarketMoodDay | None` (`trade_date`, `score NUMERIC(5,2)`, `regime`, `null_reason`), Task 1's `rebalance_bucket`, and `Nifty200Momentum30`.
- Produces:
  - `MoodReading(trade_date, score, regime)`;
  - `async def mood(self) -> MoodReading | None` (exactly `as_of`, scored, or `None`);
  - `MoodUnavailable(LookupError)`;
  - `MomRegime` (`code = "mom_regime"`, `POSITIONAL`, `WEEKLY` unless Step 5 rules otherwise) and `MOM_REGIME: Strategy`.

**Properties:**
- **`mood()` is point-in-time, behaviourally:** later rows change nothing. A row for `as_of − 1` with none for `as_of` gives `None`. **It delegates, so the AST fence cannot see it, and this test is its cover** (the M3b deferred requirement).
- A NULL-score row gives `None`.
- **Risk-off → `[]` (R-C, the owner's reading);** neutral and risk-on → the replica's selection from a `PointInTimeData` dated at the bucket's first session. A spy asserts the dated hand-off, and two weeks in one half-year return the same names.
- Missing mood raises `MoodUnavailable`.
- Weights equal `nifty200_mom30`'s for the bucket (literal).

**Traps:** never stub a mood value; fixtures write real `market_mood_daily` rows. The bucket's first session is the first market session, not 1 January.

- [ ] **Steps 1–4**, then `uv run pytest tests/research -q`.
- [ ] **Step 5 (measurement, read-only):** Run `mom_regime` weekly, `mom_regime` monthly and `nifty200_mom30` over 2022-01-03 → latest on clean data. Record CAGR, drawdown, turnover, cost drag and fills per year. Keep weekly unless monthly's cost drag is lower by more than its drawdown protection is worse, and record it as a ruling. Count candle sessions in the window with no mood row; Pre-flight 6 predicts 0.
- [ ] **Step 6: Commit**, then sabotage:

| sabotage | must fail |
|---|---|
| `mood()` without the exact-date check | the yesterday-only test |
| risk-off at half weight | the risk-off literal |
| inner selection dated at `as_of` | the same-names test |
| `MoodUnavailable` treated as neutral | the raises test |

- [ ] **Step 7:** Commit. Message: the owner's "fully to cash", and the measured cadence.

---

## Task 3: The champion rule, amended — cash-sitters are eligible

**Model: standard (sonnet).** The decision is the owner's. The task is to change one filter correctly and to prove the benchmark's exclusion still holds now that nothing incidental props it up.

**Files:**
- Modify: `backend/src/paperbull/research/champion.py` (`choose_champion`, `Champion`, `has_traded`'s and the module's docstrings)
- Test: `backend/tests/research/test_champion.py`

**Interfaces:** `Champion` gains `traded: bool` (from `has_traded` on the winner's backtest). `choose_champion`'s signature is unchanged.

**Properties:**
- **A cash-sitter wins on CAGR:** a slot holding entrant A (turnover 0, CAGR 0.0, drawdown 0.0) and B (CAGR −0.05, traded) → A is champion in both views, with `traded = False`. This is the inverse of M3c Ruling 51's test. Rename that test, and keep its old name out.
- **The benchmark is excluded by code alone:** `nifty50_bh` with turnover 0 and the best CAGR in its slot is still never champion, in either view, and cannot defend as an incumbent. Pin that the exclusion holds with `has_traded` removed from eligibility.
- **The worse-of-two drawdown gate is unchanged** (owner kept it). Its existing tests pass untouched.
- Two cash-sitters tie at 0.0 → the lower `code` wins (Ruling 48).
- A cash-sitter can defend as incumbent under hysteresis.
- `test_the_activity_criterion_holds_for_real_backtests` still holds: `has_traded` is a fact, not a filter.

**Traps:**
- **Ruling 50's `BENCHMARK_CODES` was, until now, shadowed by `has_traded`** for every path that scores the benchmark with turnover 0 (catalogue C: "a shadowed predicate"). Its sabotage would not have fired before this task. It must fire after.
- Update `champion.py`'s module docstring bullet ("An entrant must have **traded** to be champion") in place, saying it was reversed by the owner on 2026-12-05 and why. Do not delete the reasoning.

- [ ] **Steps 1–4**, then `uv run pytest tests/research/test_champion.py -q`.
- [ ] **Step 5: Commit**, then sabotage:

| sabotage | must fail |
|---|---|
| restore the `has_traded` eligibility filter | the cash-sitter-wins test |
| remove the `BENCHMARK_CODES` filter | the benchmark-excluded-by-code test. **Record that this sabotage could not fire before this task** |
| worse-of-two → backtest drawdown only | the existing worse-of-two tests |
| `traded` reads the leader rather than the winner | a fixture where the incumbent (cash) is retained over a traded leader |

- [ ] **Step 6:** Commit. Message: the owner's reversal, per §5.7's literal text, and what M3d must show.

---

## Task 4: Arena storage — migration `0023`, the `recommendations` package, ORM and repositories

**Model: cheapest tier (haiku).** It transcribes the DDL below into a migration, ORM and plain reads/upserts, with the migration round-trip as its oracle.

**Files:**
- Create: `backend/alembic/versions/0023_arena.py` (down-revision `0022`), `backend/src/paperbull/recommendations/__init__.py`, `recommendations/arena/__init__.py`, `recommendations/arena/models.py`, `recommendations/arena/repository.py`
- Modify: `Makefile` (`coverage-domain` gains `recommendations` in its `--cov` list and its loop, with its comment updated)
- Test: `backend/tests/recommendations/__init__.py`, `tests/recommendations/test_arena_repository.py`, `tests/alembic/test_migrations.py` (auto)

**The DDL (R-L):**
- `strategies(code VARCHAR(32) PK, name TEXT NOT NULL, horizon VARCHAR(16) NOT NULL CHECK (horizon IN ('swing','positional','long_term','benchmark')), rebalance VARCHAR(16) NOT NULL, description TEXT NOT NULL, is_ml BOOLEAN NOT NULL DEFAULT false, enabled BOOLEAN NOT NULL DEFAULT true, updated_at TIMESTAMPTZ NOT NULL)`
- `strategy_backtests(id BIGINT IDENTITY PK, strategy_code VARCHAR(32) NOT NULL REFERENCES strategies, window_kind VARCHAR(8) NOT NULL CHECK (window_kind IN ('oos','extended')), run_at TIMESTAMPTZ NOT NULL, data_snapshot_date DATE NOT NULL, oos_start DATE NOT NULL, oos_end DATE NOT NULL, cagr NUMERIC(16,10) NOT NULL, max_drawdown NUMERIC(16,10) NOT NULL, recovery_days INTEGER, recovered BOOLEAN NOT NULL, volatility NUMERIC(16,10) NOT NULL, sharpe NUMERIC(16,10) NOT NULL, hit_rate NUMERIC(16,10) NOT NULL, avg_win NUMERIC(16,10) NOT NULL, avg_loss NUMERIC(16,10) NOT NULL, turnover NUMERIC(16,10) NOT NULL, cost_drag NUMERIC(16,10) NOT NULL, trades INTEGER NOT NULL, final_selection_empty BOOLEAN NOT NULL, calendar_returns JSONB NOT NULL, declines JSONB NOT NULL, equity_curve JSONB NOT NULL, UNIQUE (strategy_code, window_kind, oos_start, oos_end))`
- `strategy_champions(id BIGINT IDENTITY PK, horizon VARCHAR(16) NOT NULL, ranking VARCHAR(16) NOT NULL CHECK (ranking IN ('default','max_return')), strategy_code VARCHAR(32) REFERENCES strategies, since DATE, decided_at TIMESTAMPTZ NOT NULL, basis VARCHAR(16) NOT NULL CHECK (basis IN ('walk_forward','live_monthly')), backtest_id BIGINT REFERENCES strategy_backtests, rationale JSONB NOT NULL, CHECK ((strategy_code IS NULL) = (since IS NULL)))`, plus an index on `(horizon, ranking, decided_at DESC)`
- `model_signals(id BIGINT IDENTITY PK, portfolio_id INT NOT NULL REFERENCES portfolios ON DELETE CASCADE, signal_date DATE NOT NULL, fill_date DATE NOT NULL, instrument_id INT NOT NULL REFERENCES instruments ON DELETE RESTRICT, side VARCHAR(4) NOT NULL, qty NUMERIC(18,8), whole_position BOOLEAN NOT NULL, reason VARCHAR(16) NOT NULL, weight NUMERIC(12,6), reference_close NUMERIC(14,4), dont_chase_limit NUMERIC(14,4), reference_open NUMERIC(14,4), status VARCHAR(10) NOT NULL CHECK (status IN ('pending','filled','declined')), decline_reason VARCHAR(24), held_at_decline NUMERIC(18,8), order_id BIGINT REFERENCES orders ON DELETE SET NULL, created_at TIMESTAMPTZ NOT NULL, resolved_at TIMESTAMPTZ, UNIQUE (portfolio_id, signal_date, instrument_id), CHECK ((status = 'declined') = (decline_reason IS NOT NULL)), CHECK ((status = 'filled') = (order_id IS NOT NULL)))`
- `arena_model_runs(portfolio_id INT REFERENCES portfolios ON DELETE CASCADE, session_date DATE, filled INT NOT NULL, declined INT NOT NULL, signalled INT NOT NULL, snapshot BOOLEAN NOT NULL, completed_at TIMESTAMPTZ NOT NULL, PRIMARY KEY (portfolio_id, session_date))`
- `CREATE UNIQUE INDEX uq_portfolios_active_model ON portfolios (strategy_code) WHERE kind = 'model' AND status = 'active'`

**Interfaces produced:**
- ORM classes declaring every named constraint and index.
- `RATIO_SCALE = Decimal("0.0000000001")`.
- `upsert_strategies`, `upsert_backtest`, `latest_backtests(window_kind)`, `append_champion`, `latest_champions()`, `insert_signals`, `pending_signals(portfolio_id, fill_date)`, `resolve_signal`, `last_run_session(portfolio_id)`, `record_run`.
- **Every `Decimal` in JSONB is a string.**

**Properties:**
- Every named CHECK rejects its bad row, with the name asserted.
- The partial index rejects a second **active** model portfolio and admits one after archiving.
- A ratio round-trips `from_float` → NUMERIC → `to_float` at `round(x, 10)`.
- JSONB keeps `"1000000.00"`'s trailing zeros.

**Traps:** `downgrade` drops in reverse dependency order. **Do not apply `0023` to `paperbull`** (O1).

- [ ] **Steps 1–4**, then `uv run pytest tests/recommendations tests/alembic -q`.
- [ ] **Step 5: Commit**, then sabotage:
  - drop each of the three `model_signals` CHECKs (one test each);
  - make the index non-partial (the archive-then-relaunch test);
  - serialise a curve value as a float (the trailing-zeros test).
- [ ] **Step 6:** Commit. **Stop for O1.**

---

## Task 5: Curve statistics, the entrant registry, and the backtest cycle

**Model: standard (sonnet).**

**Files:**
- Create: `backend/src/paperbull/research/curve_stats.py`, `recommendations/arena/registry.py`, `recommendations/arena/backtests.py`
- Modify: `worker/tasks.py`, `worker/celery_app.py` (`arena-backtest-semiannual`, after O1), `Makefile` (`arena-backtest [WRITE=1] [WINDOW=oos|extended|both]`, no `up`)
- Test: `backend/tests/research/test_curve_stats.py`, `tests/recommendations/test_registry.py`, `test_backtests.py`, `tests/worker/test_worker.py`

**Interfaces:**
- Consumes: `run_simulation`, `score_curve`, `BacktestRun`, `TRADING_DAYS_PER_YEAR`, `_statistics` (share, do not copy), `rates_for`, `load_series(…, keys.NIFTY_50, …)`, `BENCHMARK_CODES`, and Task 4's repository.
- Produces:
  - `CurveStats` and `curve_statistics(curve)` (R-K).
  - `ENTRANTS: tuple[EntrantSpec, ...]`, each holding `code`, `name`, `description`, `factory`, `is_benchmark` and `needs_mood`. Exactly seven codes, **constructed per run**.
  - `RANKING_WINDOW_CHOICES = {"2022": date(2022, 1, 3), "2018": date(2018, 1, 1)}`, read through `settings.arena_ranking_window` (R-D).
  - `async def run_cycle(session_factory, *, end, windows, clock, write) -> CycleReport`. Each simulation runs in its own read-only transaction, and the writes happen in another. `nifty50_bh` is scored by `score_curve`. `mom_regime` gets no 2018 row. `final_selection_empty` is recorded from the last rebalance's `select` output, for R-F's `holds_cash`.
  - `upsert_strategies` from the registry, with `'benchmark'` for `BENCHMARK_CODES`.

**Properties:**
- **Recovery literals:**
  - 100 → 80 → 100 recovers in the calendar days between the two 100s;
  - never recovered → `recovered = False`, with days counted to the end;
  - with two drawdowns, recovery follows the maximum one.
- **Volatility:** constant return → 0, and a two-return literal.
- **Calendar returns** chain from the prior year's last session. A mid-year start is flagged partial.
- **Registry:** the whole tuple of codes is asserted. A factory returns a new instance on every call.
- **`declines` JSONB** is counted by `(reason, held > 0)`.
- **Idempotent** on the unique key.
- **No INSERT inside a simulation's transaction** (a spy).
- **The crontab's next fire instant** is 06:00 IST on Jan 2 and Jul 2.

**Traps:** `nifty50_bh` is only ever the benchmark. A `float` reaches NUMERIC only through `from_float`. `--write` refuses unless `main` contains the succession milestone (check `alembic_version >= '0022'` and `instrument_successions` non-empty) and the ranking window is set.

- [ ] **Steps 1–4**, then `uv run pytest tests/research/test_curve_stats.py tests/recommendations tests/worker -q`.
- [ ] **Step 5: Commit**, then sabotage:

| sabotage | must fail |
|---|---|
| recovery from the latest drawdown | the two-drawdown test |
| recovery in trading days | the calendar-days literal |
| shared strategy instance | the new-instance test |
| declines by reason only | the held-split test |
| upsert → insert | the idempotence test |
| crontab hour as UTC | the next-fire-instant test |

- [ ] **Step 6:** Commit. Then O2.

---

## Task 6: Model portfolios — launch, and the nightly runner

**Model: most capable (opus).** It is the live-engine runner: the first code to write orders and fills for a portfolio nobody clicked.

**Files:**
- Create: `backend/src/paperbull/recommendations/arena/launch.py`, `recommendations/arena/runner.py`
- Modify: `worker/tasks.py`, `worker/celery_app.py` (`arena-models-2350`, `arena-models-catchup-0715`, after O1), `Makefile` (`arena-launch [WRITE=1]`, `arena-run [WRITE=1]`)
- Test: `backend/tests/recommendations/test_launch.py`, `test_runner.py`, `test_runner_equivalence.py`, `tests/worker/test_worker.py`

**Interfaces:**
- Consumes:
  - Task 1's `plan_rebalance`, `rebalance_bucket` and `PointInTimeData(held=…)`;
  - Task 4's repository; Task 5's `ENTRANTS`;
  - `ledger.append(kind=INITIAL)`, `ledger.balance`;
  - `fills.execute_fill(session, clock, *, order, price, data_quality, rates)` (refuses archived, suspended, index and overdraw);
  - `pricing.apply_slippage`, `slippage_fraction`, `costs.slipped_price`'s inputs, `average_daily_traded`, `charge_breakdown`, `rates_for`;
  - `snapshots.write_snapshot(session, clock, *, portfolio_id, day, sessions)`, `sessions_for(AssetClass.NSE_EQUITY, session)`;
  - `CorporateActionsService.price_factors`, and the succession milestone's `successor_of`.
- Produces: `launch_models(session, clock, *, write) -> LaunchReport` (R-G) and `run_models(session_factory, clock, *, through=None) -> RunReport` (R-H, R-I).

**Properties:**
- **Equivalence, the central one.** For a deterministic fixture strategy and window at ₹10L, the runner, session by session from launch, matches `run_simulation`:
  - its fills, fill for fill (date, instrument, side, qty, price, charges);
  - its `model_signals` declines against `BacktestRun.declines` (reason, qty, held);
  - its final `ledger.balance` against the simulation's final cash.

  Stated fixture constraints: no dividends (R-J), and no instrument sold twice in a day (`costs.py`'s DP equivalence).
- **Sells before buys:** a rebalance whose buys need its sells' proceeds fills whole. The same fixture in reverse order declines `CASH`.
- **A declined signal creates no `Order`.**
- **Every fill is `reconciled`**, at the daily open plus slippage.
- **Between signal and fill:**
  - a 1:5 split on `fill_date` rescales qty ÷ 0.2 and the limit × 0.2;
  - a succession on `fill_date` re-points the signal;
  - a removal fills the whole position as held at fill time.
- **Catch-up and idempotence:** missed sessions run in order, a re-run does nothing, and concurrent runs book each session once.
- **Retryable stops:** no candles → that portfolio stops, retryably. A due `needs_mood` entrant with no mood → that portfolio stops, and the others proceed.
- **The snapshot reflects the fills** (upsert).
- **The launch session is a rebalance day.** Launch creates ₹10L, `kind = 'model'`, `user_id NULL`, and refuses a duplicate.
- **An exit triple raises.**
- **The crontabs' next fire instants** are 23:50 and 07:15 IST.

**Traps:**
- **Do not call `place_order`.** Build the `Order` as `fire_trigger` does and call `execute_fill` under the portfolio lock.
- **Size on equity after the session's fills.** Sizing before them is the likeliest silent divergence.
- Check affordability first and record `CASH`, or `execute_fill`'s overdraw backstop turns a §5.6 decline into an exception.
- A rebalance day is a bucket change from the previous **processed** session, or a catch-up across a boundary rebalances twice.
- `publish_*` are no-ops for model portfolios. Route nothing to sockets.

- [ ] **Steps 1–4**, then `uv run pytest tests/recommendations tests/trading tests/worker -q`.
- [ ] **Step 5: Commit**, then sabotage:

| sabotage | must fail |
|---|---|
| buys before sells | the proceeds test |
| size before the session's fills | the equivalence test |
| declined signal creates an `Order` | the no-order test |
| `data_quality` LIVE | the reconciled test |
| no rescale between signal and fill | the split-on-fill-date test |
| skip the `arena_model_runs` check | the idempotence test |
| rebalance by calendar bucket of today | the catch-up-boundary test |
| launch session not a rebalance day | the launch test |
| missing mood treated as neutral | the needs-mood stop test |

- [ ] **Step 6:** Commit. **O5 (launch) waits for M3e's review (R-G).**

---

## Task 7: Live results and champion evaluation

**Model: standard (sonnet).**

**Files:**
- Create: `backend/src/paperbull/recommendations/arena/live.py`, `recommendations/arena/champions.py`
- Modify: `recommendations/arena/backtests.py` (the cycle ends by evaluating), `worker/tasks.py`, `worker/celery_app.py` (`arena-champions-monthly`, after O1), `Makefile` (`arena-champions [WRITE=1]`)
- Test: `backend/tests/recommendations/test_live.py`, `test_champions.py`, `tests/worker/test_worker.py`

**Interfaces:**
- Consumes: model portfolios' `portfolio_snapshots`, `fills.charges_total`, `model_signals.reference_open`, `score_curve`, `curve_statistics`, the amended `choose_champion` (Task 3), `Entrant`, `LIVE_WEIGHTING_MONTHS`, and Task 4's reads.
- Produces:
  - `live_result(session, portfolio_id) -> LiveResult`, holding the result, whole `live_months`, `return_since_launch`, `cost_drag` (R-J), `CurveStats` and `holds_cash`;
  - `evaluate(session, clock, *, basis, write) -> list[ChampionRow]`, one per horizon × ranking.

**Properties:**
- **`Entrant.horizon` is read from the strategy** through the registry. That closes the M3c deferred "`Entrant.horizon` is supplied by the caller" item.
- **The incumbent is the latest stored row.** `since` carries forward on the same code and resets on a change.
- **Swing → a NULL-code row** with its reason.
- **`nifty50_bh` is never champion**, even with a live row.
- **A cash-sitting champion is stored, with `rationale.traded = false` and `holds_cash = true`.**
- Live under 12 months: `rationale.live_weighted = false`.
- Live cost drag literal.
- `rationale` (all strings) holds `cagr`, `effective_drawdown`, `constraint_met`, `incumbent_retained`, `live_weighted`, `traded`, `holds_cash`, `basis` and `backtest_id`.
- **The champion job refuses `WRITE=1` while the ranking window is unset (R-D).**

**Traps:** one `Entrant` per code (`choose_champion` raises on a duplicate). `live_months` counts whole calendar months since the first snapshot, never sessions ÷ 21.

- [ ] **Steps 1–4**, then `uv run pytest tests/recommendations -q`.
- [ ] **Step 5: Commit**, then sabotage:
  - incumbent ignored → the hysteresis test fails;
  - `since` reset every time → the carry-forward test fails;
  - hard-coded horizon → the read-from-strategy test fails;
  - `live_months` in sessions ÷ 21 → the whole-months literal fails;
  - the benchmark admitted → the never-champion test fails;
  - the unset-window write allowed → the refusal test fails.
- [ ] **Step 6:** Commit. Then O3 and O4.

---

## Task 8: The Arena API

**Model: standard (sonnet).**

**Files:**
- Create: `backend/src/paperbull/recommendations/arena/routes.py`
- Modify: `api/app.py`, `frontend/src/api/schema.ts` (regenerated by `make api-types`, never hand-edited)
- Test: `backend/tests/recommendations/test_routes.py`

**Interfaces:**
- Consumes: Task 4's reads, Task 7's `live_result`, `trading/benchmark.py`'s `index_on_shared_base`/`benchmark_series`, and `api/deps.py`'s `current_session` (`Authed`).
- Produces:
  - `GET /api/v1/arena?horizon=all|swing|positional|long_term&ranking=default|max_return&mode=backtest|live` → `{mode, ranking, window: {kind, start, end}, rows, curves: {base_date, series, benchmark}, extended: {window, rows} | null}`.
    - Each row: `code`, `name`, `horizon`, `is_benchmark`, `rank` (null for the benchmark), `cagr` (null in live under 12 months), `return_since_launch`, `max_drawdown`, `recovery_days`, `recovered`, `volatility`, `sharpe`, `turnover`, `cost_drag`, `trades`, `constraint_met`, `is_champion`, `champion_since`, `holds_cash`, `live_months`.
    - **Every figure is a string.**
  - `GET /api/v1/arena/strategies/{code}` returns:
    - description, rebalance and horizon;
    - both windows' rows, with `calendar_returns` and the `declines` summary;
    - the live summary and current holdings;
    - the latest rebalance's `model_signals`, including `not_taken` with reasons.

    An unknown code gives 404.

**Properties:**
- Rows are ranked by CAGR. In the default view an over-limit entrant **is listed** with `constraint_met: false`.
- The benchmark is listed, unranked, and never champion.
- The champion marker and `holds_cash` come from `strategy_champions`, never recomputed.
- Curves share one base date, server-side.
- 401 without a session. `/portfolios/{id}` still refuses a model portfolio.
- `api-types-check` passes.

**Traps:** copy `trading/routes.py`'s Decimal-to-string pattern. A field with a default drops out of OpenAPI's `required` (M3b Task 8's finding).

- [ ] **Steps 1–4**, then `uv run pytest tests/recommendations -q && make api-types-check`.
- [ ] **Step 5: Commit**, then sabotage:
  - hide over-limit rows → the badge test fails;
  - recompute the champion in the route → the stored-marker test fails;
  - per-curve base → the shared-base test fails;
  - drop auth → the 401 test fails.
- [ ] **Step 6:** Commit.

---

## Task 9: The Track record page — the Arena leaderboard tab

**Model: standard (sonnet).**

**Files:**
- Create: `frontend/src/pages/TrackRecordPage.tsx`, `components/ArenaLeaderboard.tsx`, `components/ArenaCurves.tsx`, `api/arena.ts` (+ `.test.tsx` each), `e2e/arena.spec.ts`
- Modify: `frontend/src/App.tsx` (the `track-record` route replaces `ComingSoonPage`)

**Interfaces:** Task 8's routes and types; `formatPct`/`formatMoney`; `EquityCurve.tsx`'s gap handling; `renderWithProviders`, `mockFetch`; `equity-curve.spec.ts`'s `psql` seeding.

**The page:**
- A tab bar whose only tab is **Arena leaderboard**. M3d's tabs are absent, not stubbed.
- Default / Max-return and Backtest / Live toggles.
- The table: rank, strategy, horizon, CAGR after costs, max drawdown, recovery time, cost drag, constraint badge, and champion marker with "since". **When the champion holds cash, the marker reads "Champion — holding cash"** (R-F).
- The benchmark row is distinct.
- An extended-window disclosure labelled "not used for ranking".
- In live mode under 12 months: "Return since launch", with CAGR shown as "—".
- An overlay chart: one line per entrant plus Nifty 50, with legend toggles.

**Properties (Vitest):**
- Rows render in server order.
- The toggles change the query key.
- The badge renders from `constraint_met`, never from a client comparison with 25.
- The marker and holding-cash text render from `is_champion`/`holds_cash`.
- "—" shows under 12 months.
- U+2212 is used for negatives.

**Properties (Playwright):** seed `strategies`, two `strategy_backtests` rows and two `strategy_champions` rows (one `holds_cash`) into `paperbull_e2e`. Log in, open Track record, and see the marker and the holding-cash text. Toggle Max-return and see that view's champion.

**Traps:** confirm Playwright's setup migrates `paperbull_e2e` to `0023`. A hyphen passes a test that U+2212 should fail.

- [ ] **Steps 1–4**, then `make frontend-check` and `cd frontend && npx playwright test e2e/arena.spec.ts`.
- [ ] **Step 5: Commit**, then sabotage:
  - a client sort → the order test fails;
  - a client badge with `constraint_met: false` and `max_drawdown "0.2400"` seeded → the badge test fails;
  - a hyphen for minus → the U+2212 test fails;
  - `holds_cash` ignored → the holding-cash test fails;
  - an e2e seed mismatch → the e2e assertions fail.
- [ ] **Step 6:** Commit.

---

## Task 10: The ruling log, the deferred note, docs, and the gate

**Model: standard (sonnet).**

**Files:**
- **Create first:** `docs/superpowers/notes/<date>-m3e-rulings.md`
- Create: `docs/superpowers/notes/<date>-m3e-deferred.md`
- Modify:
  - `docs/superpowers/notes/2026-11-22-m3c-rulings.md` (a **superseded-by block in place** on Rulings 38/51/53);
  - `docs/superpowers/notes/2026-11-24-m3c-deferred.md` (item 2's superseded-by line, and item 1 marked "kept by the owner, 2026-12-05");
  - `README.md` (an "Arena leaderboard and model portfolios (M3e)" section);
  - `.claude/skills/paperbull/SKILL.md`, `references/phases.md`, `references/architecture.md`, `references/constraints.md` (the champion rule's current shape) and `references/test-discipline.md` (the shadowed `BENCHMARK_CODES` predicate is a catalogue C entry).

- [ ] **Step 1: The ruling log FIRST, from the ledger** `.superpowers/sdd/2026-12-03-m3e-model-portfolios-leaderboard/progress.md`. It is git-ignored. Include R-A to R-N with any amendment, plus every task ruling. **Enumerate them yourself and report the count.** These must be unmistakable:
  - the owner's four decisions of 2026-12-05 (R-C, R-F, R-G, R-D), each with its date;
  - **the superseded-by note:** M3c Rulings 38/51/53 ("never traded → not champion") are reversed. A cash-sitter is eligible, and M3d must show "the champion holds cash";
  - R-H: model fills are reconciled daily-open fills;
  - the launch date, once O5 runs;
  - Task 2's cadence measurement;
  - R-K's departure from Ruling 59.
- [ ] **Step 2: The deferred note**, each item with a blocker and an owner:
  - **M3d: render "The champion holds cash"** (R-F);
  - the ranking window, if still open;
  - dividends in the backtester (R-J);
  - live exit plans for model portfolios (M4);
  - `BENCHMARK_CODES` staying in `champion.py`;
  - `costs.py`'s DP statefulness.
- [ ] **Step 3: README**: what the leaderboard ranks and on which window; the commands with their dry-run defaults; when live weighting begins.
- [ ] **Step 4: The gate**, as individual legs. **Never `make check` or `make e2e`.**

```bash
cd backend && uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run pytest
make coverage-domain          # market_data, trading, research, sentiment, recommendations — each ≥ 90, no floor lowered
make api-types-check
make frontend-check
cd frontend && npx playwright test
```

- [ ] **Step 5:** Commit. Message: what the owner should run or decide next.

---

## The real-data steps

**No schedule entry is committed before O1.**

| # | after | step | command | gate |
|---|---|---|---|---|
| O1 | Task 4 | apply `0023` | `cd backend && uv run alembic upgrade head` | **owner** (migration) |
| O2 | Task 5, ranking window set | first backtest cycle | `make arena-backtest WRITE=1` (~15 min) | controller |
| O3 | Task 7 | first champion evaluation | `make arena-champions WRITE=1` | controller, once the owner has set the ranking window (R-D) |
| O4 | O3 | read the stored figures | the queries below | controller, recorded in the ledger |
| O5 | **M3e reviewed** | **launch the six model portfolios** | `make arena-launch WRITE=1` | **controller, as an owner-approved step** (R-G, owner 2026-12-05) |

```sql
SELECT strategy_code, window_kind, oos_start, oos_end, cagr, max_drawdown, recovery_days, cost_drag, trades, final_selection_empty FROM strategy_backtests ORDER BY window_kind, cagr DESC;
SELECT horizon, ranking, strategy_code, since, basis, rationale->>'traded', rationale->>'holds_cash' FROM strategy_champions ORDER BY decided_at DESC LIMIT 6;
```

---

## Decisions

**Decided by the owner, 2026-12-05:**
- Phase A became its own milestone, `2026-12-05-isin-successions.md`, and M3e depends on it (R-A).
- Model portfolios launch when M3e is reviewed, by the controller as an owner-approved step (R-G, O5).
- `mom_regime`'s "scaled to cash" means fully to cash in Risk-off (R-C).
- The worse-of-two live drawdown gate is **kept**. "Never traded → not champion" is **reversed**: a cash-sitter is eligible. `nifty50_bh` stays excluded by `BENCHMARK_CODES` (R-F, Task 3).

**Still open, the owner's:**
- **The ranking window**, 2022-01-03 or 2018-01-01 (R-D), decided on the succession milestone's clean figures. The champion write refuses until it is set.
- **Dividends** in the backtester (R-J): keep the live-only tilt, or schedule a backtester change.

Compute is **not** an owner decision: a full cycle is about 15 minutes twice a year, and the nightly runner takes seconds.

---

## Self-review against the spec

- **§4.6** *"One per Strategy Arena entrant, kind = model, ₹10L, same engine"* → Tasks 4 and 6 (R-G, R-H). `execute_fill`, charges, ledger, locks and invariants are unchanged. The fill trigger is the daily open booked that evening (Pre-flight 4). `nifty50_bh` gets none.
- **§5.7** *"the same paper-trading engine"* → Task 6's equivalence property.
- **§5.7 interface** → `select(as_of, data)` is kept, with the book carried in `data` (R-B).
- **§5.7 entrants** → `mom_regime` (Task 2). `quality50` and the `ml_*` entrants stay blocked, as M3c recorded.
- **§5.7 metrics**, including recovery time → Tasks 5 and 7 (R-K closes Ruling 59).
- **§5.7 champion rule** → Tasks 3 and 7.
  - The literal text now governs eligibility: no "must have traded" clause.
  - The owner kept the worse-of-two gate.
  - Hysteresis, live weighting and the cadence are R-E.
  - *"The Recommendations page … shows the champion's current picks"* → a cash champion is stated as holding cash, both here and for M3d.
- **§5.7 leaderboard and §8.1's Arena tab** → Tasks 8–9, with every named column.
- **§5.6** `not_taken` with reason; live and backtest separate → `model_signals`, the mode toggle, and no backfill.
- **§7** `portfolios`, `strategies`, `strategy_backtests` (every column; `equity_curve_ref` inline), `strategy_champions` → Tasks 4–7.
- **§8.2** both `arena` routes → Task 8.
- **§9.2** → R-N.
- **§9.3** → testcontainers; behavioural no-lookahead for `held` and `mood()`; Celery jobs tested through their next fire instants.
- **§10 M3** *"entrant model portfolios … Track record + Arena leaderboard"* → this plan. The rest of M3 is M3d, which reads `strategy_champions` and `model_signals` and must render a cash champion.
- **Every item M3c's and M3b's deferred notes assigned to this plan is placed:**
  - the protocol change and Ruling 57 → Task 1;
  - the stateful singleton → Tasks 1 and 5;
  - recovery time → Task 5;
  - `Entrant.live` populator and `Entrant.horizon` from the strategy → Task 7;
  - `mom_regime` with its behavioural `mood()` test → Task 2;
  - the wake-up herd → R-I;
  - the calendar leak and the corporate-action/ISIN items → the succession milestone.
