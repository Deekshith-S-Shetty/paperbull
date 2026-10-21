# M2a deferred items

## Blocked on data we do not ingest
- **Circuit bands.** §4.1 wants limit prices validated against the circuit band
  and §4.2 wants buys blocked at the upper circuit. We ingest no circuit data:
  the NSE cash bhavcopy does not carry it, and Upstox's full-mode websocket feed
  does. Sourcing it is an M2b/M3 decision. Until then the validation is skipped
  and no order is circuit-locked.

## Correctness items worth a look before M2b builds on them
- ~~**`align_to_tick` / `apply_slippage` take `direction` / `side` as bare `str`**
  and silently treat an unrecognised value as sell/down rather than raising.
  Every caller passes an enum constant today, so the risk is low — but the
  consequence is a *silently mispriced fill*, which is out of proportion to how
  small the guard would be. M2b adds new callers (trigger evaluation), which is
  when this stops being theoretical.~~
  **Closed in M2b** (Task 1): both functions now raise `ValueError` on a value
  they do not recognise (`trading/pricing.py:49` and `:72`) instead of
  defaulting to sell/down. Fixed first, deliberately, *before* the trigger
  callers that would have made a typo there a silently mispriced fill.

- ~~**`fills.execute_fill`'s reservation-release branch is unreachable in M2a.**
  Within one `place_order` call an order either fills immediately (and never
  reserved) or goes pending and reserves (and never reaches `execute_fill`).
  It is unit-tested directly in `test_fills.py` but has no integration path.
  M2b's session-open fill and trigger paths are its first real callers, so it is
  deliberately kept rather than deleted — but it has never run in anger.~~
  **Closed in M2b** (Tasks 5 and 6): `fill_at_session_open` fills orders that
  reserved cash at placement, so `fills.py:148-156`'s release now runs on a
  real integration path, and Task 6's `SESSION_OPEN` action puts it inside the
  §4.7 property test's cash reconstruction rather than only in a unit test.

- ~~**Invariant 4's "no order fills twice" is currently a schema guarantee**
  (`fills.order_id UNIQUE`) rather than something the property test can stress,
  because no sequence of `place_order` / `cancel_order` can attempt a second
  fill. M2b's trigger engine is the first caller that can, and that is when the
  property test's fourth invariant starts earning its keep.~~
  **Closed in M2b** (Task 6): `test_invariants.py` gained a `SESSION_OPEN`
  action that runs `fill_at_session_open` itself, interleaved by Hypothesis, so
  a sweep run twice over one order — or racing a `CANCEL_OLDEST` about to touch
  it — is now a generated state. The sweep's own `status == PENDING` predicate
  is what that stresses; the unique index is no longer the only thing standing
  between the engine and a double fill.

- **`IST` is the hard-coded day boundary.** `place_order` derives its trading
  date, and `fills` derives the once-per-day DP-charge window, from an IST
  midnight. That is correct for NSE and matches the rest of the codebase, but a
  24/7 asset class's day boundary is not IST. If a day-boundary hook is ever
  added to `MarketSessions`, those are the call sites.

- **The charge path has no asset-class dimension.** `charge_rates` is keyed on
  `effective_from` alone (uniquely), `rates_for` takes only a date, and every
  `ChargeRates` field is an NSE-equity concept (`stt_pct`, `stamp_duty_pct`,
  `dp_charge`, ...). Nothing can reach it with a non-equity instrument today,
  because validation rejects an unknown asset class first — but a per-asset-class
  fee schedule needs a schema change, since `effective_from` would have to become
  a composite key with the asset class. Build it before the first non-equity
  fill, or that fill will be charged securities transaction tax and a depository
  fee. The recipe in `market_data/sessions.py`'s module docstring now says so.

## Performance, when it starts to matter
- **`market_open()` reloads the whole trading calendar from Postgres on every
  streamer poll cycle** (roughly every three seconds). Pre-dates M2a. Cache it
  per trading day.

- **No pagination on `GET /portfolios/{id}/orders`, `/fills` or `/holdings`** —
  an active portfolio's entire history comes back in one response. Fine at M2a
  scale; a `limit`/`cursor` belongs with the blotter UI.

- **`_holdings_out` loads whole `Instrument` rows** where `id` and `symbol` would
  do. One query either way, so this is cosmetic.

## Next milestone (M2b)
- ~~Session-open fills for orders placed while the market was closed.~~
  **Closed in M2b** (Task 5): `trading/sweeps.py`'s `fill_at_session_open`,
  scheduled on Celery Beat, fills a queued market order at the next session's
  opening price ± slippage and labels the fill by the open's own data quality,
  never `live`.
- ~~Exit plans, tick-driven stop-loss / target / exit-date triggers, and
  streamer-restart reconciliation.~~
  **Closed in M2b** (Tasks 7-14): `trading/exit_plans.py` (the plan service and
  its Redis watch set), `trading/triggers.py` (tick, open and candle
  evaluation, `fire_trigger`, the exit-date sweep) and
  `trading/reconcile.py` (replay since the last evaluation, fills marked
  `reconciled`), wired to the tick stream and the opening bell by the
  streamer.
- ~~Scheduling `expire_due_orders` on Celery Beat. The function exists, is tested,
  and holds the portfolio-then-order lock order the rest of the engine uses —
  but nothing calls it yet, so DAY and GTC validity are enforced only when
  something does.~~
  **Closed in M2b** (Task 2): registered in `worker/tasks.py` and
  `worker/celery_app.py`'s beat schedule, so DAY and GTC validity are now
  enforced by something that actually runs.
- ~~`reset_portfolio` archives a portfolio **without cancelling its pending
  orders**, so their reserved cash stays deducted from a read-only portfolio
  until something expires them there. Nothing in M2a can fill those orders, so
  it is inert today, and the ledger still reconciles (the reconstruction counts
  reservations against pending orders regardless of portfolio status).~~
  **Closed in M2b** (Task 3): `reset_portfolio` cancels each pending order and
  releases its reservation before archiving. Fixed *before* Task 5, which is
  the thing that would otherwise have filled those orders on a portfolio the
  user can no longer see or act on.
- ~~**`HoldingOut.last_price` reads only the tick store**, so a token-less
  deployment can book a fill at an end-of-day close and then show
  `market_value: null` for the resulting holding. The fix is a *batched*
  end-of-day fallback — `pricing.reference_quote` is per-instrument, so using it
  here would trade one tick-store batch for an N+1 on Postgres. It belongs with
  the M2c holdings screen that renders it, and it must arrive with the
  `data_quality` label so a fallback price is never mistaken for a live one.~~
  **Closed in M2c** (Task 15): `market_data.last_known.last_known_quotes`
  synthesises a `Quote` from the last daily candle, batched with one
  `DISTINCT ON` query regardless of holding count, labelled `delayed` /
  `eod_close` so the fallback is never mistaken for a live price. The
  `data_quality` field itself had already landed in one of M2a's own fix
  rounds; what this milestone closed was the batched fallback and the
  holdings screen that renders it.
- ~~`portfolio_snapshots` and the Nifty 50 benchmark comparison.~~
  **Closed in M2d** (Tasks 3-7, 10, 10b and 11): `portfolio_snapshots`
  (migration `0017`) is written each evening by `trading/snapshots.py`'s
  `write_snapshot`, scheduled at 18:45 IST after the bhavcopy lands, valuing
  every holding at that day's own `candles_daily.close` and writing **no row
  at all** when a close is missing rather than one off a stale price. The
  Nifty 50 exists as an instrument with `asset_class = nse_index`
  (`market_data/indices.py`), its levels ingested from Yahoo's `^NSEI` at
  18:35 IST into the same `candles_daily` upsert the bhavcopy uses.
  `GET /portfolios/{id}/snapshots` serves both series with each already
  indexed to base 100 **server-side** in `Decimal`
  (`trading/benchmark.py`), and `components/EquityCurve.tsx` draws them on
  one shared price scale on both Dashboard and Portfolio, a missing index
  level rendering as a gap rather than a zero or a carried-forward value.
- ~~`order_update` / `fill` / `trigger_fired` WebSocket events.~~
  **Closed in M2d** (Tasks 8, 8b, 8c, 9, 9b and 12): `trading/events.py`
  publishes all three event types to a Redis channel stamped with the owning
  user, every publish wrapped so a Redis fault can never fail a committed
  order; `market_data/ws.py`'s `OrderRelay` relays them over the existing
  `/ws` to that user's own sockets only, with no instrument subscription
  required; and `lib/useLiveOrders.ts` makes the Orders screen live by
  treating a frame as a signal to refetch rather than as data to merge.

## Still open, and no longer theoretical

Two of the correctness items above were written as "low risk today, real
once a second asset class exists". **M2d added that second asset class** —
`AssetClass.NSE_INDEX` (Task 1), the first this project has ever had beyond
`nse_equity` — so neither is theoretical any more:

- **`IST` is the hard-coded day boundary** (above). Still open.
- **The charge path has no asset-class dimension** (above). Still open.

The index happens not to exercise either gap, and that is luck rather than
design: an index is never traded (four guard sites refuse it — `validate`,
`execute_fill`, instrument search and the watchlist) and so never charged,
and its levels are published across the same hours as the cash market that
prices it, which is why `sessions_for` hands it `NseSessions` unchanged.
What makes both live is the **third** asset class: a *tradeable* 24/7 one,
whose day boundary is not IST midnight and whose fee schedule is not STT
plus a depository charge. Build the day-boundary hook and the composite
`(asset_class, effective_from)` key before that instrument's first fill, not
after.

## Spec §4 requirements not built and not otherwise listed

Found by reading §4 against the code at the end of the milestone, so that a
reader of this note is not left believing M2a covered §4 completely.

- **Cumulative charges per portfolio (§4.5) are never exposed.** The figure is
  derivable -- sum the ledger's `charges` entries -- but no API field carries
  it, so the Portfolio screen cannot show "you have paid ₹X in charges" without
  a new query. Cheap to add whenever that screen wants it.
- ~~**A suspended or delisted holding has no explanatory badge (§4.5).** The
  engine half holds: such an instrument is not sellable (validation rejects it)
  and the holding is valued at its last known price. The missing half is the UI
  that tells the user *why* the position is frozen, which belongs with the M2c
  holdings screen.~~ **Closed in M2c's final fix wave** (finding I3): the
  holdings route publishes `HoldingOut.is_suspended` off the instrument it
  already loads for the symbol, and both surfaces that can show a frozen
  position render a "Suspended" chip — `HoldingsTable` on the row and
  `StockPage` beside the SME and T2T badges it was already rendering. It did
  not ship with the milestone and was in no deferred note, which is why the
  whole-branch review found it rather than a per-task one.
- **Model portfolios (§4.6) are infrastructure only.** `portfolios.kind` and
  `PortfolioKind.MODEL` exist and the engine is indifferent to which kind it is
  trading, but nothing creates a model portfolio: that needs the Strategy Arena
  entrants of §5.7, a later milestone.
- **Invariant 2 is the unadjusted form.** §4.7 states it as "holding qty = Σ buy
  fill qty − Σ sell fill qty (adjusted for corporate actions)". M2a models no
  corporate actions at all, so the property test asserts the unadjusted
  equality. When bonuses and splits arrive, that invariant and the property
  test both need the adjustment term.

## Test-shape notes, for whoever touches these next
- The invariant property test's cash reconstruction re-derives turnover with the
  same formula as `fills.py`, and because both seeded prices are round rupee
  figures the rounding mode never engages — so a rounding-mode bug would escape
  it in both places at once. Noted in the test's own comment.
- `expire_due_orders` is not backstopped by the property test (its clock never
  advances); it is covered in `test_orders.py`.
- `ChargeBreakdown.to_json` is exercised only indirectly, through the stored
  `Fill.charges` column.

- The invariant property test trades two instruments (₹1,250 and ₹2.00) and
  funnels cash down, and it does reach balances as low as ₹3.25 -- below the
  ₹13.34 at which a one-share sale of the cheap scrip overdraws a portfolio.
  But it does **not** reliably generate the sale at that moment: with both
  negative-cash guards deliberately removed, 400 examples still passed. The
  guards are therefore pinned by deterministic tests
  (`test_a_penny_sell_cannot_overdraw_the_portfolio` end to end, plus unit
  tests on `validate` and `execute_fill`), all three verified to fail when the
  guards are removed. Treat the property test as cover for *unknown* bugs of
  this class, not as the guard for this one.
- Migration downgrades are not exercised by any test. All four of 0011-0014
  drop in correct dependency order by inspection, but nothing runs them.

## Carried from M1b
- Cross-process source health on the status page.
- WebSocket-relay instrument-id validation. `/quotes` and now `POST /orders`
  both validate ids against `instruments` before registering interest; the relay
  still does not.
- A mixed-source minute bar is labelled by whichever producer set its close.
