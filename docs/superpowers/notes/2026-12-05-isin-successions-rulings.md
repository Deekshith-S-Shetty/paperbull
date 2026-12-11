# ISIN successions — rulings

> **Closed, Task 6, 2026-12-08.** This milestone is complete on branch
> `isin-successions`, pending the owner's merge. Every ruling in the
> git-ignored ledger (`.superpowers/sdd/2026-12-05-isin-successions/progress.md`)
> and in every task report has been enumerated against this file: **91
> numbered rulings and findings** — the plan's own S-A to S-J (above, with
> every amendment), 71 task-prefixed rulings (T1-R1..R14, T2-R1..R7,
> T3-R1..R10, T3b-R1..R11, T4-R1..R20, T5-R1..R8, T6-R1), Task 1's fix-round
> RULING 1–7, and three controller rulings (R8, R9, R10) — plus the two
> incidents (the Postgres OOM, the printed Upstox token) and the F1–F3/N-1
> findings folded into the rulings they informed. None were found missing
> on this pass; T1-R1..R14 and fix-round RULING 6–7 were the one gap this
> task found and closed. The owner's two decisions (migration `0022`
> approved 2026-12-05; both live flags turned on 2026-12-08 06:53 IST) are
> recorded where they happened, below.
>
> *Corrected by the fix wave, 2026-12-09:* this header first said **80**.
> The whole-branch review recounted by grep: S 10 + T1 14 + T2 7 + T3 10 +
> T3b 11 + T4 20 + T5 8 + RULING 7 + R8–R10 3 = 90, plus T6-R1 = **91**.
> The fix wave after that review adds **W-R1 to W-R7** (last section).

## Why this milestone exists

A face-value split usually gives an NSE company a new ISIN, and `instruments`
is keyed by ISIN, so each split cuts a price series in two: 420 pairs, e.g.
HDFCBANK `INE040A01026` ending 2019-09-19 and `INE040A01034` starting the next
day. A held name then freezes at its pre-split close. In M3c's multi-year
backtests, frozen value was 59–75 % of final equity at raw last closes (the
pre-flight's measure; 58.6 % for `nifty200_mom30`, 75.3 % for
`clenow_momentum`), and **18.42 %** for `nifty200_mom30` at the backtest's
own adjusted mark, the value the book carried (F2, R10); no adjusted figure
was recorded for `clenow_momentum`. The live engine has the same defect. The owner chose to ship the repair as its own milestone
before M3e (2026-12-05).

## The plan's own rulings (S-A to S-J), and what each task amended

The full text is in the plan (`docs/superpowers/plans/2026-12-05-isin-successions.md`, "Rulings this plan makes"). This is the one-line form plus every amendment a task made, so a reader does not have to cross-reference two files to know whether a rule still holds as written.

- **S-A — a succession is accepted by rule, never by price; cross-prefix only from the reviewed file.** Unamended in substance. Widened in practice: fix-round R7 lists fund-house re-issues the first round missed, and Task 3b's `make corporate-actions-history` found no new successions, only orphaned actions.
- **S-B — a factor at the switch comes from a linked action or the reviewed file, never a guess.** Amended three times: RULING 3 lets a *reviewed* entry span up to 5 no-trade sessions and carry a factor above 1 (a consolidation); RULING 4 adds the `[0.75, 4/3]` sanity band against the price jump; **T3b-R10** found that once the ETF/SME feeds were ingested, 49 of the file's 50 reviewed factors became redundant (an ingested action now covers the same switch), and `store`'s reconciliation (RULING 1) clears them rather than double-scaling.
- **S-C — corporate actions are linked to the chain member a holder held on the ex-date.** Amended twice: **T2-R5** (fix round I-1) widens pass 2's candidate rule to the full union the plan's S-C text implies (unlinked, linked to a predecessor, or linked to a dead same-issuer non-chain instrument); **T3b-R2** adds an entirely new pass 3 for orphaned ETF/SME actions the exact-ISIN and chain passes cannot reach by any accepted succession. **T3b-R4** found a load-bearing side-effect: once a re-send can no longer clear a non-exact link (needed so TECHM's bonus survives the next morning's sync), nothing re-derives a pass-2 or pass-3 link when its inputs change — which is why demoting a succession needs a links re-check that this milestone never built (T3b-R4/T5-R6, deferred). *Corrected by the fix wave:* T3b-R4's own wording, "every non-exact link is now permanent", was false. A re-send with an exact match still replaced a link, so the 1,548 pass-2 re-points filed under a predecessor's own ISIN went back to the predecessor at every 07:30 re-send until 08:00 (the whole-branch review's I-1). **W-R1** keeps pass 2's link against an exact match to a predecessor, and **W-R2** runs the linker at the end of the 07:30 job.
- **S-D — research reads chains, fenced at `as_of`; the backtester names positions by the chain head as of `end`.** Amended: **T3-R5** admits one deliberate, accepted departure from the no-lookahead property (`listing()` is identity-only hindsight, never a price); **T3-R7**'s cost was corrected in the fix round (every fill *before* a switch pays base slippage only, not just a buy days after one); **T3-R8** admits a successor from its `effective_date` regardless of a stale `listing_date`.
- **S-E — the live engine migrates every portfolio on a succession: user and model, active and archived.** The most-amended ruling. Task 4's **T4-R1 through T4-R20** fill in what S-E's table left implicit: one factor source (T4-R1, amended again at T4-R20 to cover duplicate filings outside the switch window); pending orders cancelled, not migrated (T4-R2); the migration waits for the predecessor's sweep (T4-R3); realised P&L and exit-plan handling at a merge (T4-R4, T4-R5); an old-listing action linked *after* the migration now follows the migrated holders as a "follower" (T4-R14 to T4-R16, the review's I-1); a consolidation pays its fraction in cash (T4-R17); a stuck migration is now visible and narrower (T4-R18, T4-R19).
- **S-F — ordering, and "a factor applies once".** Amended by **T4-R1** (fix round M-4/T4-R20): the single-scaling guarantee holds not only inside the switch window but against any duplicate filing of the same action under both ISINs — measured as 0 such pairs on real data, but the guard is general, not window-scoped.
- **S-G — model portfolios are admitted to corporate actions and successions now.** Unamended; confirmed by fixtures only (no model portfolio exists yet), cost "none known" stands.
- **S-H — breadth is not re-stitched, and its stored history is not rewritten.** Unamended. Still owned by "whoever next refits the mood score" (deferred note).
- **S-I — demergers and missing continuous-switch actions are out of scope, priced, and owned.** Unamended in scope, but its residue grew with measurement: Task 3's exit run found JSLHISAR (merger, no successor); Task 5's found GSKCONS, HDFC and JBCHEPHARM (mergers, no successor) and, separately, **T5-R4** found that the R10(b) `prev_close`-continuity exemption cannot distinguish a demerger from a real price move — 4 of 7 exempt days are NSE-recorded demergers (BSOFT, ABREL, SUVEN, RAYMOND), all understating `midcap150_mom50`'s CAGR under S-I's own cost.
- **S-J — where the code lives; `trading` reads `instrument_successions` only through a `market_data` service function.** Amended by addition, never violated: research needed `active_successions` beyond the named `successor_of`/`chain_members` (T3-R1); trading needed `successions_into` (any status) and `last_session` beyond those same two (Task 4 interface drift). The one-way read edge itself was never crossed.

## Task 1 — successions, migration 0022, the reviewed file, the dry run

### First round — interface drift and rulings (T1-R1 to T1-R14)

Commit `18898d3`. The plan's signatures and scope drifted from the implementation in fourteen places, each recorded as a ruling rather than silently reconciled.

- **T1-R1, signature drift.** The plan writes `store(session, scan, reviewed, *, clock)` and `load_reviewed(path)` that "checks both ISINs exist, adjacency holds" — a check only the database can run. The tree splits this: `load_reviewed(path)` is sync and static (fields, factor range, the `UNREVIEWED` marker refused, no duplicates); `scan(session, reviewed=(), *, strict=True)` runs every data check (ISIN known, `nse_equity`, has bars, adjacency, `effective_date`, the symbol if given); `store(session, scan, *, clock)` takes no separate `reviewed` argument, because `scan` already consumed it. `SuccessionScan` also gains `manual`, `conflicts` and `rejected_reviewed`. *Cost if wrong:* Tasks 2 and 5 call the tree's signatures, not the plan's — and did.
- **T1-R2, the issuer clause.** "Same symbol or issuer through `instrument_symbol_changes`" is implemented as: the two instruments' symbol sets (current symbol plus every old/new name in history) intersect. Adds 3 auto pairs on real data (406, not 403): PHILIPCARB→PCBL (2018-04-20), LAL→MONTEIL (2024-03-28), HEG→HEGAM (2024-10-18). *Cost if wrong:* a pair whose symbols met only at different times could be accepted, but adjacency and prefix still have to hold on top, so it would still be the same issuer on adjacent sessions.
- **T1-R3, what reaches review.** A candidate is an ordered pair sharing a symbol or prefix that fails **exactly one** clause. A pair failing two or more clauses is neither stored nor listed — a reused symbol after a gap by another issuer is invisible to the dry run by design, not an oversight. A candidate whose end an accepted pair already claims is dropped (keeps a chain's A→C off the list). *Cost if wrong:* a true succession failing two clauses (a rename across a suspension gap) never surfaces for a human to add.
- **T1-R4, the coverage predicate — load-bearing for Task 2.** "Linkable by Task 2's rule" is `action_matches_chain`: an action's ISIN equals a member's ISIN, or its symbol is any of the pair's symbols, or it shares a 9-character prefix **with an `INE` member only** — an `INF` prefix alone never matches, because it names the fund house, not the issuer. **Task 2's pass 2 calls this same predicate**, so the scan and the linker can never disagree about what covers a switch; disagreement there is exactly how a reviewed factor could double-scale (S-F). Real data: 0 conflicts between a reviewed factor and a covering action. *Cost if wrong:* a double or a missing scaling at the switch.
- **T1-R5, a reviewed `factor: null` resolves a jump.** The plan says only "a reviewed factor promotes". A `factor: null` entry also promotes `needs_factor` to `active` with `price_factor NULL`, for a switch whose jump is the split itself going ex on the predecessor's last session (APOLSINHOT, PTL, ABSLNN50ET, BSLNIFTY). *Cost if wrong:* a null on a real switch-day split leaves it unscaled; the evidence for each is quoted in the file.
- **T1-R6, HDFCNEXT50/HDFCMID150's first factor (superseded).** The record reads "418.18 → 41.81" / "115.95 → 11.59", giving 0.0999808695 / 0.0999568780 at face value, probably a truncated 1:10. **Superseded by fix-round RULING 5**, which sets both to `"0.1"` outright.
- **T1-R7, the reviewed file's scope.** The plan's first content was 17 cross-prefix ETF pairs; the shipped file also holds 39 same-prefix `needs_factor` pairs (26 ETF, 13 equity) from records already in hand, so a second round of NSE requests was not needed. *Cost if wrong:* a bad record gives a bad factor; every record is quoted so it can be audited line by line.
- **T1-R8, `rule` stays `auto` when the factor comes from review.** `rule` records *how the pair was accepted*, not where the factor came from; the factor's provenance is appended to `evidence` ("; reviewed: …"). *Cost:* a reader filtering `rule = 'manual'` to find every reviewed factor misses these — filter on `evidence` instead.
- **T1-R9, a reviewed entry overrides an auto pair sharing an end.** The auto pair is dropped and listed under `conflicts`. Real data: 0 such conflicts.
- **T1-R10, applications ORM and index.** Task 1 ships 0022's `instrument_succession_applications` table with no ORM — Task 4 adds `InstrumentSuccessionApplication` to `trading/models.py`, with a named PK and `ix_instrument_succession_applications_portfolio` (every portfolio delete cascades here, the same reasoning as 0019). *Cost:* none.
- **T1-R11, the nightly hook is lenient; the CLI is strict.** `detect_successions` runs `strict=False`: it logs and skips a reviewed entry the data cannot yet support, rather than raising. `run_successions` (the CLI, `make successions`) is strict. *Cost:* a broken reviewed entry is visible only in the worker log until the next dry run.
- **T1-R12, the dry run cannot preview `store` (superseded).** Not reading `instrument_successions` lets the dry run run before O1, but it cannot say what `store` would insert, promote, clear or skip against existing rows. **Superseded by the fix round's RULING 1**, which adds `plan_store` once `0022` exists.
- **T1-R13, only `active` successions are visible to research and trading.** `successor_of` and `chain_members` filter `status = 'active'`; a `needs_factor` link breaks the chain, which is the enforcement mechanism for S-B's "not stitched, not applied". `successor_of` returns the immediate successor, never the chain head. *Cost if wrong:* an uncovered switch would be stitched or applied before a human reviews its factor.
- **T1-R14, the jump ratio's exact definition.** Ratio = successor's first open ÷ predecessor's last close, band **[0.9, 1.1] inclusive**. Pre-flight 1 found the new ISIN's first `prev_close` equals the old ISIN's raw last close in 420 of 420 pairs, so this is literally S-B's "open ÷ prior close". *Cost:* none; this is the definition every other ruling assumes.
- **Database-rule note.** The `CLAUDE.md` on disk at the time said never write to `paperbull`; `dispatch-common` said writes were allowed. It did not matter for Task 1: every real-data touch was a read (`SET TRANSACTION READ ONLY` / `BEGIN READ ONLY`), and nothing was migrated until O1.

### Fix round (opus review: approved, with findings) — RULING 1 to RULING 7

- **R1. Storing reconciles; it does not only insert.** When a corporate
  action is ingested later and covers a switch that a reviewed factor
  already priced, the stored factor is cleared. Otherwise the split would
  apply twice, a 100× error the review measured. Clearing was chosen over
  refusing, because the double scaling is live harm, while a refusal on the
  nightly path would only be logged.
- **R2. 20 more successions were accepted from the review list** with
  `factor: null`, each citing NSE's own `prev_close` continuity on the
  successor's first day. Five likely-false and six unclear pairs stay out
  (see the deferred note).
- **R3. A reviewed entry may span up to 5 no-trade sessions** (with a
  `gap_reason`), and **may carry a factor above 1 (a consolidation)** if it
  cites a record. This is never allowed for the automatic rule. CCAVENUE's
  10:1 consolidation (2026-10-19) is accepted this way.
- **R4. A reviewed factor must match the price jump at the switch** within
  [0.75, 4/3], and within 1 % of NSE's `prev_close` where it states an
  adjustment. That refuses any 2× or 10× typo; it does not catch 1:4 typed
  for 1:5.
- **R5. HDFCNEXT50 and HDFCMID150 use a factor of 0.1.** The record's
  two-decimal face values divide to 0.09998. Supersedes T1-R6.
- **R6. Tests for the two auto clauses the first round had not witnessed.**
  `[security-type]` (the same issuer, a different security-type suffix,
  `INE001A07012`) and `[old-asset_class]` (a predecessor that is an index).
  Both mutations now fail a named test. *Cost if wrong:* a reused-ISIN
  security-type suffix, or an index treated as a tradeable predecessor,
  would have been silently accepted.
- **R7. The dry run's "lists every candidate" claim is corrected, and the
  list widened to fund-house re-issues.** It previously missed pairs
  failing *both* `symbol` and `prefix` entirely (M3c's trap: two `INF` ETFs
  of one fund house, adjacent). These are now listed, but **only when
  NSE's `prev_close` states continuity** — otherwise they are noise (two
  unrelated ETFs from the same house, adjacent by coincidence). Measured on
  `paperbull`: 53 such pairs, exactly **7** continuous
  (ICICIGOLD→GOLDIETF, NETFNV20→NV20BEES, HDFCMFGETF→HDFCGOLD,
  HDFCNIFETF→HDFCNIFTY, GOLDSHARE→GOLDBETA, UTINEXT50→NEXT50BETA,
  UTINIFTETF→NIFTYBETA), all 7 listed, the other 46 correctly excluded.
  The module docstring now states what is *not* listed: any other pair
  failing two clauses. *Cost if wrong:* a true fund-house transfer stays
  invisible to the dry run (too narrow), or two unrelated ETFs get offered
  as a candidate (too wide, a reviewer's time wasted, not a stored error —
  review-list entries are never auto-accepted).
- **No factor is ever inferred from a price ratio.** Every reviewed factor
  cites an NSE record. JSLL and GICL have none, so they stay `needs_factor`
  and are not stitched.

**Migration 0022 was applied 2026-12-05** (owner approved): two new tables,
no existing table touched, in one transaction with `lock_timeout = 5s`.

**Incident, 2026-12-05 09:46 UTC:** a development dry run sent a 918-pair
`IN` list to `candles_daily`, and Postgres was OOM-killed (container cap
1.92 GiB). It restarted in 0.24 s with no data lost, since the query was
read-only. The committed code reads by primary key. Every later brief
forbids large literal lists against `candles_daily`.

## Task 2 — the linker follows successions

- **T2-R1. `plan_link`'s read-only preview must simulate the two-pass
  sequence, not just pass 1's rule.** An action whose own ISIN exactly
  equals a now-superseded *predecessor's* ISIN is still pass 2's business in
  the real run: pass 1 commits that exact link within the same transaction,
  and pass 2 re-reads it and may improve it to the live member. A naive
  preview either misses that improvement (if it excludes every exact match)
  or double-counts a no-op as a relink (if it compares against raw `NULL`
  instead of pass 1's hypothetical write). `plan_link` excludes only exact
  matches to a *non*-predecessor from pass 2's preview, and feeds the rest in
  as an `old_overrides` baseline for the no-op comparison. Found and fixed by
  a dedicated test before the sabotage round, not left as residue. *Cost if
  wrong:* the dry run's printed numbers disagree with what the nightly job
  actually does; nothing reads `plan_link`'s output to act, so the cost is a
  misleading report, not a wrong write.
- **T2-R2. `detect_successions` is wired into `sync_instruments` and
  `eod_ingest` only, not `backfill_day`**, per the plan's File Structure
  line. `backfill_day` still benefits from pass 2's re-linking (it shares
  `_ingest`'s call), just not from growing `instrument_successions` while
  backfilling a historical day. *Cost if wrong:* a succession first
  detectable only through a backfilled day waits at most one day (the next
  `sync_instruments`/`eod_ingest` tick) before pass 2 can act on it.
- **T2-R3. The job-hook commit is not gated behind O1, because O1 already
  happened** before this task started (the dispatch states migration `0022`
  is applied; verified directly by probe: `instrument_successions exists:
  True`). *Cost if wrong:* an unapplied migration would make
  `detect_successions`/`link_instruments` fail with an undefined-table error
  on the next tick — checked against the real DB, not assumed from the brief.
- **T2-R4. RULING 1 (Task 1) and the linker interact only at `store`'s next
  run — never a double application.** `scan`'s coverage check already reads
  `action_matches_chain` against an action's raw `isin`/`symbol`, independent
  of whether `corporate_actions.instrument_id` is physically correct, so a
  reviewed factor is cleared the moment a covering action exists, whether or
  not the linker has touched it. The linker's job is orthogonal: it fixes
  the stored link so Task 4's split applier (which filters strictly by that
  column) can find the action at all. Proved with an integration test
  spanning both modules: the clear fires while the action is still unlinked,
  the linker then physically relinks it, and a third `store` changes
  nothing further. *Cost if wrong:* a reviewed factor applied on top of the
  action it stood in for scales a switch twice — the 100× hazard RULING 1
  exists to prevent. Now guarded twice: by `scan`'s own coverage check, and
  witnessed by a test running both modules in sequence.

**Real-data probe, 2026-12-05 (read-only, rolled back):** HDFCBANK's 2019
split (`corporate_actions` id 17156, ex-date 2019-09-19) is filed under
`INE040A01018`, matching neither real listing (`INE040A01026` predecessor,
`INE040A01034` successor) and is unlinked (`instrument_id IS NULL`).
`instrument_successions` exists and has 0 rows (Task 5 has not run), so
`plan_link` correctly does nothing with it today — pass 2 only acts on an
*accepted* chain, never a fresh symbol match. The fixture tests already
prove what `link_instruments` will do once Task 5 stores this chain.

## Task 2 — the linker follows successions (controller addition)

- **R8 (controller). The nightly succession writes stay off until Task 5's
  reviewed first write.** Task 2 wired `detect_successions` into
  `sync_instruments` and `eod_ingest`. The live worker runs from the working
  tree, so the next 08:00 sync would have written `instrument_successions`,
  and through it re-pointed corporate actions in `paperbull`, ahead of the
  milestone's own dry run and before Tasks 2–4 were reviewed. A
  `successions_live` setting (`PAPERBULL_SUCCESSIONS_LIVE`, default off)
  gates detection. With the table empty, the linker's second pass finds no
  chain, so both writes stay off. The default is pinned by a test, and
  flipping it fails five. **Cost if wrong:** none. The setting is turned on
  as Task 5's last step.
- **Re-linking a historical action cannot touch a current holding.** The
  corporate-action applier drops any portfolio whose whole position was
  bought on or after the action's ex-date (`_opened_after_the_ex_date`), so
  HDFCBANK's 2019 split, once re-linked, can never scale a 2026 holding.

## Task 2 — fix round (opus review, I-1 through I-4, M-1 through M-4)

- **T2-R5. Pass 2's candidate rule widens to S-C's own union** (I-1): unlinked,
  linked to an accepted predecessor, or linked to an instrument outside every
  chain that has no bar on the session before `ex_date` **and** shares the
  chain's 9-character `INE` issuer prefix. Without the third arm, a split
  exactly linked to an older, not-yet-chained listing of the *same* issuer
  (SUMEETINDS's real shape: #31514, linked to 4051, outside the accepted
  4667→2190 chain) was scaled **zero** times — `scan` already counted it as
  covering the switch via raw ISIN/symbol matching, so the stored factor was
  cleared, and nothing then carried the real factor into the chain. The
  issuer-prefix requirement is what keeps a dead, symbol-reusing, *unrelated*
  company out (the plan's own trap, M-1, now witnessed: dropping that one
  guard relinks `test_a_reused_symbol_outside_the_accepted_table_is_never_relinked`'s
  fixture wrongly). **Cost if wrong:** either a real covered switch stays
  unscaled (too narrow), or a reused symbol gets re-pointed across companies
  (too wide, the worse direction). Real-data check: all four of the review's
  extra actions (#31514, #32301, #22901, #26637) are now relinked correctly,
  and the fifth (#24493) correctly stays put (no qualifying session).
- **T2-R6. Every test that exercises pass 2 through the real
  `link_instruments` now sets `successions_live=True` explicitly** (required
  by M-4's gate, below). Without it, pass 2 never runs and an assertion like
  `relinked == 0` would pass for the wrong reason — the gate, not the logic
  under test. Fourteen tests were updated this way, caught once already by
  the controller's own check (1 failing test after an earlier, unflagged
  interruption of this fix) before this report closed. **Cost if wrong:** a
  green suite that proves nothing about pass 2's own rules, only that the
  flag is off.
- **T2-R7 (deferred, M-2).** An action filed under an unknown ISIN, with
  `ex_date` inside a *reviewed* entry's no-trade gap (RULING 3), stays
  unlinked: the session immediately before `ex_date` has no chain member
  trading on it by construction. `scan` still counts it as covering the
  switch. No real instance today (every R3 entry's covering action is
  already linked some other way). **Owner:** whoever next extends pass 2;
  the fix likely needs the succession's own `(old.last, new.first]` window,
  not a bar-on-previous-session test, and that touches `scan`'s coverage
  semantics, not only the linker. **Cost if wrong:** the same zero-scaling
  defect as T2-R5, for the reviewed-gap shape specifically — latent until
  such an action exists.
- **M-4 (controller ruling, applied).** Pass 2 is now gated by
  `successions_live` too, the same setting R8 put on detection. Before this,
  once `instrument_successions` held rows (after `WRITE=1`, any time before
  Task 5's own re-link step), every `sync_instruments`/`eod_ingest`/
  `backfill_day` tick would re-link regardless of the flag — R8's "both
  writes stay off" held only until the table was populated, not until the
  flag was explicitly turned on. Pass 1's exact-ISIN links are unaffected.
  Tested both states. **Cost if wrong:** none today (table is still empty),
  but would have reopened R8's protection the moment `WRITE=1` ran, ahead of
  Task 5's own planned re-link step.
- **I-2 (fixed), the order inside `eod_ingest`.** Detection now runs *after*
  `ingest_day`, not before: a switch whose successor's first bar is today's
  can only be seen once today's candle exists. Before this fix, the evening
  tick's detection saw exactly what the morning's `sync_instruments` already
  saw, undercutting the plan's "the migration runs again after `eod_ingest`"
  (Task 4) by a full tick. **Cost if wrong:** a same-day switch is invisible
  until the next morning, one tick later than S-E intends — minor on its own,
  but compounds with Task 4's migration timing.
- **I-4 (fixed), the session-calendar query.** Loaded once per
  `link_instruments`/`plan_link` call and bisected, replacing one
  `MAX(trade_date)` scan per distinct `ex_date` (1,306 of them on real data).
  Measured: `make successions` (which includes the `plan_link` preview) went
  from 184–238 s to 13.3 s. **Cost if wrong (i.e., if this regressed):** the
  08:00 `sync_instruments` tick must finish before the 08:45 corporate-action
  sweep, and a multi-minute `link_instruments` call eats into that margin;
  a `backfill_day` run over N days would cost N × the old per-call price.
- **M-3 (fixed), two corrected docstrings.** `link_instruments` previously
  claimed pass 2 "never" reconsiders a row pass 1 just linked exactly —
  false whenever that link landed on a predecessor. `_accepted_chains`
  previously claimed an existing link to a predecessor id is "necessarily
  stale" — false for a predecessor's own pre-switch actions, which are
  correctly linked there and pass 2 leaves as a no-op. Both corrected in
  place; no behaviour changed.
- **A gap found here, closed by `9dd4750`: the aliveness guard's own
  witness.** At this fix round, removing only the "dead" check in T2-R5's
  third arm (leaving the issuer-prefix check) fired no test: no fixture built
  a *live*, same-issuer-prefix, non-chain instrument. Commit `9dd4750` added
  `test_an_action_on_a_live_listing_of_the_same_issuer_stays_put`, and the
  mutation (`if await _has_bar(session, effective_old, ...)` -> `if False:`)
  now fails it: measured by the whole-branch review and again by the fix
  wave, 2026-12-09.

**Real-data measurement, 2026-12-06 (read-only, `make successions` and a
scratchpad `plan_link` probe, both rolled back):** auto 406 (404 active, 2
`needs_factor`), manual 44, review 16; **re-link preview 1,838** (0 exact,
3,434 still unlinked, 45 post-go-live) — the review's measured 1,834 plus
the four T2-R5 adds. `instrument_successions`: still 0 rows.

## Task 3 — research reads chains

Commit `f73c567`. `research/chains.py` reads `instrument_successions` fenced
at `as_of`; `pit.py` stitches candles across a chain; `universe_at` drops a
superseded listing; `index_universe_at` ranks a chain as one name; the
backtester names positions by the chain head as of `end`; `dual_momentum`
resolves its ETFs to the listing trading on `as_of`.

- **T3-R1. Research reads the table through a new bulk loader,
  `successions.active_successions`, not only `successor_of`/`chain_members`**
  (S-J named those two). `chain_members` costs a query per link, and
  `universe_at` needs every chain on every rebalance. The loader lives in
  `market_data` and applies the same `status = 'active'` filter, so S-J's
  "through a market_data service function" still holds. *Cost if wrong:* a
  third read path that could drift from `chain_members`; sabotage 3 (admit
  `needs_factor` in the loader) fires two tests.
- **T3-R2. What a chain read returns.** `chain_at(id, as_of)` is every link
  effective by `as_of`; an instrument whose own succession is later is a
  chain of one. `candles(id)` reads the chain's members *up to and including
  `id`*, never past it, but takes factors from *every* visible member,
  including later ones. *Cost if wrong:* `candles(predecessor)` after its
  switch reads only the predecessor's bars; nothing in research asks for a
  superseded id, since `universe_at` drops it and the backtester maps it to
  the head.
- **T3-R3. Each member is read inside its own window** (`[effective_date,
  next effective_date)`). Successions never overlap by construction, so this
  guard cannot fire on clean data: sabotage x7 (drop the bounds) fires no test,
  for that structural reason. Kept so one bar per date is a property of the
  read, not only of the data.
- **T3-R4. A strategy naming two listings of one company on one day is
  refused (`ValueError`), not merged.** They would collide on one position.
  *Cost if wrong:* an entrant that selects every universe member would crash
  before a switch, when the new listing (NULL `listing_date`) is already in
  the universe beside the old. No shipped entrant does: the turnover-ranked
  ones need sessions in the window, and `dual_momentum` emits one name.
- **T3-R5. `dual_momentum` resolves its legs with a new
  `PointInTimeData.listing(isin)`**, which follows the *unfenced* chain to the
  member trading on `as_of`. Reading a later succession to know which old
  listing a name meant is identity, like a symbol, never a price: the answer
  is always a listing that had started trading by `as_of`. The universe check
  stays. Existing accessor signatures are unchanged.
  `test_the_listing_is_the_one_trading_at_as_of` is its behavioural cover.
  **Amended (fix round, review finding 4): this departs from §9.3's test of no
  look-ahead** ("data truncated at t gives the same answer as full data at
  t"). Delete the 2019-12-20 NIFTYBEES succession and, in 2018,
  `listing(INF204KB14I2)` returns the new listing, which has no bars, instead
  of the old one. So `listing` is deliberately left out of the truncation
  property. It is accepted because the hindsight is identity only, the same
  as a hard-coded list naming the fund. The answer is always a listing that
  was trading on `as_of`, so no price, bar or factor from after `as_of` is
  reachable through it. *Cost if wrong:* an entrant that names its
  instruments by today's ISIN could trade a company in a year when
  point-in-time data would not yet have tied that ISIN to it. That reaches
  only the choice of instrument, never its prices. The fenced alternative
  (each leg carries its own ISIN history) was rejected because it
  hand-maintains, in the entrant, what the reviewed file already records.
- **T3-R6. `index_universe_at` takes the mean in Python (`sum / count`,
  quantized half-up to paise) instead of Postgres `avg`**, so a chain's
  listings can be summed first. Every existing test passes unchanged.
- **T3-R7. The backtester's slippage ADTV reads the chain's last 20 bars**
  (`chains.average_turnover`), fenced at the fill day. **Corrected cost (fix
  round, review finding 2):** if it read the head's own bars, *every fill
  before a switch* in a company whose ISIN changes inside the window would
  pay base slippage only. The position is keyed by the head as of `end`,
  which has no bars before its switch. The earlier wording ("a buy days after
  a switch") named the nearly harmless case. It is now witnessed by
  `test_slippage_reads_the_chain_s_turnover_at_the_fill_day`, whose first
  fill is the literal 101.30: 101.06 under a head-only read, 101.09 under an
  ADTV read at `end` (a look-ahead inherited from before this milestone,
  which a chain-versus-control comparison cannot see).

**Findings for the controller (measurements, 2026-12-06, read-only).**

- **F1 (blocker for any `dual_momentum` figure spanning 2019-12-19).** The
  NIFTYBEES 10:1 and GOLDBEES 100:1 unit splits went ex on the old listings
  on 2019-12-19 and are not in `corporate_actions` (`index=mf` is not
  ingested; Task 1 report). Now that the legs trade the old listings, a
  holding through that day is marked down 90-99 %. 2018-01-01 -> 2026-12-04:
  **CAGR -0.2220, max DD 0.9719** (before this task: 0.1335 / 0.3197, with
  pre-2020 cash). With the two actions overlaid hypothetically (factors 0.1
  and 0.01, from the NSE records the reviewed file cites): **0.1510 /
  0.3198**. Frozen value is 0 in all three, so the frozen-value gate cannot
  see this. Ingesting those two ETF actions is the fix.
- **F2. Pre-flight 3's frozen share was measured at the raw last close.**
  The simulation marks a frozen holding at its *adjusted* close, as its own
  equity curve does. Reproduced on HEAD `9dd4750`, `nifty200_mom30`
  2018-01-01 -> 2026-12-04: `dead.py`'s raw-close figure is **59.02 %**; the
  same nine names at the book's own mark are **18.42 %** (MCX alone is
  ₹538,461 raw against ₹107,692 adjusted). Both are contamination; the
  smaller one is what the book carried.
- **F3. `clenow_momentum` 2018-2026 does not meet frozen <= 1 %: 2.67 %**, all
  JSLHISAR (`INE455T01018`, last bar 2023-03-08), which has no successor
  listing and, by my reading, was amalgamated into JSL (a different issuer).
  That is a merger, which §4.5 freezes and this milestone does not model
  (S-I's class). Task 5's gate needs a ruling on how merged names count.

## Controller rulings after Task 3's exit measurement

- **R9. A new Task 3b fixes the corporate-action gap before Task 5.** The
  stitched history exposed actions the data never had:
  - NSE's ETF and SME corporate actions are never ingested (the nightly
    feed asks for `index=equities` only). NIFTYBEES's 10:1 and GOLDBEES's
    100:1 unit splits (2019-12-19) are missing, which turns
    `dual_momentum`'s 2018–2026 CAGR to −22 % and costs `lowvol50` 5.3 % on
    that day.
  - 25 equity split/bonus records since 2018 are filed under an older ISIN
    of a company with a single listing, and match nothing. TECHM's
    2026-11-30 bonus reads as a −48 % day, and the live applier would never
    apply it.
  Task 3b ingests the ETF and SME feeds (history and nightly), links those
  orphaned records by issuer prefix and symbol, reconciles both with R1, and
  re-measures the affected entrants.
- **R10. The exit gate measures what a succession should fix.** It fails on
  a held position with no bar in the last 5 sessions that has an accepted
  successor, or on any holding carried through a one-day adjusted move over
  35 % (the signature of an unrecorded action). A delisting or merger with no
  successor is reported, not failed. The case in hand is JSLHISAR, an
  apparent amalgamation into JSL; mergers are out of scope. Measured before
  any fix, the "frozen value" was 18.42 % on adjusted prices, not the
  pre-flight's 58.6 % on raw closes.

## Task 3 — fix round (opus review: approved with findings 1, 2, 4-7)

Commit `3413ef4`. T3-R5 and T3-R7 are amended in place above. Finding 3 (ETF,
SME and old-ISIN corporate actions) is the controller's separate task.

- **T3-R8. A successor is admitted to the universe from its
  `effective_date`, whatever its `listing_date`** (finding 6). Six real
  successors carry a later `listing_date` (LANCER by 1,398 days; MCL, HNDFDS,
  AIRAN, HLEGLAS, LATTEYS). The predecessor was dropped as superseded and the
  successor kept out as not yet listed, so a trading company was in neither.
  Its first bar is its `effective_date`, so `listing_date` is the metadata
  that is wrong. *Cost if wrong:* a successor whose bars began before its
  true listing would be admitted early. The chain's bars are real prints,
  so no price is invented.
- **T3-R9. The successions table is read once per `PointInTimeData` (a
  `_successions` slot, filled lazily) and once per backtest run** (finding
  5). Every chain function takes the loaded rows as an optional
  `successions`. The rows are unfenced; each function applies its own date
  fence, so caching cannot move a fence. *Cost if wrong:* none inside one
  read-only transaction, where the table cannot change. An accessor held
  across a live `detect_successions` write would not see the new row, and
  nothing holds one that long.
- **T3-R10. The look-ahead fences are witnessed at their value, not only
  their existence** (finding 1). Fixture switches now fall on Wednesdays,
  with `@example` pinning the Tuesday before each in the property, and
  `_price_factors`' succession clause carries its own `<= as_of`. Every real
  switch on a Tuesday-Friday (391 of 448) is otherwise invisible to a
  weekday-drawn `as_of`. *Rule for later fixtures:* a date boundary is tested
  with a value one calendar day before it, never across a weekend.
- **Test change outside Task 3's own tests:** the monkeypatched
  `fake_universe_at` in `test_index_universe.py`'s tie-break test now
  accepts `**_successions`, because `index_universe_at` passes the loaded
  rows to `universe_at`. No assertion changed.

## Task 3b — the corporate-action gap (controller RULING 9)

Commits `c1d6f8e` (feeds, pass 3, history command), `aaac8e5` (SME record
numbers), `0be96b3` (a witness the sabotage round found missing). Not in the
plan file: the controller added this task.

**Measured facts the rulings rest on (2026-12-06, read-only; 7 NSE requests).**
- NSE's `mf` and `sme` feeds accept a date range: `mf` for 2017 returned 2,218
  records, `sme` for January 2023 returned 6. (The brief said Task 1 fetched
  them by symbol. Task 1's report shows date ranges for both.)
- **An SME record carries no ISIN.** Its `isin` field is a numeric NSE record
  number: 644 of 644 records for 2023-2026, and 6 of 6 for January 2023.
  GOLDSTAR's two January 2023 records read 386040 and 386046 in both fetches.
- The ETF feed writes unit splits as "From Rs 10/- To Rs 1/-" (no unit) or
  "... Per Unit". The old parser read 78 of the 126 split subjects in
  `mf.json` and missed 48, including NIFTYBEES and GOLDBEES. The ETF feed
  repeats each record for the EQ and BL series. The table's key collapses
  the two.
- No `mf` or `sme` record shares a symbol and ex-date with a stored equity
  row, so a company is never ingested from two feeds.

**Rulings.**
- **T3b-R1. An SME action is stored with its record number in `isin` and
  linked by symbol.** The number is NSE's own identifier for the record and
  keeps `(isin, ex_date, subject)` working as the de-duplication key. A
  record number has no issuer prefix, so pass 3 links it to the one listing
  with that symbol that traded on the session before the ex-date. An NSE
  symbol names one company at a time, and the session fixes the time. The
  stability evidence is thin (two records, a day apart), so a re-sent record
  under a new number keeps the stored number when symbol, ex-date and
  subject match (`_keep_record_numbers`). **Fix round (review finding 1):**
  the same record can also arrive twice in *one* response under two numbers
  (HECPROJECT, ex 2018-09-19: 287057 and 287122), which a stored-number
  lookup cannot see. `normalise_records` now keeps one row per (symbol,
  ex-date, subject) for a numbered record, the smallest number, so the dry
  run counts it once too. *Cost if wrong:* without the
  guard, a renumbered re-send would insert a second split and apply it
  twice, both in research and to a holder. With it, two genuinely distinct
  SME actions sharing a symbol, an ex-date and a subject would merge into
  one row. No real instance exists.
- **T3b-R2. The orphan link is a new pass 3, after pass 2, not part of pass
  1.** Pass 1 is identity (exact ISIN) and carries no judgement. Pass 3
  judges by issuer prefix, symbol and session, so an accepted chain decides
  first. Rule: an action whose `isin` matches no instrument links when
  exactly one `nse_equity` instrument carries its symbol (now, or through
  `instrument_symbol_changes`), shares its 9-character `INE` prefix (or the
  `isin` is an SME record number), and has a bar on the session before
  `ex_date`. `INF` never qualifies by prefix, and neither does a placeholder
  such as `IN0000000000` (left to chains). Every pass-3 link is one
  `action_matches_chain` would accept against that listing as a chain of one.
  *Measured:* of the 273 stored orphans that pass 2 (against the scan's
  would-store chains) and pass 3 would both link, they agree on all 273. 14
  rows only pass 2 reaches (placeholder or cross-prefix filings). *Cost if
  wrong:* a split linked to a listing the holder did not hold would scale
  the wrong position. The session test is the guard against that, and it is
  the same test pass 2 uses.
- **T3b-R3. One new setting, `extended_actions_live` (off), gates the
  nightly `mf`/`sme` fetch and pass 3.** It is separate from
  `successions_live` because neither write depends on a succession, so
  neither should wait for Task 5. The reviewed first write is `make
  corporate-actions-history WRITE=1`. It stores and runs pass 3 once
  (`link_instruments(lone=True)`) whatever the setting says. The controller
  turns the setting on afterwards. *Cost if wrong:* if the setting is never
  turned on, new ETF and SME actions and new orphans are missed nightly, the
  same staleness as before this task. Nothing is wrong that was right.
- **T3b-R4. A re-sent NSE record keeps its link unless an exact ISIN match
  now exists** (`COALESCE(excluded.instrument_id, instrument_id)`). Before,
  the 07:30 sync wrote `instrument_id` from the exact match alone. That set
  every pass-2 link back to NULL each morning until 08:00, and with pass 3
  gated off it would have undone the reviewed write's TECHM link at the next
  sync, because TECHM's bonus is inside NSE's re-send window. *Cost if
  wrong:* a re-send can no longer withdraw a link to NULL (corrected in the
  fix round, review finding 2; the earlier "nothing relied on that" was
  wrong). The morning reset was the only path that withdrew a pass-2 link
  once its succession was demoted. Pass 3 reads only NULL rows and never
  revisits its own links, and pass 2 revisits only predecessor links and
  dead same-issuer links. A link therefore stays when its inputs change
  later: a succession demoted after pass 2 linked through it, or a
  future-dated pass-3 link (T3b-R11) where a second qualifying listing
  appears before the ex-date. Measured: 0 non-exact links existed when this
  ruling was written, before Task 5 created 1,552.
  **Corrected by the fix wave (the whole-branch review's I-1 and D-2).** This
  ruling first said "every non-exact link is now permanent". That was false:
  a re-send **with** an exact match still replaced the link. Every action
  filed under a superseded predecessor's own ISIN (1,548 of Task 5's
  re-points) was matched to that predecessor at each 07:30 re-send and moved
  back by pass 2 at 08:00; the 21 re-links in the first live 08:05 run were
  exactly that. An 08:45 sweep after a failed 08:00 job stamped such an
  action with no recipient. **W-R1 to W-R3** close it. **For Task 5:** demoting or removing an accepted succession
  must re-validate the actions linked to its members, for example by
  resetting non-exact links on those members to NULL in `store`, so the
  next link run re-derives them.
- **T3b-R5. Pass 3 links every kind of action, not only splits and
  bonuses.** TECHM's two orphan dividends (₹36 ex 2026-07-03, ₹15 ex
  2026-10-23) have the bonus's exact shape, and a holder is owed them. On
  real data that is **2,166** stored rows plus **1,020** new SME rows: 3,186
  links (bonus 175, split 34, dividend 1,924, other 1,053; the review's
  full-feed dry run, 2026-12-06). *Cost if wrong:* the first 08:45 sweep
  after the write processes **3,262** newly due actions on 699 instruments
  (2,166 stored orphans, 1,019 new SME rows and 77 new exact ETF rows; 273
  carry a factor). Each is fenced by `_opened_after_the_ex_date` (see the
  apply-path note below). The review measured the selection at 0.8 ms an
  action, with 0 portfolios reached, then one stamp and commit each. (The
  first version of this ruling said 2,169 + 561 and "about 2,800", from
  saved feeds that lacked SME 2016-2022 and `mf` 2016.)
- **T3b-R6. The split pattern's unit is optional** ("Per Share", "Per
  Unit" or none). Every stored subject (22,529) re-parses to the same kind
  and factor. *Cost if wrong:* a non-split subject reading "From Rs X To Rs
  Y" would be stored as a split. None exists today, and capital reductions
  and buybacks are refused before the split pattern is tried.
- **T3b-R7. A failed `mf` or `sme` *fetch* does not fail the nightly job.**
  Equities is the feed the 08:45 applier has always depended on, and the
  job's detail names the failure (`mf=failed`). Only the fetch is non-fatal
  (narrowed in the fix round, review finding 9): a database error while
  storing the `mf` or `sme` rows still fails the job, and rolls back that
  morning's equities in the same transaction. *Cost if wrong:* a
  persistent outage of the new feeds shows green on `/system/status`, read
  only in the detail. The next day's window overlaps by 119 days.
- **T3b-R8. `make backfill` fetches all three feeds per yearly window**, so
  a rebuilt database holds the ETF splits. *Cost:* three NSE requests per
  window, not one (33 over ten years, not 11).
- **T3b-R9. The dry run asks `trading` which portfolios the next sweep
  would reach** (`sweep_reach`, extracted from `apply_due_corporate_actions`,
  which now calls it). It does not read `holdings` from `market_data`,
  because spec §2.2 forbids querying another module's tables. *Cost if
  wrong:* none found. The extraction preserves behaviour, and every existing
  late-path test passes unchanged.
- **T3b-R10. `successions_reviewed.yaml` is not edited.** Against the whole
  `mf`/`sme` history, 49 of its 50 reviewed factors are switch-day splits
  that the new actions cover. The scan refuses each one as a conflict, and
  `store` would clear any already stored (RULING 1). All 49 products pass
  `_sanity`, so 0 entries are rejected. The one factor left is CCAVENUE's
  consolidation. **Do not set those factors to null before the write**:
  until the actions are stored, a null factor on a jump switch fails the
  sanity check (expected 1) and the strict CLI raises. After the write,
  either leave them (49 conflict lines on every dry run, and both states
  converge) or set them to null, citing the action. *Cost if wrong:* if a
  factor were nulled and the action row later deleted, the switch would be
  unscaled. Nothing deletes `corporate_actions` rows.
  **R5 no longer applies once the actions are stored** (fix round, review
  finding 3). The feed's own HDFCMID150 and HDFCNEXT50 records divide their
  two-decimal face values, giving 0.099956878 and 0.0999808695. They replace
  the reviewed 0.1 that R5 chose precisely to avoid those values, so research
  scales those two 2023 switches by about 0.09996, about 0.04 % off. Nothing
  holds them. Accepted, because the record is the authority, and overriding a
  stored action's factor has M2e's replay hazard.
- **T3b-R11. For a future ex-date, pass 3's "session before" is the last
  known session**, as in pass 2. An action announced ahead links to the
  listing trading now. *Cost if wrong:* none in practice. That listing is
  the one a holder holds up to the ex-date.

**Apply-path safety (measured, read-only).** `paperbull` has 3 active user
portfolios and **0 `holdings` rows**, so no write in this task reaches a
position today. A historical action (2016-2026) that is linked late is due
at the next 08:45 sweep, on the late path. There `_opened_after_the_ex_date`
drops every portfolio whose whole position was bought at or after the
ex-date, and every position opened after go-live (2026-09-30) is such a
position. `test_a_historical_unit_split_ingested_late_never_touches_a_live_position`
witnesses this with GOLDBEES's 0.01. **Two holes remain, both pre-existing:**
- a holding with no fills behind it is never fenced (by design: the fills
  log is the only evidence of when a position was bought). Task 4's
  migration must therefore leave a migrated holding's fills reachable, or
  every historical action on the successor would reach it;
- a position partly bought before the ex-date is scaled whole (M2e's
  deferred limitation).

**TECHM, if a portfolio held it at the next 08:45 after the links land.**
The three orphans are applied in `ex_date` order, all on the late path.
- The ₹36 (07-03) and ₹15 (10-23) dividends are credited at ₹ per share ×
  the *current* quantity, to active portfolios not fenced out.
- The 1:1 bonus (11-30, factor 0.5) applies to active and archived holders,
  and to portfolios with a pending TECHM limit order. For a holder:
  quantity × 2; average cost, stop and target × 0.5 (tick-aligned); and
  every pending TECHM limit order placed before that run is cancelled, its
  reservation released, even one placed after 11-30 at post-bonus prices.
- A position bought entirely on or after a given ex-date is skipped for that
  action, and no application row is written for it.
- Model portfolios are not admitted until Task 4.
- `applied_at` is stamped once every candidate succeeds.

**Measured, R10 (read-only, 2018-01-01 → 2026-12-04, Task 3's overlay plus
the would-ingest actions):**

> **Superseded (M3e Ruling 6b, 2026-12-11).** These figures are not clean.
> `index_universe_at` admitted funds and ETFs (`INF` ISINs stored as
> `nse_equity`), so `lowvol50` and `nifty200_mom30` here could hold liquid
> funds and index ETFs. `lowvol50`'s "three ETF splits" are a symptom of that:
> a Nifty 500 replica should hold no ETF. `dual_momentum` trades ETFs on
> purpose and does not use that universe, so its row stands. The re-measured
> figures are in `2026-12-09-m3e-rulings.md`, "Task 6b".

| entrant | CAGR / max DD | held through a move above 35 % | frozen |
|---|---|---|---|
| `dual_momentum` | **0.1510 / 0.3198** (from −0.2220 / 0.9719) | 0 (was 1: GOLDBEES −99 %) | 0 % |
| `lowvol50` | **0.1114 / 0.2512** (from 0.1013 / 0.2669) | 0 (was 5: three ETF splits, EMAMILTD and RELAXO bonuses) | 3.54 %: GSKCONS, HDFC, JBCHEPHARM, none with a successor |
| `nifty200_mom30` | 0.1577 / 0.3870 (Task 3: 0.1549 / 0.3958) | **2: PCJEWELLER, real moves** | 0.458 % |

**R10 as worded fails `nifty200_mom30` on a real price move.** PCJEWELLER
rose +43.8 % on 2018-05-04 and +37.6 % on 2018-05-07. NSE's `prev_close`
equals the prior close on both days, which is the bhavcopy stating that no
action applied. Task 5's gate should exempt a move that `prev_close` shows
continuous. That test is exact, and it is the signal Task 1's review already
uses.

**Deferred, found here.** Four equity subjects combine a bonus and a split
("Bonus 1:5/Face Value Split ... From Rs 10/- To Rs 2/-": BEARDSELL 2017,
HINDCOMPOS 2017, AVANTIFEED 2018, SUNILHITEC 2016). They are stored as
bonuses only, so the split's factor is lost. Two more shapes, from the new
feeds (fix round, review finding 6):
- **TOUCHWOOD "BONUS 1.5:1"** (SME record 306225, ex 2019-08-22): `_BONUS` reads integers
  only, so it is stored as `other` and research keeps an unadjusted bonus
  jump;
- **KKVAPOW "BONUS 1:4/DIVIDEND- RE 1 PER SHARE"** (SME record 281365, ex 2018-07-19): the
  bonus is kept and the dividend is lost, the same class as the combined
  subjects above.

**Owner for all six:** whoever next touches `parser.py`, before Task 5's
R10 gate is final (each can surface there as a held jump). Correcting a
stored factor has M2e's replay hazard (see `upsert_from_nse`).

**Run 2026-12-07: the corporate-action history write.** The dry run first
showed 0 rejected and 0 due actions on any portfolio. The write inserted
2,933 ETF and SME rows and linked 3,263 actions (77 exactly, 3,186 by issuer
prefix and symbol). Verified: NIFTYBEES 10:1 and GOLDBEES 100:1 (2019-12-19)
are in, and TECHM's 2026-11-30 bonus is linked to its live listing. The
successions dry run then showed every one of the 49 reviewed-factor clashes
refused, because a real action now covers that switch. The nightly ETF/SME
fetch stays off (`extended_actions_live`) until the milestone's last step.

## Task 4 — the engine follows successions, and admits model portfolios

Live state, re-verified read-only on 2026-12-07 10:30 IST (`BEGIN READ ONLY`):
3 active user portfolios, 0 model; 0 holdings, 0 fills, 0 pending orders
(2 orders in total), 0 watchlist rows, 0 exit plans, 0 successions, 0
succession applications. So nothing in this task reaches a live position, and
`instrument_successions` is empty, so the migration, the refusal and the
sweep's new guards are all inert until Task 5's write. Everything that moves
a holding is also behind `successions_live` (R8).

**What a user sees.** On the first 08:45 (or evening) run after a switch is
detected, an open holding on the old ISIN reappears under the new one, same
row, same opened date, same realised P&L, same exit plan, with the share
count and prices rescaled by the switch's factor when there is one. If they
also held the new listing, the two rows merge. Pending orders on the old ISIN
are cancelled with the corporate-action reason and their cash returned.
Watchlist entries move. Orders, fills, the ledger and snapshots keep the old
ISIN: they are the record of what happened to it. A new order on the old ISIN
is refused: "`<symbol>` now trades under ISIN `<new>`; trade the current
listing."

- **T4-R1. The switch's factor has exactly one source** (S-F made concrete).
  The window is `(last bar of the predecessor, effective_date]`, the scan's
  own. In order: factor-bearing actions linked to the *successor* in the
  window are applied by the migration (the sweep never offers them to a
  holder still on the predecessor); else actions linked to the *predecessor*
  in the window, already applied by the sweep before the migration, so the
  migration applies nothing; else the reviewed `price_factor`; else nothing.
  A reviewed factor is never applied beside a linked action, which also
  covers the window before `store` clears a stale factor (RULING 1). *Cost if
  wrong:* the same split filed once under each ISIN would be scaled twice.
  **Amended (fix round, M-4):** that holds outside the switch window too. A
  bonus dated before the switch, applied on the old listing, then filed again
  under the new ISIN, reaches the migrated holder a second time (the review
  measured 100 -> 200 -> 400). The window guard owns only the window, and the
  fence cannot exclude a holder who really held at the ex-date.
  Measured on `paperbull`: 0 such pairs. The 4 same-symbol, same-ex-date,
  cross-ISIN factor pairs are all a bonus and a split on the same day (SME
  record numbers: CLOUD, COOLCAPS, GOLDSTAR, ISHAN), two real events linked
  to one listing.
- **T4-R2. A pending order on the predecessor is cancelled and notified, not
  migrated.** Every pending order, limit and market, buy and sell, through
  `cancel_order(reason=CancelReason.CORPORATE_ACTION)`: reservation released,
  `order_update` published. Migrating would mean rescaling a limit price and
  quantity the trader chose against the old share count and re-reserving
  cash, and a market order on a listing that never prints again would hold
  its reservation until expiry (30 days for GTC). The existing reason is
  reused, so no enum, API type or screen changes. *Cost if wrong:* the trader
  re-places by hand, and the stored reason cannot tell a succession's
  cancellation from a split's.
- **T4-R3. S-F's order is enforced, not scheduled.** The migration of a
  succession waits while any action linked to the predecessor is due and
  unswept (`SwitchPlan.blocked`). With `successions_live`, the sweep holds
  back every action on a successor while any predecessor holder has not
  migrated, so a dividend on the new listing is not stamped before the old
  listing's holders arrive. The 08:45 job runs sweep, migrate, sweep. *Cost if
  wrong:* an action on the predecessor that can never complete (both a factor
  and a dividend set) blocks that migration, and through the hold-back the
  successor's actions, until a human fixes the row; both are logged daily.
- **T4-R4. A merge moves realised P&L and zeroes it on the predecessor row.**
  A snapshot sums `realised_pnl` over every row, so leaving it on both would
  count it twice. The predecessor row is left at qty 0 and `avg_cost`
  0.0000, as `fills.py` leaves a closed position. Its old figures are in the
  application's `detail`. *Cost if wrong:* the old row no longer shows what was
  realised under that ISIN; the detail does.
- **T4-R5. A merge keeps the successor's exit plan; with none, the
  predecessor's plan moves to the successor row** (scaled and tick-aligned if
  a factor applied). The plan said "the successor's plan wins", which says
  nothing when there is none, and deleting the user's only stop would be the
  surprising outcome. A losing plan's figures are recorded in `detail`.
  *Cost if wrong:* none known.
- **T4-R6. RULING 1's engine half: the migration owns its switch window.** A
  split or bonus linked to a successor with an ex-date in the window skips
  every portfolio that has an application row for that succession. The
  migration accounted for the switch through one of T4-R1's sources, and a
  portfolio holding the successor natively bought it on or after its first
  session, so it was never entitled either. Dividends are not skipped (the
  migration credits nothing). Witnessed by
  `test_a_reviewed_switch_is_not_rescaled_by_an_action_linked_after_the_migration`.
  *Cost if wrong:* a genuinely separate second split dated inside a switch
  window, on the successor, would not reach migrated holders. None is known.
- **T4-R7. A migrated holding is dated by its predecessor's fills (Task 3b's
  hole).** The latecomer fence reads the fills of every listing the
  portfolio's holding migrated from (`_lineage`, from the application rows),
  converted into successor shares through the factors that migration applied,
  with the same per-step 8dp `ROUND_HALF_UP`, so a whole position bought after
  an ex-date compares equal to the holding. A factor applied to any of those
  listings inside the window suspends the exclusion, as before. Witnessed by
  `test_a_migrated_holding_stays_fenced_against_an_action_before_its_purchase`.
  *Cost if wrong:* a late-linked historical action on a successor would scale
  a migrated holding bought after its ex-date.
- **T4-R8. Who is a candidate.** An open holding or a pending order on the
  predecessor, in any portfolio of any kind and status. A closed holding is
  not a candidate and gets no application row; a portfolio with only orders
  gets one (`mode = orders_only`). Each pair is recorded once
  (`ON CONFLICT DO NOTHING` on the primary key), and a re-run is a no-op.
- **T4-R9. The order refusal is data-driven, not behind `successions_live`.**
  `quote_order` asks `successor_of(instrument, on=today)`, so it follows
  `active` successions effective by the order's date and refuses both sides.
  A `needs_factor` predecessor is not refused (it is not followed); in
  practice NSE drops the old ISIN from the equity master and the 08:00 sync
  suspends it. *Cost if wrong:* between Task 5's `WRITE=1` and the flag flip,
  a holder cannot sell an old listing that the master sync would normally
  have suspended anyway.
- **T4-R10. Task 4 adds no path that demotes or removes a succession**, so
  T3b-R4's re-check is not triggered here. A succession demoted after a
  migration leaves the moved holdings where they are, and the window guard
  and the fence lineage read the table through a new `successions_into`
  (every status), so they still hold. A factor changed after a migration is
  never re-applied: `detail` records what was. *Cost if wrong:* a reviewed
  factor corrected after a migration leaves those holdings on the old
  factor, which needs a hand-written correction.
- **T4-R11. The evening migration never fails the ingest.** `eod_ingest`
  commits first, then migrates; a migration fault is logged and named in the
  detail (`migrated=failed`), and the 08:45 job retries it. *Cost if wrong:* a
  persistent migration fault shows green on `eod_ingest`'s status light.
- **T4-R12. §4.7 through a succession is its own property test**, not a new
  action kind in `test_invariants_hold_for_any_sequence_of_orders`, whose
  weights are tuned against measured cash-guard reach. It trades the old
  listing on Friday, runs Monday's sweep/migrate/sweep, trades on Monday, and
  draws the trades, how the factor arrives and the factor; each arrival is
  pinned once with a held position. *Cost:* no succession interleaved with
  session-open fills or trigger fires.
- **T4-R13. A chain whose two links both become due in one run migrates one
  link per run**, because candidates are read once per run. *Cost:* one day.

**Interface drift.** `instrument_succession_applications` had no ORM model
(added in `trading/models.py`). Trading needed two more `market_data` reads
than S-J named: `successions_into` (any status) and `last_session`.
`dry_run_successions` takes `today`. `apply_due_corporate_actions` takes
`successions_live`. `SweepReach` gained `migrated`. The watchlist is keyed by
user, not portfolio, so entries move once per succession, not per
(succession, portfolio).

**Model portfolios (S-G).** `_candidate_portfolios` no longer filters
`kind = user`; its docstring paragraph is rewritten in place. A model
portfolio now gets splits on both selection arms and dividends, and it
migrates.

**Sabotage, 2026-12-07** (in a scratchpad copy, against commit `453fb5b`):
the plan's eight mutations and fifteen more, 23 in all. Every one fired a
named test; none is unwitnessed. One finding: removing the migration's wait
for the predecessor's sweep (T4-R3) fails only the hand-built fixture, not the
§4.7 property, because the property's job always sweeps before it migrates.
The full table is in the task report.

## Task 4 — fix round (opus review: approved, I-1 and M-1 to M-4, N-1)

Commit `79a87d0` (code and tests), then the docs commit. The controller's
rulings: I-1 to be fixed by following the migration; M-1 to be fixed with cash
in lieu; M-2 to be made visible and narrower.

- **T4-R14. An action on an old listing linked after its holders migrated
  follows them** (I-1). The review measured the gap: a ₹7 dividend credited
  nobody, a 1:1 bonus left 100 shares at 100, and both actions were stamped,
  so the loss was permanent. Now, for an action on a listing with a
  succession out of it and an ex-date on or before the switch, every
  portfolio whose migration moved a holding off it (`moved` or `merged`) is a
  **follower**, applied by `apply_through_migration`. The rules:
  - **A dividend** is credited on the predecessor quantity carried off,
    `detail.before.qty`. That is the quantity the sweep would have met had the
    action been swept before the migration. Selling since does not undo an
    entitlement fixed at the ex-date.
  - **A split or bonus** adds the shares that quantity would have gained. The
    carried quantity is re-run through the migration's own factors with and
    without this one, and the difference is converted through any later
    migration. A merged holding scales only its carried part: the review's
    probes give 100 -> 200 @ 625.0000, and a merge 150 @ 920.0000 ->
    250 @ 552.0000.
  - **The fence** is the predecessor's own: a follower that bought everything
    it carried off after the ex-date is a latecomer.
  - **Ruling 19 holds:** a dividend reaches only active followers.
  - **The switch window stays owned.** A split or bonus inside it is owned by
    the migration from the predecessor's side too, so the closed row a merge
    leaves behind is no longer even visited.

  *Cost if wrong:* the carried quantity is the quantity at the migration, not
  at the ex-date, because the old listing trades until its last session. A
  holder who **added** to it between the ex-date and the switch is credited or
  scaled on the larger quantity. A holder who **sold part** is credited only
  on what it carried off: the re-review measured ₹420.00 of ₹700.00 owed, for
  100 held at the ex-date and 40 sold before the switch. Both are M2e's
  current-quantity limitation on the late path, unchanged; neither is a
  regression (re-review R-1).
- **T4-R15. Such an action is stamped only once every follower has it.** A
  failing follower leaves it unstamped, as a failing holder does. The only
  pairs that end with nothing are a latecomer follower and an archived
  follower under a dividend, and the sweep's own rules exclude those. *Cost
  if wrong:* none known; this is the existing stamping rule, now with
  followers counted.
- **T4-R16. A follower's split or bonus moves no exit plan and adds its
  shares at no added cost.** The holding's cost is spread over the new
  quantity, which preserves the amount invested, as `adjust()` does. The plan
  is left alone: every price since the switch already reflects an action
  dated before it, so a plan set since then is right. A position closed
  since gets the shares at zero cost. *Cost if wrong:* a plan carried
  unchanged from before the ex-date stays at its pre-action levels (if it is
  still live, those prices did not fire it). A reopened position's earlier
  sale is not re-costed, so its realised P&L is **understated** and its
  unrealised P&L overstated by the same amount; total P&L is right. Carried
  100 @ 1,250, sold after the switch at 625, then a late 1:1 bonus: recorded
  realised −62,500 against a true 0 (corrected in the re-review, R-2; an
  earlier wording said "overstated").
- **T4-R17. A consolidation at a switch floors the holding and pays the
  fraction in cash** (M-1). This is Indian practice for a fractional
  entitlement: the company sells the consolidated fractions and pays each
  holder the proceeds.
  - **Scope.** It applies only when a migration factor is above 1 (CCAVENUE's
    10:1 is the one real case). A factor below 1 leaves an 8-place residue,
    because 1/3 is stored to ten places. That is a representation artefact,
    not an entitlement, and stays as M2e left it.
  - **Price basis: the successor's first close**, the market's first price
    for the new shares. The carried cost was rejected: it would pay back what
    the holder paid, not what the market gave, and make the payment P&L-neutral
    by construction. With no bar on that day, the carried cost is used and
    named in `detail.cash_in_lieu.price_basis`.
  - **Booking.**
    - The cash is credited as a new ledger type, `cash_in_lieu`, with
      `ref_type = 'succession'` and `ref_id` = the predecessor's id.
    - The gain over the carried cost is realised on the holding.
    - An archived book keeps its fraction (Ruling 19).
    - A holding that was all fraction is closed and its plan deleted, as
      `fills.py` closes a position.
  - **§3.4 does not contradict this.** It says only "qty × r", and §4.1 trades
    whole shares.
  - **Measured:** 25 @ 50.0000 at factor 10, first close 520.00, gives 2 @
    500.0000, ₹260.00 in cash and ₹10.00 realised.

  *Cost if wrong:* the company sells the fractions later and at its own
  price, so the cash differs from a real payout by that price move. A
  consolidation applied by the ordinary sweep (M2e's path) still leaves a
  fraction. That is deferred to whoever next touches `apply_to_portfolio`.
- **T4-R18. A stuck migration is visible, and narrower** (M-2).
  - **Visible.** Both jobs now report `waiting=N on=<predecessor ids>`, where
    N counts the holders still on an effective predecessor after the run. The
    System status page renders the job detail as it is, so it now shows an
    amber "N holdings waiting" badge whenever N > 0. The count is read from
    the detail string for display only.
  - **Narrower.** Only the portfolios still holding the predecessor wait for
    a successor's action. Native holders of the successor get it now, and the
    action stays unstamped until the stuck holders migrate.
  - **Orders.** A stuck holder's pending orders on the old listing are
    cancelled while the migration waits, so no reservation is held for up to
    30 days.

  *Cost if wrong:* a successor's action that waits stays unstamped and is
  re-offered at every sweep. The gate makes each re-visit a no-op for anyone
  already done.
- **T4-R19. A stuck holder still cannot sell the old listing** (M-2). The
  refusal stays. A sale there would fill at a frozen last close that nobody
  can trade at, which is §4.5's "not sellable". The fix is to repair the
  stuck action, and `waiting=N` now surfaces it. *Cost if wrong:* the holder
  cannot exit until a human fixes the row, and is valued at the last close
  meanwhile.
- **T4-R20 (M-4).** T4-R1's cost is amended in place (above): a duplicate
  filing outside the switch window is also applied twice. Real data has 0
  such pairs (the review's whole-table measurement).
- **N-1.** The `_candidate_portfolios` docstring now marks its quoted query
  plan as the M2e-era measurement, from before the kind filter was removed.

**New witnesses (M-3).**
- `test_a_moved_plan_is_aligned_to_the_successors_tick`: a 10-paise successor
  tick, giving 220.10 and 300.10.
- `test_a_failed_post_eod_migration_does_not_fail_or_undo_the_ingest`: the
  stubbed ingest writes a row, and the row survives.
- `test_a_merged_holding_stays_fenced_through_its_predecessor_fills`: 550
  shares, not 1,100.

Each fires under the reviewer's mutation (see the task report).

**Re-review follow-ups (R-1 to R-3).** `apply_through_migration`'s docstring
no longer claims the old listing cannot trade between the ex-date and the
switch. T4-R14 and T4-R16 are corrected in place above. The rounding of a
follower's spread cost is now pinned by a quotient that does not terminate:
`test_a_follower_bonus_rounds_the_spread_cost_half_up` gives 1,050 @
131.4286 against 131.4285 under rounding down.

## Task 5 — the real-DB dry run, the writes, and the exit measurement

**The writes, 2026-12-07 (19:31-19:33 IST), each after a saved read-only dry run.**

Live state before the writes:
- 3 active user portfolios, 0 model;
- 0 holdings, 0 fills, 0 pending orders, 0 watchlist rows, 0 exit plans;
- 0 successions.

The writes:
- **Stored the successions** (`make successions WRITE=1`): inserted **450**.
  - active/auto 404;
  - active/manual 44, one with a factor (CCAVENUE 10);
  - needs_factor/auto 2 (JSLL, GICL).

  49 reviewed factors were refused as covered by an ingested action, and 0 were rejected. Exactly as the dry run said.
- **Re-linked through pass 2, once, by hand**: **1,568** actions.
  - 16 from NULL and 1,552 re-pointed;
  - bonus 51, dividend 1,169, other 319, split 29;
  - 19 unapplied, 41 post-go-live.

  A re-run finds 0. `successions_live` was not turned on.
- **Migrations: none.** `dry_run_successions` plans 0. `sweep_reach` over the 3,280 actions due at the next 08:45 reaches 0 portfolios, with 0 followers.

Both `successions_live` and `extended_actions_live` remain OFF: the owner's decision.

- **T5-R1. Pass 2 was run directly** (`_relink_candidates` plus `link_instruments`' own `UPDATE`), because `link_instruments` has no forced path for pass 2: it is gated on the setting, with no override. *Cost if wrong:* a hand loop could drift from the service. It is the same function and statement, and it converged to 0.
- **T5-R2. `apply_due_successions` was not run by hand** (the plan's Step 2). The dry run proves it would claim 0, and running it would bypass the flag the jobs apply. *Cost if wrong:* none; the first flag-on run does it.
- **T5-R3 (R10(b), the PCJEWELLER refinement, adopted).** A one-day adjusted move above 35 % is exempt when both bars are the **same listing** and NSE's raw `prev_close` equals that listing's previous raw close. **A switch day is never exempt**: a successor's first `prev_close` always equals the old raw close (Pre-flight 1, 420/420), so it carries no information about a factor. *Cost if wrong:* a genuine move on a switch day fails the gate visibly. None occurred.
- **T5-R4. That exemption cannot separate a demerger from a real move.** Four exempt days are NSE-recorded demergers or schemes on that exact day, all held by `midcap150_mom50`:
  - BSOFT 2019-01-24, −40.5 % ("Composite Scheme Of Arrangement");
  - ABREL 2019-10-11, −55.4 %;
  - SUVEN 2020-01-21, −94.7 %;
  - RAYMOND 2024-07-11, −36.6 %.

  They are classified S-I: reported, not failed, as R10 treats mergers. The real moves are PCJEWELLER (2018-05-04 and 05-07) and CCAVENUE/Infibeam (2018-09-28, −70.8 %), none with a record. **Later gates should also require no `other` action that day.** *Cost:* the demergers' spun-off value is booked as a loss inside a passing gate, which understates `midcap150_mom50`.
- **T5-R5. The plan's original "frozen ≤ 1 %" is measured, not gated** (R10 superseded it). It fails only on mergers with no successor: `lowvol50` 3.1-3.5 % and `clenow_momentum` 2.6 %. RELINFRA (0.27-0.48 %) is the decline rule's false positive: it trades to the end, and its stale share is 0.
- **T5-R6. T3b-R4's re-check on demotion is still unbuilt.** This write demoted nothing (450 inserts, 0 changes). `store`'s `change` can still move an active row to `needs_factor` and leave its links in place. For the deferred note.
- **T5-R7.** Backtests price at `rates_for(end)`, the engine's current rates.
- **T5-R8.** The controller authorised the writes in the dispatch, each after a saved dry run. Every dry run matched the stated expectation (450 / 49 / 1,568 / 0), so there was no further stop. The owner reads them afterwards.

**Exit measurement** (read-only, stored tables, no overlay, end 2026-12-07; `run_simulation` per entrant, `score_curve` for `nifty50_bh`):

| entrant | window | CAGR | max DD | Sharpe | trades | frozen (plan) | stale | R10(a) fail | R10(b) fail |
|---|---|---|---|---|---|---|---|---|---|
| nifty200_mom30 | 2016-11-25 → | 0.1390 | 0.3870 | 0.738 | 364 | 0.478 % (RELINFRA, false +) | 0 | 0 | 0 (PCJEWELLER ×2 exempt) |
| nifty200_mom30 | 2018-01-01 → | 0.1576 | 0.3870 | 0.783 | 364 | 0.478 % | 0 | 0 | 0 (same) |
| nifty200_mom30 | 2022-01-03 → | 0.1067 | 0.3427 | 0.563 | 205 | 0.475 % | 0 | 0 | 0 |
| midcap150_mom50 | 2016-11-25 → | 0.1260 | 0.4618 | 0.738 | 587 | 0.606 % | 0.335 % (GSKCONS) | 0 | 0 (4 demergers, S-I) |
| midcap150_mom50 | 2018-01-01 → | 0.1428 | 0.4618 | 0.783 | 587 | 0.606 % | 0.335 % | 0 | 0 (4 demergers, S-I) |
| midcap150_mom50 | 2022-01-03 → | 0.1506 | 0.2873 | 0.825 | 336 | 0.271 % | 0 | 0 | 0 (RAYMOND demerger) |
| lowvol50 | 2016-11-25 → | 0.0992 | 0.2512 | 0.976 | 391 | 3.511 % | 3.511 % | 0 | 0 |
| lowvol50 | 2018-01-01 → | 0.1122 | 0.2512 | 1.036 | 391 | 3.511 % | 3.511 % | 0 | 0 |
| lowvol50 | 2022-01-03 → | 0.1049 | 0.1463 | 1.090 | 174 | 3.117 % | 3.117 % | 0 | 0 |
| clenow_momentum | 2016-11-25 → | 0.0478 | 0.2227 | 0.595 | 1467 | 2.632 % | 2.632 % | 0 | 0 (CCAVENUE exempt) |
| clenow_momentum | 2018-01-01 → | 0.0405 | 0.2224 | 0.497 | 1426 | 2.626 % | 2.626 % | 0 | 0 (same) |
| clenow_momentum | 2022-01-03 → | 0.0419 | 0.1650 | 0.512 | 757 | 2.633 % | 2.633 % | 0 | 0 |
| dual_momentum | 2016-11-25 → | 0.1360 | 0.3198 | 0.818 | 16 | 0 | 0 | 0 | 0 |
| dual_momentum | 2018-01-01 → | 0.1511 | 0.3198 | 0.854 | 16 | 0 | 0 | 0 | 0 |
| dual_momentum | 2022-01-03 → | 0.1465 | 0.3192 | 0.763 | 10 | 0 | 0 | 0 | 0 |
| nifty50_bh | 2016-11-25 → | 0.1255 | 0.3844 | 0.786 | – | – | – | – | – |
| nifty50_bh | 2018-01-01 → | 0.1097 | 0.3844 | 0.681 | – | – | – | – | – |
| nifty50_bh | 2022-01-03 → | 0.0834 | 0.1647 | 0.598 | – | – | – | – | – |

**Gate (R10 as refined): PASS** in every window. No stale holding has an accepted successor, and every move above 35 % is either real (NSE `prev_close` continuous, no record) or a recorded demerger (S-I).

**Reported, not failed:** merged or delisted names with no successor.
- JSLHISAR: merger into JSL, last bar 2023-03-08;
- GSKCONS: merger into HUL, 2020-04-15;
- HDFC: merger into HDFCBANK, 2023-07-12;
- JBCHEPHARM `INE572A01036`: last bar 2026-07-16; no successor listing; unverified against an NSE record.

The stored tables reproduce Task 3b's overlay figures (`nifty200_mom30` 0.1577, `lowvol50` 0.1114, `dual_momentum` 0.1510 to 12-04). **These are the clean figures for M3e's ranking window.** *(Superseded, M3e Ruling 6b, 2026-12-11: they are clean of the succession defects, not of a second one. `index_universe_at` admitted funds and ETFs, so every row above except `dual_momentum` and `nifty50_bh` includes ETF holdings. The re-measured figures are in `2026-12-09-m3e-rulings.md`, "Task 6b".)* Pre-flight 3's figures were all contaminated. The 2018 window, for example, went from `nifty200_mom30` 0.1197 / 0.4190 to 0.1576 / 0.3870, and `clenow_momentum` from 0.0227 to 0.0405.

## Both flags turned on, 2026-12-08 06:53 IST (owner approved)

`PAPERBULL_SUCCESSIONS_LIVE=true` and `PAPERBULL_EXTENDED_ACTIONS_LIVE=true` were appended to the root `.env` (git-ignored), and the worker and beat containers were recreated (`docker compose ... up -d --no-deps worker beat`) because both settings are `lru_cache`d — a running container does not pick up an `.env` change without a restart. Verified in the worker, by reading only the two flag names (never a full `Settings()` dump, per the never-print-environment rule): both `True`. The first live runs are the 07:30 corporate-action sync, the 08:00 instruments sync, and the 08:45 apply; a background watch was set on them.

Everything this ruling log describes as "inert until `successions_live`" or "until the setting is turned on" is, from this timestamp, live: the nightly detection and re-link passes, the 08:45 sweep→migrate→sweep sequence, the evening post-`eod_ingest` migration, and the ETF/SME feed plus pass 3. **The order refusal on a superseded listing is not in that list** (corrected by the fix wave, D-1): it is data-driven, behind neither setting (T4-R9), and has been live since Task 5 stored the successions, 2026-12-07 19:32 IST. With 0 holdings, 0 pending orders and 0 watchlist rows on any superseded instrument at the time of Task 5's write (and no new ones created since — read-only checks before this task's gate confirm the same), `dry_run_successions` predicted that the first live runs would claim 0 migrations. *This paragraph was committed at 07:21 IST, before those runs, and first stated the result as observed.* The runs then bore it out: `job_runs` 9997 (`corporate_actions_apply`, 09:39 IST, `claimed=0 pairs migrated=0 waiting=0`) and 10008 (`eod_ingest`, 19:26 IST, `migrated=0 waiting=0`). The next switch on a genuinely held position is the first real test of S-E's table outside a fixture.

## Task 6 — the ruling log, the deferred note, docs, and the gate

This task's own work: enumerated every ruling above against the ledger and every task report (the count is in the closing header); found and closed the one real gap (Task 1's first-round T1-R1..R14 and fix-round RULING 6–7 were entirely absent); added the S-A–S-J summary with amendments; wrote the deferred note; added the README section; updated the four skill files the dispatch named. No code changed. The gate figures are reported in `.superpowers/sdd/2026-12-05-isin-successions/task-6-report.md`.

- **T6-R1. The owner's own flag flip (06:53 IST) makes a plain gate run report 2 failures that are not a regression.** `config.py`'s `Settings` reads the repo-root `.env` as a fallback, and that file now sets `PAPERBULL_SUCCESSIONS_LIVE=true`/`PAPERBULL_EXTENDED_ACTIONS_LIVE=true` for the live worker. Two tests —
  `test_extended_actions_live_defaults_to_off` and
  `test_succession_detection_defaults_to_off` — probe the *compiled-in*
  default by deleting the OS environment variable
  (`monkeypatch.delenv(..., raising=False)`) and constructing a bare
  `Settings()`. `delenv` clears only the OS-level override; pydantic-settings
  still falls through to the `.env` file's value, which is now `true`, so
  both assertions (`is False`) fail. Confirmed by isolating the cause:
  prefixing the run with `PAPERBULL_SUCCESSIONS_LIVE=false
  PAPERBULL_EXTENDED_ACTIONS_LIVE=false` (an OS-level override, which *does*
  take precedence over the `.env` file) brings the suite to **1,662 passed,
  0 failed**; without it, the same suite is **1,660 passed, 2 failed**,
  every other test unaffected. (This ruling first read "1,660 passed, 0
  failed" for the prefixed run; the suite had 1,662 tests, corrected by the
  whole-branch review, D-5.) *Cost if wrong (i.e., if this explanation
  were wrong):* a real regression would be masked as an environment
  artifact. Ruled out here by isolating exactly which two tests fail, why
  (`delenv` cannot reach a `.env`-file value), and reproducing both the
  failing and passing states on demand. **Not fixed in this task** (Task 6's
  scope is docs and the gate, not a source change): the two tests' own
  fixture should probe `Settings.model_fields[...].default` directly, or
  construct `Settings(_env_file=None)`, neither of which depends on the
  ambient `.env`. **Owner:** whoever next touches either test file, or
  reviews this milestone's final gate. Added to `constraints.md` so a future
  session does not re-diagnose this from scratch.
  **Closed by `6d35358`** (2026-12-08 07:26 IST, after this ruling was
  written). `tests/conftest.py` pins `PAPERBULL_SUCCESSIONS_LIVE` and
  `PAPERBULL_EXTENDED_ACTIONS_LIVE` to `false` in the OS environment for the
  whole session (environment variables beat the env file), and the two
  default tests build `Settings(_env_file=None)`. A plain
  `cd backend && uv run pytest` with no prefix passed **1,662** at the
  whole-branch review's gate, and **1,674** at the fix wave's; the review
  measured, in a copy with a planted live `.env`, that the pin holds and that
  flipping either default to `True` fails its named test. `constraints.md`
  now states the rule, not the failure.

## Fix wave after the whole-branch review (2026-12-09) — W-R1 to W-R7

The review (`whole-branch-review.md` in the ledger, 2026-12-08 23:30 IST)
found three engine defects (I-1 live-fed, I-2 and I-3 latent), ten
documentation errors (D-1 to D-10, corrected in place above, each marked) and
a Playwright failure M2e left behind. Each defect has a fixture test that
fails on the pre-wave code (measured: the reviewer's ₹2,500 dividend is
`None`; the dual filing gives 2,500 @ 50.0260; the late dividend pays
₹5,000.00) and passes after, and every mutation below fired a named test in
a scratch copy. Commits: `2e115ed` (I-1), `684f3ba` (I-2), `302b917` and
`8a12e76` (I-3), `5cb57ea` (Playwright).

- **W-R1. A re-send does not displace pass 2's link with an exact match to a
  predecessor** (I-1). `upsert_from_nse` (`_keep_chain_links`) keeps a stored
  link to a member of an accepted chain when the exact match is an `active`
  succession's predecessor — exactly the link pass 2 itself reconsiders, so
  pass 2's answer stands. Every other exact match still wins: one naming a
  live member is pass 1's domain, one naming a listing outside every chain is
  T3b-R4's rule. *Cost if wrong:* a row put on a chain member by something
  other than pass 2 is no longer corrected by a re-send; nothing but pass 2
  (and Task 5's hand loop of the same function) writes such links. **Not
  covered:** pass 2's third arm (a row exactly matched to a dead same-issuer
  listing outside every chain, SUMEETINDS's shape) still oscillates at each
  re-send inside NSE's window; W-R2 puts it back in the same transaction.
- **W-R2. The 07:30 `corporate_actions_sync` ends with `link_instruments()`**,
  in the same transaction (I-1). A new arrival filed under a predecessor's
  ISIN is on the listing its holders hold before 08:45, whether or not 08:00
  runs. The detail gains `relinked=N`, now only new work rather than the
  daily ~21 re-sends. *Cost if wrong:* the 07:30 job now also loads the
  session calendar (one `GROUP BY` over `candles_daily`, as the 08:00 job
  does) and runs passes 2 and 3; an error there fails the 07:30 job and rolls
  back that morning's upserts, which the 08:00 link and the next morning's
  overlapping window recover.
- **W-R3. The 08:45 sweep never stamps an action linked to a superseded
  listing and dated strictly after its switch** (I-1, defence in depth).
  `_misfiled_after_switch` asks `successor_of(instrument, on=ex_date - 1 day)`:
  an `active` succession effective strictly before the ex-date. The action is
  logged and left unstamped; the next sweep after pass 2 re-links it applies
  it. A split dated the switch itself stays the predecessor's in-window action
  and is swept as before (the `on=ex_date` mutation fails five tests). *Cost
  if wrong:* an action pass 2 cannot place waits, logged daily, instead of
  being stamped with no recipient; measured 2026-12-09: 0 such rows are due.
- **W-R4. Inside a switch window one action counts per (kind, factor,
  ex-date) across the two listings** (I-2). `plan_switch` drops a successor
  copy the predecessor's side carries (and a repeat on the successor); the
  sweep has already applied the predecessor's copy. `research/pit.py`'s
  `_price_factors` applies the same rule through a new
  `CorporateActionsService.price_factor_actions`, so research and the engine
  still value a chain identically. The kind is in the key: a same-day split
  on one listing and bonus on the other are two events and both apply
  (witnessed, 400 @ 312.6625). *Cost if wrong:* two genuinely different
  actions of one kind, factor and ex-date, one per listing, inside one switch
  window, would be counted once. Measured by the review: 0 of 448 switches
  have in-window actions on both sides. Outside the window both copies still
  apply in both readers (T4-R20, unchanged).
- **W-R5. A late follower dividend is credited on the quantity held at its
  ex-date** (I-3). `before.qty` is taken back through every factor-bearing
  action on the predecessor this portfolio was applied at or before its
  migration and that went ex on or after the dividend's ex-date (the same day
  too: the sweep pays a dividend before a same-day split, so it was declared
  on the pre-split count), latest first, at 8 places half-up. The sabotage
  round found both conditions unwitnessed and the first version's strict
  `>` wrong (₹5,000.00 for ₹1,000.00 on a same-day split); `8a12e76` fixed it
  and added both witnesses. *Cost if wrong:* a ten-place factor (1/3) leaves
  a 1e-8 share residue, absorbed by the ledger's paise; an "orders only"
  application (no shares held at the split) would still be taken back; a
  late follower split dated before the dividend and applied in the same
  sweep is not in `before.qty`, so that dividend is under-credited (deferred
  note).
- **W-R6. Task 5's measurement script is committed** as
  `backend/scripts/successions_exit_measure.py` (D-4), with a docstring for
  its usage, safety and what it measures; phases.md points to it. *Cost if
  wrong:* it reaches into `backtest`'s private `_Simulation`, `_bars` and
  `_last_close`, and `mypy` does not cover `scripts/`, so a refactor there
  breaks it silently; it was import-checked, not re-run, in this wave.
- **W-R7. The M2e corporate-actions Playwright spec deletes what it created**
  (its two `corporate_actions` rows by its unique marker, and its own
  portfolio, everything else cascading), and the 23 accumulated
  `Bonus 1:1 (e2e-…)` RELIANCE rows were deleted from `paperbull_e2e` (never
  `paperbull`; the database confirmed from `playwright.config.ts`, the delete
  guarded on `current_database()` and an exact count of 23, 1,053
  applications cascading). Two consecutive runs then passed 9/9 and left no
  new e2e row. *Cost if wrong / residue:* 61 older e2e portfolios still hold
  RELIANCE with no fills, scaled by the old bonuses (the largest at
  838,860,800 shares after this wave's two runs), and each run's bonus
  doubles them again during its sweep before the teardown deletes it. In
  about four more runs the largest exceeds `holdings.qty`'s
  `NUMERIC(18,8)`; that portfolio's application then fails with a logged
  warning, which the sweep catches and the spec does not assert. 23 old
  INFY e2e dividend rows remain, stamped and inert. Dropping `paperbull_e2e`
  once (the web server recreates it) clears both; that is the owner's call.
