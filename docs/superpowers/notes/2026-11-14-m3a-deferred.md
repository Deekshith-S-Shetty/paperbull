# M3a deferred items

M3a built the research foundations of §5's Strategy Arena: the `Decimal`/`float`
boundary (`research/numeric.py`), the survivorship-free universe
(`universe.py`), the lookahead-safe point-in-time accessor (`pit.py`), §5.7's
`Strategy` contract (`strategy.py`), the cost model that reuses the live
engine's own charges (`costs.py`), the costed backtester (`backtest.py`) and
§5.7's `nifty50_bh` benchmark entrant (`entrants/nifty50_bh.py`).

Carried forward from this branch's live ledger
(`.superpowers/sdd/2026-11-03-m3a-strategy-backtester/progress.md`, git-ignored
and deleted with the worktree) and **re-verified against the code at this
branch's HEAD** before being written here rather than copied forward blind.
Matches the shape of `2026-11-01-m2e-deferred.md`.

This file is for *unfinished* work. The decisions this milestone actually took,
and why the code departs from its own plan, are in
`docs/superpowers/notes/2026-11-14-m3a-rulings.md` — written during execution for
the same reason, and not duplicated here.

---

## The item the owner most needs to see

**Every figure M3a can produce comes from fixtures, and the data a real backtest
needs has never been ingested.** `candles_daily` held **122,552 rows spanning
2026-09-09 .. 2026-11-08 — 0.16 years**, measured at the start of this branch
(2026-11-09). That is daily-ingest growth only: **the 10-year backfill has never
been run.** M3a's fixture-only testing stance is correct *because* of that, and
it is also the ceiling on what the Arena can say: §5.4's deciding metric is a
multi-year CAGR after costs, and §5.7's champion rule compares out-of-sample
figures across entrants.

```bash
make backfill START=2016-09-16 END=2026-09-15   # resumable; ~1 request / 0.5 s
```

It is the owner's call because it depends on the `up` target and takes hours.

**And `make backfill` alone would not be enough — the benchmark column needs a
second backfill that does not exist.** `run_backfill`
(`market_data/backfill.py`) drives exactly three things: `backfill_day` per day
(the bhavcopy, into `candles_daily` plus delivery), and, with
`include_reference_data`, one `sync_instruments` and the per-year
corporate-action ranges. **It never calls `sync_market_series`.** So
`market_series` — the table holding `keys.NIFTY_50`, which is the series
`nifty50_bh` is scored from (Rulings 13/15/20) — has **no backfill path at all**
and only accumulates one row per evening from Beat's 19:00 job.

What a fix needs, and what it does not:

- `sync_market_series(session, deps, day)` already takes a `day`, and
  `index_close_url(day)` (`market_data/nse/urls.py:40`) is already per-day, so
  **the job itself is loopable** — what is missing is a driver, not a new
  ingest.
- The open question is whether NSE still serves that index-close file for old
  dates, and how far back. That is an empirical check against the archive, in
  the same family as §10's other implementation-time verifications, and it has
  not been made.
- Until it is, the benchmark column can only span as many trading days as
  `market_series` happens to hold, **and so can M3b's Market Mood Score**, which
  is blocked on the same series history.

---

## M3c's obligations, inherited from M3a's rulings

These are not suggestions. Each one is a figure a user will see, and M3a shipped
with a known, documented position on it.

### 1. Settle R1 with a measurement before any momentum replica ships

**R1 — "a rebalance does not resize a position it re-selects" — understates
turnover and therefore cost drag for every rebalance strategy**, and §5.4 names
both among the deciding metrics, so the error **flatters exactly the entrants it
applies to**. Nothing in M3a exercises it (the benchmark is buy-and-hold; the
replicas are M3c), which is why it stands for now.

M3c is where it first matters and the first place a real entrant exists to
measure both ways against. Two of §5.7's own v1 entrants **cannot run at all**
until it is reversed — `clenow_momentum` (ATR risk parity) and `mom_regime`
(`nifty200_mom30` "scaled to cash in Risk-off mood") both recompute a weight per
rebalance for names they keep holding — and they will fail **loudly**, in
`_refuse_reweight`, rather than reporting a plausible CAGR for a strategy nobody
wrote. Reversing it brings **lot accounting** back with it (see `_Position`).
Full reasoning in the rulings note.

### 2. Do not reinvent the benchmark's scoring adapter — and do not guess its recipe

`entrants/nifty50_bh.py` produces only the `Strategy`. The
series→curve→`score_curve` adapter lives in Task 7's tests, which is the right
shape for M3a (its deliverable is a backtest figure obtainable from a test) and
because **only the Arena runner knows the window length `index_series`'s
`lookback` needs** — the one parameter that cannot be inferred without a
consumer.

That leaves the adapter unowned while the scorer is shared, and Rulings 13 and
15 exist precisely to stop the benchmark being computed differently from the
entrants. **An adapter that picked the wrong field or the wrong order would
still produce a benchmark column that looks entirely plausible**, which is why
the recipe is written down rather than trusted:

```python
series = await data.index_series(nifty50_bh.SERIES_KEY, lookback)
curve = [(point.trade_date, point.value) for point in series]
result = score_curve(curve)          # research.backtest.score_curve
```

- **`point.value`, not `point.open`.** `SeriesPoint`
  (`market_data/series/repository.py:15`) carries `value: Decimal` plus
  `open`/`high`/`low` as `Decimal | None` — so the wrong field is not merely a
  different number, it can be `None` for some or all points, and a curve mixing
  the two would be wrong where it was populated and broken where it was not.
- **Chronological, exactly as `index_series` already returns it** — do not
  re-sort, and do not reverse.
- `score_curve` raises below two points: one value spans no return period.
- Six of the nine `BacktestResult` fields come back **structurally zero**
  (`trades`, `cost_drag`, `turnover`, `hit_rate`, `avg_win`, `avg_loss`) because
  an index reference executes no trades. Those are correct readings, not
  placeholders, and must not be rendered as "not computed".

The worked example is
`tests/research/test_nifty50_bh.py::test_the_benchmark_is_scored_from_its_series_not_the_simulated_portfolio`,
and the same recipe is documented on `SERIES_KEY` itself. A reviewer confirmed
the two match byte-for-byte in sequence, so there is no drift to inherit — but
there is also nothing stopping a third copy from being written, which is what
this item exists to prevent.

**Do not score the benchmark with `run_backtest`.** It reports
`cagr_after_costs=0.0, trades=0` for `nifty50_bh` — correct for a book that
never traded, useless as a benchmark column.

### 3. `BacktestResult` does not map 1:1 onto §7's `strategy_backtests`

Whoever writes the persistence layer (M3c or M3d) must not assume it does. The
divergence is in both directions:

| | §5.4's prose (what `BacktestResult` has) | §7's `strategy_backtests` table |
|---|---|---|
| in both | cagr, max drawdown, sharpe, turnover, cost drag, trades | same |
| only §5.4 | `hit_rate`, `avg_win`, `avg_loss` | — |
| only §7 | — | `recovery_days`, `volatility`, `calendar_returns (jsonb)`, `equity_curve_ref` |

The plan took §5.4's list. `run_simulation` (not `run_backtest`) is the entry
point that returns the equity curve and fill list the `jsonb` and
`equity_curve_ref` columns need. `avg_win`/`avg_loss` are **return fractions,
not rupees** (Ruling 3) — persisting them into a money column would be wrong in
units, not merely in type.

---

## §10's implementation-time verification for M3, still unresolved

§10 lists, for M3: *"Upstox fundamentals API coverage and fields; NSE index
methodology documents for replicated strategies; FII/DII and PCR history
depth."* **None of the three was needed by M3a and none was done.**

- **Fundamentals.** §4 of the spec's data table claims the Analytics Token
  "covers quotes, historical candles, WebSocket, fundamentals"; nothing in this
  codebase has ever called a fundamentals endpoint, and §7's
  `fundamentals_snapshots` table does not exist. The first entrant that needs it
  is **`quality50`** (§5.7: "ROE, debt/equity, EPS growth variability; top 50;
  semi-annual, uses lagged fundamentals, see §5.2 caveat"). If Upstox does not
  expose them, that entrant cannot ship as specified, and §5.2's
  point-in-time/lag caveat means a late start also costs history that cannot be
  reconstructed (§10's "Later" row lists point-in-time fundamentals explicitly).
- **NSE index methodology documents** are what the five fixed-count replicas are
  replicas *of*. R1 above is exactly the kind of question they would settle.
- **FII/DII and PCR history depth** belongs to M3b's mood score, and sits beside
  the `market_series` backfill gap above — the same table, the same absent
  driver.

---

## The dependency surface `vectorbt` brings, and the owner's choice about it

§5.4 names `vectorbt` by name, so this is recorded rather than acted on.

- **`vectorbt==1.2.0` is pinned and nothing moved to accommodate it.** Verified
  from `uv.lock`: numpy stayed at **2.5.3** and pandas at **3.0.6** (no `+`/`-`
  lines for either), because `vectorbt` requires `numpy>=2.4.6` and
  `pandas>=3.0.3,<4.0`, already satisfied by what `yfinance` was pulling.
- **`numba==0.68.1` caps `numpy<2.6`, and numpy is at 2.5.3 — one minor version
  of headroom.** Nothing is broken; a future numpy bump is where this surfaces.
- **There is no leaner install available.** `vectorbt`'s own `requires-dist`
  makes `scipy`, `matplotlib`, `plotly`, `scikit-learn`, `ipywidgets`,
  `nbformat`, `anywidget`, `dill`, `tqdm`, `dateparser`, `imageio` and
  `schedule` **unconditional** — none gated behind an extra — so ~50 packages of
  notebook/plotting/ML stack are now in a server-side dependency set. That is a
  real image-size and attack-surface question, not a style one.
- **The options, for the owner:** accept it; slim it in a Docker multi-stage
  build (the research path is only reached by the worker and tests, never by the
  API's request path); or reconsider the library against §5.4, which names it.
- `vectorbt` ships no `py.typed`, so `pyproject.toml` carries an
  `ignore_missing_imports` override for it, matching the existing `pandas` block.
  The library is reached only through the `.vbt` pandas accessor and three
  return-series methods, all of which already arrive as `Any`.

---

## `tests/` is never type-checked, so every static tripwire in a test file is unwired

`backend-check` runs a bare `uv run mypy`, and `pyproject.toml`'s
`packages = ["paperbull"]` resolves that to `src/paperbull` only. **There is no
CI workflow at all** (no `.github/`), so the only `mypy` that ever runs is the
one a developer runs locally, over `src` alone.

This matters to M3a specifically because two of its guarantees are static:

- `tests/research/test_strategy.py:167`'s `_typed_as_strategy: Strategy =
  _ConformingStrategy()` is a deliberate tripwire for `Strategy` drift, and its
  own docstring is careful to say it fires "for the next person who runs `mypy
  --strict` over this package's tests" — which no gate does. A reviewer
  confirmed the tripwire genuinely trips (by temporarily changing the committed
  `Protocol`'s `as_of: date` to `as_of: int`), so it works; it is simply not
  wired to anything.
- The pattern that *is* enforced is the one `market_data/live/replay.py`
  established and `entrants/nifty50_bh.py` follows: put the conformance
  assertion **in `src`**. `NIFTY50_BH: Strategy = Nifty50BuyAndHold()` is
  checked by the existing gate on every run.

Pre-existing, not introduced here — `tests/market_data/test_replay_source.py`
carries the identical caveat for an earlier milestone's tripwire, including the
measurement that proved it (a deliberate type error injected into that file; the
gate reported no issues). The fix is a one-line decision rather than a design
question: either add `tests` to mypy's checked paths (and absorb whatever that
turns up across every package at once), or add a second, separately-scoped mypy
invocation to `backend-check`. Neither belongs in a docs task.

---

## Test-fixture duplication in `tests/research/`

`make_instrument`, `make_candle` and `make_series_point` are hand-rolled in
**four** modules inside `tests/research/` alone (`test_pit.py`,
`test_backtest.py`, `test_universe.py`, `test_nifty50_bh.py`), and five more
hand-rolled `make_instrument` variants exist elsewhere in the suite
(`tests/market_data/`, `tests/api/`, `tests/trading/`). They differ in
signature and in which columns they populate, which is how a fixture that
accidentally cannot discriminate gets written — shape 4 in the rulings note's
mutation catalogue, which M3a hit once (a "future listing" row dated December
against a November `today`).

The owner's standing preference is a maintained library over hand-rolled code,
in test infrastructure as much as shipped code, so the two shapes worth
considering are a SQLAlchemy-aware factory library (`polyfactory` has first-class
SQLAlchemy support and is typed) or, failing that, one shared `conftest.py`
factory fixture per package. **Deliberately not done in M3a**: it touches test
modules in three other packages, and a mass fixture rewrite inside a milestone
whose own tests are the deliverable is the wrong moment for it.

---

## Not deferred, but worth stating

- **M3a produces no API surface and no screen.** Its deliverable is a backtest
  figure obtainable from a test, which is what makes it a foundation rather than
  a feature. There is nothing for a user to look at yet, and that is the plan
  working, not a gap.
- **Deliberately out of scope, each owned by a later plan:** the Market Mood
  Score and its percentiles (**M3b**, blocked on the `market_series` history
  above); the four remaining replica entrants and §5.7's champion rule
  (**M3c**); recommendation generation, the immutable recommendation record and
  the Recommendations page (**M3d**); triple-barrier labels and the ML models
  (**M4**, §5.1).
- **Six statements in `research` are uncovered and are staying that way**, each a
  defensive early return on a state the engine cannot currently reach. They are
  named line-by-line in the rulings note, under the coverage gate.
- **`nifty50_bh`'s `horizon` and `rebalance` are both unobservable** for this
  entrant — no value of either changes an order, a fill or a metric, because
  `select` returns `[]`. Both modules state that as judgement rather than
  asserting a derivation. A future entrant must not read those two fields as
  precedent for anything.
- **`from_float` has no production call site** and must not acquire one for
  symmetry. Nothing downstream of `vectorbt` becomes money again; if a later
  task wants it to produce a rupee amount that gets persisted, that is the
  signal the boundary has been broken.
