# ISIN Successions Implementation Plan — one company, one price history

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking. The live ledger is `.superpowers/sdd/2026-12-05-isin-successions/progress.md`.

**Goal:** When NSE moves a listing to a new ISIN, PaperBull keeps treating it as the same company.
- Corporate actions follow the move.
- Research reads one continuous, adjusted price history across it.
- The live engine moves every portfolio's holdings, exit plans, pending orders and watchlist entries onto the new instrument.
- Model portfolios (`kind = 'model'`) are admitted to the corporate-action applier.

**Exit criterion:** frozen value ≤ 1 % of final equity for every M3c portfolio entrant, in every measured window. The milestone also records clean ten-year figures for each M3c entrant as measurements.

**Why this milestone exists.** The owner split it out of M3e on 2026-12-05 (decision 1). M3e's pre-flight found that a face-value split usually issues a new ISIN. `instruments` is keyed by ISIN, so the series is cut in two, and the backtester carries a held name at its pre-split close forever. On 2018–2026 runs, frozen positions are **58.6 % of `nifty200_mom30`'s final equity and 75.3 % of `clenow_momentum`'s**. Every multi-year real-data figure published so far is contaminated. The live engine would do the same to any portfolio holding a stock through such a split, about five times a month. **M3e depends on this milestone being merged.**

**Architecture:**
- **`market_data`** (owns instruments and corporate actions) gains `instrument_successions` (old instrument → new instrument, with an optional reviewed factor) and a corporate-action linker that follows them.
- **`research`** reads chains: a stitched, adjusted series across each succession. The universe treats a superseded predecessor as replaced, not delisted. The backtester names positions by the chain's head, so a position is never stranded.
- **`trading`** migrates holdings across a succession for every portfolio, user and model, active and archived. It admits `kind = 'model'` to the corporate-action applier. It refuses new orders on a superseded instrument.

**Tech Stack:** Python 3.12, SQLAlchemy 2 async, Alembic, pytest + Hypothesis + testcontainers, ruff, `mypy --strict`. No frontend change: a migrated holding renders through the existing screens (Task 4 says what the user sees).

**Spec:** `docs/superpowers/specs/2026-09-14-paperbull-design.md`. Sections used:
- §3.4 (corporate actions, applied once, tracked);
- §4.5 (*"Suspended/delisted holdings: frozen, valued at last traded price, not sellable"*: a successor is neither);
- §4.6 (model portfolios use the same engine);
- §4.7 (invariants, enforced by property tests);
- §5.7 (*"survivorship-free Bhavcopy universe, adjusted prices"*);
- §7 (`instruments`, `corporate_actions`, `holdings`);
- §9.3 (no-lookahead, property tests, integration);
- §10 (M3).

**Prior notes:**
- `docs/superpowers/plans/2026-12-03-m3e-model-portfolios-leaderboard.md`, the pre-flight that found this;
- `docs/superpowers/notes/2026-11-22-m3c-rulings.md` (Rulings 7/8, 55, 56: the turnover window and tie-break this changes);
- `2026-11-24-m3c-deferred.md` (GOLDBEES unit splits unmeasured; ETF `listing_date` NULL);
- `2026-10-30-m2e-rulings.md` and `trading/corporate_actions.py`'s module docstring (the applier this extends, Ruling 19 on archived portfolios);
- `2026-12-02-m3b-deferred.md` (breadth's unlinked actions).

---

## Global Constraints

Every task's requirements implicitly include this section.

- **Never run `make check`, `make e2e`, `make up` or `make backfill`.** Run the gate legs individually (Task 6 lists them).
- **Writes to `paperbull` are allowed; migrating it needs the owner's yes** (`CLAUDE.md`). **Applying `0022` is owner-gated (O1).** On top of that, the owner's decision for this milestone: **every real-data write is preceded by a dry run on the real DB** (O2), whose report is read before the write (O3). That covers storing successions, re-linking actions and migrating holdings. The live worker and beat mount `./backend`, so a committed job hook is live on the next tick. **No hook that reads `instrument_successions` may be committed before O1.**
- **Never touch Redis db 0 or 1, or ports 8000/5173.** Testcontainers are safe.
- **Every correctness test runs on deterministic fixtures.** A figure from `paperbull` is a measurement, reported with its query or command and its date.
- **Money and quantities are `Decimal`, `ROUND_HALF_UP`, at the column's scale:** `holdings.qty` `(18,8)`, `avg_cost` `(14,4)`, `price_factor` `(20,10)`. **`price_factor` is the reciprocal:** `qty ÷ factor`, `avg_cost × factor` (`constraints.md`). Read `trading/corporate_actions.py`'s docstring before touching a price.
- **Lock order portfolio → holding → order.** Research is read-only against engine tables. The clock is the injected `Clock`.
- **An index is not tradeable.** Successions are `nse_equity` only.

### The sabotage protocol

As in every plan here: commit first. Restore with `cp`, never `git checkout --`. `grep -c` the pattern and confirm the module imports. Name the failing test. **A sabotage may not fire: report why, never reshape a fixture until it fires.**

### How this plan specifies tests

Properties and traps, not fixtures. Literals where they are hand-computable.

---

## Pre-flight findings that bind this plan

Measured 2026-12-03 to 2026-12-05 against `paperbull`, every query inside `BEGIN READ ONLY`. Backtests ran through `run_simulation` in read-only transactions that were rolled back, with the scratch scripts in the session scratchpad. `alembic_version` is `0021`.

### 1. Succession pairs

```sql
WITH span AS (SELECT instrument_id, min(trade_date) f, max(trade_date) l FROM candles_daily GROUP BY 1),
days AS (SELECT DISTINCT trade_date d FROM candles_daily),
nextday AS (SELECT d, lead(d) OVER (ORDER BY d) nd FROM days)
SELECT o.id, n.id, o.symbol, o.isin, n.isin, so.l, sn.f
FROM instruments o JOIN instruments n ON n.symbol = o.symbol AND n.id <> o.id
JOIN span so ON so.instrument_id = o.id JOIN span sn ON sn.instrument_id = n.id
JOIN nextday nd ON nd.d = so.l AND nd.nd = sn.f
WHERE o.asset_class = 'nse_equity' AND n.asset_class = 'nse_equity';
```

| measure | count |
|---|---|
| pairs: same symbol, old id's last bar immediately followed by new id's first bar | **420** (399 symbols) |
| … same 9-character ISIN prefix (issuer + security type) | **403** |
| … different prefix | **17, every one an ETF** (`INF…`). Fund-house transfers: NIFTYBEES, GOLDBEES, BANKBEES, PSUBNKBEES and HNGSNGBEES all moved `INF732E…` → `INF204KB…` on 2019-12-20. Several are also unit splits (NV20IETF 0.120, LICMFGOLD 0.010) |
| … price **jumps** at the switch (open ÷ prior close outside 0.9–1.1) | 260: 223 equity (`INE`), 37 ETF |
| … jump covered by a split/bonus with a factor, by symbol or prefix, within 20 days before | 210 of 223 equity; **0 of 37 ETF** |
| … jump **uncovered** | **13 equity** (9 snap to a standard ratio within 5 %: ORIANA 0.205, PSRAJ 0.210, COOLCAPS 0.105, ISHAN 0.035 …) and **37 ETF** (24 snap) |
| … continuous at the switch | 160. In 158 the split went ex on the *old* ISIN within its last 15 sessions, and the ISIN changed later |
| new ISIN's first `prev_close` = old ISIN's raw last close | 420 of 420. The bhavcopy carries no factor |
| switches 2026-09-18 → 11-30 | 12, about five a month. 4 of the 12 new ISINs existed in `instruments` by 09:00 IST on their first session |

**A relayed figure of "412" pairs does not match this measurement.** It is 420 pairs and 403 prefix-matched. Re-derive with the query above rather than trust either number.

**HDFCBANK, the worked case.**
- `INE040A01026` (id 3783) runs to 2019-09-19. On that day it opened at 1,099.90 against a 2,187.75 close: the 1:2 split went ex on the old ISIN.
- From 2019-09-20 it trades as `INE040A01034` (id 927).
- The split is filed under a third ISIN, `INE040A01018`, matching no instrument, so it is unlinked. The 2025-08-26 1:1 bonus is filed under that same third ISIN and is unlinked too.

**MCX.**
- id 3890 runs to 2026-01-01, and id 1425 from 2026-01-02 opens at 0.2029× the old close.
- The 1:5 split is linked to the **old** id.

### 2. The linker

`CorporateActionsService.link_instruments` is a single `UPDATE … WHERE corporate_actions.isin = instruments.isin`. The feed often carries an older ISIN. Actions with `ex_date ≤ 2026-12-03`:

| kind | linked | unlinked | linked to an instrument with no bar in the 7 days before the ex-date, while a same-symbol successor trades on it | linked to an instrument whose first bar is after the ex-date |
|---|---|---|---|---|
| split | 343 | 17 | 21 | 10 |
| bonus | 351 | 47 | 50 | 4 |
| dividend | 11,514 | 1,826 | 1,160 | 36 |
| other | 6,595 | 1,829 | 311 | 72 |

### 3. The damage, measured (pre-repair)

"Frozen value" is the book's holdings at the end of a run, in names whose last removal attempt declined `NO_FILL_BAR`, valued at their last close, divided by final equity (scratch `dead.py` over `run_simulation`):

| entrant | 2018-01-01 → 2026-12-03 | 2022-01-03 → 2026-12-03 |
|---|---|---|
| `nifty200_mom30` | **58.6 %** (9 names; CAGR 0.1197, max DD 0.4190) | 67.3 % (6; CAGR 0.0739, DD 0.3342) |
| `midcap150_mom50` | 13.6 % (9; CAGR 0.1310, DD 0.4626) | 22.5 % (7; CAGR 0.1489, DD 0.2901) |
| `lowvol50` | 41.6 % (9; CAGR 0.0977, DD 0.2753) | 42.6 % (4; CAGR 0.1005, DD 0.1436) |
| `clenow_momentum` | **75.3 %** (12) | not measured |
| `dual_momentum` | 0 frozen, but see below | 0 |

- The frozen names include HDFCBANK (since 2019-09-19), NESTLEIND, MCX, NAUKRI, VBL, HAL and DRREDDY, all still trading under new ISINs.
- `clenow_momentum`'s 10-year run (2016-11-25 →, 478 s) records **2,416 `NO_FILL_BAR` declines on held names**, mostly the same positions re-attempted weekly. CAGR 0.0325, DD 0.2469.
- `dual_momentum` resolves its ETFs by today's ISIN (`INF204KB14I2` etc.), which has no bars before 2019-12-20. **So its pre-2020 history is cash, not a rotation.** The figures above are pre-repair and are not to be quoted as results.
- **A successor has under 253 candles for a year after its switch**, so every momentum and low-volatility replica ignores a split name for twelve months.

### 4. User and model data on superseded instruments: none today

```sql
-- predecessor ids from §1's query
holdings rows on predecessors: 0   (holdings rows in total: 0)
orders on predecessors:        0   (orders in total: 2, both RELIANCE, cancelled/expired)
fills:                         0
watchlist on predecessors:     0   (watchlist rows in total: 0)
exit_plans: 0 · corporate_action_applications: 0 · candles_1m on predecessors: 0
```

The owner's three user portfolios hold nothing. **So the engine migration has no live exposure today.** The plan still defines it fully, because the next switch on a held name is days away. No `kind = 'model'` portfolio exists. `_candidate_portfolios` (`trading/corporate_actions.py`) filters `Portfolio.kind == PortfolioKind.USER`.

### 5. What this milestone does not fix: demergers and continuous-switch actions

- Of 845 one-day closes below 0.6× the previous close (equities, ten years), 464 have no split or bonus within ±3 days by symbol or prefix. 51 of those were liquid (turnover ≥ ₹5 Cr the day before). The large recent ones are demergers: VEDL 2026-04-30, TMPV 2025-10-14, ABFRL 2025-05-22, SKFINDIA 2025-10-15, INDIAGLYCO 2026-09-02, HEGAM 2026-09-07, ALLCARGO 2025-11-12.
- 26 continuous-at-switch pairs carry a jump inside the old series with no action anywhere. That is a missing action, not a succession, and this milestone does not invent one.

---

## Rulings this plan makes

Each says what it costs if wrong. Task 6 copies these and every task ruling into `docs/superpowers/notes/<date>-isin-successions-rulings.md`.

### S-A — A succession is accepted by rule, never by price. Cross-prefix pairs are accepted only from a reviewed file.

**Automatic (`rule = 'auto'`)** requires all of the following:
- both instruments are `nse_equity`;
- same symbol, or the same issuer through `instrument_symbol_changes`;
- the old id's last bar is the market session immediately before the new id's first bar, with the session calendar built from `nse_equity` candles only;
- the **same 9-character ISIN prefix**.

**Manual (`rule = 'manual'`)** comes only from a committed, reviewed file, `backend/src/paperbull/market_data/instruments/successions_reviewed.yaml`. It holds the 17 cross-prefix ETF pairs plus any pair a later dry run flags. Each entry names both ISINs, the effective date, the evidence and the factor (S-B). Everything else goes to a **review list** printed by the dry run and is never stored.

A price-ratio rule is rejected because a crash, a demerger and a split all look alike.

**Cost if wrong:** a true succession with a new issuer prefix is unrepaired until someone adds it to the file. The dry run lists every candidate, so it is visible, not silent.

### S-B — A factor at the switch comes from a linked action, or from the reviewed file, never from a guess.

A switch whose open is outside 0.9–1.1× the prior close needs a factor:
- **Covered:** a split or bonus linked (after S-C) to a chain member, with `ex_date` on the switch day. Its factor is the one applied. The succession stores `price_factor NULL`.
- **Uncovered** (13 equity and 37 ETF today): the succession is stored with `status = 'needs_factor'` and is **neither stitched by research nor applied by the engine** until the reviewed file gives a factor. The dry run proposes one (the open ratio snapped to the nearest standard ratio, with the raw ratio beside it) for a human to accept or correct.

A succession with a reviewed factor stores it in `instrument_successions.price_factor`. Research and the engine treat it exactly like a split dated `effective_date`.

**Cost if wrong:** an uncovered pair stays broken until reviewed. Of the 13 equities, most are small SME-series names. The 37 ETFs matter only to `dual_momentum` (NIFTYBEES and GOLDBEES are cross-prefix *and* continuous at 1.036 and 1.007, so they need no factor, only acceptance).

### S-C — Corporate actions are linked to the chain member that a holder held on the ex-date.

`link_instruments` keeps its exact-ISIN pass. A second pass takes rows still unlinked, plus rows linked to an instrument with no bar on or after `ex_date − 7 days`. It resolves them by symbol or ISIN prefix to **the chain member with a bar on the session before `ex_date`**.
- Both Pre-flight 1 shapes land on the predecessor: the jump at the switch (ex-date = successor's first day) and the continuous switch (ex-date inside the old series).
- A dividend after the switch lands on the successor.
- It never touches an action whose ex-date predates every chain member's first bar.
- **It never changes `applied_at`.** A re-pointed historical action is a research fix and is not re-applied live.

The pass prints every re-link with `ex_date ≥ 2026-09-30`, the first user portfolio's creation, so the owner sees what a live holder could have missed. Pre-flight 4: nothing was held.

**Cost if wrong:** a reused symbol could be re-pointed to an unrelated company. The prefix requirement and the chain (built only from accepted successions) prevent it.

### S-D — Research reads chains, fenced at `as_of`. The backtester names positions by the chain head as of `end`.

- `PointInTimeData.candles`/`candles_since` for an instrument with predecessors **effective on or before `as_of`** returns the predecessors' bars, then its own. They are adjusted by every split, bonus or succession factor of any chain member with an effective or ex date `<= as_of`. **A succession effective after `as_of` is invisible**, the same fence as `_price_factors`.
- `universe_at` drops a predecessor once its successor is effective. That is a *supersession*, so the docstring's "never drop a delisted name" is unchanged.
- `index_universe_at` counts a chain's bars in the market window as one name. M3c Ruling 55's market-window rule is unchanged, and the tie-break moves to the head's `instrument_id`.
- `_Simulation` reads its single `end`-dated price path per **canonical id** (the head as of `end`) and maps every emitted id to it. A held position crosses a switch, and a re-selection of the successor is a resize.
- `dual_momentum`'s ETF legs resolve to the chain member live at `as_of`.

**Cost if wrong:** canonical naming uses a fact known only at `end`. It names positions in the simulation's own price path, which is already `end`-dated by design, and never reaches a strategy. Fills and declines are reported under the canonical id; the docstring says so.

### S-E — The live engine migrates every portfolio on a succession: user and model, active and archived.

Once per (succession, portfolio), gated by an `instrument_succession_applications` row (M2e's row-not-lock pattern), after the 08:45 corporate-action sweep:

| record on the predecessor | what happens |
|---|---|
| **open holding (`qty > 0`), no successor holding** | the row's `instrument_id` is updated **in place**. Its id, `opened_at`, `realised_pnl` and exit plan survive. A reviewed succession factor (S-B) is applied with M2e's `adjust`/`_aligned_plan_figures`, so qty ÷ factor, avg_cost × factor, stop/target × factor. **A factor already applied through a linked action is never applied again** (S-F) |
| **open holding, successor also held** | merged into the successor row: qty summed, avg_cost weighted and quantized `(14,4)` `ROUND_HALF_UP`, realised P&L summed, earlier `opened_at`. The successor's exit plan wins. The predecessor's plan is deleted and its values are recorded on the application row. The predecessor row is left at `qty = 0` |
| **closed holding (`qty = 0`)** | untouched. It is realised history |
| **pending orders** | cancelled through `cancel_order(..., reason=CancelReason.CORPORATE_ACTION)`, reservations released, `order_update` published. The trader re-places on the successor |
| **orders, fills, ledger, snapshots (history)** | untouched. They stay keyed to the predecessor id, which carries the same symbol, so the blotter reads the same. They are immutable records of what happened to that ISIN |
| **watchlist entries** | moved: insert (user, successor) on conflict do nothing, then delete (user, predecessor) |
| **archived portfolios** | holdings migrate (an unmigrated holding is wrong forever, M2e Ruling 19's reasoning). Nothing is credited, and no order is cancelled (none can be pending) |

New orders on a superseded instrument are refused by `validate()`: *"`<symbol>` now trades under ISIN `<new>`; trade the current listing"*. Detection runs after `sync_instruments` (08:00) and after `eod_ingest`. The migration runs in the 08:45 job after actions, and again after `eod_ingest`.

**Cost if wrong:** between a switch and its detection, at most one session (8 of 12 recent successors appeared after 09:00), a holder sees the predecessor's last close. A sell in that window prices off it. Today nothing is held (Pre-flight 4).

### S-F — Ordering, and "a factor applies once".

For each portfolio and succession, the order is:
1. a split/bonus linked to the predecessor with `ex_date = effective_date` applies first (the existing 08:45 sweep);
2. then the migration;
3. then a split/bonus linked to the successor.

The migration applies `instrument_successions.price_factor` only when it is non-NULL, which S-B guarantees means no linked action covers the switch. **A test pins that a switch covered by a linked action ends with exactly one scaling.**

**Cost if wrong:** a double-scaled holding is wrong by the whole factor. That is why both orders, action then migration and the reverse, are fixtures.

### S-G — Model portfolios are admitted to corporate actions and successions now.

The owner placed this here. `_candidate_portfolios` drops `Portfolio.kind == PortfolioKind.USER`. Its docstring paragraph "**Only `kind = user`**" is rewritten in place to say why the filter is gone. `apply_to_portfolio` keeps no kind check, by design. No model portfolio exists until M3e launches them, so this is pinned by fixtures only.

**Cost if wrong:** none known. A model portfolio is an ordinary book.

### S-H — Breadth is not re-stitched, and its stored history is not rewritten.

Re-linking changes which factors `market_data/breadth.py` reads, and a successor restarts its 200-session eligibility. The stored `breadth:*` rows are M3b's point-in-time record (RULING 13). This milestone neither recomputes them nor makes breadth chain-aware.

**Cost:** tonight's breadth can differ slightly from a recompute for instruments whose actions were re-linked within the last 200 sessions. Breadth carries no weight today (M3b: VIX alone). **Owner:** whoever next refits the mood score (deferred note).

### S-I — Demergers and missing continuous-switch actions are out of scope, priced, and owned.

Pre-flight 5 lists them. **Owner:** a §3.4 follow-on that models demergers in `corporate_actions`. **Cost:** a held demerger books the spun-off value as a loss, in backtest and live.

### S-J — Where the code lives.

- `market_data/instruments/successions.py`: the rule, detection, the reviewed file and the dry run.
- `market_data/corporate_actions/service.py`: the linker.
- `research/chains.py`: chain reads, used only through `pit.py` and the backtester.
- `trading/corporate_actions.py`: the migration, beside the applier it extends.

`trading` reads `instrument_successions` through a `market_data` service function, never the table directly (§2.2).

---

## File Structure

| file | task | responsibility |
|---|---|---|
| `alembic/versions/0022_instrument_successions.py` | 1 | `instrument_successions`, `instrument_succession_applications` |
| `market_data/instruments/models.py` (modify) | 1 | ORM |
| `market_data/instruments/successions.py` (new) | 1 | rule, scan, reviewed-file loader, store, detection, `make successions` |
| `market_data/instruments/successions_reviewed.yaml` (new) | 1 | the reviewed cross-prefix and factor entries |
| `market_data/corporate_actions/service.py` (modify) | 2 | `link_instruments` pass 2 |
| `market_data/jobs.py` (modify) | 2 | detection and re-link after `sync_instruments` and `eod_ingest` (committed only after O1) |
| `research/chains.py` (new); `research/pit.py`, `universe.py`, `index_universe.py`, `backtest.py`, `entrants/dual_momentum.py` (modify) | 3 | stitched reads |
| `trading/corporate_actions.py`, `trading/validation.py`, `trading/watchlist.py` (modify); `worker/tasks.py` (modify) | 4 | migration, model admission, refusal |
| scratch scripts only | 5 | the real-DB dry run, the writes, the exit measurement |
| `docs/…`, `README.md`, `.claude/skills/paperbull/…` | 6 | ruling log, deferred note, docs, gate |

---

## Task 1: Successions — migration `0022`, the rule, the reviewed file, the dry run

**Model: most capable (opus).** Its output is the rule that decides which histories are one company's. A wrong rule is invisible in every later figure.

**Files:**
- Create: `backend/alembic/versions/0022_instrument_successions.py`, `backend/src/paperbull/market_data/instruments/successions.py`, `backend/src/paperbull/market_data/instruments/successions_reviewed.yaml`
- Modify: `market_data/instruments/models.py`, `Makefile` (`successions [WRITE=1]`, no dependency on `up`)
- Test: `backend/tests/market_data/test_successions.py`, `tests/alembic/test_migrations.py` (auto)

**Interfaces:**
- Consumes:
  - `Instrument` (`isin` unique, `symbol`, `asset_class`, `series`) and `InstrumentSymbolChange` in `market_data/instruments/models.py`;
  - `CandleDaily`;
  - `CorporateAction` (`isin`, `symbol`, `ex_date`, `kind`, `price_factor`, `instrument_id`);
  - `InstrumentsService.ensure_from_bhavcopy` (`market_data/instruments/service.py`), which is what creates the second instrument;
  - `flow_history.py`'s CLI shape (`--write`, dry run by default).
- Produces:
  - `instrument_successions(predecessor_id INT PRIMARY KEY REFERENCES instruments ON DELETE CASCADE, successor_id INT NOT NULL UNIQUE REFERENCES instruments ON DELETE CASCADE, effective_date DATE NOT NULL, rule VARCHAR(8) NOT NULL CHECK (rule IN ('auto','manual')), status VARCHAR(16) NOT NULL CHECK (status IN ('active','needs_factor')), price_factor NUMERIC(20,10), evidence TEXT NOT NULL, detected_at TIMESTAMPTZ NOT NULL, CHECK (predecessor_id <> successor_id), CHECK (price_factor IS NULL OR price_factor > 0))`.
  - `instrument_succession_applications(predecessor_id INT REFERENCES instrument_successions ON DELETE CASCADE, portfolio_id INT REFERENCES portfolios ON DELETE CASCADE, applied_at TIMESTAMPTZ NOT NULL, detail JSONB NOT NULL, PRIMARY KEY (predecessor_id, portfolio_id))`. Task 4 writes it.
  - `async def scan(session) -> SuccessionScan`, holding:
    - `auto: list[Succession]`;
    - `needs_factor: list[Proposal]`, each with the raw ratio and a snapped proposal;
    - `review: list[Candidate]`, each with the clause it failed.
  - `def load_reviewed(path) -> list[ReviewedSuccession]`, validated: both ISINs exist, adjacency holds, and the factor is positive and at most 1, or absent.
  - `async def store(session, scan, reviewed, *, clock) -> StoreReport` (insert-only; never overwrites a `manual` row; promotes `needs_factor` to `active` when a reviewed factor arrives).
  - `async def detect_successions(session, *, clock) -> int`, the nightly hook (Task 2 wires it).
  - `async def successor_of(session, instrument_id, *, on: date) -> int | None` and `async def chain_members(session, instrument_id) -> list[ChainLink]`, the service functions `research` and `trading` call (S-J).
  - `make successions` prints auto/needs_factor/review counts, the review list, the factor proposals and a ready-to-paste YAML block. With `WRITE=1` it stores.

**The reviewed file's first content.** The 17 cross-prefix ETF pairs from Pre-flight 1, each with its effective date, the evidence ("fund-house transfer, INF732E → INF204KB, 2019-12-20") and a factor where the switch jumps. The implementer derives each factor from the unit-split ratio published for that fund (one archive probe each is proportionate). **Where it cannot be pinned, leave the entry out and record it as residue, never a guess.**

**Properties the tests must pin:**
- **Each auto clause separately.** A fixture differing from an accepted pair *only* in that clause is rejected into `review` with that clause named. The clauses: symbol/issuer, adjacency, prefix, asset class.
- **Adjacency is market sessions from `nse_equity` candles.** Across a weekend or a holiday it is accepted. A one-session gap is rejected. A day carrying only an index candle is not a session.
- **A chain of three** (A → B → C) yields two rows, with `effective_date` = each successor's first bar.
- **Factor status:** a jumping switch with a covering split (linked or linkable by Task 2's rule) is `active` with `price_factor NULL`. An uncovered jump is `needs_factor`, and a reviewed factor promotes it. A continuous switch needs no factor.
- **Insert-only, idempotent:** a second `store` inserts nothing. A `manual` row survives an `auto` re-detection.
- **The reviewed-file validator** rejects a non-adjacent pair, an unknown ISIN, and a factor ≤ 0 or > 1, each with its message.
- The migration round-trips (auto-test), and every CHECK rejects its bad row with its name asserted.

**Traps:**
- **Never rewrite an ISIN or merge `instruments` rows.** History keyed by each id must survive.
- **A symbol can be reused** by an unrelated company after a delisting. Adjacency plus prefix is the defence. Include a reused-symbol, non-adjacent fixture.
- **Two NIFTY 50 index candles exist in `candles_daily`.** Build the calendar from `nse_equity` rows, or a future index-only day becomes a session.
- `successor_of(on=…)` must return `None` before `effective_date`. Research's point-in-time fence is built on it.

- [ ] **Step 1:** Write the failing tests. **Step 2:** Watch them fail.
- [ ] **Step 3:** Implement. **Step 4:** `cd backend && uv run pytest tests/market_data/test_successions.py tests/alembic -q`.
- [ ] **Step 5: Commit**, then sabotage:

| sabotage | must fail |
|---|---|
| drop the prefix clause | the prefix-differs test |
| adjacency by calendar day | the weekend/holiday test |
| adjacency up to two sessions | the one-session-gap test |
| calendar includes index rows | the index-only-day test |
| uncovered jump stored `active` | the needs-factor test |
| `store` upserts | the manual-row-survives test |
| `successor_of` ignores `on` | the before-effective test |
| validator allows factor > 1 | the validator test |

- [ ] **Step 6:** Commit. Message: why price is not the rule. **Stop for O1** (owner applies `0022`) **and O2** (the read-only dry run on `paperbull`, reported before any write).

---

## Task 2: The linker follows successions

**Model: standard (sonnet).** The rule is fully specified (S-C). The care is in not touching what it must not.

**Files:**
- Modify: `backend/src/paperbull/market_data/corporate_actions/service.py` (`link_instruments`), `market_data/jobs.py` (`sync_instruments` and `eod_ingest` call `detect_successions` then `link_instruments`; **commit only after O1**), `market_data/instruments/successions.py` (the dry run includes the re-link report)
- Test: the existing linker tests (find them: `grep -rln link_instruments backend/tests`), `tests/market_data/test_jobs.py`

**Interfaces:** `link_instruments() -> LinkReport` (exact, relinked, still_unlinked, and `post_go_live: list[Relink]` for ex-dates ≥ 2026-09-30). Pass 1 is unchanged.

**Properties:**
- **HDFCBANK shape:** an action whose ISIN matches no instrument (`…018`) but whose symbol and prefix match a chain (`…026` → `…034`) links to the member with a bar on the session before `ex_date`. The 2019 split goes to `…026` and the 2025 bonus to `…034`.
- **MCX shape** (ex-date = successor's first day) → the predecessor.
- **A dead-linked action is re-pointed** to the live member (the NESTLEIND 2025 bonus shape), and its `applied_at`, NULL or set, is unchanged.
- **Pass 1 is untouched:** an exact match to a live instrument is never re-pointed.
- An action with an ex-date before every chain member's first bar is left alone.
- `eod_ingest` and `sync_instruments` call detection then re-linking, in that order (a recorded-call fake).

**Traps:** a re-link must never clear or set `applied_at`. It must use only *accepted* successions (Task 1's table), never a fresh symbol match, or a reused symbol is re-pointed.

- [ ] **Steps 1–4**, then `uv run pytest tests/market_data -q`.
- [ ] **Step 5: Commit**, then sabotage:

| sabotage | must fail |
|---|---|
| pass 2 links to the member with a bar *on* `ex_date` | the MCX-shape test |
| pass 2 clears `applied_at` | the unchanged test |
| pass 2 matches symbol without an accepted succession | the reused-symbol test |
| detection after re-link in `eod_ingest` | the call-order test |

- [ ] **Step 6:** Commit.

---

## Task 3: Research reads chains

**Model: most capable (opus).** It changes the lookahead-safe accessor and the backtester's price path, where a wrong answer looks most plausible.

**Files:**
- Create: `backend/src/paperbull/research/chains.py`
- Modify: `research/pit.py` (`candles`, `candles_since`, `_price_factors`), `research/universe.py`, `research/index_universe.py`, `research/backtest.py`, `research/entrants/dual_momentum.py`
- Test: `backend/tests/research/test_chains.py`, `test_pit.py`, `test_universe.py`, `test_index_universe.py`, `test_backtest.py`, `test_dual_momentum.py`

**Interfaces:**
- Consumes: Task 1's `chain_members`/`successor_of`, `apply_price_factors` (`market_data/candles/queries.py`), and `_Simulation` (`self._prices` at `days[-1]`, `_bar`, `_last_close`, `_equity`, `_rebalance`, `_execute`).
- Produces: `async def chain_at(session, instrument_id, as_of) -> tuple[ChainLink, ...]` and `async def canonical_ids(session, ids, *, end) -> dict[int, int]`. `pit.py`'s signatures are unchanged.

**Properties:**
- **Continuity:** a fixture chain with a 1:5 split at the switch, read after it, has no close-to-close return below −20 % across the switch. It equals, value for value, a single uninterrupted instrument with the same action. A second fixture covers the continuous shape (split inside the old series). A third has a **reviewed succession factor** (no action row).
- **Point-in-time, behaviourally:** before `effective_date`, the predecessor's candles and the universe are exactly what they were before this milestone, and the successor's candles are empty. Truncating every row dated after `as_of`, successions included, changes nothing (Hypothesis). **`chain_at` delegates, so the AST fence cannot see it. This test is its only cover**, and its docstring says so.
- **`needs_factor` successions are not stitched.**
- **Supersession:** at `as_of ≥ effective_date` the universe holds the successor, not the predecessor. A predecessor with no successor (a true delisting) stays.
- **Turnover by chain:** a successor 5 sessions after its switch, with 15 predecessor sessions in the 20-session window, ranks and clears `min_sessions = 15`.
- **Never stranded:** a fixture strategy holding X through X → Y and re-selecting Y produces no `NO_FILL_BAR`, no removal and one continuous position. It equals a run on a fixture with no ISIN change, fill for fill.
- **`dual_momentum`** trades NIFTYBEES before 2019-12-20 through the reviewed manual succession.
- **Every existing research test passes unchanged**, `test_r1_resize.py`'s literals included.

**Traps:**
- **The single `end`-dated price path stays single.** A per-date chain lookup inside `_bar` recreates the stitched-path defect `backtest.py`'s docstring proves equals the unadjusted path.
- **Factors from every chain member**, not only the queried id.
- **`lookback` counts bars across the chain.** Seed 252 for a 253-candle factor and assert `None` (catalogue D).
- `universe_at`'s `_historical_symbols`: a symbol change *and* an ISIN change must not yield two members.

- [ ] **Steps 1–4**, then `uv run pytest tests/research -q`.
- [ ] **Step 5: Commit**, then sabotage:

| sabotage | must fail |
|---|---|
| `chain_at` ignores `effective_date > as_of` | the truncation property |
| factors from the queried id only | the continuous-shape fixture |
| `needs_factor` stitched anyway | the not-stitched test |
| universe keeps superseded predecessors | the supersession test |
| positions keyed by emitted id | the never-stranded test |
| lookback counts the successor's bars only | the 253/252 pair |

- [ ] **Step 6:** Commit. Message: why the backtester's positions are named by the chain head as of `end`.

---

## Task 4: The engine follows successions, and admits model portfolios

**Model: most capable (opus).** It writes to every portfolio's holdings, inside M2e's most-ruled module.

**Files:**
- Modify: `backend/src/paperbull/trading/corporate_actions.py` (`_candidate_portfolios`; new `apply_due_successions`), `trading/validation.py`, `trading/watchlist.py` (a move helper), `worker/tasks.py` (`_corporate_actions_apply` runs successions after actions; a post-EOD call; **commit only after O1**)
- Test: `backend/tests/trading/test_corporate_actions.py`, `test_successions_apply.py` (new), `test_validation.py`, `test_watchlist.py`, `test_invariants.py`, `tests/worker/test_worker.py`

**Interfaces:**
- Consumes: `apply_to_portfolio`, `_candidate_portfolios`, `adjust`, `_aligned_plan_figures`, `_record_application`, `cancel_order(..., reason=CancelReason.CORPORATE_ACTION)`, `exit_plans.settle_watch_entry`, `uq_holdings_portfolio_instrument`, Task 1's `successor_of`.
- Produces:
  - `async def apply_due_successions(session, clock, *, redis) -> int` (claimed pairs);
  - `async def dry_run_successions(session) -> list[PlannedMigration]` (read-only: what each portfolio would see), which Task 5's dry run uses;
  - `validate()` gains the superseded refusal (S-E).

**Properties:** every row of S-E's table is its own test, plus:
- **In-place move keeps the holding id**, so its exit plan, `opened_at` and `realised_pnl` survive. Value at the successor's first close equals the predecessor's, scaled, to the paisa.
- **Merge literals:** qty sum, weighted avg_cost at `(14,4)` `ROUND_HALF_UP` with a tie fixture (fifth decimal 5, even fourth), the earlier `opened_at`, and the successor's plan kept.
- **A factor applies once (S-F):** a switch covered by a linked action applied at 08:45 is not rescaled by the migration. A reviewed-factor switch is rescaled once. Both orderings are fixtures.
- **Closed holdings and history are untouched.** Count rows before and after.
- **Pending orders cancelled**, reservations released, `cancel_reason = 'corporate_action'`.
- **Watchlist moved**; an existing successor entry is not duplicated.
- **Archived portfolio:** the holding migrates, and no ledger row is written.
- **Model portfolio (`kind = 'model'`, `user_id NULL`)** receives a split, a dividend and a succession (S-G). The docstring paragraph is rewritten.
- **Once-only** through the application row, even across a commit inside the loop.
- **§4.7 invariants hold through a succession** (extend `test_invariants.py`'s state machine).
- **`dry_run_successions` writes nothing:** it runs under `SET TRANSACTION READ ONLY` in the test.

**Traps:** lock order portfolio → holding (two holdings rows: ascending id) → order. `settle_watch_entry` after commit. `apply_to_portfolio` gets no kind check. The DP charge is untouched (no fill is booked). `needs_factor` successions are not applied.

- [ ] **Steps 1–4**, then `uv run pytest tests/trading tests/worker -q`.
- [ ] **Step 5: Commit**, then sabotage:

| sabotage | must fail |
|---|---|
| restore the `kind = user` filter | the model-portfolio tests |
| migration rescales a covered switch | the applies-once test |
| merge keeps the predecessor's avg_cost | the weighted literal |
| `ROUND_HALF_UP` → `ROUND_HALF_EVEN` in the merge | the tie fixture |
| skip the application row | the once-only test |
| archived portfolios skipped | the archived test |
| closed holdings migrated | the history-untouched test |
| `needs_factor` applied | the not-applied test |

- [ ] **Step 6:** Commit. Message: why a holding must leave an instrument that will never print again.

---

## Task 5: The real-DB dry run, the writes, and the exit measurement

**Model: most capable (opus).** Its output is the milestone's pass/fail gate, a classification of every residual frozen name, and the figures the owner will rank M3e on.

**Files:** scratch scripts only, in the session scratchpad, never under `backend/src`. Ledger entries. No code change unless a defect is found; a defect goes back to its task as a fix, recorded.

- [ ] **Step 1 (O2, read-only, before any write):** On `paperbull`, inside `SET TRANSACTION READ ONLY`:
  - `make successions` (dry run);
  - the re-link report (Task 2's pass run in a rolled-back transaction);
  - `dry_run_successions` for every portfolio.

  Record in the ledger:
  - auto/needs_factor/review counts. **Expect about 403/50/17 from Pre-flight 1, less what the reviewed file resolves**;
  - the re-link counts by kind, and the post-go-live list;
  - the planned migrations. **Pre-flight 4 predicts zero.**

  **Stop and report to the owner before Step 2.**
- [ ] **Step 2 (O3, the writes, after the owner reads Step 1):** `make successions WRITE=1`; the re-link; `apply_due_successions` once by hand. Record the counts and confirm they equal Step 1's.
- [ ] **Step 3 (the exit measurement, read-only):** For each M3c portfolio entrant (`nifty200_mom30`, `midcap150_mom50`, `lowvol50`, `clenow_momentum`, `dual_momentum`), run `run_simulation` over three windows: **2016-11-25 →** (ten years), **2018-01-01 →** and **2022-01-03 →**, to the latest session. Record for each:
  - CAGR after costs, max drawdown, Sharpe, turnover, cost drag, trades;
  - declines by `(reason, held > 0)`;
  - **frozen value ÷ final equity**, with every frozen name and why it is frozen (delisting, merger, demerger, `needs_factor`);
  - wall time (`clenow_momentum`'s ten-year run took 478 s before the repair).

  Also score `nifty50_bh` by `score_curve` over the same windows.
- [ ] **Step 4 (the gate):** **frozen value ≤ 1 % of final equity for every entrant in every window**, with every residual name classified. If it fails, stop: that is a plan defect, not a ruling.
- [ ] **Step 5:** Write the before/after table into the ledger. These are measurements, quoted with their command and date, and they are **the clean figures the owner uses to choose M3e's ranking window**.

---

## Task 6: The ruling log, the deferred note, docs, and the gate

**Model: standard (sonnet).**

**Files:**
- **Create first:** `docs/superpowers/notes/<date>-isin-successions-rulings.md`
- Create: `docs/superpowers/notes/<date>-isin-successions-deferred.md`
- Modify: `README.md` (a "Price continuity across ISIN changes" section; **mark the M3c Strategy Arena section's real-data figures as pre-repair**, or replace them with Task 5's); `.claude/skills/paperbull/SKILL.md` (state table); `references/phases.md` (this milestone's state; M3e next, and unblocked once merged); `references/architecture.md` (`chains.py`, successions, the reviewed file); `references/constraints.md` (**new binding rule: an `instrument_id` is a listing, not a company; follow `instrument_successions`**); `references/test-discipline.md` (any new catalogue entry)

- [ ] **Step 1: Write the ruling log FIRST, from the ledger** `.superpowers/sdd/2026-12-05-isin-successions/progress.md`. It is git-ignored and does not survive the branch. Include S-A to S-J, each with any amendment a task made, plus every task ruling. **Enumerate the ledger's rulings yourself and report the count.** These must be unmistakable:
  - Pre-flight 3's contamination table and Task 5's after-table: every earlier real-data figure was wrong by the frozen share;
  - what happens to a user's holding, orders, watchlist and history on a succession (S-E's table);
  - the reviewed file is the only route for cross-prefix and uncovered-factor successions.
- [ ] **Step 2: The deferred note**, each item with a blocker and an owner:
  - demergers (S-I), with the liquid list;
  - the 26 continuous-switch pairs with no action;
  - the review-list and `needs_factor` residue Task 5 leaves;
  - breadth (S-H);
  - ETF `listing_date` NULL (M3c deferred, unchanged);
  - the index-candle calendar leak, measured inert (2,474 candle dates, all with equity rows), with its query.
- [ ] **Step 3: README.**
- [ ] **Step 4: The gate**, as individual legs. **Never `make check` or `make e2e`.**

```bash
cd backend && uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run pytest
make coverage-domain          # market_data, trading, research, sentiment — each ≥ 90, no floor lowered
make api-types-check
make frontend-check
cd frontend && npx playwright test
```

  Report every leg's tail and the per-package coverage figures.
- [ ] **Step 5:** Commit. Message: what the owner should read before M3e.

---

## The real-data steps

| # | after | step | gate |
|---|---|---|---|
| O1 | Task 1 | apply `0022` (`cd backend && uv run alembic upgrade 0022`) | **owner** (migration). Precedes committing Task 2's and Task 4's job hooks |
| O2 | Tasks 1–4 | the dry run on `paperbull` (Task 5 Step 1), read-only | controller runs; **owner reads it** |
| O3 | O2 read | the writes (Task 5 Step 2) | controller, on the owner's go-ahead |
| O4 | O3 | the exit measurement (Task 5 Steps 3–4) | controller; the gate |

---

## Self-review against the spec

- **§3.4** "applied once, tracked by `applied_at`" → re-links never touch `applied_at` (S-C). Successions apply once per portfolio through their own application row (S-E).
- **§4.5** "suspended/delisted holdings: frozen" → a superseded holding is neither suspended nor delisted. Freezing it was the defect. A true delisting still freezes.
- **§4.6** "same engine" → model portfolios are admitted to actions and successions (S-G).
- **§4.7** invariants → extended through a succession (Task 4).
- **§5.7** "survivorship-free Bhavcopy universe, adjusted prices" → adjusted across a listing change (Task 3). Survivorship is untouched: a delisted name stays in the universe, and only a *superseded* one is replaced.
- **§9.3** no-lookahead → `chain_at` gets a behavioural truncation test. Property tests → §4.7 through a succession. Integration → testcontainers throughout.
- **The owner's conditions:**
  - own milestone and plan;
  - `0022` owner-gated;
  - final task writes the ruling log first;
  - exit criterion ≤ 1 % frozen;
  - clean ten-year figures recorded as measurements;
  - user-portfolio behaviour stated (S-E);
  - a real-DB dry run before any write (O2 before O3).
