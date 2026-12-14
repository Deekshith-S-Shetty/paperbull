# Phases: what is built, what is next, what is blocked

Verified 2026-12-13. The spec's **§10** is the authoritative milestone list; this page records what actually happened to each one, which §10 cannot.

Every milestone has a plan in `docs/superpowers/plans/` and, once finished, a **ruling log** and usually a **deferred note** in `docs/superpowers/notes/`. Read the ruling log before touching a milestone's code — it is the only record of why the code departs from its own plan.

---

## Done

| milestone | plan | notes |
|---|---|---|
| **M0** Foundations | `2026-09-14-m0-foundations.md` | `2026-09-14-m0-review-followups.md` |
| **M1a** EOD market data | `2026-09-16-m1a-eod-market-data.md` | `2026-09-18-m1a-review-followups.md` |
| **M1b** Live prices | `2026-09-19-m1b-live-prices.md` | `2026-09-22-m1b-rulings.md` |
| **M2a** Trading core | `2026-09-28-m2a-trading-core.md` | `2026-10-01-m2a-rulings.md`, `2026-09-29-m2a-deferred.md` |
| **M2b** Fills and triggers | `2026-10-07-m2b-fills-and-triggers.md` | `2026-10-13-m2b-rulings.md`, `2026-10-07-m2b-deferred.md` |
| **M2c** Trading screens | `2026-10-02-m2c-trading-screens.md` | `2026-10-06-m2c-rulings.md`, `2026-10-02-m2c-deferred.md` |
| **M2d** Snapshots and benchmark | `2026-10-17-m2d-snapshots-and-benchmark.md` | `2026-10-23-m2d-rulings.md`, `2026-10-17-m2d-deferred.md` |
| **M2e** Corporate actions | `2026-10-30-m2e-corporate-actions.md` | `2026-10-30-m2e-rulings.md`, `2026-11-01-m2e-deferred.md` |
| **M3a** Strategy interface, point-in-time data, costed backtester | `2026-11-03-m3a-strategy-backtester.md` | `2026-11-14-m3a-rulings.md`, `2026-11-14-m3a-deferred.md` |
| **M3c** Arena entrants + champion rule (merged 2026-11-25) | `2026-11-19-m3c-arena-entrants.md` | `2026-11-22-m3c-rulings.md` (61 rulings), `2026-11-24-m3c-deferred.md`, `2026-11-19-r1-measurement.md`. **Its multi-year real-data figures were measured again under ISIN successions and found contaminated — see that milestone's section below** |
| **M3b** Market Mood Score (merged 2026-12-03) | `2026-11-29-m3b-market-mood.md` | `2026-11-30-m3b-rulings.md`, `2026-12-02-m3b-deferred.md`, `2026-11-25-m3b-preflight-decisions.md` |
| **ISIN successions** (merged 2026-12-09) | `2026-12-05-isin-successions.md` | `2026-12-05-isin-successions-rulings.md`, `2026-12-08-isin-successions-deferred.md` |
| **M3e** model portfolios + Arena leaderboard (merged 2026-12-13, `main` at `835c75b`; launch not run) | `2026-12-03-m3e-model-portfolios-leaderboard.md` | `2026-12-09-m3e-rulings.md` (R-A to R-N, the task rulings through Task 11, the controller's RULING 6b, and Task 12's follow-ups), `2026-12-13-m3e-deferred.md` |

Plus two standalone fixes merged after M3a, both found by measuring data rather than reading code:

- **A backfill driver for `market_series`** — the table holding the Nifty 50 series the benchmark is scored from had **no backfill path at all**, so §5.7's leaderboard could not be built at any window length.
- **`parse_fo_pcr` had never worked** — it read UDiFF column names while filtering the *legacy* format's instrument code, so it matched no file ever produced, and `pcr:nifty` had zero rows after two months of nightly runs. Written up in `docs/superpowers/notes/2026-11-17-market-series-depth-and-pcr.md`.

---

## M3: split, and why

§10 lists M3's scope in an **unbuildable order**. §6.2 says the Market Mood Score's component weights are *"fitted in the walk-forward backtest"* — so the backtester must exist before the mood score, and the mood score must exist before the entrant that depends on it. The split:

| sub-milestone | scope | depends on |
|---|---|---|
| **M3a** ✅ | `Strategy` interface, `PointInTimeData`, survivorship-free universe, cost model, `vectorbt` backtester, `nifty50_bh` benchmark | — |
| **M3b** ✅ (merged 2026-12-03) | Market Mood Score: `market_mood_daily`, rolling 3-year percentiles, breadth plus the PCR/global history backfills, the walk-forward fit, regime labels, the Dashboard mood card | M3a for the backtest; data gap closed by the owner's backfills |
| **M3c** ✅ | §5.7's published-strategy entrants, champion rule | M3a |
| **M3d** ⬜ | Nightly/rebalance recommendation generation, the immutable recommendation record, Recommendations page, track record | **M3b** (its threshold is *"0.55 normal; 0.60 when market mood is risk-off"*) **and M3c** (it recommends from the champion) — **both merged; M3d is unblocked** |

---

## M3b: merged to `main` on 2026-12-03 (fast-forward to `ba3e50c`)

Ten tasks, all implemented and reviewed. Migration `0021` is **applied** to
`paperbull` (owner-gated, O1), the real-data backfills (O2 PCR, O3 global)
and the mood history (O4 dry run, O5 write) have **run**, and the nightly
`market_mood_sync`/`market-mood-retry-2345` beat entries are **live** —
the worker and beat containers mount `./backend`, so branch code has been
running in production since the schedule entry was committed. **Only the
owner's merge to `main` remains.** `mom_regime` (§5.7), the one M3c entrant
deferred on M3b not existing, **is now unblocked** — see
`docs/superpowers/notes/2026-12-02-m3b-deferred.md` for the accessor it
still needs before it can be built safely.

| task | state |
|---|---|
| 1 legacy F&O PCR parser | complete, reviewed |
| 2 PCR + global history backfills | complete, reviewed |
| 3 breadth | complete, reviewed |
| 4 component registry + percentile engine | complete, reviewed |
| 5 walk-forward fit | complete, reviewed |
| 6 score, regime labels, migration 0021 | complete, reviewed |
| 7 nightly job + `make mood-history` | complete, reviewed |
| 8 `GET /market/mood` score block | complete, reviewed |
| 9 Dashboard mood card | complete, reviewed |
| 10 docs, ruling log, deferred note, gate | **complete** |

**The ruling log is committed and complete:**
`docs/superpowers/notes/2026-11-30-m3b-rulings.md` covers **36 rulings** —
13 globally-numbered, 21 task-prefixed (`T<k>-R<n>`) across Tasks 4–9, plus
the owner's own two decisions (the fit target, and when the migration could
be applied). It was started mid-milestone, the same reason and the same
pattern as M3c's, and Task 10 enumerated the ledger against the committed
file independently and found no gap. The deferred note is
`docs/superpowers/notes/2026-12-02-m3b-deferred.md`.

**The headline finding, because it changes how every score on the
Dashboard should be read:** every fitted fold from 2022-01-03 onward
weights **India VIX alone** — no other of the 17 components has ever
cleared the fit's noise floor, with or without the full PCR and
global-cue history loaded. The score is, in effect, a three-year VIX
percentile, inverted, and its half-year out-of-sample IC ranges **-0.38 to
+0.60, 4 of 9 regular folds negative**. The fit refits every half-year and
can admit another component once it clears the floor on a longer history;
today it has not. Full measurement in the ruling log and the README's
"Market Mood Score (M3b)" section.

**Data gap, closed.** §6.2 needs every component over rolling 3-year
percentiles; before M3b, `market_series` held roughly 0.13 years of
FII/DII and no PCR before 2024. **The owner's 2026-11-25 decisions below
closed it**: Trendlyne backfills FII/DII, a legacy-format parser backfills
PCR before 2024, and M3b's own Task 2 added the missing global-cues
backfill the pre-flight below had not yet found. All three ran (O2, O3,
plus the Trendlyne `flow-history` backfill from an earlier standalone fix):
`pcr:nifty` and `global:*` now cover 2016-11 onward, the same depth as the
index series.

> **Historical below.** The rest of this section is the state M3b started
> from, kept for the record of what the pre-flight found and what the
> owner decided. Read the ruling log for what the tasks then did with it.

**Read `docs/superpowers/notes/2026-11-25-m3b-preflight-decisions.md` first.** The owner decided:

- **FII/DII:** keep the daily NSE ingest, which already runs. Backfill history from **Trendlyne's dated "Cash Provisional" pages**, measured to match our NSE ingest to within ₹0.05 Cr on 17 days, back to at least 2016. This waits on the owner confirming Trendlyne's terms of use.
- **PCR:** add a legacy-format parser for the years before 2024.
- **Backfill:** the owner runs the 10-year `make backfill` before M3b starts.

The section below is the 2026-11-17 position that led to those decisions. Its FII/DII conclusion is superseded.

**Background: `docs/superpowers/notes/2026-11-17-market-series-depth-and-pcr.md`.** The measured position then:

- §6.2 needs every component over **rolling 3-year percentiles**. `market_series` holds roughly **0.13 years**.
- **The index series is fine** — NSE's archive serves ten years and the backfill driver now exists.
- **PCR is now obtainable** — the parser is fixed, and it populates on any backfill. There is a format seam around January 2024 (UDiFF above, legacy below), giving ~2.9 years from the new format alone.
- **FII/DII has no backfillable source.** NSE's endpoint returns **one day**, no date parameter. The dated `fii_stats_<date>.xls` archive *looks* like the answer and is not: it holds FII **derivatives** statistics and **no DII at all**. NSDL — the source §6.2 itself names — is a viewstate-driven HTML scrape carrying **FPI only, no DII**.

So §6.2's flow component can be at best **half** reconstructed historically. M3b's first decision is therefore a product decision, not an engineering one: find a third source, accept a percentile window that grows from today, or change what §6.2 weights. **That is the owner's call.**

---

## M3c: merged to `main` on 2026-11-25 (fast-forward to `53e8d5d`)

Branch `m3c-arena-entrants`, plan `docs/superpowers/plans/2026-11-19-m3c-arena-entrants.md`. Nine tasks, all implemented and reviewed. The whole-branch review, its single fix wave and a scoped re-review are done, and the re-review's verdict is **ready to merge**. **Only the owner's merge decision remains** (step 4 below).

**The ruling log is committed and complete:** `docs/superpowers/notes/2026-11-22-m3c-rulings.md` covers **Tasks 1–9 plus the whole-branch fix wave: 61 rulings.** Rulings 1–54 come from the tasks (Task 9 added none of its own) and 55–61 from the fix wave. It was started mid-milestone because the live ledger is git-ignored and the milestone was handed across a session boundary, then extended in place as each later task closed — Task 9 enumerated the ledger's full 1–54 run against the committed file independently and found no gap. The deferred note is `docs/superpowers/notes/2026-11-24-m3c-deferred.md`, and Task 9's own account (ruling enumeration, README fixes, every gate leg's measured output, commit SHAs) is `.superpowers/sdd/2026-11-19-m3c-arena-entrants/task-9-report.md` — while the ledger survives.

| task | state |
|---|---|
| 1 point-in-time index universe | complete, reviewed |
| 2 shared factor primitives | complete, reviewed |
| 3 `nifty200_mom30` + `midcap150_mom50` | complete, reviewed |
| 4 `lowvol50` | complete, reviewed |
| 5 settle R1 with a measurement | complete, reviewed |
| 6 `clenow_momentum` | complete, reviewed |
| 7 `dual_momentum` | complete, reviewed |
| 8 champion rule | complete, reviewed |
| 9 docs, ruling log, deferred note, gate | **complete** |

### Resuming M3c in a new session — the operational procedure

> **Historical now that M3c is merged.** Every ruling is in the committed log, so the git-ignored ledger is no longer load-bearing. The procedure is kept because the next milestone resumes the same way.

**Read this before dispatching anything.** The handoff depends on one untracked file, and that is a known fragility rather than an oversight.

**1. The authoritative task state is the ledger, and it is git-ignored.**

```
.superpowers/sdd/2026-11-19-m3c-arena-entrants/progress.md
```

`.gitignore` ignores all of `.superpowers/`, so this file exists only on the machine that produced it and **`git clean -fdx` destroys it.** It carries the `STATUS AT A GLANCE` block, a `## Task N: COMPLETE` line per finished task, and the numbered rulings. **Rulings 1–54 (Tasks 1–8) and the whole-branch fix wave's 55–61 are committed** in `docs/superpowers/notes/2026-11-22-m3c-rulings.md`. Task 9 made no rulings of its own. A ruling added from here on exists only in the ledger until it is copied into that file.

```bash
L=.superpowers/sdd/2026-11-19-m3c-arena-entrants/progress.md
grep -nE "^## Task [0-9]+: (complete|COMPLETE)" "$L"   # which tasks are done
sed -n '1,60p' "$L"                                    # the STATUS AT A GLANCE block
grep -ncE "^#{2,3} RULING|^#{2,3} Ruling" "$L"         # headed rulings; more are prose
```

**`git log` cannot substitute for it.** Commit subjects here are semantic, not task-numbered — `fix(research): §4.3's clock splits the trigger precedence` does not say "Task 5". So reading the log tells you what changed and not where you are.

**If the ledger is gone**, reconstruct from: the table above, this plan's task list, and `git log --oneline 7529f9a..HEAD -- backend/`. You will recover the *state* and lose the *rulings* — which is precisely the loss the ruling-log convention exists to prevent, so treat it as a real setback rather than a nuisance.

**2. Dispatch the next task** using `superpowers:subagent-driven-development`. Per task:

The `superpowers:subagent-driven-development` skill ships the helper scripts and knows its own base directory once loaded — use `scripts/task-brief` from there rather than a hardcoded path, since the plugin path is version-pinned and machine-specific:

```bash
<skill-dir>/scripts/task-brief docs/superpowers/plans/2026-11-19-m3c-arena-entrants.md N
git rev-parse HEAD      # record BASE before dispatching; the review package needs it
```

A dispatch should carry: the brief path, the interfaces the task consumes **verified against the tree** (plan text has drifted twice on this plan), the global constraints, and the sabotage discipline from [test-discipline.md](test-discipline.md). It should **not** carry a history of prior tasks.

**3. Task 9 is done.** The ruling log was extended in place (`docs/superpowers/notes/2026-11-22-m3c-rulings.md`, rulings 1–54, no gap), the deferred note written (`docs/superpowers/notes/2026-11-24-m3c-deferred.md`), the README's Strategy Arena section added, and every gate leg run and passing. The rulings that are unmistakable in the log, because each changes a figure someone reads:

- **R1 reversed** (+43 % turnover, +57 % cost drag), and *why the guard that justified leaving it alone could never fire*.
- **The turnover-ranked index universe** — a declared divergence from NSE's free-float-market-cap methodology, so every replica's CAGR is a replica of *a turnover-ranked N*.
- **§4.3's clock splitting trigger precedence** — a stop or target can fire at the open, an exit date fires at 15:20, and treating the three alike has been wrong twice.
- **The `costs.py` DP divergence** — a known, priced departure from the live engine rather than a faithful reading of it.

**4. What remains:** the whole-branch review and its single fix wave are done (`.superpowers/sdd/2026-11-19-m3c-arena-entrants/whole-branch-review.md`, `fix-wave-report.md`; rulings 55–61). The scoped re-review is done too: ready to merge, with its Low and Nit findings closed in docs. Only the merge decision remains, and **the merge is the owner's, not yours.** Merge locally; there is no remote.

---

### What Task 7 added that Task 8 should know

- **`dual_momentum` trades ETFs (NIFTYBEES / MID150BEES / GOLDBEES) through `run_backtest`**, resolved by ISIN via `data.universe()`. It was first built as a stitched index series and overruled (Ruling 32). A stitch reports `trades=0`, which the champion rule's "must have traded" clause would have disqualified without saying why. **Do not reintroduce a stitched scoring path for a competing entrant.**
- It is stateless. `nifty50_bh` remains the only entrant scored from a series, and it is the benchmark, not a competitor.

### What Task 6 added that Task 7 and 8 should know

- **`clenow_momentum` is the first *stateful* entrant.** It keeps `self._held`, because the `Strategy` protocol gives `select()` no way to see current holdings — yet §5.7's "buy only when Nifty 50 > 200-DMA" must constrain **entries** without liquidating the book when the gate shuts. **The gate leaks (Ruling 57):** `_held` is what `select` *returned*, not what *filled*, so a name whose last gate-open entry was declined (`DONT_CHASE`, `CASH`, `NO_FILL_BAR`, `BELOW_ONE_SHARE`) is bought `ENTRY` after the gate shuts. "No entries after the gate closes" holds only for names whose entries filled. `test_known_limitation_a_refused_entry_is_bought_after_the_gate_shuts` pins the current behaviour end to end; the fix is a `Strategy` protocol change owned by the model-portfolio follow-on plan.
- **Its sizing is a greedy fill in rank order, not a total rescale** — and the reason is a testability one worth preserving. A total rescale makes the `(0, 1]` weight clamp **mathematically unreachable by any fixture**, so the clamp could never be witnessed. Under the greedy design the clamp sabotage fires.
- **It sets no stop, target or exit date**, because §5.7's row states no stop rule. So despite `backtest.py`'s docstring anticipating "a trailing stop" for this entrant, **nothing in the shipped set exercises the stop-vs-resize trigger precedence Task 5 built.** That precedence is correct and currently unwitnessed by any entrant — which is the shape this project treats as a warning sign, so say so rather than assuming coverage.
- **Capacity-capped risk-parity sizing leaves slack** that `nifty200_mom30`'s tight equal-weight commitment lacks, so `CASH` declines are less likely for this entrant; a small book declines `BELOW_ONE_SHARE` first. (Task 6 measured this at several capital levels in a scratch run; no test asserts those figures, so they are not quoted here.)

### Three things M3c established that outlive it

**1. There is no index-constituent membership data, anywhere.** NSE serves only an undated snapshot of *today's* membership. Backtesting against it would inject survivorship bias in the flattering direction, invisibly. §5.7 authorises the alternative in its own words — *"Index replicas are approximations of published methodologies (not licensed index data)"* — so `research/index_universe.py` reconstructs membership point-in-time from the Bhavcopy universe, **ranked by average daily turnover** because no shares-outstanding column exists. That is a declared divergence from NSE's free-float-market-cap methodology: every replica here is a replica of *a turnover-ranked N*, and its CAGR is not directly comparable to the published index's. Two details the whole-branch review fixed: the turnover window is the **market's** last 20 sessions, so a delisted name drops out instead of keeping its final rank forever (Ruling 55); and a universe is a **rank band** — the Midcap 150 replica is ranks 101–250, not the top 150 (Ruling 56).

**2. M3a's R1 was reversed.** A rebalance now **re-weights** what it re-selects. Measured on `nifty200_mom30`: **+43 % turnover, +57 % cost drag** — both §5.4 deciding metrics. The guard that had justified leaving R1 in place (`_refuse_reweight`) compared *weights*, and the equal-weight replicas peg weight to a constant, so **it could never fire for them**. R1 also could not hold the basket: 30 → 29 → 27 → 25 names, because a book that cannot trim winners has no cash to buy replacements. `docs/superpowers/notes/2026-11-19-r1-measurement.md` has the figures; M3a's ruling log carries a superseded-by block.

**3. §5.6's `not_taken` log now exists** as `BacktestRun.declines`, with six distinguishable reasons. It was the mechanism by which the basket decay above stayed invisible. Query it as: basket decay is `d.held == 0`; **wrong size is `d.held > 0` *and* `d.reason in {CASH, DONT_CHASE, NO_SIGNAL_BAR}`** — not `held > 0` alone, because `held` is the holding *at the moment of refusal* and two reasons end flat despite it.

### Out of scope for M3c, each with a named blocker

- **`quality50`** — needs fundamentals (ROE, debt/equity, EPS growth variability). None exist in the codebase, and §10 lists "Upstox fundamentals API coverage" as an unresolved implementation-time verification. It is the first entrant that needs them.
- **`mom_regime`** — is `nifty200_mom30` "scaled to cash in Risk-off mood", so it needs §6.2. **M3b is now complete on its own branch, so this blocker is gone** — `market_mood_daily` exists and is scored from 2022-01-03. What is left is smaller: a `PointInTimeData.mood()` accessor with its own behavioural point-in-time test (the AST lookahead fence cannot see an accessor that delegates). See `docs/superpowers/notes/2026-12-02-m3b-deferred.md`. **Do not stub a mood value to unblock it early**; a fabricated regime label would flow into a published CAGR.
- **`ml_swing`, `ml_positional`, `factor_longterm`** — M4.
- **Entrant model portfolios (§4.6) and the Arena leaderboard** — deliberately split into a follow-on plan. They write through the **live trading engine** and add API plus frontend surface, where everything in M3c is read-only research. `PortfolioKind.MODEL` exists at `trading/enums.py` and still has no writer.

---

## ISIN successions: merged to `main` 2026-12-09 (fast-forward to `5448dfa`)

Plan `docs/superpowers/plans/2026-12-05-isin-successions.md`. Split out of the model-portfolio + leaderboard plan on 2026-12-05 (that plan's own pre-flight found this defect), and finished first because **M3e depends on it being merged**.

**Why this exists.** `instruments` is keyed by ISIN, and NSE routinely moves a listing to a new ISIN — a face-value split, a fund-house transfer, a consolidation — about five times a month. Before this milestone, that cut a held company's price history in two: a backtested or live holding carried through such a switch froze at its pre-switch close forever, rather than continuing. Measured on 2018–2026 real-data runs, the plan's pre-flight put frozen positions at **58.6 % of `nifty200_mom30`'s final equity and 75.3 % of `clenow_momentum`'s**, valued at raw last closes; at the backtest's own adjusted mark, the value the book carried, `nifty200_mom30`'s was **18.42 %** (no adjusted figure was recorded for `clenow_momentum`) — **every M3c multi-year real-data figure published before 2026-12-05 was contaminated by this.**

| task | state |
|---|---|
| 1 successions: migration `0022`, the rule, the reviewed file, the dry run | complete, reviewed, fix round |
| 2 the linker follows successions | complete, reviewed, fix round |
| 3 research reads chains | complete, reviewed, fix round |
| 3b (controller-added) ETF/SME corporate-action ingestion, a third link pass | complete, reviewed, fix round |
| 4 the engine follows successions, admits model portfolios to the applier | complete, reviewed, fix round |
| 5 the real-DB dry run, the writes, the exit measurement | complete |
| 6 ruling log, deferred note, docs, gate | **complete** |
| fix wave after the whole-branch review (I-1 to I-3, D-1 to D-10, Playwright) | **complete**, 2026-12-09; rulings W-R1..W-R7 |

**The real writes are done** (2026-12-07): 450 successions stored (404 auto, 44 manual/reviewed, 2 `needs_factor`, unsourced), 2,933 ETF/SME corporate-action rows ingested, 1,568 actions re-linked to the chain member a holder actually held. **Both live flags are on since 2026-12-08 06:53 IST** (owner approved): `PAPERBULL_SUCCESSIONS_LIVE` and `PAPERBULL_EXTENDED_ACTIONS_LIVE`. At the time of the write, no live portfolio held anything on a superseded instrument, so the first flag-on runs claimed 0 migrations (`job_runs` 9997 and 10008, 2026-12-08) — the next genuine switch on a held position is the first live test of this milestone's engine half outside a fixture.

**The clean figures, and why M3c's are not quoted here.** Task 5's exit measurement re-ran every M3c entrant over three windows (ten years, from 2018, from 2022) against the repaired, stored tables. In that table (2026-12-07), frozen value is 0 for `dual_momentum`, 0.48 % or less for `nifty200_mom30` (RELINFRA, a false positive: it still trades) and at most **0.606 %** for `midcap150_mom50`; `lowvol50` (3.1–3.5 %) and `clenow_momentum` (2.6 %) carry more, all of it in **four** names that merged or left with no successor listing — GSKCONS, HDFC, JBCHEPHARM and JSLHISAR — out of this milestone's scope by design (see its deferred note). **The actual clean numbers are measurements, not facts to copy into a reference page** — this project's own rule is to quote a figure with its query and date, never let it go stale in prose. Read `docs/superpowers/notes/2026-12-05-isin-successions-rulings.md`'s Task 5 section for the full table, or re-run `backend/scripts/successions_exit_measure.py <entrant> <start> <end>` (read-only, one window per run) for a fresh one.

**What a holder sees at a switch**, and the two new `make` commands and settings, are in the README's "Price continuity across ISIN changes" section — read it before touching anything that reads or writes a holding, an order or a corporate action.

**New modules** (`architecture.md` has the full table): `market_data/instruments/successions.py` (the rule, detection, the reviewed file, `make successions`), `market_data/corporate_actions/history.py` (the ETF/SME feed ingest, `make corporate-actions-history`), `research/chains.py` (stitched point-in-time reads across a succession), plus extensions to `trading/corporate_actions.py` (the migration) and `trading/validation.py` (the superseded-listing refusal).

**What this milestone deliberately does not fix**, each with an owner, is in `docs/superpowers/notes/2026-12-08-isin-successions-deferred.md`: mergers and demergers with no successor listing (JSLHISAR, GSKCONS, HDFC, JBCHEPHARM, and four demergers the exit gate's own exemption cannot distinguish from a real price move), two unsourced `needs_factor` pairs (JSLL, GICL), two SME parser gaps (TOUCHWOOD, KKVAPOW), and — unrelated to code — rotating the Upstox token a review transcript once printed.

**Only the owner's merge to `main` remains.**

---

## M3e: merged to `main` 2026-12-13 (at `835c75b`) — launch (O5) has not run

Plan `docs/superpowers/plans/2026-12-03-m3e-model-portfolios-leaderboard.md`.
M3c's deferred half: the champion-rule reversal the owner decided
2026-12-05, the six model portfolios (first writer of
`PortfolioKind.MODEL`), and the Track-record Arena leaderboard with
overlaid equity curves. Depended on ISIN successions merging first (a
model portfolio holding a stock through a split must not freeze, the same
defect that milestone fixed for user portfolios) and closed `mom_regime`'s
last blocker (`PointInTimeData.mood()`/`.rewind()`) now that M3b is done.

| task | state |
|---|---|
| 1 the book visible to `select`, stateless `clenow_momentum`, one planner | complete, reviewed |
| 2 `PointInTimeData.mood()` + `mom_regime` | complete, reviewed |
| 3 champion rule amended (cash-sitters eligible) | complete, reviewed |
| 4 migration `0023`, `recommendations` package, storage | complete, reviewed, applied to `paperbull` (O1) |
| 5 curve statistics, entrant registry, backtest cycle | complete, reviewed |
| 6 model portfolios: launch + nightly runner | complete, reviewed (two review rounds; C1/I1/I2/I3 fixed) |
| 6b (controller-added) equity shares only in the index universes | complete |
| 7 live results + champion evaluation | complete, reviewed |
| 8 the Arena API | complete, reviewed |
| 9 the Track record leaderboard tab | complete, reviewed |
| 10 ruling log, deferred note, docs, gate | **complete** |
| 11 the whole-branch fix wave (F1–F5, F7, F8) | complete, reviewed; merged with the milestone |
| 12 follow-ups: F6 fixed (a late action scales only what was held at the ex-date, or refuses), the cancellation fence at the ex-date's open, the T11 re-review's nits | on branch `m3e-followups`, **not merged** |

**The real writes are done, except launch.** Migration `0023` is applied
(O1, 2026-12-10 00:30 IST). The semiannual backtest cycle has written and
been rewritten once (O2: 2026-12-10 on index universes that still admitted
funds/ETFs, then 2026-12-12 on the equity-only universes RULING 6b fixed —
the second write overwrote the same 13 rows in place). The champion has
been evaluated for the first time (O3, 2026-12-12 23:31 IST): 6
`strategy_champions` rows. **O5 — launching the six model portfolios — has
not run.** Zero `kind='model'` portfolios exist in `paperbull` (confirmed
2026-12-13). The README's "Arena: model portfolios and leaderboard (M3e)"
section has the exact launch runbook; the deferred note has what blocks it
(a dev-stack image rebuild to add `vectorbt`, which the containers do not
have today, plus the owner's launch-date decision).

**The ruling log is committed:**
`docs/superpowers/notes/2026-12-09-m3e-rulings.md` has R-A to R-N (the
plan's own), the task-prefixed rulings of Tasks 1–12 and the controller's
RULING 6b; each task's section states the running total. Task 10 enumerated
the set through Task 9 against the git-ignored ledger with no gap found. The
deferred note is `docs/superpowers/notes/2026-12-13-m3e-deferred.md`.

**Launch preconditions (O5), checked by command, not by this page:**
- `SELECT count(*) FROM portfolios WHERE kind='model'` is still 0;
- `make dev-stack-build` (the containers need `vectorbt`), then the
  README's flag-and-recreate step and `make arena-launch WRITE=1`;
- **`market_calendar` must have the launch year's rows.** It had none for
  2027 on 2026-12-13 (`SELECT count(*) FROM market_calendar WHERE day >=
  '2027-01-01'`). The weekly `calendar-sync` adds them once NSE publishes the
  2027 holiday list. A weekday holiday missing from the calendar reads as a
  session with no candles, and the runner waits at it ("waiting for
  candles"), so every model portfolio is left behind. It must be present
  before any launch, whichever launch date the owner picks.

**The headline finding, flagged for the owner to see before launch:** on
the real, equity-only-universe figures (post-RULING-6b), the Positional
default-view champion, `clenow_momentum`, wins at **1.25% CAGR** —
*below* `nifty50_bh`'s 8.35% over the same window. This is the champion
rule working as amended (R-F): `clenow_momentum` is the only Positional
entrant within the 25% drawdown limit, and the benchmark is excluded by
code, not by figure, so it never competes. Not a defect; an owner
observation recorded in the deferred note. **Parked by the owner
(2026-12-15) for later research**, which wants per-entrant detail and the
alternatives. Settle it before `make arena-launch WRITE=1`.

**New modules** (`architecture.md` has the full table): `recommendations/arena/`
(`registry.py`, `backtests.py`, `runner.py`, `launch.py`, `live.py`/
`live_data.py`/`live_stats.py`, `champions.py`, `models.py`/`repository.py`,
`routes.py`), `research/curve_stats.py`, `market_data/instruments/models.py`'s
`EQUITY_SHARES` constant, and the frontend's Track record page at
`/track-record`.

**What this milestone deliberately does not finish**, each with a blocker
and an owner, is in `docs/superpowers/notes/2026-12-13-m3e-deferred.md`:
the O5 launch prerequisites, `calendar_returns` stored as raw JSON floats,
the `needs_replay` recovery path ruled infeasible to build a real replay
for (T6-R14), two user-portfolio snapshots missing from the vectorbt-outage
incident, two more delivery-date mismatches and two more candle-parser
date gaps found auditing NSE file dates, the frontend in-place sabotage
breach (corrected within the same task, now a written rule in three
places), Swing having no entrant until M4, and several owner observations
about the champion rule's real figures.

**Only the owner's launch decision (and its preconditions above), and the
merge of `m3e-followups`, remain.**

---

## After M3c, ISIN successions and M3e

In dependency order:

1. **M3d**, which needs M3b, M3c and now reads M3e's `strategy_champions`/
   `model_signals` and must render a cash-sitting champion as "holds cash,"
   never an empty page (R-F). **Next, and unblocked**: M3b, M3c and M3e are
   all merged, and M3d does not depend on M3e's *launch*.
2. **M4** ML models — §5.1's triple-barrier labels and the three models;
   they join the Arena as entrants through the same `Strategy` interface,
   and are the owner of the Swing slot's still-empty champion (M3c Ruling
   60), M3e's live exit plans for model portfolios, and `quality50`'s
   fundamentals blocker. Also owns sector mood (§5.2) and
   `factor_longterm` (§6.2 usage 4), both deferred from M3b.
3. **M5** Sentiment, **M6** AI explanations. M5 owns macro news sentiment, deferred from M3b's component set.

**The ten-year backfill has run.** The owner ran `make backfill` and it finished on 2026-11-25. M3b then closed the two remaining gaps (`make pcr-history WRITE=1`, `make global-history WRITE=1`, both run 2026-11-30). Depth measured 2026-12-01 (re-measure rather than trust these):

| series | from | note |
|---|---|---|
| `candles_daily` | 2016-11-25 | 2,470 trading days. **Two days failed:** 2020-07-13 (`FormatDrift`, every row unusable) and 2022-08-08 (`UnicodeDecodeError`). Both are unrepaired; M3b's breadth has no row for either day (owner in the M3b deferred note). |
| `index:*`, `india_vix` | 2016-11-25 | ten years |
| `flow:fii_net`, `flow:dii_net` | 2016-11-28 | from Trendlyne (`make flow-history`), NSE nightly since 2026-10-01, plus the weekly gap-fill |
| `pcr:nifty` | 2016-11-25 | `nse_legacy` to 2023-12-29 (M3b's legacy F&O parser, `make pcr-history`), `nse` UDiFF from 2024-01-01 — ten years, closed by M3b |
| `global:*` | 2016-11-01 | S&P 500, Nasdaq, USD/INR, Brent, US 10Y — ten years, closed by M3b's `make global-history` (the nightly sync's in-progress-bar defect was fixed at the same time) |
| `market_mood_daily` | 2022-01-03 (scored) | 2,472 rows written back to 2016-11-25 (`warming_up`/`no_weights`/`all_unweighted` before 2022-01-03); M3b, `make mood-history` |

```sql
SELECT series_key, count(*), min(trade_date), max(trade_date) FROM market_series GROUP BY 1 ORDER BY 1;
```
