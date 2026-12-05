# ISIN successions — rulings

> Written incrementally as each task closes; the ledger is git-ignored. The
> plan's own rulings live in `docs/superpowers/plans/2026-12-05-isin-successions.md`.

## Why this milestone exists

A face-value split usually gives an NSE company a new ISIN, and `instruments`
is keyed by ISIN, so each split cuts a price series in two: 420 pairs, e.g.
HDFCBANK `INE040A01026` ending 2019-09-19 and `INE040A01034` starting the next
day. A held name then freezes at its pre-split close. In M3c's multi-year
backtests, frozen value was 59–75 % of final equity, and the live engine has
the same defect. The owner chose to ship the repair as its own milestone
before M3e (2026-12-05).

## Task 1 — successions, migration 0022, the reviewed file, the dry run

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
  two-decimal face values divide to 0.09998.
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
