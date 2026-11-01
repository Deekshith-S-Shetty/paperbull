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

  **Superseded in part by item 28's closure** — the indexing above is
  unchanged and still accurate, but the *source* is not: the benchmark now
  reads the official NSE index series from `market_series`, and
  `market_data/indices.py`'s Yahoo ingest, its `candles_daily` rows and its
  18:35 beat entry are gone. This paragraph is left standing rather than
  rewritten because it is the record of what M2d shipped; read item 28 for
  what it ships now.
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

- ~~**§8's fifth server event is named `data_status` in the spec and `feed` on
  the wire.** `ws.py:145` sends `{"type": "feed", …}`;
  `lib/useLiveTicks.ts:64` reads `payload.type === "feed"`.~~ **Closed before
  the merge by the owner's ruling: the spec is the authority and the code
  conforms.** The frame's `type` is now `data_status` on both sides in one
  commit — `TickRelay.send_data_status` (`market_data/ws.py`) and
  `useLiveTicks` — because a backend sending `data_status` to a frontend
  matching `feed` is a broken product and the two are not independently
  deployable here. Eight backend assertions and five frontend emits moved
  with them.

  The *capability* was always implemented and correct — the socket did push
  feed health, and the data-status badge was driven by it — only the event
  name a client matches on was not the one §8 publishes. It pre-dated M2d
  (`feed` is the live-prices work of M1b/M2a), which is exactly why it
  survived four milestones of per-task review: no task ever owned both the
  spec line and the wire name at once.

  **What deliberately did *not* move, because it is a different identifier
  that merely shares the word:** the Redis hash key `pb:feed`
  (`live/store.py:FEED_KEY`) — a data change, not a wire change;
  `GET /market/feed` and the `feed` field on `/quotes`' response
  (`QuotesOut.feed`) — the HTTP contract, which §8 names separately; the
  `FeedStatus` / `FeedOut` / `feed_out` symbols; and `useLiveTicks`'s
  returned `feed` field with its `["feed"]` query key. Only the frame
  discriminator was in scope.

  **Still true, and the reason this closure is thinner than it looks:**
  nothing pins the two sides *to each other*. The frontend tests hand-roll
  the frame they feed the hook, so each side is pinned only to its own copy
  of the wire contract, and no e2e spec exercises the socket's status frame
  at all (`e2e/live-prices.spec.ts` asserts the "off" badge, which comes
  from `/quotes`' HTTP `feed` field). Measured by mutation: renaming one
  side alone fails that side's own tests and nothing else. A contract test
  that drives the real `/ws` frame through `useLiveTicks` would be the thing
  that catches the next divergence; that is the shape worth adding in M3.

- **§4.5 cumulative charges per portfolio are still never exposed.**
  Derivable by summing the ledger's `charges` entries; no API field carries
  it. Already recorded in M2a's note; repeated here only because it is a
  §4.5 line and this walk is where a reader looks for one.

- ~~**§4.7 invariant 2 is still the unadjusted form.** The spec states it as
  "Σ buy fill qty − Σ sell fill qty (**adjusted for corporate actions**)".
  Re-checked at `60aa461`: `market_data/corporate_actions/service.py`
  references no `Holding` at all, so no adjustment is applied to any
  position and the unadjusted equality is the true invariant. Recorded in
  M2a's note; it is still accurate, and it is the one §4.7 clause this
  milestone's new property work did not touch.~~ **Closed by M2e**, whose
  entire purpose was this gap: before that milestone,
  `grep -rn "corporate_action" backend/src/paperbull/trading/` returned
  nothing. `trading/corporate_actions.py::apply_to_portfolio` now scales a
  holding's `qty` on every split or bonus, and
  `tests/trading/test_invariants.py`'s replay folds fills with applied
  actions in timestamp order and asserts the adjusted equality exactly —
  built in M2e's Task 3 as a time-ordered fold rather than a cumulative
  quotient (a quotient is order-blind and the spec's parenthetical is not:
  "buy 100, bonus, buy 50 more" and "buy 150, bonus" land on different true
  quantities), then sharpened once Task 6's sweep existed to read the
  per-portfolio `corporate_action_applications` table rather than
  `corporate_actions`' own global `applied_at` stamp, which a multi-portfolio
  sweep made measurably false mid-run. `test_the_replay_rounds_half_up_at_an_exact_tie`
  ties the fold's rounding to the engine's at one exact tie, and the property
  suite's own `@given(sequence=actions, gap_up=gaps, factors=factors)` reaches
  an applied action on generated sequences. Re-verified at `116d499`.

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

## Added by the fix wave (the whole-branch review's carried findings)

The whole-branch review returned three blockers and five carried items.
The blockers (F1 base dates, F2 the lost evening, F3 the index bypassing
§3.5 validation into a 500) and three of the carried (F8 the accidental
keymap exclusion, F5 the rounding mode, F6 holiday status) were **fixed**
in that wave and are not recorded here. The three below were not, and each
was **re-verified against the code at `580030b`** rather than copied from
the review's summary — which is all that survived of it; the report itself
was lost with the worktree it wrote to.

28. ~~**⏳ We built a second copy of data the project already ingests
    officially, and both render on the same Dashboard.** `resolve before
    M3.`~~ **Closed in the M2d follow-up wave** (`m2d-followups`, task 1):
    **NSE won, and the Yahoo path is gone.**

    `benchmark_series` (`trading/benchmark.py`) now reads `market_series`
    under `keys.NIFTY_50` through `series/repository.load_series`, so the
    Dashboard's Market Mood tile and the equity curve beneath it are the
    **same figure from the same source on the same schedule** — and the
    benchmark is **official exchange data** rather than a third-party
    mirror of it, with full OHLC available and a 21:30 retry it never had.
    `market_series` has no `instrument_id`, so the instrument lookup went
    with it: a GET can no longer create a row as a side effect of being
    read, and the hazard that lookup had to guard against is now
    structurally absent.

    Deleted as dead: the `index-levels` beat entry, `_index_levels_ingest`
    and its Celery wrapper, and `ingest_index_levels` with its Yahoo
    plumbing — which also **removes a daily third-party request**, in line
    with the standing constraint on upstream rate limiting. The e2e spec's
    SQL seed lost the instrument row and its placeholder ISIN/series with
    them; it now seeds one `market_series` row per day and restates only
    the series key (so item 25 above is substantially narrowed — read it
    with this closure, not on its own).

    **What was deliberately kept**, by the owner's ruling: `AssetClass.NSE_INDEX`
    and every guard built on it (`validate()`, `execute_fill`,
    `InstrumentsService.search`, the watchlist, `KeyMap.yahoo_symbols()`).
    The index *instrument* merely stops being the benchmark's source.
    `ensure_index_instrument` survives with **no production caller** —
    every caller is now a guard test that needs a persisted `NSE_INDEX`
    row — which is what makes the rest of item 30 above stale too: no
    synthetic `'NIFTY 50'` row is created in a running system any more, so
    `/system/status`'s `instruments` count is the tradeable universe again
    and `candles_daily` holds equities only. Confirmed by running the
    suite: `market_data/indices.py` is 17 statements at 100% coverage and
    nothing in `src/` imports it.

    The original finding is kept whole below, because the question it
    framed — which source is authoritative, and what happens to the other —
    is the reason the answer is shaped this way.

    Verified: `market_series_daily` already holds the **official NSE**
    Nifty 50 under `keys.NIFTY_50` (`market_data/series/keys.py:10`,
    reached through `keys.TRACKED_INDICES["Nifty 50"]`), written by
    `sync_market_series` from NSE's own index-close file on the
    `market-series-1900` schedule with a `market-series-retry-2130`
    retry. M2d added a **second**, Yahoo-sourced copy of the same index
    in `candles_daily` (`market_data/indices.py`, `^NSEI`, 18:35).

    Both are on screen at once: `DashboardPage.tsx` renders
    `<MarketMood />`, whose `MOOD_LABELS` (`live_routes.py:26`) puts the
    NSE figure in a "Nifty 50" tile, directly above `<EquityCurve />`,
    which draws the Yahoo figure. **A reader comparing the tile's
    percentage against the chart's line is comparing two sources**, which
    will differ: different vendors, different revision behaviour, and
    different schedules (19:00/21:30 against 18:35).

    **The question to settle, stated plainly: which source is
    authoritative for the benchmark, and what happens to the other?** The
    cases are not symmetric. NSE is the official source and already has a
    retry; Yahoo was chosen because the bhavcopy is equity-only, and that
    premise is true of the *bhavcopy* but was never true of the project —
    the series table was simply never looked for. Reading the benchmark
    from `market_series_daily` would also delete the index instrument row,
    its placeholder ISIN/series, the asset-class exclusions it needs
    (item 30 below), and the e2e SQL seed (item 25).

    This is a defect in the milestone's **plan**, not in any task's
    implementation: the pre-flight checked `nse_bhavcopy.py` and
    `sources/` and concluded that no ingested source carried the index,
    without ever looking for a series table. Every task downstream built
    correctly on a false premise.

    The ⏳ is the expiry condition: **this is tolerable only while nothing
    reconciles the two.** The moment anything compares them — a test, a
    status check, a user reading the tile against the chart and filing a
    bug — the divergence becomes a defect report against code that is
    working as designed.

29. **The §4.7 property suite reaches none of M2d's writers — mitigated,
    not open.** Both halves, because the first without the second reads as
    worse than it is.

    The gap: `tests/trading/test_properties.py` covers the cash guards and
    their callers, and reaches neither `write_snapshot`
    (`trading/snapshots.py`) nor `ingest_index_levels`
    (`market_data/indices.py`) — the two writers this milestone added. No
    Hypothesis-driven invariant runs against a snapshot row.

    The mitigation, and why it is a real one: the four-figure identity
    `total_value == cash + invested + unrealised_pnl` is **structurally**
    guaranteed, not merely tested. `write_snapshot` computes
    `unrealised_pnl` as `market_value - invested` from two
    already-quantised figures and `total_value` as `_money(cash +
    market_value)` from the same two, so the identity holds by
    construction for every input, including ones no generator would
    produce. The reviewer verified that algebraically and empirically
    (1001233.6500 = 987478.6500 + 12506.5000 + 1248.5000 with its own
    figures), and `snapshots.py`'s module docstring carries the worked
    example of the alternative — rounding a third independent product —
    that would leave the parts disagreeing with the whole by 0.0001.

    So the thing a property test would most want to assert cannot fail.
    What property tests would still add is coverage of the *refusals*
    (missing close, pre-close instant, zero-quantity holdings) across
    generated inputs rather than the chosen ones they have today. Worth
    doing; not worth blocking a merge for.

30. **The index's remaining non-live surfaces.** F8's fifth surface, which
    the fix wave left open after closing the four that mattered.

    What the wave **closed**: `KeyMap.yahoo_symbols()`
    (`market_data/live/keymap.py`) now excludes by `asset_class` rather
    than by the space in "NIFTY 50" happening to fail
    `yahoo_symbol()`'s regex. That was the one with teeth — measured,
    `yahoo_symbol("NIFTY50", "IDX")` returns `"NIFTY50.NS"`, so a rename
    would have put the index into the rate-limited polling loop against a
    ticker that does not exist, breaching the standing constraint not to
    trigger upstream rate limiting. `upstox_keys()` was never affected:
    `InstrumentsService.apply_upstox` already filters
    `asset_class != NSE_INDEX` (`instruments/service.py:180`), so the
    index has no `upstox_key` to map.

    What is **still open**, all cosmetic or monitoring-only now that
    neither poller can reach the index:

    - `GET /quotes` (`live_routes.py:141`) registers interest in any id
      that names a real instrument, with no asset-class filter, so a
      client that asks for the index's id adds it to the shared
      `pb:interest` set. Harmless since the fix — the streamer key-maps
      the set each poll and both key maps now skip it — but it is a
      member that can never produce a quote.
    - `status.py`'s `instruments` count is `COUNT(*)` over every
      instrument row (`InstrumentsService.count`), so it reads one higher
      than the tradeable universe.
    - `status.py`'s `candles_on_latest_date` counts every
      `candles_daily` row on the latest date, the index's included. The
      sharper version of this, **not in the review's finding**:
      `latest_candle_date` is `MAX(trade_date)` across the same table,
      and `index-levels` (18:35) runs *before* `eod-ingest`'s retries. So
      on an evening the bhavcopy fails entirely, `/system/status` can
      report today as the latest candle date with a count of 1 — which
      reads like a successful ingest of one instrument rather than a
      failed ingest plus an index level. Closing it means scoping both
      figures to `asset_class = 'nse_equity'`.

---

## Still open from M2b's note

Not re-litigated here; read `2026-10-07-m2b-deferred.md` directly. M2d
struck five of its items (F1, F2, F3, the migration round-trip
recommendation, the §4.7 Hypothesis gap) and the fills-now e2e branch, which
Task 16 exercised in a browser for the first time. Everything still unstruck
there is still open — including `opening.py`'s three uncovered defensive
branches in `crosses`, the `run_scheduled`/Redis wiring gap, and
`put_exit_plan`'s unlocked holding read.

## Found by the fix wave's re-review, after the note above was written

Two live defects whose only durable record was a per-wave report in a
git-ignored directory. They are here because this milestone **already lost one
25KB review report** to a reaped worktree: a finding that exists in one
scratch file is a finding that does not exist.

31. ~~**A portfolio holding a suspended or delisted instrument makes the
    nightly snapshot job fail every evening, forever — and the alarm it
    raises carries no information.**~~ **Closed before the merge by the
    owner's ruling: the recommended fix below, with one deviation recorded in
    `2026-10-23-m2d-rulings.md` — `in_equity_master` being false is not on
    its own proof that a close is never coming (`ensure_from_bhavcopy`
    creates instruments with the flag false, and an SME listing never enters
    `EQUITY_L` at all), so `last_traded_on` is the trigger and the master
    flag only shortens the wait: five sessions while NSE still lists the
    scrip, two once the master sync has dropped it.** The original finding
    is kept whole below, because the three rejected alternatives are the
    reason the fix is shaped the way it is.

    The fix wave made a run that writes no
    snapshot record `failed` rather than terminal `succeeded`, so a late
    bhavcopy retries instead of silently losing the evening (F2). But
    snapshots deliberately refuse to value a holding at a stale price, and
    §4.5 explicitly anticipates frozen holdings — "Suspended/delisted
    holdings: frozen, valued at last traded price, not sellable, badge
    explains" — which M2c already ships for the holdings screen. So the
    documented state produces a permanent failure.

    Probed end to end: three failing ticks every evening (18:45, 21:30,
    23:30), repeating the next day, with every *other* portfolio still
    getting its row because the raise is after the loop. Only the red light
    is global.

    **Worse than it first appears:** `/system/status` redacts a failed job's
    detail outside dev (`api/system_routes.py:14-29`) to the head before the
    first colon, so production shows `"RuntimeError"` rather than
    `snapshots=1/2`. The operator sees a red light with no cause.

    **The sharpest statement of the harm is that it re-creates F2's own
    failure mode one layer up**: once any user holds a delisted stock, the
    job is permanently red, so a genuinely late bhavcopy — the case F2 exists
    to catch — becomes invisible. The retry works and the alarm does not.

    Three candidate answers were considered and all three rejected, which is
    worth recording so they are not re-proposed:
    - *No snapshot* (today) — correct about the data, wrong about the alert.
    - *Value at last traded price* — §4.5 governs a screen where the price is
      **labelled**; stored unlabelled in a historical series it becomes the
      one number nobody can ever distinguish from a real one, against the
      standing rule that a delayed or synthetic price is never stored as
      live. A labelled variant needs a per-row staleness column
      `portfolio_snapshots` does not have — schema work, a milestone not a
      fix.
    - *Snapshot excluding the holding* — the worst, and for a subtler reason
      than understating a total: it keeps the four-figure identity
      **arithmetically** true while making it **false in meaning**, so the
      row is internally consistent, passes every invariant and every property
      test, and is wrong. A wrong number that satisfies all its own checks is
      the hardest kind to ever find.

    **Recommended fix — narrow the retryable condition, keep the data
    behaviour.** In the equity master or traded recently → the close is
    expected and has not arrived → `failed`, retryable, F2 untouched. Not
    traded for N sessions, or `in_equity_master` false → never coming → skip,
    log, count, record `succeeded` with a detail like
    `snapshots=1/2 unpriceable=1`. **Both columns already exist and are
    already maintained** (`instruments/service.py:118-119` clears
    `in_equity_master`; `:161-163` advances `last_traded_on`) — a condition
    and a detail string, not new plumbing.

    **What shipped** (`trading/snapshots.py: unpriceable_instruments` /
    `unpriceable_holdings`, `worker/tasks.py: _snapshot_portfolios`): the
    data behaviour is byte-for-byte unchanged — an unpriceable holding still
    gets **no snapshot row**, and `write_snapshot` was not touched. A
    portfolio whose every missing close is never coming is counted into the
    detail and recorded `succeeded`; one missing close that is merely late
    still raises, so F2's retry is intact. Verified by mutation in both
    directions: making every missing close retryable again fails the two new
    worker tests; making none of them retryable fails the late-bhavcopy
    retry test. The three-way distinction (not a trading day / nothing to do
    / still owed) was sabotaged in each direction too and each leg failed on
    its own.

    **Two things this did not close.** A *genuinely* late bhavcopy still
    shows production the bare exception class (`"RuntimeError"`) because
    `api/system_routes.py:_detail` redacts a failed detail to the head
    before the first colon — only the *permanent* red is gone, not the
    uninformative one; naming the exception after the condition would make
    that one word useful for a one-line change. And the windows are keyed on
    `last_traded_on`, which only advances when the bhavcopy ingests, so a
    bhavcopy outage longer than the window reads as a trading halt; the
    rulings note records the sharper signal (has the day's *equity* bhavcopy
    landed at all) and why it was out of scope.

32. ~~**`_index_levels_ingest` has the same shape of defect F2 just fixed.**
    One beat entry (18:35), its only caller passes `start=today, end=today`,
    and it records `index_levels=0` as terminal `succeeded` — so a day the
    Nifty level does not arrive is a permanent hole in the benchmark, with no
    later tick on that date and no backfill path anywhere in `src/` or
    `scripts/`.~~ **Closed in the M2d follow-up wave (`m2d-followups`, task
    1) — and it was never fixed. It disappeared with the job**, exactly as
    the paragraph below predicted: item 28's decision went to the official
    NSE series, so the whole Yahoo path was deleted and the defect went with
    it rather than being repaired. Nothing records a terminal `succeeded`
    for a missing index level any more, because nothing ingests one.
    `market_series_sync` owns that series and already raises `SkipJob` when
    the file is not published, with a retry on the same IST date
    (`market-series-retry-2130`) — which is the behaviour this item was
    asking for.

    One consequence worth stating rather than leaving to be rediscovered:
    the official series lands at **19:00, after** the 18:45 snapshot, where
    the Yahoo tick ran at 18:35 **before** it. That is not a regression and
    needs no reordering — the two series are joined at *read* time by
    `GET /portfolios/{id}/snapshots`, so between 18:45 and 19:00 the chart
    shows a portfolio point with no benchmark point beside it, which
    `benchmark_series` draws as a gap at the right-hand edge. It cannot
    disturb the shared base either, which is the *earliest* date both series
    have, never the latest. `tests/worker/test_worker.py` still pins the
    schedules' real IST firing instants and deliberately no longer asserts
    an ordering between them; its comment says why.

    Deliberately not fixed, for two reasons worth keeping. The blast radius
    is a comparison *backdrop* rather than the user's money record: it can
    only ever degrade the picture, never produce a wrong figure, because
    `benchmark_series` omits the missing day, the chart draws a whitespace
    break, and the shared-base logic skips dates the index lacks — all
    pinned by tests. And **fixing it may be work thrown away**: item 28
    records that the project already ingests the *official NSE* Nifty 50 at
    19:00 with a 21:30 retry, so if that source wins item 28's decision this
    entire Yahoo path disappears along with the defect. Resolve as part of
    item 28, not before it.

33. ~~**§4.5's "suspended" state has no writer — nothing in the codebase ever
    sets `Instrument.is_suspended`.** Verified: twelve readers across
    `src/`, and the only two assignments are response-serialisation kwargs
    (`market_data/routes.py:51`, `trading/routes.py:482`) copying the column
    into an output model. No ingest path, no sync job, no admin route sets
    it. So the state is reachable today only by hand-editing the database.~~
    **Closed in the M2d follow-up wave (`m2d-followups`, task 2): the flag now
    has a writer, and the state is reachable end to end.**

    §4.5 specifies it plainly — "Suspended/delisted holdings: frozen, valued
    at last traded price, not sellable, badge explains" — and the behaviour
    around it was already **fully built**: `validate()` refuses an order,
    `execute_fill` refuses a fill, the two sweeps skip the holding, M2c's
    holdings screen renders the badge, and item 31's whole trade-off
    discussion turns on this flag. All of it correct, all of it guarding a
    condition production could not produce. **No reader was changed.** This
    supplied the input only.

    **What the flag now means, exactly:** *NSE has withdrawn this ISIN from
    `EQUITY_L.csv`* — the file NSE titles "securities available for trading"
    in the equity segment. The writer is the **transition** out of that list,
    not the off-master state: `sync_equity_master`
    (`instruments/service.py`) sets `is_suspended=True` in the very same bulk
    `UPDATE` that already cleared `in_equity_master`, whose `WHERE` is
    `in_equity_master IS TRUE AND isin NOT IN (master)`. An ISIN that
    reappears in the master is unfrozen in the same sync (reported as
    `unsuspended=N` on the job line), because a suspension that lifts and
    leaves the position frozen is a position stranded for good. It rides
    `instruments_sync`'s existing 08:00 IST schedule and its existing
    payload: **no new upstream request.**

    **Why the transition and not the state** — and this is the trap four
    milestones' worth of readers would have walked into. Measured against the
    real `EQUITY_L.csv` on 2026-10-28 (2,618 rows, series EQ/BE/BZ only)
    against a real bhavcopy: **476 SME lines (series SM/ST) and ~355
    EQ-series ETFs and fresh listings traded that day while appearing nowhere
    in the master**, and `ensure_from_bhavcopy` creates exactly those with
    `in_equity_master` false. Keying on the state would have frozen every one
    of them — a live holding a user owns, made unsellable. The
    `in_equity_master IS TRUE` clause is what makes it a transition: a row
    that was never in the master is never touched. `snapshots.py` draws the
    same distinction, for the same reason, and says so.

    **Alternatives weighed and rejected**, so nobody re-litigates them from
    scratch:

    - *A surveillance stage (ASM/GSM).* **Rejected: no stage means halted.**
      A GSM-flagged scrip still trades, under price bands, 100% margin or a
      periodic call auction. Worse, `gsmStage` in the live payload is not the
      graded I–IV scale at all — the ASM/GSM fixtures carry `"LXII"`
      alongside `survCode "IBC - Receipt & GSM 0 (62)"`, i.e. the surveillance
      code's own index. And measured: all 33 BZ-series scrips in the bhavcopy
      (BZ *is* the non-compliance T2T series) are present in the master.
      Surveillance relegation does not remove a security from EQUITY_L, which
      is precisely why removal is the stronger event.
    - *A dedicated NSE suspension list.* **Rejected on the standing no-new-
      upstream-request constraint.** What NSE publishes is a listing-
      compliance report behind the JS site and per-security circulars as
      PDFs — not a stable structured file on the `nsearchives` path the
      project already uses, and the project ingests neither HTML reports nor
      PDFs.
    - *Prolonged absence of trades.* **Rejected as a sole signal.** It is
      what item 31 settled on for a *different* question, and the blast
      radii are not comparable: there, a false positive costs a gap in a
      chart; here it makes a tradeable holding unsellable. The window would
      also have to tolerate genuinely illiquid scrips (60 master EQ rows did
      not trade on the sample day), and `last_traded_on` only advances when
      the bhavcopy ingests — so a bhavcopy outage longer than the window
      would freeze the entire book. Item 31's own note already records that
      weakness for the milder consequence.

    **The guard that came with it, and the measurement that justifies it.**
    `sync_equity_master`'s clear is unconditional, so `sync_instruments` now
    refuses a payload that parsed to zero listings — the same shape and the
    same reasoning as `sync_calendar`'s and `sync_instrument_details`'
    existing guards. Not optional housekeeping: measured with the guard
    removed, an `<html>Access Denied</html>` body froze **3 of 3**
    instruments and the job reported `succeeded`. This change escalated the
    blast radius of a hazard that was already latent (before it, the same
    payload silently cleared `in_equity_master` market-wide), which is why
    the guard belongs to this commit.

    **The deliverable is reachability, proven through the real ingest.**
    `tests/trading/test_suspension.py` drives an actual `EQUITY_L.csv` over a
    mocked transport through the real `instruments_sync` job, then asserts a
    sell order is refused (`validate()`) and a due exit-date plan is skipped
    by `fire_due_exit_dates` — and then re-ingests the restored listing and
    asserts the same order is accepted and the same sweep fires, so neither
    half can pass vacuously. Mutation-confirmed in seven directions, every
    one seen to fire: dropping `is_suspended=True` from the bulk `UPDATE`
    (4 tests); keying on the off-master state instead of the transition (the
    SME assertion itself, not merely a count); deleting the clearing branch
    (3 tests, including the stranded-position half of the e2e); removing the
    zero-listings guard; and neutering each of `validate()`'s,
    `fire_trigger`'s and `execute_fill`'s own guards.

    **What this writer still cannot see, stated rather than implied.** Two
    false negatives, both structural:

    - **An SME holding can never be frozen by it.** SME securities (SM/ST)
      are never in `EQUITY_L` — NSE publishes them separately — and
      `validation.py` lets a user trade them with a warning. Covering them
      needs the SME list, i.e. a new upstream source.
    - **A short suspension NSE rides out without withdrawing the line is
      missed.** A few days' halt, or a relegation to BZ, keeps the ISIN in
      the master. What is caught is the exchange withdrawing the security,
      whatever the cause — suspension, compulsory or voluntary delisting, a
      merger retiring the line — which is the set of causes §4.5's
      consequence ("frozen, valued at last traded price, not sellable") is
      the same for.

    One residual false positive is left deliberately unguarded and is the
    thing to watch: a *partially* truncated master (not empty, so the zero
    guard misses it) would freeze whatever it omits. **The fix is
    corroboration from `last_traded_on`, and nothing else** — refuse to
    freeze an instrument that has traded in the last session or two. The
    column already exists on the model
    (`market_data/instruments/models.py:38`) and `mark_traded` already
    maintains it on every bhavcopy ingest, so it needs no migration and no
    upstream request; the one genuine obstacle is the **calendar access
    `sync_equity_master` cannot currently reach**, which is what "the last
    session or two" has to be counted in. (A window constant is the smaller
    half of the same problem, and the two sibling guards both deliberately
    chose not to invent one.) A good early-M3 item; not invented here.

    A plausibility bound on the *removal count* was carried here as the
    cheaper version of that idea. **The follow-up review measured it useless,
    so it is struck** (review finding F2). A payload keeping the real header
    but losing rows parses non-empty, slips the zero guard, and freezes every
    omitted ISIN — and while truncating to one row froze 2 of 3, a **single
    dropped line froze exactly that one instrument and reported
    `removed_from_master=1`, which is precisely what a real day looks like.**
    So a bound on the count provably cannot catch the narrow case: it cannot
    separate one spuriously dropped line from one ordinary delisting, and the
    narrow case is the likelier one. Carrying it alongside a corroborator
    that does work would only invite someone to implement the cheap one.

    Two further findings from the same review, both about where a guard sits
    rather than what it checks:

    - **The zero-listings guard lives in the job, not the writer** (F3).
      `market_data/demo_seed.py:39` is a second caller that reaches
      `sync_equity_master` directly and so bypasses `sync_instruments` and
      its guard entirely: the reviewer passed `[]` straight through it and
      **froze 3 of 3 instruments.** Safe today only because the committed
      demo fixture has three rows and is read from the repo rather than
      fetched — the invariant is simply not enforced where the damage is
      done. Asserting it in `sync_equity_master` as well is the narrow fix;
      the only reason it was written in the job is the symmetry with
      `apply_surveillance`'s zero-flag guard, which has no second caller.
    - **A false-positive freeze never self-corrects** (F4).
      `ensure_from_bhavcopy` deliberately never touches `is_suspended` — it
      must not become a second writer of the flag — so an instrument frozen
      by a dropped line **stays frozen while it demonstrably still trades in
      the bhavcopy**, with nothing anywhere surfacing the contradiction. Only
      the 08:00 master sync can lift it, and only once NSE's file carries the
      line again. That is the truncation residual above seen from the other
      end, and `last_traded_on` corroboration closes both: **one fix, two
      findings.**

    Found by the implementer of the owner's two pre-merge fixes while working
    out what actually signals "this close is never coming" — which is the
    useful framing: the *reason* item 31's narrowing could not key on
    suspension is that suspension was not a signal anything emitted. It keys
    on `last_traded_on` instead, which is maintained, and **it still should**
    — this writer is correct for "is this instrument frozen?" and is not the
    right answer to "is this close coming?".

    Not a defect in any milestone's work — no milestone owned populating it —
    but it was the kind of gap that looks closed from every direction: the
    guards existed, the tests passed against hand-built fixtures, and the
    screen rendered.
