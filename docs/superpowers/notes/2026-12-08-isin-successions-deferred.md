# ISIN successions — deferred items

This milestone repaired the frozen-holding defect (§3.4/§4.5) that cut a
company's price history at every ISIN change: 450 successions stored, 2,933
ETF/SME corporate-action rows ingested, 1,568 actions re-linked, both live
flags on since 2026-12-08 06:53 IST. The decisions it took against its own
plan, and what each costs if wrong, are in
`docs/superpowers/notes/2026-12-05-isin-successions-rulings.md` — written
during execution, not duplicated here. This file is for *unfinished* work
and accepted residue, each with a blocker and an owner. An item with no
owner is how it survives forever.

---

## Mergers and demergers with no successor

**Blocker:** §3.4 has no concept of a demerger or a merger into an unrelated
issuer; `instrument_successions` models only a one-to-one listing change
within the same issuer (S-A requires the same symbol or issuer). A merger
target is a different company's ISIN, which the rule correctly refuses.
**Owner:** a §3.4 follow-on that models demergers and mergers in
`corporate_actions` (S-I).

**Residue, measured (Task 5, read-only, 2026-12-07):**

| name | last bar | held by | class |
|---|---|---|---|
| JSLHISAR `INE455T01018` | 2023-03-08 | `clenow_momentum` (2.63 % of final equity, all three windows) | apparent amalgamation into JSL (a different issuer); no `corporate_actions` record beyond AGMs, **not verified against an NSE record** |
| GSKCONS `INE264A01014` | 2020-04-15 | `midcap150_mom50`, `lowvol50` (0.3–0.4 %, 2016/2018 windows) | merger into HUL |
| HDFC `INE001A01036` | 2023-07-12 | `lowvol50` (1.18 %, all windows) | merger into HDFCBANK |
| JBCHEPHARM `INE572A01036` | 2026-07-16 | `lowvol50` (1.90–1.94 %, all windows) | left the equity master with no successor listing; by the implementer's reading, the Torrent merger — **not verified against an NSE record**. (Its 2023 split succession, 3830 → 4551, *is* stored and followed; this is a later, separate event with no successor row at all) |

**The 4 demergers inside the R10(b) exemption pass** (the gate's
`prev_close`-continuity exemption cannot distinguish a demerger from a real
price move; T5-R4):

| name | day | move | NSE record |
|---|---|---|---|
| BSOFT (KPIT) | 2019-01-24 | −40.48 % | "Composite Scheme Of Arrangement" |
| ABREL (Century Textiles) | 2019-10-11 | −55.36 % | "Demerger" |
| SUVEN | 2020-01-21 | −94.71 % | "Demerger" |
| RAYMOND | 2024-07-11 | −36.59 % | "Demerger" (all three measurement windows) |

**Cost today:** each merged or delisted name books its last adjusted close
as a permanent frozen position (0.3–2.6 % of an entrant's final equity); each
demerger books the spun-off value as a loss, understating `midcap150_mom50`
real CAGR by an unmeasured amount until §3.4 models it. **Recommended
refinement for a later gate** (T5-R4): exempt a one-day move only when
`prev_close` is continuous **and** no `other`-kind action exists on that
symbol that day — otherwise report it as a demerger, the same treatment R10
already gives a merger.

---

## The demotion link re-check (T5-R6 / T3b-R4)

**Blocker:** `store`'s reconciliation (`_decide`) can move an `active`
succession to `needs_factor` (a "demotion") when the scan no longer
reproduces it as it was stored — for example if a reviewed entry is later
removed from `successions_reviewed.yaml`, or a factor's sanity check starts
failing against a newly-ingested action. T3b-R4 stopped a re-send from NSE
clearing a non-exact corporate-action link to NULL, which is exactly what
protects a reviewed write from being undone by the next morning's sync —
but it also means nothing re-derives a link once the succession that
justified it is demoted. (This item first called every non-exact link
**permanent**. That was false, and the whole-branch review's I-1 showed
why: a re-send *with* an exact match still replaced the link, so the 1,548
pass-2 links on actions filed under a predecessor's own ISIN were reset
every morning until the fix wave's W-R1. Since W-R1 a re-send keeps a chain
link against an exact match to an `active` predecessor. After a demotion
that predecessor is no longer `active`, so a re-send inside NSE's window
would restore the exact link; a link outside the window stays.) Building the re-check (reset
the demoted succession's members' non-exact links to `NULL` in `store`, so
the next `link_instruments` pass re-derives them) was explicitly out of
scope for Task 4 and Task 5 (T4-R10, T5-R6).

**Measured, 2026-12-07:** this milestone's own write demoted nothing (450
inserts, 0 changes), so the hole is latent, not live.

**Owner:** whoever next touches `successions.store`, before a reviewed entry
is ever edited or removed from the file. **Cost if wrong:** a succession
demoted after Task 2's pass 2 (or Task 3b's pass 3) has already linked
actions through it leaves those links in place, pointing at a chain that is
no longer accepted — a dividend or split could reach a holding through a
succession the system itself now disclaims.

---

## JSLL and GICL: `needs_factor`, unsourced

**Blocker:** both switches jump at the border (JSLL 0.2044, GICL 0.2648)
with no NSE record found to explain the ratio, across four external
requests (NSE SME 2023-01→2026-09, NSE MF 2019-12→2026-09, and NSE equities
by symbol for both). JSLL moved from the SME board to the main board at its
switch; GICL's SME → main-board record search also came up empty. The dry
run's proposals (0.2, 0.25) are unreviewed snaps to a standard ratio, never
promoted to a stored factor.

**Current state (verified 2026-12-07 write):** both stay `needs_factor`,
`active auto 404 / active manual 44 / needs_factor auto 2`. Neither is
stitched by research nor applied by the engine (S-B).

**Owner:** whoever can source JSLL's and GICL's switch-day record (a
different NSE archive, a company filing, or a BSE cross-reference — NSE's
own feeds were exhausted). **Cost if wrong:** both are small single-listing
names; no M3c entrant holds either, so the cost today is zero coverage, not
a live defect. The risk is a future entrant or user holding one through its
(already-passed) switch and finding it permanently unadjusted.

---

## KAUSHALYA and VERTOZ: gaps over 5 sessions

**Blocker:** both are genuine consolidations with sourced factors —
KAUSHALYA 100 ("From Rs 10 To Rs 1000", `exDate "-"`), VERTOZ 10 (covered by
consolidation record #30398) — but the reviewed file's maximum gap
(`MAX_REVIEWED_GAP = 5` sessions, RULING 3) is a deliberate ceiling on how
much unobserved market move a reviewed entry may paper over. KAUSHALYA's
gap is 15 sessions; VERTOZ's is 12. Both stay on the review list, not
`needs_factor` (the rule never accepted either pair in the first place, so
there is no `instrument_successions` row to promote).

**Owner:** whoever decides whether `MAX_REVIEWED_GAP` should be widened for
a specifically-sourced consolidation, or whether these two should be
accepted by a special-cased manual entry outside the gap rule. **Cost if
wrong:** widening the ceiling admits more unobserved market move into every
future reviewed entry, not just these two; leaving it as is means KAUSHALYA
and VERTOZ stay unrepaired indefinitely.

---

## The review-list pairs: likely-false and unclear

**Blocker:** these never passed any auto or reviewed-file acceptance; they
are listed in the dry run for a human to judge, and Task 1 explicitly left
them out rather than guess.

**Likely-false** (crossed siblings of an already-accepted pair, or a
reset identity event):
- #8 UTISXN50→BANKBETA, #11 UTIBANKETF→SNXT50BETA, #19 ICICIBANKN→ITIETF,
  #22 ICICITECH→BANKIETF — each the crossed sibling of a true pair already
  accepted (RULING 2), so these four are consumed and off the list, not a
  live gap;
- #36 DSKULKARNI — NSE reset `prev_close` to 1.00 on an insolvency; a
  resumption of trading, not a succession.

**Unclear** (adjacency gaps this task did not attempt to classify):
SHEKHAWATI, SUMEETINDS, EASTSILK, BURNPUR, MBECL, MELSTAR — each a same-ISIN,
large-ratio, large-gap re-listing (ratios from 9.8 to 77.6, gaps from
roughly 180 to 440 calendar days). SUMEETINDS's *own* older listing (id
4051) is independently known to be the same issuer (its corporate actions
are correctly relinked by Task 2's issuer-prefix guard, T2-R5), which
suggests at least this one is a real continuation through a long
suspension, not a reused symbol.

**Owner:** whoever next reviews `successions_reviewed.yaml` against a
primary source for each (NSE circulars, BSE cross-reference, or the
company's own filings) can decide pair by pair. **Cost if wrong:** each
stays an unrepaired frozen-position risk only for a future holder of that
specific small-cap or SME name; none is held by any M3c entrant today.

---

## The TOUCHWOOD and KKVAPOW parser gaps, and four combined-subject equities

**Blocker:** `corporate_actions/parser.py`'s bonus pattern reads integer
ratios only, and its split/bonus patterns do not compose when NSE's subject
line states two actions in one string.

- **TOUCHWOOD**, SME record 306225, ex 2019-08-22, subject "BONUS 1.5:1" —
  the half-integer ratio is not matched by `_BONUS`, so the record is stored
  as `kind = 'other'` and research reads an unadjusted bonus-day jump.
- **KKVAPOW**, SME record 281365, ex 2018-07-19, subject "BONUS
  1:4/DIVIDEND- RE 1 PER SHARE" — the bonus is read, and the dividend
  component is silently dropped.
- **Four equity subjects combining a bonus and a split in one string**
  ("Bonus 1:5/Face Value Split ... From Rs 10/- To Rs 2/-"): BEARDSELL
  (2017), HINDCOMPOS (2017), AVANTIFEED (2018), SUNILHITEC (2016) — each
  stored as a bonus only, so the split's factor is lost from the combined
  record.

**Owner:** whoever next touches `parser.py`. **Correcting a stored factor
has M2e's replay hazard** (`upsert_from_nse`): a factor change on an action
already applied to a live holding does not retroactively fix that holding,
so this is safest to do before any of these six names is ever held across
its action, not after. **Cost if wrong:** each can surface as an unadjusted
jump in a future backtest or a live holding's history; none has surfaced in
this milestone's measured entrants.

---

## A consolidation applied by the ordinary sweep still leaves a fraction (T4-R17)

**Blocker:** T4-R17 built cash-in-lieu only for the **migration's** path (a
succession's reviewed factor above 1, applied once at the switch). The
ordinary M2e corporate-action sweep (`apply_to_portfolio`, for a split or
bonus linked directly to a held instrument, no succession involved) still
leaves an 8-decimal-place fractional residue on a consolidation-shaped
factor, exactly as it did before this milestone.

**Owner:** whoever next touches `apply_to_portfolio` (M2e's own module).
**Cost if wrong:** a holder through an *ordinary* consolidation (not a
succession) ends with a fractional share stored to 8dp rather than cash in
lieu — a representation artefact, not a lost entitlement, but inconsistent
with how the migration now handles the same shape.

---

## Stuck-action blocking (T4-R3 / T4-R18)

**Blocker:** a succession whose predecessor carries a permanently-failing
corporate action (for example, one with contradictory data that `apply()`
rejects every run) blocks that migration forever, by design (T4-R3), and —
since T4-R18 — blocks only the successor's actions for the holders still
stuck on the predecessor, visible as a `waiting=N on=<ids>` job detail and
an amber System Status badge. No automatic repair exists; a human must fix
the stuck action's row.

**Owner:** whoever is on call when the badge first lights up outside a
fixture. **Cost if wrong:** until repaired, the stuck holder cannot sell the
frozen predecessor listing (§4.5: "not sellable"), and every successor
action involving that predecessor's other holders is re-offered, as a
no-op, at every sweep until the block clears.

---

## The Postgres OOM incident — lesson, not a defect

**What happened (2026-12-05 09:46:44 UTC, Task 1 development):** a
development dry-run query sent a 918-pair `(instrument_id, trade_date) IN
(...)` row-value list to `candles_daily`, a TimescaleDB hypertable. Postgres
was OOM-killed (container cap 1.92 GiB) and restarted in 0.24 s. No data was
lost (the transaction was `READ ONLY`); the live worker, API and beat
reconnected via `pool_pre_ping`; the streamer logged one failed poll and
retried. It was a Saturday with the market closed.

**Fix, shipped in Task 1's own commit:** the query now does one primary-key
point lookup per bar (`EXPLAIN` confirms an index scan on
`candles_daily`'s primary key), and every later task's session-calendar
reads load the whole table once with a `GROUP BY trade_date`, never a
literal list keyed by date.

**Owner: every future session touching `candles_daily`.** This is not
unfinished work — it is a standing operational rule, already written into
`dispatch-common.md` and `review-common.md` for this milestone. It belongs
in `constraints.md` (done, this task) so it outlives this milestone's own
ledger. **Cost if forgotten:** a repeat OOM kill, with the same 0.24 s
blast radius today, but no guarantee a future query lands on a quiet
Saturday.

---

## The Upstox access token printed in a review transcript — rotate

**What happened (Task 2, first review round):** a review step printed the
worker container's environment, including the live Upstox access token,
into its own tool output. It was not written to any committed file, any
report, or any artifact this milestone publishes — but it did appear in a
session transcript outside version control.

**Owner: the owner (deekshithshetty698@gmail.com) — rotate the Upstox
access token.** This was flagged at the time (Task 2's report, and the
rulings log) and is repeated here because a token rotation is the kind of
action that is easy to mean to do and never get to. **Blocker:** none —
this is an action for the owner's Upstox developer console, not a code
change. The "never print environment or settings" rule this incident
produced is now in `constraints.md` (done, this task) and in every
dispatch for this milestone, so the structural cause is closed; the
specific token is the residue that closure does not retroactively fix.
**Cost if wrong:** the token, if unrotated, remains valid and was visible
to at least one more surface than intended.

---

## Breadth is not re-stitched (S-H)

**Blocker:** re-linking a corporate action (Task 2's pass 2, Task 3b's pass
3) changes which factors `market_data/breadth.py` reads for a chain, and a
newly-admitted successor restarts its own 200-session eligibility window.
Breadth's stored `breadth:*` rows are M3b's point-in-time record (RULING
13): a value, once written, is never rewritten by a later recompute. This
milestone neither recomputes historical breadth rows nor makes
`breadth.py` chain-aware.

**Owner:** whoever next refits the Market Mood Score (M3b's own deferred
note already names this owner for an unrelated reason). **Cost if wrong:**
tonight's breadth can differ slightly from a fresh recompute, for any
instrument whose actions were re-linked within the last 200 sessions.
Breadth carries no weight in the Market Mood Score today (M3b's finding:
every fold weights VIX alone), so the practical cost today is zero; it
activates only once breadth ever earns a non-zero weight.

---

## ETF `listing_date` NULL (pre-existing, M3c-deferred, unchanged)

**Blocker:** unchanged from `2026-11-24-m3c-deferred.md`. This milestone's
own fix (T3-R8) works around the *symptom* this gap causes for a successor
— a successor is now admitted to the universe from its `effective_date`
regardless of a stale or NULL `listing_date` — but the underlying gap (ETF
`listing_date` is NULL in `instruments` generally) is untouched.

**Owner:** unchanged from M3c's deferred note. **Cost if wrong:** unchanged;
T3-R8 removes the one cost this milestone's own chains introduced
(a trading successor excluded from the universe because its metadata said
it had not listed yet).

---

## The index-candle calendar leak — measured inert

**Blocker:** none; this is a structural trap the rule defends against, not
unfinished work, kept here as the measurement the plan's Task 6 asked for.

The plan's own trap (Pre-flight, and T1-R14's adjacency clause): *"Two
NIFTY 50 index candles exist in `candles_daily`. Build the calendar from
`nse_equity` candles only, or a future index-only day becomes a session."*
Every adjacency and session-calendar read in this milestone (`successions.py`,
the linker's `_session_calendar`, research's chain reads) filters
`asset_class = 'nse_equity'` before building its calendar. Measured
read-only, 2026-12-08 (`SET TRANSACTION READ ONLY`, rolled back):

```sql
SELECT i.id, i.symbol, i.asset_class, count(*) AS candle_rows,
       min(c.trade_date), max(c.trade_date)
FROM candles_daily c JOIN instruments i ON i.id = c.instrument_id
WHERE i.asset_class != 'nse_equity'
GROUP BY 1, 2, 3;
-- id 3559, NIFTY 50, nse_index, 2 rows: 2026-10-19 and 2026-10-23

WITH idx_days AS (
  SELECT DISTINCT c.trade_date FROM candles_daily c
  JOIN instruments i ON i.id = c.instrument_id WHERE i.asset_class != 'nse_equity'
),
eq_days AS (
  SELECT DISTINCT c.trade_date FROM candles_daily c
  JOIN instruments i ON i.id = c.instrument_id WHERE i.asset_class = 'nse_equity'
)
SELECT (SELECT count(*) FROM eq_days) AS eq_days_count,
       (SELECT count(*) FROM idx_days) AS idx_days_count,
       (SELECT count(*) FROM idx_days d
        WHERE NOT EXISTS (SELECT 1 FROM eq_days e WHERE e.trade_date = d.trade_date)) AS idx_only_days;
-- eq_days_count 2476, idx_days_count 2, idx_only_days 0
```

**Measured inert:** both of the index's 2 candle dates already carry an
`nse_equity` row, so today the leak changes nothing — building a calendar
from every asset class versus from `nse_equity` alone yields the same set
of session dates. (The brief's figure of "2,474" is an earlier count from a
few trading days before this measurement; the project's own rule is to
re-measure rather than trust a quoted figure, and this file's number is
dated 2026-12-08.) **Owner:** nobody; re-measure if `candles_daily` ever
grows index rows on a day with no equity bar (a market holiday observed
only by the index feed, or a data error), which is exactly the day the
`nse_equity`-only filter exists to defend against.

---

## Other residue the task reports name, with no separate owner needed

- **T2-R7 (deferred, M-2).** An action filed under an unknown ISIN, with
  `ex_date` inside a *reviewed* entry's no-trade gap (RULING 3), stays
  unlinked: pass 2's "bar on the session before `ex_date`" test cannot see
  a session where neither listing traded by construction. No real instance
  exists today (every RULING-3 entry's covering action is already linked
  some other way). **Owner:** whoever next extends pass 2's coverage
  window to the succession's own `(old.last, new.first]` range instead of
  a bar-on-previous-session test — which touches `scan`'s coverage
  semantics, not only the linker.
- **A position partly bought before an action's ex-date is scaled whole**
  (pre-existing M2e limitation, re-confirmed by Task 3b's apply-path
  safety check; unchanged by this milestone). **Owner:** M2e's own deferred
  note already carries this; not duplicated as a new item.
- **A holder who sold part of a migrated holding between an action's
  ex-date and the switch is under-credited** on a late-linked predecessor
  dividend (T4-R14's cost: ₹420.00 of ₹700.00 owed in the review's probe).
  This is M2e's existing current-quantity limitation on the late
  corporate-action path, not a regression this milestone introduced.
  **Owner:** whoever next revisits the late-path's quantity basis
  (M2e's module), the same limitation named in its own deferred note.
  *The other direction is fixed* (fix wave W-R5, the whole-branch review's
  I-3): a late dividend dated before a split the sweep applied on the old
  listing was credited on the post-split quantity (₹5,000.00 for ₹1,000.00
  owed); it is now taken back through that split. What W-R5 does not reach:
  a late split or bonus on the old listing dated **before** the dividend
  and applied as a follower in the same sweep is not in `before.qty`, so the
  dividend is credited on fewer shares than were held. Same owner.
- **An action held back by the 08:45 guard waits for pass 2** (fix wave
  W-R3). An action linked to a superseded listing and dated after its
  switch is never stamped by the sweep; it is logged daily
  (`... linked to superseded listing ... leaving it unstamped`) until pass 2
  re-links it. If pass 2 cannot place it (no chain member traded on the
  session before its ex-date), it waits until a human links it. Measured
  read-only on 2026-12-09: 7 actions are linked to an `active` predecessor
  with an ex-date after its switch, all already stamped by the 2026-12-08
  historical sweep (0 holders then); 0 are due and unstamped. **Owner:** whoever is on call
  when that log line first appears.

## From the whole-branch re-review (2026-12-09), non-blocking

Each has a named owner: whoever next touches `corporate_actions/service.py` or the 08:45 job.

- **The 08:45 held-back count is not in the job detail.** An action linked to a
  superseded listing after its switch is left unstamped (W-R3), so it can stay
  that way if no listing in its chain traded the session before its ex-date.
  Each sweep costs one lookup and a worker-log warning. The only visible sign
  is `waiting=N`, and only if it also blocks a migration. Add `held_back=N` to
  the detail.
- **The upsert guard (W-R1) checks "some chain", not "the matched listing's
  own chain".** Measured: all 3,467 affected actions link within their own
  chain, and none crosses chains. Tighten the guard anyway.
- **The 7 actions** the W-R3 docs attribute to the 2026-12-08 sweep were in
  fact stamped on 2026-11-26 at 15:10 IST.
- **`paperbull_e2e` holds 61 old test portfolios with doubling RELIANCE
  positions.** The largest is 1,677,721,600 shares and will overflow its
  column in about 3 more Playwright runs. Dropping `paperbull_e2e` once
  clears it, and Playwright recreates it. The owner decides.
