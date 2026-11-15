# M3a Implementation Plan — Strategy interface, point-in-time data, costed backtester

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build the three foundations every later part of §5 runs on — the `Strategy` plug-in contract, a lookahead-safe point-in-time data accessor, and a shared backtester whose costs are the paper-trading engine's own.

**Architecture:** A new `paperbull.research` package. `PointInTimeData` answers only
from data at-or-before an `as_of` date, over a survivorship-free universe, with
corporate-action-adjusted prices from M2e's existing `apply_price_factors`. A
`Strategy` Protocol (§5.7, verbatim) returns `TargetPosition`s. The backtester
runs a Strategy over a date range using **`vectorbt`** (named by §5.4), with
per-trade costs computed by the engine's own `charge_breakdown` so a backtest
figure and a paper-trade figure are comparable rather than merely similar.

**Tech Stack:** Python 3.12, `vectorbt` (new), pandas/numpy (pandas already
present), SQLAlchemy 2 async, pytest + Hypothesis + testcontainers, ruff,
`mypy --strict`.

**Spec:** `docs/superpowers/specs/2026-09-14-paperbull-design.md` — §5.7
(Strategy interface and entrants), §5.4 (deciding metric and the named
backtester), §5.2 (point-in-time features), §3.4 (adjusted prices).

**Pre-flight:** `.superpowers/sdd/m3-scope-findings.md`. Read it. Two findings
bind this plan directly, and one of them limits what this milestone can
*demonstrate* as opposed to *build*.

---

## Global Constraints

Copied from the spec and from constraints this project has established and
measured. Every task's requirements implicitly include this section.

- **Money and quantities are `Decimal` with explicit `ROUND_HALF_UP`, never
  `float`.** Scales: `candles_daily` OHLC `NUMERIC(14,4)`, `holdings.qty`
  `NUMERIC(18,8)`, `holdings.avg_cost` `NUMERIC(14,4)`,
  `cash_ledger.amount` `NUMERIC(18,2)`, `corporate_actions.price_factor`
  `NUMERIC(20,10)`.
- **`vectorbt` computes in `float64`. That is the single hardest constraint in
  this plan and Task 1 settles it in one place.** See Task 1; no other task
  may convert between `Decimal` and `float`.
- **Cash is derived by summing `cash_ledger`, never stored.** A backtest does
  not write to `cash_ledger`; it must not pretend to.
- **No money arithmetic that is stored or sent may be computed in TypeScript.**
  (No frontend in M3a, but the API shapes it produces are read later.)
- **`price_factor` is the reciprocal** of §3.4's ratio: `qty ÷ factor`,
  `avg_cost × factor`. `Bonus 1:1` → `0.5` **doubles** a position; `Bonus 2:1`
  → `1/3` **triples**; a ₹10→₹2 split → `0.2` ×5. Reading §3.4's wording
  literally against the stored column inverts every field. `trading/corporate_actions.py`'s
  module docstring explains this at length — read it before touching prices.
- **The clock is §2.4's injected one, never the wall clock.** Trading-day
  boundaries are judged in **IST**.
- **An index is not tradeable** — four guard sites enforce it and each has a
  test. A Strategy may *read* an index series; it may never emit a
  `TargetPosition` for one.
- The Upstox broker token lives only in server environment variables — never
  logged, never in an exception message.
- Lock order, where this plan touches engine tables: every path locking more
  than one of {portfolio, holding, plan, order} takes the **`Portfolio`** lock
  first. M3a is read-only against those tables and should stay that way.

### How to sabotage a test, and how not to (Ruling 17 — earned twice, painfully)

Every task on this plan verifies its tests actually fire by breaking the code
and watching them fail. Twenty-one mutations on this project have failed to
fire, in seven distinct shapes, so the discipline is not optional. Two rules
about the *mechanics*:

1. **Restore with `cp`, never with `git checkout -- <path>`.** Copy the file to
   a backup, sabotage, measure, copy back. `git checkout --` reverts the whole
   file to HEAD, which silently destroys any **uncommitted edit in flight** —
   including edits elsewhere in the same file that have nothing to do with the
   sabotage. This destroyed real work twice on this plan: once the controller
   destroyed an implementer's 129 uncommitted lines, and once the implementer
   did the same to its own. Recovery was possible only because Python happened
   to leave a `.pyc` behind, which is an accident and not a safety net.
   **"Commit before you mutate" is not sufficient** — it protects the committed
   state, not the edit in flight.
2. **Assert the match count of your sabotage, not just that something failed.**
   A sabotage pattern that matches zero lines leaves the code untouched, so the
   suite stays green and proves nothing. That has happened twice here — once
   because the pattern omitted a trailing comment, once on a non-matching field
   list. `grep -c` your pattern before you believe a result, and treat "N
   passed" after a zero-match sabotage as **no evidence at all**.

### Two pre-flight findings that bind this plan

1. **The data in this database is ~0.1 years deep** (`candles_daily`:
   2026-09-09 .. 2026-11-02, 108,853 rows, 3,580 instruments), not the ten
   years §10's M1 scope describes. `make backfill START=... END=...` exists
   and works, and is an **operational prerequisite for meaningful figures**,
   not a build task here.
   **So: every correctness test in this plan runs on deterministic fixtures,
   never on whatever happens to be in the database.** That is the right design
   independent of the data situation — a backtester verified against real
   market data is verified against a moving target — but here it is also the
   only option, and no task may report a performance figure from live data as
   evidence of anything.
2. **`market_series` history is ~1 month and `pcr:nifty` is empty.** M3a does
   not need either (prices only). Do not build a Strategy here that depends on
   a mood component; that is M3b's problem and M3b has a data prerequisite of
   its own.

---

## File Structure

New package `backend/src/paperbull/research/`:

| File | Responsibility |
|---|---|
| `numeric.py` | **The only** `Decimal` ↔ `float` boundary in the codebase's research path. Nothing else converts. |
| `pit.py` | `PointInTimeData`: the lookahead-safe accessor. Candles, universe, index series, all at-or-before `as_of`. |
| `universe.py` | Survivorship-free universe resolution at a date, including later-delisted instruments, with point-in-time symbols. |
| `strategy.py` | §5.7's `Strategy` Protocol, `TargetPosition`, `Horizon`, `RebalanceSchedule`. Types only, no logic. |
| `costs.py` | Bridges `trading/charges.py` into a per-trade cost the backtester can apply. No rate tables of its own. |
| `backtest.py` | Runs a `Strategy` over a date range through `vectorbt`; returns §5.4's metric set. |
| `entrants/nifty50_bh.py` | §5.7's benchmark entrant. The simplest possible `Strategy`, and the thing that proves the harness end to end. |

Tests mirror this under `backend/tests/research/`.

Why a new package rather than extending `trading/`: `trading/` is the live
engine and is locked, transactional and user-facing. Research code is
read-only, batch, and allowed to be slow. Keeping them apart is also what lets
`costs.py` *import* the engine's charge rules without the engine ever
importing research.

---

## Task 1: The `Decimal`/`float` boundary, and `vectorbt` pinned

**Files:**
- Create: `backend/src/paperbull/research/__init__.py`, `backend/src/paperbull/research/numeric.py`
- Modify: `backend/pyproject.toml`
- Test: `backend/tests/research/test_numeric.py`

**Interfaces:**
- Produces: `to_float(value: Decimal) -> float`, `from_float(value: float, scale: Decimal) -> Decimal`, and the module-level constants naming each scale.

**This task exists because §5.4 names `vectorbt` and this project forbids
`float` for money.** Both are binding and they appear to contradict. They do
not, and the resolution must live in exactly one file so a reviewer can audit
it by reading one page:

- **Money that is stored or sent stays `Decimal`.** Prices read from
  `candles_daily`, charges from `charge_breakdown`, and any figure persisted
  or returned by an API are `Decimal` throughout.
- **`vectorbt` is handed `float64` arrays and returns performance
  *statistics*.** CAGR, max drawdown, Sharpe, hit rate and turnover are
  **ratios, not money** — nobody is owed them, and `float` is the correct type
  for a ratio computed over a long series.
- **The conversion happens at the array boundary, once, in `numeric.py`**, and
  nothing downstream of `vectorbt` is ever converted *back* into a stored money
  figure. If a later task finds itself wanting `from_float` to produce a rupee
  amount that gets persisted, that is the signal that the design has been
  broken, not that the helper needs widening.

- [ ] **Step 1: Write the failing tests.**

```python
from decimal import Decimal
import pytest
from paperbull.research.numeric import PRICE_SCALE, from_float, to_float


def test_a_price_survives_the_round_trip_at_its_own_scale() -> None:
    # 4dp is candles_daily's OHLC scale. A price that round-trips is the
    # minimum bar for handing prices to vectorbt at all.
    price = Decimal("1250.6500")
    assert from_float(to_float(price), PRICE_SCALE) == price


def test_the_round_trip_is_not_claimed_to_be_exact_in_general() -> None:
    # 0.1 is not representable in binary. This asserts the *documented*
    # behaviour -- quantized back to scale, not bit-identical -- so nobody
    # later "fixes" the helper into something that silently loses paise.
    assert from_float(to_float(Decimal("0.1")), PRICE_SCALE) == Decimal("0.1000")


def test_from_float_rounds_half_up_not_bankers() -> None:
    # Python's default is ROUND_HALF_EVEN. This project's rule is HALF_UP
    # everywhere, and a backtester that disagreed with the engine on a tie
    # would produce figures that cannot be compared with paper trading.
    assert from_float(0.00005, Decimal("0.0001")) == Decimal("0.0001")


def test_to_float_refuses_a_non_decimal() -> None:
    # The whole point of this module is that conversions are deliberate.
    # Accepting a float input would make it a no-op people call by accident.
    with pytest.raises(TypeError):
        to_float(1250.65)  # type: ignore[arg-type]
```

- [ ] **Step 2: Run them, watch them fail.**

Run: `cd backend && uv run pytest tests/research/test_numeric.py -v`
Expected: collection error — `paperbull.research` does not exist.

- [ ] **Step 3: Implement `numeric.py`**, with the boundary argument from this
  task's preamble written into the module docstring, not just the plan. A
  future reader needs to know why a `float` appears anywhere in this codebase.

```python
from decimal import ROUND_HALF_UP, Decimal

PRICE_SCALE = Decimal("0.0001")   # candles_daily OHLC, NUMERIC(14,4)
MONEY_SCALE = Decimal("0.01")     # cash_ledger.amount, NUMERIC(18,2)
QTY_SCALE = Decimal("0.00000001") # holdings.qty, NUMERIC(18,8)


def to_float(value: Decimal) -> float:
    if not isinstance(value, Decimal):
        raise TypeError(f"to_float expects Decimal, got {type(value).__name__}")
    return float(value)


def from_float(value: float, scale: Decimal) -> Decimal:
    return Decimal(str(value)).quantize(scale, rounding=ROUND_HALF_UP)
```

- [ ] **Step 4: Add `vectorbt` to `pyproject.toml`, pinned**, and record the
  resolved version in the task report. Then **verify it imports and that its
  own version of `numpy`/`pandas` has not broken the existing suite** — run
  the full backend suite, not just this file. A dependency that quietly pins
  `numpy` down a major version would show up here and nowhere else.

- [ ] **Step 5: Run the tests, watch them pass, then mutate.** Change
  `ROUND_HALF_UP` to `ROUND_HALF_EVEN`; drop the `isinstance` check; change
  `PRICE_SCALE` to 2dp. Each must fail a **named** test. Confirm each sabotage
  produced the behaviour it was meant to simulate and name the evidence.

- [ ] **Step 6: Commit.**

```bash
git commit -m "feat(research): the one Decimal/float boundary, and vectorbt pinned" -- \
  backend/src/paperbull/research backend/tests/research backend/pyproject.toml
```

---

## Task 2: The survivorship-free universe at a date

**Files:**
- Create: `backend/src/paperbull/research/universe.py`
- Test: `backend/tests/research/test_universe.py`

**Interfaces:**
- Consumes: `Instrument` (`market_data/instruments/models.py`), which carries `symbol`, `symbol_as_of`, `isin`, `is_suspended`, `asset_class`.
- Produces: `async def universe_at(session, as_of: date) -> list[UniverseMember]` where `UniverseMember` is a frozen dataclass of `instrument_id`, `isin`, `symbol` (as of that date), `asset_class`.

**§5.7 requires a "survivorship-free Bhavcopy universe", and survivorship bias
is the single most common way a backtest flatters itself.** A universe built
from *today's* instrument list silently excludes everything that has since
been delisted — which is disproportionately the losers — so every strategy
looks better than it was. This task exists to make that impossible rather than
unlikely.

Two concrete requirements, both checkable:

- **An instrument that existed at `as_of` and has since been delisted or
  suspended must be present.** `is_suspended` is a *current-state* column — M2d
  established that keying on the state rather than the transition froze ~830
  live instruments — so it must **not** filter this query. Suspension governs
  whether something can be *traded now*, not whether it existed then.
- **The symbol must be the symbol as of that date.** `Instrument.symbol_as_of`
  exists for this. A strategy logging `symbol` for a historical date must not
  print today's name for a company that was renamed.

- [ ] **Step 1: Write the failing tests.** At minimum:

```python
async def test_a_since_delisted_instrument_is_in_a_historical_universe(db_session):
    """Survivorship bias, made impossible rather than unlikely.

    An instrument suspended *today* still existed at `as_of`, and excluding
    it is how a backtest quietly drops its losers.
    """
    live = await make_instrument(db_session, symbol="ALIVE", isin="INEALIVE001")
    gone = await make_instrument(db_session, symbol="GONE", isin="INEGONE0001")
    gone.is_suspended = True
    await db_session.commit()

    members = await universe_at(db_session, date(2026, 10, 1))
    ids = {m.instrument_id for m in members}
    assert live.id in ids
    assert gone.id in ids, "a since-suspended instrument was dropped from history"


async def test_the_symbol_is_the_one_in_use_at_that_date(db_session):
    ...  # symbol_as_of after `as_of` must not leak today's name backwards


async def test_an_index_is_not_in_the_tradeable_universe(db_session):
    ...  # asset_class = nse_index; "an index is not tradeable" is a global constraint
```

- [ ] **Step 2: Run them, watch them fail.**
- [ ] **Step 3: Implement `universe_at`.**
- [ ] **Step 4: Mutate.** Add an `is_suspended.is_(False)` filter (must fail the
  delisted test); drop the `symbol_as_of` comparison; drop the index exclusion.
  **Each must fail a named test.** Note this project's history here: adding a
  suspension filter where it does not belong is a real defect that shipped once
  and was caught by measurement, so this mutation is not hypothetical.
- [ ] **Step 5: Commit.**

---

## Task 3: `PointInTimeData` — the accessor that cannot look ahead

**Files:**
- Create: `backend/src/paperbull/research/pit.py`
- Test: `backend/tests/research/test_pit.py`

**Interfaces:**
- Consumes: `universe_at` (Task 2); `candles/queries.py`'s `apply_price_factors(candles, factors)`; `corporate_actions/service.py`'s `price_factors(instrument_id)`; `series/keys.py` for index series.
- Produces:
  ```python
  class PointInTimeData:
      as_of: date
      async def candles(self, instrument_id: int, lookback: int) -> list[Candle]
      async def universe(self) -> list[UniverseMember]
      async def index_series(self, series_key: str, lookback: int) -> list[SeriesPoint]
  ```

**This is the most expensive piece in the plan to retrofit, and the reason M3
is being built in this order.** A lookahead bug discovered after three
subsystems are built on top invalidates every backtest figure above it, and
there is no way to tell from the figures that it happened. So it gets the
strongest guarantee in the plan.

**Prices must be adjusted, and M2e already built that.** §5.7 says "adjusted
prices". `apply_price_factors` exists, is tested against real factors, and is
the chart-side half of §3.4. **Use it; do not reimplement the reciprocal.**

- [ ] **Step 1: Write the failing tests, including the two that matter most.**

```python
async def test_no_returned_candle_post_dates_as_of(db_session):
    """The whole contract, asserted directly."""
    ...


@given(offset=st.integers(min_value=1, max_value=400))
async def test_nothing_after_as_of_is_ever_returned_for_any_lookback(db_session, offset):
    """A property, not an example.

    An accessor that leaks the future on one particular lookback length and
    not others is exactly the bug this class exists to prevent, and a single
    example would not find it.
    """
    ...


async def test_prices_are_corporate_action_adjusted(db_session):
    """A 1:1 bonus (`price_factor` 0.5) halves the pre-ex-date close.

    Reads the factor from `corporate_actions` and goes through
    `apply_price_factors` -- so if that function's reciprocal convention ever
    flips, this fails rather than silently doubling every historical price.
    """
    ...


async def test_a_factor_whose_ex_date_is_after_as_of_is_not_applied(db_session):
    """Point-in-time applies to corporate actions too, and this is the subtle
    half: on 2026-10-01 a split with an ex-date of 2026-10-15 had not
    happened, so adjusting for it is lookahead wearing an accountant's hat.
    """
    ...
```

- [ ] **Step 2: Run them, watch them fail.**
- [ ] **Step 3: Implement `PointInTimeData`.** Prefer making lookahead
  *structurally impossible* over filtering it out — e.g. the `as_of` is set at
  construction and every query derives its upper bound from it, so there is no
  code path that takes a date from a caller.
- [ ] **Step 4: Mutate.** Change `<=` to `<` and `<` to `<=` on each date
  bound; drop the factor-ex-date filter; skip `apply_price_factors` entirely;
  invert the factor. **Each must fail a named test.** Report the figures, not
  just "it failed".
- [ ] **Step 5: Commit.**

---

## Task 4: §5.7's `Strategy` contract, verbatim

**Files:**
- Create: `backend/src/paperbull/research/strategy.py`
- Test: `backend/tests/research/test_strategy.py`

**Interfaces:**
- Produces: `Horizon`, `RebalanceSchedule`, `TargetPosition`, `Strategy`.

Types only — no logic, no IO. The spec gives this almost verbatim and it
should be transcribed rather than redesigned:

```python
class Strategy(Protocol):
    code: str                      # e.g. "nifty200_mom30"
    horizon: Horizon               # swing | positional | long_term
    rebalance: RebalanceSchedule   # daily | weekly | monthly | semiannual
    def select(self, as_of: date, data: PointInTimeData) -> list[TargetPosition]
```

`TargetPosition`: `instrument_id`, `weight`, and **optional** `target` / `stop`
/ `exit_date` — §5.7 notes rebalance strategies exit on removal at the next
rebalance rather than carrying their own exits, so those three must be
genuinely optional and the backtester must handle both shapes.

- [ ] **Step 1: Write the failing tests.** `weight` is a `Decimal` and must be
  in `(0, 1]`; a `TargetPosition` is frozen; a trivial class satisfying the
  Protocol type-checks under `mypy --strict` (assert this with a
  `typing.assert_type` or an explicit `Strategy` annotation that would fail the
  type check if the Protocol drifted).
- [ ] **Step 2: Run them, watch them fail.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Commit.** (No mutation battery: this task has no behaviour to
  sabotage. Say so in the report rather than inventing one — this project has
  eighteen mutations that failed to fire, and a fabricated battery on a types
  module would be a nineteenth.)

---

## Task 5: Costs — the engine's own, not a second opinion

**Files:**
- Create: `backend/src/paperbull/research/costs.py`
- Test: `backend/tests/research/test_costs.py`

**Interfaces:**
- Consumes: `trading/charges.py` — `ChargeRates`, `ChargeBreakdown`, `charge_breakdown(...)`; `trading/pricing.py` — `apply_slippage`, `align_to_tick`.
- Produces: `def trade_cost(*, side, price: Decimal, qty: Decimal, rates: ChargeRates) -> Decimal` and a `vectorbt`-shaped fee representation built from it.

**§5.7 requires "the same cost/slippage model" as the engine, and this is the
task where "same" either means identical or means nothing.** Import
`charge_breakdown`; do not copy a rate table, do not round differently, do not
approximate brokerage as basis points. A backtest whose costs are 3% off
produces a CAGR that cannot be compared with the paper-trading record, which
is §5.4's *primary* deciding metric.

- [ ] **Step 1: Write the failing tests.** The one that matters:

```python
def test_the_backtest_cost_equals_the_engine_cost_to_the_paisa():
    """Not 'close to' -- equal. §5.4 compares backtest CAGR against the live
    record, and a cost model that disagrees makes that comparison meaningless.
    """
    engine = charge_breakdown(side=..., price=Decimal("1250.65"), qty=Decimal("100"), rates=RATES)
    assert trade_cost(side=..., price=Decimal("1250.65"), qty=Decimal("100"), rates=RATES) \
        == engine.total
```

Plus: slippage goes **against** the trader on both sides (the engine's
`apply_slippage` contract); a sell's STT differs from a buy's (if the rate
table says so — check, do not assume); the cost of a zero-qty trade is zero
rather than a minimum brokerage.

- [ ] **Step 2: Run them, watch them fail.**
- [ ] **Step 3: Implement.** Thin by design. If this file grows a rate, a
  rounding rule or a special case, that is a sign the engine's function should
  have been called instead.
- [ ] **Step 4: Mutate.** Replace `charge_breakdown` with a basis-point
  approximation (must fail the to-the-paisa test); drop slippage; flip
  slippage's direction. **Each must fail a named test.**
- [ ] **Step 5: Commit.**

---

## Task 6: The backtester

**Files:**
- Create: `backend/src/paperbull/research/backtest.py`
- Test: `backend/tests/research/test_backtest.py`

**Interfaces:**
- Consumes: Tasks 1–5.
- Produces:
  ```python
  @dataclass(frozen=True)
  class BacktestResult:
      cagr_after_costs: float     # §5.4's primary metric
      max_drawdown: float
      sharpe: float
      hit_rate: float
      avg_win: float
      avg_loss: float
      turnover: float
      cost_drag: float            # CAGR before costs minus after
      trades: int

  async def run_backtest(session, strategy: Strategy, *, start: date, end: date,
                         rates: ChargeRates) -> BacktestResult
  ```

**Every metric §5.4 names, including `cost_drag`**, which is the one that makes
the cost model auditable from the outside: a backtest reporting a cost drag of
zero is reporting that it forgot to apply costs.

**Correctness is proved on fixtures, never on live data** (see Global
Constraints). Use a short deterministic price series whose correct answer can
be computed by hand and written into the test as a literal.

- [ ] **Step 1: Write the failing tests.**
  - A flat price series yields a CAGR of 0 before costs and a **negative**
    CAGR after them — the simplest possible proof that costs are applied.
  - A monotonically rising series over a known span yields a hand-computed
    CAGR; assert the literal.
  - A strategy selecting nothing produces `trades == 0` and does not raise.
  - `cost_drag` equals (CAGR before) − (CAGR after), computed independently in
    the test rather than read back from the same code path.
  - **Rebalance schedules are honoured:** a `semiannual` strategy whose
    `select` returns a different set every day still trades twice a year. Pin
    this; it is where a vectorbt integration most easily ignores the Strategy.
- [ ] **Step 2: Run them, watch them fail.**
- [ ] **Step 3: Implement** on `vectorbt`, converting at `numeric.py`'s
  boundary and nowhere else.
- [ ] **Step 4: Mutate.** Skip cost application (must fail the flat-series
  test); ignore the rebalance schedule; use unadjusted prices; annualise with
  365 instead of ~252 trading days. **Each must fail a named test.**
- [ ] **Step 5: Commit.**

---

## Task 7: `nifty50_bh` — the entrant that proves the harness

**Files:**
- Create: `backend/src/paperbull/research/entrants/__init__.py`, `backend/src/paperbull/research/entrants/nifty50_bh.py`
- Test: `backend/tests/research/test_nifty50_bh.py`

**Interfaces:**
- Consumes: `Strategy` (Task 4), `PointInTimeData` (Task 3) — specifically
  `index_series(series_key: str, lookback: int) -> list[SeriesPoint]`, where
  `SeriesPoint` carries `trade_date` and `value`; `series/keys.py`'s
  `NIFTY_50`; and from Task 6 `run_backtest`, `BacktestResult`, and
  **`score_curve(curve: Sequence[tuple[date, Decimal]]) -> BacktestResult`**.
- Produces: a `Strategy` implementation with `code = "nifty50_bh"`.

**`score_curve` is Task 6's, added in its fix round — see Ruling 15.** This
task does **not** touch `backtest.py`. An earlier version of Ruling 13 told
this task to score the benchmark "through the same metric computation the
backtester uses" on the premise that such a path was already public. It was
not: `_statistics` is module-private and returns three of the nine metrics,
and `_metrics` is a method on `_Simulation` needing `gross`, `returns`,
`fills` and the simulation's own days and initial cash. So this task's only
routes were a cross-module private import or a reimplementation of CAGR — the
second being exactly what Ruling 13 existed to prevent. Task 6 now exposes
`score_curve`, so build the benchmark's equity curve as
`[(point.trade_date, point.value) for point in series]` and hand it straight
to that function. `trades`, `cost_drag`, `hit_rate`, `avg_win`, `avg_loss` and
`turnover` come back structurally zero and that is correct — an index
reference executes no trades, pays no charges and suffers no drag. If
`score_curve` is absent from `backtest.py` when you start, stop and report it
rather than reaching for `_statistics`.

**It shipped in `1950eeb` with exactly that signature.** Three things about it
you need:
- It raises `ValueError` below two points, like `run_simulation` — one value
  spans no return period. Your fixture series needs at least two.
- `_metrics` routes through it, so the benchmark and every entrant are scored
  by one function rather than two that agree today. Do not add a parallel path.
- **Its max drawdown is computed from the level curve, not the return series**,
  and that was a bug fix in the same commit. `vectorbt`'s returns accessor
  rebases at the second point, so the first point could never be the peak and
  any decline beginning on day one was missed in full — on a flat-price fixture
  it reported exactly `0.0` for a curve that had fallen. This matters to you
  directly: §5.7's champion rule gates on `max drawdown <= 25%` **measured
  against the benchmark you are building**, so if your fixture series starts
  at its peak, the drawdown you assert is one the old code would have reported
  as smaller or as zero. Assert the figure you compute by hand from the levels.

§5.7's benchmark row: *"Nifty 50 buy & hold — benchmark — Index series."* The
simplest entrant that exists, chosen deliberately as M3a's final task because
it exercises the whole chain — contract, point-in-time read, costs, backtester
— while having an answer a human can verify by looking at two index levels.

**One trap, and it is the global constraint:** an index is **not tradeable**.
This entrant must read the Nifty 50 *series* (`series/keys.py`'s `NIFTY_50`)
and must **not** emit a `TargetPosition` for an index instrument. If a buy-and-
hold benchmark cannot be expressed without doing so, say that in the report
rather than widening the guard — four guard sites enforce this and each has a
test.

- [ ] **Step 1: Write the failing tests.** It emits no index
  `TargetPosition`; **its CAGR is computed from the index *series*, not from
  the simulated portfolio** (corrected during execution — see below); and it
  is insensitive to `as_of` beyond needing one price.

  **Corrected after Task 6 (Ruling 13).** This step originally said "over a
  fixture series its backtest CAGR matches a hand-computed figure", which
  assumed `run_backtest` scores the benchmark. It does not, and Task 6
  measured why: because `select` returns `[]` (Ruling 4 — a benchmark is a
  returns series, not a portfolio), the simulated portfolio never trades, so
  `run_backtest` reports **CAGR 0**. That is *correct for a portfolio that
  never traded* and useless as a benchmark column. So the benchmark's equity
  curve is built from `PointInTimeData.index_series` and run through **the
  same metric computation the backtester uses**, so benchmark and entrants
  are measured by identical formulas rather than merely comparable ones.
  Task 7 must **also** still assert the harness scores a position-free
  entrant without raising (`trades == 0`).
- [ ] **Step 2: Run them, watch them fail.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Mutate.** Make it emit an index position (must fail a named
  test); make it rebalance.
- [ ] **Step 5: Commit.**

---

## Task 8: Docs, the ruling log, the deferred note, and the gate

**Files:**
- Create: `docs/superpowers/notes/<date>-m3a-rulings.md`
- Create: `docs/superpowers/notes/<date>-m3a-deferred.md`
- Modify: `README.md`, `Makefile:59-61`

- [ ] **Step 0: The ruling log — do this first, because its source is
  deleted.** Every milestone in this project has one
  (`2026-10-30-m2e-rulings.md` is the most recent model; follow its shape).
  Write it from `.superpowers/sdd/2026-11-03-m3a-strategy-backtester/progress.md`,
  which is **git-ignored and will not survive this branch** — it is the only
  record of why this code departs from its own plan, and once it is gone the
  departures look like mistakes to the next reader.

  **That ledger carries two ruling series. Keep them apart.**
  - **M3a's design rulings are the low-numbered series** — decisions about this
    milestone's code — and they are the ruling log's content. **Do not trust a
    range quoted in this plan; the ledger kept growing after it was written.**
    Enumerate them from the ledger itself and say in your report how many you
    found. Expect roughly twenty.
    **Several are not headings and appear only in prose, so `grep RULING` finds
    well under half of them** — at the last count it found twelve of twenty.
    Read the whole file. Two are also *corrections* to earlier rulings rather
    than new ones (one ruling's figures were retracted and replaced on
    different grounds); fold each correction into the ruling it corrects rather
    than listing it twice, and say what was wrong, because the retraction is
    the useful part.
  - **Rulings 22 and 23 are cross-milestone *process* rulings** (a mutation is
    exclusive over the whole working tree; a sabotage is restored by inverting
    the edit, never by reverting the file). They govern how this skill is run,
    not what PaperBull does. Mention them only if the log has a process
    section; do not renumber them into M3a's series.

  Three carry past this milestone and must be unmistakable in the log, because
  each one changes a figure someone will read:
  - **Ruling 14 (R1):** a rebalance does not resize a position it re-selects.
    This **understates turnover and therefore cost drag** for every rebalance
    strategy, and §5.4 names both among the deciding metrics — so the error
    flatters exactly the entrants it applies to. Nothing in M3a exercises it
    (the benchmark is buy-and-hold; the momentum replicas are M3c).
    **M3c must settle it with a measurement before any momentum replica
    ships.** Task 6's `_refuse_reweight` makes the reversal loud rather than
    silent.
  - **Ruling 13 + 15:** the benchmark is scored from its own series through
    `score_curve`, not from a simulated portfolio — because `select` returning
    `[]` makes `run_backtest` report CAGR 0, correct for a portfolio that never
    traded and useless as a benchmark column.
  - **Ruling 9:** `Strategy.select` is `async` where §5.7 writes a plain `def`.
    A future reader with the spec in hand will think this is drift. It is not;
    the sync signature is unimplementable.

- [ ] **Step 1: README.** A "Research and backtesting (M3a)" section: the
  package layout, the `Decimal`/`float` boundary and *why* it exists, and the
  point-in-time guarantee. **Check the surrounding sections while you are
  there** — M2e found the Nifty-benchmark paragraph stale on all three of its
  claims, including an ordering rationale that had inverted.
- [ ] **Step 2: The deferred note**, with these already known:
  - **The backfill prerequisite.** Every figure this milestone can produce
    comes from fixtures; a real backtest needs `make backfill` over years, and
    `_ingest` covers candles only — not `market_series`.
  - Whatever Task 1 found about `vectorbt`'s transitive pins.
  - §10's unresolved M3 verification: whether Upstox exposes fundamentals at
    all. Not an M3a dependency; `quality50` (§5.7) is the first entrant that
    needs it.
  - **The benchmark's scoring path is owned by M3c, and M3c must not reinvent
    it.** `entrants/nifty50_bh.py` produces only the `Strategy`; the
    series→curve→`score_curve` adapter lives in Task 7's tests, which is the
    correct shape for M3a (this plan's own self-review states M3a's deliverable
    is "a backtest figure obtainable from a test") and because only the Arena
    runner knows the window length `index_series`'s `lookback` needs. But that
    leaves **the adapter unowned while the scorer is shared**, and Rulings 13
    and 15 exist precisely to stop the benchmark being computed differently
    from the entrants. Record the exact recipe so M3c follows it rather than
    guessing: build `[(point.trade_date, point.value) for point in series]`
    from `PointInTimeData.index_series(nifty50_bh.SERIES_KEY, lookback)` —
    `point.value`, **not** `point.open`, and chronological as `index_series`
    already returns it — and hand that to `research.backtest.score_curve`. Name
    `tests/research/test_nifty50_bh.py::test_the_benchmark_is_scored_from_its_series_not_the_simulated_portfolio`
    as the worked example. A benchmark column built from the wrong field or the
    wrong order would still look plausible, which is what makes this worth
    writing down rather than trusting.
- [ ] **Step 3: The full gate**, run as individual legs — **never `make check`
  or `make e2e`, both of which depend on `up` and would start the owner's live
  containers.** `cd backend && uv run ruff check . && uv run ruff format --check . && uv run mypy --strict src && uv run pytest`; `make api-types-check`; `make frontend-check`; `cd frontend && npx playwright test`. (All four legs are safe: `coverage-domain`, `api-types-check` and `frontend-check` declare no dependency on `up`, and the Playwright command run directly is isolated on ports 8001/5174 against `paperbull_e2e` and Redis db 2/3. It is only the `check` and `e2e` *targets* that pull in `up`.)

- [ ] **Step 3a: Add `research` to the coverage gate — Ruling 2, and it is
  mandatory, not optional.** `Makefile:59-61` currently reads:

  ```make
  coverage-domain:
  	cd backend && uv run pytest --cov=paperbull.market_data --cov=paperbull.trading \
  	  --cov-report=term-missing --cov-fail-under=90
  ```

  Add `--cov=paperbull.research`. A new domain package that the domain
  coverage gate does not measure is not gated at all, and `research` is where
  §5.4's deciding metric is computed.

  **Then make the gate bind per package — Ruling 16.** Measured on the clean
  tree at the end of Task 6:

  | package | statements | missed | coverage |
  |---|---|---|---|
  | `trading` | 1859 | 34 | 98.17 % |
  | `market_data` | 3106 | 235 | 92.43 % |
  | `research` | 455 | 6 | **98.68 %** |
  | combined TOTAL | 5420 | 275 | 95 % |

  **Every package clears 90 comfortably, so nothing is wrong today — and the
  gate still needs changing, for a reason the numbers above make concrete
  rather than hypothetical.** `--cov-fail-under=90` is one figure over the
  *union*. The combined total fails only when missed statements exceed 542
  (10 % of 5420); 275 are missed now, leaving **267 statements of headroom**.
  `research` has 455 statements. So `research` could regress from 98.68 % to
  **40 %** — losing 267 more statements — and `coverage-domain` would still
  report a passing 90 %.

  A small package simply cannot move a combined figure enough to trip it. That
  is not a flaw in the threshold's value; it is what a union measures. So
  assert a floor **per package**: `coverage report --fail-under=90
  --include=...` reads the `.coverage` data file the pytest run has already
  written, making this three report assertions over **one** test run — no extra
  wall-clock, and `coverage`'s own feature rather than anything hand-rolled.
  Shape it to read like the rest of this Makefile; keep the combined figure too
  if useful, but the per-package assertions are the gate.

  Hold `research` to the same **90** as its neighbours. It is at 98.68 %, so
  this costs nothing now and catches the regression that a union cannot see.
  **Lowering the floor for the new package is refused in advance** — a gate
  that relaxes to admit each new package measures nothing.

  **A correction, because an earlier version of this step is in the git
  history and was wrong.** It carried a table showing `research` at **86.13 %**
  and argued the gate would go green over a package below the floor. That
  measurement was real but taken on an **incomplete tree**: `backtest.py` was
  fully written while its Task 6 fix-round tests did not yet exist. The
  delivered code is at 98.68 %, and `research/backtest.py` specifically at
  **99 %** with four statements missed. I also guessed from that stale run that
  the equity-curve and `_statistics` paths were unexercised and might indicate
  a missing integration test; that was wrong too — every test runs a full
  backtest, so those paths cannot be uncovered. **Do not go looking for that
  gap.** The lesson is the one this plan keeps relearning: measure the tree you
  are about to gate, not one you measured earlier.
- [ ] **Step 4: Commit.**

---

## Self-review against the spec

- **§5.7's Strategy interface** → Task 4, transcribed verbatim.
- **§5.7's "survivorship-free universe"** → Task 2, with the bias made
  structurally impossible.
- **§5.7's "adjusted prices"** → Task 3, reusing M2e's `apply_price_factors`.
- **§5.7's "same cost/slippage model"** → Task 5, importing the engine's own
  `charge_breakdown`.
- **§5.4's named backtester and metric set** → Tasks 1 and 6; `vectorbt`
  pinned, all eight metrics including `cost_drag`.
- **§5.7's benchmark entrant** → Task 7.
- **Deliberately out of scope**, each owned by a later plan: the mood score and
  its percentiles (M3b, blocked on series history); the four replica entrants
  and the champion rule (M3c); recommendation generation, the immutable
  recommendation record and the Recommendations page (M3d); triple-barrier
  labels and the ML models (M4, §5.1).
- **Not deferred but worth stating:** M3a produces no API surface and no
  screen. Its deliverable is a backtest figure obtainable from a test, which is
  what makes it a foundation rather than a feature.
