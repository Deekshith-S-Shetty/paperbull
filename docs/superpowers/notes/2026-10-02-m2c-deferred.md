# M2c deferred items

## Blocked on M2b (`portfolio_snapshots`, session-open fills, triggers)
- **Equity curve and "vs Nifty 50"** on the Dashboard and Portfolio screens.
  Both need `portfolio_snapshots`, which does not exist until M2b. The
  screens say plainly that this arrives with the next milestone rather than
  drawing an empty chart, which would read as broken rather than as not yet
  built.
- **Exit plans in the ticket** (target, stop, exit date) and the rupee
  loss-if-stop / gain-if-target readout. The engine cannot store or enforce
  a stop or target until M2b's trigger evaluation exists — collecting one
  from the user now, with nothing watching it, would be a lie the ticket
  tells on the engine's behalf.
- **Circuit-band display** in the ticket. No ingested source carries circuit
  data (the NSE cash bhavcopy does not, Upstox's full-mode feed does) — this
  is the same gap M2a's note already recorded for limit-price validation,
  now also affecting what the ticket could show.
- **Filter-by-trigger-reason on Orders**, and the `order_update` / `fill`
  WebSocket events. Today every screen refetches after a mutation it caused,
  which is correct but means a fill triggered elsewhere (there are none yet,
  since nothing fills a pending order in this milestone) will not be seen
  until the next refetch.

## Blocked on M3 (recommendation engine)
- **Recommendations and Track record screens**, the Arena leaderboard, the
  ticket's active-recommendation panel, and the Dashboard's "today's top
  picks" card (design §8.1).
- **A recommended badge on the watchlist.**

## Needs a new endpoint or client-side aggregation
- **Closed-trade accounting.** The Portfolio screen lists fills, not
  round-trip trades, because no endpoint aggregates buys against sells into
  a trade. A trade-level view needs either a new endpoint or client-side
  matching of fills — deliberately not attempted here, since matching logic
  of that kind is exactly the class of money arithmetic this milestone kept
  off the client.
- **Cumulative charges per portfolio.** Still unexposed — carried forward
  from the M2a note, which flagged it as cheap to add once a screen wanted
  it. The Portfolio screen now exists and would show it, but no field
  surfaces the sum.

## Deferred in the final fix wave

- **A price's real age, on the holdings table and the order ticket.** The wave
  closed the honest-*labelling* half: `lib/dataQuality.ts` maps the API's
  vocabulary to words, and `eod_close` now reads "At last close" rather than
  "Delayed", which `MAX_CANDLE_AGE = 365 days` makes actively misleading. Two
  of the four surfaces cannot reach even that, because
  `HoldingOut.data_quality` and `OrderPreviewOut.data_quality` are
  `{live, delayed, reconciled}` and neither carries the producer — the
  `eod_close` source is dropped by `routes._holding_data_quality` and never
  reaches `OrderQuote` at all. So a holding or a previewed order priced off a
  daily close is worded "Delayed" there, where the watchlist and the live price
  (which read `QuoteOut.source`) say "At last close".

  Closing it needs a source field on both schemas, plus threading
  `ReferenceQuote.source` through `quote_order` → `OrderQuote` →
  `OrderPreviewOut`.

  **This is a named follow-up in its own right, not something to bundle behind
  the timestamp.** The first draft of this entry called it "the same
  two-schema, four-surface change" as the deferred timestamp; the re-review
  corrected that and it was right to. It is two schemas and **two** surfaces —
  the other two already read a source — and its frontend half has already
  shipped here, since `priceQualityLabel(mode, source)` and
  `HoldingsTable`'s `Row.source` take the argument today and simply never
  receive one. So it is strictly smaller than the timestamp, and "a timestamp
  subsumes a source" is true only for the purpose of wording this one chip.
  Meanwhile the criterion this finding was raised against — a chip must not
  imply a freshness it does not have — remains unmet exactly where it costs
  most: a money figure on the holdings table, and the price a trade is about to
  be placed against on the order ticket.

  (Note for whoever picks it up: the fix brief asserted `data_quality` already
  distinguishes `eod_close`. It does, on `QuoteOut`. It does not on those two,
  and the implementer was right to verify rather than accept it.)

- **`format.ts` has no production consumer at all.** `formatChange` was already
  unused; routing `LivePrice` through `money.ts` (finding N1) made `formatInr`
  unused too, so the whole module is now orphaned with only its own test file
  importing it. Left in place deliberately: it is pre-existing, the brief
  excluded `formatChange` from the orphan removal, and deleting a module is a
  decision for whoever next needs a second formatter — but the next reader
  should know the module is dead rather than assume `LivePrice` still uses it.
  `routes.py:201,532`'s `slippage_pct` is the same kind of thing on the backend:
  served on every order preview, rendered by nothing.

## Found during execution, not in the original plan
- **Live tick push is never exercised end to end.** Vite's dev proxy is
  configured with a string target, which performs no WebSocket upgrade, so
  the e2e browser suite cannot receive a pushed tick — it only ever sees the
  REST-seeded quote. Pre-existing (not introduced by this milestone's e2e
  work), and fixable by moving the proxy to object form with `ws: true`.
  Until then, the tick-layering behaviour (a tick overriding a REST quote
  when it is genuinely newer) is covered only by frontend unit tests against
  a mocked socket.
- **The e2e database accumulates.** Every `make e2e` / `make check` run signs
  up fresh users into `paperbull_e2e` (about four per run) and nothing
  resets it. Bounded in practice, because every spec is scoped to the
  account it creates and never reads another spec's data — but there is no
  reset path. A `make e2e-reset` target (drop and recreate the e2e database,
  or truncate its tables) would close this.
- **The order ticket's fills-now branch has never run against a live
  server.** `trading.spec.ts`'s two branches are mutually exclusive by time
  of day, and every recorded run has happened with the market closed — so
  only the pending → cancel → reservation-released path has executed for
  real. The immediate-fill branch is verified by reading the code and by
  `tsc`, not by execution.
- **`make backfill-series` does not exist.** The market-series job only runs
  forward from whenever it is first started; there is no backfill path. This
  is why the Dashboard's price history was empty until the series was
  populated by hand during this milestone's development.
- **No error boundary anywhere in the frontend.** A render-time throw in any
  single component blanks the entire page rather than degrading just that
  region. Found while fixing the watchlist's watch/unwatch toggle: a missing
  guard there would have taken the whole stock page down over nothing worse
  than a failed watchlist request.

## A design limitation accepted, not deferred, and worth recording here
- **The live-price feed can flap between "live" and "market closed"
  overnight**, because the websocket client stays connected and
  re-authenticates its subscription every five seconds around the clock,
  independent of whether the market is open. Gating the connection to market
  hours would stop this and also look better to Upstox (a socket open ~17¾
  hours a day for a market open six is the kind of thing a broker might
  curtail), at the cost of a reconnect each morning. This is a real
  improvement, not a defect in anything this milestone shipped — the
  dishonest-while-stale *labelling* bug this surfaced is already fixed (see
  `2026-10-06-m2c-rulings.md`) — and is recorded here as an open question for
  whoever picks it up next, not as something broken today.
