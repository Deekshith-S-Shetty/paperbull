# M2e deferred items

§3.4's two corporate-action rows had been ingested since M1 and never
applied to a portfolio -- before this branch,
`grep -rn "corporate_action" backend/src/paperbull/trading/` returned
nothing. This milestone is the applier: `adjust()`'s arithmetic, the
per-portfolio application and its once-only gate, the 08:45 IST sweep, and
the order-cancellation notification.

Every item below was carried forward from
`.superpowers/sdd/2026-10-30-m2e-corporate-actions/carried-for-deferred-note.md`
-- the working file ten tasks wrote into across the milestone -- and
**re-verified against the code at `116d499`** (this branch's HEAD entering
Task 10) **before being written here**, not copied forward blind. That file's
own header asked for exactly this, because some entries were written
mid-execution and a later task closed what an earlier one had recorded.
**Two were closed** by the time of this check, both already struck inline in
the carried file by the tasks that closed them and confirmed again here by
reading the code directly rather than trusting the strikethrough; both are
listed under "Closed before this note" below rather than silently dropped,
because a reader who finds an item missing cannot tell whether it was closed
or forgotten.

**Updated 2026-11-02 by the branch's single fix wave**, after the
whole-branch review. Three findings were fixed and are struck through under
"Closed by the fix wave"; three new residues the fixes deliberately leave
behind are under "Still open" (two in precision, one in documentation /
schema hazards); and §3.4's table above, which said "Implemented." with no
caveat for both portfolio rows, now says what is actually true of the
late-application path. Everything else in this file still reads against
`116d499` and was not re-verified by the fix wave.

Matches the shape of `2026-10-17-m2d-deferred.md`. This is for *unfinished*
work; the decisions this milestone actually took, and why, are in
`docs/superpowers/notes/2026-10-30-m2e-rulings.md`, written during execution
rather than at the close because the live ledger this note was carried in is
deleted with the rest of the worktree -- not duplicated here.

---

## The item the owner most needs to see

**After a split or bonus, a user sees a changed position with nothing on
screen explaining why.** The Orders half of §3.4's notification shipped --
a pending limit order the engine cancelled renders "This order was cancelled
because of a corporate action," distinct from a trader's own cancel. The
Holdings half did not: a user who held 100 shares and now holds 200 (or
whose average cost silently halved) sees the new figures with no badge, no
note, nothing distinguishing "the engine adjusted this" from "you are
misremembering what you bought." This is a **visible** gap, not an
internal one.

**Verified, not assumed.** No endpoint in this codebase exposes a corporate
action at all -- `grep` over `api/`, `trading/routes.py` and the market-data
routes returns nothing for `corporate_action` outside the engine and its
tests -- and `HoldingOut` (`trading/routes.py`) carries no application data.
Confirmed again at `116d499`: the fact pattern is unchanged by Task 10.
Everything a follow-up needs is already in the database, per portfolio:
`corporate_action_applications (corporate_action_id, portfolio_id,
applied_at)` joined to `corporate_actions (kind, subject, ex_date,
price_factor)`.

**Why it is deferred rather than built.** It needs a new server read path,
which is a different review surface from a screens task, and §3.4's table
itself requires the *effects* (shipped) plus the cancellation notification
(shipped), not a holdings explanation. **It must not be faked client-side**
-- inferring "this must have been a bonus" from a quantity that is not a
round multiple of what was bought is money arithmetic in TypeScript wearing
a disguise, and guessing besides, which the project's own constraints
forbid (no money arithmetic that is stored or sent may be computed in the
browser; this would be worse, since it would be *displayed* as fact on the
strength of a guess).

**The precedent for how is already in this codebase.** `HoldingOut` carries
a suspended/delisted field for exactly this reason, and its own comment
states the principle: *"Without this field the browser cannot say **why**,
so a user finds out by trying to sell."* The same shape applies here.

**What a follow-up needs to return, precise enough to implement from:**

- On `HoldingOut`, a list of the actions applied to **this** portfolio and
  **this** instrument -- not instrument-wide, because the whole point of
  `corporate_action_applications` is that application is per portfolio and a
  global stamp was measured false mid-sweep (see "Closed before this note"
  below).
- Per entry: `kind` (`split` / `bonus` / `dividend`), `subject` (the NSE
  string, e.g. `"Bonus 1:1"`, already human-readable and avoiding a client
  that derives a ratio), `ex_date`, and the `applied_at` from the
  *application* row -- **not** `price_factor`, which is the reciprocal of
  §3.4's own ratio (see below) and would invite a client-side inversion bug
  the moment someone tried to show it as a multiplier.
- Ordered by `applied_at`, because the order is load-bearing for a reader
  the same way it is for §4.7's replay: "buy then split" and "split then
  buy" are different positions.
- Scope the query the way the applier does, so the screen cannot over-claim
  coverage a sweep never gave it.
- A dividend belongs in the list too: it explains a `cash_ledger` credit the
  user did not make, and the ledger row already carries
  `ref_type="corporate_action"` to tie the two together.

---

## The one fact that would make a reimplementation of any of the above wrong

`corporate_actions.price_factor` is the **reciprocal** of §3.4's ratio. The
stored column is the factor the *price* is multiplied by: a `Bonus 1:1`
stores `0.5` and **doubles** a position; a `Bonus 2:1` stores `1/3` and
**triples** it; a ₹10→₹2 split stores `0.2` and multiplies by five.
`holdings.qty` divides by the stored factor; `avg_cost`, `stop_loss` and
`target` multiply by it. Implementing §3.4's wording literally against the
stored column inverts all four fields -- see
`trading/corporate_actions.py`'s module docstring and
`docs/superpowers/notes/2026-10-30-m2e-rulings.md` for the full derivation.

---

## §3.4 and §4.7, walked against the code at `116d499`

### §3.4 -- Corporate actions

| Row | Status |
|---|---|
| Split / bonus: qty × r; avg cost, stop-loss, target ÷ r; pending limit orders cancelled with a notification | **Implemented, with one residue below.** `adjust()` + `apply_to_portfolio` (`trading/corporate_actions.py`); the cancellation notification is `Order.cancel_reason` (migration `0020`) rendered via `cancelReasonLabel` (`frontend/src/lib/orderCopy.ts`). The cancellation reaches a portfolio holding **no** shares in the instrument as of the 2026-11-02 fix wave (F1) -- it did not before, which is the commonest shape of pending limit order there is; see "Closed by the fix wave" below. Scope note, not a gap: only a *limit* order placed **at or before** the application's own recorded time is cancelled -- a market order fills at the already-adjusted open, and a limit order placed afterward was never mispriced. Residue: **a portfolio whose whole position post-dates a late action's ex-date keeps its stale pending limit order** (see "Still open -- precision"). |
| Dividend: cash credit = amount per share × qty held at ex-date, ledger entry `dividend` | **Implemented, with one residue below.** `_credit_dividend` (`trading/corporate_actions.py`); `LedgerType.DIVIDEND` has existed since M2a with no writer until this milestone. "Qty held at ex-date" is the *current* qty, which the 08:45 schedule makes true for an action applied on its own ex-date and which the fix wave's ex-date fence (F2) makes safe for one applied late. Residue: **a position topped up after a late action's ex-date is credited on the whole of it**, not on the part held at the ex-date (see "Still open -- precision"). |
| Price history: raw candles never modified; adjustment factors derived from `corporate_actions`; charts and models read the adjusted view | **Implemented, pre-existing.** `market_data/candles/queries.py::apply_price_factors`, called from `load_candles`, which `market_data/routes.py`'s chart endpoint calls with `adjusted=` -- not built by this milestone, confirmed still wired at `116d499`. "Models" (§5) do not exist yet, so that half of the clause is moot until §5 lands. |
| "Applied once, tracked by `applied_at`" (the section header) | **Implemented**, by `corporate_action_applications` (migration `0019`) rather than by `corporate_actions.applied_at` alone -- see the rulings log for why a single global stamp cannot be the gate. Proven by a two-session probe (`test_a_second_portfolio_is_not_blocked_by_the_first_portfolios_application`, `test_the_record_outlives_the_commit_the_cancellation_forces`). |

Every §3.4 row is implemented. The residuals below are about **precision,
observability and schema guardrails** around that implementation, not an
unbuilt requirement -- **with the two exceptions the 2026-11-02 fix wave
added to the "precision" list**, both of which are genuine (small) departures
from the table above on the late-application path and are written out there
rather than left inside the word "Implemented".

**This section read "Implemented." with no caveat for both portfolio rows
until the fix wave.** That was wrong in one of the two cases outright: §3.4
row 1's cancellation never reached a portfolio holding no shares in the
instrument, which is how a position is opened and therefore the ordinary
shape of a pending limit order. Recorded here as well as below, because a
status table that over-claims is worse than a missing deferred item: the
item at least invites a reader to look.

### §4.7 -- Invariants

| # | Invariant | Status |
|---|---|---|
| 1 | Cash never negative | **Unaffected.** M2e's two cash-moving effects (a dividend credit, a cancellation's reservation release) only ever add cash; the property suite's existing cash guards still run with M2e's actions among the generated sequence (reach counted, not merely assumed, in the rulings log). |
| 2 | Holding qty = Σ buy − Σ sell fill qty, **adjusted for corporate actions** | **Closed by this milestone.** Previously the true invariant was the *unadjusted* form (`market_data/corporate_actions/service.py` touched no `Holding` at all) -- recorded as open in M2d's deferred note and struck there by this note's Step 2. Now a time-ordered fold of fills and applied actions, reading `corporate_action_applications` per portfolio (`tests/trading/test_invariants.py`). |
| 3 | Ledger sums to derived cash balance | **Unaffected**, by construction: both of M2e's cash effects are ordinary `ledger.append` calls; cash is never stored. |
| 4 | No order filled twice; no holding closed twice | **Unaffected.** M2e cancels orders (never fills one) and scales holdings (never closes one). The milestone's own new, analogous invariant -- an *action* cannot apply twice -- is a different guarantee, proven separately (see the table above). |

No §3.4 or §4.7 requirement is unimplemented and unrecorded. Per the Task
10 brief's own gate: silence would be a failure; there is none to report.

---

## Carried items, verified against the code at `116d499`

### Closed by the fix wave (2026-11-02, after the whole-branch review)

Three findings from the whole-branch review of this milestone were fixed
after this note was first written; they are listed here because this file is
where a reader will look for the state of §3.4, and the table above now
depends on them.

- ~~**§3.4 row 1's cancellation never reached a portfolio holding no shares
  in the instrument.**~~ **Fixed (review F1, the branch's one blocker).**
  `_candidate_portfolios` selected `holdings.instrument_id = :id` only, and
  `holdings` rows are written by `fills.py` alone -- a *pending* order
  creates none -- so a pending limit **buy** on a stock the portfolio did not
  yet hold was never visited, which is the commonest pending limit order
  there is because it is how a position is opened. Reproduced: `claimed=1`,
  the order-only portfolio's order still `pending`, the holder's `cancelled`,
  and `applied_at` **stamped** -- permanent, since `due` filters `applied_at
  IS NULL`. GTC orders live 30 days, so they survive overnight to meet the
  08:45 sweep. The selection now unions in portfolios with a `PENDING`
  `LIMIT` order on the instrument, for factor-bearing actions only (a
  dividend cancels nothing), with `kind = user` and Ruling 19's archived
  behaviour built once and spread into both arms.
- ~~**A retry widened the candidate set and scaled a portfolio that bought
  after the ex-date.**~~ **Fixed (review F2).** `due` selects `ex_date <=
  today` and the candidate set is recomputed every sweep, so a portfolio that
  opened a position between the ex-date and a retry became a candidate.
  Reproduced: a buyer who opened on 09-29 against an `ex_date` of 09-28 went
  `100.00000000/1250.0000` to `200.00000000/625.0000`. A third selection
  stage, live only when `ex_date < today`, now drops candidates whose fills
  since the ex-date boundary already account for everything they hold
  (`_opened_after_the_ex_date`). Also in that family: `due` orders factorless
  rows first within an ex-date, so a dividend sharing its ex-date with a
  bonus is credited ₹1,250 on the quantity it was declared against rather
  than ₹2,500 on the doubled one.

  **The `<` in `ex_date < today` is a decision, not an oversight — do not
  "fix" it to `<=` without reading this.** The final re-review measured the
  wider form as free (427 trading and worker tests green) and a provable
  no-op on the scheduled path: the sweep runs at 08:45 IST, the market opens
  at 09:15, so no fill can exist at or after 00:00 IST of the ex-date when
  the fence is evaluated, and no genuine holder can be falsely excluded
  because holding at the ex-date makes the signed-fills condition false. The
  only thing `<=` would close is a hole reachable by an **off-schedule or
  manual** sweep after the open — which nothing in `src/` does, the 08:45
  beat entry being the function's only caller.
  **The owner was asked at merge and chose to keep `<`**, on the grounds that
  it is what was reviewed end to end and the hole needs a caller that does
  not exist. Note the choice is currently **unasserted by any test**: if you
  take the hardening later, pin the `<` / `<=` decision with one, because
  nothing presently fails if it flips.
- ~~**§4.7's replay carried a `price_factor IS NOT NULL` predicate that
  guarded nothing.**~~ **Fixed (review F3).** The fixture's seeded dividend
  had no `corporate_action_applications` row, so the fold's join discarded it
  before the factor filter was reached; deleting the filter left 8 passed. The
  fixture now writes that row directly, and the same deletion fails 4 tests.

### Closed before this note

- ~~**`corporate_action_applications` has no index leading with
  `portfolio_id`.**~~ **Resolved during Task 5's own review**, not merely
  deferred and later fixed: `ix_corporate_action_applications_portfolio` is
  in migration `0019` itself. The carried file's "Added by Task 5" entry
  recording this as open was superseded, in the same file, by Task 5's
  review (measured: every other table carrying a `portfolio_id` indexes it
  first -- `cash_ledger`, `holdings`, `orders`, `portfolio_snapshots` --
  four of four, the opposite of the "house convention" the original
  deferral cited). Re-verified directly against `alembic/versions/0019_*.py`
  at `116d499`: the index is there.
- ~~**§4.7's replay reads the global `applied_at` stamp instead of the
  sharper per-portfolio `corporate_action_applications` record.**~~
  **Closed**, once Task 6's sweep existed and made the global stamp's
  weakness measurable rather than theoretical: a worker restart between two
  portfolios' commits leaves a NULL stamp meaning "unapplied **somewhere**,"
  which the old fold read as "unapplied **everywhere**," producing a false
  invariant for the portfolio on the applied side.
  `test_the_replay_is_true_for_a_portfolio_applied_before_the_sweep_stamped`
  fails `100.00000000 != 200.00000000` against the old source and passes
  against the new one; a sabotage reverting the fold to the global stamp
  (run together with a second sabotage making the engine apply without
  recording) turns 2 tests red where the old source caught neither,
  including the property suite itself. Re-verified: `grep -n
  "corporate_action_applications" tests/trading/test_invariants.py` returns
  four hits at `116d499`, including the fold itself.

### Still open -- precision

- **A position *topped up* after a late action's ex-date is adjusted, and
  credited, on the whole of it.** Added by the 2026-11-02 fix wave, which is
  where the late-application path was fenced at all. `_opened_after_the_ex_date`
  excludes a candidate only when **everything** it holds was bought at or
  after the ex-date; a portfolio that held 50 shares at the ex-date and bought
  50 more before the retry is still a candidate and the whole 100 is scaled
  (or paid a dividend). The exclusion is deliberately all-or-nothing because
  the alternative is not a filter: scaling only the part held at the ex-date
  means re-deriving the position at a past instant **and** re-blending
  `avg_cost` across two tranches at two different bases, which is the applier
  re-implementing §4.7's own replay inside itself. The dividend half alone
  *is* cheaply exact (`holdings.qty − Σ fills since the boundary`, valid
  whenever no factor has been applied inside the window -- which the fence
  already checks), and it was left out on purpose: two mechanisms fixing one
  bug is how a mutation stops firing, and the whole-position case -- the one
  the review reproduced -- is covered by the fence alone. Reachable only when
  `ex_date < today`, i.e. on a retry, an unlinked action resolved late, a day
  the worker was down, or an NSE row published with a past ex-date.

- **The fence's `scaled_since` exemption is sound for the factor half and
  credits cash without a claim on the dividend half.** Raised by the fix
  wave's own re-review, and it is the one corner where F2's money bug is
  still live. `_opened_after_the_ex_date` stops excluding a candidate once a
  **factor-bearing** application has landed inside the ex-date window, on the
  stated reasoning "behave as the old code did, never skip a real holder".
  That is *factor-half* reasoning: scaling a position whose shares were
  already adjusted is wrong but recoverable, and skipping a genuine holder
  would make §4.7's invariant 2 false for it forever, so erring toward
  include is right there. **On the dividend half, "behave as the old code
  did" means credit cash to a portfolio that has no claim to it** — F2's
  original bug, in a narrower corner.

  Reachable only through a conjunction: a dividend with ex-date D1 swept
  late, *and* a split or bonus with ex-date ≥ D1 applied to the same
  portfolio and instrument at or after D1's boundary, *and* the portfolio's
  whole position bought after D1. Bounded and unlikely, but it is money, and
  the function docstring's rationale does not transfer to it — which is why
  it is recorded here rather than left to a reader of that docstring to
  notice. The cheap fix is the same one deferred above: compute the
  dividend's quantity as `holdings.qty − Σ fills since the boundary` instead
  of exempting on `scaled_since` at all for the dividend branch.

- **A portfolio whose whole position post-dates a late action's ex-date keeps
  its stale pending limit order.** The other side of the same fence. §3.4 row
  1's two halves want opposite answers for that one portfolio: its holding
  must not be scaled (it never owned those shares at the ex-date) and its
  pre-ex-date limit order should be cancelled (it really is priced in
  pre-adjustment rupees). The fence excludes the portfolio outright, so the
  order survives. Scaling is the half that was chosen because the other
  shape -- visit, record, cancel, but skip the scaling -- writes a
  `corporate_action_applications` row with no adjustment behind it, and
  §4.7's invariant 2 reads exactly that row: it would be false for that
  portfolio **forever**, silently, which is the same argument Ruling 19 uses
  to apply a split to an archived portfolio. The gate row is written above
  both §3.4 branches, so there is no third option without splitting the gate.
  The intersection is narrow (a GTC limit order placed before the ex-date, a
  first position opened after it, and a sweep that did not run on the
  ex-date), and the harm is bounded by the order's own limit price.

- **An adjusted holding's cost basis drifts by up to `qty × 0.00005`, and it
  is observable at `invested`'s own 4dp scale.** `avg_cost` is
  `NUMERIC(14,4)` while `holdings.qty` is `NUMERIC(18,8)`, so
  `qty × avg_cost` cannot in general equal the pre-adjustment basis after a
  split or bonus. Measured: a `Bonus 2:1` on 300 shares at ₹100 leaves
  ₹29,999.97 against ₹30,000.00 (3 paise); a 20,000-sample sweep across 11
  ordinary ratios found 4dp-observable drift in 27-38% of cases (two
  independent samplings), worst observed ~₹41 on an ordinary Indian retail
  position (>1 million shares of a sub-₹10 stock). Re-verified by reading
  `test_the_position_is_worth_the_same_within_the_scale_limit_on_the_worst_case`
  at `116d499`: `adjust(qty=300, avg_cost=100.0000, factor=0.3333333333)`
  returns `qty=900.00000009`, `avg_cost=33.3333`, whose product is
  `29999.97` against the original `300 x 100.0000 == 30000.0000` -- the
  3-paise figure, exactly.

  **Not a rounding bug and not fixable by rounding** -- the shipped value is
  already the optimal 4dp candidate; the neighbouring ones are 2x and 4x
  worse. The only fixes are schema-level (store the cost basis alongside or
  instead of the per-share average, or widen `avg_cost`). Matters beyond
  `invested` because `realised_pnl` accumulates `(price − avg_cost) × qty`,
  so a drifted average propagates into every later sale of that holding.

- **`corporate_actions` has no CHECK constraint enforcing that
  `price_factor` and `dividend_amount` are mutually exclusive.** Both are
  plain nullable `NUMERIC`s in migration `0006` -- re-verified at `116d499`,
  no CHECK exists. The guarantee that a row carries one or the other is
  entirely `market_data/corporate_actions/parser.py`'s; a second ingest
  source or a manual correction would not inherit it. `apply_to_portfolio`
  **raises** on a row carrying both, before the once-only gate, so a bad
  row is never recorded as applied and a correction can still apply later
  (`test_an_action_carrying_both_a_factor_and_an_amount_is_refused`). The
  CHECK is still the real fix -- a migration against another milestone's
  table and against production data this milestone cannot inspect, so it
  is recorded rather than added.

### Still open -- test-suite shape

- **The §4.7 property suite's prices are fixed per instrument and never
  move with a generated split.** Re-verified: `PRICES = {BIG:
  Decimal("1250.00"), PENNY: Decimal("2.00")}` in `test_invariants.py` is a
  module-level constant, and every other figure in the file -- both
  cash-guard windows included -- is calibrated in rupees of these fixed
  prices. So a generated split there multiplies a position's *market
  value* instead of preserving it, which is why generated applications are
  forced onto the ₹1,250 instrument only (two applications at the deepest
  factor on the ₹2 instrument would risk driving it below its own 5-paise
  tick). A later task wanting applications on the cheap instrument too
  must make the price follow the factor first, and will move every figure
  in the file's docstring when it does.

- **Exactly one test ties the replay's rounding mode to the engine's.**
  Re-verified: `grep -c
  "def test_the_replay_rounds_half_up_at_an_exact_tie"
  tests/trading/test_invariants.py` returns `1`. The property suite cannot
  do this job -- that is what M6 surviving with the wrong rounding mode
  already proved. A second, independent tie at a different factor would be
  cheap insurance if this area is touched again.

- **The property suite asserts nothing about `stop_loss`, `target` or
  `avg_cost`.** Re-verified by reading the full body of
  `test_invariants_hold_for_any_sequence_of_orders` (lines 1605-1965 at
  `116d499`): zero occurrences of any of the three. T2's own live
  inverted-factor mutations sat in the tree through T3's entire run with the
  suite staying green, which is the proof this gap is real rather than
  theoretical. M2e closes it for the *application path itself* via T4's own
  direct tests, but the property suite's green does not cover exit plans
  and should not be read as though it does.

- **Two rows of corporate actions per instrument per example is a measured
  ceiling in the property suite, not a style preference.** `holdings.qty`
  is `NUMERIC(18,8)` -- ten integer digits -- and ~500,000 shares of the ₹2
  instrument compounded twice at factor 0.2 (25x) is already 1.25e7. A
  third slot risks overflow.

- **The property suite is `@given` over action tuples, not a Hypothesis
  state machine, and that is deliberate.** Hypothesis's stateful rules are
  synchronous while every action here is async against a function-scoped
  fixture -- recorded so nobody "upgrades" it and discovers the
  incompatibility the hard way.

- **`except OrderNotCancellable: continue` in the cancellation loop is
  genuinely reachable and genuinely untested.** The batch `FOR UPDATE` lock
  used to find pending orders loses every lock the moment the first
  `cancel_order` commits, so orders 2..N can be filled by a concurrent
  session mid-loop. Driving that needs a third session committing a fill
  *inside* the loop; the only clean hook found was monkeypatching a method
  of the session under test, which breaks whenever that function gains a
  statement. Judged: the brittleness costs more than the gap, since the
  failure mode (a later order left pending after a rare race) is
  self-healing on the next sweep. The non-brittle alternative nobody tried:
  a SQLAlchemy `after_commit` event listener, which hooks the session's
  lifecycle rather than the function's internals.

- **A probe keyed on `DBAPIError.statement` is load-bearing in
  `test_corporate_actions.py`.** Re-verified present at `116d499`
  (`tests/trading/test_corporate_actions.py:1442`). It has to be: Postgres
  takes a row lock at `UPDATE` time regardless of whether `SELECT ... FOR
  UPDATE` ran first, so "the second session blocked" alone is not evidence
  the lock worked -- the distinction matters because blocking at the UPDATE
  means the applier already scaled a *stale* stop and is merely waiting to
  overwrite the user's edit. Inherently fragile to SQL-generation changes;
  whoever sees it break should know it pins *which* statement blocked, not
  merely *that* one did.

### Still open -- documentation / schema hazards found, not fixed

- **`price_factor` is now an input to a historical reconciliation, and the
  07:30 ingest overwrites it.** Added by the 2026-11-02 fix wave (review F6).
  `upsert_from_nse`'s `on_conflict_do_update` sets `price_factor` from the
  incoming row (correctly leaving `applied_at` alone), and NSE's ingest window
  re-sends every applied action daily for about a month. Since M2e, §4.7's
  invariant 2 is checked as a replay joining `corporate_action_applications`
  (what was applied, and when) to `corporate_actions` (by how much) -- so if a
  stored factor ever changes after an application, say because `parser.py` is
  corrected, the replay joins the **new** factor to the **old** application
  and invariant 2 goes false retroactively for every portfolio the old one
  adjusted. No holding is re-scaled by anything; only the arithmetic that
  checks them moves.

  **Not guarded, and an earlier draft of this item gave a false reason for
  that.** It said Postgres forbids a sub-select in an
  `ON CONFLICT DO UPDATE` clause. **It does not** — measured on this
  project's own image (PostgreSQL 16.15), where the correlated form is
  accepted and does exactly the right thing:

  ```sql
  ON CONFLICT (isin) DO UPDATE SET price_factor = CASE
    WHEN EXISTS (SELECT 1 FROM corporate_action_applications a
                 WHERE a.corporate_action_id = corporate_actions.id)
    THEN corporate_actions.price_factor   -- already applied: freeze it
    ELSE excluded.price_factor END        -- not yet applied: take NSE's
  ```

  Probed with two rows, one carrying an application row and one not: the
  first kept its stored factor, the second took the incoming one. The real
  obstacle is narrower and cosmetic — SQLAlchemy's `select(...).exists()`
  will not auto-correlate against the INSERT target here (`correlate` and
  `correlate_except` both leave `corporate_actions` in the subquery's FROM),
  so it needs a `text()` fragment inside an otherwise typed statement.

  What *is* true, and is the real reason this is deferred rather than
  patched: the cheapest column to reach, `applied_at`, means only "the sweep
  ran to completion", so it is NULL during exactly the partially-applied
  window the hazard is worst in — freezing on `applied_at IS NOT NULL` alone
  would be a guard that looked complete and was not.

  **Three options, cheapest first.** (1) The `CASE` above, one statement, no
  schema. (2) Freeze `corporate_actions.price_factor` once any application
  exists, via a trigger. (3) Carry the applied factor on the *application*
  row — one column on `0019`'s table, written by `_record_application`, which
  makes the replay read only immutable history. **(3) is the best shape** and
  is also what a future "explain this adjustment" screen would want, per the
  first item in this note; (1) is what to reach for if the hazard ever
  becomes urgent before that screen exists.

- **The project's published lock order (portfolio → holding → order) does
  not describe what actually rules out a deadlock, and this milestone made
  that visible rather than caused it.** `sweeps.py` takes portfolio →
  **order** → holding → exit plan; this milestone's applier takes
  portfolio → holding → exit plan → order. Re-verified at `116d499`:
  `sweeps.py`'s own comment (around line 257) still states the "global
  portfolio -> holding -> order lock order" exactly as before. Neither path
  deadlocks, because every path that touches more than one of these rows
  takes the `Portfolio` lock first and holds it the whole time it holds any
  of the others -- the portfolio row is the real mutex, not the
  holding/order ordering. The risk is to a reader who takes the published
  chain literally and "fixes" `sweeps.py`. Not corrected here: fixing it
  means either restating the chain to say what actually provides the
  safety, or making the two paths agree, and neither is this milestone's
  call to make unilaterally in shared documentation.

- **`ActionKind.OTHER` is a third state §3.4's two-row table does not
  cover, and it is live in production data.** `parser.py` writes `OTHER`
  with neither `price_factor` nor `dividend_amount` populated for NCRPS, a
  capital reduction or buyback, and two fall-throughs. M2e's applier no-ops
  on it uniformly (checked before the once-only gate, so nothing is
  recorded and a later correction to the row can still apply). Safe today;
  a future reader who assumes every action is a split/bonus or a dividend
  is wrong.

- **Nothing proves the SQLAlchemy ORM metadata and the Alembic migrations
  agree**, and corporate actions re-confirmed this independently of M2d's
  own finding (already its deferred item 5, with
  `alembic.autogenerate.compare_metadata` as the concrete fix). Re-verified
  at `116d499`: `grep -rn "compare_metadata" backend/` returns nothing.
  Removing a column's ORM declaration while leaving its migration intact
  would still leave `mypy --strict`, `ruff` and the migration round-trip
  harness clean, because the harness checks raw SQL and never
  `Base.metadata`. Carried forward rather than re-derived; still a strong
  candidate for early M3.

### Still open -- scheduling

- **The applier job has no same-day retry.** `run_job`'s terminal-status
  cache treats today's `claimed=0` as done for the day, so a 07:30 ingest
  delayed past 08:45 is not applied until tomorrow. Consistent with the
  ingest's own single daily attempt; accepted as a judgment call. This is a
  *delay* only for "row not yet ingested" -- "row exists, `instrument_id`
  NULL" was a permanent loss and was fixed during the milestone, not
  deferred (it is why `apply_due_corporate_actions` logs an unlinked action
  as "not yet due" rather than letting it fall out of the `due` selection
  forever).

- **`claimed=0` cannot distinguish "nothing was due," "everything was due
  and every candidate failed," and "an action was selected and had no
  candidates."** Shares this shape with `fill_at_session_open` -- a
  milestone-level observability gap rather than this job's alone. Whoever
  adds operator alerting should distinguish these at the sweep, not the
  wrapper.

  **And a non-zero `claimed` now counts more pairs than it did**, because the
  2026-11-02 fix wave made §3.4's cancellation reach portfolios that hold
  *nothing* in the instrument but have a pending limit order on it (F1). Those
  are genuine §3.4 work and genuinely claimed, but it means **the number on
  `/system/status` moves for identical market data** across that fix — so do
  not read it as a holder count, and do not compare it across the fix wave
  boundary. It is "(action, portfolio) pairs the gate claimed", which is what
  `apply_due_corporate_actions`' own docstring has always said and is now
  worth re-reading.

### A design fact worth keeping, not a defect

- **"Placed before the application" is a proxy for a price basis, not an
  identity, and it is loose in both directions.** The cancellation fence
  (`Order.placed_at <= applied_at`) over-reaches on an order placed before
  the application but after the user last saw a quote, and under-reaches on
  one placed after the application but priced off a stale pre-split quote.
  The second case cannot be fixed by any applier timestamp -- no stamp can
  reach an order that did not exist yet. Neither is newly introduced: the
  pre-fence code cancelled strictly more. Recorded so a future reader does
  not mistake this for a bug to fix.

  **The 2026-11-02 fix wave widened the first direction on the late path, and
  there is a candidate fence that would close it.** On a sweep where
  `ex_date < today`, every pending limit order placed *between* the ex-date
  and the application satisfies `placed_at <= applied_at` and is cancelled --
  even though the exchange had already adjusted the price when the user chose
  that limit, so the order was never mispriced. The window used to be
  sub-second (ordinary same-day application); on the late path it is a day or
  more, and F1's order arm extends the reach to portfolios that hold nothing
  at all. The fence that actually matches the stated intent is
  `placed_at < ex_date 00:00 IST` -- "priced in pre-adjustment rupees" is a
  property of the **ex-date**, not of when this engine got round to applying
  the action -- and `_ex_date_boundary` now exists to express it. Not changed
  in the fix wave: the two fences differ on the ordinary path too, for an
  order placed pre-market on the ex-date itself (between 00:00 and 08:45 IST,
  which `place_order` accepts and queues), and
  `test_an_order_placed_after_the_application_survives_a_re_run` pins the
  current one -- so swapping them is a scoped decision about which instant
  §3.4 means, not a bug fix to slip into a cancellation that is otherwise
  behaving as designed.
