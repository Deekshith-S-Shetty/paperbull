# M3b Implementation Plan — the Market Mood Score

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking. The live ledger is `.superpowers/sdd/2026-11-29-m3b-market-mood/progress.md`.

**Goal:** Build §6.2's Market Mood Score: every component as a rolling 3-year percentile, combined with weights fitted walk-forward (not hand-picked), labelled Risk-off / Neutral / Risk-on, stored in `market_mood_daily` with its component breakdown, computed nightly, recomputable over history, and shown on the Dashboard's mood card with its regime and top contributors.

**Architecture:** Three layers, each owned by the module §2.2 assigns it.
- **`market_data`** (owns candles and `market_series`) gains the missing *inputs*: a legacy-format F&O PCR parser with a date seam, a PCR history backfill, a global-cues history backfill plus a fix to the nightly global sync, and `breadth.py`, which computes the four breadth series from `candles_daily` and stores them in `market_series`.
- **A new `sentiment` package** (§2.2: *"`sentiment` | … market mood score"*) holds the score: the component registry, feature assembly, the percentile engine, the walk-forward fit, composition and regime labelling, storage, the nightly job, the history command and the `/market/mood` route.
- **The frontend** upgrades `MarketMood.tsx` from a tile of raw series into a card with score, regime and top contributors, keeping the tiles underneath.

**Tech Stack:** Python 3.12, SQLAlchemy 2 async, Alembic, pandas only where already used, pytest + Hypothesis + testcontainers, ruff, `mypy --strict`; React 19, TanStack Query 5, Vitest + RTL, Playwright.

**Spec:** `docs/superpowers/specs/2026-09-14-paperbull-design.md`. §6.2 in full (components, score, regimes, sector mood, usage 1–4); §7 (`market_mood_daily | date, score, regime, components (jsonb), weights_version`); §8.1 (Dashboard "Market Mood card"); §8.2 (`GET market/mood?date=`); §5.4 (walk-forward: expanding window, purging, embargo equal to the label horizon); §5.5/§5.6 (the M3d consumers of the regime); §3.2 (schedule); §9.3 (*"Unit: … mood percentile/combination"* and *"No-lookahead: Features and mood computed on data truncated at t equal those computed on full data at t"*); §10.

**Prior notes this plan argues from:** `docs/superpowers/notes/2026-11-25-m3b-preflight-decisions.md` (the owner's three decisions and the 2026-11-29 depth table), `docs/superpowers/notes/2026-11-17-market-series-depth-and-pcr.md` (why `parse_fo_pcr` reads UDiFF only, and why it must not accept `OPTIDX`), `.superpowers/sdd/m3-scope-findings.md` (the existing `/market/mood` is a market-data tile, not the score).

---

## Global Constraints

Every task's requirements implicitly include this section.

- **Never run `make check`, `make e2e` or `make up`.** All three start the owner's containers. Run gate legs individually (Task 10 lists them).
- **Writes to `paperbull` are allowed; migrating it needs the owner's yes.** That is the current `CLAUDE.md` rule (owner's ruling, 2026-11-28). The plan's first draft read a stale copy that forbade every write, and R-I below is corrected accordingly. Idempotent, insert-only or re-runnable writes (the PCR and global backfills, the mood history) may run inside the milestone. **Applying migration `0021` is the one owner-gated step** (O1). **The live worker and beat containers mount `./backend`, the working tree, and reload on change.** So branch code is live the moment it is checked out: Task 7's `market-mood-2315` entry would fire against an unmigrated `paperbull`. O1 must be confirmed and applied before Task 7's schedule entry is committed.
- **Never touch Redis db 0 or 1, or ports 8000/5173.** Testcontainers are safe. Playwright run directly is isolated on 8001/5174, `paperbull_e2e` and Redis db 2/3.
- **Every correctness test runs on deterministic fixtures, never on database contents.** A figure from `paperbull` is a *measurement*: reported with its query and date, never a test's evidence.
- **Money is `Decimal` with explicit `ROUND_HALF_UP`.** The mood score is a ratio, not money, but every *stored* or *served* number in this milestone (percentile, weight, score, contribution, breadth fraction) is a `Decimal` quantized `ROUND_HALF_UP`. **`research/numeric.py` (`to_float(value: Decimal) -> float`, `from_float(value: float, scale: Decimal) -> Decimal`) is the only `Decimal`↔`float` boundary.** If a statistic (Spearman, realised volatility) is computed in `float`, it goes through those two functions. A second conversion site is a defect.
- **The clock is the injected `Clock`, never the wall clock.** Trading days are judged in IST and every crontab is written in IST (`celery_app.conf.timezone = "Asia/Kolkata"`).
- **External services:** NSE archives are paced through `NseHttp(min_interval=settings.nse_min_interval_seconds)` (0.5 s) with no concurrency. yfinance gets one request per ticker per run. A handful of probe requests to answer a question is normal operation; a sweep is the owner's.
- **No money arithmetic in TypeScript.** The frontend formats strings the server sends and does no arithmetic on the score or contributions.

### The sabotage protocol (test-discipline.md, verbatim in spirit)

After the tests pass, **commit**, then break the code and watch the tests fail. Committing first is the lesson from M3c: it saved work from a mid-round rate limit twice.

1. **Restore with `cp`, never `git checkout --`.** Back up, sabotage, measure, copy back, `cmp`.
2. **`grep -c` the pattern first** and abort unless the count is what you expect. **Confirm the module still imports** before believing a green run.
3. **Name the failing test, not a count.**
4. **A sabotage may not fire. Report why. Never reshape a fixture until it fires.** "This cannot fire, and here is the structural reason" is a finding. Several rows below already predict a no-fire and say why. If you find the prediction wrong in either direction, record it in the ledger.

### How this plan specifies tests

As M3c did, and for the same measured reason (prescribed fixtures were wrong more often than useful): each task names the **properties** its tests must pin and the **traps** that make them easy to get wrong. It leaves fixture construction to the implementer, who has the data shapes in front of them. Where a literal is hand-computable it is given. Every task still owes its sabotage table with asserted match counts.

---

## Pre-flight findings that bind this plan

Measured 2026-11-29 against the `paperbull` database (read-only, `SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY`) and with five NSE archive probes. Each one changed what this plan contains.

### 1. Depth, re-measured

```sql
SELECT series_key, source, count(*), min(trade_date), max(trade_date) FROM market_series GROUP BY 1, 2 ORDER BY 1, 2;
```

| series | rows | from | to |
|---|---|---|---|
| `index:*` (6), `india_vix` | 2,471 each | 2016-11-25 | 2026-11-27 |
| `flow:fii_net`, `flow:dii_net` | 2,440 trendlyne + 34 nse each | 2016-11-28 | 2026-11-27 |
| `pcr:nifty` | 716 | **2024-01-01** | 2026-11-27 |
| `global:*` | 37–45 | **2026-10-02** | 2026-11-29 |

`alembic_version` is `0020`. **`job_runs` holds `market_series_backfill | succeeded` for all 2,469 trading days**, so re-running `make backfill` will not re-fetch PCR: every day is already claimed. The PCR backfill needs its own driver (Task 2).

### 2. The PCR format seam is 2024-01-01, and the legacy format reproduces the stored UDiFF figure exactly

| file | result |
|---|---|
| UDiFF `BhavCopy_NSE_FO_…_20231229_…` | **404** (and `pcr:nifty` begins 2024-01-01) |
| legacy `historical/DERIVATIVES/2024/JAN/fo02JAN2024bhav.csv.zip` | 200, 57,054 rows |
| legacy `…/2024/JUL/fo05JUL2024bhav.csv.zip` | 200 |
| legacy `…/2024/JUL/fo10JUL2024bhav.csv.zip` | **404** |

So the two formats overlap from 2024-01-01 to about 2024-07-05. That gives six months of days on which a legacy parse can be checked against a stored UDiFF figure. The legacy header is `INSTRUMENT,SYMBOL,EXPIRY_DT,STRIKE_PR,OPTION_TYP,OPEN,HIGH,LOW,CLOSE,SETTLE_PR,CONTRACTS,VAL_INLAKH,OPEN_INT,CHG_IN_OI,TIMESTAMP,` (a trailing empty column), and its instrument codes are `FUTIDX, FUTSTK, OPTIDX, OPTSTK`. Summing `OPEN_INT` over `SYMBOL=NIFTY, INSTRUMENT=OPTIDX` by `OPTION_TYP`:

| day | call OI | put OI | legacy PCR | stored UDiFF PCR |
|---|---|---|---|---|
| 2024-01-02 | 174,991,175 | 161,531,425 | **0.9231** | 0.923100 |
| 2024-07-05 | 124,718,625 | 149,056,725 | **1.1951** | 1.195100 |

**The F&O seam is not `UDIFF_CUTOVER`.** `nse/urls.py`'s `UDIFF_CUTOVER = date(2024, 7, 8)` is the *cash-market* seam. Reusing it for F&O would send January–July 2024 to the legacy parser, which happens to work, and would hide the fact that the two seams differ.

### 3. The global cues carry weekend dates, and the nightly sync stores an in-progress bar

`global:usdinr`'s 45 rows include **7 Saturdays and 6 Sundays**, and `global:brent`'s 39 include **6 Sundays**. The Monday 2026-11-16 `usdinr` row has `updated_at` 07:27 IST Monday. That is 01:57 London, so the row holds a bar that had **two hours of trading in it**, and nothing ever revised it. `sync_global_cues` stores only `candles[-1]` from a 7-day window, so the last bar wins whether or not it has closed. Four `global:sp500` dates (2026-10-02, 10-20, 11-10, 11-24) fall on days that are not Indian sessions.

Two consequences. (a) A history backfill of settled bars and the nightly rows would disagree on the same date. (b) A stored row's `trade_date` cannot be assumed to mean "the session that closed before India opened". Task 2 measures each ticker's bar-date semantics before any alignment code exists, and Task 4's alignment rule is written against the bar's **close instant**, not its date.

### 4. NSE's `prev_close` is unadjusted on split and bonus ex-dates

Of 268 split/bonus ex-dates between 2018 and 2025 that join to a candle, **264 carry `prev_close` equal to the raw previous close**, and 3 carry the adjusted one. An advance/decline count from `close > prev_close` would therefore record **every split as a decline**. Corporate actions: 361 splits (17 unlinked) and 398 bonuses (47 unlinked), from 2016-12. Breadth must compare corporate-action-normalised closes (Ruling R-H).

### 5. The instrument table distinguishes ETFs by ISIN, not by any flag

`instruments` has no ETF or instrument-type column, and no `sector` column either. The ISIN prefix does the job:

| series | `INE` (company equity) | `INF` (mutual-fund units: ETFs) | `IN9` (DVRs, partly paid) |
|---|---|---|---|
| EQ | 2,891 | **447** | 3 |
| BE / BZ | 531 / 215 | — | 0 / 1 |
| SM / ST (SME) | 505 / 161 | — | — |

The breadth universe grows from **1,527 instruments a day (2016) to 2,408 (2026)**, measured over `INE` and non-SME. A raw count such as new highs minus new lows therefore drifts with listings, not mood.

### 6. The fit objective, measured, and the reason R-A changes

The controller proposed fitting against the forward 21-session **return** of the Nifty 50. Measured on real data (Spearman over the full sample, then walk-forward on 3-year rolling mid-rank percentiles with a 21-session embargo). This is a measurement, not evidence for any test:

| component | IC vs forward 21d **return** | IC vs forward 21d **realised vol** |
|---|---|---|
| India VIX level | **+0.185** (by year: −0.61 … +0.49) | **+0.596** (by year: +0.11 … +0.71, never negative) |
| VIX 5-day change | +0.061 | +0.136 |
| FII net, 5-day sum | +0.036 | −0.109 |
| DII net, 5-day sum | −0.068 | −0.030 |
| Nifty 50 vs 200-DMA | **−0.099** | −0.197 |
| PCR (2024 onward only) | −0.008 | −0.008 |

Walk-forward on percentiles, folds effective at the first session of each year:

- **Forward return:** in every fold 2022–2026, VIX carries IC +0.17 to +0.25 and Nifty-vs-200-DMA +0.07 to +0.25. **No component clears a 2/√(n/21) noise floor in any fold.** So a floor makes the score NULL everywhere. Without a floor, VIX enters with a positive sign, which means **a VIX spike would read as Risk-on**.
- **Forward realised vol, negated:** VIX IC is −0.59 to −0.67 in every fold and clears the floor in every fold. FII is +0.08 to +0.21 and DII flips sign; neither clears. Nifty-vs-200-DMA is −0.43 in 2022 and +0.05 after.

This is why Ruling R-A changes the target. It also forecasts the outcome: **on the components measurable today, the fitted score may be the VIX percentile alone.** Breadth, PCR and the global cues are not yet measurable. The owner should know this before the first real fit, not after.

### 7. When the first score can exist

Session 756 (the 757th Nifty session, the first with a full 3-year window) is **2019-12-19**. The 2021 fold would have about 230 embargoed labels, which is under the 252 minimum. **So the first fold is effective 2022-01-03, and the first score is about five years old, not seven.** Breadth components start later still: the 200-DMA needs 200 sessions, then 756 more.

### 8. Sector mood is cheap in data and has no consumer

All 2,469 `ind_close_all_*.csv` files are in `backend/var/cache/nse/`, so sector indices could be re-parsed with no HTTP at all. But `TRACKED_INDICES` excludes them, no instrument carries a sector (no column exists), and nothing in M3 consumes sector mood. §5.2's sector features are M4's. See Ruling R-F.

---

## Rulings this plan makes

Each states what it costs if wrong. R-A to R-I answer the controller's proposals, and the heading says whether each was adopted or changed. R-J onward are new. Task 10 copies every ruling, plus any the tasks add, into `docs/superpowers/notes/<date>-m3b-rulings.md`.

### R-A — The fit objective. **Changed.**

**Target:** the **negated forward 21-session realised volatility** of `index:nifty_50`. For session *t* it is −√(mean of r²) over the log returns r of sessions t+1 … t+21, not demeaned. Spearman is rank-based, so ranking by −Σr² is equivalent and needs no square root. Higher means calmer, which means greed.

**Why not the forward return.** Three reasons, the first decisive.
1. **§6.2's usage 4 presupposes the score is descriptive.** It says: *"For Long-term, 'extreme fear as a buying opportunity' is tested as a hypothesis in the backtest and adopted only if supported."* If the score were fitted to forward returns, a low score would mean low expected return by construction, and that hypothesis would be false by definition, which makes the test meaningless. "Directional effects are learned, not assumed" sits in the *Usage* list. It governs how the score is used, not how its fear axis is built.
2. **Measured, the return target inverts the axis** (Pre-flight 6). VIX predicts higher 21-day returns (the contrarian effect), so a learned sign would put a VIX spike at the greed end. The score would contradict its own "fear → greed" definition, and §5.5's risk-off rules would relax during crashes.
3. **§11:** *"Market mood is expected to add most value through avoiding bad periods and sizing."* Sizing is a risk decision, and forward volatility is the risk quantity that is actually predictable (Pre-flight 6).

**Weights.** For each component, in each fold: IC = Spearman(adjusted-percentile input, target) over the training labels. **sign = sign(IC)** (learned, as proposed). **weight = |IC| if |IC| > 2/√(n/21), else 0**, where n is that component's training label count. Weights are normalised to sum to 1 over the non-zero ones. **No equal-weight fallback.** If every weight is 0, scores in that fold are NULL with `null_reason = "all_unweighted"`.

**Why a noise floor replaces the proposed "non-positive adjusted IC gets weight 0".** Under a learned sign, the sign-adjusted IC is |IC|, which is never negative. So the proposed zero rule is vacuous: it bites only at IC exactly 0, and the "every component zero" case becomes unreachable. Without some floor, noise enters with whatever sign it happens to have. Measured, sixteen components at |IC| ≈ 0.1 would together outweigh VIX at 0.6. The floor is a significance convention (about 95%, with overlapping 21-day labels deflating n to n/21), not a weight choice.

**Walk-forward.** Folds take effect on the **first Nifty session of each calendar year**. The training window is **expanding** (§5.4), with at least **252 labels per component** (`insufficient_history` otherwise). **The look-ahead trap, named:** the target at s uses closes through s+21, so a label at session index s is admissible for a fold effective at index e **only if s + 21 < e**. Otherwise the last 21 labels read prices the score has not seen. This is §5.4's embargo equal to the time barrier. Weights are stored by `effective_from`, and the score at t uses the row with the greatest `effective_from ≤ t`.

**Costs if wrong.** The score measures a risk regime, not an expected return. Measured, high-VIX periods carried *higher* 21-day returns, so M3d's risk-off rules (stricter threshold, fewer picks, half-size positions) may cost return precisely when it was best. That is the trade §11 asks for, and it is measurable: §5.7's `mom_regime` entrant ("scaled to cash in Risk-off") will price it in the Arena. A second cost: the floor may leave a VIX-only score (Pre-flight 6). Lowering it is a one-constant change, but it admits components the data cannot distinguish from noise.

### R-B — Percentiles. **Adopted, with two additions and a corrected date.**

The window is a component's **last 756 non-missing observations, ending at and including t**. Each point is ranked against that window only, so the computation is point-in-time. The rank is the **mid-rank**: `pct = (count(x < xₜ) + ½·count(x = xₜ)) / n`, where the equal count includes xₜ itself. That makes it symmetric: pct(−x) = 1 − pct(x). The sign flip (adjusted = 1 − pct) then mirrors exactly. A component is not scored before it has 756 observations (`warming_up`). There is no shorter warm-up: §6.2 says three years. A component missing on t is excluded, the weights are renormalised over those present, and the breakdown records it as `missing`.

**Addition 1, a coverage floor.** A day scores only if the present components carry **at least 0.5 of the fold's total weight**. Otherwise it is NULL with `null_reason = "insufficient_coverage"`. Without this, a day on which every heavy component failed would be scored on a single minor one. **Cost:** a threshold chosen by judgement. It is a validity bar, not a weight, and it is one constant.

**Addition 2.** Percentiles use the *observation* count, not the session count. A flow series with ~31 missing days takes slightly more than 756 sessions to warm up. That is honest.

**Corrected date:** the first *percentile* is 2019-12-19, but the first *score* is 2022-01-03 (Pre-flight 7). **Cost:** five years of score history instead of seven, so any backtest consuming the regime starts in 2022.

### R-C — Direction of the scale. **Adopted. Mechanism stated.**

0 = fear, 100 = greed. The orientation comes from the target: negated volatility means calm is high. A component whose percentile rises with forward volatility therefore learns a negative sign and enters as 1 − pct. Three tests pin it, one per layer, because each catches a different break. Task 5: a component that rises before volatility rises must get `sign = −1`. Task 6: with explicit weights, raising an adjusted percentile must raise the score. Task 7: end to end on a fixture, a known-fear day (VIX spike, FII selling, breadth collapse) must score **< 35** and label `risk_off`.

### R-D — The event calendar. **Adopted.**

It is a set of dates, not a quantity, so it has no percentile. It is out of the score and deferred to **M3d**, which owns the regime banner ("banner explains why"). Recorded in the deferred note. **Cost:** none to the score. M3d has to build the calendar.

### R-E — Macro news sentiment. **Adopted.**

§6.2 marks it "From M5 onward". It is out, deferred to **M5**. The registry (Task 4) is closed over the 17 components below, and M5 adds an eighteenth. That triggers a full refit, because weights over a new component set are a new method.

### R-F — Sector mood. **Adopted as a deferral, owner M4.**

It is not nearly free. The data is: every `ind_close_all` file is cached (Pre-flight 8). But nothing in M3 consumes sector mood, and its consumer (§5.2's "Sector mood" features) needs an instrument-to-sector mapping that does not exist. `instruments` has no sector column. **Owner: M4**, which owns §5.2's features and needs that mapping anyway. **Cost:** none until M4. The cache makes the data step a re-parse rather than a crawl, and the deferred note says so.

### R-G — The feature set and its timing. **Adopted, with definitions.**

The sessions spine is the trade dates of `index:nifty_50`. Every feature is a value per spine session, or missing. All 17:

| key | definition | needs |
|---|---|---|
| `vix_level` | `india_vix` on t | — |
| `vix_5d` | ln(VIX_t / VIX_{t−5 sessions}) | both present |
| `fii_1d`, `dii_1d` | net flow on t (₹ cr) | present on t |
| `fii_5d`, `dii_5d` | sum over sessions t−4 … t | **all five present.** A missing day is missing, never zero |
| `ad_fraction` | advances / (advances + declines), from `breadth:adv_frac` | Task 3 |
| `above_50dma`, `above_200dma` | fraction of the breadth universe above its own 50/200-close SMA | Task 3 |
| `nh_nl` | (new 252-close highs − new lows) / eligible count | Task 3 |
| `pcr` | `pcr:nifty` on t | — |
| `nifty_vs_200dma` | C_t / mean(C over the last 200 sessions, including t) − 1 | 200 closes |
| `sp500_1d`, `nasdaq_1d` | ln(close_b / close_{b−1}), where b is the latest usable bar for t and b−1 is the bar before it in that series | two bars |
| `usdinr_5d`, `brent_5d` | ln(x(t) / x(t−5 sessions)), where x(t) is the latest usable bar's close for t | — |
| `ust10y_5d` | x(t) − x(t−5 sessions), a yield difference rather than a ratio | — |

Two notes. The A/D *fraction* replaces the ratio a/d because it is monotone in it (f = r/(1+r)), so the percentile ranks are identical, and it cannot divide by zero. NH−NL is **normalised by the eligible count**, because the universe grew 58% over the decade (Pre-flight 5).

**The global timing rule.** A global bar is usable for IST session t **only if it closed before 09:15 IST on t**. A US close (16:00 New York) lands at 01:30 or 02:30 IST the next morning. So for `^GSPC`, `^IXIC` and `^TNX` this reduces to "bar's exchange-local date < t". **For `INR=X` and `BZ=F` it cannot be assumed** (Pre-flight 3). Task 2 measures each ticker's bar-date-to-close-instant mapping and encodes it as a table. Task 4 applies it. Get this wrong and the history recompute uses a full bar where the nightly run had none, which is look-ahead, and the two disagree.

**Costs.** IC weighting ignores correlation between components (VIX level and change, FII 1d and 5d, S&P and Nasdaq), so a correlated cluster is counted more than once. A regression would correct that, but it would overfit 17 collinear inputs over about 5 effective years. On an Indian holiday, the US session before it never becomes anyone's "prior day".

### R-H — The breadth universe. **Changed.**

The universe on day t is instruments with `asset_class = nse_equity`, **ISIN prefix `INE`**, and current `series` not in `SME_SERIES` (`SM`, `ST`), that have a candle on t. So it **excludes** indices, the 447 `INF` mutual-fund units (ETFs) and the 4 `IN9` DVRs and partly-paid lines, which would double-count a company. It **includes** `BE`/`BZ`.

**Why not "EQ only".** `instruments.series` is **current state**, and candles carry no series. "EQ only" would remove every company in trade-for-trade settlement *today* from its *entire* history: 746 instruments, disproportionately the ones that deteriorated. That flatters historical breadth in exactly the way `research/universe.py`'s docstring warns against for current-state filters.

**Corporate-action normalisation.** Breadth compares **PIT-normalised closes** y_d = close_d / C(d), where C(d) is the product of the split/bonus `price_factor`s with **`ex_date ≤ d`** for that instrument. In frame t, the adjusted close is y_d · C(t), and C(t) is common to every close in a window ending at t. So every comparison (close vs SMA, 52-week extremes, today vs yesterday) equals the frame-t-adjusted comparison, **and y_d reads no action dated after d.** No look-ahead, by construction rather than by argument. `apply_price_factors` is not used: it quantizes to 4 dp, and it applies every known factor, so its output depends on the date the computation runs.

**Costs.** A company that moved from SME to the main board counts as main board for its SME years. The 64 unlinked splits and bonuses produce a false decline or new low on their ex-dates, and up to 200 sessions below their 200-DMA. That is a few instruments out of about 2,000 at any time. Dividends are not adjusted, which matches NSE's convention.

### R-I — Migrations, and every other write. **Adopted; the first draft's "stricter" reading is withdrawn.**

Task 6 writes `0021_market_mood.py` and tests it on testcontainers, including the auto-parametrised downgrade-and-upgrade in `tests/alembic/test_migrations.py`. **Applying it to `paperbull` is owner step O1**, the only owner-gated step: `CLAUDE.md` says to ask first before a schema migration. The first draft also made every real-data write an owner step, from a stale copy of `CLAUDE.md` that forbade writes. The current rule allows them. So:

- **O2 and O3 (PCR and global history) run as soon as Task 2 lands.** They write only `market_series`, which already exists, and they are idempotent. Running them early means **Task 5's fit and Task 7's dry run see PCR before 2024 and the global cues**, instead of a fit missing two components.
- **O4 and O5 (mood history) run after O1.**
- **O6 is not needed.** The worker and beat reload from the working tree.

**Cost if wrong:** none known. Each of these writes is re-runnable, and the only irreversible one (the migration) stays gated.

### R-J — Where the code lives. **New.**

- **Breadth** lives in `market_data/breadth.py`. `market_data` owns `candles_daily`, and §2.2 says *"modules never query another module's tables directly"*. It is **stored in `market_series`** under four `breadth:*` keys (`source="computed"`, through `upsert_points`, because a recompute is authoritative). The score then has exactly one input path, and the tile can show breadth.
- **The score** lives in a new **`paperbull/sentiment/`** package, because §2.2 assigns the market mood score to `sentiment`. `sentiment` consumes `market_data`, never the reverse.
- **`GET /market/mood` moves** from `market_data/live_routes.py` to `sentiment/routes.py`, with the same path. Leaving it there would make `market_data` import `sentiment` and invert §2.2's dependency direction.
- **`coverage-domain` gains `sentiment` at the same floor of 90**, added rather than lowered (Makefile comment: *"a gate that relaxes to admit each new package measures nothing"*).

**Cost:** one extra package. If the owner prefers `market_data/mood/`, moving it is a rename.

### R-K — The nightly schedule, and the pre-open mood. **New.**

The nightly job is **`market_mood_sync` at 23:15 IST, with a retry at 23:45.** That is after `eod-ingest-2300` (the last candle attempt), `market-series-retry-2130` and `market-flows-retry-2200`, and before the IST date rolls, after which `run_scheduled` would record tomorrow. On a calendar trading day with no `index:nifty_50` close for t, it **fails, so the run can be retried**. On a non-trading day it raises `SkipJob`. If candles are absent, it computes without breadth and records those components as `missing`, because no later candle attempt exists. `make mood-history` repairs the day afterwards.

§3.2's **08:45 "pre-open market mood"** has no consumer, since recommendations are generated after EOD. It is **deferred to M3d**, which can decide whether its banner needs it. **Cost:** the Dashboard shows the previous evening's score all day. If M3d needs the mood earlier in its own chain, it moves this entry.

### R-L — "Top contributing components". **New.**

With weights renormalised over the present components, ŵ, the contribution of component k is **c_k = 100 · ŵ_k · (a_k − ½)**, where a_k is its adjusted percentile. So Σc_k = score − 50 exactly. "Top contributors" are the three largest **|c_k|**, signed: a negative c_k pushes toward fear. **Cost:** none. It is a definition.

### R-M — Quantize, then label. **New.**

The score is quantized to 2 dp `ROUND_HALF_UP`, and **the regime is derived from the stored score**. Thresholds: `< 35` gives risk_off, `35 ≤ s ≤ 65` neutral, `> 65` risk_on. So 34.996 stores as 35.00 and labels `neutral`, rather than displaying 35.00 next to "Risk-off".

### R-N — The PCR seam and provenance. **New.**

`FO_UDIFF_FROM = date(2024, 1, 1)`, measured (Pre-flight 2). Before it, the legacy URL and `parse_fo_pcr_legacy`. On or after it, UDiFF and `parse_fo_pcr`, unchanged. The legacy backfill is **insert-only** (`insert_missing_points`), so a UDiFF row on an overlap day is never replaced. It uses `source="nse_legacy"`, which keeps the format distinguishable. It fetches with `cache=False`, because a UDiFF F&O file is about 1.7 MB and the NSE cache already holds 1.6 GB, and a one-off backfill earns no cache. **Cost:** a re-run re-downloads. The command skips days already stored, so it is resumable anyway.

### R-O — The global backfill overwrites. **New.**

The history backfill **upserts** settled bars (`upsert_points`, `source="yfinance"`, the same source as the nightly). The nightly rows it would replace are partial snapshots from the same source (Pre-flight 3), so they are not a higher authority. The nightly sync is fixed at the same time. It writes **every bar in its window that has closed** (per Task 2's close-instant table) and never an in-progress bar. A settled bar therefore replaces a partial one the next morning, and nightly and history converge. **Cost:** two months of partial snapshots are overwritten, and their only information was that they were partial. The command prints how many rows changed and the largest difference.

---

## File Structure

| file | responsibility |
|---|---|
| `market_data/nse/urls.py` (modify) | `FO_UDIFF_FROM`, `fo_bhavcopy_legacy_url`, `fo_bhavcopy_url_for(day)` |
| `market_data/nse/parsers.py` (modify) | `parse_fo_pcr_legacy`, `parse_fo_pcr_for(day, data)` |
| `market_data/jobs.py` (modify) | `sync_market_series` uses the seam dispatch; `sync_global_cues` writes settled bars only |
| `market_data/pcr_history.py` (new) | `make pcr-history`: legacy PCR backfill, insert-only, resumable, `--verify-overlap` |
| `market_data/global_history.py` (new) | `make global-history`: settled-bar backfill of the five cues; `GLOBAL_BAR_CLOSE` table |
| `market_data/breadth.py` (new) | the breadth universe, PIT-normalised closes, the four breadth series, one streamed pass |
| `market_data/series/keys.py` (modify) | `BREADTH_ADV_FRAC`, `BREADTH_ABOVE_50`, `BREADTH_ABOVE_200`, `BREADTH_NH_NL` |
| `sentiment/__init__.py`, `sentiment/mood/__init__.py` (new) | package |
| `sentiment/mood/components.py` | the closed registry of 17 components: key, label, input series |
| `sentiment/mood/features.py` | spine, feature assembly, global alignment |
| `sentiment/mood/percentiles.py` | rolling 756-observation mid-rank percentile |
| `sentiment/mood/fit.py` | target, embargo, folds, Spearman, noise floor, weights, OOS metric |
| `sentiment/mood/score.py` | composition, renormalisation, coverage floor, quantize-then-label, contributions |
| `sentiment/mood/models.py`, `repository.py` | `MoodWeights`, `MarketMoodDay`; upserts and reads |
| `alembic/versions/0021_market_mood.py` | `mood_weights`, `market_mood_daily` |
| `sentiment/mood/service.py` | `compute_mood(...)`, the one orchestration both job and history use |
| `sentiment/mood/jobs.py`, `history.py` | `market_mood_sync`; `make mood-history` |
| `sentiment/routes.py` | `GET /market/mood?date=` (moved from `live_routes.py`), now with `score` |
| `worker/tasks.py`, `worker/celery_app.py` (modify) | `market_mood_sync` registration, 23:15 and 23:45 |
| `Makefile` (modify) | `pcr-history`, `global-history`, `mood-history`; `sentiment` in `coverage-domain` |
| `frontend/src/components/MarketMood.tsx` (+ test) | the card |
| `frontend/e2e/market-mood.spec.ts` | seeded round trip |

Paths above are under `backend/src/paperbull/` unless they start with `frontend/`, `alembic/` (under `backend/`) or `Makefile`. Tests mirror the tree under `backend/tests/`, with a new `tests/sentiment/`.

---

## Task 1: The legacy F&O PCR parser and the format seam

**Model: cheapest tier (haiku).** This is a near-transcription of `parse_fo_pcr` with a second column mapping, and it has a measured oracle: two literal PCRs.

**Files:**
- Modify: `backend/src/paperbull/market_data/nse/urls.py`, `backend/src/paperbull/market_data/nse/parsers.py`, `backend/src/paperbull/market_data/jobs.py` (`sync_market_series` only)
- Test: `backend/tests/market_data/test_nse_urls.py`, `test_nse_parsers.py`, `test_jobs.py`; fixture `backend/tests/market_data/fixtures/fo_legacy_<date>.csv` (trimmed rows, zipped in-test)

**Interfaces:**
- Consumes: `ARCHIVES`, `_MONTHS`, `fo_bhavcopy_url(day: date) -> str` (UDiFF only) in `nse/urls.py`. `parse_fo_pcr(data: bytes, *, symbol: str = "NIFTY") -> Decimal | None`, `read_zip_csv(data: bytes) -> str`, `_records(text)`, `_lenient_decimal(column, value)` in `nse/parsers.py`. `sync_market_series(session, deps: JobDeps, day) -> str` in `market_data/jobs.py`, which currently calls `deps.http.get_bytes(fo_bhavcopy_url(day), cache=True)` then `parse_fo_pcr`.
- Produces: `FO_UDIFF_FROM: date = date(2024, 1, 1)`. `fo_bhavcopy_legacy_url(day: date) -> str` → `{ARCHIVES}/content/historical/DERIVATIVES/{YYYY}/{MON}/fo{DD}{MON}{YYYY}bhav.csv.zip`. `fo_bhavcopy_url_for(day: date) -> str`. `parse_fo_pcr_legacy(data: bytes, *, symbol: str = "NIFTY") -> Decimal | None`. `parse_fo_pcr_for(day: date, data: bytes) -> Decimal | None`.

**Properties the tests must pin:**
- The legacy parser sums `OPEN_INT` over `SYMBOL == symbol` and `INSTRUMENT == "OPTIDX"`, split by `OPTION_TYP` `CE`/`PE`, and returns put/call quantized to 4 dp `ROUND_HALF_UP`. It returns `None` when call OI is 0.
- **The legacy figure equals the UDiFF figure for the same day.** A fixture built from the 2024-01-02 shape must reproduce **0.9231**. Pre-flight 2 gives the call/put totals, so a trimmed fixture can carry rows that sum to them. Restate the literal in the test.
- **The seam straddles:** `fo_bhavcopy_url_for(date(2023, 12, 29))` is the legacy URL and `fo_bhavcopy_url_for(date(2024, 1, 1))` is the UDiFF URL.
- `sync_market_series` for a pre-seam day fetches the legacy URL and writes `pcr:nifty`. Witness it with a fake `NseHttp` that records the URLs it was asked for, not only the stored value.

**Traps:**
- **Do not touch `parse_fo_pcr`.** Its docstring explains why it must never accept `OPTIDX`: a both-ways accept made a parser that matched nothing look intentional for two months. The legacy function is a separate column mapping, not a widened filter. Update `parse_fo_pcr`'s last sentence ("a different function's job") to name `parse_fo_pcr_legacy`.
- **`UDIFF_CUTOVER` is the cash-market seam (2024-07-08). Do not reuse it.** Reusing it is "wrong but works" for January–July 2024, because both formats exist then. That is exactly why nothing would catch it.
- The fixture must include **non-Nifty `OPTIDX` rows** (BANKNIFTY) and **Nifty `FUTIDX` rows**, or a removed symbol filter or instrument filter has no target (catalogue family E).
- The rounding mode needs a fixture whose ratio has a 5 in the fifth decimal and an even fourth digit (for example put 24,689 and call 20,000 give 1.23445). Otherwise `ROUND_HALF_EVEN` and `ROUND_HALF_UP` agree (family B).

- [ ] **Step 1:** Write the failing tests above.
- [ ] **Step 2:** Run `cd backend && uv run pytest tests/market_data/test_nse_parsers.py tests/market_data/test_nse_urls.py tests/market_data/test_jobs.py -q` and watch them fail.
- [ ] **Step 3:** Implement. One real legacy file may be fetched once, by hand, to trim a fixture from: it is a single archive request. Commit the trimmed CSV, not the 740 KB zip.
- [ ] **Step 4:** Run the tests and watch them pass. Then run the whole `tests/market_data` directory.
- [ ] **Step 5: Commit**, then sabotage:

| sabotage | must fail |
|---|---|
| legacy filter `"OPTIDX"` → `"FUTIDX"` | the 0.9231 literal test |
| swap the `CE`/`PE` accumulators | the 0.9231 literal test (it gives the inverse, 1.0833) |
| drop the `SYMBOL` filter | the BANKNIFTY-contamination test. **No-target if the fixture has no BANKNIFTY rows**, so report it as such |
| `ROUND_HALF_UP` → `ROUND_HALF_EVEN` in the legacy parser | the tie-at-the-fifth-decimal test |
| `FO_UDIFF_FROM = date(2024, 1, 1)` → `date(2024, 7, 8)` | the straddle test (2024-01-01 must be UDiFF) |
| `sync_market_series` keeps calling `fo_bhavcopy_url` | the recorded-URL test for a pre-seam day |

- [ ] **Step 6:** Commit any test additions. Message: why the seam is its own constant.

---

## Task 2: The history backfills, and the nightly global sync fix

**Model: standard (sonnet).** It integrates three paths into one live nightly job, and it needs a measurement that decides a constant.

**Files:**
- Create: `backend/src/paperbull/market_data/pcr_history.py`, `backend/src/paperbull/market_data/global_history.py`
- Modify: `backend/src/paperbull/market_data/jobs.py` (`sync_global_cues`), `Makefile` (`pcr-history`, `global-history`, **neither depending on `up`**, matching `flow-history`)
- Test: `backend/tests/market_data/test_pcr_history.py`, `test_global_history.py`, `test_jobs.py`

**Interfaces:**
- Consumes: Task 1's `fo_bhavcopy_legacy_url`, `parse_fo_pcr_legacy`, `FO_UDIFF_FROM`. `insert_missing_points(session, points, *, source, clock) -> int` and `upsert_points(...) -> int`, `load_series(session, series_keys, start, end) -> dict[str, list[MarketSeriesPoint]]`, `SeriesPoint(series_key, trade_date, value, open=None, high=None, low=None)` in `market_data/series/repository.py`. `NseHttp(cache_dir, *, min_interval, headers=None)`, `get_bytes(url, *, cache: bool)`, `NotPublished` in `market_data/nse/http.py`. `YFinanceAdapter(*, download=None, clock)`, `async daily_candles(symbol, start, end) -> list[IntradayCandle]` in `market_data/yf/adapter.py`. Its `_trading_date_ts` converts a tz-aware index to UTC, which is **how a London-midnight bar becomes the previous UTC date**, so probe this. `keys.GLOBAL_TICKERS`. `flow_history.py` is the CLI pattern to copy: `_main`, `main`, argparse `--start/--end/--write`, a dry run by default.
- Produces: `async def backfill_pcr(session, http, *, start: date, end: date, clock: Clock, write: bool) -> PcrSummary`, where `PcrSummary` holds fetched, inserted, skipped_stored and not_published counts. `async def verify_pcr_overlap(session, http, *, days: Sequence[date]) -> OverlapReport` (the largest |legacy − stored|). `GLOBAL_BAR_CLOSE: dict[str, BarClose]`, the per-ticker mapping from a stored bar date to the instant that bar closed, with `def bar_closed_before(ticker: str, bar_date: date, instant: datetime) -> bool`. `async def backfill_global(session, yahoo, *, start, end, clock, write: bool) -> GlobalSummary`, holding per-ticker offered, changed and max_diff.

**Step 0, a measurement before any code: probe yfinance's bar dates.** One `yf.download` call per ticker over a recent two-week window that spans a weekend. Print the raw index **with its timezone** and the IST instant each bar was published. Record in the ledger, per ticker, what instant a bar's date denotes, and **explain the weekend-dated `usdinr` and `brent` rows** (Pre-flight 3). From that, write `GLOBAL_BAR_CLOSE`. For the US tickers the expectation is 16:00 America/New_York on the bar date. If the FX or Brent mapping cannot be pinned with confidence, take the **conservative** one, which uses the bar later, and record it as a ruling. Five requests in total.

**Properties:**
- **PCR backfill.** It is insert-only, so on an overlap day the stored UDiFF row survives a legacy value that differs. It skips days already stored *before* fetching, which makes it resumable and idempotent. Weekends cost no request. A `NotPublished` weekday is a holiday and is counted, not failed. A parse yielding `None` from a published file is counted separately (`no_pcr_in_file`), because conflating it with "not published" is what hid the original PCR defect for two months.
- **`verify_pcr_overlap`** reads stored rows and fetches legacy files. It writes nothing, so a few overlap days can be checked against real NSE files as a measurement.
- **Global backfill.** Only bars that `bar_closed_before(ticker, bar_date, now)` are written. It upserts (Ruling R-O). It reports per-ticker changed rows and the largest difference against what was stored.
- **The nightly `sync_global_cues`** writes every closed bar in its window and **never** a bar still in progress. An earlier partial snapshot stored for date d is corrected the next run.

**Traps:**
- `market_series_backfill` has already claimed every day (Pre-flight 1). The PCR backfill must not route through `run_backfill`'s job names.
- `daily_candles(symbol, start, end)` passes `end` to yfinance, which treats it as **exclusive**. A backfill ending "today" silently drops the last settled bar, or includes an in-progress one, depending on the zone.
- An injected fake `download` callable (the `YFinanceAdapter(download=...)` seam) is how these tests run offline. Do not let a test reach the network.
- **Pacing:** `pcr-history` goes through `NseHttp(min_interval=settings.nse_min_interval_seconds)`, sequential, about 1,850 weekday requests (about 1,770 trading days) for 2016-11-25 to 2023-12-31. Say so in the command's help text. The owner runs it (O2).

- [ ] **Step 0:** Run the probe and record the findings.
- [ ] **Step 1:** Write the failing tests. **Step 2:** Watch them fail.
- [ ] **Step 3:** Implement. **Step 4:** Run `cd backend && uv run pytest tests/market_data -q` and watch it pass.
- [ ] **Step 5 (measurement, optional):** Run `verify_pcr_overlap` over 3–5 overlap days, using a read-only session and a handful of archive requests. Record the largest difference. Pre-flight 2 predicts 0.
- [ ] **Step 6: Commit**, then sabotage:

| sabotage | must fail |
|---|---|
| PCR backfill `insert_missing_points` → `upsert_points` | the overlap-survives test |
| remove the skip-already-stored check | the no-refetch test (count fake HTTP calls) |
| `NotPublished` re-raised instead of counted | the holiday test |
| `bar_closed_before` → always `True` | the in-progress-bar test (global backfill and nightly) |
| `sync_global_cues` back to `candles[-1]` only | the partial-snapshot-is-corrected test |
| `GLOBAL_BAR_CLOSE["^GSPC"]` close hour 16 → 0 | the US-close boundary test. **May not fire** if every fixture bar is dated far from the boundary. Report if so |

- [ ] **Step 7:** Commit. Message: why the global rows were partial, and why the backfill may overwrite them.

---

## Task 3: Breadth

**Model: standard (sonnet).**

**Files:**
- Create: `backend/src/paperbull/market_data/breadth.py`
- Modify: `backend/src/paperbull/market_data/series/keys.py`
- Test: `backend/tests/market_data/test_breadth.py`

**Interfaces:**
- Consumes: `CandleDaily` (`instrument_id`, `trade_date`, `close NUMERIC(14,4)`; `prev_close` is **unadjusted on ex-dates**, Pre-flight 4) in `market_data/candles/models.py`. `Instrument` (`isin`, `series`, `asset_class`) in `market_data/instruments/models.py`. `CorporateAction` (`instrument_id: int | None`, `ex_date`, `kind`, `price_factor NUMERIC(20,10)`) and `ActionKind.SPLIT`, `ActionKind.BONUS` in `market_data/corporate_actions/models.py`. Read them in **one** query for all instruments, not `CorporateActionsService.price_factors` per instrument. `SME_SERIES` in `nse/parsers.py`. `AssetClass.NSE_EQUITY` in `market_data/sessions.py`. `upsert_points(..., source="computed", ...)`.
- Produces: keys `BREADTH_ADV_FRAC = "breadth:adv_frac"`, `BREADTH_ABOVE_50 = "breadth:above_50dma"`, `BREADTH_ABOVE_200 = "breadth:above_200dma"`, `BREADTH_NH_NL = "breadth:nh_nl"` (all ≤ 32 characters, the `series_key` width). `@dataclass(frozen=True) class BreadthDay` holding `trade_date`, advances, declines, above_50, eligible_50, above_200, eligible_200, new_highs, new_lows and eligible_252, all ints. Methods `def points(self) -> list[SeriesPoint]` give fractions quantized to 6 dp `ROUND_HALF_UP`, and a fraction with a zero denominator is **omitted**, not zero. `async def compute_breadth(session: AsyncSession, start: date, end: date) -> list[BreadthDay]`. `async def store_breadth(session, days, *, clock) -> int`.

**Definitions (Ruling R-H):**
- Universe on t: `asset_class = nse_equity`, `isin LIKE 'INE%'`, `series NOT IN SME_SERIES`, and a candle on t.
- y_d = close_d / C(d), with C(d) = Π `price_factor` over split/bonus actions with `ex_date ≤ d`. Linked actions only.
- Advance: y_t > y_prev, where prev is that instrument's previous candle. Decline: y_t < y_prev. Unchanged counts as neither.
- Above the N-DMA: y_t > mean(y over the instrument's last N candles, including t). Eligible only with ≥ N candles.
- New high: y_t > max(y over the prior 251 candles). New low: y_t < min(…). **Strict.** Eligible only with ≥ 252 candles.
- One **streamed** pass ordered by `(instrument_id, trade_date)`, accumulating per-date counters (`session.stream`, or keyset batches). Load the lookback (≥ 252 candles before `start`) but report only `[start, end]`. **Never materialise the 5-million-row panel.**

**Properties:**
- **A single-day run equals the same day inside a long run.** `compute_breadth(t, t)` equals `compute_breadth(a, b)` at t. This is the property that makes the nightly job agree with the history recompute.
- **No look-ahead under truncation.** Deleting every candle and every corporate action dated after t leaves t's `BreadthDay` unchanged. The fixture must include a split **after** t, or the property is vacuous.
- **A split's ex-date is neither a decline nor a new low**, even though the fixture's `prev_close` is the raw previous close, as NSE's is.
- NH−NL is normalised: two days with identical proportions but universes of different size give the same fraction.

**Traps:**
- **`ex_date ≤ d`, not `< d`.** On the ex-date the close is already post-action. The off-by-one produces a false decline and a false new low on every split.
- `> max` rather than `≥ max`. A flat, untraded-but-listed stock is otherwise both a new high and a new low every day.
- **Window width is invisible to piecewise-uniform fixtures** (catalogue A). A 50 → 49 mutation fires only if the 50th-back close is the decisive one. Build a fixture where it is.
- **The eligibility floor needs a straddle:** one instrument with 199 candles and one with 200. A single instrument with 10 candles pins the floor's existence and leaves its value free.
- An `INF` ETF, an `IN9` DVR, an `SM` line and a `BE` line must each be in the fixture. Each exclusion test asserts the fraction, not a count, so the test sees a changed denominator as well as a changed numerator.

- [ ] **Steps 1–4:** Failing tests, watch them fail, implement, watch them pass with `uv run pytest tests/market_data/test_breadth.py -q`.
- [ ] **Step 5 (measurement):** Time `compute_breadth` over one real year in a read-only session, and record the rows per second. Task 7's dry run depends on it.
- [ ] **Step 6: Commit**, then sabotage:

| sabotage | must fail |
|---|---|
| `ex_date <= d` → `ex_date < d` in C(d) | the split-ex-date test |
| advance/decline from `close` vs `prev_close` (raw) | the split-ex-date test |
| drop the `INE` prefix filter | the ETF-exclusion test |
| drop the SME filter | the SME-exclusion test |
| restrict to `series == "EQ"` | the BE-inclusion test |
| `y_t > max` → `y_t >= max` | the flat-stock test |
| NH−NL not divided by eligible | the normalisation test |
| SMA window 50 → 49 | the decisive-50th-close test. **Predicted no-fire against any uniform fixture** |
| eligibility 200 → 199 | the 199/200 straddle |
| a fraction with a zero denominator emitted as 0 | the omitted-fraction test |

- [ ] **Step 7:** Commit.

---

## Task 4: The component registry, feature assembly and the percentile engine

**Model: standard (sonnet).**

**Files:**
- Create: `backend/src/paperbull/sentiment/__init__.py`, `sentiment/mood/__init__.py`, `sentiment/mood/components.py`, `sentiment/mood/features.py`, `sentiment/mood/percentiles.py`
- Modify: `Makefile` (`coverage-domain`'s loop becomes `for pkg in market_data trading research sentiment`; update its comment)
- Test: `backend/tests/sentiment/__init__.py`, `test_components.py`, `test_features.py`, `test_percentiles.py`

**Interfaces:**
- Consumes: `MarketSeriesPoint` rows as returned by `load_series` (grouped by key, ordered by date). The keys in `market_data/series/keys.py`, including Task 3's. Task 2's `bar_closed_before(ticker, bar_date, instant)` and `GLOBAL_BAR_CLOSE`. `IST` in `platform/clock.py`.
- Produces:
  - `@dataclass(frozen=True) class Component(key: str, label: str)` and `COMPONENTS: tuple[Component, ...]`. The 17 keys of Ruling R-G, in that order. The labels are the human text the API sends, so the frontend has no label table of its own.
  - `def spine(series: Mapping[str, Sequence[MarketSeriesPoint]]) -> list[date]`, the `index:nifty_50` trade dates.
  - `def assemble(series, sessions: Sequence[date]) -> dict[str, list[Decimal | None]]`, one aligned list per component key, `None` where missing. Pure: no session, no clock.
  - `def rolling_percentiles(values: Sequence[Decimal | None], *, window: int = 756) -> list[Decimal | None]`, the mid-rank of each non-missing value against its last `window` non-missing values. `None` while warming up or where the value is missing. Exact `Decimal` (or `Fraction`) arithmetic, quantized to 6 dp `ROUND_HALF_UP` on output.
  - `PERCENTILE_WINDOW = 756`.

**Properties:**
- **The registry is exactly the 17 keys.** Assert the whole tuple of keys, not a count. A counted set does not extend (catalogue B).
- **Percentile symmetry:** for any series, pct(−x)ₜ = 1 − pct(x)ₜ. Use Hypothesis. This pins the mid-rank against "count ≤".
- **Point-in-time:** `rolling_percentiles(values[:k+1])[k] == rolling_percentiles(values)[k]` for every k. Hypothesis again.
- **Warm-up straddle:** 755 observations give `None` at the last point, 756 give a value.
- **The window drops its oldest point:** a fixture where the 757th-back observation would change the rank.
- **The global alignment rule:** for session t, a US bar dated t is not usable and a bar dated t−1 is. For `INR=X` and `BZ=F`, use whatever Task 2 measured, with a fixture on its boundary.
- `fii_5d` with a missing day inside the five is `None`, not a four-day sum.
- `vix_5d` counts 5 **sessions** back. A fixture with a holiday or weekend gap must give a different value under a calendar-day reading.
- `nifty_vs_200dma` needs 200 closes, so use a 199/200 straddle.

**Traps:**
- **An assertion that imports `PERCENTILE_WINDOW` cannot catch a change to it.** Restate 756 as a literal in the test file (catalogue B).
- Percentiles have ties (flows rounded to 0.1 Cr, VIX to 2 dp). The mid-rank is what keeps a tie from systematically favouring one end.
- **Complexity:** naive ranking is O(n·w). That is about 17 × 2,500 × 756 comparisons for a history run, which is fine. Do not reach for float or numpy to speed it up without going through `research/numeric.py`.

- [ ] **Steps 1–4:** Failing tests, watch them fail, implement, watch them pass with `uv run pytest tests/sentiment -q`.
- [ ] **Step 5: Commit**, then sabotage:

| sabotage | must fail |
|---|---|
| mid-rank → `count(x <= xₜ)/n` | the symmetry property |
| window 756 → 755 | the warm-up straddle *and* the oldest-point test |
| rank against the full series (no window) | the PIT property |
| global alignment `bar_date < t` → `<=` | the US-bar-dated-t test |
| `fii_5d` treats a missing day as 0 | the missing-in-five test |
| `vix_5d` by calendar days | the gap test |
| remove a key from `COMPONENTS` | the whole-tuple test |

- [ ] **Step 6:** Commit.

---

## Task 5: The walk-forward fit

**Model: most capable (opus).** Its output is a decision, the weights, and it is where look-ahead hides.

**Files:**
- Create: `backend/src/paperbull/sentiment/mood/fit.py`
- Test: `backend/tests/sentiment/test_fit.py`

**Interfaces:**
- Consumes: Task 4's `assemble` output and `rolling_percentiles`. The Nifty close series, from the spine. `to_float` and `from_float` in `research/numeric.py`, if Spearman or volatility is computed in float.
- Produces:
  - `HORIZON = 21`, `MIN_TRAIN = 252`, `METHOD = "ic_negvol21_v1"`.
  - `def target(closes: Sequence[Decimal]) -> list[Decimal | None]`, giving −Σr² over sessions t+1 … t+21, where r is the log return, and `None` for the last 21 sessions.
  - `def fold_starts(sessions: Sequence[date]) -> list[int]`, the index of the first session of each calendar year.
  - `@dataclass(frozen=True) class ComponentWeight(key, ic: Decimal | None, n: int, floor: Decimal | None, sign: int, weight: Decimal, reason: str)`. Reasons are `"weighted"`, `"below_noise_floor"` and `"insufficient_history"`.
  - `@dataclass(frozen=True) class FoldWeights(effective_from: date, trained_through: date | None, method: str, components: tuple[ComponentWeight, ...], prior_oos_ic: Decimal | None)`.
  - `def fit_fold(percentiles: Mapping[str, Sequence[Decimal | None]], tgt: Sequence[Decimal | None], effective_index: int, sessions: Sequence[date]) -> FoldWeights`.
  - `def walk_forward(percentiles, tgt, sessions) -> list[FoldWeights]`, one per fold start with at least one component at `MIN_TRAIN`.
  - `def spearman(xs: Sequence[Decimal], ys: Sequence[Decimal]) -> Decimal | None`, the Pearson correlation of average ranks.

**Rulings it implements:** R-A in full. The training labels for fold e are indices s with s + 21 < e. The window is expanding from the first labelled session. Weight = |IC| above 2/√(n/21), normalised to sum 1 over non-zero weights, quantized to 6 dp. `prior_oos_ic` is the Spearman correlation between the previous fold's composite (Task 6's composition with that fold's weights) and the target, over labels that fell in the previous fold's own period and completed before e. That is the "backtest" half of "fitted in the walk-forward backtest". It is reported, never used to choose anything.

**Properties:**
- **Orientation (R-C, layer one):** a synthetic component that rises before realised volatility rises gets `sign = −1`. One that falls before it gets `+1`.
- **The embargo boundary:** a label whose window ends exactly on the effective session (s + 21 == e) is excluded, and one ending the session before is included. **This needs its own test. Task 7's truncation test cannot see it** (see Task 7's traps).
- **No future label:** values of the target after e can be changed arbitrarily without changing `fit_fold(..., e)`. Hypothesis.
- **The noise floor:** a pure-noise component is unweighted, and a strong one is weighted. **The floor uses n/21:** build a straddle where |IC| lies between 2/√n and 2/√(n/21).
- `MIN_TRAIN` straddle: 251 labels give `insufficient_history`, 252 are considered.
- **Expanding, not rolling:** a fixture whose early labels decide the sign.
- A fold where nothing clears the floor returns every weight 0 and does not raise. Task 6 turns that into NULL with "all_unweighted".
- Fold starts follow the sessions, not calendar dates: with 1 January a holiday, the fold starts on the first session.
- Weights sum to 1 within a quantum over the weighted components. Assert each individual weight literal as well, because a wrong weighting can still sum to 1.

**Traps:**
- **Realised volatility is not demeaned.** A demeaned standard deviation ranks a steadily trending window as calm. If no fixture separates the two, say so: the sabotage is predicted not to fire.
- **Spearman ties:** percentiles tie, so use average ranks. A first-occurrence ranking biases ties.
- **Overlapping labels:** n/21 is the effective-sample deflation. Do not "correct" it to n.
- **Do not import `HORIZON` or `MIN_TRAIN` into a test's expected value.** Restate 21 and 252 as literals.

- [ ] **Steps 1–4:** Failing tests (pure, no database), watch them fail, implement, watch them pass with `uv run pytest tests/sentiment/test_fit.py -q`.
- [ ] **Step 5: Commit**, then sabotage:

| sabotage | must fail |
|---|---|
| `s + HORIZON < e` → `<=` | the embargo-boundary test |
| embargo removed (`s < e`) | the no-future-label property |
| target not negated | the orientation test |
| floor removed | the pure-noise test |
| floor `√(n/21)` → `√n` | the n/21 straddle |
| `MIN_TRAIN` 252 → 251 | the 251/252 straddle |
| expanding → a rolling 756 window | the early-labels test |
| demeaned standard deviation | the trending-window test. **Predicted may not fire** |
| first-occurrence ranks in `spearman` | a tie-heavy Spearman literal |

- [ ] **Step 6:** Commit. Message: the target, and why not the forward return (Pre-flight 6).

---

## Task 6: Composition, regime labels, storage and the migration

**Model: standard (sonnet).**

**Files:**
- Create: `backend/src/paperbull/sentiment/mood/score.py`, `sentiment/mood/models.py`, `sentiment/mood/repository.py`, `backend/alembic/versions/0021_market_mood.py`
- Test: `backend/tests/sentiment/test_score.py`, `test_mood_repository.py`. `tests/alembic/test_migrations.py` picks up 0021 automatically.

**Interfaces:**
- Consumes: Task 5's `FoldWeights` and `ComponentWeight`. Task 4's `COMPONENTS`. `Base` in `platform/db.py`. `alembic/versions/0020_order_cancel_reason.py` is the head and the style model. Read `alembic/env.py` to see whether models must be imported for metadata.
- Produces:
  - Migration **`0021`** (`down_revision = "0020"`):
    - `mood_weights`: `effective_from DATE PRIMARY KEY`, `method VARCHAR(32)`, `horizon INT`, `trained_through DATE NULL`, `components JSONB`, `metrics JSONB`, `fitted_at TIMESTAMPTZ`.
    - `market_mood_daily`: `trade_date DATE PRIMARY KEY`, `score NUMERIC(5,2) NULL`, `regime VARCHAR(8) NULL`, `components JSONB NOT NULL`, `weights_version DATE NULL REFERENCES mood_weights(effective_from)`, `null_reason VARCHAR(32) NULL`, `computed_at TIMESTAMPTZ`. Plus `CHECK ((score IS NULL) = (regime IS NULL))`, `CHECK (score BETWEEN 0 AND 100)` and `CHECK ((score IS NULL) = (null_reason IS NOT NULL))`.
    - The downgrade drops `market_mood_daily`, then `mood_weights`.
    - §7 names the column `date`. It is `trade_date` here, the project's convention, recorded as a ruling.
  - `class Regime(StrEnum)`: `RISK_OFF = "risk_off"`, `NEUTRAL = "neutral"`, `RISK_ON = "risk_on"`. `def regime_of(score: Decimal) -> Regime`.
  - `@dataclass(frozen=True) class ComponentScore(key, value: Decimal | None, percentile: Decimal | None, adjusted: Decimal | None, weight: Decimal, contribution: Decimal | None, status: str)`. Statuses are `"scored"`, `"missing"`, `"warming_up"` and `"unweighted"`.
  - `@dataclass(frozen=True) class MoodResult(trade_date, score: Decimal | None, regime: Regime | None, components: tuple[ComponentScore, ...], weights_version: date | None, null_reason: str | None)`. Reasons are `"warming_up"`, `"no_weights"`, `"all_unweighted"` and `"insufficient_coverage"`. `def top_contributors(self, n: int = 3) -> list[ComponentScore]`.
  - `def compose(trade_date, values, percentiles, weights: FoldWeights | None) -> MoodResult`. `COVERAGE_FLOOR = Decimal("0.5")`.
  - `MoodWeights`, `MarketMoodDay` ORM. `async def upsert_weights(session, folds) -> int`, `async def upsert_days(session, results, *, clock) -> int`, `async def weights_in_force(session, day) -> MoodWeights | None` (greatest `effective_from ≤ day`), `async def mood_on_or_before(session, day) -> MarketMoodDay | None`. The last of these is the reader M3d will use. Numbers go into JSONB as **strings**, never floats.

**Properties:**
- **Direction (R-C, layer two):** with explicit weights, raising one weighted component's adjusted percentile raises the score, and a component with `sign = −1` enters as 1 − pct.
- **The score literal:** with every adjusted percentile equal to a, the score is 100·a. Use hand-computable weights, for example 0.5 and 0.5 with a of 0.2 and 0.4 giving 30.00.
- **Renormalisation:** a missing component's weight is redistributed, not counted as 0.5 and not counted as 0.
- **The coverage-floor straddle:** present weight of 0.49 gives NULL with `insufficient_coverage`, and 0.50 scores.
- **Regime boundaries:** 34.99 → risk_off, 35.00 → neutral, 65.00 → neutral, 65.01 → risk_on.
- **Quantize, then label (R-M):** a raw 34.996 stores 35.00 and labels neutral.
- **Contributions (R-L):** Σc equals score − 50 within a quantum. `top_contributors` orders by |c| (a large negative ranks first) and omits unweighted components.
- **The database refuses** a score with a NULL regime, a score of 100.01, and a NULL score without a reason. A migration-level test inserts each one.
- The upserts are idempotent: running twice gives identical rows.

**Traps:**
- `Decimal` equality is value-based. A 2 dp score test passes for a 4 dp bug whenever the fixture lands on a round value (catalogue B). Use values that are not exact at fewer places.
- A test asserting `regime_of(35)` and nothing else pins one side of one boundary. Assert all four.

- [ ] **Steps 1–4:** Failing tests, watch them fail, implement, watch them pass with `uv run pytest tests/sentiment tests/alembic -q`.
- [ ] **Step 5: Commit**, then sabotage:

| sabotage | must fail |
|---|---|
| label from the unquantized score | the 34.996 test |
| `< 35` → `<= 35` | the 35.00 boundary |
| `> 65` → `>= 65` | the 65.00 boundary |
| divide by total weight instead of present weight | the renormalisation test |
| `COVERAGE_FLOOR` 0.5 → 0.4 | the 0.49 straddle |
| `sign = −1` enters as pct, not 1 − pct | the direction test |
| contribution without the −½ | the Σc = score − 50 test |
| `top_contributors` sorted by c, not |c| | the large-negative test |
| drop the score/regime CHECK in 0021 | the database-refusal test |

- [ ] **Step 6:** Commit.

---

## Task 7: The orchestration, the nightly job and the history command

**Model: standard (sonnet).** This is integration, but its central test is the milestone's no-lookahead guarantee (§9.3). Read the traps twice.

**Files:**
- Create: `backend/src/paperbull/sentiment/mood/service.py`, `sentiment/mood/jobs.py`, `sentiment/mood/history.py`
- Modify: `backend/src/paperbull/worker/tasks.py`, `backend/src/paperbull/worker/celery_app.py`, `Makefile` (`mood-history`, **not depending on `up`**)
- Test: `backend/tests/sentiment/test_mood_service.py`, `backend/tests/worker/test_worker.py`

**Interfaces:**
- Consumes: Task 3's `compute_breadth` and `store_breadth`. Tasks 4–6. `load_series(session, keys, start, end)`. `load_calendar(session) -> TradingCalendar` with `.is_trading_day(day)` in `market_data/calendar/repository.py`. `SkipJob` in `platform/jobs/runner.py`. `JobDeps` and `MarketJob = Callable[[AsyncSession, JobDeps, date], Awaitable[str]]` in `market_data/jobs.py`. `JOBS`, `_run(job_name)` and the task naming `paperbull.<name>` in `worker/tasks.py`. `BEAT_SCHEDULE` in `worker/celery_app.py`. `tests/worker/test_worker.py`'s `test_every_job_has_a_registered_task_and_schedule` and `test_the_schedules_fire_at_the_instants_they_claim_in_ist`. `flow_history.py`'s `main` and `_main`, as the CLI shape.
- Produces:
  - `async def compute_mood(session: AsyncSession, clock: Clock, *, through: date, start: date | None = None, write: bool, refit: bool = False) -> MoodRun`. This is the one orchestration. It loads series through `through`, computes breadth over the range it reports (and stores it only if `write`), assembles, computes percentiles, fits folds whose start is ≤ `through` (with `refit=False`, the nightly default, it fits only a fold not yet stored and reuses stored ones; with `refit=True`, the history default, it refits every fold and replaces the rows, so a recompute after new history lands is a real refit, and determinism makes both paths agree), composes each day in `[start or through, through]`, and upserts when `write`. `MoodRun` carries the results, the folds and per-fold reports.
  - `async def market_mood_sync(session, deps: JobDeps, day: date) -> str`. It raises `SkipJob` on a non-trading day. On a trading day with no `index:nifty_50` close for `day`, it raises `RuntimeError`, which is retryable. Otherwise it returns `score=… regime=… weights=… missing=…`.
  - `JOBS["market_mood_sync"]`, the task `paperbull.market_mood_sync`, and Beat entries `"market-mood-2315"` (`crontab(minute=15, hour=23)`) and `"market-mood-retry-2345"`.
  - `make mood-history [START=… END=…] [WRITE=1]`, which runs `python -m paperbull.sentiment.mood.history`. **A dry run by default opens its transaction `READ ONLY`**, so a bug cannot write. It prints each fold's weights (ic, n, floor, reason), each fold's `prior_oos_ic`, the first scored date, and counts per year of each regime and of NULL by reason.

**Properties:**
- **§9.3's no-lookahead, end to end.** For several t, deleting every input dated after t (`market_series` rows, candles, corporate actions with `ex_date > t`, and `mood_weights` with `effective_from > t`) and running `compute_mood(through=t)` yields **the same `market_mood_daily` row for t** as the full run. Compare score, regime, `weights_version` and the full component breakdown. Choose t mid-fold, **t equal to a fold's effective date**, and t one session before one.
- **Nightly equals history:** running `market_mood_sync` day by day across a fold boundary produces the same `mood_weights` and `market_mood_daily` rows as one `compute_mood` over the span.
- **R-C, layer three:** on a fixture with a calm regime followed by a known-fear day (VIX spike, FII selling, breadth collapse), after weights are fitted on a history in which VIX spikes preceded volatility, that day scores **< 35** and `risk_off`.
- The score at t uses the weights with the greatest `effective_from ≤ t`. A day before the first fold is NULL with `no_weights`.
- A calendar holiday is `skipped`. A trading day with no Nifty close fails, and a second run after the close arrives succeeds. Use the runner, as `test_a_late_bhavcopy_fails_the_run_and_the_next_tick_recovers_the_evening` does.
- A trading day with no candles scores without the four breadth components, which are marked `missing`.
- `test_every_job_has_a_registered_task_and_schedule` stays green, and the 23:15 and 23:45 entries are asserted **as IST instants**, as that file already asks of every schedule.

**Traps:**
- **The truncation test cannot see the embargo's `<` versus `≤`.** A label ending exactly on e reads the close of e, which a run truncated at e still has. So both runs include it and they agree. A real leak (a window ending after e) is visible, because the truncated run lacks those closes. Task 5's boundary test owns `<` versus `≤`. Say so in the test's docstring, so nobody believes this test covers it (catalogue F: a claim is not an enforcement).
- **The fixture's data after t must be able to move the result**, for example a regime flip right after t. If the future continues the past's pattern, a leak can produce identical weights, and identical 2 dp scores, by coincidence (catalogue A). Compare the 6 dp weights and percentiles, not just the score.
- **Fold schedules are anchored to sessions in the data.** Truncation at the end must not move fold starts. It does not as long as the first session is unchanged, so keep the fixture's start fixed.
- Breadth on a long fixture is slow in Decimal. Seed the four `breadth:*` series directly for the long-horizon tests, and give breadth's own end-to-end path one short test.

- [ ] **Steps 1–4:** Failing tests, watch them fail, implement, watch them pass with `uv run pytest tests/sentiment tests/worker -q`.
- [ ] **Step 5 (measurement on real data, read-only):** Run `cd backend && uv run python -m paperbull.sentiment.mood.history` (a dry run) against `paperbull`. Before the owner's backfills it sees VIX, flows, the Nifty trend and in-memory breadth, but not PCR before 2024 and not the global cues. Record its full output in the ledger: per-fold weights, OOS ICs, the first scored date and regime counts. **This is the milestone's first look at the fitted score, and Pre-flight 6 predicts a VIX-dominated one. Report what it actually shows, with no reinterpretation.** If it takes longer than about 10 minutes, record the time and where it goes.
- [ ] **Step 6: Commit**, then sabotage:

| sabotage | must fail |
|---|---|
| weights chosen as "latest stored" regardless of t | the truncation test (a day before the last fold) |
| percentile over the full loaded series | the truncation test |
| fold fitted with every label before e (no embargo) | the truncation test at a mid-fold t *if* the fixture's post-t data moves weights. Otherwise report a no-fire and why |
| the job never fits a new fold | the nightly-equals-history test |
| the calendar gate removed | the holiday test |
| a missing Nifty close returns success | the retry test |
| the dry run's `READ ONLY` removed | a test that a dry run against a write-attempting fake raises |

- [ ] **Step 7:** Commit. Message: why one orchestration serves both paths.

---

## Task 8: The API

**Model: standard (sonnet).**

**Files:**
- Create: `backend/src/paperbull/sentiment/routes.py`
- Modify: `backend/src/paperbull/market_data/live_routes.py` (remove `get_mood`, `MoodPointOut`, `MarketMoodOut` and `MOOD_LABELS`, which **move** rather than being duplicated), `backend/src/paperbull/api/app.py` (`api.include_router(sentiment_router)` beside the others at lines 50–56), `frontend/src/api/openapi.json` and `frontend/src/api/schema.ts` (**generated** by `make api-types`, never hand-edited)
- Test: move the two mood tests from `backend/tests/api/test_live_api.py` (`test_market_mood_returns_latest_points_with_change`, `test_a_negative_market_flow_is_served_with_its_sign`) into `backend/tests/api/test_mood_api.py` unchanged in substance, and add the new ones there

**Interfaces:**
- Consumes: `DbSession`, `ClockDep` and `Authed` in `api/deps.py`. `load_series`. Task 6's `mood_on_or_before` and `MoodResult` fields, and Task 4's `COMPONENTS` labels. `ApiHarness` and `signup` in `tests/api/conftest.py`.
- Produces: `GET /api/v1/market/mood?date=YYYY-MM-DD` (optional). The response is `MarketMoodOut { as_of, points: [MoodPointOut], score: MoodScoreOut | None }`, with **`score` required-nullable**, so every consumer must handle `null` explicitly. `MoodScoreOut { trade_date, score: Decimal | None, regime: str | None, regime_label: str | None, null_reason: str | None, weights_version: date | None, top: [MoodComponentOut], components: [MoodComponentOut] }`. `MoodComponentOut { key, label, value, percentile, adjusted, weight, contribution, status }`. Decimals go on the wire as strings, as the existing route already sends them.

**Properties:**
- With no `date`, the latest row and points as of today, as before.
- With `date`, the row on or before it, and points as of it. Two stored rows must be distinguishable by date.
- A NULL score is served with its reason and an empty `top`.
- `top` has at most 3 entries, orders by |contribution|, and excludes unweighted components.
- `regime_label` is the display text (`Risk-off`, `Neutral`, `Risk-on`), sent from the server so there is one spelling.
- The two moved tests still pass unchanged, which proves the tile did not regress.
- It is authenticated, like the old route.

**Traps:**
- A future `date` returns the latest row on or before it. It must not 500.
- `make api-types` then `make api-types-check` must leave **no diff**. The router tag changes from `live` to the new one, which changes the generated file. That is expected, and it is committed.

- [ ] **Steps 1–4:** Failing tests, watch them fail, implement, watch them pass with `uv run pytest tests/api -q`. Then run `make api-types` and commit the regenerated files.
- [ ] **Step 5: Commit**, then sabotage:

| sabotage | must fail |
|---|---|
| `date` ignored | the two-rows-by-date test |
| `top` sorted by contribution | the large-negative-first test |
| unweighted components allowed into `top` | the exclusion test |
| `score` made optional with a default | `make api-types-check`, once the frontend test mocks without `score` are removed (Task 9). **Not a test failure in this task.** Record it as such |

- [ ] **Step 6:** Commit.

---

## Task 9: The Dashboard mood card

**Model: standard (sonnet).**

**Files:**
- Modify: `frontend/src/components/MarketMood.tsx`, `frontend/src/components/MarketMood.test.tsx`, `frontend/src/api/types.ts` (aliases for `MoodScoreOut` and `MoodComponentOut`), `frontend/src/layout/AppShell.test.tsx` (the `noMood` mock gains `score: null`)
- Create: `frontend/e2e/market-mood.spec.ts`

**Interfaces:**
- Consumes: `marketDataApi.mood()` in `src/api/marketData.ts`. Point it at `/market/mood` unchanged, and add an optional date argument only if something uses it. `formatPct` in `src/lib/money.ts`. `renderWithProviders` and `mockFetch` in `src/test/`. The seeding pattern in `e2e/equity-curve.spec.ts`: `execFileSync("psql", [E2E_PSQL_URL, …])`, with `E2E_PSQL_URL` from `playwright.config.ts`.
- Produces: a card that keeps the existing tiles **below** a new score block. The block shows the score (as sent), the `regime_label` as a badge, the as-of date, and up to three top contributors, each with its label and signed contribution ("−8.20" in rose, "+4.10" in emerald, using U+2212 for the minus as the rest of the app does). A NULL score shows its reason in words. Map the four `null_reason` codes to sentences in one table here; that is display text, not arithmetic. A `score: null` response (nothing computed yet) says so without claiming the jobs have not run.

**Properties (Vitest):**
- Score, badge and three contributors render, in the server's order.
- Each regime has its own badge text and colour, with one test per regime.
- Each NULL reason renders its sentence.
- `score: null` combined with tiles present renders the tiles and a "not computed yet" line.
- The existing four tests still pass, including "does not claim the daily jobs have not run while in flight / on error".
- **No arithmetic on the score or contributions.** The rendered text is the server's string, apart from the sign glyph.

**Properties (Playwright):** seed one `mood_weights` row and one `market_mood_daily` row (score, `risk_off`, components JSONB) into `paperbull_e2e` with `psql`, log in, and see the score and "Risk-off" on the Dashboard. Use fixed literals and no arithmetic, as `equity-curve.spec.ts` argues.

**Traps:**
- `DashboardPage.tsx` renders `<MarketMood />` in four branches. The card must work in all of them. One full-app render test is enough to pin it.
- The minus sign: a hyphen passes a `toHaveTextContent("-8.20")` that the app's U+2212 would fail. Assert U+2212.

- [ ] **Steps 1–4:** Failing tests, watch them fail, implement, watch them pass with `make frontend-check` and then `cd frontend && npx playwright test e2e/market-mood.spec.ts`.
- [ ] **Step 5: Commit**, then sabotage:

| sabotage | must fail |
|---|---|
| badge text for `risk_off` swapped with `risk_on` | the per-regime test |
| a NULL reason not rendered | the per-reason test |
| contributors re-sorted on the client | the server-order test |
| hyphen instead of U+2212 | the negative-contribution test |
| seed key mismatch in the e2e spec (`risk_off` → `riskoff`) | the e2e badge assertion |

- [ ] **Step 6:** Commit.

---

## Task 10: Docs, the ruling log, the deferred note, and the gate

**Model: standard (sonnet).**

**Files:**
- **Create first:** `docs/superpowers/notes/<date>-m3b-rulings.md`
- Create: `docs/superpowers/notes/<date>-m3b-deferred.md`
- Modify: `README.md` (a "Market Mood Score (M3b)" section), `.claude/skills/paperbull/references/phases.md` (M3b's state), `.claude/skills/paperbull/references/architecture.md` (the `sentiment/` package, `breadth.py`, `pcr_history.py`, `global_history.py`), and `.claude/skills/paperbull/references/test-discipline.md` (any new catalogue entry the tasks found)

- [ ] **Step 1: Write the ruling log FIRST, from the ledger** `.superpowers/sdd/2026-11-29-m3b-market-mood/progress.md`. The ledger is git-ignored and does not survive the branch. Include R-A to R-O from this plan, with any amendment a task made, plus every ruling the tasks added. **Enumerate the ledger's rulings yourself and report the count.** Do not trust a count quoted anywhere, this plan included; M3a's plan quoted a range that would have dropped five. These must be unmistakable in the log, because each changes a figure someone reads:
  - **R-A's target change**, with Pre-flight 6's table and its cost: the score is a risk regime, and high-VIX periods carried higher returns.
  - **What the first real fit produced**, from Task 7's dry run: is the score VIX-only, and if so, say so plainly.
  - **The first score is 2022-01-03**, not late 2019.
  - **Task 2's measured bar-close table**, and what explained the weekend rows.
  - **The breadth universe** (INE, BE/BZ in) and the PIT-normalised close.
- [ ] **Step 2: The deferred note.** Each item names a blocker and an owner:
  - The event calendar → **M3d** (R-D).
  - The pre-open 08:45 mood → **M3d** (R-K).
  - Macro news sentiment → **M5** (R-E). Adding it triggers a full refit under a new `METHOD`.
  - Sector mood → **M4** (R-F). The index files are cached, and no instrument→sector mapping exists.
  - §6.2 usage 4's Long-term "extreme fear" hypothesis → **M4** (`factor_longterm`).
  - **A `PointInTimeData.mood()` accessor** for `mom_regime` → **the plan that builds `mom_regime`**. It needs its own behavioural point-in-time test: architecture.md's AST fence cannot see an accessor that delegates.
  - The two failed candle days (2020-07-13, 2022-08-08) remain unrepaired. Their breadth is `missing`, never zero → owner.
  - The 64 unlinked splits and bonuses that bias breadth slightly → owner, or whoever next touches `link_instruments`.
- [ ] **Step 3: README.** What the score is, the regime thresholds, what it is fitted against and why, the three commands (`pcr-history`, `global-history`, `mood-history`) with their dry-run defaults, and the first scored date. **Check the surrounding Market data and M3c sections for anything this milestone made stale**, such as "PCR from 2024" and "global cues ~2 months".
- [ ] **Step 4: The gate**, as individual legs. **Never `make check` or `make e2e`.**

```bash
cd backend && uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run pytest
make coverage-domain          # now four packages: market_data, trading, research, sentiment; each ≥ 90, no floor lowered
make api-types-check
make frontend-check
cd frontend && npx playwright test
```

  Report per-package coverage figures, and every leg's tail.
- [ ] **Step 5:** Commit. Message: what the milestone leaves for the owner to run.

---

## The real-data steps (not part of any task's tests)

O1 is owner-gated, because it is a migration, and must be applied before Task 7's schedule entry is committed. O2 and O3 run after Task 2, and O4 and O5 after O1. The controller runs them (R-I).

| # | step | command | expect |
|---|---|---|---|
| O1 | apply the migration | `cd backend && uv run alembic upgrade head` | `alembic_version` = `0021`. **Before restarting the worker:** `market-mood-2315` fails red against an unmigrated table |
| O2 | PCR history | `make pcr-history WRITE=1` | about 1,850 paced requests (tens of minutes). `pcr:nifty` from 2016-11-25. Inserted plus already stored should match the Nifty sessions to 2023-12-29 |
| O3 | global history | `make global-history WRITE=1` | five requests. `global:*` from 2016-11. It prints changed rows and the largest difference |
| O4 | mood history, dry run | `make mood-history` | per-fold weights and OOS ICs, now with every component. **Compare with Task 7's dry run.** This is the first fit that sees PCR before 2024 and the global cues |
| O5 | mood history | `make mood-history WRITE=1` | breadth series, `mood_weights` from 2022, `market_mood_daily` rows |
| O6 | restart worker and beat | — | `market_mood_sync` at 23:15 IST |

Record O4's output in a note, as Task 7 did, with the query that reproduces it:

```sql
SELECT effective_from, components FROM mood_weights ORDER BY 1;
SELECT extract(year FROM trade_date) y, regime, count(*) FROM market_mood_daily GROUP BY 1, 2 ORDER BY 1, 2;
```

Spot checks worth making, as measurements rather than tests: the 2022 sell-off (February–June) and the 2024-06-04 election-result day should read as low. If they do not, that is a finding about the fit, not a reason to hand-adjust a weight.

---

## Self-review against the spec

- **§6.2 components:** VIX level and 5-day change, FII and DII 1-day and 5-day sums, breadth (A/D, % above 50/200-DMA, NH−NL), PCR, Nifty 50 vs 200-DMA, and the five global cues → Tasks 1–4. **17 components.** Macro news sentiment (M5, R-E) and the event calendar (M3d, R-D) are deliberately out, each with an owner.
- **§6.2 "rolling 3-year percentile"** → Task 4, 756 observations, point-in-time, mid-rank (R-B).
- **§6.2 "weights fitted in the walk-forward backtest (not hand-picked)"** → Task 5. Expanding window and embargo per §5.4. No fallback weights. A per-fold OOS IC is the backtest record. **The fit target is a ruling (R-A) because §6.2 does not name one**, and the plan departs from the controller's proposal for reasons the spec's own usage 4 and a measurement supply.
- **§6.2 regime labels** → Task 6. Thresholds are exact at their boundaries, and labelling follows quantization (R-M).
- **§6.2 / §7 "stored in `market_mood_daily` with component breakdown" and `weights_version`** → Task 6. `trade_date` replaces `date` (ruling), and `null_reason` and `computed_at` are additions.
- **§6.2 sector mood** → deferred to M4, with the measured reason (R-F).
- **§6.2 usage 1, the Dashboard card with score, regime and top contributing components** → Tasks 8–9 (R-L defines "contributing").
- **§6.2 usage 2, features for Swing/Positional** → M4. `market_mood_daily` and its JSONB breakdown are the input.
- **§6.2 usage 3, regime rules** → M3d, reading `mood_on_or_before` (Task 6).
- **§6.2 usage 4, "directional effects are learned"** → signs are learned (Task 5). The Long-term hypothesis is M4's.
- **§3.2 "after EOD data → market mood"** → Task 7 at 23:15 IST. The 08:45 pre-open mood is deferred (R-K).
- **§8.2 `GET market/mood?date=`** → Task 8.
- **§9.3 "Unit: mood percentile/combination"** → Tasks 4 and 6. **"No-lookahead: … mood computed on data truncated at t equal those computed on full data at t"** → Task 7's truncation test, with its stated blind spot owned by Task 5.
- **§2.2 module ownership** → breadth in `market_data`, the score in `sentiment`, and the route moved so that `market_data` never imports `sentiment` (R-J).
- **The pre-flight data gaps** → the legacy PCR parser (Task 1) and backfill (Task 2), the global history (Task 2), plus a defect the pre-flight found in the nightly global sync (Task 2, R-O).
- **Real-data writes** → steps O1–O5, run by the controller. Only O1, the migration, waits on the owner (R-I).
