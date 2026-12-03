# M3e Implementation Plan — entrant model portfolios and the Arena leaderboard

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking. The live ledger is `.superpowers/sdd/2026-12-03-m3e-model-portfolios-leaderboard/progress.md`.

**Goal:** Every §5.7 entrant runs its own ₹10L model portfolio through the paper-trading engine (§4.6). Every entrant has a stored out-of-sample backtest. A champion is chosen and stored per horizon and ranking. The Track record page gains §8's Arena leaderboard: entrants ranked by CAGR after costs, with max drawdown, recovery time, cost drag, a constraint badge, the champion marker, the Default / Max-return toggle, and equity curves overlaid against Nifty 50. `mom_regime` joins as the seventh entrant.

**Why this plan has two phases.** The pre-flight found that **no multi-year figure the backtester produces on real data is usable yet** (Pre-flight 1). A face-value split usually gives a company a new ISIN, and `instruments` is keyed by ISIN, so the price series is cut in two at the split. A held position freezes forever at its pre-split close. Measured on a 2018–2026 run, frozen positions are **58.6 % of `nifty200_mom30`'s final equity and 75.3 % of `clenow_momentum`'s.** The live engine has the same defect: a holding would sit on an instrument that stops printing. So **Phase A (Tasks 1–3) repairs price continuity across ISIN changes**. **Phase B (Tasks 4–12) is the Arena**, and it may not store a figure until Phase A's exit measurement passes (Ruling R-A).

**Architecture:**
- **`market_data`** (owns instruments and corporate actions) gains `instrument_successions` (old ISIN → new ISIN) and a corporate-action linker that follows them.
- **`trading`** migrates holdings across a succession, and admits model portfolios to the corporate-action applier.
- **`research`** reads a stitched, adjusted price series across each succession chain. It also gains `PointInTimeData.held` (the entrant's own book), `PointInTimeData.mood()`, a pure rebalance planner shared by the backtester and the live runner, `mom_regime`, and curve statistics.
- **A new `recommendations/arena/` package** (§2.2: *"`recommendations` | Strategy Arena (strategies, backtests, champions)"*) holds the entrant registry, the backtest cycle, the model-portfolio runner, champion evaluation, storage and the `/arena` routes.
- **The frontend** replaces the Track record placeholder with a page whose first (and, until M3d, only) tab is the Arena leaderboard.

**Tech Stack:** Python 3.12, SQLAlchemy 2 async, Alembic, pytest + Hypothesis + testcontainers, ruff, `mypy --strict`; React 19, TanStack Query 5, lightweight-charts, Vitest + RTL, Playwright.

**Spec:** `docs/superpowers/specs/2026-09-14-paperbull-design.md`. Sections used: §4.6 (model portfolios, ₹10L, same engine); §4.5 (accounting, snapshots, frozen holdings); §4.3/§4.7 (reconciled fills, invariants); §3.4 (corporate actions); §5.4 (walk-forward, deciding metrics); §5.6 (sizing, `not_taken` with reason, live vs backtest kept separate); §5.7 in full (interface, entrants, metrics, champion rule, *"Every entrant runs its own live model portfolio (₹10L)"*, the leaderboard sentence); §7 (`portfolios`, `strategies`, `strategy_backtests`, `strategy_champions`); §8.1 Track record *"Arena leaderboard"* tab; §8.2 (`GET arena?horizon=&ranking=&mode=`, `GET arena/strategies/{code}`); §9.2 (ownership); §9.3; §10's M3 row.

**Prior notes this plan argues from:** `docs/superpowers/notes/2026-11-22-m3c-rulings.md` (Rulings 4, 31, 38–54, 50, 55–61), `2026-11-24-m3c-deferred.md` (every item it assigns to "the model-portfolio follow-on plan"), `2026-11-30-m3b-rulings.md`, `2026-12-02-m3b-deferred.md` (`mom_regime`, the wake-up herd), `2026-11-19-r1-measurement.md`.

---

## Global Constraints

Every task's requirements implicitly include this section.

- **Never run `make check`, `make e2e`, `make up` or `make backfill`.** Run the gate legs individually (Task 12 lists them).
- **Writes to `paperbull` are allowed; migrating it needs the owner's yes** (`CLAUDE.md`, owner's ruling 2026-11-28). A re-runnable write (an upsert, an idempotent insert, a re-link that a re-run reproduces) needs no confirmation. **Applying migrations `0022` and `0023` is owner-gated** (O1, O4). **The live worker and beat mount `./backend` and reload on change**, so a committed schedule entry is live at once. **No Celery Beat entry in this plan may be committed before the migration its job reads has been applied** (the M3b lesson, R-I there).
- **Never touch Redis db 0 or 1, or ports 8000/5173.** Testcontainers are safe. Playwright run directly is isolated on 8001/5174, `paperbull_e2e` and Redis db 2/3.
- **Every correctness test runs on deterministic fixtures, never on database contents.** A figure from `paperbull` is a *measurement*, reported with its query or command and its date. It is never a test's evidence.
- **Money is `Decimal` with explicit `ROUND_HALF_UP`.** `research/numeric.py` (`to_float`, `from_float`) is the only `Decimal`↔`float` boundary. `BacktestResult`'s ratios are `float`. **Storing one means `from_float(x, RATIO_SCALE)`, and reading one back means `to_float`**: no other conversion site.
- **Lock order is portfolio → holding → order** in every writer (M2b convention).
- **Research is read-only against engine tables.** `research/` never writes a row or takes a lock. Only `recommendations/arena/` and `trading/` write.
- **The clock is the injected `Clock`.** IST for trading days and every crontab.
- **No money arithmetic in TypeScript.** Every figure the leaderboard shows arrives as a string, including indexed curve values.
- **An index is not tradeable.** The five guard sites stand. `nifty50_bh` gets no model portfolio (R-K).

### The sabotage protocol

After the tests pass, **commit**, then break the code and watch the tests fail. (`references/test-discipline.md` is binding.)

1. **Restore with `cp`, never `git checkout --`.** Back up, sabotage, measure, copy back, `cmp`.
2. **`grep -c` the pattern first** and abort unless the count is what you expect. **Confirm the module still imports** before believing a green run.
3. **Name the failing test, not a count.**
4. **A sabotage may not fire. Report why. Never reshape a fixture until it fires.** Several rows below predict a no-fire and say why. If you find the prediction wrong in either direction, record it in the ledger.

### How this plan specifies tests

As M3b and M3c did: each task names the **properties** its tests must pin and the **traps** that make them easy to get wrong. It leaves fixture construction to the implementer. Where a literal is hand-computable it is given. Every task owes its sabotage table with asserted match counts.

---

## Pre-flight findings that bind this plan

Measured 2026-12-03/04 against `paperbull`. Every query ran inside `BEGIN READ ONLY` / `SET TRANSACTION READ ONLY`. The backtests ran through `run_simulation` in a read-only transaction that was then rolled back, with the scripts kept in the session scratchpad and nothing written under `backend/src`. `alembic_version` is **`0021`**. `candles_daily` holds 5,268,694 rows, 2016-11-25 to 2026-12-03.

### 1. Price series break at ISIN changes, and every multi-year backtest figure is contaminated

`instruments.isin` is unique. A face-value split usually issues a new ISIN, so NSE's bhavcopy carries the same symbol under a new ISIN from some day on. `InstrumentsService.ensure_from_bhavcopy` then creates a **second instrument**, and `candles_daily` splits the series across two `instrument_id`s:

```sql
-- "succession pairs": same symbol, the old id's last bar immediately followed by the new id's first bar
WITH span AS (SELECT instrument_id, min(trade_date) f, max(trade_date) l FROM candles_daily GROUP BY 1),
days AS (SELECT DISTINCT trade_date d FROM candles_daily),
nextday AS (SELECT d, lead(d) OVER (ORDER BY d) nd FROM days)
SELECT o.id, n.id, o.symbol, so.l, sn.f
FROM instruments o JOIN instruments n ON n.symbol = o.symbol AND n.id <> o.id
JOIN span so ON so.instrument_id = o.id JOIN span sn ON sn.instrument_id = n.id
JOIN nextday nd ON nd.d = so.l AND nd.nd = sn.f
WHERE o.asset_class = 'nse_equity' AND n.asset_class = 'nse_equity';
```

| measure | count |
|---|---|
| succession pairs | **420** (399 symbols) |
| … sharing the 9-character ISIN prefix (issuer + security type) | 403 |
| … with the price **jumping at the switch** (the split's ex-date is the new ISIN's first day) | 260 |
| … **continuous at the switch** (the split went ex on the *old* ISIN, and the ISIN changed a few sessions later) | 160, of which 158 show the jump inside the old series' last 15 sessions |
| … with a split/bonus action found by symbol or ISIN prefix within 20 days before the switch | 345 |
| new ISIN's first-bar `prev_close` equal to the old ISIN's raw last close | **420 of 420**, so the bhavcopy itself carries no factor |
| switches since go-live (2026-09-18 to 2026-11-30) | 12, about five a month. Only 4 of the 12 new ISINs were in `instruments` by 09:00 IST on their first session; the rest appeared intraday or after the evening ingest |

Two concrete cases:

- **HDFCBANK.** It traded as `INE040A01026` (id 3783) to 2019-09-19, and on that day it opened at 1,099.90 against a 2,187.75 close: the split. From 2019-09-20 it trades as `INE040A01034` (id 927). The split is recorded under a **third** ISIN, `INE040A01018`, that matches no instrument, so it is **unlinked**.
- **MCX.** id 3890 runs to 2026-01-01, and id 1425 from 2026-01-02 opens at 0.2029× the old close. The 1:5 split is linked to the **old** id.

**The corporate-action linker matches on the exact ISIN** (`CorporateActionsService.link_instruments`). The action feed often carries an older ISIN, so actions are unlinked or linked to a dead predecessor. The counts below cover ex-dates ≤ 2026-12-03:

| kind | unlinked | linked to an instrument with no bar in the 7 days before the ex-date, while a same-symbol successor trades on it |
|---|---|---|
| split | 17 | 21 |
| bonus | 47 | 50 |
| dividend | 1,826 | 1,160 |

**What it does to a backtest, measured.** A held name across a switch gets no further bars, so its removal sell declines `NO_FILL_BAR` at every rebalance and the position is carried at its last close forever (`_Simulation._equity`). The strategy then re-buys the new ISIN as a fresh name. The "frozen value" below is the book's holdings, at the end of the run, in names whose last removal attempt declined `NO_FILL_BAR`, valued at their last close (scratch `dead.py`):

| entrant | window | frozen names | frozen value ÷ final equity |
|---|---|---|---|
| `nifty200_mom30` | 2018-01-01 → 2026-12-03 | 9 | **58.6 %** (₹15,71,583 of ₹26,83,018) |
| `nifty200_mom30` | 2022-01-03 → 2026-12-03 | 6 | **67.3 %** |
| `midcap150_mom50` | 2018 → | 9 | 13.6 % |
| `midcap150_mom50` | 2022 → | 7 | 22.5 % |
| `lowvol50` | 2018 → | 9 | 41.6 % |
| `lowvol50` | 2022 → | 4 | 42.6 % |
| `clenow_momentum` | 2018 → | 12 | **75.3 %** |

The frozen names include HDFCBANK (frozen since 2019-09-19), NESTLEIND (2024-01-04), MCX (2026-01-01), NAUKRI, VBL, HAL and DRREDDY. All of them still trade.

The damage goes beyond held positions. A successor ISIN has under 253 candles for a year after its switch, so **every momentum and low-volatility replica ignores a split name for twelve months**. Momentum winners split often. `clenow_momentum`'s ten-year run records **2,416** `NO_FILL_BAR` declines on held names. They are mostly the same frozen positions, re-attempted weekly.

**There is a residue this plan does not fix: demergers.** Of 845 one-day closes below 0.6× the previous close (equities, ten years), 464 have no split or bonus within ±3 days by symbol or ISIN prefix. 51 of those were liquid the day before (turnover ≥ ₹5 Cr). The recent large ones are demergers: VEDL 2026-04-30, TMPV 2025-10-14, ABFRL 2025-05-22, SKFINDIA 2025-10-15, INDIAGLYCO 2026-09-02, HEGAM 2026-09-07, ALLCARGO 2025-11-12. Nothing in the codebase models a demerger (R-F).

### 2. Runtime of a real backtest: minutes, not hours

Measured with `measure_backtest.py` (wall time, `run_simulation`, read-only):

| entrant | window | wall | `select` calls | queries |
|---|---|---|---|---|
| `nifty200_mom30` | 1 y (2025-12-01 → 2026-12-03) | 4.3 s | 3 | 1,535 |
| `nifty200_mom30` | 10 y (2016-11-25 → 2026-12-03) | 25.1 s | 21 | 9,856 |
| `clenow_momentum` (weekly, 500 names) | 1 y | 41.1 s (with one other run in parallel) | 53 | 53,933 |
| `clenow_momentum` | **10 y, measured, not extrapolated** | **478.4 s (8.0 min)** | 524 (431.5 s of it in `select`, 0.82 s each) | 533,417 |
| `lowvol50` | 1 y / 2018 → | 5.9 s / 53.7 s | 5 / 36 | — |
| `midcap150_mom50`, `dual_momentum`, `nifty50_bh` | 1 y | 2.3 s, 0.9 s, 0.1 s | — | — |

So a full cycle (every entrant, two windows) is about **15 minutes, twice a year**. The nightly live runner calls `select` at most once per entrant per night, a few seconds in all. **Nothing here needs caching, an incremental walk-forward or an owner decision about compute.** Phase A's chain stitching adds reads; Task 2 re-measures `clenow_momentum`.

### 3. What the shipped entrants produce on real data (one recent year, pre-repair)

The window is 2025-12-01 → 2026-12-03 (`measure2.py`). Every entrant ran without error:

| entrant | names per rebalance | weight sum | declines (reason: count) |
|---|---|---|---|
| `nifty200_mom30` | 30 | 0.999990 | below_one_share 1, dont_chase 1, no_fill_bar(held) 2 |
| `midcap150_mom50` | 50 | 1.000000 | below_one_share 2, dont_chase 2 |
| `lowvol50` | 50 | 1.000000 | **below_one_share 8**, dont_chase 4, no_fill_bar 1 |
| `clenow_momentum` | 20 | **0.487–0.603** | dont_chase 42, **no_fill_bar(held) 87**, no_signal_bar 4 |
| `dual_momentum` | 1 ETF | 1 | dont_chase 1 (GOLDBEES 146.53 → ~100 is a real fall, checked against candles, not a data defect) |
| `nifty50_bh` | 0 | — | — (scored by `score_curve`, as designed) |

Universe sizes: `universe()` returns 3,424 (2018-01-01), 3,753 (2022-01-03) and 4,759 (2026-12-03) instruments. That includes the 420 superseded predecessors, because `universe_at` never drops a name. `index_universe(size=200/250/500)` returns full bands on all three dates. `clenow_momentum` is half invested by design (0.1 % risk per name). `BELOW_ONE_SHARE` is real at ₹10L: a 2 % weight cannot buy one share of a name priced above ₹20,000.

### 4. The engine can hold a model portfolio, but cannot fill one, and the applier ignores it

- **Schema: yes.** `portfolios.user_id` is nullable. `ck_portfolios_owner` requires `strategy_code` for `kind = 'model'`, and `String(32)` fits every code. `events.publish_*` is a silent no-op for `user_id is None`. `get_portfolio` raises `NotYourPortfolio` for every user, so no `/portfolios/...` route can reach a model portfolio. `_snapshot_portfolios` already snapshots **every** active portfolio, model ones included. §4.6 and §5.7 both give the capital: **₹10L**.
- **Corporate actions: no.** `trading/corporate_actions.py::_candidate_portfolios` filters `Portfolio.kind == PortfolioKind.USER` (its docstring: model portfolios were "out of M2e's scope"). A model portfolio would never receive a split, bonus or dividend.
- **Filling: not through the existing path.** `place_order` needs a `TickStore` quote and queues a market order placed after hours for `fill_at_session_open` at 09:17. That sweep needs `opening_price`, which reads `candles_1m` and falls back to today's `CandleDaily.open`, which does not exist at 09:17. **`candles_1m` holds 8 rows in total (2 instruments, last 2026-10-28)**, because the streamer only subscribes to instruments someone is watching. **The only after-hours market order ever placed (2026-09-30 15:52 IST) expired unfilled.** A rebalance placed as queued engine orders would never fill. Its buys would also need cash that only its sells free.
- The owner's three user portfolios hold **no open positions** (`SELECT count(*) FROM holdings WHERE qty > 0` → 0). So Phase A's engine change has no live exposure to migrate today.

### 5. Migrations

The latest is **`0021_market_mood.py`**. **No migration creates `strategies`, `strategy_backtests` or `strategy_champions`**, and none exist in `paperbull` (`to_regclass` → NULL for all three). This plan adds `0022` (successions, Task 1) and `0023` (Arena, Task 6).

### 6. How often the mood regime flips, which decides `mom_regime`'s cadence

`market_mood_daily` is scored continuously from **2022-01-03** (1,213 rows to 2026-12-03, no NULL after it). Changes into or out of `risk_off`:

| year | daily flips | weekly (first session) flips | monthly flips | risk-off weeks |
|---|---|---|---|---|
| 2022 | 20 | 12 | 6 | 17 |
| 2023 | 0 | 0 | 0 | 0 |
| 2024 | 8 | 6 | 2 | 6 |
| 2025 | 10 | 6 | 2 | 13 |
| 2026 | 15 | 5 | 3 | 27 |

### 7. Two deferred items, re-measured

- **The index-candle calendar leak (M3c deferred) is inert in today's data.** 2,474 distinct candle dates; 2,474 carry equity candles. Two NIFTY 50 index candles exist (2026-10-19, 2026-10-23), both on full equity days. Not fixed here (R-D).
- **`charge_rates`** has one row, effective 2020-01-01. A backtest's single `rates` argument is therefore well-defined for every window.

---

## Rulings this plan makes

Each says what it costs if wrong. Task 12 copies every ruling, plus any the tasks add, into `docs/superpowers/notes/<date>-m3e-rulings.md`.

### R-A — Phase A first, inside M3e, with a gate. **Owner may split it out.**

The Arena's whole output is a CAGR comparison, and Pre-flight 1 shows that comparison is currently decided by which entrant happened to hold split names. A live model portfolio would also freeze on its first ISIN-changing split (about five a month). So the repair is a prerequisite, not a nicety. **Gate:** Task 7 may not write a `strategy_backtests` row to `paperbull`, and Task 8 may not launch a model portfolio, until O3 (Phase A's exit measurement) shows frozen value at or below 1 % of final equity for every entrant in both windows. Any residue must be a true delisting or merger, listed by name.

**Cost if wrong:** Phase A changes behaviour for user portfolios too (Task 3 migrates holdings), and it shifts what breadth would read if it were recomputed. The owner may prefer to merge Phase A as its own milestone first. That is a clean cut at Task 3, and Phase B's tasks do not change. **This is listed as an owner decision.**

### R-B — A succession is detected by rule, never by price.

A pair (old, new) is a succession when all of these hold:
- both are `nse_equity`;
- they have the same symbol (or the same issuer through `instrument_symbol_changes`);
- the old id's last bar is the market session immediately before the new id's first bar;
- **the 9-character ISIN prefix matches** (403 of 420).

The other 17 go to a **review list** and are never auto-linked. `effective_date` is the successor's first session. A price-ratio rule is rejected: a crash and a split look the same, and demergers (R-F) would match it.

**Cost if wrong:** a mismatched prefix pair stays broken until the owner reviews the list; the command prints it. A true succession whose ISIN prefix changed is not repaired automatically.

### R-C — Corporate actions are linked to the instrument a holder held on the ex-date.

`link_instruments` keeps its exact-ISIN pass. It gains a second pass for rows still unlinked, *and* for rows linked to an instrument with no bar on or after `ex_date − 7 days`. That pass resolves by symbol or ISIN prefix to **the chain member whose series covers the session before the ex-date**. A re-link is re-runnable. **It never touches `applied_at`.** An already-stamped historical action is re-pointed for research, and the live applier does not re-run it. Ex-dates on or after the first user portfolio's `created_at` (2026-09-30) that change link are printed, so the owner can see what, if anything, a live holder missed. None held a position (Pre-flight 4).

**Cost if wrong:** a symbol reused by a different company after a delisting would be re-pointed wrongly. The ISIN-prefix requirement limits that to the same issuer.

### R-D — Research reads chains. The backtester keys positions by the chain's head as of `end`.

`PointInTimeData.candles`/`candles_since` for an instrument with predecessors effective on or before `as_of` returns the predecessors' bars before each switch, then its own. They are adjusted by every split or bonus linked to **any** chain member with `ex_date <= as_of`. **A succession whose `effective_date > as_of` is invisible**, the same fence as `_price_factors`. `universe_at` drops a predecessor once its successor is effective. That is a *supersession*, not a delisting, so `universe_at`'s "never drop a delisted name" rule is unchanged. `index_universe_at` counts a chain's bars in the market window as one name. The backtester's single `end`-dated price path is read per **canonical id** (the chain head as of `end`). Every id a strategy emits is mapped to it, so a position held across a switch is never stranded. A re-selection of the successor is then a resize, not a removal plus an entry. Fills and declines carry the canonical id; the docstring says so.

The **index-candle calendar leak** is measured inert (Pre-flight 7) and is not fixed. The deferred note keeps it, with the query that re-measures it.

**Cost if wrong:** mapping by the head as of `end` uses a fact known only at `end`. It is used only to *name* positions in the simulation's own price path, which is already `end`-dated by design (backtest.py's module docstring). It never reaches a strategy.

### R-E — The live engine migrates holdings across a succession, for user and model portfolios.

On detection (Task 1's detector runs after the 08:00 instrument sync and after `eod_ingest`), the applier moves each `holdings` row from the predecessor to the successor. If the portfolio already holds the successor, the two rows merge: quantities summed, average cost weighted and quantized at `(14,4)` `ROUND_HALF_UP`, realised P&L summed, the earlier `opened_at` kept. On a merge where both rows carry an exit plan, the successor's plan wins; the predecessor's plan is deleted and the ledger records which. Pending orders on the predecessor are cancelled with `CancelReason.CORPORATE_ACTION`, which releases their reservations. The migration is once-only per (predecessor, portfolio), through a new `instrument_succession_applications` row, M2e's `corporate_action_applications` pattern. **Ordering:** a split linked to the predecessor applies first (08:45, by ex-date), then the migration. `validate()` refuses an order on a superseded instrument with a message naming the successor. That is a validation, not a sixth index-style guard.

**Cost if wrong:** between a switch and its detection, up to one session (Pre-flight 1: 8 of 12 detected after 09:00), a holder sees the predecessor's stale last close. A sell in that window would be priced off it. The guard closes it from detection on, not before.

### R-F — Demergers are out of scope, priced and owned.

A demerger moves value into a newly listed company, and the holder receives its shares. No table models it. Pre-flight 1 measured 51 liquid unexplained drops since 2016. For a held name on the ex-date, the backtest books a loss equal to the demerged value, and momentum and volatility scores see a crash. **Owner: whichever milestone models demergers in `corporate_actions` (a §3.4 follow-on).** The deferred note lists the names. **Cost:** an entrant holding VEDL, TMPV or ABFRL on its demerger date is understated by the spun-off value.

### R-G — `select` sees the book through `PointInTimeData.held`, keeping §5.7's signature.

M3c Ruling 57 and the M3b M1 note both say `select()` cannot see holdings. That makes `clenow_momentum`'s gate leak and its `_held` singleton unsafe (Ruling 31). Rejected alternatives:
- **a third `select` parameter:** it departs further from §5.7's signature and touches every entrant;
- **a `TargetPosition` "resize only" marker:** an unheld high-ranked name would consume risk-parity capacity that the current code gives to held names.

**Ruled:** `PointInTimeData(session, as_of, *, held: frozenset[int] | None = None)`, the instrument ids the entrant's **own** book holds after `as_of`'s fills. The backtester passes `frozenset(positions)` (what *filled*). The live runner passes the portfolio's open holdings. `clenow_momentum` reads `data.held` and **raises if it is `None`**: an entrant that needs the book must never silently see an empty one. It drops `self._held` and becomes stateless, which closes Ruling 31. `test_known_limitation_a_refused_entry_is_bought_after_the_gate_shuts` is inverted and renamed, as the M3c deferred note requires.

**Cost if wrong:** `PointInTimeData` stops being purely market data. It now carries one piece of the caller's state. The AST fence is unaffected (no `select(...)`), and Task 4 pins the hand-off behaviourally.

### R-H — `mom_regime`: full cash in Risk-off, a weekly cadence, and a mood read that never falls back.

- **"Scaled to cash in Risk-off mood"** is read as weight 0: `select` returns `[]` when the regime on `as_of` is `risk_off`, so the book goes to cash. §5.7 gives no factor, and §5.6's "drops to 5 %" applies to the ML entrants. Otherwise it returns `nifty200_mom30`'s selection **as of the first session of the current semiannual bucket**, so the basket changes no more often than the replica's.
- **Cadence: weekly** (default). With a semiannual cadence the filter would be read twice a year (pointless). Daily means 8–20 full liquidations a year (Pre-flight 6). Weekly means 0–12. Task 5 measures turnover and cost drag for weekly against monthly on real data after Phase A, and keeps weekly unless monthly's cost drag is materially lower for the same regime protection. Its weekly re-weighting of an equal-weight book is real turnover, and that is stated.
- **`PointInTimeData.mood()`** returns the `market_mood_daily` row for **exactly** `as_of`, or `None`, through `sentiment.mood.repository`. It never returns the latest earlier row: in the nightly runner that would read yesterday's regime before tonight's 23:15 job ran, and silently differ from history. `mom_regime` raises `MoodUnavailable` on `None` or a NULL score. It never stubs a regime. Its windows therefore start **2022-01-03**.

**Cost if wrong:** if §5.7 meant a partial scale, `mom_regime` understates return in risk-off stretches and overstates protection. With 27 risk-off weeks in 2026, that is a large share of this year's figure.

### R-I — Out-of-sample, defined; the ranking window is the owner's to choose.

No v1 entrant has a parameter fitted to data. The replicas follow published methodologies, and M3c chose their constants from the methodology, not from results (R1 was reversed on correctness grounds). `mom_regime`'s mood weights are themselves fitted walk-forward (M3b), and every fold is effective only after its training window. So **every session after an entrant's warm-up is out-of-sample**, and §5.4's six-month test windows become the *cycle* at which the window extends (R-J). Two windows are stored per cycle, as `strategy_backtests.window_kind`:

- **`oos`, the ranking window: 2022-01-03 → the latest session (default).** It is the first session on which all seven entrants can be scored without a stubbed input (the first scored mood day), and it is M3b's first fold. The champion rule reads only this window.
- **`extended`, for display only: 2018-01-01 → the latest session.** 2018-01-01 is the first semiannual boundary after the 253-candle warm-up. It has no `mom_regime` row. The leaderboard shows it beside the ranking figures, labelled.

**Cost if wrong:** the 2022 window excludes the 2018 mid-cap fall and the 2020 crash. A strategy whose worst drawdown was there passes §5.7's 25 % gate on a window that never tested it. The pre-repair figures (contaminated, Pre-flight 1, so not a basis for the decision) already show `nifty200_mom30`'s max drawdown at 0.419 over 2018 → against 0.334 over 2022 →. **Ranking on `extended` instead (and excluding `mom_regime` from the champion until its own window is comparable) is the owner's call, to be made after O3's clean figures.** Switching is one constant.

### R-J — The champion is re-evaluated twice a year on a refreshed backtest, and monthly on live results.

§5.7 says *"re-evaluated after each walk-forward cycle and monthly on live results"*.
- **Cycle:** on the first session of January and July (M3b's fold boundaries), the backtest job re-runs every entrant to the latest session and then evaluates the champion (`basis = 'walk_forward'`).
- **Monthly:** on the first session of each month, the champion job recomputes live results from the model portfolios' snapshots and re-evaluates with the latest stored backtests (`basis = 'live_monthly'`).

`strategy_champions` is a **history**: one row per (horizon, ranking) per evaluation. `since` is carried forward while the code is unchanged and reset when it changes. A `None` champion is a row with `strategy_code` NULL and its reason (Ruling 60: Swing until M4). The incumbent for hysteresis is the latest row's code for that key. `make arena-backtest`/`make arena-champions` run either step by hand.

**Cost if wrong:** a backtest figure is up to six months stale between cycles. That is §5.7's own cadence, and the manual command exists.

### R-K — Live model portfolios: ₹10L each, launched by the owner, never backfilled.

One `kind = 'model'` portfolio per enabled, non-benchmark entrant (six: `nifty200_mom30`, `midcap150_mom50`, `lowvol50`, `clenow_momentum`, `dual_momentum`, `mom_regime`). `starting_capital = 1000000.00` (§4.6, §5.7). Each is created by `make arena-launch`, which the owner runs (O7), with `user_id NULL` and a ledger `initial` entry. A partial unique index allows one active model portfolio per `strategy_code`. **No backfill:** a history pushed through the engine would be a backtest labelled live, which §5.6 ("live and backtested results are always displayed separately") forbids. **The first rebalance is the launch session itself**, matching the backtester's "the window's first day is a rebalance day" (`_rebalance_bucket`), so a semiannual entrant does not sit in cash for months. **`nifty50_bh` has no model portfolio**, because an index is not tradeable. Its live row is the index series from the launch date. Live weighting (§5.7: ≥ 12 months) therefore starts a year after launch.

**Cost if wrong:** six portfolios are ₹60L of virtual capital, which is cosmetic. Launch timing decides which market the first live year measures, so it is the owner's.

### R-L — How a model portfolio trades: one evening job, signal at the close, fill at the next session's daily open.

This mirrors `_Simulation.run` exactly (Pre-flight 4 rules out every intraday path). For each model portfolio and each unprocessed session D, in order:

1. **Fill** the signals whose `fill_date` is D, at D's `candles_daily.open`. Sells go first, then buys; within a side, ascending `instrument_id`. Each fill goes through the engine's own `execute_fill`, under the portfolio lock, with `data_quality = RECONCILED` (§4.3's word for a fill booked after the instant it priced at) and the real clock's `filled_at`. Slippage, ADTV and the don't-chase test are the backtester's (`slipped_price`'s inputs, `_adtv_for`'s `as_of`). Charges are the engine's.
2. **Signal**, if D is a rebalance day (bucket semantics, launch session included): `select(D, PointInTimeData(session, D, held=open holdings))`, then the shared planner (Task 4) against equity at D's close. It writes pending `model_signals` for the next session.
3. **Snapshot**, with `write_snapshot(day=D)`. It upserts, so it supersedes an 18:45 snapshot that predated the fills.
4. Record an `arena_model_runs` row and commit. There is one transaction per (portfolio, session).

**`model_signals` is §5.6's `not_taken` log for the live side.** Every decline has its reason and `held`, with the same six reasons as `DeclineReason`. **A declined signal never creates an `Order`.** Only taken fills reach `orders`/`fills`. A split or bonus with `ex_date` in (signal_date, fill_date] rescales a pending signal (`qty ÷ factor`, limit `× factor`). A succession re-points it to the successor. A removal is resolved as the whole position at fill (`_Order.whole_position`'s rule). **The runner refuses a `TargetPosition` carrying target/stop/exit_date**: no shipped entrant sets one, and live exit plans for model portfolios belong to the first entrant that does (M4).

**Cost if wrong:** a model fill is never priced at the live open. It is priced at the bhavcopy's open, booked that evening, and labelled reconciled. That is the honest reading of the data this deployment has (Pre-flight 4).

### R-M — Schedule: 23:50 IST, with a 07:15 catch-up. The runner is ordered by data, not by the clock.

`arena-models-2350` (23:50 IST) runs after `market-mood-retry-2345`, the last job whose output it can read. `arena-models-catchup-0715` (07:15 IST next morning) runs before `corporate-actions-daily` (07:30) and the 08:45 applier, so yesterday's session is booked and snapshotted before today's split or dividend lands. The runner is **catch-up by construction**: each portfolio processes every session after its last `arena_model_runs` row, up to the latest session with equity candles. A session whose due entrant needs a mood row that does not exist yet stops *that* portfolio, retryably. **The job's `trading_date` is therefore only its `job_runs` key, never the session it books.** That makes the M3b deferred note's wake-up herd harmless here: a replayed tick processes whatever is unprocessed, and two concurrent runs serialise on the portfolio lock plus the `arena_model_runs` primary key. `arena-backtest-semiannual` runs Jan 2 and Jul 2 at 06:00 IST. It is idempotent on `(strategy_code, window_kind, oos_start, oos_end)` and skips non-sessions. `arena-champions-monthly` runs on the 2nd of each month at 06:30 IST.

**Cost if wrong:** a 23:50 run that hits the midnight rollover is caught at 07:15. A night whose mood never arrives leaves `mom_regime` one session behind until it does, visibly in `job_runs`.

### R-N — Live figures: no CAGR before twelve months; costs measured; dividends credited live only.

- **Under 12 live months, the live view shows return since launch, unannualised, and CAGR as "—".** Annualising one month raises it to the twelfth power. §5.7's own live weighting also starts at 12 months.
- **Live cost drag** = CAGR of the curve with every fill's charges and slippage added back, minus the curve's own CAGR. `model_signals.reference_open` gives slippage exactly. That is the backtester's gross-versus-net definition (Ruling 5 there), not `score_curve`'s structural 0.0.
- **Dividends:** the engine credits them to model portfolios (Task 3 admits them to the applier), and the backtester's price-only path does not. So a live CAGR exceeds its backtest by about the dividend yield, and `nifty50_bh` is a price index in both modes. Within a mode the entrants compare fairly. Between modes there is a known tilt.

**Cost:** once live is weighted 50/50 (§5.7), entrants with high-yield books gain about a point. Adding dividends to the backtester is the fix. It is deferred, and the owner decides.

### R-O — Leaderboard metrics: recovery time and curve statistics live beside `BacktestResult`, not in it.

M3c Ruling 59 assigned recovery time to "a new `BacktestResult` field". **Departure:** `BacktestResult` is §5.4's eight metrics plus `trades`, it is constructed positionally across the suite, and the champion rule does not read recovery. So `research/curve_stats.py` adds `curve_statistics(curve) -> CurveStats(volatility, recovery_days, recovered, calendar_returns)` from the same equity curve.

- **Recovery** is defined for the **maximum** drawdown: calendar days from the peak before its trough to the first later close at or above that peak. If the peak is never regained, `recovered = False` and `recovery_days` counts to the window's end. "Days" are calendar days, because the figure is read as elapsed time.
- **Volatility** is the annualised standard deviation of daily returns, at `TRADING_DAYS_PER_YEAR` (the same arithmetic `_statistics` uses for Sharpe).
- **Calendar returns** are per calendar year. A partial first or last year is flagged.

**Cost if wrong:** a reader expecting trading days sees larger numbers. The unit is in the column name and the header.

### R-P — Storage.

All columns are given in Task 6 (`0023`) and Task 1 (`0022`). Three choices are worth naming:
- **`equity_curve` is stored inline as JSONB `[[date, "decimal-string"], …]`** on the backtest row. That realises §7's `equity_curve_ref` as the row itself, about 1,250 points, one read per entrant for the overlay.
- **Ratios are stored as `NUMERIC` at 10 places through `from_float`**, matching `champion._PLACES`, so a stored figure round-trips to exactly what the rule compared.
- **`strategies.horizon` stores `'benchmark'` for `nifty50_bh`** (§5.7's slot), resolving the M3c deferred "`horizon` is `LONG_TERM` where §5.7 says benchmark" at the storage layer. The class keeps `LONG_TERM`, and `BENCHMARK_CODES` still excludes it from the rule.

Both migrations are tested on testcontainers, including the auto-parametrised downgrade/upgrade in `tests/alembic/test_migrations.py`, and **applying either to `paperbull` is owner-gated** (O1, O4).

### R-Q — Where the code lives.

- Successions and the linker: `market_data/instruments/successions.py`, `market_data/corporate_actions/service.py`.
- Holding migration: `trading/corporate_actions.py`, beside the applier it extends.
- Chains: `research/chains.py`, read only through `pit.py`.
- Everything Arena: **`recommendations/arena/`**, because §2.2 gives `recommendations` "Strategy Arena (strategies, backtests, champions)". It may import `research`, `trading`, `sentiment` and `market_data`, and only `api/` and `worker/` import it.
- `coverage-domain` gains `recommendations` at the same 90 floor. The floor is added to, never lowered.

**Cost:** one new top-level package. M3d adds its own siblings beside `arena/`.

### R-R — The Arena routes are readable by any logged-in user, and expose no portfolio route.

§9.2's "ownership check on every portfolio/order/holding/watchlist route" protects a user's own records. `/arena` serves aggregate model-portfolio figures that belong to nobody. It never serves a user portfolio, and `/portfolios/{id}` still refuses a model portfolio (`NotYourPortfolio`). **Cost if wrong:** in public mode, model holdings are visible to every user, which is §5.7's intent ("all outcomes are published").

---

## File Structure

| file | task | responsibility |
|---|---|---|
| `alembic/versions/0022_instrument_successions.py` | 1 | `instrument_successions`, `instrument_succession_applications` |
| `market_data/instruments/successions.py` (new) | 1 | the rule (R-B), `detect_successions`, `make successions` |
| `market_data/instruments/models.py` (modify) | 1 | ORM for the two tables |
| `market_data/corporate_actions/service.py` (modify) | 1 | `link_instruments`' second pass (R-C) |
| `market_data/jobs.py` (modify) | 1 | detection after `sync_instruments` and `eod_ingest` |
| `research/chains.py` (new) | 2 | `chain_at(session, instrument_id, as_of)`, `canonical_ids(session, ids, end)` |
| `research/pit.py`, `universe.py`, `index_universe.py`, `backtest.py` (modify) | 2 | stitched reads, supersession, canonical ids |
| `trading/corporate_actions.py`, `trading/validation.py` (modify) | 3 | holding migration (R-E); model portfolios admitted; superseded-instrument refusal |
| `research/pit.py`, `entrants/clenow_momentum.py`, `backtest.py` (modify) | 4 | `held`; stateless clenow; `plan_rebalance` extracted |
| `research/pit.py`, `entrants/mom_regime.py` (new) | 5 | `mood()`; §5.7's `mom_regime` |
| `alembic/versions/0023_arena.py`; `recommendations/__init__.py`, `recommendations/arena/{__init__,models,repository}.py` (new) | 6 | storage |
| `research/curve_stats.py` (new); `recommendations/arena/{registry,backtests}.py` (new) | 7 | statistics; entrant registry; the backtest cycle |
| `recommendations/arena/{launch,runner}.py` (new) | 8 | `make arena-launch`; the nightly runner |
| `recommendations/arena/{live,champions}.py` (new) | 9 | live results; champion evaluation |
| `recommendations/arena/routes.py` (new), `api/app.py` (modify) | 10 | `GET /arena`, `GET /arena/strategies/{code}` |
| `frontend/src/pages/TrackRecordPage.tsx`, `components/ArenaLeaderboard.tsx`, `components/ArenaCurves.tsx`, `api/arena.ts` (+ tests), `e2e/arena.spec.ts` | 11 | the tab |
| `worker/tasks.py`, `worker/celery_app.py`, `Makefile` (modify) | 1, 7, 8, 9 | jobs, schedule, commands, `coverage-domain` |

Backend paths are under `backend/src/paperbull/` unless they start with `alembic/` (under `backend/`), `frontend/` or `Makefile`. Tests mirror the tree under `backend/tests/`, with a new `tests/recommendations/`.

---

# Phase A — price continuity across ISIN changes

## Task 1: Successions, and corporate actions linked across them

**Model: most capable (opus).** Its output is a rule that decides which price histories are one company's. A wrong rule is invisible in every later figure.

**Files:**
- Create: `backend/alembic/versions/0022_instrument_successions.py`, `backend/src/paperbull/market_data/instruments/successions.py`
- Modify: `market_data/instruments/models.py`, `market_data/corporate_actions/service.py` (`link_instruments`), `market_data/jobs.py` (`sync_instruments`, `eod_ingest` call detection), `Makefile` (`successions`, no dependency on `up`)
- Test: `backend/tests/market_data/test_successions.py`, `test_corporate_actions_service.py` (or the existing linker test file; find it), `tests/alembic/test_migrations.py` (auto-parametrised)

**Interfaces:**
- Consumes: `Instrument` (`isin` unique, `symbol`, `asset_class`, `in_equity_master`, `last_traded_on`) and `InstrumentSymbolChange` in `market_data/instruments/models.py`. `CandleDaily` (`instrument_id`, `trade_date`). `CorporateAction` (`instrument_id` nullable `ON DELETE SET NULL`, `isin`, `symbol`, `ex_date`, `kind`, `price_factor`, `applied_at`). `CorporateActionsService(session, clock).link_instruments() -> int`, today a single exact-ISIN `UPDATE`. `InstrumentsService.ensure_from_bhavcopy` (`market_data/instruments/service.py`) and `ingest_day` (`market_data/candles/ingest.py`). The `flow_history.py` CLI shape (`--start/--end/--write`, dry run by default).
- Produces:
  - Table `instrument_successions(predecessor_id INT PRIMARY KEY REFERENCES instruments ON DELETE CASCADE, successor_id INT NOT NULL UNIQUE REFERENCES instruments ON DELETE CASCADE, effective_date DATE NOT NULL, rule VARCHAR(16) NOT NULL CHECK (rule IN ('auto','manual')), detected_at TIMESTAMPTZ NOT NULL, CHECK (predecessor_id <> successor_id))`.
  - Table `instrument_succession_applications(predecessor_id INT REFERENCES instrument_successions ON DELETE CASCADE, portfolio_id INT REFERENCES portfolios ON DELETE CASCADE, applied_at TIMESTAMPTZ NOT NULL, PRIMARY KEY (predecessor_id, portfolio_id))`. Task 3 writes it.
  - `@dataclass(frozen=True) class Succession(predecessor_id, successor_id, effective_date)`. `async def find_candidates(session) -> SuccessionScan` holds `accepted: list[Succession]` and `review: list[Candidate]`, the latter with the reason each failed R-B. `async def store_successions(session, found, *, clock) -> int`, insert-only and idempotent. `async def detect_successions(session, *, clock) -> int` is the nightly hook (candidates whose successor's first bar is new since the last run).
  - `link_instruments()` keeps pass 1 and adds pass 2 (R-C). It returns a `LinkReport` with exact, relinked and still-unlinked counts, plus the ex-dates ≥ 2026-09-30 that changed link.
  - `make successions [WRITE=1]`: a dry run prints accepted/review counts, the review list, and the relink report.

**Properties the tests must pin:**
- **The rule, each clause separately.** A pair is accepted only with the same symbol (or the same issuer through `instrument_symbol_changes`), adjacent sessions, and the same 9-character prefix. Each clause has a fixture that differs from an accepted pair *only* in that clause, and is rejected into `review` with its reason.
- **Adjacency is market sessions, not calendar days.** A switch across a weekend or a holiday is accepted. A one-session gap is rejected.
- **A chain of three** (A → B → C: HDFCBANK has three ISINs on record) yields two successions, and `effective_date`s are each successor's first bar.
- **Idempotent:** running the store twice inserts nothing the second time. **Insert-only:** a `manual` row is never overwritten by an `auto` re-detection.
- **The linker, pass 2:** an action whose ISIN matches no instrument but whose symbol and ISIN prefix match a chain is linked to **the member that has a bar on the session before `ex_date`**. Pin both shapes from Pre-flight 1: jump-at-switch (ex-date = successor's first day → the predecessor) and continuous (ex-date inside the old series → the predecessor). A dividend after the switch goes to the successor.
- **A dead-linked action is re-pointed** to the live member (the NESTLEIND 2025 bonus shape), and its `applied_at` is unchanged, NULL or set.
- **Pass 1 is unchanged:** an exact-ISIN match to a live instrument is never re-pointed.

**Traps:**
- **`instruments.isin` is unique, so never "fix" a succession by rewriting an ISIN** or merging rows. The history keyed by each `instrument_id` (fills, holdings, candles, `job_runs` detail) must survive.
- A symbol can be **reused** by an unrelated company years after a delisting. Adjacency plus the ISIN prefix is what stops that. A fixture with a reused symbol and a non-adjacent gap must land in `review` with its reason, not be accepted.
- **Two index rows** (NIFTY 50) live in `candles_daily`, so the market-session calendar must come from `nse_equity` rows (Pre-flight 7: inert today, but this code would be the first to depend on it).
- **ETFs change ISIN too** (BANKBEES, GOLDBEES and NIFTYBEES all show a 2019-12-19 last bar in Pre-flight 1's frozen lists). They are `nse_equity` with `INF` prefixes, and the rule must treat them identically. `dual_momentum` resolves its ETFs by ISIN, so its legs will need the chain's current id (Task 2 owns that).
- The pass-2 `UPDATE` must not touch an action whose ex-date predates every chain member's first bar (`linked_before_listing` in Pre-flight 1: 4 bonuses, 10 splits).

- [ ] **Step 1:** Write the failing tests. **Step 2:** Watch them fail.
- [ ] **Step 3:** Implement. **Step 4:** Run `cd backend && uv run pytest tests/market_data tests/alembic -q` and watch it pass.
- [ ] **Step 5 (measurement, read-only):** Run `make successions` (a dry run) against `paperbull`. Record the accepted and review counts and the relink report in the ledger. **Pre-flight 1 predicts about 403 accepted and 17 in review.** A large difference is a finding, not a fixture problem.
- [ ] **Step 6: Commit**, then sabotage:

| sabotage | must fail |
|---|---|
| drop the ISIN-prefix clause | the prefix-differs rejection test |
| adjacency by calendar day (`+1 day`) | the weekend/holiday switch test |
| adjacency `<=` two sessions | the one-session-gap rejection test |
| pass 2 links to the member with a bar *on* `ex_date` | the jump-at-switch test (it would pick the successor) |
| pass 2 clears `applied_at` | the `applied_at`-unchanged test |
| store upserts instead of inserting | the manual-row-survives test |
| pass 1 removed (pass 2 alone) | the exact-ISIN-unchanged test. **May not fire** if every exact-match fixture is also prefix-matchable. Report if so |

- [ ] **Step 7:** Commit. Message: why a split splits the series, and why price is not the rule. **Then stop for O1** (apply `0022`, owner-gated) before any detection hook runs against `paperbull`. Then run O2.

---

## Task 2: Research reads chains, and Phase A's exit measurement

**Model: most capable (opus).** It changes the lookahead-safe accessor and the backtester's price path, the two places where a wrong answer looks most plausible.

**Files:**
- Create: `backend/src/paperbull/research/chains.py`
- Modify: `research/pit.py` (`candles`, `candles_since`, `_price_factors`), `research/universe.py`, `research/index_universe.py`, `research/backtest.py` (canonical ids), `research/entrants/dual_momentum.py` (ETF legs resolve to the chain member at `as_of`)
- Test: `backend/tests/research/test_chains.py`, `test_pit.py`, `test_universe.py`, `test_index_universe.py`, `test_backtest.py`, `test_dual_momentum.py`

**Interfaces:**
- Consumes: Task 1's `instrument_successions`. `apply_price_factors` in `market_data/candles/queries.py`. `CorporateActionsService.price_factors(instrument_id)`. `_Simulation` (`self._prices = PointInTimeData(session, days[-1])`, `_bars`, `_bar`, `_last_close`, `_equity`, `_rebalance`, `_execute`).
- Produces: `async def chain_at(session, instrument_id: int, as_of: date) -> tuple[ChainLink, ...]`, the predecessors effective on or before `as_of`, oldest first, each with its `[first, last)` span. `async def canonical_ids(session, ids: Iterable[int], *, end: date) -> dict[int, int]`. `pit.py`'s accessors keep their signatures.

**Properties the tests must pin:**
- **Continuity:** for a fixture chain with a 1:5 split on the switch day, `PointInTimeData(after).candles(successor, n)` is continuous. No close-to-close return below −20 % across the switch. It equals what a single uninterrupted instrument with the same action would return, value for value.
- **Both Pre-flight 1 shapes:** jump at the switch, and continuous at the switch with the split inside the old series. Each gets its own fixture.
- **Point-in-time, behaviourally:** at an `as_of` before `effective_date`, `candles(predecessor)` and the universe are what they were before Task 1 existed, and `candles(successor)` is empty. Truncating every row dated after `as_of` (successions included) changes nothing at `as_of` (Hypothesis, as `test_pit.py` already does for factors). **`chain_at` delegates, so the AST fence cannot see it. This behavioural test is its only cover**; say so in its docstring.
- **Supersession:** `universe_at(as_of ≥ effective_date)` contains the successor and not the predecessor. A predecessor with no successor (a true delisting) is still present (unchanged rule).
- **Turnover by chain:** a successor 5 sessions after its switch, with 15 predecessor sessions in the 20-session window, ranks on 20 sessions and clears `min_sessions = 15`.
- **The backtester never strands a position:** a fixture strategy holds X through X → Y and re-selects Y. No `NO_FILL_BAR` decline, no removal, and one continuous position whose value tracks the stitched path. A run over a window containing the switch equals a run on a fixture with no ISIN change, fill for fill.
- **`dual_momentum`** resolves an ETF leg whose ISIN changed to the member live at `as_of`.

**Traps:**
- **The single `end`-dated price path is still the only price path** (backtest.py's module docstring). Canonical ids are how it stays single. A per-date chain lookup inside `_bar` would re-create the stitched-path defect that docstring proves is identically the unadjusted path.
- **Factors from every chain member.** HDFCBANK's 2019 split is linked (after Task 1) to the predecessor. A read keyed only by the successor's id would drop it. That shape is also what M3b's breadth would need. Do not change breadth here (deferred).
- **`lookback` counts bars across the chain**, so `candles(successor, 253)` returns 253 bars even five days after a switch. Watch the D-family boundary (test-discipline.md): seed 252 and assert `None`.
- `universe_at` has `_historical_symbols`. A symbol change *and* an ISIN change on one company must not produce two members.

- [ ] **Steps 1–4:** Failing tests, watch them fail, implement, then run `uv run pytest tests/research -q` and watch it pass. **Every existing research test must pass unchanged**, `test_r1_resize.py`'s literals included.
- [ ] **Step 5: Commit**, then sabotage:

| sabotage | must fail |
|---|---|
| `chain_at` ignores `effective_date > as_of` | the PIT truncation property |
| factors read from the queried id only | the continuous-at-switch fixture (the split is on the predecessor) |
| `universe_at` keeps superseded predecessors | the supersession test |
| `_simulation` keys positions by the emitted id, not canonical | the never-stranded test (a `NO_FILL_BAR` decline appears) |
| turnover window counts the successor's own bars only | the 5-day-successor ranking test |
| chain lookback counts only the successor's bars | the 253/252 boundary pair |

- [ ] **Step 6 (exit measurement, read-only; this is O3):** Re-run Pre-flight 1's frozen-value measurement (`dead.py`) and Pre-flight 2's timing for all five portfolio entrants over 2018-01-01 → and 2022-01-03 →. **Gate (R-A):** frozen value ≤ 1 % of final equity for every entrant in both windows, with every residual name identified as a delisting, merger or demerger. Record the before/after table, the new CAGR/drawdown figures and `clenow_momentum`'s new 10-year wall time in the ledger. **These are the figures the owner uses for R-I.** If the gate fails, stop and report. That is a plan defect, not a ruling.
- [ ] **Step 7:** Commit. Message: why the backtester's price path is keyed by the chain head as of `end`.

---

## Task 3: The engine follows successions, and admits model portfolios

**Model: most capable (opus).** It writes to every portfolio's holdings, inside M2e's most-ruled module.

**Files:**
- Modify: `backend/src/paperbull/trading/corporate_actions.py` (`_candidate_portfolios` kind filter; a new `apply_due_successions`), `trading/validation.py` (superseded refusal), `worker/tasks.py` (`_corporate_actions_apply` calls successions after actions; a post-EOD call, R-E)
- Test: `backend/tests/trading/test_corporate_actions.py`, `test_successions_apply.py` (new), `test_validation.py`, `test_invariants.py` (extend the Hypothesis machine with a succession event), `tests/worker/test_worker.py`

**Interfaces:**
- Consumes: `apply_to_portfolio`, `_candidate_portfolios`, `_record_application`, `_cancel_pending_limit_orders`, `CancelReason.CORPORATE_ACTION`, `ledger.release`, `exit_plans.settle_watch_entry`, `Holding`/`ExitPlan` (unique `holding_id`), `uq_holdings_portfolio_instrument`. Task 1's tables.
- Produces: `async def apply_due_successions(session, clock, *, redis) -> int` (claimed pairs). `validate()` gains `ctx.superseded_by: str | None` → refusal *"`<symbol>` now trades under ISIN `<new>`; trade the current listing"*.

**Properties the tests must pin:**
- **A holding moves:** qty, avg_cost, realised_pnl and opened_at survive on the successor. Total value at the successor's first close equals the predecessor's value scaled by the split, to the paisa.
- **Merge:** if the portfolio already holds the successor, quantities add, avg_cost is weighted and quantized `(14,4)` `ROUND_HALF_UP`, the earlier `opened_at` wins, and an exit plan collision keeps the successor's plan (R-E). Assert each literal.
- **Once-only:** a second call claims nothing (the `instrument_succession_applications` row). Even with a commit inside the loop, the gate survives (M2e's reason for a row, not a lock).
- **Pending orders on the predecessor are cancelled**, reservations released, `cancel_reason = 'corporate_action'`.
- **Order of operations:** a split linked to the predecessor with ex-date = the switch applies before the migration. A fixture with both due at once ends with the split quantity on the successor, not the unsplit one.
- **§4.7 invariants hold through a succession** (extend `test_invariants.py`'s state machine). Cash never negative, holding qty = Σ fills adjusted for actions **and** successions, ledger = derived cash.
- **Model portfolios are admitted:** a `kind = 'model'` portfolio receives a split, a bonus, a dividend and a succession. `_candidate_portfolios`' docstring paragraph "**Only `kind = user`**" is rewritten (not deleted) to say why the filter is now gone and what M3e changed.
- **Validation:** an order on a superseded instrument is refused with the successor named.

**Traps:**
- **Lock order portfolio → holding → order.** A migration touching two holdings rows (predecessor and successor) locks them in ascending id, after the portfolio.
- **`apply_to_portfolio` carries no kind check by design.** Do not add one. The filter lives in selection.
- **Archived portfolios:** a succession, like a split, must migrate an archived portfolio's holding (M2e's Ruling 19 reasoning: an unscaled holding is wrong forever). It credits nothing.
- `settle_watch_entry` after the commit, never before (exit_plans.py's Redis-after-Postgres discipline).
- **The DP charge's statefulness is untouched.** This task books no fill.

- [ ] **Steps 1–4:** Failing tests, watch them fail, implement, then run `uv run pytest tests/trading tests/worker -q` and watch it pass.
- [ ] **Step 5: Commit**, then sabotage:

| sabotage | must fail |
|---|---|
| restore `Portfolio.kind == PortfolioKind.USER` | the model-portfolio split test |
| migration before split on a same-day pair | the order-of-operations test |
| merge sums qty but keeps the predecessor's avg_cost | the weighted-avg_cost literal |
| `ROUND_HALF_UP` → `ROUND_HALF_EVEN` in the merge | the avg_cost tie fixture. **May not fire** unless the fixture has a fifth-decimal 5 with an even fourth. Build one |
| skip the application row | the once-only test |
| no cancel of predecessor pending orders | the cancel test |
| archived portfolios excluded | the archived-migrates test |

- [ ] **Step 6:** Commit. Message: why a holding must leave an instrument that will never print again.

---

# Phase B — the Arena

## Task 4: The book visible to `select`, a stateless `clenow_momentum`, and one rebalance planner

**Model: most capable (opus).** It changes the `Strategy` contract's data argument and extracts the rule that turns weights into orders, which both the backtester and the live book will share.

**Files:**
- Modify: `backend/src/paperbull/research/pit.py` (`held`), `research/entrants/clenow_momentum.py`, `research/backtest.py` (`_rebalance` calls a new pure `plan_rebalance`; `_rebalance_bucket` becomes public `rebalance_bucket`)
- Test: `backend/tests/research/test_pit.py`, `test_clenow_momentum.py`, `test_backtest.py`, `test_rebalance_plan.py` (new)

**Interfaces:**
- Consumes: `_Simulation._rebalance(day, positions, equity)` (the body to extract), `_target_qty`, `_dont_chase_limit`, `_check_exit_shape`, `_Order`, `Decline`, `DeclineReason`, `FillReason`.
- Produces:
  - `PointInTimeData(session, as_of, *, held: frozenset[int] | None = None)` with a read-only `held` property in `__slots__`.
  - `@dataclass(frozen=True) class PlannedOrder(instrument_id, side, qty, reason, limit: Decimal | None, reference_close: Decimal | None, whole_position: bool, liquidates: bool)`.
  - `def plan_rebalance(*, day, targets: Sequence[TargetPosition], held: Mapping[int, Decimal], closes: Mapping[int, Decimal | None], equity: Decimal) -> RebalancePlan`, where `RebalancePlan(orders: Mapping[int, PlannedOrder], declines: tuple[Decline, ...])`. It is pure: no session, no clock.
  - `def rebalance_bucket(day, schedule) -> tuple[int, int]`, the same function renamed and exported for Task 8.

**Properties the tests must pin:**
- **Equivalence:** `_rebalance` now = `select` + `plan_rebalance`, and every existing backtest test passes **unchanged**. `test_r1_resize.py`'s asserted turnover (1.0334943307) and cost drag (0.0020522604) are the regression oracle.
- `plan_rebalance` emits each of the five shapes (entry, top-up, trim, removal, no-op) and the two signal-time declines (`NO_SIGNAL_BAR` with `qty None`, `BELOW_ONE_SHARE` with `held` both 0 and > 0), with literal quantities.
- **`held` reaches `select` as what filled:** in `run_simulation`, the frozenset a strategy sees on day d equals the positions after d's fills (a spy strategy).
- **Ruling 57 fixed:** invert `test_known_limitation_a_refused_entry_is_bought_after_the_gate_shuts` to assert **no** entry after the gate shuts, and rename it `test_a_refused_entry_is_not_bought_after_the_gate_shuts`.
- **`clenow_momentum` with `data.held is None` raises**, and is stateless. Two `select` calls with the same `PointInTimeData` give identical output, with no instance attribute written (assert `vars(instance)` unchanged).
- Every stateless entrant still works with `held=None`.

**Traps:**
- **A default of `frozenset()` instead of `None` is the silent failure:** clenow with the gate shut would liquidate the book. The `None`-raises test is what prevents it.
- `PointInTimeData` uses `__slots__` and a getter-only `as_of`. `held` follows the same pattern, so it cannot be reassigned mid-`select`.
- The extraction must keep `Decline.trade_date` = the **rebalance** day for the two signal-time reasons (Decline's docstring).
- `_refuse_if_index` is async and stays in the caller. The planner is pure.

- [ ] **Steps 1–4:** Failing tests, watch them fail, implement, then run `uv run pytest tests/research -q` and watch it pass.
- [ ] **Step 5: Commit**, then sabotage:

| sabotage | must fail |
|---|---|
| backtester passes `held` from what `select` *returned* | the spy test, and the renamed Ruling 57 test |
| `held` default `frozenset()`; clenow treats empty as no book | the `None`-raises test |
| `plan_rebalance`: a zero-target held name labelled `REMOVAL` | the BELOW_ONE_SHARE-with-held test (M3c Ruling 23) |
| target denominator without `CASH_BUFFER` | `test_r1_resize.py`'s turnover literal |
| `Decline.trade_date` = fill day for `NO_SIGNAL_BAR` | the signal-day-decline test |

- [ ] **Step 6:** Commit. Message: why the book is passed in rather than remembered.

---

## Task 5: `PointInTimeData.mood()` and `mom_regime`

**Model: most capable (opus).** Its output includes a cadence decision made on a real-data measurement.

**Files:**
- Create: `backend/src/paperbull/research/entrants/mom_regime.py`
- Modify: `research/pit.py` (`mood()`)
- Test: `backend/tests/research/test_pit.py`, `test_mom_regime.py` (new)

**Interfaces:**
- Consumes: `sentiment.mood.repository.mood_on_or_before(session, day) -> MarketMoodDay | None` (`trade_date`, `score NUMERIC(5,2)`, `regime` `risk_off|neutral|risk_on`, `null_reason`). Task 4's `rebalance_bucket`. `Nifty200Momentum30` in `entrants/momentum.py`.
- Produces: `@dataclass(frozen=True) class MoodReading(trade_date: date, score: Decimal, regime: str)`. `async def mood(self) -> MoodReading | None`: the row for **exactly** `as_of`, scored; otherwise `None`. `class MoodUnavailable(LookupError)`. `MomRegime` (`code = "mom_regime"`, `horizon = POSITIONAL`, `rebalance = WEEKLY` unless Step 5 rules otherwise), and `MOM_REGIME: Strategy`.

**Properties the tests must pin:**
- **`mood()` is point-in-time, behaviourally:** rows dated after `as_of` change nothing. A row for `as_of − 1` with none for `as_of` gives `None`, never the earlier row (R-H). **It delegates, so the AST fence cannot see it. Say so, and this test is its cover** (the M3b deferred note's requirement).
- `mood()` of a NULL-score row is `None`.
- **Risk-off → `[]`; neutral and risk-on → the replica's selection.** The selection is computed from a `PointInTimeData` dated at the **first session of `as_of`'s semiannual bucket**, so two weeks in one half-year return the same names. Assert the dated hand-off with a spy, not only the output.
- **Missing mood raises `MoodUnavailable`.** There is no stub and no default regime.
- Weights equal `nifty200_mom30`'s for the same bucket (literal).

**Traps:**
- **Do not stub a mood value** (M3c and M3b deferred notes). A fixture writes real `market_mood_daily` rows.
- The bucket's first session is the first **market** session (from candles), not the first calendar day of January/July.
- The inner selection's `PointInTimeData` must carry `held=None` or the outer `held`. The replica ignores it either way. Do not pass a book dated differently from the inner `as_of`.

- [ ] **Steps 1–4:** Failing tests, watch them fail, implement, then run `uv run pytest tests/research -q` and watch it pass.
- [ ] **Step 5 (measurement, read-only, after O3):** Run `mom_regime` at weekly and at monthly cadence, and `nifty200_mom30`, over 2022-01-03 → latest. Record CAGR, max drawdown, turnover, cost drag and fills per year for all three. **Keep weekly** unless monthly's cost drag is lower by more than its drawdown protection is worse. Record the comparison and the decision as a ruling. **Also count candle sessions in the window with no `market_mood_daily` row.** Pre-flight 6 predicts 0. A non-zero count is a finding.
- [ ] **Step 6: Commit**, then sabotage:

| sabotage | must fail |
|---|---|
| `mood()` uses `mood_on_or_before` without the exact-date check | the yesterday-only test |
| risk-off returns the selection at half weight | the risk-off literal |
| inner selection dated at `as_of`, not the bucket start | the same-names-within-a-half-year test |
| `MoodUnavailable` caught and treated as neutral | the raises test |

- [ ] **Step 7:** Commit. Message: why "scaled to cash" is zero, and the measured cadence.

---

## Task 6: Arena storage — migration `0023`, the `recommendations` package, ORM and repositories

**Model: cheapest tier (haiku).** It is a transcription of the DDL below into a migration, ORM classes and plain upserts/reads, with a migration round-trip test as its oracle.

**Files:**
- Create: `backend/alembic/versions/0023_arena.py`, `backend/src/paperbull/recommendations/__init__.py`, `recommendations/arena/__init__.py`, `recommendations/arena/models.py`, `recommendations/arena/repository.py`
- Modify: `Makefile` (`coverage-domain`: `for pkg in market_data trading research sentiment recommendations`, its `--cov` list too, and its comment)
- Test: `backend/tests/recommendations/__init__.py`, `tests/recommendations/test_arena_repository.py`, `tests/alembic/test_migrations.py` (auto)

**The DDL (R-P):**
- `strategies(code VARCHAR(32) PK, name TEXT NOT NULL, horizon VARCHAR(16) NOT NULL CHECK (horizon IN ('swing','positional','long_term','benchmark')), rebalance VARCHAR(16) NOT NULL, description TEXT NOT NULL, is_ml BOOLEAN NOT NULL DEFAULT false, enabled BOOLEAN NOT NULL DEFAULT true, updated_at TIMESTAMPTZ NOT NULL)`
- `strategy_backtests(id BIGINT IDENTITY PK, strategy_code VARCHAR(32) NOT NULL REFERENCES strategies, window_kind VARCHAR(8) NOT NULL CHECK (window_kind IN ('oos','extended')), run_at TIMESTAMPTZ NOT NULL, data_snapshot_date DATE NOT NULL, oos_start DATE NOT NULL, oos_end DATE NOT NULL, cagr NUMERIC(16,10) NOT NULL, max_drawdown NUMERIC(16,10) NOT NULL, recovery_days INTEGER, recovered BOOLEAN NOT NULL, volatility NUMERIC(16,10) NOT NULL, sharpe NUMERIC(16,10) NOT NULL, hit_rate NUMERIC(16,10) NOT NULL, avg_win NUMERIC(16,10) NOT NULL, avg_loss NUMERIC(16,10) NOT NULL, turnover NUMERIC(16,10) NOT NULL, cost_drag NUMERIC(16,10) NOT NULL, trades INTEGER NOT NULL, calendar_returns JSONB NOT NULL, declines JSONB NOT NULL, equity_curve JSONB NOT NULL, UNIQUE (strategy_code, window_kind, oos_start, oos_end))`
- `strategy_champions(id BIGINT IDENTITY PK, horizon VARCHAR(16) NOT NULL, ranking VARCHAR(16) NOT NULL CHECK (ranking IN ('default','max_return')), strategy_code VARCHAR(32) REFERENCES strategies, since DATE, decided_at TIMESTAMPTZ NOT NULL, basis VARCHAR(16) NOT NULL CHECK (basis IN ('walk_forward','live_monthly')), backtest_id BIGINT REFERENCES strategy_backtests, rationale JSONB NOT NULL, CHECK ((strategy_code IS NULL) = (since IS NULL)))`, plus an index on `(horizon, ranking, decided_at DESC)`
- `model_signals(id BIGINT IDENTITY PK, portfolio_id INT NOT NULL REFERENCES portfolios ON DELETE CASCADE, signal_date DATE NOT NULL, fill_date DATE NOT NULL, instrument_id INT NOT NULL REFERENCES instruments ON DELETE RESTRICT, side VARCHAR(4) NOT NULL, qty NUMERIC(18,8), whole_position BOOLEAN NOT NULL, reason VARCHAR(16) NOT NULL, weight NUMERIC(12,6), reference_close NUMERIC(14,4), dont_chase_limit NUMERIC(14,4), reference_open NUMERIC(14,4), status VARCHAR(10) NOT NULL CHECK (status IN ('pending','filled','declined')), decline_reason VARCHAR(24), held_at_decline NUMERIC(18,8), order_id BIGINT REFERENCES orders ON DELETE SET NULL, created_at TIMESTAMPTZ NOT NULL, resolved_at TIMESTAMPTZ, UNIQUE (portfolio_id, signal_date, instrument_id), CHECK ((status = 'declined') = (decline_reason IS NOT NULL)), CHECK ((status = 'filled') = (order_id IS NOT NULL)))`
- `arena_model_runs(portfolio_id INT REFERENCES portfolios ON DELETE CASCADE, session_date DATE, filled INT NOT NULL, declined INT NOT NULL, signalled INT NOT NULL, snapshot BOOLEAN NOT NULL, completed_at TIMESTAMPTZ NOT NULL, PRIMARY KEY (portfolio_id, session_date))`
- `CREATE UNIQUE INDEX uq_portfolios_active_model ON portfolios (strategy_code) WHERE kind = 'model' AND status = 'active'`

**Interfaces produced:** ORM classes for the five tables (declaring every named constraint and index, as `PortfolioSnapshot` does). `RATIO_SCALE = Decimal("0.0000000001")`. Upserts and reads for each: `upsert_strategies`, `upsert_backtest` (on the unique key), `latest_backtests(window_kind)`, `append_champion`, `latest_champions()`, `insert_signals`, `pending_signals(portfolio_id, fill_date)`, `resolve_signal`, `last_run_session(portfolio_id)`, `record_run`. **Every Decimal in JSONB is a string**, never a float (M3b's `upsert_days` pattern).

**Properties:** every named CHECK rejects its bad row (one test each, asserting the constraint name). The partial unique index rejects a second **active** model portfolio for a code and admits one after the first is archived. A ratio round-trips through `from_float` → NUMERIC → `to_float` to the same `round(x, 10)`. JSONB curves keep `"1000000.00"`'s trailing zeros.

**Traps:** a migration auto-test exists for downgrade/upgrade. Make `downgrade` drop in reverse dependency order. `strategy_code` is `String(32)`, matching `portfolios.strategy_code`. **Do not apply `0023` to `paperbull`** (O4 is owner-gated).

- [ ] **Steps 1–4**, then `uv run pytest tests/recommendations tests/alembic -q`.
- [ ] **Step 5: Commit**, then sabotage: drop each of the three status/decline/order CHECKs (each its own test); make the partial index non-partial (the archive-then-relaunch test); serialise a curve value as a float (the trailing-zeros test).
- [ ] **Step 6:** Commit. **Stop for O4** before any later task commits a schedule entry.

---

## Task 7: Curve statistics, the entrant registry, and the backtest cycle

**Model: standard (sonnet).**

**Files:**
- Create: `backend/src/paperbull/research/curve_stats.py`, `recommendations/arena/registry.py`, `recommendations/arena/backtests.py`
- Modify: `worker/tasks.py`, `worker/celery_app.py` (`arena-backtest-semiannual`, only after O4), `Makefile` (`arena-backtest [WRITE=1] [WINDOW=oos|extended|both]`, no `up` dependency)
- Test: `backend/tests/research/test_curve_stats.py`, `tests/recommendations/test_registry.py`, `test_backtests.py`, `tests/worker/test_worker.py`

**Interfaces:**
- Consumes: `run_simulation`, `score_curve`, `BacktestRun` (`equity_curve`, `fills`, `declines`), `TRADING_DAYS_PER_YEAR`, `_statistics` (share, do not copy, its return-series arithmetic), `rates_for`, `load_series(…, keys.NIFTY_50, …)`, `BENCHMARK_CODES`. Task 6's repository.
- Produces:
  - `CurveStats(volatility: float, recovery_days: int | None, recovered: bool, calendar_returns: tuple[YearReturn, ...])` and `def curve_statistics(curve) -> CurveStats` (R-O).
  - `ENTRANTS: tuple[EntrantSpec, ...]`, each holding `code`, `name`, `description`, a `factory: Callable[[], Strategy]`, `is_benchmark` and `needs_mood`. Exactly the seven codes, **constructed per run** (Ruling 31's instruction, now belt and braces).
  - `OOS_START = date(2022, 1, 3)`, `EXTENDED_START = date(2018, 1, 1)` (R-I).
  - `async def run_cycle(session_factory, *, end: date, windows, clock, write: bool) -> CycleReport`. It runs every enabled entrant. Each simulation runs in its own read-only transaction, and the writes happen in a separate one. `nifty50_bh` is scored by `score_curve` over `index:nifty_50` on the same window. `mom_regime` has no `extended` row.
  - `upsert_strategies` from the registry (`'benchmark'` horizon for `BENCHMARK_CODES`).

**Properties:**
- **Recovery, with literals:** a curve 100 → 80 → 100 recovers in the calendar days between the two 100s. A curve still below its peak at the end reports `recovered = False` and days to the end. With two drawdowns, recovery follows the **maximum** one, not the latest.
- Volatility of a curve with constant daily return is 0. A hand-computable two-return curve gives its literal.
- **Calendar returns** chain across year ends from the last session of the prior year. A partial year is flagged. Pin a window starting mid-year.
- **The registry is exactly the seven codes** (assert the whole tuple). A factory returns a **new** instance on every call.
- **`declines` JSONB** counts by `(reason, held > 0)`. That is the M3c query shape, so "wrong size" and "basket decay" stay distinguishable.
- **Idempotent:** a second `run_cycle` for the same `end` replaces rows on the unique key and does not duplicate them.
- **Read-only during simulation:** a spy session asserts that no INSERT is issued inside a simulation's transaction (research's read-only rule).
- The schedule entry fires at 06:00 IST on Jan 2 and Jul 2. **Ask the crontab for its next fire instant**, as `test_worker.py` does for snapshots, rather than reading its arguments back.

**Traps:**
- **R-A's gate:** `--write` refuses unless a file or flag records that O3 passed. Simplest is a `settings.arena_phase_a_verified: bool` defaulting to `False`, set by the owner. A dry run always works.
- `nifty50_bh` through `run_simulation` reports turnover 0. **Never feed it to the champion as anything but the benchmark** (Ruling 50).
- A `float` CAGR goes to NUMERIC through `from_float(x, RATIO_SCALE)` only.

- [ ] **Steps 1–4**, then `uv run pytest tests/research/test_curve_stats.py tests/recommendations tests/worker -q`.
- [ ] **Step 5: Commit**, then sabotage:

| sabotage | must fail |
|---|---|
| recovery measured from the latest drawdown | the two-drawdown test |
| recovery in trading days | the calendar-days literal |
| registry returns a shared instance | the new-instance test |
| `declines` collapsed to counts by reason only | the held-split test |
| upsert → insert | the idempotence test |
| crontab hour read as UTC | the next-fire-instant test |

- [ ] **Step 6:** Commit. Then O5 (after O3 passes, and with the owner's R-I decision recorded).

---

## Task 8: Model portfolios — launch, and the nightly runner

**Model: most capable (opus).** This is the live-engine runner: the first code to write orders and fills for a portfolio nobody clicked.

**Files:**
- Create: `backend/src/paperbull/recommendations/arena/launch.py`, `recommendations/arena/runner.py`
- Modify: `worker/tasks.py`, `worker/celery_app.py` (`arena-models-2350`, `arena-models-catchup-0715`, only after O4), `Makefile` (`arena-launch [WRITE=1]`, `arena-run [WRITE=1]`)
- Test: `backend/tests/recommendations/test_launch.py`, `test_runner.py`, `test_runner_equivalence.py`, `tests/worker/test_worker.py`

**Interfaces:**
- Consumes: Task 4's `plan_rebalance`, `rebalance_bucket` and `PointInTimeData(held=…)`. Task 6's repository and `model_signals`/`arena_model_runs`. Task 7's `ENTRANTS`. `ledger.append(kind=INITIAL)`, `ledger.balance`. `fills.execute_fill(session, clock, *, order, price, data_quality, rates)` (refuses an archived portfolio, a suspended instrument, an index, an overdraw). `pricing.apply_slippage`, `slippage_fraction`. `costs.py`'s `slipped_price` (match its inputs). `average_daily_traded` at the backtester's `as_of`. `charge_breakdown`, `rates_for`. `snapshots.write_snapshot(session, clock, *, portfolio_id, day, sessions)`. `sessions_for(AssetClass.NSE_EQUITY, session)`. Task 1/3's successions, and `CorporateActionsService.price_factors` for between-signal-and-fill rescaling.
- Produces: `async def launch_models(session, clock, *, write: bool) -> LaunchReport` (R-K: one per enabled non-benchmark code; it refuses a code that already has an active model portfolio). `async def run_models(session_factory, clock, *, through: date | None = None) -> RunReport` (R-L, R-M).

**Properties the tests must pin:**
- **Equivalence, the central property.** For a deterministic fixture strategy, window and ₹10L, launch on day 0 and run the runner session by session. Its fills (date, instrument, side, qty, price, charges) equal `run_simulation`'s for the same window, fill for fill. Its `model_signals` declines equal `BacktestRun.declines` (reason, qty, held). Its final `ledger.balance` equals the simulation's final cash. **Fixture constraints that make this exact, stated in the test:** no dividends (R-N), and no instrument sold twice in a day (`costs.py`'s DP equivalence). Anything else that differs is a defect.
- **Sells before buys, within one session:** a rebalance whose buys need the sells' proceeds fills whole. The same fixture with the order reversed declines `CASH`.
- **Declines create no `Order`** (count `orders` rows).
- **Reconciled:** every fill has `data_quality = 'reconciled'` and the daily open as its slipped reference.
- **Between signal and fill:** a 1:5 split with `ex_date = fill_date` rescales the pending qty ÷ 0.2 and the limit × 0.2, and the fill takes the post-split shares. A succession on `fill_date` re-points the signal to the successor. A removal fills the whole position as held at fill time.
- **Catch-up and idempotence:** two missed sessions process in order. Re-running processes nothing (`arena_model_runs`). Two concurrent `run_models` calls book each session once (portfolio lock + primary key).
- **Retryable stops:** no equity candles for a session → that portfolio stops, retryably (the job fails, not skips). A `needs_mood` entrant due to signal with no mood row → that portfolio stops, the others proceed.
- **Snapshot after fills:** the session's `portfolio_snapshots` row reflects the fills (an upsert over an earlier one).
- **The launch session is a rebalance day.** The launch creates ₹10L with an `initial` ledger entry, `kind = 'model'`, `user_id NULL`, and refuses a duplicate.
- **An exit triple raises** (R-L).
- The two schedule entries fire at 23:50 and 07:15 IST (next-fire-instant test).

**Traps:**
- **Do not call `place_order`.** It needs a live quote and queues for 09:17 (Pre-flight 4). Build the `Order` as `fire_trigger` does and call `execute_fill` under the portfolio lock.
- **Equity for sizing is at the session close, after that session's fills.** That is `_Simulation.run`'s order: execute, then equity, then rebalance. Sizing before the fills is the most likely silent divergence.
- **The DP charge:** the engine's `dp_charge_applies` is stateful. The equivalence fixture avoids a second same-day sell. Do not "fix" `costs.py` here.
- **`execute_fill` raises `OrderNotFillable` on an overdraw.** Check affordability first and record `CASH`, or the backstop turns a §5.6 decline into an exception.
- **Events:** `publish_*` are no-ops for `user_id is None`. Do not route model fills to any socket.
- **A rebalance day is a bucket change from the previous processed session, not from the calendar**, or a catch-up across a bucket boundary rebalances twice.

- [ ] **Steps 1–4**, then `uv run pytest tests/recommendations tests/trading tests/worker -q`.
- [ ] **Step 5: Commit**, then sabotage:

| sabotage | must fail |
|---|---|
| buys before sells | the proceeds-fund-buys test |
| size on equity before the session's fills | the equivalence test |
| declined signal still creates an `Order` | the no-order test |
| `data_quality` LIVE | the reconciled test |
| no rescale between signal and fill | the split-on-fill-date test |
| skip `arena_model_runs` check | the idempotence test |
| rebalance day by calendar bucket of `today` | the catch-up-across-a-boundary test |
| launch session not a rebalance day | the launch-rebalances test |
| a missing mood treated as neutral | the needs-mood stop test |

- [ ] **Step 6:** Commit. **O7 (`make arena-launch WRITE=1`) is the owner's**, after O3 and O5.

---

## Task 9: Live results and champion evaluation

**Model: standard (sonnet).**

**Files:**
- Create: `backend/src/paperbull/recommendations/arena/live.py`, `recommendations/arena/champions.py`
- Modify: `recommendations/arena/backtests.py` (the cycle ends by evaluating, `basis = 'walk_forward'`), `worker/tasks.py`, `worker/celery_app.py` (`arena-champions-monthly`, only after O4), `Makefile` (`arena-champions [WRITE=1]`)
- Test: `backend/tests/recommendations/test_live.py`, `test_champions.py`, `tests/worker/test_worker.py`

**Interfaces:**
- Consumes: `portfolio_snapshots` for model portfolios, `fills` (`charges_total`) and `model_signals.reference_open` (slippage), `score_curve`, `curve_statistics`, `choose_champion(entrants, *, horizon, max_return, incumbent)`, `Entrant(code, horizon, backtest, live, live_months)`, `LIVE_WEIGHTING_MONTHS`. Task 6's `latest_backtests('oos')` and `latest_champions()`.
- Produces: `async def live_result(session, portfolio_id) -> LiveResult` (a `BacktestResult` from `score_curve`, `live_months` = whole months since the first snapshot, `return_since_launch`, `cost_drag` per R-N, and `CurveStats`). `async def evaluate(session, clock, *, basis, write) -> list[ChampionRow]`, one per (horizon ∈ swing/positional/long_term) × (ranking ∈ default/max_return).

**Properties:**
- **`Entrant.horizon` is read from the strategy**, through the registry factory, never supplied by hand. That closes the M3c deferred "`Entrant.horizon` is supplied by the caller" item.
- **The incumbent is the latest stored row's code** for the key. `since` carries forward while the code is unchanged and resets on a change (pin both).
- **Swing has a `None` champion** stored as a NULL-code row with its reason (Ruling 60).
- **`nifty50_bh` is never champion** in either view, even with a live row (Ruling 50 via `BENCHMARK_CODES`).
- **Live under 12 months:** `live` is passed but `effective_cagr` ignores it (champion.py already does). The stored rationale says `live_weighted: false`.
- **Live cost drag:** a fixture with known charges and slippage gives its literal.
- `rationale` JSONB carries `cagr`, `max_drawdown`, `constraint_met`, `incumbent_retained`, `live_weighted`, `basis` and `backtest_id`, all as strings.

**Traps:** `choose_champion` raises on a duplicate code, so build one `Entrant` per code. The M3c owner-decision rules (worse-of-two drawdown, never-traded) now act on stored figures, so restate them in the rationale field names (`effective_drawdown`) so the leaderboard can show *which* drawdown excluded an entrant.

- [ ] **Steps 1–4**, then `uv run pytest tests/recommendations -q`.
- [ ] **Step 5: Commit**, then sabotage: incumbent ignored (the hysteresis-retains test); `since` reset on every evaluation (the carry-forward test); `horizon` hard-coded for one entrant (the read-from-strategy test); `live_months` counted in sessions/21 (the whole-months literal); the benchmark admitted (the never-champion test).
- [ ] **Step 6:** Commit. Then O6.

---

## Task 10: The Arena API

**Model: standard (sonnet).**

**Files:**
- Create: `backend/src/paperbull/recommendations/arena/routes.py`
- Modify: `api/app.py` (include the router), `frontend/src/api/schema.ts` (regenerated by `make api-types`, never hand-edited)
- Test: `backend/tests/recommendations/test_routes.py`

**Interfaces:**
- Consumes: Task 6's reads, Task 9's `live_result`, `trading/benchmark.py`'s `index_on_shared_base`/`benchmark_series` (one definition of "indexed to 100"), and `api/deps.py`'s `current_session` (`Authed`) dependency.
- Produces:
  - `GET /api/v1/arena?horizon=all|swing|positional|long_term&ranking=default|max_return&mode=backtest|live` → `{mode, ranking, window: {kind, start, end}, rows: [...], curves: {base_date, series: [{code, points: [{date, indexed}]}], benchmark: [...]}, extended: {window, rows} | null}`.
    - Each row: `code`, `name`, `horizon`, `is_benchmark`, `rank` (null for the benchmark), `cagr` (null in live under 12 months), `return_since_launch` (live), `max_drawdown`, `recovery_days`, `recovered`, `volatility`, `sharpe`, `turnover`, `cost_drag`, `trades`, `constraint_met`, `is_champion`, `champion_since`, `live_months`.
    - **Every figure is a string.**
  - `GET /api/v1/arena/strategies/{code}`: the description, rebalance, horizon, both windows' rows with `calendar_returns` and the `declines` summary, the live summary, the model portfolio's current holdings (symbol, qty, weight at last close), and the latest rebalance's `model_signals` including `not_taken` with reasons. 404 for an unknown code.

**Properties:**
- Ranked by CAGR descending within the view. In the default view an over-limit entrant **is listed** with `constraint_met: false` (§8: "constraint badge"), never hidden. The benchmark is listed, unranked, and never `is_champion`.
- The champion marker comes from `strategy_champions` for the requested ranking, never recomputed in the route.
- Curves are indexed on one shared base date, server-side (the M2d lesson in `benchmark.py`'s docstring).
- 401 without a session. No `/portfolios/{id}` route returns a model portfolio (regression test with a model portfolio's id).
- `api-types-check` passes. Any change to a response model regenerates `schema.ts`.

**Traps:** a `Decimal` in a Pydantic model serialises as a string only with the project's existing pattern. Copy it from `trading/routes.py`, not from memory. A field given a default drops out of OpenAPI's `required` (M3b Task 8's finding).

- [ ] **Steps 1–4**, then `uv run pytest tests/recommendations -q && make api-types-check`.
- [ ] **Step 5: Commit**, then sabotage: hide over-limit rows in the default view (the badge test); recompute the champion in the route (seed a stored champion that is not the CAGR leader → the marker test); index each curve to its own first point (the shared-base test); drop auth (the 401 test).
- [ ] **Step 6:** Commit.

---

## Task 11: The Track record page — the Arena leaderboard tab

**Model: standard (sonnet).**

**Files:**
- Create: `frontend/src/pages/TrackRecordPage.tsx`, `frontend/src/components/ArenaLeaderboard.tsx`, `frontend/src/components/ArenaCurves.tsx`, `frontend/src/api/arena.ts` (+ `.test.tsx` beside each), `frontend/e2e/arena.spec.ts`
- Modify: `frontend/src/App.tsx` (the `track-record` route replaces `ComingSoonPage`)

**Interfaces:**
- Consumes: Task 10's routes and generated types. `formatPct`/`formatMoney` in `src/lib/money.ts`. `EquityCurve.tsx`'s series-building pattern (`toBenchmarkSeries` gaps as whitespace points). `renderWithProviders`, `mockFetch`. `e2e/equity-curve.spec.ts`'s `psql` seeding into `paperbull_e2e`.
- Produces: a page with a tab bar. **Arena leaderboard** is the only live tab, and the M3d tabs are absent, not stubbed. Inside the tab:
  - a Default / Max-return toggle and a Backtest / Live toggle;
  - a table (rank, strategy, horizon, CAGR after costs, max drawdown, recovery time, cost drag, constraint badge, champion marker with "since");
  - the benchmark row visually distinct;
  - an "Extended history (2018 →, not used for ranking)" disclosure;
  - in live mode under 12 months, "Return since launch" with CAGR shown as "—";
  - the overlay chart: one line per entrant plus Nifty 50, legend toggles.

**Properties (Vitest):** rows render in server order (no client sort). The toggles change the query key. The constraint badge renders from `constraint_met`, **never from comparing `max_drawdown` to 25 on the client**. The champion marker renders from `is_champion`. Live under 12 months shows "—" for CAGR. Figures render as sent (no `Number()` arithmetic beyond chart plotting, which `EquityCurve.tsx` already does with `Number()` for the chart's sake). The U+2212 minus is used for negative figures.

**Properties (Playwright):** seed `strategies`, two `strategy_backtests` rows and a `strategy_champions` row into `paperbull_e2e` with fixed literals. Log in, open Track record, and see the champion marker on the seeded code. Toggle Max-return and see the seeded max-return champion.

**Traps:** an e2e migration must exist in `paperbull_e2e` (Playwright's own setup migrates it; confirm, do not assume). A hyphen passes `toHaveTextContent("-8.20")` where U+2212 would not.

- [ ] **Steps 1–4**, then `make frontend-check` and `cd frontend && npx playwright test e2e/arena.spec.ts`.
- [ ] **Step 5: Commit**, then sabotage: client-side sort (the server-order test); badge from a client comparison against 25 (seed `constraint_met: false` with `max_drawdown "0.2400"` → the badge test); hyphen for minus; e2e seed code mismatch.
- [ ] **Step 6:** Commit.

---

## Task 12: The ruling log, the deferred note, docs, and the gate

**Model: standard (sonnet).**

**Files:**
- **Create first:** `docs/superpowers/notes/<date>-m3e-rulings.md`
- Create: `docs/superpowers/notes/<date>-m3e-deferred.md`
- Modify: `README.md` (an "Arena leaderboard and model portfolios (M3e)" section, plus corrections to the M3c Strategy Arena section, whose figures Phase A made stale); `.claude/skills/paperbull/SKILL.md` (state table); `references/phases.md` (M3e's state, what's next); `references/architecture.md` (`recommendations/`, `chains.py`, `curve_stats.py`, successions); `references/constraints.md` (any new binding rule, e.g. "an instrument id is not a company: follow `instrument_successions`"); `references/test-discipline.md` (any new catalogue entry)

- [ ] **Step 1: Write the ruling log FIRST, from the ledger** `.superpowers/sdd/2026-12-03-m3e-model-portfolios-leaderboard/progress.md`. The ledger is git-ignored and does not survive the branch. Include R-A to R-R, each with any amendment a task made, plus every ruling the tasks added. **Enumerate the ledger's rulings yourself and report the count.** Trust no count quoted anywhere, this plan included. These must be unmistakable, because each changes a figure someone reads:
  - **Pre-flight 1's contamination and O3's before/after table.** Every pre-M3e real-data backtest figure (the M3c README's, any note's) was wrong by the frozen share.
  - **The OOS window the owner chose** (R-I) and why.
  - **R-L:** model fills are reconciled daily-open fills, not live fills.
  - **R-H's cadence measurement** (Task 5 Step 5).
  - **R-O's departure** from M3c Ruling 59's "new `BacktestResult` field".
- [ ] **Step 2: The deferred note.** Each item names a blocker and an owner:
  - demergers (R-F), with the measured liquid list;
  - the index-candle calendar leak, measured inert, with its query;
  - dividends in the backtester (R-N), owner's call;
  - live exit plans for model portfolios (R-L), owner M4;
  - breadth's split/succession exposure (M3b's breadth reads linked factors per instrument id, so successions reset its 200-DMA eligibility), owner: whoever next refits the mood score;
  - the 17 review-list successions;
  - the `BENCHMARK_CODES` marker staying in `champion.py`;
  - `costs.py`'s DP statefulness (unchanged).
- [ ] **Step 3: README**: what the leaderboard ranks and on which window; the commands (`successions`, `arena-backtest`, `arena-champions`, `arena-launch`, `arena-run`) with their dry-run defaults; when live weighting begins. **Correct the M3c section's figures**, or mark them pre-Phase-A.
- [ ] **Step 4: The gate**, as individual legs. **Never `make check` or `make e2e`.**

```bash
cd backend && uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run pytest
make coverage-domain          # five packages now: market_data, trading, research, sentiment, recommendations — each ≥ 90, no floor lowered
make api-types-check
make frontend-check
cd frontend && npx playwright test
```

  Report every leg's tail and the per-package coverage figures.
- [ ] **Step 5:** Commit. Message: what the milestone leaves for the owner to run or decide.

---

## The real-data steps (not part of any task's tests)

The controller runs the ungated ones. Gated ones wait for the owner's yes. **No schedule entry is committed before the migration its job reads is applied.**

| # | after | step | command | gate |
|---|---|---|---|---|
| O1 | Task 1 | apply `0022` | `cd backend && uv run alembic upgrade 0022` | **owner** (migration) |
| O2 | O1 | store successions; re-link actions | `make successions WRITE=1` | controller (re-runnable). Print the review list and the post-go-live relinks |
| O3 | Tasks 2–3 | **Phase A exit measurement** | Task 2 Step 6 (read-only) | controller runs. **Owner reads it and decides R-I's window** |
| O4 | Task 6 | apply `0023` | `uv run alembic upgrade head` | **owner** (migration). Precedes every Phase B schedule commit |
| O5 | Task 7, O3 passed | first backtest cycle | `make arena-backtest WRITE=1` (~15 min, Pre-flight 2) | controller, once `arena_phase_a_verified` is set |
| O6 | Task 9 | first champion evaluation | `make arena-champions WRITE=1` | controller |
| O7 | Task 8, O5 | **launch the six model portfolios** | `make arena-launch WRITE=1` | **owner** (starts the live record; ₹10L each) |

Record O3's and O5's outputs in the ledger with the queries that reproduce them:

```sql
SELECT strategy_code, window_kind, oos_start, oos_end, cagr, max_drawdown, recovery_days, cost_drag, trades FROM strategy_backtests ORDER BY window_kind, cagr DESC;
SELECT horizon, ranking, strategy_code, since, basis, decided_at FROM strategy_champions ORDER BY decided_at DESC LIMIT 6;
```

---

## Decisions that are the owner's

1. **Whether Phase A ships inside M3e or as its own milestone first** (R-A). It fixes a defect that also affects user portfolios and every research figure, so it may deserve its own merge and review.
2. **The ranking window** (R-I): 2022-01-03 → (default; all seven entrants comparable; misses 2018 and 2020) or 2018-01-01 → (`mom_regime` excluded from the champion until comparable). Decide on O3's clean figures, not Pre-flight 1's contaminated ones.
3. **When to launch the live model portfolios** (O7, R-K). Six portfolios × ₹10L, no backfill. The launch date fixes which market the first live year measures.
4. **`mom_regime`'s reading of "scaled to cash"** (R-H): full cash by default.
5. **Dividends:** credited live, absent from the backtest (R-N). Keep the tilt, or schedule a backtester change.
6. **M3c's two beyond-spec champion rules now act on real figures**: the worse-of-two live drawdown gate, and "never traded → not champion". `2026-11-24-m3c-deferred.md` asks the owner to keep or reverse them, and that question becomes live with O6.

Compute is **not** an owner decision: a full cycle is about 15 minutes twice a year, and the nightly runner takes seconds (Pre-flight 2).

---

## Self-review against the spec

- **§4.6** *"One per Strategy Arena entrant, kind = model, ₹10L, same engine"* → Tasks 6, 8 (R-K, R-L). The engine's `execute_fill`, charges, ledger, locks and invariants are used unchanged. The fill *trigger* is the daily open booked in the evening, because the deployment has no intraday open for unwatched names (Pre-flight 4). `nifty50_bh` gets none, since an index is not tradeable.
- **§5.7** *"the same paper-trading engine"* → Task 8's equivalence property, which ties the live book to the backtester fill for fill on a fixture.
- **§5.7 interface** → Task 4 keeps `select(as_of, data)` and passes the book through `data` (R-G).
- **§5.7 entrants** → `mom_regime` ships (Task 5, R-H). `quality50` (fundamentals) and the `ml_*` entrants (M4) stay blocked, as M3c recorded.
- **§5.7 metrics** *"walk-forward out-of-sample … and separately for live"*: CAGR, max drawdown, **recovery time**, volatility, Sharpe, calendar-year returns, turnover and cost drag → Tasks 7 and 9 (R-I, R-N, R-O). Recovery time closes M3c Ruling 59.
- **§5.7 champion rule**, default and max-return, hysteresis, live weighting, *"re-evaluated after each walk-forward cycle and monthly on live results"* → Task 9, on `champion.py` unchanged (R-J). `strategy_champions` is keyed as §7 says.
- **§5.7 leaderboard** *"all entrants ranked by CAGR after costs, drawdown column, constraint badge, toggle …, equity curves overlaid vs Nifty 50"* and **§8.1** *"… max drawdown, recovery time, cost drag, constraint badge, current champion marker, Default / Max-return ranking toggle, overlaid equity curves vs Nifty 50"* → Tasks 10–11, every column named.
- **§5.6** *"logged `not_taken` with reason"*; *"Live and backtested results are always displayed separately"* → `model_signals` (Task 6/8) and the mode toggle. No backfill (R-K).
- **§7** `portfolios` (model rows), `strategies`, `strategy_backtests` (every listed column; `equity_curve_ref` realised inline, R-P), `strategy_champions` → Tasks 6–9.
- **§8.2** `GET arena?horizon=&ranking=&mode=`, `GET arena/strategies/{code}` → Task 10.
- **§9.2** ownership → R-R; `/portfolios` still refuses model portfolios.
- **§9.3** integration on testcontainers, Celery jobs, the no-lookahead tests for the new accessors (`chain_at`, `mood()`, `held`) → Tasks 2, 4, 5. Property tests of §4.7 through a succession → Task 3.
- **§3.4 / §4.5** corporate actions and frozen holdings → Tasks 1 and 3 make a split that changes ISIN a continuation, not a freeze. Demergers stay a priced gap (R-F).
- **§10 M3** *"entrant model portfolios … Track record + Arena leaderboard"* → this plan. *"nightly/rebalance recommendation generation, Recommendations page"* → M3d, which can now read `strategy_champions` and each champion's `model_signals` for its picks.
- **Every item M3c's and M3b's deferred notes assigned to this plan** is placed:
  - the `Strategy` protocol change and Ruling 57 → Task 4;
  - the stateful singleton (Ruling 31) → Tasks 4, 7;
  - recovery time (Ruling 59) → Task 7;
  - `Entrant.live`/`live_months` populator → Task 9;
  - `Entrant.horizon` from the strategy → Task 9;
  - the index-candle calendar leak → measured inert, deferred with its query (R-D);
  - `mom_regime` and `PointInTimeData.mood()` with its behavioural PIT test → Task 5;
  - the wake-up herd → R-M's catch-up design.
