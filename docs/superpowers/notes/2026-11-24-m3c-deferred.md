# M3c deferred items

M3c built §5.7's entrant set beyond the benchmark and its champion rule:
`index_universe.py` (point-in-time, turnover-ranked index reconstruction),
`factors.py` (the shared scoring primitives), `nifty200_mom30`,
`midcap150_mom50`, `lowvol50`, `clenow_momentum`, `dual_momentum`, and
`champion.py`. §5.7's entrant table has nine rows naming eleven entrant
codes; six of those codes now exist (`nifty50_bh` from M3a plus these five).
The champion rule competes the five M3c entrants; `nifty50_bh` is excluded
from every slot by code, as the benchmark (Ruling 50).

The decisions this milestone actually took, and why the code departs from its
own plan, are in `docs/superpowers/notes/2026-11-22-m3c-rulings.md` — written
during execution for the same reason as M3a's, and not duplicated here. This
file is for *unfinished* work and accepted residue, each with a blocker and an
owning milestone. An item with no owner is how it survives forever.

---

## The two items the owner most needs to see

Both are decisions `champion.py` took **beyond §5.7's text**, not readings of
it. Both are recorded as rulings (`2026-11-22-m3c-rulings.md`, "The champion
rule, and the two rulings the owner must see") and are repeated here because
a deferred note is where an owner looks for what to reconsider, not where a
ruling log is read end to end.

### 1. The drawdown gate reads the worse of backtest and live, once live counts

§5.7 weights only *CAGR* equally once 12 live months exist; it says nothing
about the drawdown constraint. `champion.py`'s `effective_drawdown`
(`backend/src/paperbull/research/champion.py`) reads the **worse** of the
backtest and live max drawdowns rather than the backtest alone, on the
argument that a drawdown is a worst case and averaging two worst cases
understates both.

**The cost:** a live max drawdown since launch never decreases. Unlike the
weighted CAGR, which can recover, one bad live stretch after month 12 removes
an entrant from the default view **permanently** — hysteresis cannot hold it
because it is no longer eligible — and because the default view falls back to
`None` rather than to the max-return ranking (decision 2, below), live data
alone can empty a slot.

**No blocker, no fix pending — this is the owner's call to keep or reverse.**
It is implemented and tested either way; reversing it means reading
`entrant.backtest.max_drawdown` unconditionally in `effective_drawdown`.

> **Kept by the owner, 2026-12-05 (M3e Task 3, R-F).** The owner reviewed
> both of this section's decisions together and kept this one as written:
> the worse-of-two live drawdown gate stands, with the cost above unchanged.
> Decision 2 below (item 2, "never traded → not champion") was reversed in
> the same sitting — see its own superseded-by note. See
> `docs/superpowers/notes/2026-12-09-m3e-rulings.md` ("Task 3", R-F) and
> the plan's R-F.

### 2. An entrant that never traded cannot be champion

The check is `backtest.turnover > 0` (`has_traded`, same file), not
`trades > 0` — `BacktestResult.trades` counts **closed** round trips, so a
book that bought once and is still holding reports `trades == 0` despite
having traded. The rule disqualifies an entrant whose out-of-sample backtest
never filled a single order.

**The cost:** in a bear window, an entrant that *rightly* sat in cash the
whole window (`clenow_momentum` with its Nifty-above-200-DMA gate shut,
`dual_momentum` with every leg's momentum negative) reports CAGR 0.0 and
drawdown 0.0, and loses the slot to an entrant that actually lost money. A
literal reading of §5.7 would crown the cash-sitter instead. This is most
likely in a short (6-month) walk-forward window.

**No blocker, no fix pending — also the owner's call.** Reversing it means
dropping the `has_traded` filter from `choose_champion`.

> **Superseded, 2026-12-05 (M3e Task 3, T3-R1).** The owner reversed this:
> `has_traded` no longer gates `choose_champion`'s eligibility, only reports
> the fact on the winner as `Champion.traded`. A cash-sitter can now win a
> slot, with exactly the bear-window cost this item already named. See
> `docs/superpowers/notes/2026-12-09-m3e-rulings.md` ("Task 3") and
> `research/champion.py`. Item 1 above (the worse-of-two drawdown gate) is
> unchanged by that decision and stands as written.

---

## Blocked entrants, each with a named blocker and owner

### `quality50` — blocked on fundamentals, owner: whichever milestone verifies §10

§5.7's `quality50` needs ROE, debt/equity and EPS growth variability. No
fundamentals data exists anywhere in this codebase — no table, no model, no
ingest call — and §10 lists "Upstox fundamentals API coverage and fields" as
an unresolved implementation-time verification that neither M3a nor M3c has
done. §5.2 additionally carries a lag caveat that would have to be honoured
point-in-time once fundamentals exist. `quality50` is the first entrant that
needs them and cannot be planned until the verification runs.

### `mom_regime` — blocked on M3b, which is blocked on a data gap with no engineering fix

§5.7's `mom_regime` is `nifty200_mom30`'s selection, scaled to cash in
Risk-off mood (§6.2). §6.2's Market Mood Score is M3b, and M3b cannot proceed:
`flow:fii_net` / `flow:dii_net` hold a few months against a 3-year percentile
requirement, NSE's own endpoint serves one day with no history, and NSDL — the
source §6.2 names — is an HTML scrape carrying FPI flows only, no DII at all.
Full detail in `docs/superpowers/notes/2026-11-17-market-series-depth-and-pcr.md`.
Do not stub a mood value to unblock `mom_regime` early: a fabricated regime
label would flow into a published CAGR.

### `ml_swing`, `ml_positional`, `factor_longterm` — blocked on M4, §5.1–5.5

Unchanged from the M3c plan's pre-flight: these three rows need the ML model
infrastructure (§5.1) that M3c does not build. Not revisited here because
nothing in M3c's work bears on them.

### Model portfolios (§4.6) and the Arena leaderboard — a follow-on plan

§5.7 requires every entrant to run its own live model portfolio (₹10L)
through the trading engine, and a Track-record leaderboard with overlaid
equity curves. `PortfolioKind.MODEL` exists at
`backend/src/paperbull/trading/enums.py:53-57` and **still has no writer** —
`grep -rn "PortfolioKind.MODEL" backend/src` finds no line at all (the
definition itself is spelled `MODEL = "model"` inside `class PortfolioKind`,
so it does not match either). This was split out of M3c's plan because it writes through the
live trading engine and adds API and frontend surface, where everything M3c
built is read-only research with no API and no screen. The champion rule
(`champion.py`'s `Entrant.live` / `live_months`) is already shaped to receive
a live result once one exists; nothing populates those fields today.

### The Swing slot has no champion until M4

No shipped entrant declares `Horizon.SWING`. §5.7's only Swing row is
`ml_swing`, blocked above on M4, so `choose_champion(horizon=SWING)` returns
`None` in both views. **The consequence for M3d:** its Swing Recommendations
page has no champion and therefore no picks to show until M4 ships an
entrant for that slot (M3c Ruling 60). Do not fill it by promoting a
Positional entrant; its picks are not on a Swing horizon. **Owner: M4**, with
M3d planning around the gap.

---

## Whole-branch review residue: ruled, with an owner

Raised by the whole-branch review (`.superpowers/sdd/2026-11-19-m3c-arena-entrants/whole-branch-review.md`)
and closed by its fix wave as rulings, not code, because the fix belongs to a
plan that does not exist yet.

### `clenow_momentum`'s regime gate leaks after a refused entry

`self._held` records what `select` returned, not what filled. A name whose
last gate-open entry was declined (`DONT_CHASE`, `CASH`, `NO_FILL_BAR`,
`BELOW_ONE_SHARE`) is still in `_held`, so if the gate then shuts while it is
ranked, the backtester enters it with the gate shut — §5.7's "buy only when
Nifty 50 > 200-DMA" is broken for that name (M3c Ruling 57).
`test_known_limitation_a_refused_entry_is_bought_after_the_gate_shuts`
(`backend/tests/research/test_clenow_momentum.py`) pins the current
behaviour end to end. **The fix needs holdings visible to `select()`** —
holdings in the `Strategy` protocol, or a `TargetPosition` marker meaning
"resize if held, never open" that the backtester (and later the live engine)
honours by skipping and recording a would-be entry. **Owner: the
model-portfolio follow-on plan**, which owns the protocol's next change
because running entrants live through the engine meets the same problem.
When it lands, invert that test's last assertion and rename it.

### Recovery time is carried by neither `BacktestResult` nor `Champion`

§5.7's max-return champion is *"shown with its worst drawdown **and recovery
time** prominently"*, and §5.7's per-entrant metric list includes recovery
time. Nothing in `research/` computes it; `champion.py`'s docstring quotes
the clause and no ruling assigned it until M3c Ruling 59. It is computable
from the equity curve `run_simulation` already returns, so it is a new
`BacktestResult` field rather than a backtester redesign. **Owner: the Arena
leaderboard follow-on plan**, the first caller that displays it.

### `Entrant.horizon` is supplied by the caller, not read from the strategy

`champion.py`'s `Entrant` takes `horizon` as a constructor argument, so
nothing ties an entrant's slot to the `Strategy.horizon` it declares — a
caller can put `lowvol50` in the Positional slot and the rule will rank it
there. Nothing constructs an `Entrant` in `backend/src` today (see
"`Entrant.live` / `live_months` have no populator" below). **Owner: M3d**,
alongside the `BENCHMARK_CODES` marker item below: the first leaderboard
caller should build `Entrant`s from strategies, reading `horizon` off them.

---

### Index candles leak into the session calendar — owner: the model-portfolio follow-on plan

Both calendars are built from `candles_daily` as "distinct `trade_date`s at or
before `as_of`": the one `index_universe_at` ranks on (Ruling 55), and the one
M3a's backtester trades on. `candles_daily` also stores index candles from the
yfinance path. 2026-10-23 holds **one** row, a NIFTY 50 index candle, and no
equity rows, yet both calendars count it as a market session. Measured in the
re-review: while that day is inside the window, every name's effective
turnover window is 19 of 20 sessions, so the fifteen-session floor is one
stricter. In the backtester, a rebalance that landed on such a day would find
no equity bar for any target. That is inferred from the code, not measured,
since 2026-10-23 is not a month's first session.

**Blocker:** none technical. Building the calendar from non-index rows
(excluding `asset_class = 'nse_index'`) is a small change. But it touches M3a's backtester
and every fixture that seeds a calendar, and it surfaced after the
whole-branch fix wave had been reviewed. **Owner:** the model-portfolio
follow-on plan. It is the first to run these backtests against real data,
where the effect would show.

## Review residue: accepted, not fixed

Each of these was raised during Task 7 or Task 8's review and kept as a named
divergence rather than closed, because closing it belongs to a module or a
milestone this plan does not own.

### `nifty50_bh.horizon` is `LONG_TERM` where §5.7 says "benchmark"

§5.7's entrant table gives `nifty50_bh` the slot **"benchmark"**, not a
horizon. `Horizon` has no benchmark member, so
`backend/src/paperbull/research/entrants/nifty50_bh.py`'s
`Nifty50BuyAndHold.horizon = Horizon.LONG_TERM` puts it in the long-term slot
as far as the type system is concerned. `champion.py` absorbs the mismatch at
the call site: `BENCHMARK_CODES` (built from `NIFTY50_BH.code`) removes it
from every slot in both views before eligibility is considered, and it cannot
defend as an incumbent either (M3c Ruling 50). Changing the entrant's
`horizon` field was out of Task 8's scope. **Owner: whichever milestone adds
a `Horizon.BENCHMARK` member or an equivalent** — until then, exclusion by
code is what keeps it out, and a second benchmark entrant would have to be
added to `BENCHMARK_CODES` by hand.

### `champion.py` imports an entrant module; the marker should move entrant-side when the leaderboard lands

`champion.py` imports `NIFTY50_BH` from
`paperbull.research.entrants.nifty50_bh` to build `BENCHMARK_CODES`, so the
core selection-rule module now depends on one specific entrant module. There
is no import cycle today. The review (Task 8) suggested moving the
benchmark marker onto the entrant side — e.g. a field on `Strategy` itself —
once a leaderboard caller exists to iterate entrants generically. **Owner:
M3d**, the first milestone with a leaderboard caller to design that interface
against.

### Task 5's stop-vs-resize trigger precedence is witnessed by no entrant

Task 5 (M3c) built the rule for what happens when a stop, target or exit-date
trigger and a re-weighting resize land on the same instrument on the same day
(`backend/src/paperbull/research/backtest.py`, `_net_day_orders` /
`_Order.whole_position`). It is exercised by unit tests but **no shipped
entrant sets a stop, target or exit date** — §5.7's row for `clenow_momentum`
states no stop rule, and `momentum.py` / `lowvol50.py` made the identical
choice (M3c Ruling 30). The mechanism is correct and currently unwitnessed by
production code. **Owner: the first entrant that carries a stop** —
`mom_regime` or one of the `ml_*` entrants, both later milestones.

### `ClenowMomentum` is a stateful singleton

`clenow_momentum.py`'s `ClenowMomentum` keeps `self._held` because the
`Strategy` protocol gives `select()` no view of current holdings, and §5.7's
"buy only when Nifty 50 > 200-DMA" must constrain entries without liquidating
the book when the gate shuts. It ships under the same
`CODE: Strategy = Class()` singleton export pattern as every stateless
sibling, with no structural guard against reuse corrupting `_held` (M3c
Ruling 31). Nothing reuses it unsafely today because no entrant registry or
walk-forward harness exists yet. **Owner: whichever milestone first builds an
entrant registry or a walk-forward harness** — it must construct
`ClenowMomentum()` per run, or reset `_held` at a defined point, and record
the choice. Do not assume the singleton is safely shareable because its
stateless siblings are.

### The GOLDBEES unit-split risk is unmeasured

`dual_momentum` trades GOLDBEES as its gold-proxy leg. An unrecorded
historical unit split on GOLDBEES would read as a false 12-month price crash
in the signal. Measured directly (read-only query, 2026-11-24):

```sql
SELECT count(*) FROM corporate_actions ca
  JOIN instruments i ON i.id = ca.instrument_id
  WHERE i.symbol IN ('NIFTYBEES', 'MID150BEES', 'GOLDBEES');
-- 0
```

`corporate_actions` has no rows for any of the three ETF proxies. **Owner:
whoever runs the ten-year `make backfill`** — check `corporate_actions`
coverage for these three symbols before trusting a long `dual_momentum`
backtest, and backfill it if NSE's corporate-action feed covers ETF unit
splits (unverified either way).

### All four ETF proxies have NULL `listing_date`

Measured directly (read-only query, 2026-11-24): `NIFTYBEES`, `MID150BEES`,
`GOLDBEES` and `LIQUIDBEES` all have `listing_date IS NULL` in `instruments`.
`universe_at` admits a NULL-listing-date instrument unconditionally, so for
`dual_momentum` it is the **no-candle-on-`as_of`** check — not the listing
date — that actually excludes MID150BEES before it listed (M3c Ruling 36).
Not a defect in M3c's entrant, which works around the gap correctly, but the
underlying data gap is unowned. **Owner: whichever milestone backfills
reference data for ETFs** — populate `listing_date` from NSE's instrument
master so a future consumer that trusts the field directly (rather than
re-deriving the same answer from candle presence, as `dual_momentum` does)
is not silently wrong.

### `dual_momentum`'s signal bias and its unanchored equity window

Two known biases are named in `dual_momentum.py`'s docstring rather than
corrected, because correcting them changes a published CAGR without a spec
basis for the correction (M3c Rulings 34, 35):

- **Dividends and expense ratio.** The Nifty 50 and Midcap 150 legs are
  scored from *price* index series (no constituent dividends); the gold leg
  is scored from GOLDBEES, net of its expense ratio. The net tilt is toward
  gold by roughly half a point of CAGR a year, and slightly toward cash.
  These figures are market-typical, not measured against this project's own
  data.
- **An unanchored equity window.** The two equity legs' 253-point lookback is
  a count of index-series points, not a date range — `market_series` is
  measured to be missing a point on 5 of 44 candle sessions, so the window
  can stretch past 252 sessions or end a day or two before the signal day.
  The gold leg's window, read from candles, always ends exactly on the signal
  day. Anchoring the equity legs to a date was rejected because the series
  lags recent candles, which would drop both equity legs on exactly the days
  that matter and hand the decision to gold or cash by construction, not by
  momentum.

**Owner: whichever milestone backfills or re-derives `market_series`
completeness** — closing the 5-of-44 gap removes the window-anchoring
asymmetry without needing a design change in `dual_momentum` itself.

### `Entrant.live` / `live_months` have no populator

`champion.py`'s `Entrant` dataclass carries `live: BacktestResult | None` and
`live_months: int` exactly as §5.7's *"metrics ... separately for live
paper-trading since launch"* requires, and `effective_cagr` /
`effective_drawdown` already read them once `live_months >= 12`. Nothing in
this codebase constructs an `Entrant` with a non-default `live` today —
`grep -rn "Entrant(" backend/src` outside test files finds nothing, because
there is no model-portfolio writer to produce a live result from (see "Model
portfolios" above). **Owner: M3d or whichever milestone builds the Arena
leaderboard caller** — it is the first thing that will construct `Entrant`
for real and therefore the first thing that needs a live-result populator.

---

## No real figure is obtainable yet

Every number M3c's test suite can produce comes from deterministic fixtures,
unchanged from M3a's position. Measured directly against the live database
(read-only transaction, 2026-11-24):

```sql
SELECT count(*), min(trade_date), max(trade_date)
FROM candles_daily;
-- 153660 rows, 2026-09-09 .. 2026-11-23
```

That is daily-ingest growth since M3a's own measurement
(`docs/superpowers/notes/2026-11-14-m3a-deferred.md`, 2026-11-09:
122,552 rows, 2026-09-09..2026-11-08) — about ten weeks of real history. **The
ten-year `make backfill` has never been run**, and M3a's deferred note also
found that `market_series` (the index series `nifty50_bh` and `dual_momentum`
both read) has no backfill driver at all, only a daily accumulation. Both gaps
are unchanged by M3c and are the owner's call; see that note for what a fix
needs. Until either runs, §5.7's champion rule has nothing out-of-sample to
compare beyond what the test fixtures assert.

---

## Not deferred, but worth stating

- **M3c produces no API surface and no screen**, same as M3a. Its deliverable
  is a champion chosen from figures a backtester computed, which is what
  makes it a foundation for M3d rather than a feature.
- **`dual_momentum` ships three of §5.7's three legs, not two plus cash.**
  The plan explicitly allowed shipping two legs plus cash if a gold/liquid
  proxy could not be found; Task 7 found GOLDBEES (by ISIN, in the ordinary
  equity universe) and excluded LIQUIDBEES on a measurement — its close sits
  at 999.99–1000.00 every session because it distributes yield as units, so
  its price return is cash under another name. This is not a gap, and is
  stated here only because the plan's own text suggested the opposite outcome
  might be needed.
- **`costs.py`'s DP charge rule should become stateful** (M3c's trigger-vs-resize
  rulings), which would remove the one known divergence between the
  backtester and the live engine on a day no shipped entrant can currently
  reach. Carried from the ruling log, not new here.
