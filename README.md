# PaperBull

Practice investing on Indian markets (NSE) with real market data and virtual money.
Design: `docs/superpowers/specs/2026-09-14-paperbull-design.md`.

## Prerequisites
- Docker Desktop (running)
- [uv](https://docs.astral.sh/uv/) with Python 3.12 (`uv python install 3.12`)
- Node 20+

## First-time setup
```bash
cp .env.example .env
cd backend && uv sync && cd ..
cd frontend && npm install && npx playwright install chromium && cd ..
npm --prefix frontend/tools/openapi-gen ci
make seed-calendar
```
`frontend/tools/openapi-gen` is a separate, self-contained npm package (its own lockfile) that
generates `frontend/src/api/schema.ts` from the backend's OpenAPI schema. It lives outside
`frontend/` proper because `openapi-typescript`'s `typescript@^5.x` peer range conflicts with this
repo's `typescript@^7.0.2` — isolating it avoids that conflict entirely. `make api-types` (and
therefore `make check`) installs it automatically if missing, so this step is optional but saves
the first `make check` a redundant `npm ci`.

## Run locally
```bash
make dev-api   # terminal 1: API on http://localhost:8000
make dev-web   # terminal 2: app on http://localhost:5173
```
Both reload on save. `make dev-api` runs `alembic upgrade head` first, so a fresh
database gets its schema; `make dev-web` is Vite, so the browser hot-reloads.
Postgres and Redis come up in Docker (`make up`), everything else runs on the host.

### Or the whole stack in containers, also reloading
```bash
make dev-stack        # api, worker, beat and streamer, with autoreload
make dev-stack-logs   # tail them
make dev-stack-down   # stop
make dev-stack-build  # only needed when dependencies change
```
This mounts `backend/` into each container and installs the project editable, so a
saved file restarts the affected service without a rebuild — uvicorn reloads itself,
and the Celery worker, beat and the streamer are wrapped in `watchfiles` because
Celery dropped its own reloader in 4.x. See the comments in `docker-compose.dev.yml`
for why the virtualenv has to live outside `/app` for this to work.

Plain `docker compose --profile full up -d` still runs the production-shaped
images with no mounts and no reloading.

`make check` (including its e2e specs) runs its own API and Vite server on
ports 8001/5174, against its own `paperbull_e2e` database and its own Redis
logical databases — it never touches whatever `make dev-api` / `make
dev-stack` / `make dev-web` already have running on 8000/5173, so there is
nothing to stop first.

## Quality gate
```bash
make check     # ruff, mypy --strict, pytest (+coverage), typecheck, vitest, playwright
```

`make coverage-domain` holds the domain packages -- `market_data`, `trading`,
`research` and `sentiment` (added M3b) -- to a 90% floor **each**, asserted
separately rather than as one figure over their union. A small package cannot
move a combined percentage far enough to trip it, so a union gate would let a
new package regress by more than half while still reporting green. A new
package gets its own floor rather than lowering the gate to admit it.

## Market data (M1a)

End-of-day data comes from official NSE files: Bhavcopy (prices), full bhavdata (delivery %),
`EQUITY_L.csv` (stock list), and NSE's corporate-action and holiday APIs.

```bash
make seed-demo                                # offline demo: 3 days for 4 stocks (used by e2e)
make backfill START=2016-09-16 END=2026-09-15 # real 10-year backfill (resumable; ~1 request/0.5 s)
make dev-worker                               # Celery worker
make dev-beat                                 # schedules (IST): calendar Mon 07:00, corporate actions 07:30,
                                              # instruments 08:00, EOD ingest 18:30 + retries to 23:00,
                                              # session purge 03:15
make api-types                                # regenerate frontend API types after backend schema changes
```

Every job run is recorded in `job_runs` and shown on **System status**. Rows that fail validation are kept in
`quarantined_rows` and never overwrite good data.

## Live market data

PaperBull shows prices from three sources, in this order:

| Source | When it is used | Freshness | Needs |
|---|---|---|---|
| Upstox WebSocket (`upstox_ws`) | An Analytics Token is configured and the market is open | Live ticks | Free Upstox account |
| Upstox REST (`upstox_rest`) | The websocket is down or reconnecting | ~1 s polling | Same token |
| yfinance (`yfinance`) | No token, or Upstox is failing | 15-minute delayed | Nothing |
| Replay (`replay`) | Offline development and the e2e suite | Synthetic, from the last daily close | Nothing |

The badge next to every price says which one you are looking at — 🟢 Live,
🟡 Delayed, 🔴 Stale, ⚪ Market closed. **Nothing here needs a broker token**:
without one, PaperBull runs on NSE end-of-day archives plus delayed Yahoo quotes,
and `make seed-demo` also seeds a few synthetic replay ticks so a fresh
database shows a price and a "Replay" badge with no streamer running at all.
The badge never prints a producer's own name at you: `eod_close` reads "At last
close", `replay` reads "Replay", and a genuinely delayed feed reads "Delayed"
(the full detail is in the badge's tooltip).

### Getting an Upstox Analytics Token (optional, free)

1. Sign in at <https://account.upstox.com/developer/apps> with your Upstox account.
2. Create an **Analytics Token** (read-only, valid one year — not an API app).
3. Put it in `.env` as `PAPERBULL_UPSTOX_ACCESS_TOKEN=…` and set
   `PAPERBULL_UPSTOX_TOKEN_EXPIRES_ON=YYYY-MM-DD` so the app can warn you a
   month before it lapses.
4. `docker compose up -d --force-recreate api worker streamer`.

The token is read only by the API, worker and streamer containers. It is never
sent to the browser and never written to a log.

### Running the streamer

```bash
make streamer                                # follow the logs
PAPERBULL_LIVE_SOURCE=replay make streamer   # synthetic ticks, no network
PAPERBULL_LIVE_SOURCE=off docker compose up -d --force-recreate api worker streamer  # no streaming at all
```

`PAPERBULL_LIVE_SOURCE` is `auto` by default: Upstox if a token exists, else
yfinance, else replay. See `.env.example` for the poll interval, quote/interest
TTLs and the stale-after threshold that control how the feed behaves.

## Paper trading (M2a, M2b)

Every portfolio starts with ₹10,00,000 of virtual cash. Cash is never a stored
column -- it is the running sum of an append-only ledger, so no code path can
silently drift a balance that no database constraint protects. `POST
/portfolios/{id}/reset` archives the old portfolio read-only (its orders and
fills stay visible, but nothing can trade through it again) and hands back a
freshly funded one under the same name; resetting a portfolio that is already
archived is refused rather than quietly minting a second fresh one.

**Orders.** Market and limit orders are supported, DAY or GTC (30 days), for
NSE delivery equity only: there is no intraday product, and a sell can never
exceed the quantity you hold -- short selling is not supported. An order fills
for its full quantity or not at all; there are no partial fills. Placing an
order while the market is closed is not an error: it is accepted and left
`pending` until the next session opens.

**A pending order does fill on its own, three ways.** A market order fills
immediately when placed during market hours, and a limit order fills
immediately if it already crosses the market. An order that cannot fill at
that instant is picked up later by one of:

- **the session-open sweep**, which fills queued market orders at the next
  session's *opening* price (a buy slipped up, a sell slipped down) and any
  limit order the open has already crossed -- at the open itself, with no
  slippage, never at the limit;
- **the tick path**, which fills a pending limit order the moment a tick
  reaches its limit, at the tick price, with no slippage;
- **expiry**, which runs every ten minutes through the session and closes out
  DAY orders (expired at 15:30) and GTC orders (30 calendar days), releasing
  their reserved cash.

The session-open sweep runs at 09:17 IST rather than 09:15: the opening price
is the first minute bar's `open`, so that minute has to close and the
aggregator has to flush it. Two minutes late at the real opening price beats
instant at a price that is not the open.

A fill is always labelled with the quality of the price it used -- an
opening price resolved from a daily candle is `delayed`, never `live`.
Nothing synthetic or stale is ever recorded as a live fill.

**Fill pricing and slippage.** A fill prices off the latest live tick if the
streamer has one, or the last daily close otherwise -- the same source
`reference_quote` uses everywhere prices are shown (see *Live market data*
above). A market order also pays slippage: `0.05% + 10% x (order value /
20-day average traded value)`, capped at 3%, always **against** the trader --
a buy's price moves up, a sell's moves down, never in the trader's favour. The
slipped price is then aligned to the instrument's tick size, again always
against the trader (a buy rounds up to the next tick, a sell rounds down). A
limit order never slips: it either crosses the market and fills at its own
limit or better, or stays pending.

**Exit plans.** A holding can carry one exit plan: a stop-loss, a target, an
exit date, or any combination of the three. A plan is not an order -- nothing
is resting at the exchange -- it is a standing instruction the engine
evaluates, and when one of its levels is reached it places an ordinary market
sell for the whole holding and stamps that order with the reason it fired
(`stop_loss`, `target` or `exit_date`), so every triggered exit is traceable
to the rule that caused it. A plan is set from the order ticket alongside a
buy; buying more of a stock that already has one prompts you to keep or
replace it. A partial sell keeps the plan for the remaining quantity, and a
position reaching zero -- however it got there, by hand or by its own stop --
spends its plan, so a later re-buy of the same stock never inherits a stop
set for a position you no longer had.

How a plan is evaluated:

- **On every tick** for instruments that are actually watched. A tick for an
  instrument with no exit plan and no pending limit order opens no database
  session at all; the watch set is a Redis set rebuilt from Postgres every
  five minutes, so a plan is never watched on trust.
- **On the opening price**, which is where gaps are handled. A stop the market
  gapped straight through fills **at the open, not at the stop** -- the stop
  price never traded, and filling there would invent money the trader never
  had. A gapped stop also sells *before* any queued buy on the same instrument
  adds to the position.
- **At 15:20 IST** for exit dates, on the last trading day at or before the
  date -- so a Saturday exit date fires on the Friday, ten minutes before the
  close, while there is still a session to fill in.
- **On streamer restart**, by replaying the candles since the last evaluation.
  A stop breached while the streamer was down still fires, priced from the
  *earliest* breaching candle rather than the latest price, and the resulting
  fill is labelled **`reconciled`** so it is never mistaken for one booked
  live at the time it happened.

Where a single candle contains both the stop and the target, the **stop** is
assumed to have come first. That is deliberately the pessimistic reading: with
candle-only data the order of the two is unknowable, and guessing the
profitable one would flatter every backtest the platform produces.

Two triggers racing on one plan produce exactly one fill, enforced by a
partial unique index on pending trigger orders rather than by a check the
database could let two callers pass at once. A trigger on a holding a manual
sell has already closed is a quiet no-op, not an error on the tick path.

**Circuit-band gating is not implemented.** The spec asks for a buy at the
upper circuit (or a sell at the lower) to stay pending rather than fill, and
for a triggered sell blocked by a circuit lock to retry each tick. Neither is
built, because no source this project ingests carries circuit bands -- the NSE
cash bhavcopy does not have them. Until that data is sourced, no order here
can be circuit-locked, and an order the real exchange would have frozen fills
normally. See `docs/superpowers/notes/2026-10-07-m2b-deferred.md`.

**Charges** model a real, zero-brokerage discount broker on NSE delivery
equity:

| Charge | Rate | Side |
|---|---|---|
| Brokerage | ₹0 | both |
| STT | 0.1% | both |
| Exchange transaction charge | 0.00297% | both |
| IPFT | 0.0001% | both |
| SEBI turnover fee | ₹10 per crore | both |
| Stamp duty | 0.015% | buy only |
| GST | 18% of (brokerage + exchange + IPFT + SEBI) | both |
| DP charge | ₹15.34 | sell only, once per scrip per portfolio per day |

Rates live in the `charge_rates` table, effective-dated and seeded by
migration `0013` from 2020-01-01 -- a rate change, or an entirely different
broker's fee schedule, is a new row rather than a code change. Every
component is quantized to paise before the total is summed, so a stored
charge breakdown always adds up to exactly what the fill deducted from the
ledger.

A sale whose charges come to more than its own proceeds -- almost always the
flat DP charge landing on a small, low-priced sale -- is refused unless there
is enough other cash on hand to cover the difference. This is where PaperBull
deliberately parts ways with a real broker, which would let the trade settle
and leave you owing the shortfall: cash here can never go negative, so the
order is rejected instead.

The rates were verified on 2026-09-28 against two public broker charge pages,
which disagreed until reconciled: one quotes a combined 0.00307% NSE
transaction charge, the other splits it into a 0.00297% transaction charge
plus a separate 0.0001% IPFT line -- `0.00297 + 0.0001 = 0.00307`, so both
components are stored separately here and the total matches either
presentation.

**Worked example**, taken from the golden test in `backend/tests/trading/test_charges.py`
so you can check the arithmetic yourself.

A ₹125,000 buy:

| STT | Exchange | IPFT | SEBI | Stamp | GST | DP | **Total** |
|---|---|---|---|---|---|---|---|
| 125.00 | 3.71 | 0.13 | 0.13 | 18.75 | 0.71 | 0.00 | **148.43** |

A ₹130,000 sell -- the first sell of that scrip in that portfolio today, so
the DP charge applies:

| STT | Exchange | IPFT | SEBI | Stamp | GST | DP | **Total** |
|---|---|---|---|---|---|---|---|
| 130.00 | 3.86 | 0.13 | 0.13 | 0.00 | 0.74 | 15.34 | **150.20** |

A second sell of the same scrip in the same portfolio on the same day owes no
further DP charge: the same breakdown without it totals ₹134.86.

## Screens (M2c)

**Dashboard** -- the landing page. A five-tile summary (portfolio value, cash,
holdings value, unrealised, realised), open positions and recent orders, each
capped to five rows with a link to the full screen. Cash renders the moment
the portfolio loads, independently of holdings, because it never depends on
them; the other four tiles wait on holdings and say "Loading..." or
"Unavailable" rather than a confident number while they do. A holding with no
known price is left out of the total and named in a note below it, rather
than silently treated as worth nothing. The equity curve against the Nifty 50
is drawn here and on the Portfolio screen -- see *Snapshots, the benchmark and
live events*, below.

**Stock page** -- a chart, the live price badge, and the order ticket side by
side. Watch/unwatch is a toggle next to the symbol.

**Order ticket.** Every figure in it -- reference price, executable price,
the charge-by-charge breakdown, cash required, the signed cash effect, your
available cash and current holding -- comes from `POST /orders/preview`,
which runs the **same pricing and charge calculation** `POST /orders` uses to
fill the order. Nothing about money is computed in the browser: not a rate,
not the slippage buffer, not the affordability check. This matters because it
is the only way the ticket's promise ("this is what it will cost") can be
kept -- a client-side approximation would drift from the server's rounding
the moment a rate changed or a rounding mode mattered, and the user would
have no way to notice. Placing an order always previews it first, so what you
see is what gets booked.

Outside market hours (or for a limit order that does not cross), the ticket
says so before you commit: the submit button itself reads "Place pending
order" rather than "Place order", and a bordered notice above it states
plainly that nothing fills a pending order.

The page-level version of that sentence used to claim nothing fills a pending
order, which went stale the moment M2b built the sweeps that do (see *Paper
trading*, above) -- and it had been copied onto five surfaces, so it went
stale on all five at once. It now lives in one place,
`frontend/src/lib/orderCopy.ts`, and every clause in it is something the
engine actually does. The ticket's own notice stays separate on purpose: it
is addressed to one order whose type and market-open state it already knows,
so it can say something more specific than a page-level paragraph can.

Setting an exit plan has the same shape of gap: a plan is keyed on a holding,
and a pending order has no holding yet, so a stop set alongside a buy placed
while the market is closed is refused rather than stored. The ticket reports
the refusal instead of appearing to have saved it.

**Orders** -- every order for the selected portfolio, filterable by status
**and by trigger reason** (stop-loss, target, exit date), the two filters
composing into their intersection; an unrecognised value for either is a 422
rather than a silently ignored parameter. Each pending row is cancellable,
and cancelling releases the order's reserved cash back to the portfolio
exactly. The shared pending-order notice appears here too. This screen is
live: see *Snapshots, the benchmark and live events*, below.

**Portfolio** -- the same summary tiles as the Dashboard, the full holdings
table, every fill (not trade: see *Deferred*), and portfolio reset. Resetting
archives the current portfolio read-only and funds a fresh one; the screen
follows you onto the new one rather than leaving you looking at the archive.

**Watchlist** -- add or remove instruments from the stock page; see them here
with a live price and day change. The watchlist is **per user, not per
portfolio**: it is keyed on the account, so it is the same list no matter
which portfolio is selected, and it survives a portfolio reset or switch
untouched.

Across every screen, a holding or quote with no known price renders as a
dash, never `₹0.00`, and a price sourced from the last close rather than a
live tick says so -- "At last close" wherever the API tells the browser which
producer the price came from, "Delayed" where it only publishes the mode. A
position whose instrument is suspended carries a "Suspended" chip, on the
holdings row and on the stock page, because the engine will refuse to sell it.

## Snapshots, the benchmark and live events (M2d)

**A daily snapshot per portfolio.** Every evening at 18:45 IST, after the
~18:30 bhavcopy has landed, `snapshot_portfolios` writes one row per active
portfolio into `portfolio_snapshots`: total value, cash, invested, realised
and unrealised P&L. Holdings are valued at **that day's own official close**
and nothing else -- no live tick, no last-known price, no previous day. If a
single open holding has no close for the day, **no row is written at all**
and the missing instrument is named in the log.

That refusal is the point, not a limitation. A gap in an equity curve is
honest; a point drawn from yesterday's price is a number nobody can later
tell apart from a real one, and the only screen that could have explained it
is not the one reading history. (The holdings screen *does* value a suspended
position at its last traded price -- it has a badge to say so. A historical
series has no badge.)

Re-running the job replaces the day's row rather than duplicating it, so a
retry after a failed bhavcopy is safe. The snapshot's `cash` is the derived
`cash_ledger` sum as it stood that evening, recorded for the series and never
read back -- cash remains, everywhere, a sum rather than a column.

**The Nifty 50 as a benchmark.** The index exists as an instrument with
`asset_class = nse_index`, and its daily levels come from **NSE's own index
close file**, ingested into `market_series` under `keys.NIFTY_50` by
`sync_market_series` at **19:00 IST** (retried at 21:30). The NSE cash
bhavcopy is equity-only and never carries an index, which is why it comes
from a separate file rather than the same one as the equities.

That series lands *after* the 18:45 snapshot job rather than before it, and
needs no reordering: the two series are joined at **read** time by
`GET /portfolios/{id}/snapshots`, not at write time, so a benchmark one day
behind the portfolio curve between 18:45 and 19:00 draws a short gap at the
right-hand edge rather than a wrong figure anywhere.

*(This paragraph previously described the levels as fetched from Yahoo's
`^NSEI` at 18:35, "ten minutes ahead of the snapshot job". All three parts
went stale together when an M2d follow-up found `market_series` had been
carrying the official NSE series since M1 and retired the duplicate Yahoo
ingest — including the ordering rationale, which the change inverted. The
live-polling keymap further down still builds Yahoo symbols for **equity**
quotes; that is a different mechanism and still accurate.)*

**An index is not tradeable, and that is enforced rather than assumed.** Four
guard sites refuse it -- order validation, `execute_fill` (the backstop for
trigger fires, which build their own orders and never call validation),
instrument search, and the watchlist -- and each has a test. (M3a added a
**fifth**, inside the backtester, for the same reason the fourth exists: a
strategy that names an index is refused rather than quietly filtered. See
*Research and backtesting* below.) It is also
excluded from the live-polling keymap *structurally* rather than by
convention: that path builds a Yahoo symbol from the instrument's own symbol,
and `NIFTY 50` contains a space, which the symbol pattern rejects outright.

**The equity curve.** `GET /portfolios/{id}/snapshots` returns the
portfolio's own history and the index beside it. The two live on utterly
different scales -- a four-figure index level against a six-figure portfolio
value -- so each series is **indexed to base 100 against its own first point
inside the requested window**, and both lines share one price scale. That
normalisation is money-shaped arithmetic and it is computed on the server, in
`Decimal` with explicit `ROUND_HALF_UP`, exactly like every other figure
PaperBull sends: nothing about money is calculated in the browser, benchmark
normalisation included.

The two series are deliberately never forced into alignment. They may
legitimately begin on different days, and each starting its own line at 100
on its own first day is the honest picture of two histories that started at
different times. A day inside the index's range with no stored level is drawn
as a **break in the line** -- never a zero, which would read as a crash that
never happened, and never the previous day's level carried forward and
presented as that day's.

**Orders, fills and triggers arrive live.** Placing a pending order, filling
one (on placement, at the session open, or when a tick crosses its limit),
cancelling one, and every stop-loss, target and exit-date trigger now
publishes an `order_update`, `fill` or `trigger_fired` event that reaches the
browser over the existing `/ws` socket, so the Orders screen updates itself
without a refresh. The one status transition that does **not** push an event
is a DAY or GTC order reaching its expiry: that sweep is batched across
portfolios and was left unwired, so an order going `expired` is seen on the
next refetch rather than pushed. Recorded in
`docs/superpowers/notes/2026-10-17-m2d-deferred.md`.

Three things about the mechanism are deliberate:

- **A socket receives only events for portfolios its own authenticated user
  owns.** Ownership is a separate filter from the instrument subscriptions
  that gate ticks; conflating the two would leak one user's trading to
  another. An order event therefore needs no subscription at all -- a user
  watching nothing still gets their own fills.
- **A frame is a signal, not data.** The browser reads only which portfolio
  and instrument an event concerns and then refetches through the ordinary
  API. It never merges a frame's figures into its cache, which keeps the
  money arithmetic on the server and keeps the screens reading one
  server-owned source.
- **A Redis fault can never fail an order.** Publishing happens after the
  order is committed and every failure is swallowed with a warning, so a
  broken event bus costs you live updates and never reports a booked order
  as failed.

## Corporate actions (M2e)

§3.4's two rows had been ingested since M1 and never applied to a portfolio
-- M1's job fetches NSE's own corporate-actions file into `corporate_actions`
and does nothing else with it. This milestone is the applier.

**What a split or bonus does to a portfolio, with no trade involved.** A
holding's `qty` and `avg_cost` are rescaled so the position is worth the same
money in a different number of shares, and if the holding has an exit plan,
its `stop_loss` and `target` are rescaled the same way and re-aligned to the
instrument's own tick size -- an adjusted stop is still a real, placeable
price, never a number that happens to fall between two ticks. Any pending
**limit** order on the instrument that was placed before the action applied
is cancelled -- its price was chosen against a share count that no longer
exists -- and its reserved cash returns to the portfolio. The Orders screen
says why: a cancelled row this engine cancelled, rather than the trader, now
carries "This order was cancelled because of a corporate action." A limit
order placed *after* the action is left alone, because its price was never
wrong. A market order is never cancelled either: it names no price, so the
session open it will fill at is already the adjusted one.

**What a dividend does.** `amount per share x qty held at the ex-date` is
credited to `cash_ledger` as a `dividend` entry, traceable back to the
action that paid it. Nothing else moves -- no shares change, no order is
touched.

**An action applies exactly once, per portfolio, enforced by the database.**
A `corporate_action_applications` row, one per `(action, portfolio)` pair
with a `UNIQUE` constraint behind it, is what makes a second application
impossible rather than merely unlikely -- not a lock held for the length of
one request, which could never survive a retry or a worker restart between
two portfolios. `corporate_actions.applied_at` is a second, *global* stamp
with a narrower meaning: it only ever says "the sweep that visits every
portfolio holding this instrument has finished," which is why a NULL stamp
means "not applied **somewhere**," never "not applied anywhere."

**It applies before the market opens, not after.** A daily sweep at
**08:45 IST** applies every corporate action whose ex-date has arrived --
after the 07:30 ingest that can create new rows for it to find, and a clear
32 minutes before `session-open-fills` (09:17 IST) queues the day's trading.
That ordering is the reason a split cannot fire a stop it shouldn't: the
holding and its exit plan are already rescaled by the time the morning's
fills and trigger checks run against the day's opening price, so a stop
that was a real risk yesterday is not read as a false one today purely
because the share count changed overnight.

One gap in this picture, left open rather than built: the Holdings screen
does not yet say *why* a position's quantity changed. A user who held 100
shares and now holds 200 sees the new figure with nothing on the row
explaining the split behind it -- the Orders screen's cancellation notice is
the only one of §3.4's two user-facing signals that shipped. Recorded, with
the shape a fix would take, in
`docs/superpowers/notes/2026-11-01-m2e-deferred.md`.

## Research and backtesting (M3a)

**There was no screen and no endpoint here at first, and that was the
design.** §5's Strategy Arena needs a backtest figure before it can rank
anything, so this milestone is the foundation it stands on: one `Strategy`
contract, one point-in-time data accessor, one cost model, one backtester,
and §5.7's Nifty 50 benchmark entrant. The deliverable was a figure
obtainable from a test. **M3e later builds the first screen and endpoint
directly on top of this package** — `GET /arena` and the Track record
leaderboard — once the Strategy Arena section below has a champion figure
worth showing; see "Arena: model portfolios and leaderboard (M3e)" below.

| `backend/src/paperbull/research/` | What it is |
|---|---|
| `numeric.py` | The **only** `Decimal` <-> `float` boundary in the codebase |
| `universe.py` | `universe_at(session, as_of)` -- the survivorship-free tradeable universe on a date |
| `pit.py` | `PointInTimeData` -- the accessor that cannot look ahead |
| `strategy.py` | §5.7's `Strategy` protocol, `TargetPosition`, `Horizon`, `RebalanceSchedule` |
| `costs.py` | `trade_cost` / `slipped_price` -- the live engine's own charges and §4.2 slippage |
| `backtest.py` | `run_backtest`, `run_simulation`, `score_curve` -- the costed simulation, §5.4's eight metrics and a trade count |
| `entrants/nifty50_bh.py` | §5.7's benchmark entrant |

**Money stays `Decimal`; only ratios become `float`, and only in one file.**
§5.4 names `vectorbt` as the backtester and `vectorbt` computes in `float64`,
while this project forbids `float` for money everywhere, with explicit
`ROUND_HALF_UP` end to end. Both constraints are binding and they only *appear*
to collide: prices, charges and the simulated ledger are `Decimal` all the way
through, and what crosses into `float` is the finished equity curve and the
statistics taken over it -- CAGR, drawdown, Sharpe, turnover. **Nobody is owed a
CAGR.** So the conversion happens at `numeric.py`, once, at the array boundary,
and nothing downstream of `vectorbt` is ever turned back into a stored money
figure. There are exactly four conversion sites and they are all in
`backtest.py`'s metrics code; a bare `float()` on a `Decimal` anywhere else in
that package is a bug even when it computes the same number, because the
boundary's whole value is that `grep to_float` finds every crossing.

**The point-in-time guarantee is structural, not a filter.** A lookahead bug
produces a smooth, plausible equity curve rather than an error, so it cannot be
caught by inspecting figures -- and once three subsystems sit on top of it, every
number above it is invalid. `PointInTimeData` therefore makes the future
*inexpressible*:

> **No method of the accessor takes an upper bound.** Every query's far end is
> the `as_of` fixed at construction. A lookback is a count of bars, not a date,
> so the one parameter a strategy controls cannot move the window's far end; a
> *lower* bound is harmless and allowed (`candles_since`), because it can only
> shrink a window whose far end is already `as_of`.

Two tests hold that down -- a signature tripwire, and one that parses the module
and requires every time-series query to carry its `trade_date <= as_of` fence --
and the clock is `as_of` too, so there is no wall-clock read anywhere in the
package, including in a default argument. Prices are always corporate-action
adjusted, with the factors themselves fenced at `ex_date <= as_of`: on
2026-10-01, a split going ex on 2026-10-15 has not happened, and adjusting for
it would restate the whole visible price history by a factor the market had not
yet applied.

One consequence a caller must know, because composing it naively produces a
wrong figure with no error: **the adjustment basis moves with `as_of`, so one
historical candle has more than one correct value**, and the volume moves the
opposite way to the price. So the strategy's view is read per rebalance date,
while the simulation's own price path is read **once**, at a single `as_of`. A
path stitched together from one read per date is not slightly wrong near
ex-dates -- it is identically the *unadjusted* path.

**The costs are the engine's own, not a research copy of them.** §5.7 requires
every entrant to run through the same cost and slippage model as the paper
trading engine, and §5.4 compares the resulting CAGR directly against the live
record -- so a research cost model that disagreed by a paisa would not fail
loudly, it would quietly stop meaning anything. `costs.py` calls
`trading.charges.charge_breakdown` and `trading.pricing`'s slippage functions,
reproduces `execute_fill`'s quantization order exactly (price to 4dp first, then
turnover to paise), and is `Decimal` end to end.

**The benchmark is a returns series, not a portfolio.** An index is not
tradeable, so `nifty50_bh` emits no position at all -- it is scored from the
Nifty 50 series itself through `score_curve`, the same function every entrant's
portfolio curve goes through, so the benchmark column and the entrants are
computed by identical arithmetic rather than by two implementations that agree
today. Running it through the ordinary simulation instead reports a CAGR of 0,
which is correct for a book that never traded and useless as a benchmark.

**One thing to know before trusting a number out of this package.** Every
figure in the tests comes from fixtures, deliberately. The 10-year `make backfill`
has now run (2026-11-25), and since a `market_series` backfill path was added it
also carries the index series the benchmark needs. So real figures can be measured,
and are reported as measurements rather than as test evidence.

**M3a shipped with a rebalance that deliberately did not resize a position it
re-selects; M3c measured it and reversed it.** The original rule understated
turnover and cost drag for every rebalance strategy -- a known, documented
position at the time, held pending a measurement. M3c's measurement on a real
entrant (`nifty200_mom30`, four semi-annual rebalances) found that
re-weighting raised turnover by 43% and cost drag by 57% -- so the original
rule had understated them by 30.1% and 36.2% -- and the guard installed to make
a reversal "loud" could never fire for an equal-weight entrant in the first
place. A
rebalance now re-weights what it re-selects. See the Strategy Arena section
below and `docs/superpowers/notes/2026-11-22-m3c-rulings.md`.

The decisions this milestone took against its own plan and against the spec are
in `docs/superpowers/notes/2026-11-14-m3a-rulings.md`; what it left undone is in
`docs/superpowers/notes/2026-11-14-m3a-deferred.md`.

## Strategy Arena (M3c)

**Still no screen and no endpoint of M3c's own.** M3c adds five entrants and
the champion rule on top of M3a's foundation; its deliverable is a champion
chosen from figures one backtester computed, which is what makes it a
foundation for M3d and M3e rather than a feature by itself. **M3e is the
first milestone to put a screen and an endpoint on top of this section's
champion rule** — the Arena leaderboard, `GET /arena` — and M3d is the next,
reading the same champion for the Recommendations page. See "Arena: model
portfolios and leaderboard (M3e)" below.

| `backend/src/paperbull/research/` | What it is |
|---|---|
| `index_universe.py` | Point-in-time index membership, reconstructed from the survivorship-free universe, ranked by turnover over the market's last 20 sessions |
| `factors.py` | The scoring primitives every entrant below shares: level and total return, realised volatility, risk-adjusted momentum, regression slope x R-squared, ATR |
| `entrants/momentum.py` | `nifty200_mom30`, `midcap150_mom50` -- Positional, semi-annual |
| `entrants/lowvol50.py` | `lowvol50` -- Long-term, quarterly |
| `entrants/clenow_momentum.py` | `clenow_momentum` -- Positional, weekly |
| `entrants/dual_momentum.py` | `dual_momentum` -- Long-term, monthly |
| `champion.py` | §5.7's champion rule over a set of `BacktestResult`s |

**Index universes here are turnover-ranked reconstructions, not licensed index
membership, and that divergence is load-bearing.** No table in this codebase
holds index-constituent history, and NSE's own constituent lists carry no
date -- they are a snapshot of *today's* membership, which would inject
survivorship bias in the flattering direction if backtested against. §5.7
authorises the alternative in its own words ("Index replicas are
approximations of published methodologies (not licensed index data)"), so `index_universe_at` reconstructs
point-in-time membership from the Bhavcopy universe and ranks it by **average
daily turnover** -- not NSE's free-float market capitalisation, which this
database cannot compute (no shares-outstanding or promoter-holding figures
exist here). The two rankings select overlapping but different sets, so every
replica's CAGR here is a replica of *a turnover-ranked N*, not a figure
directly comparable to the published index.

Two details decide which names a replica can hold. **The turnover window is
the market's last 20 sessions**, not each name's own last 20 candles, so a
name that has stopped trading has no candles in it and drops out; a name that
trades on fewer than 15 of those sessions is excluded, which also excludes a
legitimately illiquid stock that misses sessions. And **a universe is a rank
band, not always a prefix**: the Nifty 200 and Nifty 500 replicas take the top
200 and top 500, but the Midcap 150 is ranks 101-250, because NSE's Midcap 150
excludes the Nifty 100 by definition. Early in a backtest, with 100 or fewer
eligible names, `midcap150_mom50` therefore has no universe and holds nothing.

**`nifty200_mom30` / `midcap150_mom50`** rank their universe (top 200; ranks
101-250) by
`risk_adjusted_momentum` (6- and 12-month total return, divided by 12-month
volatility) and hold the top names at a fixed `1 / basket_size` weight,
re-selected semi-annually. **`lowvol50`** ranks the Nifty 500 by ascending
1-year realised volatility and holds the lowest 50, quarterly. Both entrant
families now **re-weight a position they re-select at rebalance** rather than
leaving its share count untouched -- M3a's original rule did not, and M3c
measured that choice before reversing it (see the M3a section above and
`docs/superpowers/notes/2026-11-22-m3c-rulings.md`).

**`clenow_momentum`** ranks by annualised 90-day regression-slope x
R-squared and sizes each position by ATR risk parity, buying only while the
Nifty 50 is above its own 200-day moving average -- a gate that halts new
entries without liquidating the book, which is why it is this milestone's one
*stateful* entrant (`self._held`; do not reuse its exported singleton across
more than one run, sequential or concurrent -- a later run inherits the
earlier one's `_held` -- see the deferred note). **The gate has a known leak:**
`_held` records what the entrant asked for, not what filled, so a name whose
last gate-open entry was refused (for example by the don't-chase limit) is
bought after the gate shuts. Fixing it needs holdings in the `Strategy`
protocol, which is the model-portfolio follow-on plan's change; a test pins
the current behaviour. §5.7 states no stop rule for it, so it ships stopless.

**`dual_momentum`** compares Nifty 50, Midcap 150 and gold by trailing
12-month return each month, and holds the winner, or cash if the winner's
own momentum is negative. The equity legs are scored from their index
series and gold from GOLDBEES's candles; the position is taken in the
tradeable ETF for the winning leg (NIFTYBEES, MID150BEES or GOLDBEES). It
trades real ETFs run
through the same backtester as every other entrant -- not a stitched index
series -- because §5.7 requires every entrant to run through "the same data
... the same backtester and the same paper-trading engine", and a stitched
series would report `turnover == 0.0` and so could never pass the champion
rule below. LIQUIDBEES was excluded: its price sits flat at roughly 999.99-
1000.00 every session because it distributes yield as units, which makes it
cash under another name rather than a liquid-fund proxy.

**The champion rule (`champion.py`)** implements §5.7's four clauses as pure
functions over `BacktestResult`s, per horizon slot: the default view picks the
highest CAGR after costs among entrants with max drawdown <= 25%; the
max-return toggle drops that limit; a challenger needs a lead of one
percentage point of CAGR to displace an incumbent; and once 12 months of live
results exist, live CAGR is weighted equally with the backtest CAGR. Two
decisions go beyond that text and are the owner's to keep or reverse --
**the drawdown gate reads the worse of backtest and live, once live counts**,
and **an entrant with `turnover == 0` can never be champion**, which in a bear
window can hand the slot to a losing entrant over one that correctly sat in
cash. Both are detailed, with their costs, in
`docs/superpowers/notes/2026-11-24-m3c-deferred.md`.

**The Swing slot has no champion until M4.** No shipped entrant declares
`Horizon.SWING`: §5.7's only Swing row is `ml_swing`, which needs M4's model
infrastructure. So `choose_champion(horizon=SWING)` returns `None` in both
views, and a Swing Recommendations page has no champion's picks to show until
then.

`nifty50_bh` is **excluded from every slot by code**, not by any figure
(`BENCHMARK_CODES`), because §5.7 gives it the slot "benchmark" rather than a
horizon -- and the champion rule reads an entrant's **`turnover`**, never its
`trades`, to decide whether it ever traded, because `trades` counts only
*closed* round trips and a book that bought once and is still holding would
otherwise look exactly like one that never ran.

The decisions this milestone took against its own plan and against the spec
are in `docs/superpowers/notes/2026-11-22-m3c-rulings.md`; what it left undone
is in `docs/superpowers/notes/2026-11-24-m3c-deferred.md`.

**A note on real-data figures from this section's entrants.** Any multi-year
CAGR, drawdown or frozen-position figure measured against real data for
`nifty200_mom30`, `midcap150_mom50`, `lowvol50`, `clenow_momentum` or
`dual_momentum` **before 2026-12-05 is contaminated** by the ISIN-successions
defect described below: a held name that moved to a new ISIN mid-run froze
at its pre-switch close instead of continuing. No such figure is quoted in
this section (this project reports a real-data figure as a measurement,
with its query, never baked into prose that would go stale), but if one is
ever found quoted elsewhere dated before that fix, treat it as pre-repair.
The clean figures are in "Price continuity across ISIN changes" below.

## Arena: model portfolios and leaderboard (M3e)

Every non-benchmark Arena entrant runs its own ₹10,00,000 model portfolio
through the paper-trading engine (§4.6, §5.7). `nifty50_bh` gets none: an
index is not tradeable. The Track record page's Arena tab (§8.1) ranks every
entrant's backtest, and once launched, its live record, in one leaderboard.
Code: `backend/src/paperbull/recommendations/arena/` (`registry.py`,
`backtests.py`, `runner.py`, `launch.py`, `live.py`/`live_data.py`/
`live_stats.py`, `champions.py`, `routes.py`); frontend:
`frontend/src/pages/TrackRecordPage.tsx`, `frontend/src/components/
ArenaLeaderboard.tsx`, `ArenaCurves.tsx`, at `/track-record`.

### The leaderboard: what it ranks, and on which window

**The ranking window is 2022-01-03** (owner's decision, 2026-12-09), so every
entrant — the six model-portfolio entrants plus `mom_regime` — competes on
the same out-of-sample period. **2018-01-01 is the `extended` window**,
display-only, shown in a collapsed disclosure under the main table, never
used to rank: it exists because a longer history shows drawdowns the 2022
window misses (the 2020 crash, 2018's mid-cap fall) but excludes `mom_regime`,
whose mood data starts only in 2022.

Within each horizon slot (Positional, Long-term; **Swing has no champion yet
— no entrant declares that horizon until M4**), the default view picks the
highest CAGR after costs among entrants whose max drawdown is at most 25%;
the max-return toggle drops that limit. `nifty50_bh` is listed as the
unranked benchmark row in every view, never a competitor. The champion
marker, the "holds cash" state and the constraint badge all come straight
from `strategy_champions`/`strategy_backtests` — the frontend never
recomputes any of them.

**The commands, each a dry run (`READ ONLY`, printing what it would do)
unless `WRITE=1` is given:**

```bash
make arena-backtest                          # dry run: every entrant's figures on both windows
make arena-backtest WRITE=1 [END=YYYY-MM-DD] # stores strategies + strategy_backtests, then evaluates the champion
make arena-champions                         # dry run: each slot's standings, both views
make arena-champions WRITE=1 [BASIS=walk_forward|live_monthly]  # appends one strategy_champions row per (horizon, ranking)
```

`make arena-backtest` refuses `WRITE=1` unless migration `0023` is applied,
the ISIN-successions milestone has landed, and `settings.arena_ranking_window`
is set (all three hold today). It runs every entrant on both windows
sequentially — about 15–28 minutes depending on load, dominated by
`clenow_momentum`'s weekly ATR/regression scoring — and ends by evaluating
the champion on what it just stored, so a fresh backtest cycle and a manual
`make arena-champions WRITE=1` both produce "the first" champion write; running
both back to back is harmless (idempotent in content) but appends a
duplicate history row. **As of this writing, both have run for real** against
`paperbull`: 13 `strategy_backtests` rows (7 `oos` + 6 `extended`,
`mom_regime` skipped for `extended`) and 6 `strategy_champions` rows, written
2026-12-12.

**Live weighting begins 12 months after a model portfolio's launch date**
(§5.7, R-J): before that, the live view shows return since launch,
unannualised, and CAGR as "—"; after, live CAGR is weighted equally with the
backtest CAGR, and the worse-of-two-views drawdown gate starts reading the
worse of backtest and live. **None of this has been exercised on real
figures yet** — no model portfolio has launched, so every live weight and
every live-months figure the leaderboard would show today is 0.

### Launch (owner-gated, O5) — the exact runbook

Nothing above requires launch. The leaderboard works today in `mode=backtest`
with real stored figures; `mode=live` returns an empty row set and the
frontend's "not launched yet" state, not an error. Launching needs four
things, **in this order**:

```bash
# 1. Rebuild the dev-stack image with vectorbt -- the worker and API
#    containers do not have it today (checked directly: importlib.util.
#    find_spec('vectorbt') is None in both). research.backtest, which
#    run_models and run_cycle both import, does `import vectorbt`
#    unconditionally at module scope. vectorbt is a main dependency, and
#    the Dockerfile's `uv sync --no-dev` installs it. This builds the image
#    only; step 3 recreates the containers on it.
make dev-stack-build

# 2. Decide the launch date: December 2026, or the first session of
#    January 2027. A December launch forces a second, near-full rebalance
#    at the first January session for 5 of 6 entrants (half-year, quarter
#    and monthly buckets all turn over close together) -- one extra round
#    trip of costs in the first live month. The owner's call; see the
#    deferred note.

# 3. Flip the flag, then recreate (an edited .env is not enough -- the
#    setting is lru_cache'd, same as the ISIN-successions flags before it):
#    PAPERBULL_ARENA_MODELS_LIVE=true in the root .env
#    Both compose files and the `full` profile, exactly as `make dev-stack`
#    runs them: from docker-compose.yml alone the worker and beat come back
#    production-shaped (no ./backend mount, no autoreload, the code baked
#    into the image) and silently drift from the tree the API runs.
docker compose -f docker-compose.yml -f docker-compose.dev.yml --profile full \
  up -d --force-recreate worker beat

# 4. Launch. Re-run the dry run first on launch day -- the preview goes
#    stale as the universe and prices move between measurement and launch.
make arena-launch                # dry run (READ ONLY): what would be created, each entrant's first orders
make arena-launch WRITE=1        # creates the six portfolios (refuses a duplicate)
```

Step 3's flag also gates the semiannual backtest cycle's and the monthly
champion evaluation's Beat entries (T6-R19) — turning it on starts all
three, not launch alone.

With `arena_models_live` off (the default, true today), `paperbull.arena_models`,
`paperbull.arena_backtest_semiannual` and `paperbull.arena_champions_monthly`
return `skipped: arena_models_live off` and write nothing.

**When it runs.**
- 23:50 IST books the evening's session (after the 23:45 mood retry).
- 07:15 IST is a catch-up for the same night. Both share one `job_runs` key,
  the night they serve.
- The 08:45 corporate-actions job also runs the runner **before** its sweep,
  so a morning wake-up herd books last night before today's ex-date actions
  land.

A session is booked only once every split, bonus and dividend going ex on or
before it, on a name the portfolio holds or is about to trade, has been
applied. Until then it waits, and the next tick books it. `make arena-run`
reports each portfolio's last booked session; `make arena-run WRITE=1` books
what is outstanding.

Two retryable waits clear by themselves:
- **"waiting for the applier"** clears once the 08:45 sweep has applied
  the action.
- **"waiting for candles"** is a calendar trading day before the latest
  session that has no bhavcopy yet. Backfill that day; the runner never
  skips it. While a model portfolio is behind like this, the 08:45 sweep
  holds it back from actions going ex after its first unbooked session on a
  name it holds or is about to trade (or another listing of that company),
  and applies them once it has caught up. Every other portfolio, and every
  action on a name the model's books do not touch, is applied as usual. If
  the job cannot read which portfolios are behind, it holds every model
  portfolio back from every action and its detail carries
  `arena_hold_back=all`, which the status page flags: while that read keeps
  failing, every model action stays unapplied, day after day, so find out
  why (the worker log has the traceback). `arena=failed` means the runner
  itself could not run before the sweep (logged with its traceback).
  Neither fails the job.

One wait does not clear by itself. **"possible unrecorded action"** is an
open more than 20 % *below* the signal's reference with no split or bonus
on file. Either:
- file the corporate action (the next ticks then rescale and book); or
- if the gap is genuine, decline the signal by hand:

```bash
PGPASSWORD=paperbull psql -h localhost -U paperbull -d paperbull -c \
  "UPDATE model_signals SET status='declined', decline_reason='manual', held_at_decline=0, resolved_at=now() WHERE id=<signal id> AND status='pending';"
```

After three later sessions it is reported as `needs_replay`, so it gets the
badge below.

### Runbook: a model portfolio that "needs a person"

**What you see.** The `arena_models` job is red with
`ArenaNeedsReplay needs_replay=N`, and the status page shows "N model
portfolio(s) need a person". The 08:45 job's detail carries
`arena_needs_replay=N`. In dev the full detail names each portfolio and
session: `STOP[<code>@<date>]: catch-up of <date> crosses a split …` or
`… crosses the succession …`.

**What happened.** The runner fell more than a session behind (the machine
was asleep across 23:50, 07:15 and 08:45, or `mom_regime` had no mood), and
the engine meanwhile applied something dated after the unbooked session:
- a split or bonus on a held or traded name;
- a dividend on a name that session trades;
- a holding migration to a new ISIN.

Booking the old session now would put its fills and the already-adjusted
holding in two share bases, so the runner refuses for good. Retrying does
not help, and the job stays red every day until this is resolved.

**What to do: archive and relaunch** (no replay tool exists; see ruling
T6-R14 in `docs/superpowers/notes/2026-12-09-m3e-rulings.md`):

```bash
# 1. Find the stopped portfolio.
PGPASSWORD=paperbull psql -h localhost -U paperbull -d paperbull -c \
  "SELECT id, strategy_code, created_at FROM portfolios WHERE kind='model' AND status='active';"
# 2. Archive it. History is kept, read-only.
PGPASSWORD=paperbull psql -h localhost -U paperbull -d paperbull -c \
  "UPDATE portfolios SET status='archived' WHERE id=<id> AND kind='model';"
# 3. Relaunch the missing entrant. Only codes with no active portfolio are created.
make arena-launch WRITE=1
```

**What it costs.** The entrant's live record restarts from the relaunch
date:
- its 12-month live clock (R-J: no live CAGR before 12 months);
- the live half of the champion rule's weighting (R-F).

The archived portfolio's fills, snapshots and `model_signals` stay in the
database as history.

### Runbook: a late corporate action "refused" for a holding

**What you see.** The 08:45 `corporate_actions_apply` job succeeds with
`refused=N` in its detail, and the status page shows "N holding(s) need a
late corporate action applied by hand". The worker log names each pair:
`refused a late application … corporate action <id> on portfolio <id>:
<reason>`.

**What happened.** The action reached the sweep after its ex-date, and the
portfolio had traded the name since then in a way its fills cannot take
apart:
- it bought *and* sold;
- it closed the position;
- it rewrote the exit plan after the open;
- a migration or a later split reached it first.

The engine scales only what was held at the ex-date. Here it cannot say what
that was, so it applied nothing to that holding rather than guess (T12-R4).
Every other holder got the action. This one stays unapplied, and the action
unstamped, until a person applies it. A model portfolio in this state also
waits in the runner ("waiting for the applier").

**Later actions on the same holding are refused too** (T12-R9). Their reason
reads `an earlier action on this holding (corporate action <id>) is refused`.
They appear in the log, not in `refused=N`: N counts the holdings that need a
person (T12-R16), and these wait on the same holding's first refusal. A
no-op action (an AGM, a buyback notice: no factor, no dividend) is not held
up; it is stamped as usual. **A refusal on a listing that is being replaced
by a new ISIN also holds up that listing's migration for every holder**
(`waiting=N` on the status page), until the pair is recorded.
Until the first one is applied, the holding is in that action's pre-action
share base, so a later dividend or split cannot be read against it. **Apply
refused actions in ex-date order, the earliest first**, and record each. The
next 08:45 run re-evaluates the rest on the corrected holding: it applies
what it can and refuses only what it still cannot date.

**What to do, for the earliest refused pair.** Work out what the portfolio
held at the ex-date from its fills (the quantity now, less the net fills since
midnight IST on the ex-date), then do what the action would have done:

- **A split or bonus, when the refusal reason is "a plan written since the
  open", "a later split", or "a succession":** the quantity is exact. The
  correct quantity is `round8((qty − net) / factor) + net`, where `net` is
  the window's signed fills. Correct the holding's `qty`, then set
  `avg_cost` to the holding's cost over the new quantity. Scale the exit
  plan's stop and target by the factor only if their prices were set before
  the ex-date.
- **A split or bonus, when the reason is "bought and sold" or "closed the
  position":** the cost the sales realised against is stored nowhere, so it
  has to be rebuilt by **replaying the holding's fills under `fills.py`'s
  rules**:
  1. Find the last buy into a zero holding **before the ex-date** (a
     position closed and reopened in the window must be replayed from the
     opening that the ex-date shares came from). Start the replay there with
     `qty = 0`.
  2. Take every fill on the listing from there on, in `filled_at`, then
     fill-id, order. Then:
     - **a buy** sets `turnover = round2(qty × price)`, `avg_cost =
       round4((qty_before × avg_before + turnover) / qty_after)`. The one
       exception is the portfolio's first-ever buy of the listing, which
       creates the holding row with `avg_cost = price` exactly;
     - **a sale** sets `gross = round2((price − avg_cost) × qty)`. When it
       empties the position, `avg_cost` becomes 0;
     - **at midnight IST on each applied split or bonus's ex-date,**
       including this one, `qty = round8(qty / factor)` and `avg_cost =
       round4(avg_cost × factor)`.
  3. Replay twice: once **without** this action, which must reproduce the
     stored `qty` and `avg_cost` exactly (if it does not, stop), and once
     **with** it. The corrected holding is the second run's `qty` and
     `avg_cost`, and `realised_pnl += Σ gross(with) − Σ gross(without)` over
     the sales (charges are the same in both runs).

  **Do not do this by hand if the replay crosses a succession migration or a
  cash-in-lieu.** Converting predecessor fills through a migration's factors
  is error-prone. Write the replay as a one-off script, check it against a
  copy of the database, and have a second person compare the two runs.
  Until then, leave the pair refused: refused is loud and correctable, a
  wrong hand fix is neither.
- **A dividend:** add the credit to the ledger, on the ex-date quantity:

  ```bash
  PGPASSWORD=paperbull psql -h localhost -U paperbull -d paperbull -c \
    "INSERT INTO cash_ledger (portfolio_id, amount, type, ref_type, ref_id, created_at) VALUES (<portfolio id>, <amount>, 'dividend', 'corporate_action', <action id>, now());"
  ```

Then record the pair so the sweep stops offering it:

```bash
PGPASSWORD=paperbull psql -h localhost -U paperbull -d paperbull -c \
  "INSERT INTO corporate_action_applications (corporate_action_id, portfolio_id, applied_at) VALUES (<action id>, <portfolio id>, now());"
```

Record the pair. **Never stamp `corporate_actions.applied_at` by hand**: a
stamped action leaves the sweep, and the later actions it was blocking would
then be applied without it. The next 08:45 run does the rest:
- it re-offers the pair, finds it recorded, and cancels the holding's stale
  limit orders, the ones placed before the ex-date's open, so do not cancel
  them yourself;
- it stamps the action once no holder is refused.

## Market Mood Score (M3b)

**§6.2's Market Mood Score: every component as a rolling 3-year percentile,
combined with weights fitted walk-forward, not hand-picked.** It is a single
0-100 figure (0 = fear, 100 = greed) stored per trading day in
`market_mood_daily` with its own component breakdown, computed nightly at
**23:15 IST** (retried 23:45), and shown on the Dashboard as a score, a
regime badge and the three largest contributing components.

**What the score is fitted against, and why.** The weights are fit
walk-forward (expanding window, half-year folds, an embargo equal to the
21-session label horizon) against each component's Spearman correlation
with a target -- and that target is the owner's decision, not a reading of
§6.2, which never names one. It is **negated forward 21-session realised
volatility of the Nifty 50**, not forward return. Measured on real data, a
forward-*return* target made a VIX spike read as *greed*, because high-fear
periods were followed by higher returns, and no component cleared the
fit's noise floor at all. So the score measures **turbulence ahead**, not
"is now a good time to buy" -- §6.2's own usage 4 keeps "fear as a buying
opportunity" as a separately tested hypothesis (deferred to M4,
`factor_longterm`), rather than baking it into the fit target. A regime
label follows from the stored, rounded score: `< 35` Risk-off, `35-65`
Neutral, `> 65` Risk-on.

**The headline finding.** Every fitted fold from 2022-01-03 onward weights
**India VIX alone** -- no other component, including PCR, either flow sum,
any of the five global cues, or any of the four breadth series, has ever
cleared the fit's noise floor. **The score is, in effect, a three-year VIX
percentile, inverted.** Its half-year out-of-sample IC is noisy: **-0.38 to
+0.60, with 4 of 9 regular folds negative.** This is reported as a fact
about the data to date, not patched by lowering the floor by hand: the fit
**refits every half-year and can admit another component automatically**
once its own correlation with the target clears the floor on a longer
history -- which is already closer than it was (PCR and the five global
cues now carry the same ten years of history as VIX). See
`docs/superpowers/notes/2026-11-30-m3b-rulings.md` and
`docs/superpowers/notes/2026-12-02-m3b-deferred.md` for the full measurement
and what is deferred because of it.

**The 17 components and where each comes from:**

| component | source |
|---|---|
| VIX level, VIX 5-day change | `market_series` (`india_vix`, NSE) |
| FII/DII net flow, 1-day and 5-day sums | `market_series` (`flow:fii_net`/`flow:dii_net`; Trendlyne history + NSE nightly) |
| Advance/decline fraction, % above 50-DMA, % above 200-DMA, new-highs-minus-lows | `market_data/breadth.py`, computed from `candles_daily` and stored into `market_series` under `breadth:*` |
| Nifty PCR | `market_series` (`pcr:nifty`; NSE legacy F&O archive before 2024-01-01, UDiFF from it) |
| Nifty 50 vs its 200-DMA | `market_series` (`index:nifty_50`) |
| S&P 500, Nasdaq, USD/INR, Brent, US 10Y (1-day or 5-day change) | `market_series` (`global:*`; yfinance, aligned to the last bar that closed before 09:15 IST) |

Macro news sentiment and the event calendar are deliberately **not**
components (M5 and M3d respectively); sector mood is deferred to M4. All
three are recorded with their blocker in the deferred note above.

**Commands, each fetch-only unless `WRITE=1`:**

```bash
make flow-history   [START=... END=...] [WRITE=1]  # FII/DII from Trendlyne, insert-only
make pcr-history    [START=... END=...] [WRITE=1]  # Nifty PCR from NSE's legacy F&O archive, insert-only
make global-history [START=... END=...] [WRITE=1]  # S&P 500/Nasdaq/USD-INR/Brent/US 10Y from yfinance, upserts
make mood-history   [START=... END=...] [WRITE=1] [REFIT=1]  # recompute market_mood_daily (and, with no START, the weight folds)
```

With no `START`, `make mood-history WRITE=1` refits every weight fold and
rescores every day. With a `START` it rescores from that day using the
**stored** folds and never rewrites one, so earlier days keep matching the
weights they were scored with (RULING 16). `REFIT=1` refuses a `START`.
A missed night needs nothing: the next nightly run catches up to 30 sessions.

`make mood-history` with no `WRITE=1` is a dry run inside a read-only
transaction -- safe to run against `paperbull` at any time to see the
current fold table without writing anything. The first scored date is
**2022-01-03**: a fold at 2021-07-01 exists but weights nothing (VIX misses
its floor by 0.000092 that half-year), and three-year percentiles need to
warm up before that.

The decisions this milestone took against its own plan and the spec are in
`docs/superpowers/notes/2026-11-30-m3b-rulings.md`; what it left undone is in
`docs/superpowers/notes/2026-12-02-m3b-deferred.md`.

## Price continuity across ISIN changes (ISIN successions)

**NSE routinely moves a listing to a new ISIN -- a face-value split, a
fund-house transfer, a consolidation -- about five times a month, and
`instruments` is keyed by ISIN.** Before this milestone, that cut every
affected company's price history in two: the backtester carried a held
name at its pre-switch close forever, and the live engine would have done
the same to a real holding. Measured before the repair on 2018-2026
real-data runs, the plan's pre-flight put frozen positions at **58.6 % of
`nifty200_mom30`'s final equity and 75.3 % of `clenow_momentum`'s**, valued
at their raw last closes. At the backtest's own adjusted mark -- the value
the book actually carried -- `nifty200_mom30`'s was **18.42 %** (no adjusted
figure was recorded for `clenow_momentum`). Either way, every multi-year
figure this project had published was contaminated by it. **The clean,
post-repair figures for every M3c entrant, in every measured window, are in
`docs/superpowers/notes/2026-12-05-isin-successions-rulings.md`** (Task 5's
exit measurement), not reproduced here because a quoted figure goes stale
the moment someone re-runs the backfill.

**What changed for a holder.** At the first 08:00 instruments sync or
evening ingest after NSE moves a listing, a succession is detected (by
rule -- same issuer, adjacent trading sessions, the same 9-character ISIN
prefix -- never by a price move, because a crash, a demerger and a split
all look alike at the price alone) and, once reviewed where the rule alone cannot decide (a cross-prefix
fund-house transfer, or a jump with no covering split/bonus), the live
engine migrates every portfolio that holds it, at the 08:45 corporate-action
run or straight after the evening ingest:

- **An open holding moves to the new ISIN in place** -- same row, same
  `opened_at`, same realised P&L, same exit plan, with quantity and prices
  rescaled by the switch's factor when one applies. If the portfolio
  already held the new listing too, the two rows merge (quantity summed,
  cost weighted).
- **Pending orders on the old listing are cancelled**, the same way a split
  or bonus already cancelled a stale limit order, with their reserved cash
  released. A new order on a superseded ISIN is refused outright: *"`<symbol>`
  now trades under ISIN `<new>`; trade the current listing."*
- **A consolidation (a factor above 1, such as a 10-for-1 share
  consolidation) pays the fractional remainder in cash** at the new
  listing's first close, rather than leaving an unsellable fractional
  share.
- **Watchlist entries move** to the new listing. **Orders, fills, the
  ledger and snapshots stay on the old ISIN** -- they are the immutable
  record of what happened to that listing, and the blotter still reads the
  same symbol throughout.
- **Model portfolios (`kind = 'model'`) are migrated too**, the same as a
  user's -- this milestone is also what admits model portfolios to the
  corporate-action applier generally, ahead of M3e.

Research reads one continuous, adjusted price history across a succession:
`universe_at` replaces a superseded listing with its successor rather than
dropping it (a true delisting is unaffected -- it still stays, survivorship-free),
and the backtester names a position by the chain's head, so a strategy
holding a stock through a switch is never forced to sell it for lack of a
price.

**The commands:**

```bash
make successions [WRITE=1]                 # detect successions; dry run by default
make corporate-actions-history [WRITE=1]    # ingest NSE's ETF and SME action feeds, link orphaned actions
```

Both are dry runs inside `SET TRANSACTION READ ONLY` unless `WRITE=1` is
given, print what they would do before doing it, and are not gated on `up`
(the same reasoning as `make mood-history`).

**The two settings**, both environment-variable gated and both on in this
environment since 2026-12-08 06:53 IST (owner approved):

| setting | env var | gates |
|---|---|---|
| successions live | `PAPERBULL_SUCCESSIONS_LIVE` | nightly succession detection, the corporate-action linker's second pass, the 08:45 and post-ingest engine migration |
| extended actions live | `PAPERBULL_EXTENDED_ACTIONS_LIVE` | the nightly ETF (`mf`) and SME corporate-action feeds, and the linker's third pass (an orphaned action linked by issuer prefix, symbol and session) |

Both are `lru_cache`d, so turning either on for a running worker needs the
container recreated, not just the environment variable changed.

**The superseded-listing order refusal is behind neither setting.** It is
data-driven: `quote_order` follows any `active` succession effective by the
order's date (ruling T4-R9), so it has refused orders on an old listing since
the successions were first stored, 2026-12-07 19:32 IST, before either switch
was turned on.

The decisions this milestone took against its own plan and the spec, what a
holder sees at a switch in full, and the clean post-repair backtest figures
are in `docs/superpowers/notes/2026-12-05-isin-successions-rulings.md`; what
it left undone -- including four merged or delisted names with no successor,
two unsourced `needs_factor` pairs, and a parser gap on two SME bonus
subjects -- is in `docs/superpowers/notes/2026-12-08-isin-successions-deferred.md`.
