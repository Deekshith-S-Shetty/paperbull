# M2d deferred items

Daily portfolio snapshots, the Nifty 50 benchmark, order/fill/trigger
WebSocket events, and the trigger-reason filter on Orders.

Every item below was **re-verified against the code at `60aa461`** before it
was written here, not copied forward from the working notes it came from.
Two had been closed by a later task in the same milestone; both are kept,
struck, and told where they landed, because a reader who finds an item
missing cannot tell whether it was closed or forgotten.

Two items carry **expiry conditions** rather than being unconditionally
safe. They are marked ⏳ and the condition is stated with them. Do not
reduce either to "this is fine" — a guarantee whose premise has quietly
stopped holding is worse than no guarantee, because it is relied on.

---

## Spec §4.5, §4.7 and §8's WebSocket line, walked against the code

Read at the end of the milestone so nobody is left believing M2d covered
these sections completely.

### Implemented

- **§4.5 average cost, realised P&L, unrealised P&L** — `trading/holdings.py`
  and `trading/fills.py`; `realised_pnl` accumulates per holding, net of each
  sell's own charges, and zero-quantity rows are retained for a later re-buy.
- **§4.5 cash derived from `cash_ledger`, never stored** — `ledger.balance`
  is the only balance the engine reads. `portfolio_snapshots.cash` is a
  record of what that derivation returned that evening and is never read
  back; `PortfolioSnapshot.cash`'s own comment says so, and
  `test_cash_in_a_snapshot_is_the_derived_balance` pins the agreement.
  All eight ledger types §4.5 names exist in `LedgerType`.
- **§4.5 sell proceeds available immediately** — the sell credit is an
  ordinary ledger entry at fill time; no settlement delay is modelled.
- **§4.5 `portfolio_snapshots` after close each trading day** —
  `trading/snapshots.py`, scheduled 18:45 IST. Refuses to write on a
  non-session day, before the session's close, or when any open holding has
  no close for the day (a gap in the curve is honest; a point off a stale
  price is not distinguishable later from a real one). Upserts on
  `uq_portfolio_snapshots_portfolio_date`, so a re-run replaces the day's
  row. Takes the portfolio row lock first, which is the global
  portfolio → holding → order order.
- **§4.5 Nifty 50 benchmark series** — `market_data/indices.py` creates the
  instrument with `asset_class = nse_index` and ingests `^NSEI` levels at
  18:35 IST, ten minutes ahead of the snapshot job, through the same
  `candles_daily` upsert the bhavcopy uses. `trading/benchmark.py` indexes
  both series to base 100 **server-side in `Decimal` with explicit
  `ROUND_HALF_UP`**; no money arithmetic crosses into TypeScript. A day with
  no stored level is omitted outright and drawn as a gap, never a zero and
  never a carried-forward level.
- **§4.5 reset** — `reset_portfolio` cancels pending orders, releases their
  reservations, archives read-only and funds a new portfolio at
  `STARTING_CAPITAL = 1000000.00`.
- **§4.5 suspended/delisted holdings** — frozen and not sellable
  (`validation.py`, `fills.py`, `sweeps.py`, `triggers.py`), valued at last
  traded price on the holdings screen with a "Suspended" chip (closed in
  M2c). Deliberately *not* reused by `snapshots.py`: a historical series
  carries no badge to explain a stale price.
- **§4.7 invariants 1, 3 and 4** — now genuinely property-enforced, which
  they were not before this milestone. See the §4.7 entry in M2b's note for
  the measured before/after.
- **§8 `GET portfolios/{id}/snapshots`** — serves both series with `indexed`
  already finished.
- **§8 `WS /ws` client messages `subscribe` / `unsubscribe`** —
  `market_data/ws.py`.
- **§8 `WS /ws` server events `tick`, `order_update`, `fill`,
  `trigger_fired`** — all four on the wire under exactly those names.
  `OrderRelay` filters the order channel by the connection's own
  authenticated user, proven both at `frame_for` and through the real `/ws`
  endpoint by publishing another user's event *first* and asserting the
  owner's is what arrives. An order event needs no instrument subscription.

### Not implemented, and recorded here

- **§8's fifth server event is named `data_status` in the spec and `feed` on
  the wire.** `ws.py:145` sends `{"type": "feed", …}`;
  `lib/useLiveTicks.ts:64` reads `payload.type === "feed"`. The *capability*
  is implemented and correct — the socket does push feed health, and the
  data-status badge is driven by it — but the event name a client has to
  match on is not the one §8 publishes, and the divergence appears in no
  note, no docstring and no spec amendment. Found by this walk, and it is a
  **gate failure** by the rule that a §8 requirement must be either
  implemented or recorded: until this line, it was neither.

  Pre-dates M2d (`feed` is the live-prices work of M1b/M2a), which is
  exactly why it survived four milestones of per-task review: no task ever
  owned both the spec line and the wire name at once. Decide it rather than
  inherit it — either rename the frame to `data_status` and update the three
  frontend readers plus their tests, or amend §8 to say `feed`. Renaming is
  the cheaper of the two today and gets cheaper the sooner it happens,
  since every new client is another reader to migrate.

- **§4.5 cumulative charges per portfolio are still never exposed.**
  Derivable by summing the ledger's `charges` entries; no API field carries
  it. Already recorded in M2a's note; repeated here only because it is a
  §4.5 line and this walk is where a reader looks for one.

- **§4.7 invariant 2 is still the unadjusted form.** The spec states it as
  "Σ buy fill qty − Σ sell fill qty (**adjusted for corporate actions**)".
  Re-checked at `60aa461`: `market_data/corporate_actions/service.py`
  references no `Holding` at all, so no adjustment is applied to any
  position and the unadjusted equality is the true invariant. Recorded in
  M2a's note; it is still accurate, and it is the one §4.7 clause this
  milestone's new property work did not touch.

- **§4.6 model portfolios remain infrastructure only.** Nothing in
  `backend/src` constructs a `PortfolioKind.MODEL` portfolio — grep finds no
  writer. This is why carried item 14 below is unreachable rather than
  untested.

---

## Carried items, verified

### From the migration round-trip harness (Task 2)

1. **The harness is quadratic in revision count** — N(N+1)/2 migration-step
   executions across N parametrized cases, measured not estimated. **Still
   open, and N has moved:** 17 revisions now (`0001`-`0017`), so ~153
   step-executions, a few seconds against a ~127s suite. At `0030` that is
   ~465, perhaps 10-15s for the file. Around **N≈60-100 this one file would
   cost what the entire suite costs today** — that is the point to reshape
   it (run the history once and snapshot, or test only revisions the diff
   touches), not before.

2. **The harness is blind to a missing `drop_index` when the column is
   dropped with it.** Found by sabotage: skipping `drop_index` in `0011`'s
   downgrade was silently absorbed, because Postgres drops an index when its
   column goes. Skipping `drop_column` *was* caught (`DuplicateColumn`). So
   the harness catches considerably more than `0016`'s shape, and this is
   the specific thing it cannot catch. **Still open** — no index-level
   assertion was added.

3. **The interleaving failure mode is unreachable only because no
   `pytest-xdist` is configured.** Re-verified: no `xdist` in
   `backend/pyproject.toml`. If parallel test running is ever added — an
   unrelated performance decision — this harness must be revisited before it
   is trusted, because its throwaway-database isolation has never been
   exercised against concurrent cases. **This is the item most likely to
   bite silently**, because nobody adding xdist would connect it to
   migration safety.

4. Cosmetic: the throwaway database's DDL is built by f-string
   interpolation of a generated name (`CREATE DATABASE "{name}"`). Not
   exploitable — the name is always internal, `pb_migrations_<uuid4 hex>` —
   but worth a line so the pattern is not copied somewhere a name comes from
   outside. **Still open.**

### From the snapshots table (Task 3)

5. **Nothing proves the ORM metadata and the migrations agree.** Measured:
   removing the unique constraint from `PortfolioSnapshot.__table_args__`
   while leaving the migration intact kept the suite green (737 at the time)
   and `mypy --strict` clean; only `ruff` noticed, incidentally, as an unused
   import. So declaring constraints in metadata buys type-safety for
   query-building code and a statement of intent — **not** agreement with
   the database.

   **The recommendation is concrete, which is why it is worth recording
   rather than lamenting:** Alembic can diff declarative metadata against a
   live schema (`alembic.autogenerate.compare_metadata`), so a single test
   asserting the diff is empty against a freshly migrated database would
   catch drift across **all 17 tables at once**. Re-verified: no
   `compare_metadata` anywhere in `backend/`. Strong candidate for early M3
   — it is the same shape of recommendation as M2b's migration round-trip
   note, which this milestone acted on as Task 2 and which found a real
   defect class the day it landed.

6. **`_seed_minimal_rows`'s no-op is only correct while `0017` is head.**
   Re-verified: it is still `if revision != "0016": return`. That is correct
   for `0017`, whose downgrade drops the table it created, so nothing can be
   stranded. The first migration that points a foreign key *from an existing
   table at* `portfolio_snapshots` will need rows seeded there for its
   downgrade to be meaningfully tested, and **nothing will remind whoever
   writes it** — the round trip will simply pass against an empty table, the
   same way it passed for `0016` before rows were seeded.

### From Task 1's review

7. ~~**A value compared with `is` instead of `==` passed all 718 tests**
   against the in-memory instrument helper (interned strings make the two
   indistinguishable).~~ **Closed in Task 4** by
   `tests/market_data/test_indices.py::test_an_order_on_the_loaded_index_instrument_is_refused`,
   which asserts `validate()`'s refusal against an `Instrument` reloaded
   from Postgres after a commit rather than a hand-built one. Task 4
   confirmed the mutation now fails, by running it: `is` broke the refusal
   and the test caught it (`Actual message: 'PaperBull cannot trade
   nse_index yet.'`). The general lesson survives the closure — **an
   identity comparison against an interned literal is invisible to any test
   whose fixture builds its strings in the same process.** `OrderRelay`'s
   `frame_for` carries the same warning in its docstring for the same
   reason.

8. **`NseSessions.asset_class` hard-returns `NSE_EQUITY`** even when built
   for the index branch: `sessions_for` returns `NseSessions` for both
   `NSE_EQUITY` and `NSE_INDEX` (deliberately — an index's levels are
   published across the cash market's own hours), and the property then
   lies about which asset class it is serving. **Still open; Task 4
   explicitly carried it** rather than fixing it, because that task never
   calls `sessions_for` at all (`ingest_index_levels` takes `start`/`end`
   and never consults the calendar), so there was nothing there to fix it
   alongside. Nothing reads the property today. A real fix is a constructor
   signature change — `NseSessions(calendar, asset_class)` — which is why it
   keeps being out of scope for tasks that merely pass the object through.

### From the schedules (Task 6)

9. **No Celery task wrapper is bound to the job it runs.** Re-verified, and
   the count corrected: **15** wrappers in `worker/tasks.py` (`:184-254`),
   one per `JOBS` entry (`:160-176`) — an earlier revision of this item said
   16, which moved it away from the "~15" the carried source had right. Each
   is `@celery_app.task(name="paperbull.X")` around `return _run("X")`, and
   the only test that touches them
   (`test_every_job_has_a_registered_task_and_schedule`) asserts that every
   `JOBS` name has a registered task and a beat entry — **not** that a given
   task dispatches the job it is named for. Pointing any wrapper at the
   wrong job name still passes the whole suite.

   Worth naming because it changes the severity: `expire-orders` runs
   **intraday, every ten minutes from 09:00 through 15:5x**
   (`celery_app.py:71-74`, `crontab(minute="*/10", hour="9-15")`), not once
   after the close. So a mis-bound wrapper on that job does not quietly skip
   one nightly sweep — it leaves reserved cash sitting against orders that
   can no longer fill for the whole session, which a trader sees directly as
   buying power that never comes back. The two *beat entries* M2d
   added are now pinned to their tasks (`d14f72d`,
   `BEAT_SCHEDULE["snapshot-portfolios"]["task"] == "paperbull.snapshot_portfolios"`
   and its `index-levels` twin), and that closed the mutation that was found
   — but the gap is pattern-wide and one layer deeper than the fix.

   Concrete shape of the fix: one parametrized test over `JOBS` asserting
   each registered Celery task's name resolves to the job function it
   claims. Cheap, and it would cover every job at once including the ones
   added after it.

### From the snapshot arithmetic (Task 5)

10. **`unrealised_pnl` is deliberately less accurate than the literal
    formula on fractional quantities**, in exchange for exact additivity
    (`total_value == cash + invested + unrealised`). At qty 1e-8, avg_cost
    4,000, close 6,000 it stores `0.0001` against a true `0.00002`; the
    independent product would store `0.0000`. Unreachable for NSE equities,
    which trade in whole shares — but `holdings.qty` is `NUMERIC(18,8)` for
    the fractional asset class the asset-class seam anticipates, so **the
    first crypto position makes this reachable.** The trade is argued in
    `snapshots.py`'s own docstring and `test_the_figures_round_half_up_and_still_add_up`
    carries the worked example; this note exists so whoever adds a fractional
    asset class revisits the choice rather than discovering it.

11. ⏳ **Snapshots are forward-only.** `write_snapshot` values holdings at
    the given day's close but reads `cash` and `realised_pnl` as of *now*,
    so any day but today produces a hybrid row — historical prices,
    present-day cash. A genuine historical rebuild needs cash derived from
    `cash_ledger` timestamps and realised P&L replayed from fills, which is
    a different function from this one.

    **The expiry condition — this is safe only while no caller passes an
    earlier date.** Re-verified at `60aa461`: the one production caller is
    `_snapshot_portfolios` in `worker/tasks.py`, which derives its day from
    the clock and **ignores its own `day` argument** for exactly this
    reason (its docstring says so); every other call site is a test. So a
    far-past `day` is dead code *today*. The moment anything passes a date
    it did not get from the clock — a backfill command, an admin repair, a
    "rebuild my curve" button, a replay of a missed evening — this function
    silently produces wrong history that is indistinguishable from right
    history once stored. If you are about to add such a caller: add the
    rebuild function instead, and make `write_snapshot` refuse a `day`
    before today rather than trusting the next reader to find this line.

### From the snapshots route (Task 7)

12. **The 403/404 ownership split discloses portfolio id existence.**
    `get_portfolio` raises `NotYourPortfolio` (403) for a portfolio that
    exists but belongs to someone else and `PortfolioNotFound` (404) only
    for an id that exists nowhere — so a caller can distinguish "real but
    not yours" from "not real", which is an enumeration oracle for portfolio
    ids. Ids are sequential integers, so the oracle is cheap to use.

    This is **pre-existing, deliberate and codebase-wide** (two tests cite
    it as the established pattern), and M2d's new snapshots route follows it
    because one divergent route would be worse than either choice applied
    consistently. Recorded because it deserves one conscious decision rather
    than being inherited by every future route without anyone weighing it.
    Returning 404 for both cases is the alternative; it costs the ability to
    tell a user they are logged in as the wrong account.

### From the event relay (Task 9)

13. ~~**Nothing stops a hanging test.** There is no `pytest-timeout` in the
    dependency set and no timeout on `socket.receive_text()`, so a test
    waiting on a WebSocket frame that never arrives hangs the whole suite
    indefinitely rather than failing.~~ **Closed in Task 9b** (`5d2a293`),
    and closed the way the item recommended rather than the way it was
    narrowed. Re-verified at `60aa461`: `pytest-timeout>=2.4.0` is in
    `backend/pyproject.toml` with a suite-wide `timeout = 30` and
    `timeout_method = "signal"`, so **every** socket test is covered,
    including the three pre-existing ones that still use a bare
    `receive_text()` and the ones not yet written. The hand-rolled bounded
    daemon-thread read that Task 9's fix round had added was deleted in the
    same commit.

    Two measured details worth keeping, because they are the reason the
    config is pinned explicitly rather than left implicit: `signal` raised
    cleanly out of Starlette `TestClient`'s blocking `receive_text()` every
    time, while `thread` dumped stacks and then **killed the pytest process
    outright** — no per-test failure, no summary line, worse than the hang
    it replaces. `thread` is still reachable via `--timeout-method=thread`
    for a one-off stack dump. And 30s is a hang backstop, not a performance
    budget: containers are session-scoped, and `--durations` shows nothing
    over ~1.7s on the full suite.

### From the event publishing (Task 8)

14. **The MODEL-portfolio no-op is tested only at function level.** A
    portfolio with no owning user (§4.6's model portfolios, one per Strategy
    Arena entrant) publishes no event, because an event nobody owns cannot
    be relayed — `events.py` returns early on `user_id is None` in all three
    publishers. That behaviour is correct and directly tested
    (`test_a_model_portfolios_order_publishes_nothing`), but no test drives
    it through a real call site, because **MODEL portfolios are not
    constructible in production** (no `PortfolioKind.MODEL` writer exists in
    `backend/src`). When §4.6 lands and they are, this path becomes live and
    deserves a route-level test; until then the gap is unreachable rather
    than untested.

15. **One integration test cannot distinguish its own two event types.**
    `test_firing_a_trigger_publishes_a_fill_and_a_trigger_fired_event`
    asserts `{first["type"], second["type"]} == {"fill", "trigger_fired"}`
    — a *set* — and then picks `trigger_frame` by reading the type it just
    accepted either way. So swapping the two type strings between
    `fire_trigger`'s publish calls passes this test. The unit tests catch
    it, so the guarantee is held — but by one layer only, and the layer
    that would catch a wiring mistake is the one that cannot see this one.

16. **`TickRelay`/`TickStore.decode` has the same unguarded-JSON crash**
    Task 9's fix closed for `OrderRelay`. Re-verified: `TickStore.decode`
    (`live/store.py:103`) calls a bare `json.loads(raw)`, `tick_frame`
    (`ws.py:113`) calls it with no `try`, and `_pump_ticks` has no
    per-message guard — so a malformed payload on the tick channel raises
    out of that task, and because it sits in `TickRelay.run`'s
    `asyncio.wait` list alongside the heartbeat and the order pump, it tears
    down the **whole** connection — ticks, heartbeat *and* order events —
    for that socket. Pre-existing and pattern-wide, so it was not fixed
    inside M2d, but it is the same one-line shape (`except
    json.JSONDecodeError: return None`, plus a warning) and the same blast
    radius. `frame_for`'s docstring already explains why the guard is
    needed; the tick side just never got it.

17. **The "invalid but present session cookie" path on `/ws` has no test.**
    Found while verifying `_authenticate`'s widening from `bool` to
    `UUID | None`. Re-verified: the only 4401 test is
    `test_websocket_rejects_anonymous_clients`, which sends **no** cookie at
    all; nothing sends a cookie that is present but does not resolve. The
    path behaves correctly today (`resolve_session` returns `None`,
    `_authenticate` returns `None`, the endpoint closes 4401) — nothing
    would notice if it stopped, and the failure mode of it stopping is a
    socket accepted for a user id nobody authenticated.

### From the sweep events (Task 8b)

18. ⏳ **Two serialisations of the same objects.** `trading/events.py`'s
    `_order_json` / `_fill_json` hand-roll JSON for `Order` and `Fill`,
    duplicating the `OrderOut` / `FillOut` Pydantic models
    `trading/routes.py` already uses for the HTTP responses. Surfaced under
    the project's preference for a maintained library over hand-rolled
    code — Pydantic is already a dependency and already models these exact
    objects.

    **The expiry condition — this is safe only while nothing patches a
    query cache from a socket frame.** Re-verified at `60aa461`:
    `lib/useLiveOrders.ts` treats a frame strictly as a *signal*, reads only
    `type`, `order.portfolio_id` and `order.instrument_id` from it, and
    refetches through TanStack Query rather than merging the payload; its
    own comment says it trusts nothing "priced, quantified or otherwise
    money-shaped". So no client compares the two shapes and drift between
    them is currently invisible rather than breaking. **If a later milestone
    ever patches the cache from a frame instead of refetching, unify the
    serialisation first** — at that point the two shapes must agree, and two
    hand-maintained copies of one contract is exactly how M2b's duplicated
    "nothing fills a pending order" copy went stale on five surfaces at
    once. Note also that the frames are *not* identical today and that is
    fine: `_order_json` carries `trigger_reason`, which `OrderOut` does not
    (item 21) — so a naive merge would already be lossy in one direction and
    over-trusting in the other.

### From the live order updates (Task 12)

19. **A fill changes cash, and no screen showing cash listens for it.**
    `useLiveOrders` invalidates orders, fills, holdings and the exit plan on
    a `fill` event — correct for the Orders screen, which has no balance
    display. But every fill also writes `cash_ledger` entries, and the
    **Dashboard and Portfolio screens both show cash** while using none of
    this wiring. Not a defect in M2d's work — Task 12's scope was the
    Orders screen, and its implementer flagged this rather than silently
    widening.

    **Sharpened by Task 16, and the prescription in the original item was
    incomplete.** It read "use the same hook on those two screens and
    invalidate whatever key their cash figure comes from". Mounting the hook
    would **not** be enough: both screens read cash from
    `useQuery(["portfolio", selectedId])`, and `useLiveOrders` invalidates
    `["orders"]`, `["fills"]`, `["holdings"]` and `["exit-plan"]` — never
    `["portfolio", …]`. Neither does `OrderTicket`'s own
    `place.onSuccess`, which invalidates `["portfolios"]` (the *list*, which
    the switcher reads) plus holdings and orders; its comment says "Cash,
    holdings and the blotter all moved", and cash is the one of the three it
    does not refresh.

    Measured in a browser for the first time by Task 16's Playwright run:
    after a buy filled, the Portfolio screen painted the **cached pre-trade**
    ₹10,00,000.00 and corrected to the true ₹9,98,738.23 only when the
    mount-time background refetch landed. That is a flash today rather than
    a persistent wrong figure, because `staleTime` is 0 and every mount
    refetches — but it is a money figure rendered wrong, and the live-event
    case (a sweep or trigger filling while the user *stays* on the
    Dashboard) has no mount to rescue it. Fix it with whichever milestone
    next touches the Dashboard, and fix both halves: mount the hook **and**
    add `["portfolio", portfolioId]` to what a `fill` invalidates.

### From the trigger-reason filter (Task 13)

20. **Both order filters hardcode their enum's values, so a new member is
    silently unfilterable.** `GET /portfolios/{id}/orders` types `status` as
    a `Literal` of `OrderStatus`'s five values and `trigger_reason` as a
    `Literal` of `TriggerReason`'s three, rather than deriving either from
    the enum. `Literal` is what earns the automatic 422 and the OpenAPI
    enum, so the choice is not wrong — but it is two sources of truth:
    adding a `TriggerReason` member leaves it accepted by the engine and
    rejected by the filter, with nothing to say so. Pattern-wide (the
    `status` filter predates M2d), and cheap to close by deriving the
    `Literal` from the enum at import time.

21. **`trigger_reason` can be filtered on but is never displayed.**
    Re-verified: `OrderOut` carries no `trigger_reason` field, so a trader
    browsing an *unfiltered* Orders list cannot tell which orders a stop,
    target or exit date caused — the filter is the only way to find out, and
    only by elimination. Out of scope for M2d, whose plan asked for
    filtering rather than display, and harmless while filtered (every
    visible row shares the reason). Worth a column or a badge whenever the
    Orders table is next touched; note that `events.py`'s frame already
    carries the field, so the data is on the wire twice over and absent only
    from the HTTP shape the table reads.

### From the cash-guard property tests (Task 15)

22. **The §4.7 property suite is `@given` over action tuples, not a
    Hypothesis state machine.** Re-verified:
    `@given(sequence=actions, gap_up=gaps)`, no `RuleBasedStateMachine`
    anywhere. The reason is not taste: Hypothesis's stateful rules are
    synchronous while every action here is async against a function-scoped
    fixture. Recorded so nobody "upgrades" it and discovers the
    incompatibility the hard way.

23. **`EXIT_DATE_SWEEP` is deliberately not among the actions.** It reaches
    the same `fire_trigger` → `execute_fill` code the shipped
    `FIRE_TRIGGER` already covers, but through a market-wide sweep whose
    cost grows with every live plan — no new guard coverage for a quadratic
    cost. Add it only if the goal becomes "every caller of `execute_fill`
    is named in the suite" rather than "every guard is exercised". For the
    record, of the five paths that can fill an order the suite now reaches
    two (`fill_at_session_open` and `fire_trigger`);
    `fill_crossing_limits`, `fire_due_exit_dates` and
    `reconcile_missed_triggers` are still outside it.

24. **Targeting the cash balance destroys sell-side coverage.** A `target()`
    metric aimed at minimising cash converges on sequences that reserve
    everything and hold nothing, so every sell action becomes a no-op —
    measured: **one trigger fired in 200 examples**. The shipped metric
    scores *headroom* instead (`target(-float(lowest_headroom))`), i.e. a
    held position against the charge of selling it, and reports nothing when
    nothing is held, so the degenerate optimum stops being optimal.
    Recorded because it is counter-intuitive and a future tuner will reach
    for the obvious metric: **the obvious metric for "find negative cash" is
    the one that guarantees you never will.**

---

## Added by Task 16 (the browser round trip and the gate)

25. **The e2e equity-curve spec re-states `market_data/indices.py`'s index
    placeholders in SQL.** `frontend/e2e/equity-curve.spec.ts` seeds the
    Nifty 50 instrument row directly (`NO-ISIN-IDX`, `NIFTY 50`, `IDX`,
    `nse_index`) because the only code that creates it,
    `ensure_index_instrument`, is reached through a Yahoo-backed ingest the
    suite must not make, and `demo_seed` does not seed an index at all. That
    is a second copy of a contract, which this note is otherwise against —
    kept because its failure mode is loud rather than silent:
    `benchmark_series` finds the index by the `NIFTY 50` symbol alone, so a
    renamed symbol leaves the benchmark empty and the spec red on its legend
    assertion. It cannot go quietly green against the wrong row. The clean
    close is to seed an index series in `demo_seed` (which would also give
    the dev stack a benchmark line it does not have today) and delete the
    SQL.

26. **`expire_due_orders` is the one order-status transition that publishes
    no event.** Re-verified at `60aa461`: `place_order` (both branches),
    `cancel_order`, both sweeps and `fire_trigger` all publish; the expiry
    sweep takes a `redis` argument **only** to narrow the watch set and
    emits nothing, so an order going `pending` → `expired` reaches a
    watching Orders screen on the next ordinary refetch rather than live.

    This was a deliberate call by Task 8 — the expiry sweep is batched
    across portfolios, so publishing from it needs the same per-portfolio
    owner-resolution the two fill sweeps had to solve, and the task's brief
    named only placement and cancellation. **The reason it is written here
    is that the decision existed only in that task's report, inside the
    working directory this milestone deletes.** After the merge it would
    have existed nowhere, and the next person to notice a status that does
    not arrive live would have had to re-derive whether it was an oversight
    or a choice. It was a choice. Closing it means resolving each expiring
    order's owner in the same batch, which is the pattern `sweeps.py`
    already carries.

27. **`demo_seed` seeds no index levels and no snapshots**, so a freshly
    seeded *dev* database draws a portfolio line with no Nifty beside it and
    the "equity curve begins once the first snapshot is recorded" message
    where the curve should be. Correct and honest, but it means the feature
    this milestone built is invisible to anyone who seeds the demo database
    and looks. Pairs with item 25 — one change closes both.

---

## Still open from M2b's note

Not re-litigated here; read `2026-10-07-m2b-deferred.md` directly. M2d
struck five of its items (F1, F2, F3, the migration round-trip
recommendation, the §4.7 Hypothesis gap) and the fills-now e2e branch, which
Task 16 exercised in a browser for the first time. Everything still unstruck
there is still open — including `opening.py`'s three uncovered defensive
branches in `crosses`, the `run_scheduled`/Redis wiring gap, and
`put_exit_plan`'s unlocked holding read.
