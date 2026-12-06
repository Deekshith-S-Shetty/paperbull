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
- **A gap found, not fixed: the aliveness guard's own witness.** Removing
  only the "dead" check in T2-R5's third arm (leaving the issuer-prefix
  check) fired no test. No fixture builds a *live*, same-issuer-prefix,
  non-chain instrument — the shape that guard alone defends against. Not
  engineered around; recorded for whoever next touches this arm.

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
