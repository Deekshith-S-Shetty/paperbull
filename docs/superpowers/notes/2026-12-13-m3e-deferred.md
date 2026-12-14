# M3e deferred items

M3e built §4.6/§5.6/§5.7's model portfolios and §5.7/§8.1's Arena
leaderboard: the champion-rule reversal (Task 3), migration `0023` and the
`recommendations/arena/` package (Task 4), curve statistics and the
semiannual backtest cycle (Task 5), the six model portfolios and their
nightly runner (Task 6), live results and monthly champion evaluation
(Task 7), the Arena API (Task 8), and the Track record leaderboard tab
(Task 9).

The decisions this milestone took, and why the code departs from its own
plan, are in `docs/superpowers/notes/2026-12-09-m3e-rulings.md`, written
during execution and closed by Task 10. This file is for *unfinished*
work and accepted residue, each with a blocker and an owner — an item
with no owner is how it survives forever.

---

## Launch (O5) — the item the owner most needs to see

**The model portfolios are built, gated, and not launched.** Zero
`kind='model'` portfolios exist in `paperbull` (confirmed read-only,
2026-12-13). Launch needs four things, in this order:

**Blocker:** all four below, in order. **Owner:** the owner decides 2 and
approves 3/4; the controller runs 1 and executes 3/4 once decided.

1. **Rebuild the dev-stack image with `vectorbt`.** **Done 2026-12-15:**
   the owner approved it, `make dev-stack-build` ran, and only the worker and
   beat were recreated, on both compose files with the `full` profile and
   `--no-deps`. Both import `vectorbt` 1.2.0 and keep the `./backend` mount, with
   `arena_models_live` still False. The API and streamer were not recreated,
   because they need no `vectorbt`. The text below is the original finding. The worker and API
   containers do not have it — confirmed directly, 2026-12-13:
   `importlib.util.find_spec('vectorbt')` returns `None` in both
   `paperbull-worker-1` and (by the same reasoning Task 8's review
   checked) the API container. Task 8 made the API and the worker's
   Beat-registration path tolerate this (`curve_stats.py`/`live_stats.py`
   are vectorbt-free), but `run_models` (the nightly runner) and
   `run_cycle` (the semiannual backtest) both import `research.backtest`,
   which does `import vectorbt` unconditionally at module scope. Turning
   `arena_models_live` on without this rebuild will not crash the worker
   at startup (the import is deferred inside the job body), but the first
   `arena_models` tick will fail retryably, every night, the moment it
   tries to do anything beyond the already-vectorbt-free paths. (Since
   Task 11 the 08:45 corporate-actions job no longer fails with it: its
   detail carries ` arena=failed`, T11-R3.) **The command is `make
   dev-stack-build`**; it builds the image only, and step 3 recreates the
   containers on it.
2. **A launch date: December 2026, or the first January 2027 session.**
   Task 6's review measured the cost of the earlier date: a December
   launch forces a second, near-full rebalance at the first session of
   January 2027 for 5 of 6 entrants (`nifty200_mom30` and
   `midcap150_mom50`'s half-year bucket, `lowvol50`'s quarter,
   `dual_momentum`'s month, and `mom_regime`'s half-year selection
   switch) — one extra round trip of costs in the books' first live
   month. Waiting for the January session avoids it but delays every
   entrant's 12-month live clock (R-J) by that many weeks. **This is the
   owner's trade-off, not an engineering one.**
3. **`PAPERBULL_ARENA_MODELS_LIVE=true` in the root `.env`, then the
   worker and beat containers recreated** (the setting is `lru_cache`d,
   same as `PAPERBULL_SUCCESSIONS_LIVE`/`PAPERBULL_EXTENDED_ACTIONS_LIVE`
   before it — a running container will not pick up an edited `.env`
   without being recreated). **Recreate on both compose files with the
   `full` profile**, as `make dev-stack` does: `docker compose -f
   docker-compose.yml -f docker-compose.dev.yml --profile full up -d
   --force-recreate worker beat`. From `docker-compose.yml` alone they come
   back production-shaped, with no `./backend` mount and no autoreload
   (the whole-branch review's F3). This also turns on the semiannual backtest
   cycle's Beat entry and the monthly champion evaluation's (T6-R19): all
   three gated entries share the one flag.
4. **`make arena-launch WRITE=1`**, run once, after 3. It creates the six
   ₹10,00,000 model portfolios (`nifty50_bh` gets none) and refuses a
   duplicate. Re-run the dry run (`make arena-launch`, no `WRITE`) on
   launch day first — Task 6's review flagged that the preview goes stale
   between measurement and launch as the universe and prices move.

**One check worth making just before step 4, not a blocker by itself:**
confirm the EOD ingest has caught up to the latest session. At the time
Task 6's N1–N3 follow-ups measured it (2026-12-12), 2026-12-10 and
2026-12-11 were calendar sessions with no candles yet. By launch day this
should have cleared on its own (the nightly ingest catches up), but a
stale `candles_daily` on launch day would mean the first rebalance signals
against a day with no bar — the exact "waiting for candles" retryable
wait Task 6 built, so it is not destructive, just worth not being
surprised by.

**TODO (owner, 2026-12-15): the 2027 holiday list, kept open as a launch
precondition.** `market_calendar` had 0 rows for 2027 on 2026-12-14. The
weekly `calendar-sync` (Mondays 07:00 IST) loads it on its own once NSE
publishes the 2027 holiday master. Check it before launch:
`SELECT count(*) FROM market_calendar WHERE day >= '2027-01-01' AND NOT is_trading;`
must be non-zero. Until then, launch does not go ahead.

**Also worth loading before launch, named in Task 6's measurement:** the
2027 trading calendar. 2025's calendar is not loaded either, which is
harmless for a 2026/2027 launch, but **2027's calendar must be loaded
before 2027's first holiday**, or every model portfolio will wait at it
as an unrecognised non-session.

---

## Carried from the plan's own Task 10 instructions

### `calendar_returns` is stored as raw JSON floats, not 2-dp decimal strings

**What.** `strategy_backtests.calendar_returns` (JSONB) stores each year's
return as a raw Python `float` (for example `0.016027790000000097`),
while `equity_curve` in the same row stores 2-dp decimal strings. T5-R4
found this does not violate the project's Decimal-as-string JSONB rule,
because `calendar_returns` is derived entirely from `float`/`int`/`bool`
arithmetic in `curve_stats.py` and never carries a `Decimal` that could be
mis-serialised — so there is no money-as-float defect here. But the two
JSONB columns in one row now follow two different string-vs-float
conventions, which is the kind of inconsistency a later reader trips on
without a rule explaining it.

**Blocker:** none — this is a decision, not a fix waiting on something
else. Quantizing `calendar_returns` to a fixed string precision (matching
`equity_curve`'s 2-dp convention, or the ratio columns' 10-dp one) would
need a backfill of the 13 stored rows plus a one-line change in
`curve_stats.py`'s `_calendar_returns`.

**Owner:** whoever next touches `strategy_backtests` writes or reads
(M3d, if it ever surfaces calendar returns; otherwise the next Arena
task). Task 8's `routes.py` already reads the stored key correctly
(`"return"`, not `CalendarReturn.return_pct`'s field name, T8-R7) and
serializes it as a plain JSON number on the wire today — so a frontend
consumer exists for the current float shape, and changing it is also a
response-shape change, not purely internal.

### The replay command ruled infeasible (T6-R14)

**What.** A `needs_replay` stop (a catch-up across an action already
applied, where booking the old session would mix pre- and post-action
share bases) has exactly one recovery path today: archive the stopped
model portfolio and relaunch its entrant. There is no replay tool, and
Task 6's review concluded a real one is not a small addition: it would
need `run_models` to book the missed session in pre-action units and then
re-apply the action to only that session's resulting quantities, bypassing
`corporate_actions.py`'s own once-only application gate, with `holdings`
holding no history to replay from. That is the general-purpose corporate-
action replay engine `corporate_actions.py` already declines to be, for
every portfolio, not just model ones.

**Cost of the current path (archive and relaunch):** the entrant's live
record restarts — its 12-month live clock (R-J) and the live half of the
champion rule's weighting (R-F) both reset to the relaunch date. The
archived portfolio's fills, snapshots and `model_signals` stay as history,
read-only.

**Blocker:** a real replay needs `holdings`-level history (what was held,
in what units, immediately before each application) that the schema does
not carry today, plus a redesign of the applier's once-only gate to admit
a scoped re-apply. Neither is scoped to M3e.

**Owner:** whoever next needs a cheaper recovery than archive-and-relaunch
— plausibly M4, if a live exit-plan feature makes losing a model
portfolio's history more costly than it is today, or the owner directly
if `needs_replay` stops turn out to be frequent in practice (Task 6's
review named two realistic triggers for one: a missed bhavcopy combined
with a split on a held name, and a weekly `mom_regime` rebalance in a herd
where the mood job has not yet scored the session).

### User-portfolio snapshots missing for 2026-12-10 and 2026-12-11

**What.** During the 2026-12-10–12 vectorbt-import worker outage (fixed
`c0b40a0`), the evening snapshot job could not run for those two nights.
`progress.md` records this as "the user-portfolio snapshots for 12-10/
12-11 are missing (cash only)" — the affected portfolios' `cash_ledger` is
intact (nothing financial was lost), but their daily equity-curve
snapshot for those two dates is absent or cash-only, which is a gap in
any chart or figure that reads `portfolio_snapshots` across that range.

**Blocker:** no backfill tool exists for `portfolio_snapshots` — the
snapshot job is designed to run once, nightly, from live state, not to be
replayed for a past date from historical prices. Building one is a
real, if small, feature.

**Owner:** the controller, to decide whether to accept the two-day gap as
permanent (the simplest and lowest-risk choice — no user-visible feature
reads a multi-day equity curve densely enough yet for a two-day hole to
be obviously wrong) or to build a narrow one-off backfill script scoped
to exactly these two dates.

### Delivery figures mis-dated on 2019-09-30 and 2021-11-04

**What.** Task 2's review audited every cached NSE file's in-file date
against its filename and found two delivery (`sec_bhavdata_full`)
mismatches: the 2019-09-30 file carries `DATE1 = 27-Jun-2019`'s rows, and
the 2021-11-04 (muhurat) file carries 2021-11-03's rows (byte-identical to
that day's real file). `parse_delivery` never checks `DATE1` against the
filename, so both are stored under the wrong day in `paperbull`: 1,461
rows on 2019-09-30 and 1,693 on 2021-11-04 carry another day's
`delivery_qty`/`delivery_pct` (one example measured: INFY on 2021-11-04
shows `delivery_qty` exceeding `volume`, which is impossible for real
data on that day).

**Reach measured as none today:** `grep` over `research/` and
`sentiment/` found no entrant or mood component reading `delivery_pct`,
so this has not contaminated any published figure. It would reach any
future feature that reads delivery data through `PointInTimeData.candles`
or the market-data API for either date.

**Blocker:** `parse_delivery` needs to return the file's own `DATE1`, and
the ingest caller needs to refuse a file whose date disagrees with the
day it was fetched for — the same rule `ingest_day` already applies to
the bhavcopy. Then the two bad dates need their delivery columns nulled
or refetched.

**Owner:** `market_data`, whoever next touches the delivery ingest path
(no milestone currently plans to read delivery data; this is dormant risk
rather than active breakage).

### The 2020-07-13 two-digit-year candle gap

**What.** `cm13JUL2020bhav.csv.zip` writes `TIMESTAMP = 13-Jul-20`.
`parse_nse_date` splits this into `date(20, 7, 13)` — year **0020** — with
no error, and `ingest_day` then quarantines every row as "trade date does
not match file date." This is the cause behind a `FormatDrift` that M3b's
and M3a's notes recorded without explaining; Task 2's review found it.
The data itself is real and recoverable; nothing about the file is
corrupt, only the parse.

**Reach.** This date is outside the M3e ranking window (2022-01-03
onward) but inside every `extended`/2018-onward backtest and inside M3b's
breadth series, which already has no row for this day (recorded in its
own deferred note as unrepaired).

**Blocker:** `parse_nse_date` needs to refuse a year below 1900 (so this
fails loudly instead of silently) or parse `%d-%b-%y` explicitly for this
format family; then 2020-07-13 needs re-ingesting.

**Owner:** `market_data`, same as the delivery item above. Also worth
flagging to whoever owns M3b's breadth gap, since the fix closes both.

### The 2022-08-08 missing candle day

**What.** A real NSE trading session with zero rows in `candles_daily`.
`phases.md` records the cause as a `UnicodeDecodeError` on that day's
file. Every M3e entrant's `oos`-window curve has 1,217 points rather than
1,218 as a result (the Nifty 50 index series itself has 1,218 — it comes
from a different file). The effect on every published figure is
negligible (one missing session in a multi-year series), and this is not
new to M3e — it predates M3a.

**Blocker:** the root cause (`UnicodeDecodeError`) has not been
diagnosed past the error class; it needs the actual cached file (or a
refetch) inspected for its encoding.

**Owner:** `market_data`. Low priority given the measured effect, but
worth closing alongside the 2020-07-13 item above since both are "a real
session, a parser that silently drops it."

### The other NSE parsers not audited for in-file dates

**What.** Task 2's review's file-date audit covered CM UDiFF, FO UDiFF,
CM legacy, FO legacy, index, and delivery files (finding the two delivery
mismatches above, and confirming bhavcopy itself is safe by construction
— `ingest_day` quarantines any mismatch, and `parse_nse_date` cannot
misread a month-name date month-first). It did **not** cover every
caller of `parse_nse_date` across the codebase: the review named three
specific unaudited call sites — `corporate_actions/service.py`'s
corporate-action effective dates, `calendar/sync.py`'s trading calendar,
and the equity list's listing dates — any of which could carry the same
silent two-digit-year defect the candle parser does, undetected because
none of those paths has bhavcopy's "quarantine on mismatch" safety net.

**Blocker:** an audit of each, the same method Task 2's review used
(compare the in-file date against the filename or the expected date,
across the full cache).

**Owner:** `market_data`, as a single follow-up audit rather than three
separate ones — the fix, if any date is found wrong, is likely the same
`parse_nse_date` change the 2020-07-13 item above already needs.

### The frontend in-place sabotage breach, and its rule

**What.** Task 9's own sabotage round, and this review's two independent
re-runs, edited `frontend/`'s real working tree in place while writing
and verifying mutations — missing that a live Vite dev server (the
owner's port-5173 process) has that exact directory as its `cwd` and
watches it for HMR. Every edit pushed a transient HMR update (and, for a
compile-breaking mutation, an error overlay) to that live process for the
few seconds between mutation and restore. Nothing was lost or left
broken — `git status`/`git diff --stat` were clean before, during and
after every round, and the breach was self-caught and corrected within
the same task (Task 9's fix round moved all further frontend sabotage
into an `rsync`'d scratch copy with `node_modules` symlinked back) — but
it was a real breach of "never touch port 5173," caught only because
someone happened to check `ps`/`lsof` while preparing a later round, not
because any check enforced it.

**This is now a written rule**, carried in three places by this closing
task: `dispatch-common.md`'s "Frontend sabotage" section (added before
this task started, confirmed present), this skill's `constraints.md`
(added by this task), and the rulings log's Task 9 section (recording the
breach and the fix in place).

**Blocker:** the rule exists only as something a dispatch has to read and
follow — there is no automated check (a pre-commit hook, a CI guard, or
even a repo-local lint) that would catch a future session repeating the
same mistake, the way the backend's "sabotage in a scratchpad copy"
convention has no automated check either. This is a process gap, not a
code gap.

**Owner:** whoever next writes a dispatch instructing frontend sabotage
(M3d's own frontend work is the next candidate) — repeat the explicit
instruction, and consider whether a cheap guard (checking `lsof -i :5173`
before any frontend file write-and-restore round, and refusing if it
returns a process) is worth building once two milestones have made the
same mistake independently.

### Swing has no entrant until M4

**What.** No shipped entrant declares `Horizon.SWING` — §5.7's only Swing
row is `ml_swing`, which needs M4's model infrastructure (M3c's Ruling
60). `choose_champion(horizon=SWING)` returns `None` in both views, and
Task 7's real champion evaluation confirms this on real data: both
`strategy_champions` Swing rows (`default` and `max_return`) have
`strategy_code = NULL`. The Track record leaderboard (Task 9) renders
this correctly as "no champion yet," not an empty table.

**Blocker:** M4's ML model infrastructure (`ml_swing`'s own build).

**Owner:** M4.

### `clenow_momentum`'s 1.25% Positional championship, below the benchmark (owner observation)

**TODO (owner, 2026-12-15): research the Positional pick later.** The owner
wants more detail before deciding: per-entrant figures over the window,
why `midcap150_mom50` and `nifty200_mom30` breach the 25% gate, and what
the alternatives would produce (launch as is, relax the drawdown limit,
or leave Positional empty). This is deliberately parked, not decided. It
does not block the image rebuild (launch step 1), but it should be settled
before launch step 4.

**What.** On the equity-only universes (post-Task-6b, the ranking
window's real figures), `clenow_momentum` wins the Positional default-view
champion slot at **1.25% CAGR**, while `nifty50_bh` — excluded from
competing by code (R-F), not by figure — reports **8.35%** over the same
window. This is not a defect: `clenow_momentum` wins because it is the
*only* Positional entrant within the 25% drawdown limit in the default
view (`midcap150_mom50` and `nifty200_mom30` both exceed it), and the
champion rule, as amended, ranks within the eligible set rather than
against the benchmark. The benchmark's exclusion by code is itself R-F's
explicit, deliberate rule — the whole point of a benchmark row is that it
is not a competitor.

**Blocker:** none — this is a correct application of the rule as the
owner amended it (R-F, the cash-sitter reversal; and the pre-existing
worse-of-two drawdown gate, kept). It is flagged here, as Task 6b's report
flagged it at the time, purely because a champion earning a quarter of
the index's return is the kind of figure an owner should see with their
own eyes before the leaderboard goes live, not discover from a support
ticket.

**Owner:** the owner — to decide whether this is an acceptable outcome of
the champion rule as currently amended, whether the 2022-01-03 ranking
window (which excludes 2018's mid-cap fall and the 2020 crash, and so
understates how often the 25% gate binds) should be revisited once more
data accumulates, or whether this is simply what the rule is for and the
honest answer the owner already chose when amending it (R-F's own cost
statement: "a strategy that sat out a whole window ranks on a CAGR of 0
... the owner's chosen, honest reading in a falling market" — the same
reasoning, one step short of a full cash-sit).

### ~~A late action scales a post-ex top-up~~ (whole-branch review F6): **closed 2026-12-13 by T12-R4/R5/R6**

**What it was.** `_opened_after_the_ex_date` was all-or-nothing, so a late
split or bonus scaled the whole of a position that had been topped up after
the ex-date (the C1 shape), and a late dividend was credited on the current
quantity. It was deferred by T11-R6.

**How it was closed** (branch `m3e-followups`, Task 12). The applier now dates
the position itself (`_since_the_ex_date` in `trading/corporate_actions.py`).
It reads the fills from midnight IST on the ex-date to now, and takes the
quantity held at the boundary to be `qty − net window fills`:
- *Splits and bonuses* scale that quantity and leave the window's net change
  unscaled.
  - A top-up keeps its cost: `avg_cost` is cost over the new quantity.
  - A trim's sales have their realised P&L restated at the adjusted cost,
    exactly.
- *Dividends* are credited on that quantity in every shape the engine does
  not refuse. Three dividend shapes are refused (fix round 12b corrected an
  earlier "in every shape"):
  - a later split already applied first (`rescaled`);
  - a trade on a listing the holding migrated from (`lineage_traded`);
  - a follower that traded the old listing (T12-R5).
- *Any later action* on a holding with a refused action on the same chain is
  refused too, until a person applies the first one (T12-R9).
- *Refused, never guessed:* every shape the record cannot reconstruct is
  rolled back, left unstamped, and reported as ` refused=N` on the 08:45 job.
  The status page flags it, and the README carries a runbook. The shapes:
  - bought and sold, which includes closed and reopened;
  - closed;
  - an impossible sale under a consolidation;
  - a plan rewritten after the open;
  - a later share base;
  - a migration or old-listing trade inside the window;
  - a follower that traded the old listing.
- *§4.7's replay* folds each factor at the earlier of its claim and its ex-date
  boundary, which is the blocker this item named, and is witnessed.

Rulings: T12-R4 (the design and its cost), T12-R5 (followers), T12-R6
(closing T11-R6). Witnesses: `tests/trading/test_late_actions.py`.

**What remains, and is not this item:**
- a refused pair, and every later action on its chain for that portfolio,
  waits for a person (the runbook);
- on the late path, a *whole* holding (no fills in the window) still has a
  plan written after the open scaled with it. This predates F6, and T12-R4
  names it.

### Other residue the reports name

**`mom_regime` trails `nifty200_mom30` by about 9 CAGR points with a
deeper drawdown (T2-R8, an owner observation, not a defect).** Both
`mom_regime` cadences (weekly, monthly) underperform the replica they
scale, with the losses concentrated in 2022, 2024 and 2025 — the filter
sells after a fall and buys back higher (T2-R8's own finding). About 1.6
of the ~8.9-point CAGR gap is cost drag (weekly's 2.08% against
`nifty200_mom30`'s 0.49%); the rest is the regime filter itself. **Owner:**
the owner, same as the item above — no blocker, an owner observation
about whether the Risk-off-to-cash rule (R-C) is behaving as intended.

**A full `make mood-history WRITE=1` rewrites live-recorded history once
models are launched (Task 2's review, Note N1).** A full refit (no
`START`) rewrites past mood rows and fold weights. Before launch this is
harmless — it only affects backtests, which are re-measurements by
design. **After launch**, a model portfolio's *already-booked* fills were
signalled against the regime stored at the time; rewriting that regime
after the fact does not change what was booked, but it would make a later
backtest of the same historical window disagree with what the live
portfolio actually did on those nights. **Blocker:** no mechanism
currently distinguishes "the regime as scored live, on the night" from
"the regime as most recently refit" for a date that has both. **Owner:**
the controller — treat any post-launch `make mood-history WRITE=1` with
no `START` as a revision of history, and record when it happened and
what changed, the same discipline this project already applies to a
ranking-window change.

**The 08:45 prefix's residual mood-and-split interaction (Task 6's
re-review, a named residual, not separately numbered).** In a wake-up
herd, if the 08:45 job's runner prefix hits `mom_regime`'s weekly
rebalance day before the mood job (same herd) has scored it,
`mom_regime` stops retryably for the night — and if a split or bonus on a
name `mom_regime` holds also goes ex that same day, the sweep applies it
before the retried runner can book the session, which is exactly
`T6-R14`'s `needs_replay` shape. Reviewed and accepted as rare (a weekly
rebalance day, in a herd, with a split on a held name, all on one night)
rather than fixed, because T6-R14 already names the cost and the only
path (archive and relaunch). **Blocker:** T6-R14 (no cheaper replay path
exists to build toward). **Owner:** whoever next touches the 08:45
sequencing, or reconsiders T6-R14's infeasibility finding.

**`costs.py`'s DP statefulness (carried from M3c, restated here because
R-H's model-portfolio fills now also go through it).** The live engine's
depository charge is stateful (only the first sell of an instrument in a
day pays it); `costs.py` approximates this with `dp_applies = (side ==
SELL)`, exact only while no instrument sells twice in one day for the
same portfolio. M3c documented this as a known, priced divergence rather
than a faithful reading of the engine; M3e's model portfolios inherit the
same approximation through the shared cost model. **Blocker:** making the
rule stateful needs `costs.py` to track per-portfolio, per-day,
per-instrument sell state across a simulation or a runner run — a real,
if contained, change. **Owner:** whoever next touches `research/costs.py`
or finds a live-vs-backtest cost disagreement large enough to justify the
work.

**`BENCHMARK_CODES` staying in `champion.py` (carried from the plan's own
Task 10 instructions, no change proposed).** `nifty50_bh`'s exclusion from
every slot is a code-level constant in `research/champion.py`, not a
database column or a `strategies.horizon = 'benchmark'` read (R-L chose
`'benchmark'` as a stored value for display, but the champion rule's
exclusion reads the constant, independently). This is a structural note,
not a defect: it means adding a second benchmark entrant needs a code
change to `BENCHMARK_CODES`, not a data change. **Blocker:** none.
**Owner:** whoever next adds a second benchmark-horizon entrant (none is
currently planned).

**M3d must render "The champion holds cash" (R-F) — not built by this
plan.** `Champion.traded`/the Arena API's `holds_cash` field are the
signal (Tasks 3, 7, 8); M3d is the consumer that must show it on the
Recommendations page rather than an empty page when a champion is a
cash-sitter. **Blocker:** M3d has not started. **Owner:** M3d.

**Live exit plans for model portfolios — M4.** R-H's runner refuses a
`TargetPosition` carrying target/stop/exit_date (no shipped entrant sets
one today), so this has no current effect, but the plan names it as M4's
to build once an entrant needs a stop or target live. **Blocker:** M4.
**Owner:** M4.

**Dividends in the backtester (R-J) — still the owner's open choice.**
Keep the live-only tilt (a live CAGR runs slightly ahead of its backtest
by about the dividend yield, forever, by design) or schedule a backtester
change to credit them in simulation too. **Blocker:** an owner decision;
the backtester change itself, if chosen, is contained to `research/backtest.py`'s
simulation loop. **Owner:** the owner, then `research`.
