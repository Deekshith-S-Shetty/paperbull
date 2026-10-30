# M2e Corporate Actions Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Apply corporate actions to portfolios, so a split, bonus or dividend changes a holding the way the exchange changed the security.

**Architecture:** Actions are already ingested daily at 07:30 IST and already adjust the *chart* view; nothing applies them to a portfolio. A new applier runs on the ex-date **before the session opens**, adjusts each affected holding and its exit plan under the engine's existing lock order, cancels pending limit orders on the instrument, credits dividends through the `cash_ledger`, and stamps `applied_at` so it can never apply twice.

**Tech Stack:** Python 3.12, uv, FastAPI, SQLAlchemy 2 async, Alembic, PostgreSQL + TimescaleDB, Redis, Celery + Beat (IST crontabs), pytest + Hypothesis + testcontainers, ruff, `mypy --strict`. React 19, Vite, TypeScript strict, TanStack Query 5; Vitest + Playwright. API types generate into `frontend/src/api/schema.ts` via `make api-types`.

**Spec:** `docs/superpowers/specs/2026-09-14-paperbull-design.md` — §3.4 (corporate actions), §4.3 (exit plans), §4.5 (portfolio accounting), §4.7 (invariants), §7 (data model).

**Prior milestones:** M2a built the engine, M2b fills and triggers, M2c the screens, M2d snapshots and the benchmark. What M2e owes is named in `docs/superpowers/notes/2026-10-17-m2d-deferred.md` and `2026-10-23-m2d-rulings.md`.

## Why this milestone, now

Unapplied, a 2:1 split halves the market close while `holdings.qty`,
`holdings.avg_cost` and `exit_plans.stop_loss` all stay where they were. So:

- `evaluate_tick`'s stop condition (`ltp <= stop_loss`) becomes true for
  **every holding with a stop on that instrument**, and `fire_trigger` sells
  the whole position — liquidating at a price the user never set a stop for.
- `unrealised_pnl = qty × (close − avg_cost)` goes sharply negative, so M2d's
  equity curve **draws a ~50% crash that never happened**, and
  `write_snapshot` records it as a permanent row, because snapshots are
  forward-only and nothing recomputes them.

M2d made the damage visible and durable. Before the equity curve existed an
unapplied split was a wrong number on a screen; now it is written into
history.

**How to read this plan:** the test bodies below are prescriptive about the
**assertions and the figures** — those are the requirement and they are
exact. They deliberately elide fixture construction (`...`), because every
test file here already has helpers for it (`make_portfolio`,
`make_instrument`, `make_holding`, `pending_order`, `put_candle`) and
inventing a second set would be worse than reusing the first. **Read the
neighbouring test file before writing any test, and use its helpers.**

Several tasks ask you to *decide* something and say why. Those are real
decisions, not rhetorical ones — the plan names the trade-offs it knows about
and expects a reasoned answer, including "the plan is wrong about this".
Every file path, line number, signature and column scale cited here was
checked against this repository while the plan was written, but **check
anything you rely on**: on the previous milestone four of my defects came
from inferring the codebase from the spec instead of reading it, and
twenty-three implementers corrected something in a brief of mine — every one
of them right.

## Global Constraints

- Money and quantities are `Decimal` end to end with explicit `ROUND_HALF_UP`. No `float` in any money path, and **no money arithmetic that is stored or sent may be computed in TypeScript**.
- **Cash is derived by summing `cash_ledger`, never stored.** A dividend is a `cash_ledger` row, not an adjustment to a balance.
- **An action applies exactly once**, enforced by a stamped `applied_at` and a database constraint, never by a check-then-write.
- Live data status stays honest: green only while a real-time stream delivers, amber on any fallback, red when stale, grey when the market is closed. A delayed or synthetic price must never be presented or stored as live.
- Lock order is globally **portfolio → holding → order**, in every writer.
- **Every crontab is written in IST.** `timezone="Asia/Kolkata"` governs crontab interpretation; `enable_utc` affects only message timestamps.
- The Upstox token lives only in server environment variables — never sent to the browser, never logged, never in an exception message.
- Do not trigger upstream rate limiting. M2e needs **no new upstream request**: the actions are already ingested.
- **Prefer a well-maintained library to hand-rolled code**, and the project's existing mechanism to a second one.
- Raw candles are never modified (§3.4); the adjusted view is derived. That half is already built — do not duplicate it.

---

## Two facts that will cause a wrong implementation if missed

### 1. `price_factor` is the reciprocal of the spec's ratio `r`

§3.4's table reads "Holding qty × r; avg cost, stop-loss, target ÷ r". The
stored column is **not** `r`. From `corporate_actions/parser.py:36-40`:

- a bonus of `new:held` stores `price_factor = held / (new + held)` — so a
  1:1 bonus stores **0.5**
- a split "From Rs.10 Per Share To Rs.2" stores `price_factor = new / old` —
  so **0.2**

It is the factor the **price** is multiplied by, which is why
`apply_price_factors` uses it directly on candles. So in terms of the stored
column the effects are:

| Field | Spec wording | In terms of `price_factor` |
|---|---|---|
| `holdings.qty` | × r | **÷ price_factor** |
| `holdings.avg_cost` | ÷ r | **× price_factor** |
| `exit_plans.stop_loss` | ÷ r | **× price_factor** |
| `exit_plans.target` | ÷ r | **× price_factor** |

**Anyone implementing from the spec's wording while holding `price_factor`
will invert every one of these.** A 1:1 bonus would halve the position
instead of doubling it.

### 2. The applier must run before the session-open trigger pass

§4.3's gap rule deliberately fires a stop that gapped through overnight,
and `fill_at_session_open` evaluates triggers **before** filling queued
orders for exactly that reason. A split's price gap is **not** a real gap —
it is the same value in more shares — so if the applier runs after the
trigger pass, the split fires every stop on the instrument. That is the
defect this milestone exists to prevent, so the ordering is not a
preference.

`session-open-fills` runs at **09:17 IST**. The actions ingest
(`corporate-actions-daily`) runs at **07:30 IST**. The applier belongs
between them.

---

## File Structure

**Backend — new**
- `backend/alembic/versions/0018_corporate_action_applied_at.py` — `applied_at` on `corporate_actions`, plus whatever Task 3 decides it needs for the §4.7 invariant. (Renamed during execution: it was written as `0018_corporate_action_applications.py`, a name that promised a table it never created. Task 3 turned out to need no schema at all; the table arrived in Task 5 as `0019_corporate_action_applications.py`, and two revisions sharing one slug was the confusion worth removing.)
- `backend/src/paperbull/trading/corporate_actions.py` — the applier. Owns "what an action does to a portfolio" and nothing else.
- `backend/tests/trading/test_corporate_actions.py`

**Backend — modified**
- `market_data/corporate_actions/models.py` — the `applied_at` column.
- `trading/holdings.py` and/or `trading/exit_plans.py` — whatever the adjustment needs; prefer extending the existing writers to adding a parallel one.
- `worker/celery_app.py`, `worker/tasks.py` — the new schedule and job.
- `tests/trading/test_invariants.py` — §4.7's qty invariant becomes adjusted.

**Frontend — modified**
- Whatever surfaces a cancelled order's reason (Task 8 decides; the plan does not assume a file).

---

## Task 1: `applied_at`, and a constraint that makes double-application impossible

**Files:**
- Create: `backend/alembic/versions/0018_corporate_action_applied_at.py` (renamed during execution — see the file list above)
- Modify: `backend/src/paperbull/market_data/corporate_actions/models.py`
- Test: `backend/tests/market_data/test_corporate_actions.py`, `backend/tests/alembic/test_migrations.py`

**Interfaces:**
- Consumes: `CorporateAction` (`corporate_actions/models.py:22`), which today has `id`, `instrument_id`, `isin`, `symbol`, `ex_date`, `record_date`, `kind`, `price_factor`, `dividend_amount`, `subject`, `created_at`.
- Produces: `CorporateAction.applied_at: datetime | None`.

§3.4's own heading reads "Corporate actions (applied once, tracked by
`applied_at`)" — **the column the spec names by name does not exist.** It is
the idempotency mechanism everything else in this milestone relies on.

- [ ] **Step 1: Write the failing test**

```python
async def test_an_action_records_when_it_was_applied(db_session) -> None:
    action = await put_action(db_session, kind="split", price_factor="0.2")
    assert action.applied_at is None
```

- [ ] **Step 2: Run it, watch it fail** — the attribute does not exist.

- [ ] **Step 3: Write the migration and the column.** Declare anything you add **in the ORM metadata as well as the migration** — M2b's `exit_plans` declared neither its unique constraint nor its partial index, which was harmless only because the tests run real migrations.

- [ ] **Step 4: Pass Task 2's harness.** `backend/tests/alembic/test_migrations.py` runs `upgrade → seed → downgrade → upgrade` for every revision against its own throwaway database. **Your migration must survive it, and you must check** — `0016` shipped a downgrade its own upgrade could not re-enter. If `0018` needs rows present for its downgrade to be meaningfully tested, extend `_seed_minimal_rows`; the file documents how.

- [ ] **Step 5: Commit**

---

## Task 2: What one action does to one holding, as pure arithmetic

**Files:**
- Create: `backend/src/paperbull/trading/corporate_actions.py`
- Test: `backend/tests/trading/test_corporate_actions.py`

**Interfaces:**
- Produces: a pure function — you choose the name — taking a holding's `qty` and `avg_cost`, an exit plan's `stop_loss` and `target`, and a `price_factor`, returning the adjusted figures. No session, no I/O.

Do the arithmetic before the plumbing, so the reciprocal trap is settled in
one tested place rather than at four call sites.

- [ ] **Step 1: Write the failing tests, as figures**

```python
def test_a_one_for_one_bonus_doubles_the_position_and_halves_its_cost() -> None:
    # price_factor 0.5 (held/(new+held) for Bonus 1:1). 100 shares at
    # 1,200 becomes 200 at 600 -- the position is worth the same.
    adjusted = adjust(qty=Decimal("100"), avg_cost=Decimal("1200.0000"), factor=Decimal("0.5"))
    assert adjusted.qty == Decimal("200.00000000")
    assert adjusted.avg_cost == Decimal("600.0000")


def test_a_ten_to_two_split_quintuples_the_position() -> None:
    # price_factor 0.2 (new/old). 100 at 1,200 becomes 500 at 240.
    ...


def test_the_position_is_worth_the_same_before_and_after() -> None:
    # qty * avg_cost is invariant under adjustment, which is the property
    # that makes a split not a gain or a loss. Assert it on a factor that
    # does not divide evenly -- 1:3 bonus, factor 0.75 -- so the test
    # fails if either side is rounded independently.
    ...
```

- [ ] **Step 2: Run them, watch them fail.**

- [ ] **Step 3: Implement.** Every figure quantises with explicit `ROUND_HALF_UP` to its stored scale — check what those scales actually are (`holdings.qty` is `NUMERIC(18,8)`, money is `(14,4)`, and `price_factor` is `(20,10)`), and say what you do when a division does not terminate.

- [ ] **Step 4: Mutate.** Invert the factor on each of the four fields in turn; each must fail a named test. Then use `ROUND_HALF_EVEN` and confirm a test fails. **Confirm each sabotage actually produced the behaviour it was meant to simulate** — on the previous two milestones, six mutations failed to *fire* rather than failing to be caught, and every one read as a clean pass.

- [ ] **Step 5: Commit**

---

## Task 3: §4.7's qty invariant, adjusted

**Files:**
- Modify: `backend/tests/trading/test_invariants.py`
- Possibly modify: `backend/src/paperbull/trading/holdings.py`

**This task is a decision before it is an implementation, and I want the
reasoning.**

§4.7 reads: *"Holding qty = Σ buy fill qty − Σ sell fill qty (adjusted for
corporate actions)."* The property suite asserts the **unadjusted** form
(`tests/trading/test_invariants.py`, via `holding_qty`), which is correct
today **only because nothing ever adjusts** — the invariant and the
implementation agree by accident. The moment Task 4 lands, a split makes the
unadjusted form false.

Three candidate shapes, each with a cost:

- **Carry a cumulative factor per holding** and assert `qty == (Σbuys − Σsells) / Πfactors`. Closest to the spec's wording; needs the factor history reachable from the assertion, and a decision about where it lives.
- **Record each adjustment as a fill-like row** so the sum keeps working unchanged. Keeps the invariant literally true; invents rows that are not fills, which every other reader of `fills` would then have to understand.
- **Assert the invariant only between actions.** Cheapest; weakest, because the window it stops checking is exactly the one M2e introduces.

Pick one, say why, and say what the other two would have cost. Then make the
suite's actions reach an applied action — a property suite that never applies
one would pass under any of the three.

- [ ] **Step 1: Reproduce the problem before solving it.** Apply a split by hand in a test, run the existing invariant assertion, and confirm it now fails. Report the figures. If it does not fail, stop — that means something is already adjusting and the rest of this plan needs revisiting.
- [ ] **Step 2: Decide, with the reasoning written down.**
- [ ] **Step 3: Implement and extend the suite's actions.**
- [ ] **Step 4: Run 400 examples three times and report the action counts** — specifically how many *applications* each run generated. A run that applies nothing proves nothing, which is the lesson from M2d's cash-guard work: a reach counter shared between pinned and generated examples is worse than no counter.
- [ ] **Step 5: Commit**

---

## Task 4: Apply one action to one portfolio

**Files:**
- Modify: `backend/src/paperbull/trading/corporate_actions.py`
- Test: `backend/tests/trading/test_corporate_actions.py`

**Interfaces:**
- Consumes: Task 2's arithmetic; `holding_for` / `holding_qty` (`trading/holdings.py`); `exit_plans` (`trading/exit_plans.py`); `cancel_order(session, clock, *, order, redis)` (`trading/orders.py:270`); `ledger.append(session, *, portfolio_id, amount, kind, clock, ref_type=None, ref_id=None)` (`trading/ledger.py:14`).
- Produces: a function applying one action to one portfolio, in the caller's transaction.

§3.4's two portfolio rows:

| Type | Effect |
|---|---|
| Split / bonus | Holding qty, avg cost, stop-loss and target adjusted; **pending limit orders on the instrument are cancelled with a notification** |
| Dividend | Cash credit = amount per share × qty held at ex-date, as a `cash_ledger` entry of type `dividend` |

Requirements the table compresses:

- **`LedgerType.DIVIDEND` exists at `trading/enums.py:32` with no writer.** This task is its first. Use `ledger.append`, which already quantises to paise with `ROUND_HALF_UP`, and set `ref_type`/`ref_id` so the credit traces back to the action that caused it. (Corrected during execution: this plan and the pre-flight scan both said `LedgerEntryType`, a type that does not exist. The member and the file were right; the type name was never re-derived from the code. Task 4 found it.)
- **Take the portfolio lock first.** The global order is portfolio → holding → order, and M2b reproduced a real `asyncpg.DeadlockDetectedError` from an inversion. This function touches all three, so it is exactly the shape that deadlocks.
- **A cancelled order releases its reserved cash.** `cancel_order` already does this; do not reimplement it, and do not bypass it.
- **An exit plan survives the adjustment.** M2b's rule is that *a position reaching zero spends its plan* — an adjustment does not reach zero, so the plan must persist with adjusted figures. Do not let a quantity change look like a close.
- **Decide what a dividend does to a zero-quantity holding.** M2b deliberately keeps the row after a position closes, so `qty` may be 0 at the ex-date. Zero × anything is zero, so the arithmetic is safe — but say whether you write a zero-value ledger row or none, and why.
- **There is no partial-update path for an exit plan, and the full one has two traps.** `exit_plans.py` exposes `set_plan`, `get_plan`, `delete_plan` and `clear_plan` — no "adjust these two fields". `set_plan(session, clock, redis, *, holding, stop_loss, target, exit_date)` is a **full replace**, so using it means re-supplying the existing `exit_date`, and it runs `_validate`, which:
  - **rejects a past `exit_date`** — so a plan whose exit date has passed but never fired (the 15:20 sweep failed, or the row predates it) would make the adjustment **raise**, turning a price adjustment into an error on a holding that is otherwise fine;
  - rejects `stop_loss >= target` — harmless here, since scaling both by the same positive factor preserves the ordering, but worth knowing you are relying on that.

  Mutating the `ExitPlan` row directly avoids both and is defensible: validation exists for **user input**, and an adjustment is a derived change that cannot violate the invariant validation protects. **Pick one, say why, and if you mutate directly say what you did instead of validating.** Whichever you choose, the figures must end up quantised to the stored scale with explicit `ROUND_HALF_UP`.

- [ ] **Step 1: Write the failing tests** — a split adjusting a holding and its plan; a bonus; a dividend crediting cash through the ledger; a pending limit order on the instrument cancelled with its reservation released; and a plan whose stop and target both move.
- [ ] **Step 2: Run them, watch them fail.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Mutate** — skip the exit-plan adjustment; skip the order cancellation; write the dividend without the ledger; invert the factor. Each must fail a named test, and each sabotage must be confirmed to fire.
- [ ] **Step 5: Commit**

---

## Task 5: Apply exactly once, under concurrency

**Files:**
- Modify: `backend/src/paperbull/trading/corporate_actions.py`
- Test: `backend/tests/trading/test_corporate_actions.py`

The whole point of `applied_at`. A split applied twice quadruples a position;
a dividend paid twice credits money that does not exist, and **cash is
derived from the ledger**, so a duplicate credit is indistinguishable from
real money afterwards.

- [ ] **Step 1: Write the failing tests** — applying the same action twice adjusts once and credits once; two concurrent appliers in separate sessions produce one application, not two.
- [ ] **Step 2: Run them, watch them fail.**
- [ ] **Step 3: Implement.** Make the database enforce it — M2b's `ix_orders_one_active_trigger` is the precedent: a partial unique index, not a check-then-insert. A `SELECT … FOR UPDATE` on the action row is the other candidate; say which you chose and why.
- [ ] **Step 4: Prove it with a two-session probe**, not by reasoning. M2b reproduced a real deadlock and M2d a real double-fill this way.
- [ ] **Step 5: Commit**

---

## Task 6: The sweep over every affected portfolio

**Files:**
- Modify: `backend/src/paperbull/trading/corporate_actions.py`
- Test: `backend/tests/trading/test_corporate_actions.py`

**Interfaces:**
- Produces: a function applying every unapplied action with `ex_date <= today` across every active portfolio holding the instrument.

Follow `fill_at_session_open`'s shape, which exists for these reasons:

- **Commit per portfolio**, so one portfolio's failure cannot cost the others their adjustment.
- **A per-row guard that does not roll back** where a rollback would discard siblings' work. M2b's rule: every raise in `execute_fill` precedes its first session write, so a `DomainError` can be caught with **no rollback**; a `SQLAlchemyError` poisons the session and is deliberately left uncaught.
- **Archived portfolios are excluded** (§4.5 makes a reset portfolio read-only).

- [ ] **Step 1: Write the failing tests** — two portfolios holding the same instrument both adjusted; a portfolio that does not hold it untouched; an archived portfolio skipped; one portfolio raising leaves the others committed.
- [ ] **Step 2: Run them, watch them fail.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Mutate** — make the loop commit once at the end, and confirm the isolation test fails.
- [ ] **Step 5: Commit**

---

## Task 7: The schedule, before the session opens

**Files:**
- Modify: `backend/src/paperbull/worker/celery_app.py`, `backend/src/paperbull/worker/tasks.py`
- Test: `backend/tests/worker/test_worker.py`

**This ordering is the milestone's load-bearing constraint, not a
preference.** `session-open-fills` runs at **09:17 IST** and evaluates
triggers before filling queued orders — §4.3's gap rule, which exists so a
stop that gapped overnight sells before a queued buy adds to the position. A
split's price gap is **not** a real gap, so an applier running after that
pass fires every stop on the instrument. The actions ingest runs at **07:30
IST**; the applier goes between them.

- [ ] **Step 1: Write the failing tests.** Assert the schedule **in IST**, and assert the **ordering against `session-open-fills`** rather than only the hour — the ordering is the requirement.

**Verify the instant by construction, not by reading the crontab's own
arguments back.** In M2b a crontab was written as if it were UTC and would
have fired 5½ hours early with no test able to see it. But note M2d's
sharper finding: `crontab.remaining_estimate` samples `now()` a second time
internally, so an exact `(hour, minute)` assertion on it is **flaky by
construction** — assert against the target instant with a tolerance. And do
**not** compare "next occurrence" instants *across* two beat entries: that
is only well-defined while the wall clock sits outside the span they cover,
and M2d shipped exactly that test, which failed for ten minutes every day
until the follow-up wave replaced it.

- [ ] **Step 2: Run them, watch them fail.**
- [ ] **Step 3: Implement**, binding the beat entry to its **own** job — swapping two entries' `task` strings passed M2d's whole suite until a review caught it.
- [ ] **Step 4: Verify the fired instant and report it**, and verify what happens on a holiday and when the ingest has not run.
- [ ] **Step 5: Commit**

---

## Task 8: Tell the user their order was cancelled

**Files:**
- Modify: whatever surfaces it — decide and say
- Test: accordingly

§3.4 row 1 says pending limit orders are cancelled **"with a notification"**,
and the spec does not say through what. M2d built per-user `order_update`
events relayed over `/ws` to their owner only, which is the obvious
candidate; `trigger_reason` is the precedent for recording *why* an order
ended the way it did.

- [ ] **Step 1: Decide what "notification" means here**, in one paragraph, and say what you rejected. A socket event the user may not be connected for, a persisted reason on the order, or both — and if both, say why that is not the same thing twice.
- [ ] **Step 2: Write the failing tests.**
- [ ] **Step 3: Implement.** If this adds a reason to the order, note that M2d found `trigger_reason` is filterable but **never displayed** (deferred item 21) — do not add a second field nothing shows.
- [ ] **Step 4: Mutate**, and if the notification is an event, confirm it is published **strictly after the commit** — M2d's five publish sites all are, and a review proved it with a two-session probe.
- [ ] **Step 5: Commit**

---

## Task 9: The screens

**Files:**
- Modify: the holdings and orders screens as needed
- Test: accordingly

An adjustment changes a holding's quantity and average cost without a trade.
A user who sees 200 shares where they bought 100 needs to know why, and the
Orders screen needs to explain an order they did not cancel.

- [ ] **Step 1: Decide what each screen shows**, and check what is already there before adding anything — M2d's plan twice described copy for features that were either already built or did not exist.
- [ ] **Step 2: Write the failing tests.**
- [ ] **Step 3: Implement.** **No money arithmetic in TypeScript** — if the screen needs a number the server does not send, that is a server gap, not a client task.
- [ ] **Step 4: Mutate**, remembering that a test asserting only the absence of old copy passes with nothing rendered at all.
- [ ] **Step 5: Commit**

---

## Task 10: Browser round trip, docs and the gate

**Files:**
- Create: `frontend/e2e/corporate-actions.spec.ts`
- Modify: `README.md`, `docs/superpowers/notes/2026-10-17-m2d-deferred.md`
- Create: `docs/superpowers/notes/<date>-m2e-deferred.md`

- [ ] **Step 1: The browser round trip.** A holding, an applied split, and the adjusted position on screen. Use `login(page)` from `e2e/helpers.ts`. **Measure which market-hours branch your run takes and say so** — both of M2b's Playwright runs silently took the market-closed path, and M2d's first fills-now run in a browser failed immediately.
- [ ] **Step 2: Strike what M2e closed** in M2d's deferred note, naming the task. Leave everything still open alone, and **read the two items carrying expiry conditions** before touching them.
- [ ] **Step 3: M2e's own deferred note** — every §3.4 and §4.7 requirement not built, each with its reason. A dropped requirement and a deferred one look identical in the code.
- [ ] **Step 4: README** — what an action does to a portfolio, that it applies once, and that it applies before the open.
- [ ] **Step 5: The gate.** Run the legs **individually** — `make e2e` depends on `up`, which would touch a running dev stack. Report backend test count, `paperbull.trading` and `paperbull.market_data` line coverage **separately** (both ≥ 90%), frontend count, e2e count. Then walk **§3.4 and §4.7** against the code item by item. **Any requirement neither implemented nor named in a deferred note is a gate failure** — say so plainly.
- [ ] **Step 6: Commit** with `git add` naming exact paths, never `docs/superpowers/notes` wholesale — a ruling log lands there afterwards.

---

## Definition of done

1. `make check` passes: ruff, `mypy --strict`, the backend suite with ≥ 90% line coverage on `paperbull.trading` and `paperbull.market_data` separately, `tsc --noEmit`, Vitest, Playwright.
2. A 1:1 bonus **doubles** a holding's quantity and **halves** its average cost, and `qty × avg_cost` is unchanged — proven on a factor that does not divide evenly.
3. A split adjusts the exit plan's stop-loss and target by the same factor, and **the plan survives** the adjustment.
4. **A split does not fire a stop.** A holding with a stop just below the pre-split price still holds it after the split, because the applier ran before the trigger pass. This is the defect the milestone exists to prevent and it needs a test of its own.
5. Pending limit orders on the instrument are cancelled, their reserved cash released, and the user is notified.
6. A dividend credits `amount × qty` as a `cash_ledger` entry of type `dividend`, traceable to its action, and derived cash moves by exactly that amount.
7. **An action applies exactly once**, enforced by the database and proven by a two-session probe.
8. §4.7's qty invariant holds in its **adjusted** form, and the property suite's actions reach an applied action — with the application count reported.
9. The applier commits per portfolio; one portfolio's failure costs no other its adjustment; archived portfolios are skipped.
10. The applier's schedule is asserted **in IST** and **ordered before `session-open-fills`**, verified by construction rather than by reading the crontab's arguments back, and without comparing instants across two beat entries.
11. No money arithmetic that is stored or sent is computed in TypeScript.
12. Every §3.4 and §4.7 requirement is either implemented or named in M2e's deferred note. Silence is a gate failure.
