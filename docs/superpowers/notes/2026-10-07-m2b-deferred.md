# M2b deferred items

What the fill-and-trigger milestone deliberately did not build, and what it
built differently from its own plan. Every entry was re-verified against the
code at the end of the milestone rather than copied forward from the round
that raised it — several had been closed by a later round, and those are
struck through with the commit that closed them rather than deleted, so a
reader can tell "fixed" from "never recorded".

The point of the note: **a dropped requirement and a deferred one look
identical in the code.** Silence about a spec requirement is the one failure
mode nothing else in the process catches.

## Spec requirements not built

- **Circuit-band gating — §4.2 and §4.3, both halves.** Neither is
  implemented, and neither is a bug: this project ingests no circuit data
  from any source, which is the same reason M2a deferred §4.1's half ("limit
  price within circuit band when known"). The two halves are:

  - §4.2's fill rule, *"Buy while at upper circuit / sell while at lower
    circuit → Not filled; stays pending"*. Nothing in `place_order`,
    `fill_at_session_open` or `fill_crossing_limits` consults a band, so such
    an order fills normally.
  - §4.3's retry rule, *"If the circuit lock prevents a triggered sell, the
    order stays pending and retries each tick"*. `fire_trigger` has no
    circuit-locked outcome at all: a fire either completes, loses the race on
    `ix_orders_one_active_trigger`, or finds nothing to sell. There is no
    state in which a triggered sell sits pending waiting for a band to lift,
    so there is nothing for a per-tick retry to retry.

  The only mention of circuits anywhere in the backend is the deliberate
  absence recorded in `trading/validation.py:7-8`. Sourcing the data is the
  decision that unblocks all three halves at once: the NSE cash bhavcopy does
  not carry bands, Upstox's full-mode websocket feed does. Until then, *no
  order in this engine can be circuit-locked*, and a simulation that silently
  fills what the real exchange would have frozen is optimistic in the
  trader's favour — which is the direction this project is otherwise careful
  never to lean.

- **§4.3's fill-price asymmetry needs the project owner's ruling, not a code
  change.** The spec says two different things and the code had to pick one:

  | §4.3 says | Implication |
  |---|---|
  | the table: stop-loss fills at `LTP − slippage`, target fills at `LTP` | slippage on the stop only |
  | the sentence beneath: "A trigger creates a normal market sell order" | a market order pays slippage, so both |

  The table is the more specific statement, so it wins:
  `triggers.py`'s `applies_slippage` is `True` for a stop and `False` for a
  target (`triggers.py:83-85`, `:98-102`, `:130-134`, applied at `:302-312`),
  and the reasoning is recorded in that module's own docstring at `:20-26`.

  **Why it is worth a ruling rather than leaving as-is:** the asymmetry
  flatters the simulation on the target side. Every stop pays a cost the
  trader would really pay; no target does. That is a bias in the trader's
  favour in exactly the half of the outcome distribution a paper-trading
  platform exists to measure honestly. Resolving it either way — slippage on
  both, or a documented statement that a target is modelled as a resting
  limit order and therefore does not slip — is a one-line change to
  `applies_slippage`; knowing which the owner intends is the blocker.

## Answered, not open

- ~~**Partial-sell plan retention, and what happens at zero.**~~
  **Answered in Task 12's round 5** (`cfd814d`), and recorded here because
  the question was asked, not because anything is outstanding.

  §4.3's "manual partial sells keep the plan for remaining quantity" holds,
  and the rule that makes it hold lives in **`fills.py:216-249`**, inside
  `execute_fill`'s sell branch under the pre-existing `if holding.qty == 0:`
  guard: a position reaching zero spends its plan, wherever it closed. Three
  consequences worth knowing:

  1. **A partial sell keeps the plan** because the guard is `== 0`, not "a
     sell happened" — probed at 100 → 60 shares with the stop and the exit
     date both intact afterwards.
  2. **All five sell routes are covered by one rule**, because every one of
     them reduces a holding through `execute_fill`. An earlier attempt put
     the rule in `fire_trigger` instead, which covered only the trigger route
     and left the everyday sequence — sell out by hand, then re-buy — still
     broken.
  3. **A trigger fire is covered incidentally, not by a rule of its own.**
     `fire_trigger` sells `holding.qty` at fire time rather than a stored
     quantity, so it always drives the holding to zero and therefore always
     takes the branch above. Nothing in the trigger path spends a plan
     itself; `triggers.py:169-176` says so and deliberately does not restate
     the rule.

  And the case the spec does not mention — a manual sell that closes the
  position entirely — is handled by the same guard, which is why no
  `ExitPlan` row survives on a zero-qty holding and no instrument is left in
  the watch set doing per-tick database work to discover there is nothing to
  do. The watch-set half is `settle_watch_entry`, run by each caller after
  its own commit. Leaving the plan behind would have been worse than untidy:
  a stop the market has just reached is at or above the last price by
  definition, so a stop stranded on a zero holding fires the instant a later
  re-buy makes that holding row positive again (`fills.py` reuses the row),
  liquidating a position the trader never set it for.

## Comments and docstrings that claim more than their code

- **`tests/trading/test_orders.py:1102` contradicts the test it documents.**
  `test_a_database_fault_in_the_watch_set_settle_does_not_fail_a_filled_order`
  says in its docstring that "the session below is *genuinely* poisoned by a
  failed flush", while the fixture it describes injects a failing `SELECT`
  (`text("SELECT 1 / 0")`) and the comment four lines above it says so
  explicitly: *"Deliberately not a failing flush -- that additionally leaves
  a pending ORM object and sets the session's own `_rollback_exception`"*.

  Not a nitpick about wording: the docstring's version behaves **oppositely**
  to the code's. A failed flush makes even an identity-map read raise
  `PendingRollbackError`; a failed statement does not, which is the entire
  reason the route can still render its response from the poisoned session
  and the entire basis of the guard this test pins. The docstring describes
  the harsher fault the code deliberately avoided, so a reader who trusts it
  draws the opposite conclusion about why there is no rollback.

- ~~Two comments in `trading/triggers.py` made false by round 4's move of the
  plan-clearing rule out of `fire_trigger`.~~
  **Closed in `cfd814d`.** Both now attribute the deletion correctly:
  `:169-176` says `execute_fill` deletes the plan as part of the same
  transaction and that the rule and its reasoning live in `fills.py`'s sell
  branch, and `:325-335` says the fill, the holding's new quantity and the
  plan's disappearance land together.

- ~~`market_data/live/streamer.py:99` names `clear_plan`, which no longer
  exists — it was split into `delete_plan` and `settle_watch_entry`.~~
  **Not a defect: the premise was wrong.** `clear_plan` still exists
  (`exit_plans.py:300`) and is still what `DELETE /exit-plan` calls; the
  `cfd814d` split extracted `delete_plan` and `settle_watch_entry` *from* it
  and kept it as the orchestrator. The comment names a real function.

  What survives the correction is narrower and is the next item: the comment
  attributes the TOCTOU to `clear_plan`, and it is now reachable from every
  immediate-fill call site, not only that route.

## Error handling carried deliberately

- **`settle_watch_entry`'s TOCTOU is unchanged in kind but wider in reach.**
  Between its recount (`exit_plans.py:286`) and its `srem` (`:289`), a plan
  created on a sibling holding of the same instrument is missed, and the
  `srem` then evicts an instrument whose plan is live — whose triggers
  silently stop firing, which is the dangerous direction. Previously
  reachable only through `DELETE /exit-plan`; now reachable after every
  immediate fill, because every committing caller runs the settle. Bounded to
  **≤ 5 minutes** by `refresh_watch_set`, which the streamer re-runs on a
  300-second interval (`streamer.py:93-104`) precisely to re-add a wrongly
  evicted instrument.

- **`clear_plan`'s settle call is unguarded**, so a database fault inside
  `settle_watch_entry`'s one Postgres read returns **500** from
  `DELETE /exit-plan` for a plan that was in fact deleted and committed
  (`exit_plans.py:324-335`). This is the same shape as the X1 finding fixed
  at three other call sites, carried here rather than fixed **because this
  route is idempotent**: a client that retries on the 500 deletes an
  already-deleted plan, which costs nothing. That is not true of
  `place_order`, where a retry doubles a buy — which is why the same shape
  was a Critical there and is a carry here.

- **A `SQLAlchemyError` from the per-order `session.get` aborts the whole
  sweep rather than one order.** Both per-portfolio order loops have a
  `DomainError` guard around `execute_fill` that skips one refused order and
  keeps its siblings' flushed fills (`sweeps.py:308` in
  `fill_at_session_open`, `:548` in `fill_crossing_limits`), but the
  `session.get(Instrument, ...)` in the guard above it (`:265`, and its twin)
  is covered only by `except ValueError`. A database fault there escapes and
  ends the sweep for every remaining portfolio.

  **Deliberate, and the least-bad of three options** (Ruling 42; the argument
  is also in `fill_crossing_limits`'s own docstring at `sweeps.py:457-466`):
  a database fault poisons the transaction, so catching it *without* a
  `session.rollback()` runs straight into `PendingRollbackError` on the next
  statement, and catching it *with* one discards exactly the sibling fills
  the `DomainError` guard exists to protect — this loop commits once per
  portfolio, not once per order. So the fault still aborts the sweep, which
  is the honest outcome and no worse than having no guard at all. The one
  place `SQLAlchemyError` *is* caught is the post-commit settle loop
  (`:354`, `:588`), which is also the one place a rollback is safe: it runs
  after the commit and reads only plain ints afterwards.

- **`evaluate_triggers_for` is the one caller of `fire_trigger` with no
  per-row guard, and it advances the reconciliation cursor before it
  evaluates anything.** A raise from any plan in its `for plan,
  instrument_id in rows` loop propagates to the function-level
  `except Exception` and abandons every remaining plan in that tick batch.
  The other three callers — both sweeps and `reconcile_missed_triggers` —
  isolate per row, each with a comment saying why: *"'Skipped one plan' and
  'silently abandoned every plan after the first bad one, permanently' are
  very different failures"* (`reconcile.py`). The reachable trigger is
  `OrderNotFillable` from `execute_fill`'s own guards, which is exactly the
  case the sweeps absorb per row by design.

  Separately, `TRIGGER_CURSOR_KEY` is written from the batch's own latest
  timestamp **before** any evaluation happens, so a batch whose triggers all
  failed still advances the reconciliation floor past itself. The cursor
  then means "ticks up to here were *seen*" while `reconcile.py` reads it as
  "were *evaluated*". This self-heals while the process keeps running — the
  next tick re-evaluates the still-live plan — so the exposure is a crash
  immediately after a failed batch.

  A one-minute edge noted with it: the cursor is a tick timestamp but the
  replay filters `CandleMinute.ts >= floor`, and a minute bar's `ts` is its
  start — so a cursor at 09:30:45 skips the 09:30:00 bar whose second half
  was never evaluated.

  Carried because the likelihood is low and the common case self-heals. The
  cost worth naming is the inconsistency: three of four callers isolate per
  row, one does not, and nothing says that is deliberate.

- **Nothing monitors a persistent Redis outage.** Every Redis fault on the
  tick and fill paths is swallowed by design under a stale-is-safe
  discipline, and each individual swallow is correct and separately argued
  (`settle_watch_entry`'s `srem`, `triggers.py`'s per-batch guard,
  `orders.py`'s watch-set `sadd`). Nothing alerts if they stop being
  individual. A prolonged outage degrades the tick path silently — plans stay
  unwatched, triggers do not fire, and the only evidence is log lines nobody
  is watching.

  **This is the one item here that is a gap in the *system* rather than in
  the code.** No code change would fix it: it wants a counter or a health
  signal that something reads, which belongs with the operational work the
  spec puts in §3.6 / §9.1.

- **`python -O` strips three `assert deps.redis is not None` statements**
  (`worker/tasks.py:32`, `:44`, `:55`), after which `redis=None` would reach
  `settle_watch_entry` and fail on `None.srem`. Unreachable today because
  `run_scheduled` always supplies a client (`worker/runtime.py:31`), and the
  asserts document that contract rather than defend against a caller that
  exists. Carried as a property of all three together rather than treated as
  a new defect in the one this milestone added — if the convention is ever
  worth changing, it should change for all three at once.

## Test coverage

- **The shipped §4.7 Hypothesis suite never creates an `ExitPlan`**, so none
  of the four invariants is checked against any trigger work.
  `test_invariants.py`'s action strategy is `MARKET_BUY`, `LIMIT_BUY_PENDING`,
  `MARKET_SELL`, `CANCEL_OLDEST` and `SESSION_OPEN` (`:150-167`) — no plan is
  ever set and no trigger ever fires inside a generated sequence.

  **Record the evidence alongside the gap: Ruling 40 established by probe
  that nothing is hiding.** The shipped suite plus `SET_PLAN` and
  `EXIT_DATE_SWEEP` actions, run at 400 examples three times, produced **no
  falsifying example**, at roughly 85 plans, 25 trigger fires and 40
  exit-date fires per run. So what remains is that the *shipped* suite lacks
  the actions — tidiness, not risk.

  **Correction, from the whole-branch review and re-measured in the fix
  wave: "tidiness, not risk" is true of the `ExitPlan` actions and not of
  the suite as a whole.** It was established for trigger work specifically,
  and it still holds there. What it does not cover is how weak the shipped
  suite is against the code that enforces invariant 1 at all:

  | Sabotage | `test_invariants.py` | What actually caught it |
  |---|---|---|
  | delete the sell-side `_refuse_if_it_overdraws` (`fills.py:201`) | **green** | one unit test, `test_fills.py`'s `test_a_sell_whose_charges_exceed_its_proceeds_is_not_fillable_without_cash_to_cover_it` |
  | delete the buy-side `_refuse_if_it_overdraws` (`fills.py:150-154`) | **green**, twice | one unit test, `test_fills.py`'s `test_a_buy_that_would_overdraw_cash_is_not_fillable` |

  So invariant 1 ("cash never negative"), asserted after every generated
  action, is inert against the only code that enforces it. The reason is
  structural rather than a weight-tuning problem: every generated action
  reaches `execute_fill` through `place_order`, whose `validate()` /
  `quote_order` layer rejects an unaffordable order first (and the suite
  suppresses `OrderRejected`), so the backstop never gets to be
  load-bearing on that path. The path where it *is* load-bearing is
  `fire_trigger`, which builds its order directly and never goes through
  validation — and the suite cannot reach it, because it sets no plan. Of
  the five code paths that can now fill an order, §4.7's suite reaches
  exactly one: `fill_at_session_open`, via `SESSION_OPEN`.
  `fill_crossing_limits`, `fire_trigger`, `fire_due_exit_dates` and
  `reconcile_missed_triggers` are all outside it.

  **Carried rather than fixed, and worth fixing before M3.** Both guards are
  correct and each has a real unit test, so no shipped behaviour is wrong.
  What is wrong is that §4.7 is advertised as property-enforced and, in the
  one place the spec names it, is not — which is a claim about the process,
  not about the code, and the kind that is only ever discovered by
  sabotaging a guard and watching the suite stay green.

  Why it holds is worth writing down, because it is not obvious: a trigger
  fire sells the whole holding, so a one-share ₹2.00 position can fire a stop
  whose proceeds the flat ₹15.34 DP charge dwarfs — the shape of this
  milestone's cash bugs. `_refuse_if_it_overdraws` covers sells explicitly
  for that reason, which is why the generated fires could not break
  invariant 1.

  ~~Carried.~~ **Closed in M2d** (Task 15), and it reproduced the premise
  before building on it rather than trusting this note: on the shipped file
  at `5e74ab4`, deleting the buy-side `_refuse_if_it_overdraws` call left
  `test_invariants.py` green (2 passed in 4.12s) and so did deleting the
  sell-side call (2 passed in 3.96s), with each mutation confirmed live
  against `test_fills.py` so neither was a no-op edit. The gap was real and
  is now shut: `test_invariants.py` gained `SET_PLAN` and `FIRE_TRIGGER`
  actions reaching `fire_trigger`, which builds its own order and never
  consults `validate()`, so the backstop is finally load-bearing on a
  generated path. Each deletion now **fails** the property suite
  (`assert Decimal('-173319.78') >= 0` buy-side,
  `assert Decimal('-0.32') >= 0` sell-side), as a *failing explicit
  example*, meaning on every run rather than most of them.

  **Correction to the first version of this entry, which claimed "both
  guards are reached by the generated sequences too" and cited three
  400-example runs at 54/48/34 buy-side and 240/21/15 sell-side.** Those
  figures came from a single counter that explicit and generated examples
  both fed, so they included the pinned routes and could not show the
  generated floor at all. Measured properly — pinned examples neutered, five
  fixed seeds at 200 examples — generation alone gives buy/sell refusals of
  9/127, 29/**0**, 71/152, 21/**0** and **0**/120: **three of five seeds
  reach zero on one side, and it is not always the same side.** Seed 2 is
  still zero sell-side at 400 examples, so the sell-side basin is bimodal
  rather than merely sparse and a bigger budget buys cost without
  reliability. On seed 4 the search does not even reach a *position* a sale
  would overdraw, so there is no weaker precondition to assert instead.

  So what is guaranteed is narrower than this entry first said, and the test
  now says so itself: `test_invariants.py` tallies `pinned_*` and
  `generated_*` reach separately,
  `test_the_two_pinned_routes_still_reach_both_cash_guards` asserts the
  pinned half only — which catches a charge rate, slippage model, reservation
  buffer or tick size moving the window out from under either route — and the
  generated half is printed, never asserted, because asserting it would flake
  on roughly half of all seeds.

  Three things M2d learned doing it, carried in its own note: the suite is
  `@given` over action tuples and **not** a `RuleBasedStateMachine` (whose
  rules are synchronous, which these async actions cannot be); a `target()`
  metric aimed at minimising cash destroys sell-side coverage outright — it
  converges on holding nothing, so every sell becomes a no-op; and a reach
  counter shared between explicit and generated examples is worse than no
  counter, because it reads as evidence of a search that may have found
  nothing.

- **`opening.py`'s `crosses` has zero coverage on all three of its
  defensive branches** — `:160` (unknown order type), `:168` (a limit order
  with a null limit price) and `:173` (unknown side) — because the test that
  looks like it covers them,
  `test_a_corrupt_side_crossing_a_limit_is_caught_so_the_sweep_survives`,
  monkeypatches `crosses` wholesale and therefore exercises only the
  *sweep's* guard around it. Its twin `fills_at_open` has all three covered,
  which is what makes this worth recording rather than shrugging at: the
  asymmetry is in the tests, not in the code. If `crosses` returned `True`
  on an unknown side, nothing in the suite would notice — and what that
  would do is fill a limit order the price never actually reached.

- **Nothing asserts that `run_scheduled` hands its jobs a usable Redis
  client**, which is what the three asserts above rest on.
  `test_run_scheduled_records_job_for_ist_date` does run the real
  `run_scheduled` end to end, so the `Redis.from_url` at
  `worker/runtime.py:31` is constructed — but that test's job never reads
  `deps.redis`, and `from_url` is lazy, so a connection is never opened and
  nothing checks the client is non-`None`. The wiring between the client and
  the three jobs that dereference it is therefore untested, even though the
  line that builds it is executed.

## Known behaviours, recorded for the next milestone to find

- **No fill path consults `expires_at`.** `place_order` writes it and
  `expire_due_orders` is its only reader anywhere in `trading/`. Both sweeps
  query `status == PENDING` with no expiry predicate, and `execute_fill`
  checks only `status`, so either sweep will fill an order that has already
  expired but that the expiry beat has not yet swept. The windows are
  structural rather than hypothetical: `expire-orders` runs `*/10` over
  hours 9–15 while `session-open-fills` runs at 09:17, so a GTC order
  expiring between the 09:10 and 09:20 expiry runs is filled at the open by
  a sweep that should not have seen it — and the tick path is worse in kind,
  since `fill_crossing_limits` runs on every tick batch all session while
  expiry runs ten-minutely. No test in `test_sweeps.py`, `test_triggers.py`
  or `test_reconcile.py` mentions `expires_at` at all.

  Carried because the windows are minutes and the direction is benign (an
  order the user did want fills slightly late, rather than one they did
  not), and the fix is one predicate in two queries. What is wrong is where
  the correctness currently lives: in the relative phase of two Celery Beat
  entries, which is not a place a rule should be kept.

- **`reset_portfolio` drops its portfolio lock on each `cancel_order`
  commit.** It takes `SELECT … FOR UPDATE` on the portfolio and then calls
  `cancel_order` per pending order — and `cancel_order` commits internally,
  which releases that lock. Between the last cancel's commit and
  `create_portfolio`'s commit (the one that actually persists
  `status = ARCHIVED`), a concurrent `place_order` can take the lock,
  observe `ACTIVE`, and book a new pending order with a fresh cash
  reservation onto a portfolio that is about to be archived. Both sweeps
  then filter it out (`Portfolio.status == ACTIVE`) and `execute_fill`
  refuses it, so it strands pending forever with reserved cash against a
  read-only portfolio — the exact outcome `82f9cb4` ("a reset cancels
  pending orders instead of stranding them") set out to remove.

  Carried because it needs two concurrent requests from one user and loses
  no money, only a stranded reservation on an archived portfolio. The clean
  fix is to archive first, under the lock, and cancel after — or to inline
  the release rather than reusing a helper that commits.

- **The ORM metadata declares neither 0016's named unique constraint nor its
  partial index.** `ExitPlan.holding_id` declares `unique=True`, which under
  `create_all` yields Postgres's default name `exit_plans_holding_id_key` —
  not the `uq_exit_plans_holding` that `set_plan` matches on to recognise its
  create race — and no `__table_args__` anywhere declares
  `ix_orders_one_active_trigger`, so the metadata carries no partial unique
  index at all.

  Harmless today only because `tests/conftest.py` runs real Alembic
  migrations, so the suite exercises the real schema (which is why
  sabotaging the index's `unique=True` was caught). But anything that ever
  builds the schema from metadata — a future fast unit-test path, a dev
  bootstrap — silently loses both the double-fire guarantee and `set_plan`'s
  race-retry, with every test still green. That is the failure mode this
  note exists for: the guarantee would not be removed, it would just stop
  being there.

- **Two watch-set reads per tick batch** where Task 13's brief specified one.
  `evaluate_triggers_for` keeps its own `watched_instruments` read
  (`triggers.py:401`) because it needs the unfiltered batch to write its
  cursor, and the streamer's `_record` adds a second (`streamer.py:201`) to
  filter the batch before handing it on. Costs one extra `SMEMBERS` per poll
  interval (~3 s) against local Redis — not against the Upstox request
  budget, which is the budget that matters. The carry is stated in the
  streamer's own comment (`:181-199`), not only here.

- **`settle_watch_entry`'s pending-order recount omits
  `Portfolio.status == ACTIVE`.** Its `pending_limit_order_exists` subquery
  filters on instrument, `PENDING` and `LIMIT` only
  (`exit_plans.py:277-285`), while `fill_crossing_limits` additionally
  requires an active portfolio (`sweeps.py:494`) — so the two queries
  disagree about which instruments are worth watching, and an archived
  portfolio's pending limit order can hold an instrument in the watch set
  that no sweep will ever act on. Unreachable in practice, because Task 3
  made `reset_portfolio` cancel pending orders before archiving; it is a
  latent disagreement between two queries that should answer the same
  question, not a live bug.

- **The order ticket's exit-plan inputs are not gated on
  `setPlan.isPending`.** All three are `disabled={place.isPending}`
  (`OrderTicket.tsx:548`, `:562`, `:575`), so they stay editable while the
  plan `PUT` is in flight. More visible after Task 15's fix, which makes
  typed values persist instead of vanishing: a user can now edit a stop
  mid-flight and end up looking at a value the server never received.

## Surfaced by the implementation, unanticipated by the plan

Two findings from Task 16's browser round trip. Neither is a §4 requirement
gap — the engine matches the spec in both cases — and both are recorded
because the product does not behave the way its own screens promise.

- ~~**An exit plan cannot be attached to an order that has not filled, so
  setting a stop with a buy silently fails whenever the market is closed.**~~
  **The silent failure is closed; the feature behind it is deferred to M2d
  by Ruling 49** — see the named deferral after this entry. The engine
  behaviour described below is unchanged and correct; what changed is that
  the order ticket no longer offers fields it cannot save. Kept in full
  because the reasoning is what produced the ruling:
  §4.3 keys a plan on a holding ("one exit plan per holding"), and the
  implementation is faithful: `PUT /portfolios/{id}/holdings/{iid}/exit-plan`
  resolves the holding first and raises `HoldingNotFound` → **404** if there
  is none (`routes.py:694`, `:318-329`), and a `Holding` row is created in
  exactly one place — `execute_fill` (`fills.py:175`). A pending order has no
  holding.

  The order ticket nonetheless offers the stop, target and exit-date inputs
  on every buy, held position or not (`showExitPlan = side === "buy" || holdsPosition`,
  `OrderTicket.tsx:115`), and writes the plan only after placement succeeds
  (`:203-226`). Outside market hours that write 404s, and what the user sees
  is the raw server message **"No holding on instrument `<id>` in this
  portfolio"** in the panel where they typed the figures. Confirmed in the
  browser, both ways, by `frontend/e2e/exit-plans.spec.ts` — which is why
  that spec asserts two different documented outcomes instead of one, and
  why its market-closed branch asserts the failure honestly rather than
  pretending the plan round-tripped.

  Why it matters more than it looks: the market is closed for most of the day
  and all weekend, and "place a buy with a stop" is the single most natural
  thing to do with this feature. The fix is a product decision, not a bug
  fix — either attach the plan to the *order* and transfer it on fill, or
  tell the user up front that a stop can only be set once the order fills and
  stop offering the inputs until then. A plan attached to a pending order
  would also need an answer for what happens when that order is cancelled or
  expires.

- **Deferred to M2d, by Ruling 49: a stop, target or exit date typed
  alongside an order that will not fill yet.** The second of the two options
  above — remembering the intent and applying it at fill time — is what a
  real broker does and is the one this product eventually wants. It is
  deferred rather than built because it needs **server-side storage of a
  pending plan that §4.3 does not describe**: §4.3 keys a plan on a holding
  ("one exit plan per holding"), and there is no row, column or endpoint
  anywhere for an instruction attached to an *order*. Building it inside
  this milestone would have meant inventing a schema the spec does not have,
  plus answers to three questions it also does not have:

  1. What happens to the stored intent when the order is **cancelled** or
     **expires** (`expire_due_orders`)? It has to go with the order, which
     is a second and third place something deletes a plan — against a rule
     this milestone deliberately keeps in exactly one place
     (`execute_fill`'s sell branch).
  2. What happens when the buy fills into a holding that **already has a
     plan**? §4.3's keep/replace prompt is a question asked before
     placement; at fill time there is nobody to ask, and picking either
     answer silently is what item 1 of this fix wave was about.
  3. What is validated **when**? "Stop below target" is checkable at type
     time, but "the exit date is not in the past" is a different verdict on
     the day the order finally fills than on the day it was typed — and with
     `set_plan` now reading the injected clock, whichever instant is chosen
     is a deliberate decision rather than whatever the wall clock said.

  Until then M2b takes the first option: **the order ticket stops offering
  what cannot be saved, and says why.** It asks "will a holding exist for
  this instrument after this order, and does it already have a plan?" and
  tells the user a stop attaches once they hold the shares, instead of
  taking three figures and answering with the server's raw
  `No holding on instrument <id> in this portfolio`. Nothing typed is
  dropped, because nothing is offered to type.

- ~~**Five surfaces still tell the user that nothing fills a pending
  order.**~~ **Closed in the fix wave.** All five now say what the engine
  does -- a pending market order fills at the next session's open, a pending
  limit order when a tick reaches its price, and stop-loss and target
  triggers are evaluated on every tick -- and the three Vitest tests that
  pinned the old phrase now assert the new truth *and* the absence of the
  old claim. The two page-level paragraphs, which were character-for-
  character identical, share one constant (`frontend/src/lib/orderCopy.ts`),
  so the next change to what the engine does has one fewer place to miss;
  the ticket's own notice stays separate because it knows which order it is
  describing and names only the path that applies. Neither says anything
  about the equity curve, `portfolio_snapshots` or the Nifty benchmark,
  which really do arrive in M2d. Recorded in full below because what it cost
  is the point: the copy was true when written and false the moment the
  feature it denied existed, and nothing in the process noticed for a whole
  milestone.

  | Where | What it says |
  |---|---|
  | `OrderTicket.tsx:733-738` | "Nothing in this version fills a pending order, so you would need to cancel it and place it again" |
  | `OrderTicket.tsx:313-316` | the same claim, in a code comment explaining the amber styling |
  | `OrdersPage.tsx:75` | "nothing fills a pending order — session-open fills and stop-loss and target triggers…" |
  | `DashboardPage.tsx:218` | the same notice |
  | `OrdersTable.tsx:5` | "nothing fills it in this…", in a comment |
  | `trading/routes.py:507-508` | the `POST /orders` docstring, which propagates into `openapi.json` and `schema.ts:208` |

  Left for a deliberate pass rather than edited inside the documentation
  task, because three Vitest tests pin the phrase
  (`OrderTicket.test.tsx:149`, `OrdersPage.test.tsx:53`,
  `DashboardPage.test.tsx:101`) and the backend docstring is a generated-API
  input, so `make check`'s `api-types-check` leg regenerates
  `openapi.json`/`schema.ts` with it. Removing it is six source files plus
  three test files plus a regeneration — small, but it is a behaviour change
  to the UI, and it should be reviewed as one rather than slipped into a
  commit whose message says "docs".

  It is recorded here with the same seriousness as a code defect because its
  effect is the same: a user who reads the ticket places an order expecting
  to have to re-place it by hand, and an order they have forgotten about
  fills at the next open.

## Recommended before the next migration

- **No migration down/up round-trip is tested anywhere.** `grep` finds no
  `downgrade` in `backend/tests`, so nothing exercises a downgrade followed
  by a re-upgrade. This milestone's `0016_exit_plans.py` had exactly that
  defect — its downgrade succeeded while leaving `orders.exit_plan_id`
  populated, so the next `upgrade head` failed on `Key (exit_plan_id)=(1) is
  not present in table "exit_plans"` — and it was found by a reviewer running
  the round trip by hand against a throwaway container, not by the suite.
  The fix landed in `a441d23`; the *gap that let it ship* did not.

  Deliberately not closed inside this milestone. A real test needs its own
  throwaway container and a decision about where migration tests live and
  what they are allowed to do, which is a repo-wide testing choice rather
  than an M2b one — and taking it unasked, on the last pass before a merge,
  is how a milestone's scope quietly doubles.

  **The recommendation is to build it before writing `0017`**, because every
  migration after this one inherits the same blind spot, and a downgrade that
  cannot be re-upgraded is only discovered by someone who needs it to work.

  ~~Open.~~ **Closed in M2d** (Task 2), and the recommendation's timing was
  taken literally: the harness landed *before* `0017`.
  `backend/tests/alembic/test_migrations.py` runs
  `upgrade(rev)` → `downgrade(-1)` → `upgrade(rev)` parametrised over every
  revision on disk — read from `ScriptDirectory.walk_revisions` at collection
  time, so a new migration is covered the day its file lands rather than only
  the newest. Each case gets its own throwaway `CREATE DATABASE` on the
  session container, because a downgrade against the shared `pb` database
  would corrupt the suite the harness lives in. `_seed_minimal_rows` seeds
  `0016`'s dangling-FK row so the round trip runs **with rows present**,
  which is the only way the original defect reproduces. Three limits of the
  harness are recorded in M2d's own note rather than left to be rediscovered:
  it is quadratic in revision count, it cannot see a missing `drop_index`
  when the column goes with it, and its isolation has never been exercised
  under parallel test running.

## Found by the fix wave's re-review, carried deliberately

Three findings from the last gate before the merge. All three were measured
by mutation, none is a live defect except F3's copy, and all three were
carried rather than fixed because the fix wave is one pass: adding
unreviewed changes at the final gate is how a correct file acquires a
defect. Recorded precisely enough to act on without re-deriving them.

- ~~**F1 — `showPlanInputs` is read only by the PUT gate; the render
  re-derives the same condition.** They are clause-for-clause equivalent
  today (`planKnown` already implies `!isError`), so there is no live bug.
  But dropping `!askKeepOrReplace` from the gate widens it past the render
  **with the whole suite green** — which is the same two-expressions-drifting
  shape as the defect this wave just closed, where the render showed inputs
  the gate would send for a holding that did not exist. The one-line fix is
  to make the render consume the boolean it already computes:
  `) : showPlanInputs ? (…) : null`. Worth doing in M2d, in a pass that can
  be reviewed.~~
  **Closed in M2d** (Task 14) — **but the remedy prescribed above was
  wrong, and that matters more than the closure.** The one-line render
  change cannot make its own mutation catchable. The exit-plan section's
  if/else chain tests `askKeepOrReplace` in an *earlier* branch, so by the
  time the final `showPlanInputs ? … : null` ternary is reached
  `askKeepOrReplace` is already false *by the chain's own structure*,
  whatever `showPlanInputs`'s definition happens to say. Task 14 measured
  this directly: it applied the prescribed render fix, left the mutation in
  place, added no test, and the suite stayed green.

  **What actually pinned it is a test on the PUT-send path**
  (`place.onSuccess`), which reads `showPlanInputs` directly and always
  did — the render was the only duplicated copy, so the render was never
  where the mutation bit. The test drives a buy with no existing plan, types
  a stop-loss, then has a **background refetch of the exit-plan query
  discover a plan mid-edit** (a plan appearing in another tab, or any stale
  read), which flips `askKeepOrReplace` true and swaps the display to the
  keep/replace prompt while the typed stop-loss survives in state. Place is
  then clicked without answering Keep or Replace. With the gate correct, no
  PUT fires; with `!askKeepOrReplace` dropped, a PUT fires carrying the
  stale `stop_loss: "1200"` and silently overwrites a plan the user was
  never asked about. Mutation evidence both ways: 44/44 green before, and
  exactly one failure (the new pin) with 47 others green after.

  The render fix was applied anyway, as hygiene — one source of truth rather
  than two expressions that happen to agree — but **do not record it as the
  thing that closed this.** If you inherit only "the one-line render fix
  closed F1", you will believe a duplicated-condition gap is closable by
  de-duplicating the condition, and skip the test that is the only thing
  which can see the regression.

- ~~**F2 — the `side === "sell"` clause in `sellClosesPosition` is
  unmeasured.** Dropping it makes a **buy** of 20 shares against a holding
  of 10 announce "This order sells your whole position" and hide the
  exit-plan inputs — measured with a probe, and no test fails. There is no
  live defect (the clause is present and correct); the gap is that nothing
  covers **buy + a real holding + `fills_now`**, so the clause is free to
  disappear. One test closes it.~~
  **Closed in M2d** (Task 14): one test — buy of 20 against a real holding
  of 10, preview resolved to `fills_now: true` — asserting the stop-loss
  input is present and "sells your whole position" is absent. Worth the
  extra line that the first attempt at this test **passed under the
  mutation**, and not because the mutation was malformed: `positionExists`
  is true from the holding alone, independent of `fills_now`, so the section
  is already "attachable" on the render that appears the instant a quantity
  is typed, before the debounced preview has resolved. The first assertion
  was satisfied by that earlier render and never reached the clause. Fixed
  by waiting for the preview's settled total before asserting. **A test
  against a debounced preview must wait for the settled figure, or it is
  asserting on the pre-preview render.**

- ~~**F3 — the keep/replace prompt's copy over-claims in two states.** It
  asserts §4.3's partial-sell sentence before any quantity has been typed,
  and on a whole-position sell that will not fill now (the market-closed
  path, which is most of a day). The *gate* is right — the prompt belongs in
  both states, because an existing plan must be visible wherever a
  full-replace `PUT` can overwrite it — but the sentence states a retention
  rule that does not apply yet. The comment table above it has the same
  omission: its sell rows do not carry the `fills_now` condition the code
  checks. This is the only one of the three a user can see, and it is the
  same class as the "nothing fills a pending order" copy this wave removed:
  the product asserting something its engine does not do.~~
  **Closed in M2d** (Task 14): the sentence's gate went from
  `side === "sell"` to `side === "sell" && fillsNow === true`, so the §4.3
  retention claim appears only in the one state where it is true. The
  comment table above it was corrected too — its two sell rows split into
  `fills now` variants, plus a third row for a sell left pending — so the
  table no longer omits the condition the code checks. No mutation applies
  to copy, so both new tests were confirmed by reverting to the old wording
  and watching them fail with the old sentence found in the DOM, rather than
  by inspection.

Also recorded from the same review: **`put_exit_plan` reads the holding
unlocked**, so there is a microsecond TOCTOU between resolving the holding
and `set_plan`'s new zero-quantity guard. Strictly better than before the
guard existed (which had no check at all), and not worth a lock on a route
whose write is idempotent.

~~The **fills-now e2e branch has never been exercised in a browser.** Both
Playwright runs in this milestone landed after midnight IST and took the
market-closed path; the reviewer measured which branch it got rather than
assuming (a probe printed `willFill=false` at 01:10 IST). The Vitest suite
covers the filled branch, so this is a gap in the browser leg only — but it
means the one assertion that depends on a real fill has only ever run
against a pending order.~~
**Closed in M2d** (Task 16): the branch ran in a browser for the first time
on 2026-10-21 at 10:14 IST, a Wednesday inside the 09:15-15:30 session, and
`trading.spec.ts` now prints its own condition
(`[trading.spec] branch=fills-now`) so no future run has to be taken on
trust. Twenty-one consecutive passes across three repeats.

**It failed the first time it ran, which is the whole argument for measuring
a branch instead of assuming it.** The failure was
`expect(1000000).toBeLessThan(1000000)` on the Cash tile after a fill — and
the server was right all along: the ledger summed to ₹9,98,738.23
(initial 10,00,000.00, buy −1,260.27, charges −1.50) and Playwright's own
failure snapshot shows the tile reading ₹9,98,738.23 by the time it was
captured. What failed was the assertion's shape: `await
cash(page).innerText()` is a one-shot read with no retry, unlike
`expect(locator).toHaveText()`, so it caught the *stale paint*. Nothing
invalidates the `["portfolio", id]` query that tile reads when an order
fills — not `OrderTicket`'s own `place.onSuccess` (it invalidates
`["portfolios"]`, the list, plus `["holdings"]` and `["orders"]`) and not
`useLiveOrders` (orders, fills, holdings, exit-plan; never the portfolio) —
so the screen mounts, paints the cached pre-trade figure, and corrects it
only when the mount-time background refetch lands. The assertion is now
`toHaveText` plus `expect.poll`. The staleness itself is carried in M2d's
note, where it sharpens that milestone's own carried item about cash
freshness on the Dashboard and Portfolio screens.
