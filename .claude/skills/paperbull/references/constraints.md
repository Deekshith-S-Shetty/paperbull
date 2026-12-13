# Constraints: the rules that bite

Two kinds. **Environment constraints** protect the owner's running system and are the only mistakes here with consequences outside the repo. **Spec constraints** are binding requirements from `docs/superpowers/specs/2026-09-14-paperbull-design.md`, several of which have already been violated once and caught in review.

---

## Environment: the owner's dev stack is live and in use

- **Never run `make check` or `make e2e`.** Both depend on the `up` target, which starts the owner's containers. This is the single most important line on this page.
- **Reading and writing the `paperbull` database is allowed** (owner's ruling, 2026-11-28; it replaces an earlier read-only rule). Connect with `PGPASSWORD=paperbull psql -h localhost -U paperbull -d paperbull`, or through the app's own session. **Ask first** before anything irreversible: `DROP`, `TRUNCATE`, a bulk `DELETE`, or a schema migration (`alembic upgrade`/`downgrade`). A write that a re-run can repeat or undo, such as an idempotent insert, an upsert or an import, needs no confirmation.
- **Never** flush or write to Redis logical database **0** or **1**.
- **Never** touch ports **8000** (API) or **5173** (web).
- **Never** run `make backfill`. It depends on `up`, runs for hours, and is the owner's call.
- **Testcontainers are safe** and are how the test suite runs. Playwright run directly is isolated on ports 8001/5174 against `paperbull_e2e` and Redis db 2/3 — isolated from the owner's stack, **not** from itself: `paperbull_e2e` persists between runs, so a spec that writes rows must delete them. M2e's corporate-actions spec once left a `Bonus 1:1` on RELIANCE per run; at 23 rows the adjusted volume overflowed the chart and four specs failed (fixed 2026-12-09, fix wave W-R7).
- **Never send a large literal list or an unbounded join against `candles_daily` to `paperbull`.** `candles_daily` is a TimescaleDB hypertable. On 2026-12-05, a 918-pair `(instrument_id, trade_date) IN (...)` list sent to it inside a read-only dry run got the Postgres backend OOM-killed (the container is capped at 1.92 GiB); it restarted in 0.24 s with no data lost only because the transaction was `READ ONLY`. **Batch by primary key, or bound by date range and instrument, and try a query on a small slice first.** A session calendar or a factor table should be loaded once with a `GROUP BY`, never probed with one query per date.
- **Never print a container's environment or a `Settings()` object.** A review step once printed the worker's live environment, including the Upstox access token, into its own tool output (2026-12-05/06) — not written to any committed file, but visible outside version control, and the token needed rotating. Check one flag by name (`get_settings().successions_live`, for example) if you must verify it is set; never dump the whole object or `env`/`printenv` the container.
- **The root `.env` file backs `Settings()`, and the test suite must never inherit it.** `config.py` points `env_file` at the repo-root `.env`, and pydantic-settings falls through to a `.env` value whenever the OS environment does not override it — including after `monkeypatch.delenv(...)`, which clears only the OS variable. Since 2026-12-08 06:53 IST that file sets `PAPERBULL_SUCCESSIONS_LIVE=true` and `PAPERBULL_EXTENDED_ACTIONS_LIVE=true` for the live worker. **The rule, enforced since `6d35358`:** `tests/conftest.py` pins both variables to `false` in the OS environment for the whole session (an environment variable beats the env file), so a plain `cd backend && uv run pytest` sees the class defaults; a test that needs a switch on passes `Settings(successions_live=True)` itself, monkeypatching the `get_settings` the code under test calls; a test of a *default* builds `Settings(_env_file=None)`. Add any new live switch to `_PINNED_OFF` in `conftest.py`. Do **not** edit the root `.env` to make a run pass: it backs the live worker and beat containers.

### The gate, as individual legs that are safe to run

```bash
cd backend && uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run pytest
make coverage-domain          # per-package floors, not one floor over their union
make api-types-check          # no dependency on `up`
make frontend-check           # no dependency on `up`
cd frontend && npx playwright test   # isolated on 8001/5174
```

`coverage-domain` asserts a floor of 90 **per package** (`market_data`, `trading`, `research`), deliberately not one figure over their union — a union cannot express "every package carries its weight", and its failure mode is silence rather than a red build. **Do not lower a floor to accommodate new code.**

### External services

- **Do not trigger rate limiting.** Upstox and NSE are both live third parties. `make backfill` paces at roughly one request per half-second; match it, and never add concurrency to an ingest path.
- A probe of a public NSE archive file is normal operation — the project already fetches those nightly. A handful of requests to answer a question is proportionate; a sweep is not.

---

## Spec constraints

### Money

- **Money and quantities are `Decimal` with explicit `ROUND_HALF_UP`, never `float`.** Python's default is `ROUND_HALF_EVEN`; a backtester that disagreed with the engine on a tie would produce figures that cannot be compared with the live record, which §5.4 makes the primary deciding metric.
- **No money arithmetic that is stored or sent may be computed in TypeScript.**
- **Cash is derived by summing `cash_ledger`, never stored.**
- **`research/numeric.py` is the only `Decimal`↔`float` boundary.** `vectorbt` computes in `float64`; performance *statistics* are ratios, not money, and `float` is correct for them. Nothing downstream of `vectorbt` may become a stored money figure. A second conversion site is a defect.

### Verified column scales — check, do not recall

| column | type |
|---|---|
| `candles_daily` open/high/low/close/prev_close | `NUMERIC(14,4)` |
| `candles_daily.turnover` | `NUMERIC(20,2)` |
| `holdings.qty` | `NUMERIC(18,8)` |
| `holdings.avg_cost` | `NUMERIC(14,4)` |
| `cash_ledger.amount` | `NUMERIC(18,2)` |
| `corporate_actions.price_factor` | `NUMERIC(20,10)` |

**`candles_daily` OHLC is `(14,4)`, not `(18,4)`.** That single error survived four layers of review on M3a: a plan asserted it, a review "corrected" a docstring inside the false premise, and a test then pinned it with a value the column cannot store. Read the migration.

### Corporate actions

**`price_factor` is the reciprocal** of §3.4's ratio: `qty ÷ factor`, `avg_cost × factor`. `Bonus 1:1` → `0.5` **doubles** a position; `Bonus 2:1` → `1/3` **triples**; a ₹10→₹2 split → `0.2` ×5. Reading §3.4's wording literally against the stored column **inverts every field**. `trading/corporate_actions.py`'s module docstring explains this at length — read it before touching prices.

**Two instants on an ex-date, and they answer different questions** (M3e Task 12):

| instant | dates | used by |
|---|---|---|
| midnight IST (`_ex_date_boundary`) | *fills*: who was entitled, i.e. what was held at the ex-date | the latecomer fence, and the applier's window (`_since_the_ex_date`) |
| 09:15 IST open (`_ex_date_open`, from `REGULAR_OPEN`) | *orders*: whose limit price was chosen against the old quote | `_cancellation_fence = min(claim, open)` |

A late split or bonus scales only `qty − net fills since midnight`, and refuses (` refused=N`) a shape the fills cannot take apart. **A test of the on-time path must run before 09:15 on the ex-date.** `test_ledger.NOW` is 09:30 IST, after the open: a claim made then is a same-day *late* claim, and it spares an order placed at 09:30. Use `_BEFORE_OPEN` in `test_corporate_actions.py`.

### ISIN successions

**An `instrument_id` is a listing, not a company.** NSE moves a listing to a new ISIN — a face-value split, a fund-house transfer, a consolidation — about five times a month, and `instruments` is keyed by ISIN. Before this rule was enforced in code, a held or backtested position that crossed such a switch froze at its pre-switch close forever: measured on real data, the plan's pre-flight put it at **58.6–75.3 % of an M3c entrant's final equity** at raw last closes, and **18.42 %** of `nifty200_mom30`'s at the backtest's own adjusted mark. **Always follow `instrument_successions` before treating two different ids as two different companies**, and never read or write it directly outside `market_data` — go through its service functions (`successor_of`, `chain_members`, `active_successions`, `successions_into`, `succession_out_of`, `last_session`), the same one-way edge §2.2 draws around every other table. A succession is accepted **by rule** (same issuer, adjacent trading sessions, the same 9-character ISIN prefix) **or by a reviewed file**, never by a price move alone — a crash, a demerger and a split all look alike at the price.

### Trading

- **An index is not tradeable.** **Five guard sites** enforce it, each with a test: `trading/validation.py`, `trading/fills.py`, `trading/watchlist.py`, `market_data/instruments/service.py`, `research/backtest.py`. A strategy may *read* an index series; it may never emit a `TargetPosition` or an order for one. (`research/universe.py` also excludes indices, but it is a **filter** — it drops rows nobody asked for — rather than a guard refusing an index a caller named. Keep that distinction; a sixth "guard" was proposed once on the strength of it and correctly rejected.)
- **Lock order is globally portfolio → holding → order**, in every writer. Any path locking more than one takes the `Portfolio` lock first. **This is a project-established convention, not a spec line** — the spec asks only for "row locks on the holding" (§2) and `SELECT … FOR UPDATE` on the holding (§4.3). The global ordering was established in M2b to avoid a deadlock between `place_order` (portfolio-then-order) and the trigger path (which would otherwise lock holding-then-portfolio); see `docs/superpowers/plans/2026-10-07-m2b-fills-and-triggers.md`. Do not go looking for it in the spec.
- Research code is **read-only** against engine tables: no row written, no lock taken.
- **A delayed or synthetic price must never be presented as live.**
- **§4.3's triggers fire on different clocks**, and this has caused two defects:

  | trigger | condition |
  |---|---|
  | Stop-loss | LTP ≤ stop; **if the session opens below the stop, at the open** |
  | Target | LTP ≥ target; if the session opens above it, at the open |
  | **Exit date** | **15:20 IST on the last trading day ≤ exit date** |

  So a stop or target can fire at the **open** while an exit date fires near the **close**. Treating the three as interchangeable has been wrong twice.

### Platform

- **The clock is §2.4's injected `Clock`, never the wall clock.** Trading-day boundaries are judged in **IST**, and every crontab is written in IST.
- **The Upstox broker token lives only in server environment variables** — never sent to the browser, never logged, never in an exception message.
- **A socket receives only its own user's events.**

### Testing

- **Every correctness test runs on deterministic fixtures, never on whatever is in the database.** This is right independently of how much data exists. Since the ten-year backfill (2026-11-25), real data is deep enough to *measure* with, but **a figure from live data is never a test's evidence**. Report it as a measurement, with its query and date.

### Module-level heavy imports (M3e)

**`research/backtest.py` does `import vectorbt` unconditionally at module
scope, and the dev-stack's API and worker containers do not have
`vectorbt` installed.** Importing *anything* from `research.backtest`, or
from any module that imports it even transitively, crashes that process on
load. M3e hit this directly: every `recommendations/arena/{live,champions,
backtests,launch,runner,registry}` module and `research/champion.py` reach
`research.backtest` within a hop or two, and the worker crashed on startup
once a Beat task was registered that imported one of them at module scope
(the 2026-12-10–12 incident, fixed `c0b40a0`).

**The rule going forward:** before adding a module-level import to anything
`api/` or `worker/` loads at process startup (not inside a request handler
or a job body), check whether it reaches `research.backtest` —
`grep -rn "^import\|^from" <module>` and follow the chain. If it does and
the new code needs to run in a `vectorbt`-free process, either defer the
import inside the function/job body (cheap, but defers the crash to first
use, not startup), or factor the needed computation into a module that
never imports `vectorbt`:
- `research/numeric.py` holds `TRADING_DAYS_PER_YEAR` and the only
  `Decimal`↔`float` boundary, `vectorbt`-free by construction.
- `research/curve_stats.py` holds a hand-rolled, `vectorbt`-free
  `cagr`/`max_drawdown`/`sharpe`/`recovery_days`/`calendar_returns`, proved
  equivalent to `backtest.py`'s `vectorbt`-backed `score_curve` by a
  dedicated cross-implementation test — this is the pattern to follow, not
  "trust the duplicate formula."
- `recommendations/arena/live_data.py` (pure DB queries) and `live_stats.py`
  (the vectorbt-free scorer) are the worked example of splitting a module
  that used to need `vectorbt` into one that doesn't.

A test proving a process starts without `vectorbt` (`test_the_worker_and_beat_start_without_vectorbt`,
`test_the_arena_api_starts_without_vectorbt`) blocks `vectorbt` via
`sys.modules['vectorbt'] = None` in a fresh interpreter, then imports the
real entry point. Write one for any new module-level entry point into a
process this constraint applies to; a sabotage that adds a `vectorbt`-tainted
import back at module scope must fail it.

### Frontend sabotage must run in a scratch copy, never `frontend/` itself (M3e)

**`frontend/` is the cwd of the owner's live Vite dev server (port 5173,
HMR-watched).** A sabotage mutation applied directly to a file under
`frontend/` — even one restored within seconds — pushes a transient HMR
update (or, for a compile-breaking mutation, an error overlay) to that
live process. This happened once (M3e Task 9's own sabotage round, and the
review's two re-runs), caught only because someone happened to check
`ps`/`lsof` while preparing a later round, not by any automated guard.

**The rule:** `rsync` `frontend/` to a scratch directory (excluding
`node_modules`/`dist`/`test-results`/`playwright-report`), symlink
`node_modules` back rather than copying it, confirm the copy runs
correctly before mutating anything, then sabotage, verify, and restore (or
just delete the scratch copy) — never edit a file inside the real
`frontend/` tree and restore it afterward, no matter how briefly. This
mirrors the backend's own "sabotage in a scratchpad copy" rule in
`dispatch-common.md`, which until M3e had only ever been stated for
`backend/`.

---

## Open questions the spec itself has not resolved

§10 lists implementation-time verifications. Still outstanding:

- **Upstox fundamentals API coverage and fields** — blocks `quality50` and point-in-time fundamentals.
- **NSE index methodology documents** for the replicated strategies — the turnover-ranked reconstruction in `research/index_universe.py` is a declared approximation precisely because this was never resolved.
- **FII/DII history** — measured and answered in the negative; see [phases.md](phases.md).
