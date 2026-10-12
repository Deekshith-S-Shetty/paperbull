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
than silently treated as worth nothing. The equity curve and the "vs Nifty
50" comparison are not drawn here yet -- see *Deferred*, below.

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

**That notice is now out of date, and is the one thing in this README that
describes the UI rather than the engine.** M2b's session-open sweep and tick
path do fill pending orders (see *Paper trading*, above), so the ticket, the
Orders screen and the Dashboard all still tell the user something untrue.
The copy was left in place rather than edited during M2b's documentation
pass, because three Vitest tests pin the phrase and the matching `POST
/orders` docstring feeds the generated API types -- so correcting it is a UI
change that wants reviewing as one. Tracked in
`docs/superpowers/notes/2026-10-07-m2b-deferred.md`.

Setting an exit plan has the same shape of gap: a plan is keyed on a holding,
and a pending order has no holding yet, so a stop set alongside a buy placed
while the market is closed is refused rather than stored. The ticket reports
the refusal instead of appearing to have saved it.

**Orders** -- every order for the selected portfolio, filterable by status,
each pending row cancellable. The same (now stale) "nothing fills a pending
order yet" notice appears here too. Cancelling releases the order's reserved
cash back to the portfolio exactly.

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
