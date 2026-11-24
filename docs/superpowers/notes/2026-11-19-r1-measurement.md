# R1 settled: a rebalance re-weights what it re-selects

**M3c, Task 5.** This note discharges M3a **Ruling 14**, whose own words were:
*"R1 stands for M3a, recorded as a known understatement, and M3c must settle it
with a measurement before any momentum replica ships."* Task 3 built the
replica; this is the measurement, and the ruling it produced.

**Ruling: R1 is reversed.** `_refuse_reweight` is deleted and a rebalance now
re-weights every position it re-selects, to the same target quantity a fresh
entry would have taken. The reversal is a visible test change rather than a
silently changed number — `test_a_rebalance_does_not_resize_a_position_it_reselects`
became `test_a_rebalance_resizes_a_position_it_reselects` on the same fixture
asserting the opposite outcome, which is the form Ruling 14 asked for.

---

## The correction the brief needs first, because it changes what was measured

The task brief and Ruling 14 both describe the quantity at stake as a *weight*:
"`NIFTY200_MOM30` is equal-weight at a fixed `1/30`, so it re-weights only when
the basket composition changes — the difference may be modest."

**That is not what this entrant does, and the difference is why the measured
effect is a 43% rise in turnover rather than 0.3%.** `entrants/momentum.py` pins the weight to
`1 / basket_size`, *not* `1 / len(selected)` — its own docstring says so and
`test_every_selected_weight_is_one_thirtieth` pins it. So the declared weight
of a `nifty200_mom30` position is `0.033333` on **every** rebalance, whatever
the basket composition does. `_refuse_reweight` compared declared weights, so
it never fired for this entrant at all, in either direction. Under the brief's
reading there would have been nothing to measure.

What R1 actually suppressed is the **quantity**. `1/30` of ₹10,00,000 at a
close of ₹1,000 and `1/30` of ₹12,00,000 at a close of ₹1,400 are the same
weight and different share counts, so a constant-weight book drifts away from
its own target between rebalances and R1 declined to correct it. Ruling 14's
prose has this right where its summary does not — "an equal-weight book
therefore drifts between rebalances" — and the drift is the whole measurement.

Consequence for the brief's second-order claim: it holds, but weakly.
Equal-weight entrants are *not* the ones where R1 "barely bites". They are the
ones where it bites invisibly, because the guard that was supposed to make the
behaviour loud could not see a constant weight. An ATR-sized entrant would at
least have **raised**. This figure is still a lower bound for `clenow_momentum`,
which re-weights for drift *and* for a changed risk-parity weight, but it is
not a small one.

---

## The fixture

`backend/tests/research/test_r1_resize.py`, which is the measurement harness
and is kept so the figures can be reproduced. Both columns below come from
`_summary(run)` in that file, printed before any assertion runs. The
"re-weight" column is this commit:

```bash
cd backend && uv run pytest tests/research/test_r1_resize.py -q -s
```

The "no resize" column was taken at commit `e3f3d3d` — the last commit before
the reversal — with this file copied in and **nothing else changed**; the
fixture half of the file (`INSTRUMENT_COUNT` through `_seed`) is byte-identical
to what produced it. To reproduce that column, check `e3f3d3d` out, copy the
file in, and run the same command: the summary prints, and the test then fails
on the assertions that describe the reversed behaviour, which is the point of
them.

| | |
|---|---|
| entrant | `NIFTY200_MOM30` (`research/entrants/momentum.py`), unmodified: universe 200, basket 30, weight `1/30` quantized to `0.033333`, `SEMIANNUAL` |
| window | 2027-01-04 … 2028-12-29, **520 weekdays**, four semi-annual buckets |
| rebalance days | 2027-01-04, 2027-07-01, 2028-01-03, 2028-07-03 (fills the next session) |
| instruments | **35** — five more than `basket_size`, so the basket's composition can change |
| candles | **772 per instrument**: 252 sessions before the window plus its own 520. The first rebalance therefore sees exactly **253** closes, which is `TWELVE_MONTH_SESSIONS + 1`, `risk_adjusted_momentum`'s own floor. One fewer and every score is `None`, every selection is empty, and every assertion about resizing passes vacuously |
| prices | `close(t) = 1000 · Π(1 + drift) · (1 ± AMP)`, `open = high = low = close` |
| `AMP` | **0.005**, alternating sign every session. Never zero, so `realised_volatility` never collapses and no score is `None` for that reason. **Half** `test_momentum_entrants.py`'s 0.01, and that matters: at 0.01 the largest day-to-day rise is `1.004 × 1.01 / 0.99 − 1` = **2.43%**, above §5.5's +2% don't-chase limit, so every buy queued on a down-wobble day would be refused at the open and the measurement would have been of the don't-chase rule |
| drift ladder | `0.004 − rung × 0.0002`, `rung = (instrument + 7 × (t // 126)) mod 35` — the assignment rotates seven rungs every six months, so the 12-month ranking is a different permutation at each rebalance and names enter and leave |
| turnover | ₹1,000 cr on every bar of every instrument, so `index_universe_at`'s turnover ranking is a tie broken by `instrument_id` (all 35 names are inside a "top 200") and §4.2's impact term is negligible against a ₹10L book |
| charges | the seeded rates restated in `test_backtest.py::RATES`; initial cash ₹10,00,000 (§5.7) |

---

## The figures

| metric | R1: no resize (`e3f3d3d`) | R1 reversed: re-weight | change |
|---|---|---|---|
| **`cagr_after_costs`** | `0.08929285353880156` | `0.09293371720141552` | **+0.364 pp** (+4.08%) |
| **`turnover`** | `0.7225244033129309` | `1.0334943307009332` | **+43.04%** |
| **`cost_drag`** | `0.001309354154967135` | `0.0020522603943613493` | **+56.74%** |
| `max_drawdown` | `0.009861844807248166` | `0.010046844839118996` | +1.88% |
| `sharpe` | `0.6337965430646465` | `0.6612109894650481` | +4.33% |
| `hit_rate` | `0.0` | `0.0` | — |
| `avg_win` | `0.0` | `0.0` | — |
| `avg_loss` | `-0.2897989249291297` | `-0.280964000140929` | 3.05% less bad |
| **`trades`** | `15` | `15` | **0** |
| fills | 55 | 129 | +74 |
| — by reason | entry 40, removal 15 | entry 45, removal 15, **resize 69** | |
| charges paid | ₹2,126.26 | ₹3,468.76 | +63.14% |
| traded value | ₹16,39,729.64 | ₹23,37,327.79 | +42.54% |
| final equity | ₹11,92,615.09 | ₹12,00,839.32 | +₹8,224.23 |
| fills per day | 05 Jan 27: 30 entry<br>02 Jul 27: 5 removal, 4 entry<br>04 Jan 28: 5 removal, 3 entry<br>04 Jul 28: 5 removal, 3 entry | 05 Jan 27: 30 entry<br>02 Jul 27: 5 removal, 5 entry, 22 resize<br>04 Jan 28: 5 removal, 5 entry, 23 resize<br>04 Jul 28: 5 removal, 5 entry, 24 resize | |
| **names held after each rebalance** | **30, 29, 27, 25** | **30, 30, 30, 30** | |

### Four readings of that table

**1. The understatement is material, and it is in exactly the two metrics
Ruling 14 named.** §5.4 lists turnover and cost drag among the deciding
metrics. Reversing R1 **raised** this entrant's by **43.0%** and **56.7%**;
read the other way, R1 **understated** them by **30.1%** and **36.2%** of the
corrected figures. (An earlier version of this paragraph said "understated by
43% and 57%", which is the rise expressed as if it were the shortfall —
corrected in the M3c whole-branch fix wave, Ruling 61. Recompute from the table
above: `1.0334943307 / 0.7225244033 − 1` and `1 − 0.7225244033 / 1.0334943307`.)
§5.7 records "~4–5% p.a. cost drag from turnover" as the expectation these
figures are checked against; a drag understated by more than a third is not a
rounding difference against an expectation stated to one significant figure.

**2. R1 did not flatter this entrant's CAGR — it depressed it.** Ruling 14
predicted the error would "flatter exactly the entrants it applies to", via the
understated cost drag. True of the cost metrics; **false of the primary
metric** on this fixture, where re-weighting *earned* 0.36 pp of CAGR net of
the extra ₹1,342.50 of charges, and improved drawdown and Sharpe too. That is
fixture-specific and must not be generalised — a rotating momentum ladder makes
re-weighting profitable, because trimming the names about to rotate down and
topping up the ones rotating up is the strategy's own edge. The honest statement
is the one that does not depend on the fixture: **R1 reported the wrong number
for turnover and cost drag with a known sign, and the wrong number for CAGR
with an unknown sign.** Both are disqualifying for a figure that selects what
the product recommends; the second is worse, because nothing bounds it.

**3. The second half of the cost is not about cost at all: R1 could not hold
the basket.** Under R1 the book held 30 names, then 29, 27, 25. Five names left
at each rebalance and only four, three and three replacements were affordable —
§5.6 declined the rest, because a book that cannot trim its winners has no cash
to buy with. **A `nifty200_mom30` replica holding 25 names is not a replica of a
top-30 index**, and no field in `BacktestResult` says so. With the re-weight,
all five replacements fill at every rebalance and the basket stays at 30. This
was not predicted by Ruling 14 and is the finding this measurement adds to it.

**4. The trade-shaped metrics do not move, which is the design working.**
`trades` is 15 both ways, and `hit_rate`/`avg_win`/`avg_loss` move only because
the removals' cost basis changed. A re-weight closes no round trip — see the
accounting below — so reversing R1 did not quietly redefine what "a trade" is.

---

## What was implemented

`research/backtest.py`. The rule is one sentence: **a selected name's quantity
is `_target_qty(equity, weight, close)`, whatever it was yesterday**, and the
difference is ordered as a delta.

- `_refuse_reweight` is **deleted**, with `_Order.weight` and `_Position.weight`
  — both existed only to feed it.
- `_entry_qty` is renamed **`_target_qty`**: it now sizes a re-weight as well
  as an entry, and the rename is the signal.
- `_Simulation._rebalance` computes `target − held` for every selected name:
  `held == 0` is an `ENTRY`, a positive delta on a held name is a `RESIZE`
  top-up, a negative one a `RESIZE` trim, **a zero delta is not an order at
  all**, and a dropped name is still a `REMOVAL` of its whole quantity. One
  dict keyed by `instrument_id`, so a name can never be both removed and
  re-weighted. A **zero target** on a held name is the edge worth naming: it
  sells the whole holding as a `RESIZE` *and* records a
  `DeclineReason.BELOW_ONE_SHARE`, because the entrant asked for a position
  and the book ends without one.
- `FillReason.RESIZE` is new, so the turnover this reversal added is
  identifiable in `BacktestRun.fills` rather than mixed into basket churn.
- `_execute` learned three things: a buy into a held position *adds* to it
  rather than replacing it; a sell smaller than the holding is partial; a sell
  **larger** than the holding raises. The last mirrors the live engine's own
  refusal (`trading/validation.py`: "short selling is not supported") rather
  than inventing a guard. (The follow-on round gave it a fourth: each of its
  three `None` returns records a `Decline` naming its own rule.)
- `_gross_curve` accumulates quantities instead of assigning them. **This is
  the easiest thing in the change to get wrong and the hardest to notice**: an
  assignment or a bare `pop` corrupts only the *gross* curve, so
  `cagr_after_costs` stays correct while `cost_drag` — the one field that makes
  the cost model auditable from outside — moves silently. Sabotage S3 below is
  that exact mutation.

### The accounting: average basis, not lots

`_Position.paid` is no longer "cash out at entry"; it is what the **currently
held** quantity cost, charges included. A top-up adds its cash out; a
**partial** sell removes `paid × sold / qty` quantized to paise, which leaves
`paid / qty` unchanged; the sell that takes `qty` to zero reports its return
against whatever is left.

A FIFO lot queue was rejected rather than skipped. Lots would let a trim
realise the gain on specific shares, which matters for tax and not at all for
§5.4: no metric reads a per-share basis, and the four trade-shaped fields
(`trades`, `hit_rate`, `avg_win`, `avg_loss`) are per **position** — entry to
exit — which is the unit §5.7 defines when it says a rebalance strategy
"exits on removal at next rebalance". So **a partial resize realises nothing
and closes no round trip.** A position never resized has exactly M3a's
accounting, so no figure moved for an entrant that does not re-weight.

**The word "partial" is load-bearing and an earlier version of this paragraph
omitted it — the review round's F1.** A resize whose target is *zero shares*
sells the whole holding, so it closes the position and does count as a trade.
That is correct accounting rather than an exception to it, and it is common
rather than exotic: it happens whenever `equity × weight` no longer buys one
whole share, which the ₹30,000 run below hits seven times, supplying seven of
its ten trades and therefore most of its `hit_rate`. The `FillReason` stays
`RESIZE`: §5.7 defines removal as being dropped from the **selection** and
these names were not, so `REMOVAL` would have had to mean two things — the
defect `DeclineReason` exists to avoid, one layer up.

**`paid` includes charges where the engine's `holdings.avg_cost` excludes
them, and that is a deliberate divergence** (the review round's F6).
`trading/fills.py` states its own rule in its first bullet — `avg_cost` is the
weighted mean of fill *prices*, charges live in the ledger — and its
`realised_pnl` leaves buy-side charges out, having taken them from cash on the
day. This module needs a different quantity: `avg_win` and `avg_loss` are
documented as per-trade *return fractions* and §5.4's primary metric is CAGR
**after costs**, so a basis excluding the entry charge would report a return
net of the exit charge and gross of the entry one — neither the engine's split
nor an after-cost return. The gap is the buy-side charge rate, about **0.12%
of the fill price**: measured on
`test_a_resized_position_reports_its_round_trip_on_an_average_basis`'s rising
leg, **₹0.12 on a ₹101.06 share** and **0.267 pp** on the reported round-trip
return (1.24980 against the engine basis's 1.25247). It touches `hit_rate`,
`avg_win` and `avg_loss` and nothing else — no money, and no other metric
reads the basis. A reader comparing this module's `avg_win` against a live
`realised_pnl` per trade should expect that gap and not read it as a defect.

The review round also **confirmed the average-basis choice against the live
engine**: replaying entry → top-up → trim → close through `execute_fill`
matched cash to the paise at all four legs, and the engine has no lot queue at
all — one `avg_cost` scalar, left unchanged on a partial sell. FIFO would have
been the divergence, not the omission.

### Two alternatives rejected, with the reasons

**A different denominator for the sell side.** `_target_qty` divides by the
don't-chase limit grown by §4.1's `CASH_BUFFER` — the worst price a *buy* can
fill at. There is no affordability question on a trim, so `equity × weight /
close` looks truer. It was rejected because it would make the target differ
from the quantity an entry had just taken, so the first rebalance after **every**
entry would top up by ~2.5% for no reason the strategy asked for — turnover
would then be *overstated*, which is the error R1 was reversed to stop, in the
other direction. One function means `held == target` exactly when nothing has
drifted, which is what keeps a rebalance from trading for free.

**A no-trade band.** On a flat series a constant-weight 50% position drifts by
exactly its own entry friction, and the July rebalance sells **4 shares**:
₹399.76 of turnover paying ₹15.75 of charges — **3.9%** — because §4.4's
depository charge is a flat ₹15.34 per sell regardless of size. No real manager
trades that. A band was still rejected: the engine enforces no minimum order
value (`trading/validation.py` has none), so a band would be an unstated
parameter, and its only effect on the figures is to understate turnover. It is
pinned as a live cost in
`test_a_constant_weight_reselection_still_re_weights_to_the_drifted_target`
rather than hidden, so whoever wants a band later argues against a number.

### The one residual silent discard

A re-selection still does **not** carry its exit triple: a held position keeps
the `target`/`stop`/`exit_date` it was entered with, and a re-selection naming
different ones is discarded without a word. **This pre-dates the reversal** —
`_refuse_reweight` compared weights only, so a changed triple at an equal
weight was already dropped — and it is unreachable from every entrant shipped
so far, since each rebalance replica emits the all-`None` shape. Recorded here
for whoever first ships an entrant that is both triple-barriered and
rebalanced; the fix is either to apply the new triple or to refuse it, and that
is a separate ruling from this one.

---

## The follow-on: every refused instruction is now recorded, with its reason

Reading 3 above — R1 could not hold the basket — is a finding about a
*mechanism*, not only about R1: the simulation refused instructions at every
rebalance — nine across the window, growing 1, 3, 5 — and no field said so.
§5.6's clause is *"logged `not_taken` **with reason**"*; `backtest.py` quoted
it with the last two words truncated, and **five distinct rules all produced
the identical observable — a position that silently was not there.** M3a's whole-branch review raised this and filed it
as a documentation gap. This measurement is what showed it was the mechanism
by which a wrong book goes unreported, so it was closed before Task 6 rather
than after.

`BacktestRun.declines` now carries, per refused instruction, the day, the
instrument, the quantity wanted and which rule refused it. `DeclineReason`
keeps them distinguishable — **collapsing them is the defect, not the absence
of a list**. Five when this section was written; the review round below added
a sixth:

| reason | decided in | `qty` |
|---|---|---|
| `NO_SIGNAL_BAR` | `_rebalance` | **`None`** — no price to size against, so the quantity is unknowable rather than zero |
| `BELOW_ONE_SHARE` | `_rebalance` | `0` — the weight buys no whole share at that price |
| `NO_FILL_BAR` | `_execute` | the sized order that found no bar at the open |
| `DONT_CHASE` | `_execute` | the sized order the §5.5 cap refused |
| `CASH` | `_execute` | the sized order §5.6 could not afford |
| `SUPERSEDED_BY_TRIGGER` | `_net_day_orders` | the resize a same-bar **stop or target** displaced, or a trim an exit date displaced — added by the review round, see below |

`Decline.held` is what the book held at that moment, and it separates the two
divergences a bare count would merge: **`held == 0`** is a name the entrant
selected and the book does not have — basket decay, the shape this
measurement found — while **`held > 0`** is a re-weight or removal that did
not happen, so the book holds the right name in the wrong size. Different
faults, different fixes.

### The decay, measured through the record

Re-running this fixture with the re-weight disabled (sabotage D10 below)
reproduces R1's `turnover = 0.7225244033129309` and
`cost_drag = 0.001309354154967135` **to the last digit**, so it is that
regime rather than an approximation of it. The decline record over that run:

| rebalance | declines | reason | `held` |
|---|---|---|---|
| 2027-07-02 | 1 | `CASH` | 0 |
| 2028-01-04 | 3 | `CASH` | 0 |
| 2028-07-04 | 5 | `CASH` | 0 |

**Nine, not five, and the count grows because the shortfall compounds.** Five
names leave at each rebalance, but the entrant keeps re-selecting the ones it
could not afford last time, so each rebalance wants five replacements *plus
everything it still owes*: 5 wanted / 4 filled, then 6 / 3, then 8 / 3. The
basket reads 30 → 29 → 27 → 25 and the declines read 1 → 3 → 5. Two earlier
drafts of this note and the commit message for `e584bc1` said "five `CASH`
declines per rebalance"; that was an inference from the entry shortfall and
the measurement does not support it.

On §5.7's own ₹10L book, with the re-weight in place, `declines == ()` over
all four rebalances — and that is a proof rather than a coincidence. A
re-weighted book targets `1/1.0251` = **97.551%** of equity, so the cash a
rebalance needs is `0.97551 × equity − holdings`, i.e. `cash − 0.02449 ×
equity`: there is always **2.449%** of equity spare against charges of ~0.1%
of the day's traded value, and `_net_day_orders` puts every sell before every
buy so the day's proceeds fund the day's purchases.

### The other hazard the record exposes, on the same entrant

Run the identical `NIFTY200_MOM30` over the identical fixture on **₹30,000**
instead of ₹10L and `1/30` of the book is ₹1,000 against prices that start at
₹1,000 and compound upward, so only the cheapest few names clear one whole
share:

| | |
|---|---|
| declines | **103**, all `BELOW_ONE_SHARE`, all `qty = 0`; **seven carry `held > 0`** |
| `hit_rate` | `0.7` |
| per rebalance | 25, 25, 27, 26 — not uniform, because the drift ladder rotates |
| of which full liquidations | 7 `RESIZE` fills of 1 share each, which **close round trips**: 7 of the run's 10 trades, so `hit_rate = 0.7` is computed over them |
| basket actually held | **5, 5, 3, 4** of 30, measured by replaying the fills |
| `cagr_after_costs` | `0.030846399623294607` |
| `trades` | 10 |
| final equity | ₹31,937.03 |
| fills | 24 — 14 `entry`, 7 `resize`, 3 `removal` |

**Every other field reads as a working backtest**: a positive CAGR, ten closed
round trips, a rising curve, no error and no warning. `BacktestResult` has
nothing that distinguishes this from the full-capital run except magnitude,
and magnitude is exactly what a reader cannot audit without knowing what the
entrant asked for. Pinned by
`test_a_book_too_small_for_one_share_reports_a_plausible_figure_and_says_why`.

### What is, and is not, a decline when two orders collide

**This section said "netting is never a decline" and the review round proved
it wrong within the day, so it is rewritten rather than amended.** The
original reasoning: when `_net_day_orders` drops a trigger in favour of a
queued order for the same instrument (Ruling 2), the position is still sold by
the surviving order and its plan stays armed, so nothing the entrant asked for
went unfilled. **That holds only for a queued entry or removal.** It does not
hold for a resize, which is the case the reversal of Ruling 1 created and
which this paragraph did not know about — see "The review round" below.

As it now stands:

- a queued **entry** or **removal** beating a trigger is **not** a decline —
  the original reasoning, unchanged;
- a queued **resize** now *loses* to the trigger, and the suppressed top-up or
  partial trim **is** recorded (`SUPERSEDED_BY_TRIGGER`): the book ends flat
  where the entrant wanted it held at a size;
- a **resize to zero shares** losing to a trigger is **not** recorded — it
  wanted the position closed and the trigger closed it.

---

## Sabotage: what each half of the change is pinned by

Every mutation was applied to a `cp`-backed copy, its match count asserted
before the run and the file restored and `cmp`-verified after. All nine fired.

**The rows below name the failing test and do not give a count, and that is
a correction rather than an omission.** A count is a property of the tree it
was measured on — this file's own suite grew 182 → 188 → 191 → 193 across the
rounds — so every count in these tables was a figure that would drift with
the next test added, and one of them (R4) was simply wrong: it claimed two
tests where the mutation fires one. The named assertion is what a later
reader can re-run and check. Counts are kept only in the two rows where the
count *is* the claim: D8c firing **zero** tests, and R6 firing where D8c
fired none.

S1–S9 were measured at `8091bac`/`356480e`, D1–D10 at `e584bc1`, R1–R9 at
`164e424`. Re-measured at the final tree, S3 still fires **only** `cost_drag`
assertions, which is the one row whose claim is qualitative.

| | mutation | fired |
|---|---|---|
| S1 | a positive delta on a held name emits no order (**no top-up**) | `…resizes_a_position_it_reselects[falling]` on the fill tuple, and the real entrant's resize count (12 < 20) |
| S2 | a negative delta emits no order (**no trim**) | `…resizes_a_position_it_reselects[rising]`, the constant-weight 4-share trim, and the real entrant's basket completeness (4 entries, not 5 — the trim is what funds them) |
| S3 | `_gross_curve` assigns quantities instead of accumulating | **only** `cost_drag` assertions, in every test that has one — `cagr_after_costs`, turnover, fills and charges all still exactly right. This is the silent-failure shape the change is most exposed to, and the row's claim is the word "only" |
| S4 | a `RESIZE` fill pays no charge (**skips the cost model**) | the fill-tuple charge (`0` vs `268.41`) in `…_at_a_different_weight_is_resized_not_refused`, and the round-trip return in `…average_basis[falling]` |
| S5 | the oversell refusal is deleted | `test_a_sell_larger_than_the_holding_is_refused` |
| S6 | a trim leaves the cost basis untouched (no pro-rata reduction) | `…average_basis[rising]`: closed return `0.5946` against `1.2498` |
| S7 | `_rebalance_bucket` is hard-wired to `SEMIANNUAL`, ignoring the entrant | `test_the_backtester_acts_on_the_entrant_s_own_declared_cadence` (the quarterly half). Note that M3a's `test_a_semiannual_schedule_is_honoured…` does **not** fire — it is already semi-annual — which is exactly the gap this file closes |
| S8 | the `delta == 0` guard removed, so a name already at target still orders | the real entrant only (75 fills against 69). The unit fixtures never land exactly on target, and the consequence is phantom **zero-quantity** fills: no money moves, charges and traded value are unchanged. Reported rather than engineered around |
| S9 | a top-up **replaces** the position's quantity instead of adding to it | `…resizes_a_position_it_reselects[falling]` and the real entrant's basket completeness, reading 35 names against 30 |

### The decline record's own round, and the gap it found

Ten more mutations, same protocol, measured at `e584bc1` (188 tests).
**Nine fired; one did not, and finding that was the point of running it.**

| | mutation | fired |
|---|---|---|
| D1 | the `CASH` decline is not recorded | `test_an_entry_the_cash_cannot_cover_is_not_taken` |
| D2 | the `DONT_CHASE` decline is not recorded | `test_an_open_above_the_dont_chase_limit_is_not_taken` |
| D3 | the `NO_FILL_BAR` decline is not recorded | `test_a_queued_order_whose_instrument_prints_no_bar_is_declined` |
| D4 | the `BELOW_ONE_SHARE` decline is not recorded | `test_a_weight_that_buys_no_whole_share_is_declined_rather_than_silent`, and the real entrant's count (`0` against the expected total) |
| D5 | the `NO_SIGNAL_BAR` decline is not recorded | `test_a_name_with_no_bar_on_the_rebalance_day…` |
| D6 | **two reasons collapsed** (`DONT_CHASE = "cash"`) | `test_every_decline_reason_is_a_distinct_value` **only** — see below |
| D7 | `NO_SIGNAL_BAR`'s `qty=None` becomes `Decimal(0)` | `test_a_name_with_no_bar_on_the_rebalance_day…` |
| D8a | `_rebalance`'s `held` is always `0` | widely — but this is **not** a reporting mutation: `held` also computes `delta`, so zeroing it disables the whole re-weight path. Re-run as D8b |
| D8b | only the *reported* `held` in `_rebalance`'s record is zeroed | `test_a_name_with_no_bar_on_the_rebalance_day…` |
| D8c | `_execute`'s `held` is always `0` (there it feeds nothing but the three records, so this one **is** pure reporting) | **did not fire** — see below |
| D9 | the trim alone removed | 1 `CASH` decline, not the 9 of the full R1 regime: top-ups still run and spend the cash differently. Not the R1 shape, which is why D10 exists |
| D10 | a held name is never re-weighted in either direction — **the full R1 regime** | reproduces R1's turnover and cost drag to the last digit and yields the 9-decline table above |

**D6 is the most instructive firing, and the test that caught it then failed
to catch the same thing one reason later.** Collapsing `DONT_CHASE` into
`"cash"` left *both* per-reason tests green, because each compares against
`DeclineReason.DONT_CHASE` / `.CASH` symbolically — their expectations move
with the constant they are checking. That is this file's own header warning
("a test whose expectation tracks the value under test cannot see that value
change") recurring on a new field, and it is why
`test_every_decline_reason_is_a_distinct_value` restates the strings as
literals: it is the **only** witness for a collapse.

**But it was written as `len(set(reasons)) == 5` over a hand-listed five, and
it stopped being that witness the moment the review round added a sixth.**
Measured by the re-review: `SUPERSEDED_BY_TRIGGER = "cash"` → 191 passed;
`= "dont_chase"` → 191 passed. The test now reads the names off the class and
asserts the **whole name-to-string mapping**, which fails on a collapse *and*
on a seventh reason arriving unlisted — so it cannot fall behind the class
again. **Tenth instance of this family on the project, and the first created
by the fix for one of the previous nine.**

### The review round: a conflict the reversal created

The whole-branch review found six things. The serious one is a **defect the
reversal introduced**, not a gap in its record.

**`_net_day_orders` let a queued resize overwrite a trigger.** It was
`merged = dict(triggered); merged.update(queued)`. M3a's Ruling 2 ("a queued
order wins, and keeps the open's price") was sound while a queued order could
only be an **entry** or a **removal**: a removal and a stop exit the position
in the same direction, and an entry implies a flat position with no stop to
breach. **A RESIZE is the first queued order that can oppose a trigger**, so
the conflict is new and the old rule never considered it — a stop breached on
a top-up day was overwritten and the simulation bought **2,437 more shares**
into the breach.

Ruled: **a trigger beats a RESIZE; queued entries and removals keep M3a's
precedence.** The suppressed resize is recorded as
`DeclineReason.SUPERSEDED_BY_TRIGGER` — **except** when it wanted the
position closed anyway (a target of zero shares), where the trigger carried
the instruction out rather than refusing it.

**The first version of that ruling put all three trigger kinds together, and
a re-review corrected it. The argument was about the end state, and the end
state is the only thing that matches — §4.3's clock does not:**

```
| Stop-loss | LTP <= stop   ... if session opens below stop, at open   |
| Target    | LTP >= target ... if session opens above target, at open |
| Exit date | 15:20 IST on last trading day <= exit date | Market sell |
```

A stop or a target **can fire at the open**, so it contends with a queued
order for the same instant and one of them must lose. An exit date fires at
**15:20** — `_triggers` prices it at `bar.close` for exactly that reason — so
live, a top-up fills at 09:15 and the exit-date sell fills at 15:20: **two
fills, two charge sets, four hours apart.** Suppressing the buy recorded a
refusal that never happened and **understated turnover and cost drag**, which
are the two §5.4 metrics this whole task reversed R1 to stop understating.

So the rule is split by trigger kind *and* by direction:

- **stop or target + any resize** → the trigger wins, the resize is recorded;
- **exit date + a resize BUY** → **both execute**, buy first. One buy and one
  sell is still one sell, so `costs.py`'s `dp_applies = (side == SELL)`
  survives. The exit resolves its quantity at execution time
  (`_Order.whole_position`), or the top-up's shares would outlive §4.3's
  deadline;
- **exit date + a resize SELL (a trim)** → the trim is suppressed and
  recorded. Two sells of one instrument on one day *would* break
  `dp_applies`, collecting ₹15.34 twice. **This one is a known divergence
  from the live engine rather than a faithful reading of it** — live, the
  trim pays DP as the day's first sell and the 15:20 exit pays everything
  else, because the engine's `dp_charge_applies` is stateful. Honouring that
  needs `costs.py`'s DP rule to become stateful, which is a change to that
  module's own ruling; the cost of not doing it is one trim's turnover on a
  day no entrant shipped so far can reach.

Both halves are pinned: `test_an_exit_date_due_on_a_top_up_day_executes_both_orders`
and `test_an_exit_date_due_on_a_trim_day_suppresses_the_trim`.

The other five, each corrected at the source:

- **A resize *does* close a round trip when its target is zero shares**, so
  "a trim closes nothing" was false in five places. Seven of the ten trades in
  the ₹30k run are exactly that. Corrected rather than relabelled:
  `FillReason.REMOVAL` was rejected for the case because §5.7 defines removal
  as being dropped from the **selection**, and these names were not — giving
  `REMOVAL` two meanings is the defect `DeclineReason` exists to avoid, one
  layer up. A `BELOW_ONE_SHARE` decline is now recorded for a *held* name
  whose target collapses as well (96 → 103, seven with `held > 0`), so the
  query "names this entrant selected and could not hold" stops skipping every
  name it had already bought.
- **`Decline.held` on the `DONT_CHASE` path was still unwitnessed** — D8c's
  fix was one site short, and it is the site a weekly ATR re-weight hits most.
- **The ₹30k basket is 5, 5, 3, 4 of 30, not "5 to 7"**, which this note said
  twice. `basket_size − declines` counts selections that cleared one share,
  not positions: a name already held at the right size is neither ordered nor
  declined. `_holdings_after` replays the fills and is the only thing that
  knows.
- **Three stale figures**, including this note still telling Task 6 "there is
  no `not_taken` record in `BacktestRun`" one section after describing the
  record being built. An end-to-end audit then found six more — see below.
- **The cost basis includes charges where `holdings.avg_cost` excludes
  them.** Documented rather than matched: `avg_win`/`avg_loss` are after-cost
  return fractions and the engine deliberately splits buy-side charges into
  the ledger (`trading/fills.py`'s own first bullet). The gap is the buy-side
  charge rate — about **0.12% of the fill price**: ₹0.12 on a ₹101.06 share,
  **0.267 pp** on the reported round-trip return. It touches `hit_rate`,
  `avg_win` and `avg_loss` and nothing else; no money and no other metric
  reads the basis.

The review also **confirmed the average-cost choice against the live engine**:
replaying entry → top-up → trim → close through `execute_fill` matched cash to
the paise at all four legs, and the engine has no lot queue at all — one
`avg_cost` scalar, left unchanged on a partial sell. FIFO would have been the
divergence.

| | mutation | fired |
|---|---|---|
| R1 | M3a's plain merge restored — a resize overwrites a trigger | `test_a_trigger_beats_a_queued_resize_on_the_same_bar` (the 2,437-share buy into a breached stop) and `…only_wanted_the_position_closed_is_not_a_decline` |
| R2 | `Decline.held` zeroed on the `DONT_CHASE` path | `test_a_top_up_refused_by_the_dont_chase_limit_reports_the_holding` |
| R3 | the liquidation exemption removed — every suppressed resize recorded | `test_a_resize_that_only_wanted_the_position_closed_is_not_a_decline` |
| R4 | every suppressed resize treated as a liquidation — none recorded | `test_a_trigger_beats_a_queued_resize_on_the_same_bar` (`() == (Decline(…),)`). **This row claimed "2 tests" and the re-review measured one** — the *inversion* (R3) fires two, this mutation fires one, and the row named no test to check the count against. It is the reason this table now names tests instead of counting them |
| R5 | `BELOW_ONE_SHARE` recorded only for an unheld name (the pre-fix shape) | `…only_wanted_the_position_closed_is_not_a_decline` and the real entrant's decline total |
| R6 | `_execute`'s `held` zeroed (D8c re-run) | `test_a_decline_on_a_held_position…` **and** `test_a_top_up_refused_by_the_dont_chase_limit…` — **two**, where D8c fired **none** |
| R7 | the new precedence over-reaches to entries and removals | M3a's own `test_a_trigger_and_a_queued_removal_on_one_day_net_into_a_single_sell` — the scope guard |
| R8 | **an exit-date top-up suppressed** (the pre-N3 shape: the pair dropped rather than executed) | `test_an_exit_date_due_on_a_top_up_day_executes_both_orders` |
| R9 | **the sixth reason collapsed** (`SUPERSEDED_BY_TRIGGER = "cash"`) | `test_every_decline_reason_is_a_distinct_value` |
| R10 | a **seventh** reason added without being listed in the distinctness test | `test_every_decline_reason_is_a_distinct_value` — the half the old `len(set(...)) == 5` form could never see |
| R11 | the pair ordered **sell-then-buy**, inverting §4.3's clock | `test_an_exit_date_due_on_a_top_up_day_executes_both_orders` |
| R12 | `_Order.whole_position` ignored, so the exit-date sell keeps the pre-top-up quantity | `test_an_exit_date_due_on_a_top_up_day_executes_both_orders` — the residue hazard |
| R13 | the exit-date **trim** paired too, giving two sells of one instrument on one day | `test_an_exit_date_due_on_a_trim_day_suppresses_the_trim` |

All thirteen fired. R1 and R2 were the review's two mandated mutations, R8 and
R9 the re-review's; R1 and R7 were re-confirmed against the final tree after
the precedence split, since both touch the branch N3 rewrote.

---

## The figure audit, and why this section exists

**Two findings in two rounds were wrong numbers in this note rather than
wrong code** — F4's "5 to 7 of 30" against a real 5, 5, 3, 4, and F5's three
stale figures that survived the round written to correct figures. The second
is the worse signal: the controller relayed the 5-to-7 figure into the ledger
without re-checking it, so two readers carried the same wrong number. **A
measurement note whose figures drift is worse than no note, because its entire
value is that a later reader trusts it instead of re-measuring.** So every
figure here was re-derived or re-measured end to end at `a4f5464`, not only in
the sections each round edited.

**Re-measured and confirmed** (the harness at `a4f5464`, which includes the
review round's changes): every figure in the two columns of the main table;
the four rebalance dates and the per-day fill breakdowns; `declines == ()` on
the ₹10L book and 103 / 25,25,27,26 / 7-with-`held > 0` on the ₹30,000 one;
baskets 30,30,30,30 and 5,5,3,4; and the whole R1 column plus its 30,29,27,25
and nine-decline table, re-run through sabotage D10. **The review round moved
none of them** — `nifty200_mom30` emits no exit triple, so F3's trigger
precedence cannot fire for it, and a ₹10L book never drops a name below one
share, so F1's extra decline cannot either. That is a measured result, not an
inference from the diff. S3's qualitative claim — that it fires *only*
`cost_drag` assertions — was re-run and still holds at 191 tests.

**Corrected by the audit**, beyond F4 and F5:

1. The accounting section still carried F1's false claim verbatim ("a trim
   realises nothing and closes no round trip") after the code, the tests and
   the review section had all been corrected. The one place a reader looks for
   the accounting rule was the last place to get it.
2. "What is deliberately not a decline" told the next reader that netting is
   never a decline and not to add it. F3 reversed that the same day. Rewritten
   with its own history rather than amended, since the reasoning it gives is
   still right for entries and removals.
3. An **orphaned duplicate `## Why Task 6 is now possible` heading** — the
   follow-on section was inserted between a heading and its body, so the note
   had two of them, one empty.
4. `DeclineReason` described as "the five" after a sixth
   (`SUPERSEDED_BY_TRIGGER`) was added.
5. `1/1.0251` stated as **97.56%** with `0.9756` and "~2.44% spare"; it is
   **97.551%** and **2.449%**. Wrong in the third significant figure, in the
   one paragraph that argues `declines == ()` is a proof rather than a
   coincidence.
6. The largest day-to-day rise at `AMP = 0.01` stated as **2.44%**; it is
   **2.43%** (`1.004 × 1.01/0.99 − 1`). The claim it supports — that it
   exceeds §5.5's 2% cap — is unaffected, which is exactly why nothing caught
   it.
7. The `_rebalance` and `_execute` bullets in "What was implemented" still
   described the pre-follow-on, pre-review behaviour.

Items 5 and 6 are the ones worth a process note: both are arithmetic a reader
would have to redo to catch, both support conclusions that are true anyway,
and neither is pinned by a test. **Where a figure in this note is asserted
somewhere in `tests/research`, it cannot drift silently; where it is only
prose, it can.** The no-trade band's ₹399.76 / ₹15.75 / 3.9% survived three
rounds untouched because
`test_a_constant_weight_reselection_still_re_weights_to_the_drifted_target`
asserts all three.

### And then the re-review found six more, in the commit that wrote the above

**Six of the re-review's ten items were sentences that were true before
`a4f5464` and false after it** — the commit that established "a figure in
prose can drift silently" drifted six of its own. Recorded because the
pattern, not the instances, is the finding:

| | what had gone false |
|---|---|
| N1 | `_rebalance`'s docstring still stated the **pre-fix** precedence as current — "a trim can suppress a trigger… the stop is still armed and fires on the next bar" — every clause false, 200 lines from the function that now says the opposite. Its own closing *"unreachable from any entrant shipped so far"* is why nobody re-checked it, and the next entrant to ship re-weights weekly with a trailing stop |
| N2 | `test_every_decline_reason_is_a_distinct_value` still asserted `len(set(reasons)) == 5` over a hand-listed five, so the **sixth reason was collapsible with the suite green**. Both this note and the task report called that test "the only witness for a collapse" while it had stopped being one |
| N3 | the precedence itself: all three trigger kinds ruled together on an end-state argument, when §4.3's clock separates them (see the review-round section above) |
| N4 | `Decline.held`'s meaning stated as "right name, wrong size" in four places, including this note's prescription to Task 6 — and `test_r1_resize.py` called `held > 0` "structurally impossible" for `BELOW_ONE_SHARE` four lines above the assertion counting seven of them |
| N5 | "five distinct rules" / "the five reasons" / "the three decided in `_execute`" after a sixth reason in a third site |
| — | five figures, including R4's count and "24 of the 30 selections declined each time" — wrong twice, since the counts are 25/25/27/26 |

**The structural fix, not just the corrections.** Three of the six are a
docstring describing behaviour that moved under it, and all three were in the
*same* module as the change. Two defences are now in place rather than
vigilance: the sabotage tables name tests instead of counting them, so a row
cannot drift with the next test added; and
`test_every_decline_reason_is_a_distinct_value` asserts the whole
name-to-string mapping read off the class, so it fails both on a collapse and
on a new reason arriving unlisted. **The remaining exposure is prose in a
docstring, and the only mitigation this round found that works is the one N1
demonstrates in reverse: a "this is currently unreachable" sentence is a
marker for "nobody will re-check this", so it is now followed by what will
reach it.** R1 and R2 are the two the
review named as mandatory, and both were re-run against the final tree after
the note was finished rather than only during development.

**D8c did not fire, and the fix is a test rather than an argument.** All three
`_execute` decline fixtures declined a *new* name, so `held` was already `0`
in each and the lookup was unwitnessed for the case it exists for. Zeroing it
left all 187 tests passing. `test_a_decline_on_a_held_position_reports_what_
the_book_still_holds` now covers both reachable shapes — a top-up declined for
cash on a held position (funded away by a lower-`instrument_id` buy, which
`_net_day_orders`' ordering decides) and a removal that cannot fill, leaving
the book holding a name the entrant dropped — and D8c fires on it. This is the
eighth instance on this plan of a fixture that could not witness the thing it
was written for, and the first found by a sabotage rather than by review.

---

## Why Task 6 is now possible

`clenow_momentum` sizes by ATR risk parity, which recomputes a weight per
rebalance for names it keeps holding, so it hit `_refuse_reweight` by design and
could not have been built while it raised. It no longer raises, and the delta
path it needs is the same one this measurement exercises 69 times. `mom_regime`
("`nifty200_mom30`'s selection, scaled to cash in Risk-off mood") is unblocked
by the same change — for that entrant a weight change on held names *is* the
mechanic.

What Task 6 inherits, and should not have to rediscover: a re-weight is sized by
`_target_qty`, so an ATR weight arrives as a weight and the buffered denominator
is applied to it exactly as to an entry; a top-up is subject to §5.5's
don't-chase limit and §5.6's affordability, so an ATR weight that rises sharply
may be only partly honoured — and that shortfall is now **recorded**, in
`BacktestRun.declines`, which the follow-on round above added precisely
because this sentence used to end "and the shortfall is silent".

**For Task 6, and this prescription was wrong in its first form:**
`len([d for d in declines if d.held == 0])` is the basket-decay count, but
`[d for d in declines if d.held > 0]` is **not** the wrong-size one. `held`
is the holding at the moment of the refusal, not the state afterwards, and
two reasons end **flat** despite `held > 0` — `BELOW_ONE_SHARE` (the holding
is sold in the same rebalance; measured, all seven in the ₹30,000 run end
flat) and `SUPERSEDED_BY_TRIGGER` (the trigger closed the position). The
wrong-size query is `d.held > 0 and d.reason in {CASH, DONT_CHASE,
NO_SIGNAL_BAR}`. **Read `held` with the reason, never alone.** The
basket-completeness observation applies with more force to a risk-parity book,
where weights move every rebalance rather than only quantities — and one thing
that did not exist when this note was first written: **a trigger now beats a
queued resize** (`_net_day_orders`), so an ATR top-up on a bar that breaches
the position's stop is suppressed and recorded as
`DeclineReason.SUPERSEDED_BY_TRIGGER` instead of buying into the breach.

One last thing an ATR book will meet more often than an equal-weight one: a
re-weight whose target falls below one whole share **closes the position and
counts as a trade**, so `clenow_momentum`'s `trades`, `hit_rate`, `avg_win`
and `avg_loss` will include exits the entrant never asked for by name. Pair
the `RESIZE` reason with the quantity to separate them from partial
re-weights, and read the `BELOW_ONE_SHARE` declines alongside: a run with many
of those is a book too small for the basket it is selecting, not a strategy
that kept taking profits.
