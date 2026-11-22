# M3c Implementation Plan — Arena entrants and the champion rule

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build §5.7's buildable published-strategy entrants and the champion rule, so the Arena can name a winner per horizon slot from figures computed by one backtester and one cost model.

**Architecture:** Extends M3a's `paperbull.research` package. A new `index_universe.py` reconstructs index membership point-in-time from the survivorship-free Bhavcopy universe, because no index-constituent history exists anywhere (see Pre-flight 1). A new `factors.py` holds the scoring primitives the replicas share — momentum, volatility, regression slope, ATR — so four entrants cannot drift into four definitions of "6-month return". Each entrant is a `Strategy` implementation in `research/entrants/`. `champion.py` applies §5.7's selection rule to a set of `BacktestResult`s.

**Tech Stack:** Python 3.12, SQLAlchemy 2 async, `vectorbt` (already pinned), pandas/numpy, pytest + Hypothesis + testcontainers, ruff, `mypy --strict`.

**Spec:** `docs/superpowers/specs/2026-09-14-paperbull-design.md` — §5.7 (Strategy Arena, the entrant table, the champion rule), §5.4 (deciding metric), §5.2 (point-in-time features and the fundamentals caveat), §4.6 (model portfolios).

**Prior art, all merged:** M3a shipped `research/numeric.py` (the one `Decimal`↔`float` boundary), `universe.py` (`universe_at`), `pit.py` (`PointInTimeData`: `candles`, `candles_since`, `universe`, `index_series` — all `async`, all fenced at `as_of`), `strategy.py` (the `Strategy` Protocol with **`async def select`**), `costs.py` (`trade_cost`, `slipped_price`), `backtest.py` (`run_backtest`, `run_simulation`, `score_curve`, `BacktestResult`), and `entrants/nifty50_bh.py`. Its ruling log is `docs/superpowers/notes/2026-11-14-m3a-rulings.md` — **read Rulings 1, 4, 13, 14, 15 and 20 before Task 5.**

---

## Global Constraints

Copied from the spec and from constraints this project has established and measured. Every task's requirements implicitly include this section.

- **Money and quantities are `Decimal` with explicit `ROUND_HALF_UP`, never `float`.** Scales: `candles_daily` OHLC `NUMERIC(14,4)`, `turnover` `NUMERIC(20,2)`, `holdings.qty` `NUMERIC(18,8)`, `cash_ledger.amount` `NUMERIC(18,2)`.
- **`research/numeric.py` is the only `Decimal`↔`float` boundary.** Performance statistics are ratios, not money; `float` is correct for them. No task may add a second conversion site.
- **Cash is derived by summing `cash_ledger`, never stored.** A backtest writes no row and takes no lock.
- **An index is not tradeable** — five guard sites enforce it, each with a test. A Strategy may *read* an index series; it may never emit a `TargetPosition` for one.
- **Every correctness test runs on deterministic fixtures, never on live database contents.** `candles_daily` holds ~0.17 years and the historical backfill has not been run. No task may report a figure from live data as evidence of anything.
- **`Strategy.select` is `async`** (M3a Ruling 9 — §5.7 writes a plain `def`, but every `PointInTimeData` accessor is `async`, so a sync `select` cannot read its own argument).
- `max_drawdown` is a positive magnitude measured from a **running peak over the level curve**, not from the return series (M3a fixed that bug; it gated the champion rule).
- The clock is the injected one, never the wall clock; trading-day boundaries are judged in **IST**.
- The Upstox broker token lives only in server environment variables — never logged, never in an exception message.

### How to sabotage a test, and how not to (M3a Ruling 17)

Twenty-one mutations on this project have failed to fire, across **eight** catalogued shapes. Every task verifies its tests fire by breaking the code and watching them fail. Two rules about the mechanics:

1. **Restore with `cp`, never `git checkout -- <path>`.** Copy to a backup, sabotage, measure, copy back, `cmp` to confirm byte-identical. A `git checkout --` reverts the whole file to HEAD and silently destroys any uncommitted edit in flight; it destroyed real work twice on M3a.
2. **Assert the match count of your sabotage pattern before believing any result**, and confirm the module still **imports**. A pattern matching zero lines leaves the code untouched, so the suite stays green and proves nothing. A sabotage that fails to compile proves nothing either. Both happened on M3a.

Shapes worth sabotaging *for*, because each recurred after being catalogued: a fixture that makes the property vacuous (a window length that makes a factor exactly 1.0; a fixture whose OHLC are all equal); §5.6's affordability refusal masking the behaviour under test; a structural test whose matcher is narrower than the construct it polices.

### A deliberate divergence in how this plan specifies tests

Tasks 1, 2 and 8 give **complete test bodies**. Tasks 3, 4, 6 and 7 give each test's **name, the exact property it must pin, and the trap that makes it easy to get wrong** — but leave the fixture construction to the implementer, pointing at `tests/research/test_nifty50_bh.py` and Task 1's own tests as the pattern.

That is a departure from this skill's no-placeholders rule, so here is the reason rather than silence. On M3a, with a plan of comparable density, **the controller's prescribed test fixtures were wrong more often than they were useful**: a prescribed `PRICE_SCALE` mutation could not fire because both fixtures were exactly representable at the narrower scale; a prescribed fall-then-recover drawdown assertion could not discriminate the implementation it was meant to pin; a prescribed "widen to futures" sabotage had no target in real data. In each case the implementer or reviewer measured it and corrected the plan. What actually helped was the *property* and the *named trap* — "a `None` score must mean ineligible, never zero, because a zero sorts to the top of a lowest-volatility ranking".

Tasks 1, 2 and 8 keep full bodies because their fixtures are pure and hand-computable, so a wrong literal there is caught by arithmetic rather than by judgement. The four entrant tasks need database fixtures whose vacuity is only discoverable by measurement, and prescribing those blind is how a vacuous fixture gets authority it has not earned.

**Every task still requires its sabotage table and asserted match counts.** That is the mechanism that catches a weak test, and it is not negotiable in either style.

---

## Pre-flight findings that bind this plan

All measured on 2026-11-19, not inferred. Each one changes what this milestone can contain.

### 1. There is no index-constituent membership anywhere, and NSE serves only an undated snapshot

`grep` finds no table, model or module holding index membership. Four of §5.7's entrants are defined over index universes (`nifty200_mom30` → Nifty 200, `midcap150_mom50` → Midcap 150, `quality50` and `lowvol50` → Nifty 500), so without membership none of them can be expressed at all.

NSE does serve constituent lists — `nsearchives.nseindia.com/content/indices/ind_nifty200list.csv`, `ind_nifty500list.csv`, `ind_niftymidcap150list.csv` all return **HTTP 200**. The Nifty 200 file is 13,020 bytes, 201 lines (200 constituents plus header), columns `Company Name,Industry,Symbol,Series,ISIN Code` — ISIN included, which matters because this project keys on ISIN across symbol changes.

**But the URL has no date component and the file contains no date or as-of field at all** (`grep -c` for any date pattern: 0). It is a snapshot of *today's* membership.

**Using it for a historical backtest would inject survivorship bias in the flattering direction** — today's Nifty 200 members are the companies that survived and grew into it — which is the exact bias §5.7's "survivorship-free Bhavcopy universe" and M3a's `universe_at` exist to prevent. It would also be undetectable in the output: the curve would simply look better.

**Ruling: reconstruct membership point-in-time from the Bhavcopy universe, and do not ingest the snapshot as history.** §5.7 already authorises this in its own words — *"Index replicas are approximations of published methodologies (not licensed index data)"* — so a reconstruction is the faithful reading of "replica", not a shortcut around it. Task 1 builds it.

### 2. The reconstruction must rank by liquidity, not market cap, and that is a real divergence

NSE's published Nifty 200 methodology ranks by **free-float market capitalisation** with liquidity eligibility filters. Free-float market cap needs shares outstanding and a promoter-holding fraction. `candles_daily` carries `open/high/low/close/prev_close/volume/turnover/trades/delivery_qty/delivery_pct` and **no shares-outstanding or market-cap column exists anywhere** — that is fundamentals data, and whether it is even obtainable is §10's unresolved verification (see Pre-flight 4).

So the available ranking is **average daily turnover**, which `average_daily_traded(session, instrument_id, as_of, days=20)` already computes.

**This is a divergence that must be declared in the entrant's own docstring, not buried.** Turnover ranking and free-float-mcap ranking select overlapping but different sets: turnover favours high-activity names, so the reconstructed universe tilts toward stocks whose momentum is more liquid and more crowded. A momentum replica built on it is a momentum replica of *a turnover-ranked 200*, and its CAGR is not directly comparable to the published index's. §5.7 already says the actual index series "is also shown for reference when available", which is the honest place for that comparison.

### 3. `mom_regime` cannot be built in M3c — M3b is blocked

§5.7's `mom_regime` is *"`nifty200_mom30` selection, scaled to cash in Risk-off mood (§6.2)"*. §6.2's Market Mood Score is M3b, and M3b is blocked on a data gap with no engineering fix: `flow:fii_net`/`flow:dii_net` hold 0.13 years against a 3-year percentile requirement, NSE's endpoint serves one day with no history, and NSDL — the source §6.2 itself names — is an HTML scrape that carries **FPI only and no DII at all**. See `docs/superpowers/notes/2026-11-17-market-series-depth-and-pcr.md`.

**`mom_regime` is out of scope for this plan.** Do not stub a mood value to unblock it: a fabricated regime label would flow into a published CAGR.

### 4. `quality50` cannot be built in M3c — fundamentals are unverified

§5.7's `quality50` needs *"ROE, debt/equity, EPS growth variability"*. No fundamentals data exists in this codebase, and §10 lists "whether Upstox exposes fundamentals at all" as an unresolved implementation-time verification. §5.2 additionally carries a lag caveat for fundamentals that would have to be honoured point-in-time.

**Out of scope.** It is the first entrant that needs fundamentals and should be planned once that verification is made.

### 5. `dual_momentum` needs an instrument this universe may not contain

§5.7's `dual_momentum` is *"Monthly: Nifty 50 vs Midcap 150 vs liquid/gold proxy by 12-month return; hold the winner, cash if absolute momentum negative"*. Nifty 50 and Midcap 150 are available as **index series** (`index:nifty_50`, `index:nifty_midcap_150`, both in `market_series` with ten years of archive available). The **gold/liquid proxy is not identified** — it would be an ETF, and whether a tradeable gold ETF is in the Bhavcopy universe with usable history is unverified.

**Task 7 resolves this empirically before implementing**, and is explicitly allowed to conclude that `dual_momentum` ships with two legs plus cash rather than three. Do not substitute a silent proxy.

### 6. R1 must be settled before `clenow_momentum`, and settling it is a task

M3a's **Ruling 14** stands as a recorded understatement: a rebalance does not resize a position it re-selects. `_refuse_reweight` raises when a rebalance names a different weight for a held position, so the behaviour is loud rather than silent. §5.7's `clenow_momentum` requires **ATR risk-parity sizing**, which recomputes weights for names it keeps holding — so it hits `_refuse_reweight` by design.

Ruling 14's own text: *"M3c must settle it with a measurement before any momentum replica ships."* **Task 5 is that measurement**, and it comes before the entrant that needs it. R1 also **understates turnover and therefore cost drag** for every rebalance strategy, and §5.4 names both among the deciding metrics, so the error flatters exactly the entrants it applies to.

### 7. Model portfolios and the Arena leaderboard are deferred to a follow-on plan

§5.7 also requires *"Every entrant runs its own live model portfolio (₹10L) through the trading engine"* (§4.6's `PortfolioKind.MODEL` — the enum exists at `trading/enums.py:53-57`; M3c would be its first writer) and a Track-record **Arena leaderboard** with overlaid equity curves.

Those are a different subsystem: they **write through the live trading engine** and add API plus frontend surface, where everything in this plan is read-only research with no API. Splitting them keeps this plan's deliverable — a champion named from figures one backtester produced — independently testable, and keeps the first writer of `PortfolioKind.MODEL` in a plan whose reviewer is looking at engine writes and lock order rather than at factor arithmetic.

**This plan therefore delivers:** the point-in-time index universe, the shared factor primitives, `nifty200_mom30`, `midcap150_mom50`, `lowvol50`, `clenow_momentum`, `dual_momentum`, and the champion rule. **Six of §5.7's eleven entrant rows will exist after it** (`nifty50_bh` from M3a plus five here), with `quality50`, `mom_regime` and the three `ml_*` rows each blocked on a named dependency.

---

## File Structure

New files under `backend/src/paperbull/research/`:

| File | Responsibility |
|---|---|
| `index_universe.py` | Point-in-time reconstruction of an index's membership from the survivorship-free Bhavcopy universe, ranked by average daily turnover. The only place that decides "what is in the Nifty 200 on date D". |
| `factors.py` | The scoring primitives the replicas share: total return over a lookback, realised volatility, risk-adjusted momentum, annualised regression slope × R², ATR. No entrant computes these inline. |
| `champion.py` | §5.7's champion rule: default view, max-return toggle, the ≥ 1 % hysteresis, and the live-weighting switch at 12 months. |
| `entrants/momentum.py` | `nifty200_mom30` and `midcap150_mom50` — identical scoring, different universe and size, so one module rather than two near-copies. |
| `entrants/lowvol50.py` | `lowvol50`. Lowest 1-year volatility, top 50, quarterly. |
| `entrants/clenow_momentum.py` | `clenow_momentum`. Regression-slope ranking, ATR risk parity, the Nifty-50-above-200-DMA gate, weekly. |
| `entrants/dual_momentum.py` | `dual_momentum`. Monthly rotation across index series by 12-month return, with an absolute-momentum cash rule. |

Tests mirror this under `backend/tests/research/`.

Why `factors.py` rather than per-entrant helpers: four entrants need "total return over N sessions" and three need realised volatility. Four private copies is four chances for one of them to use calendar days where another uses sessions — and a momentum replica whose lookback is wrong by a week is wrong in a way that still produces a plausible CAGR.

---

## Task 1: The point-in-time index universe

**Files:**
- Create: `backend/src/paperbull/research/index_universe.py`
- Test: `backend/tests/research/test_index_universe.py`

**Interfaces:**
- Consumes: `universe_at(session, as_of) -> list[UniverseMember]` (M3a, `research/universe.py`) where `UniverseMember` is a frozen dataclass of `instrument_id`, `isin`, `symbol`, `asset_class`; `average_daily_traded(session, instrument_id, as_of, *, days=20) -> AverageDailyTraded | None` (`market_data/candles/queries.py:160`).
- Produces: `async def index_universe_at(session: AsyncSession, as_of: date, *, size: int, lookback_days: int = 20, min_sessions: int = 15) -> list[UniverseMember]` — the `size` most-traded members of the point-in-time universe on `as_of`, ranked by mean turnover over `lookback_days`, excluding any instrument with fewer than `min_sessions` candles in that window. Ordered most-traded first.

Read **Pre-flight 1 and 2** before starting. The short version: no index membership history exists, NSE serves only an undated snapshot of today, using it would inject survivorship bias in the flattering direction, and §5.7 already calls these entrants "approximations of published methodologies (not licensed index data)". This module is that approximation, and it is survivorship-free by construction because it ranks only what `universe_at` says existed on the date.

- [ ] **Step 1: Write the failing tests.**

```python
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.research.index_universe import index_universe_at


async def test_it_takes_the_most_traded_n_of_the_point_in_time_universe(
    db_session: AsyncSession,
) -> None:
    # Five instruments with distinct, deliberately non-monotonic turnover, so a
    # sabotage that sorts ascending or drops the sort entirely cannot pass.
    ids = await _seed(
        db_session,
        turnovers={"AAA": 500, "BBB": 100, "CCC": 900, "DDD": 300, "EEE": 700},
        sessions=20,
        as_of=date(2026, 3, 31),
    )
    members = await index_universe_at(db_session, date(2026, 3, 31), size=3)
    assert [m.symbol for m in members] == ["CCC", "EEE", "AAA"]
    assert all(m.instrument_id in ids.values() for m in members)


async def test_an_instrument_with_too_few_sessions_is_excluded(
    db_session: AsyncSession,
) -> None:
    # A newly listed name can post enormous turnover on its first days. Ranking
    # on a 3-session mean would hand it a top slot it has not earned, so the
    # minimum-sessions floor is what stops a listing from looking like a
    # constituent. Its turnover is the highest in the fixture on purpose.
    await _seed(
        db_session,
        turnovers={"AAA": 500, "BBB": 400, "NEW": 9999},
        sessions=20,
        as_of=date(2026, 3, 31),
        short={"NEW": 3},
    )
    members = await index_universe_at(db_session, date(2026, 3, 31), size=3)
    assert [m.symbol for m in members] == ["AAA", "BBB"]


async def test_it_never_reads_a_candle_after_as_of(db_session: AsyncSession) -> None:
    # The whole point of the module. BBB is quiet up to as_of and then posts
    # huge turnover the next day; if the window leaked forward it would outrank
    # AAA. The assertion is the ordering, not the row count, because a leak
    # that merely widened the window would keep the count right.
    await _seed(
        db_session,
        turnovers={"AAA": 500, "BBB": 100},
        sessions=20,
        as_of=date(2026, 3, 31),
        after={"BBB": 99999},
    )
    members = await index_universe_at(db_session, date(2026, 3, 31), size=2)
    assert [m.symbol for m in members] == ["AAA", "BBB"]


async def test_an_index_instrument_is_never_a_constituent(
    db_session: AsyncSession,
) -> None:
    # universe_at already excludes indices, so this is a regression guard on
    # that contract rather than a second filter here -- an index in a
    # constituent list would become a TargetPosition and break a Global
    # Constraint four guards downstream.
    await _seed(
        db_session,
        turnovers={"AAA": 500},
        sessions=20,
        as_of=date(2026, 3, 31),
        indices={"NIFTY 50": 10_000_000},
    )
    members = await index_universe_at(db_session, date(2026, 3, 31), size=5)
    assert [m.symbol for m in members] == ["AAA"]


async def test_size_larger_than_the_universe_returns_everything_available(
    db_session: AsyncSession,
) -> None:
    await _seed(db_session, turnovers={"AAA": 500, "BBB": 100}, sessions=20,
                as_of=date(2026, 3, 31))
    assert len(await index_universe_at(db_session, date(2026, 3, 31), size=200)) == 2


@pytest.mark.parametrize("size", [0, -1])
async def test_a_non_positive_size_is_refused(db_session: AsyncSession, size: int) -> None:
    with pytest.raises(ValueError, match="size"):
        await index_universe_at(db_session, date(2026, 3, 31), size=size)
```

Write `_seed` as a module-level helper in the test file. It must insert `Instrument` rows and `candles_daily` rows with the given mean turnover held constant across `sessions` trading days ending at `as_of`, honour `short` (fewer sessions for that symbol), `after` (a candle the day *after* `as_of` with that turnover), and `indices` (an `Instrument` with `asset_class` set to the index class). Follow the fixture style already in `backend/tests/research/test_universe.py` — read it first and reuse its instrument-insert helper if one exists rather than writing a second one.

- [ ] **Step 2: Run the tests and watch them fail.**

Run: `cd backend && uv run pytest tests/research/test_index_universe.py -v`
Expected: all fail at import with `ModuleNotFoundError: No module named 'paperbull.research.index_universe'`.

- [ ] **Step 3: Implement.**

```python
"""Point-in-time reconstruction of an index's membership.

**There is no index-constituent history anywhere, and NSE serves only an
undated snapshot of today's membership** (`ind_nifty200list.csv` and its
siblings: 200 rows, no date field, no dated URL). Backtesting a momentum
replica against today's membership would inject survivorship bias in the
flattering direction -- today's constituents are the companies that survived
and grew into the index -- and it would be invisible in the output, because the
curve would simply look better.

§5.7 authorises the alternative in its own words: *"Index replicas are
approximations of published methodologies (not licensed index data)."* So this
module reconstructs the universe from what `universe_at` says existed on the
date, which is survivorship-free by construction.

**The ranking is average daily turnover, and that is a declared divergence
from the published methodology.** NSE ranks the Nifty 200 by free-float market
capitalisation with liquidity filters. Free-float market cap needs shares
outstanding and a promoter-holding fraction; `candles_daily` carries neither,
and whether fundamentals are obtainable at all is §10's unresolved
verification. Turnover is what this database can measure.

The two rankings select overlapping but different sets: turnover favours
high-activity names, so a replica built on this universe is a replica of *a
turnover-ranked N*, and its CAGR is not directly comparable to the published
index's. §5.7's own provision that "the actual index series is also shown for
reference when available" is where that comparison belongs.
"""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.candles.queries import average_daily_traded
from paperbull.research.universe import UniverseMember, universe_at


@dataclass(frozen=True)
class _Ranked:
    member: UniverseMember
    turnover: Decimal


async def index_universe_at(
    session: AsyncSession,
    as_of: date,
    *,
    size: int,
    lookback_days: int = 20,
    min_sessions: int = 15,
) -> list[UniverseMember]:
    """The `size` most-traded members of the universe on `as_of`.

    Ranked by mean turnover over the `lookback_days` sessions at or before
    `as_of`, most-traded first. An instrument with fewer than `min_sessions`
    candles in that window is excluded: a newly listed name can post enormous
    turnover on its first days, and ranking it on a three-session mean would
    hand it a constituent slot it has not earned.

    Returns fewer than `size` entries when the universe is smaller, or when
    the session floor excludes enough names. That is not an error -- a
    backtest's early dates legitimately have a thinner universe.
    """
    if size <= 0:
        raise ValueError(f"index_universe_at needs a positive size, got {size}")
    ranked: list[_Ranked] = []
    for member in await universe_at(session, as_of):
        traded = await average_daily_traded(
            session, member.instrument_id, as_of, days=lookback_days
        )
        if traded is None or traded.days < min_sessions:
            continue
        ranked.append(_Ranked(member, traded.turnover))
    # Tie-break on instrument_id so the ordering is total and a fixture with
    # equal turnover does not depend on the database's row order.
    ranked.sort(key=lambda r: (-r.turnover, r.member.instrument_id))
    return [r.member for r in ranked[:size]]
```

**One thing to verify before you trust the ranking:** `average_daily_traded` returns `AverageDailyTraded(turnover: Decimal, volume: int, days: int)` (`market_data/candles/queries.py:152-157`), so `traded.turnover` is a rupee mean and `traded.days` is **how many candles were actually found**, not the requested window. The `min_sessions` floor depends on that distinction — if `days` were the request, the floor would never exclude anything.

- [ ] **Step 4: Run the tests and watch them pass.**

Run: `cd backend && uv run pytest tests/research/test_index_universe.py -v`
Expected: 6 passed.

- [ ] **Step 5: Sabotage, with asserted match counts.**

Use the `cp`-backup protocol from the Global Constraints. For each, `grep -c` the pattern first and abort if the count is not 1, then confirm the module still imports, then run `tests/research` and record which tests fail.

| Sabotage | Expected |
|---|---|
| `ranked.sort(key=lambda r: (-r.turnover, …))` → `(r.turnover, …)` | the ordering test fails |
| drop the sort line entirely | the ordering test fails |
| `traded.days < min_sessions` → `False` | the too-few-sessions test fails |
| `days=lookback_days` → `days=lookback_days + 5` | **fires only with the varying-turnover fixture below.** With turnover held constant across exactly `sessions` candles it cannot fire, because the window width is never exercised — every fixture has fewer candles than any widened window, and the one post-`as_of` candle is excluded by the `trade_date <= as_of` predicate rather than by a limit. Measured during Task 1. |
| `min_sessions: int = 15` → `12` | **fires only with the straddling fixture below.** `short={"NEW": 3}` is below 15 and below any plausible wrong value, so the floor's *existence* is witnessed while its *value* is not. |
| `ranked[:size]` → `ranked` | **only the ordering test fails, not two.** `test_size_larger_than_the_universe_returns_everything_available` uses `size=200` on a 2-member universe, so the slice is already a no-op there and the mutation is invisible to it. Measured during Task 1; this row previously predicted two failures and was wrong. |

**Two constants need fixtures that straddle them, or neither is pinned.** Both of these were discovered by measurement during Task 1, after the six tests above were green:

- **`lookback_days` must be witnessed by varying turnover over time**, not holding it constant. Give `AAA` high turnover in the last 20 sessions and low before, and `BBB` the mirror; call `index_universe_at` twice with explicit `lookback_days` and assert the ordering **flips**. That pins both that the parameter is forwarded and that the width matters — and the width decides which names are constituents, which decides every replica's holdings and therefore every CAGR this milestone publishes.
- **`min_sessions` must be witnessed by a fixture that straddles it:** one name at 14 sessions (excluded) beside one at 15 (included). A single name at 3 sessions proves the floor exists but leaves its value free to be 5 or 12.

- [ ] **Step 6: Commit.**

```bash
cd /Users/deekshithshetty/Documents/projects/paperbull
git add backend/src/paperbull/research/index_universe.py backend/tests/research/test_index_universe.py
git commit -m "feat(research): point-in-time index universe, ranked by turnover"
```

---

## Task 2: The shared factor primitives

**Files:**
- Create: `backend/src/paperbull/research/factors.py`
- Test: `backend/tests/research/test_factors.py`

**Interfaces:**
- Consumes: `Candle` (`market_data/candles/queries.py`) — carries `trade_date`, `open`, `high`, `low`, `close`; `to_float` (`research/numeric.py`).
- Produces, all pure functions over a chronological `Sequence[Candle]` (oldest first), all returning `None` when there are too few candles rather than raising:
  - `def total_return(candles: Sequence[Candle], sessions: int) -> Decimal | None`
  - `def realised_volatility(candles: Sequence[Candle], sessions: int) -> Decimal | None` — annualised standard deviation of daily log returns, 252 sessions/year
  - `def risk_adjusted_momentum(candles: Sequence[Candle]) -> Decimal | None` — §5.7's "normalised momentum score from 6 & 12-month returns ÷ volatility"
  - `def regression_slope_r2(candles: Sequence[Candle], sessions: int = 90) -> Decimal | None` — §5.7's "annualised 90-day regression slope × R²"
  - `def average_true_range(candles: Sequence[Candle], sessions: int = 20) -> Decimal | None`

**Three decisions this task must make explicitly, because every entrant inherits them:**

1. **"6-month" and "12-month" are session counts, not calendar offsets.** Use **126** and **252** sessions. A calendar offset lands on holidays and makes the lookback depend on which weekday the rebalance falls on; the project's own `TRADING_DAYS_PER_YEAR = 252` (`research/backtest.py`) already sets the convention. Say so in the docstring, because a reader comparing against a published index methodology that uses calendar months will otherwise think this is a bug.
2. **Volatility is annualised from log returns.** State the 252 factor in the docstring.
3. **`risk_adjusted_momentum` averages the two horizons before dividing.** §5.7 says "normalised momentum score from 6 & 12-month returns ÷ volatility" and does not say how the two combine. Averaging them and dividing once by the 12-month volatility is one reading; dividing each by its own volatility and then averaging is another, and they rank differently. **Pick one, implement it, and record in the docstring that the spec is ambiguous here and which reading you took** — a later task comparing against the published index will need to know.

- [ ] **Step 1: Write the failing tests.** Each uses a hand-computable fixture so the assertion is a literal, not a recomputation of the implementation.

```python
from datetime import date, timedelta
from decimal import Decimal

import pytest

from paperbull.market_data.candles.queries import Candle
from paperbull.research.factors import (
    average_true_range,
    realised_volatility,
    regression_slope_r2,
    risk_adjusted_momentum,
    total_return,
)


# `Candle` (market_data/candles/queries.py:21-28) is
# (trade_date, open, high, low, close, volume, delivery_pct) -- `volume` and
# `delivery_pct` have no defaults, so both helpers must pass them even though
# no factor in this module reads either.


def _flat(n: int, price: str = "100") -> list[Candle]:
    """`n` sessions with identical OHLC. A zero-variance series."""
    start = date(2026, 1, 1)
    p = Decimal(price)
    return [
        Candle(
            trade_date=start + timedelta(days=i),
            open=p,
            high=p,
            low=p,
            close=p,
            volume=1_000,
            delivery_pct=None,
        )
        for i in range(n)
    ]


def _ramp(n: int, first: str, step: str) -> list[Candle]:
    """`n` sessions rising by a constant `step`. OHLC are deliberately NOT all
    equal -- a fixture whose open equals its close cannot witness a function
    that reads the wrong field, which is a catalogued failure shape here."""
    start = date(2026, 1, 1)
    out = []
    for i in range(n):
        close = Decimal(first) + Decimal(step) * i
        out.append(
            Candle(
                trade_date=start + timedelta(days=i),
                open=close - Decimal("0.50"),
                high=close + Decimal("1.00"),
                low=close - Decimal("1.00"),
                close=close,
                volume=1_000,
                delivery_pct=None,
            )
        )
    return out


def test_total_return_over_the_requested_sessions() -> None:
    # 100 -> 150 over the last 10 sessions of an 11-candle series: +50%.
    candles = _ramp(11, "100", "5")
    assert total_return(candles, 10) == Decimal("0.5")


def test_total_return_uses_the_close_not_the_open() -> None:
    # _ramp's open is close - 0.50, so a function reading `open` would give a
    # different answer. This is the fixture-vacuity guard.
    candles = _ramp(11, "100", "5")
    assert total_return(candles, 10) != (
        (candles[-1].open - candles[0].open) / candles[0].open
    )


def test_total_return_is_none_when_there_are_too_few_candles() -> None:
    assert total_return(_ramp(5, "100", "5"), 10) is None


def test_realised_volatility_of_a_flat_series_is_zero() -> None:
    assert realised_volatility(_flat(30), 20) == Decimal(0)


def test_realised_volatility_is_positive_for_a_moving_series() -> None:
    vol = realised_volatility(_ramp(60, "100", "1"), 20)
    assert vol is not None and vol > Decimal(0)


def test_risk_adjusted_momentum_is_none_without_twelve_months() -> None:
    # 251 candles is one short of the 252-session horizon.
    assert risk_adjusted_momentum(_ramp(251, "100", "1")) is None


def test_risk_adjusted_momentum_is_none_for_a_zero_volatility_series() -> None:
    # A flat series has zero volatility, so the ratio is undefined. Returning
    # None rather than raising or returning infinity keeps the caller's ranking
    # code free of special cases -- see the docstring.
    assert risk_adjusted_momentum(_flat(300)) is None


def test_risk_adjusted_momentum_returns_a_positive_score_for_a_rising_series() -> None:
    # The two tests above are both negative, and an implementation returning
    # None unconditionally would satisfy both. Worse, the three entrants that
    # rank on this would then select nothing while their own tests still
    # passed, because those seed the *score*, not the candles. So this is the
    # test that makes the function exist at all.
    score = risk_adjusted_momentum(_ramp(300, "100", "1"))
    assert score is not None and score > Decimal(0)


def test_risk_adjusted_momentum_is_negative_for_a_falling_series() -> None:
    score = risk_adjusted_momentum(_ramp(300, "400", "-1"))
    assert score is not None and score < Decimal(0)


def test_risk_adjusted_momentum_penalises_volatility_at_the_same_endpoints() -> None:
    # This is the test that pins the "÷ volatility" half. Two series with the
    # SAME first and last close, one smooth and one jagged: the jagged one must
    # score lower. A sabotage that dropped the division entirely would make
    # them equal, and no assertion above would notice.
    #
    # Deliberately NOT asserting a literal score. The value depends on the
    # annualisation factor, the lookback convention and whichever reading of
    # §5.7's ambiguous combination rule this task takes -- so a literal here
    # would pin the implementation's own arithmetic rather than the property,
    # and would have to be rewritten by whoever changes the reading. The
    # ordering is the property that survives those choices.
    smooth = _ramp(300, "100", "1")
    jagged = list(smooth)
    for i in range(1, len(jagged) - 1, 2):
        c = jagged[i]
        jagged[i] = Candle(
            trade_date=c.trade_date,
            open=c.open,
            high=c.high,
            low=c.low,
            close=c.close * Decimal("0.85"),
            volume=c.volume,
            delivery_pct=c.delivery_pct,
        )
    smooth_score = risk_adjusted_momentum(smooth)
    jagged_score = risk_adjusted_momentum(jagged)
    assert smooth_score is not None and jagged_score is not None
    assert jagged_score < smooth_score


def test_regression_slope_r2_of_a_perfect_ramp_has_r2_of_one() -> None:
    # A geometric ramp is a straight line in log space, so R^2 == 1 and the
    # product is the annualised slope itself. Asserting a specific positive
    # number rather than "> 0" so a sabotage that drops the R^2 factor on a
    # noisy series would still be caught by the next test.
    score = regression_slope_r2(_ramp(120, "100", "1"), sessions=90)
    assert score is not None and score > Decimal(0)


def test_regression_slope_r2_penalises_a_noisy_path_to_the_same_endpoint() -> None:
    # Clenow's whole point: two stocks with the same total move rank
    # differently if one got there smoothly. A sabotage that returns the bare
    # slope and drops R^2 makes these two equal, so this is the test that pins
    # the R^2 factor.
    smooth = _ramp(120, "100", "1")
    noisy = list(smooth)
    for i in range(0, len(noisy), 2):
        c = noisy[i]
        noisy[i] = Candle(
            trade_date=c.trade_date,
            open=c.open,
            high=c.high,
            low=c.low,
            close=c.close * Decimal("0.90"),
            volume=c.volume,
            delivery_pct=c.delivery_pct,
        )
    smooth_score = regression_slope_r2(smooth, sessions=90)
    noisy_score = regression_slope_r2(noisy, sessions=90)
    assert smooth_score is not None and noisy_score is not None
    assert smooth_score > noisy_score


def test_average_true_range_of_a_flat_series_is_zero() -> None:
    assert average_true_range(_flat(30), sessions=20) == Decimal(0)


def test_average_true_range_uses_the_high_low_span() -> None:
    # _ramp's high-low span is exactly 2.00 every session and the close moves
    # by 1.00, so an ATR that read close-to-close would give 1.00. The literal
    # is what distinguishes them.
    atr = average_true_range(_ramp(40, "100", "1"), sessions=20)
    assert atr is not None and atr >= Decimal("2.00")
```

- [ ] **Step 2: Run them and watch them fail.**

Run: `cd backend && uv run pytest tests/research/test_factors.py -v`
Expected: all fail at import with `ModuleNotFoundError`.

- [ ] **Step 3: Implement `factors.py`.** Every function takes a chronological `Sequence[Candle]`, slices the last `sessions + 1` closes it needs, and returns `None` when short. Compute in `Decimal` where the result is a price-like quantity (ATR) and cross into `float` **only** through `to_float` for the statistical parts (volatility, regression), converting back with `from_float` at `research/numeric.py`'s scales — that module is the one boundary and this task must not add a second. Use `numpy` for the regression (`numpy.polyfit` on log closes against a session index, with R² from the correlation coefficient) and for the standard deviation.

Write each docstring to carry the decision it embodies: the 126/252 session convention and why it is sessions rather than calendar months; the 252 annualisation factor; which reading of the ambiguous "6 & 12-month ÷ volatility" you took and that the spec does not say; and why zero volatility returns `None` rather than infinity.

- [ ] **Step 4: Run them and watch them pass.**

Run: `cd backend && uv run pytest tests/research/test_factors.py -v`
Expected: 14 passed.

- [ ] **Step 5: Sabotage, with asserted match counts.** Protocol as in Task 1.

| Sabotage | Expected |
|---|---|
| `total_return` reads `.open` instead of `.close` | the uses-the-close test fails |
| 126 → 120, and 252 → 250 | record what fires; a session-count constant that no test pins is a real gap, so **say so** |
| `regression_slope_r2` returns the bare slope, dropping the R² factor | the noisy-path test fails |
| `realised_volatility` drops the `sqrt(252)` annualisation | record what fires |
| `average_true_range` uses close-to-close instead of the high-low span | the high-low-span test fails |

- [ ] **Step 6: Commit.**

```bash
cd /Users/deekshithshetty/Documents/projects/paperbull
git add backend/src/paperbull/research/factors.py backend/tests/research/test_factors.py
git commit -m "feat(research): the factor primitives the replicas share"
```

---

## Task 3: `nifty200_mom30` and `midcap150_mom50`

**Files:**
- Create: `backend/src/paperbull/research/entrants/momentum.py`
- Test: `backend/tests/research/test_momentum_entrants.py`

**Interfaces:**
- Consumes: `index_universe_at` (Task 1); `risk_adjusted_momentum` (Task 2); `Strategy`, `TargetPosition`, `Horizon`, `RebalanceSchedule` (`research/strategy.py`); `PointInTimeData` (`research/pit.py`) — specifically `async def candles(instrument_id, lookback) -> list[Candle]` and the read-only `as_of` property.
- Produces: `Nifty200Momentum30` and `Midcap150Momentum50` classes, plus `NIFTY200_MOM30: Strategy` and `MIDCAP150_MOM50: Strategy` singletons, with `code = "nifty200_mom30"` / `"midcap150_mom50"`.

Both are **Positional**, **semi-annual**, equal-weight. §5.7: `nifty200_mom30` is *"Nifty 200 universe; normalised momentum score from 6 & 12-month returns ÷ volatility; top 30; semi-annual rebalance"*; `midcap150_mom50` is *"Same scoring on Midcap 150 universe; top 50; semi-annual"*. One module because the scoring is identical and two near-copies would drift.

**Weight:** equal-weight, `1/30` and `1/50`. §5.7 does not state a weighting for these two, and §5.6's 10% equal-weight is the engine's sizing rule for *recommendations*, not an index replica's. Equal weight is what the published methodologies' "top N" phrasing implies absent a stated tilt — record in the docstring that this is a reading, not a quotation, and that `TargetPosition.weight` is validated to `(0, 1]` so `Decimal(1) / 30` must be quantized before construction.

**`select` must not resize a held position** (M3a Ruling 1 / `_refuse_reweight`). Equal weight at a fixed size makes that automatic here: every selected name gets the same weight on every rebalance. Task 6's `clenow_momentum` is where it stops being automatic.

- [ ] **Step 1: Write the failing tests.**

```python
async def test_it_selects_the_top_thirty_by_risk_adjusted_momentum(
    db_session: AsyncSession,
) -> None:
    """Forty instruments with monotonically decreasing momentum: the top 30
    are selected and the bottom 10 are not. Asserting the exact boundary
    (that #30 is in and #31 is out) rather than only the count, because a
    count assertion passes for any 30 of the 40."""


async def test_every_selected_weight_is_one_thirtieth(db_session: AsyncSession) -> None:
    """Equal weight, and they sum to 1 within one quantum. A sabotage that
    weighted by momentum rank would still sum to 1, so assert the individual
    weight, not the total."""


async def test_an_instrument_without_twelve_months_of_history_is_not_selected(
    db_session: AsyncSession,
) -> None:
    """risk_adjusted_momentum returns None without 252 sessions, and a None
    score must mean 'not eligible', never 'scores zero' -- a zero would place
    a new listing above every stock with negative momentum."""


async def test_it_emits_no_position_for_an_index(db_session: AsyncSession) -> None:
    """A Global Constraint. index_universe_at already excludes indices; this
    is the regression guard at the entrant boundary."""


async def test_midcap150_mom50_takes_fifty_at_one_fiftieth(
    db_session: AsyncSession,
) -> None:
    """Same scoring, different size and universe. Asserting both so a
    copy-paste that left size=30 in the second class fails here."""


def test_both_entrants_report_the_spec_s_identity() -> None:
    """codes, Horizon.POSITIONAL, RebalanceSchedule.SEMIANNUAL for both."""
```

Fill each body following the fixture style of `backend/tests/research/test_nifty50_bh.py` — read it first; it already shows how to build a `PointInTimeData` against seeded candles and how to assert on `select`'s output.

- [ ] **Step 2: Run them and watch them fail.** Expected: `ModuleNotFoundError`.

- [ ] **Step 3: Implement `momentum.py`.** One private `_MomentumReplica` base carrying the scoring and selection, with the two public classes supplying `code`, the universe `size` and the basket `size`. Score every member of `index_universe_at(session, as_of, size=<universe size>)` with `risk_adjusted_momentum(await data.candles(instrument_id, lookback=252))`, drop `None` scores, sort descending, take the top N, and emit equal-weight `TargetPosition`s with no `target`/`stop`/`exit_date` (§5.7: rebalance strategies exit on removal at the next rebalance).

- [ ] **Step 4: Run them and watch them pass.**

- [ ] **Step 5: Sabotage.** Protocol as in Task 1. At minimum: reverse the score sort; change the basket size by one; make a `None` score sort as zero instead of being dropped; swap `midcap150_mom50`'s size to 30. Record match counts and which named tests fire.

- [ ] **Step 6: Commit.**

```bash
cd /Users/deekshithshetty/Documents/projects/paperbull
git add backend/src/paperbull/research/entrants/momentum.py backend/tests/research/test_momentum_entrants.py
git commit -m "feat(research): nifty200_mom30 and midcap150_mom50"
```

---

## Task 4: `lowvol50`

**Files:**
- Create: `backend/src/paperbull/research/entrants/lowvol50.py`
- Test: `backend/tests/research/test_lowvol50.py`

**Interfaces:**
- Consumes: `index_universe_at` (Task 1); `realised_volatility` (Task 2); the `strategy.py` types; `PointInTimeData`.
- Produces: `LowVolatility50` and `LOWVOL50: Strategy`, `code = "lowvol50"`.

§5.7: *"Nifty500 Quality 50 replica… Lowest 1-year volatility; top 50; quarterly"* — the row reads `lowvol50 | Nifty500 Low Volatility 50 replica | Long-term | Lowest 1-year volatility; top 50; quarterly`. So: `Horizon.LONG_TERM`, `RebalanceSchedule.QUARTERLY`, universe size 500, basket 50, ranked **ascending** by 1-year realised volatility.

**`RebalanceSchedule.QUARTERLY` is the member M3a added as its Ruling 7** precisely because this entrant needs it and §5.7's inline enum comment omits it. Do not "fix" the enum back to four members.

- [ ] **Step 1: Write the failing tests.** These five, by name, each asserting the stated property:

```python
async def test_it_selects_the_fifty_lowest_volatility_names(db_session) -> None:
    """Seed 60 instruments with distinct, non-monotonic volatility. Assert the
    boundary -- that the 50th-lowest IS selected and the 51st is NOT -- and not
    merely that 50 came back, because a count assertion passes for any 50 of
    the 60. Include one deliberately wild name that must be excluded."""


async def test_a_name_without_a_year_of_history_is_not_selected(db_session) -> None:
    """realised_volatility returns None below 252 sessions. A None score must
    mean INELIGIBLE, never zero.

    The direction of this error is what makes it dangerous and is the reason
    this test exists: in a LOWEST-volatility ranking a zero sorts to the TOP,
    so a newly listed name with no history would not merely slip in, it would
    rank first. The equivalent bug in Task 3's momentum entrants is far more
    benign, where a zero lands mid-pack."""


async def test_the_basket_is_equal_weight_at_one_fiftieth(db_session) -> None:
    """Assert the individual weight, not the sum: a sabotage that weighted by
    inverse volatility would still sum to 1."""


async def test_it_emits_no_position_for_an_index(db_session) -> None:
    """A Global Constraint. index_universe_at already excludes indices; this is
    the regression guard at the entrant boundary."""


def test_it_reports_the_spec_s_identity() -> None:
    """code == "lowvol50", Horizon.LONG_TERM, RebalanceSchedule.QUARTERLY.

    QUARTERLY is the enum member M3a added as its Ruling 7, because §5.7's
    inline comment lists only four cadences while its entrant table gives this
    entrant a quarterly rebalance. Do not "fix" the enum back to four."""
```

Build the fixtures following `tests/research/test_nifty50_bh.py` and Task 1's tests — read both first. Universe size is 500, basket 50, so seed enough names to make the boundary meaningful without seeding 500.

**Each name needs 253 candles, and the plan would have misled you here.** `realised_volatility(candles, 252)` spans 252 return periods and therefore needs **253 closes**. The obvious reading of "seed 60 instruments with distinct volatilities" is a handful of candles each — which makes every score `None`, every selection empty, and the boundary assertion vacuous **while passing**, because an empty selection contains neither the 50th nor the 51st name. Seed 253 sessions per name, and assert the selection is non-empty before asserting its boundary.

- [ ] **Step 2: Run them and watch them fail.**

- [ ] **Step 3: Implement.** Same shape as Task 3 with the comparator reversed and `realised_volatility(candles, 252)` as the score.

- [ ] **Step 4: Run them and watch them pass.**

- [ ] **Step 5: Sabotage.** At minimum: flip the sort to descending (the "lowest" test must fail); make a `None` volatility sort as zero (the new-listing test must fail); change `QUARTERLY` to `SEMIANNUAL` (record whether anything fires — if nothing does, the cadence is unpinned and that is a gap worth naming, as it was for `nifty50_bh` in M3a).

- [ ] **Step 6: Commit.**

```bash
cd /Users/deekshithshetty/Documents/projects/paperbull
git add backend/src/paperbull/research/entrants/lowvol50.py backend/tests/research/test_lowvol50.py
git commit -m "feat(research): lowvol50"
```

---

## Task 5: Settle R1 with a measurement

**Files:**
- Modify: `backend/src/paperbull/research/backtest.py` (`_refuse_reweight` and `_Simulation._rebalance`)
- Test: `backend/tests/research/test_backtest.py`
- Create: `docs/superpowers/notes/2026-11-19-r1-measurement.md`

**Interfaces:**
- Consumes: `run_simulation` and `BacktestRun` (M3a); `NIFTY200_MOM30` (Task 3).
- Produces: either an unchanged `_refuse_reweight` with a recorded measurement justifying it, or a resize path. **Which one is the task's output, not its input.**

**Read M3a's Ruling 14 before starting** (`docs/superpowers/notes/2026-11-14-m3a-rulings.md`). Its text: *"R1 stands for M3a, recorded as a known understatement, and M3c must settle it before any momentum replica ships."*

The situation. M3a ruled that a rebalance does not resize a position it re-selects, and `_refuse_reweight` raises when a rebalance names a different weight for a held position, so the behaviour is loud. M3a also recorded why that ruling is probably wrong: a real semi-annual momentum index **does** re-weight at rebalance, and not re-weighting **understates turnover and therefore cost drag** — and §5.4 names both among the deciding metrics, so the error flatters exactly the entrants it applies to.

M3a could not settle it because it had no entrant to measure. Task 3 just built two.

- [ ] **Step 1: Measure both behaviours on a real entrant.** With `NIFTY200_MOM30` over a multi-year fixture series spanning at least four semi-annual rebalances, run `run_simulation` twice: once as the code stands, and once with a local patch that resizes a re-selected position to its new target weight. Record, for both: `cagr_after_costs`, `turnover`, `cost_drag`, `trades`, and the fill count. **Write the numbers into the note file**, with the fixture described well enough to reproduce them.

Equal-weight entrants re-weight only when the basket changes, so the difference may be small — **that is a finding, not a failure.** Report the measured magnitude either way; "the understatement is 0.3% of turnover for an equal-weight replica" is a useful answer and so is "it is 40%".

- [ ] **Step 2: Rule on it, and record the ruling with its cost.** If the measured difference is material, implement the resize and delete `_refuse_reweight`. If it is immaterial for equal-weight entrants but would matter for ATR risk parity, implement the resize anyway — **Task 6 needs it**, and `clenow_momentum` cannot be built while `_refuse_reweight` raises on exactly the thing ATR sizing does. If you conclude R1 should stand, you must explain how Task 6 is then possible; that is the test of the argument.

- [ ] **Step 3: Write the tests for whichever behaviour you chose.** A resize path needs: a re-selected position whose weight rose is topped up (assert the new qty and the extra fill, with an affordable fixture — M3a's F1 was vacuous at weight 0.5 because §5.6's affordability rule declined the top-up and the test passed anyway); one whose weight fell is trimmed; turnover and `cost_drag` both rise relative to the no-resize path; and lot/precision handling at `holdings.qty`'s `NUMERIC(18,8)`.

- [ ] **Step 4: Run the full research suite.**

Run: `cd backend && uv run pytest tests/research -q`
Expected: green. M3a's `test_a_rebalance_does_not_resize_a_position_it_reselects` will need deleting or inverting — **that is the point**: Ruling 14 said a reversal should show up as a test change rather than a silent one, so the diff is the record.

- [ ] **Step 5: Sabotage.** The resize path must be pinned from both sides: remove the top-up and the qty assertion must fail; remove the trim and the trim assertion must fail; make the resize skip the cost model and `cost_drag` must fail.

- [ ] **Step 6: Commit.**

```bash
cd /Users/deekshithshetty/Documents/projects/paperbull
git add backend/src/paperbull/research/backtest.py backend/tests/research/test_backtest.py docs/superpowers/notes/2026-11-19-r1-measurement.md
git commit -m "feat(research): settle R1 with a measurement, per M3a Ruling 14"
```

---

## Task 6: `clenow_momentum`

**Files:**
- Create: `backend/src/paperbull/research/entrants/clenow_momentum.py`
- Test: `backend/tests/research/test_clenow_momentum.py`

**Interfaces:**
- Consumes: `index_universe_at` (Task 1); `regression_slope_r2` and `average_true_range` (Task 2); whatever Task 5 decided about resizing; `PointInTimeData` — including `async def index_series(series_key, lookback) -> list[SeriesPoint]` and `market_data/series/keys.py`'s `NIFTY_50`.
- Produces: `ClenowMomentum` and `CLENOW_MOMENTUM: Strategy`, `code = "clenow_momentum"`.

§5.7: *"Clenow 'Stocks on the Move' | Positional | Annualised 90-day regression slope × R²; ATR risk-parity sizing; buy only when Nifty 50 > 200-DMA; weekly rebalance"*.

So `Horizon.POSITIONAL` and **`RebalanceSchedule.WEEKLY`** — the row says *weekly*, and this is the only entrant in the plan that rebalances that often, which is also why it is the one whose turnover and cost drag will be largest. §5.7's own closing note says swing strategies carry ~4–5 % p.a. cost drag from turnover; a weekly rebalance is where that shows up.

Three mechanics, each needing its own test:

1. **Ranking** by `regression_slope_r2(candles, sessions=90)`, descending.
2. **ATR risk-parity sizing**: each position's weight is set so that an ATR-sized move is a fixed fraction of portfolio value — `weight = risk_per_position / (atr / price)`, normalised so the basket's weights sum to at most 1. This is why Task 5 had to settle R1: the weight for a held name changes every week as its ATR moves.
3. **The regime gate**: no entries at all when the Nifty 50 is at or below its 200-day moving average. Read the Nifty 50 level from `data.index_series(NIFTY_50, lookback=200)` — **never** as a `TargetPosition`; an index is not tradeable. Existing positions are held, not liquidated, unless §5.7 is read otherwise; state your reading in the docstring, because "buy only when" constrains entries and says nothing about exits.

- [ ] **Step 1: Write the failing tests.** Specifics that matter: the gate test needs a fixture where the Nifty 50 is **below** its 200-DMA and a high-slope stock is therefore **not** bought — and a sibling fixture where it is above and the same stock **is**, so the gate is pinned in both directions rather than by one negative case. The ATR test must assert that two stocks with equal slope but different ATR get **different** weights, with the higher-ATR name getting the smaller weight; and that `TargetPosition.weight` stays inside `(0, 1]`, since `__post_init__` refuses anything else and a risk-parity formula can overflow that bound for a very low-ATR stock. Include the clamp and test it.

- [ ] **Step 2: Run them and watch them fail.**

- [ ] **Step 3: Implement.**

- [ ] **Step 4: Run them and watch them pass.**

- [ ] **Step 5: Sabotage.** At minimum: invert the regime gate (both gate tests must fail); drop the R² factor from the ranking (the ranking test must fail); make the ATR weight constant (the differing-weights test must fail); remove the `(0, 1]` clamp (the bound test must fail).

- [ ] **Step 6: Commit.**

```bash
cd /Users/deekshithshetty/Documents/projects/paperbull
git add backend/src/paperbull/research/entrants/clenow_momentum.py backend/tests/research/test_clenow_momentum.py
git commit -m "feat(research): clenow_momentum with ATR risk parity and the 200-DMA gate"
```

---

## Task 7: `dual_momentum`, after resolving its third leg

**Files:**
- Create: `backend/src/paperbull/research/entrants/dual_momentum.py`
- Test: `backend/tests/research/test_dual_momentum.py`

**Interfaces:**
- Consumes: `total_return` (Task 2); `PointInTimeData.index_series`; `market_data/series/keys.py`.
- Produces: `DualMomentum` and `DUAL_MOMENTUM: Strategy`, `code = "dual_momentum"`.

§5.7: *"Monthly: Nifty 50 vs Midcap 150 vs liquid/gold proxy by 12-month return; hold the winner, cash if absolute momentum negative"*. `Horizon.LONG_TERM`, `RebalanceSchedule.MONTHLY`.

- [ ] **Step 1: Resolve the third leg empirically, before writing any code.** Nifty 50 and Midcap 150 are available as index series (`keys.NIFTY_50`, `keys.NIFTY_MIDCAP_150`). **The gold/liquid proxy is not identified.** Determine, and record in your report: whether a gold ETF exists in the `instruments` table with usable candle history, and whether a liquid/overnight-fund proxy does.

  Read-only query is fine: `PGPASSWORD=paperbull psql -h localhost -U paperbull -d paperbull` with `SET TRANSACTION READ ONLY`. Search `instruments` for likely symbols (`GOLDBEES`, `GOLDSHARE`, `LIQUIDBEES`, and anything whose name contains `GOLD` or `LIQUID`), then check whether `candles_daily` holds enough history for a 252-session return.

  **You are explicitly allowed to conclude that the third leg cannot be built**, and to ship `dual_momentum` as Nifty 50 vs Midcap 150 plus the absolute-momentum cash rule, with the omission named in the docstring and the entrant's `code` unchanged. **Do not substitute a silent proxy** — a gold leg backed by the wrong instrument would change which asset the entrant rotates into without changing its name.

  **An index is not tradeable.** If the winner is an index series, the entrant cannot emit a `TargetPosition` for it. That means this entrant is either scored from its series the way `nifty50_bh` is (M3a Rulings 13/15/20 — `score_curve` over a stitched series), or it rotates between *tradeable proxies* for those indices. **Decide which, say why, and note that scoring from a stitched rotation series is the reading most consistent with M3a's benchmark handling.**

- [ ] **Step 2: Write the failing tests** for whichever shape Step 1 established. Cover: the highest 12-month return wins; a tie is broken deterministically; **all** legs having negative 12-month return yields cash (an empty `select`, not the least-bad leg); and the monthly cadence.

- [ ] **Step 3: Run them and watch them fail.**

- [ ] **Step 4: Implement.**

- [ ] **Step 5: Run them and watch them pass.**

- [ ] **Step 6: Sabotage.** At minimum: remove the absolute-momentum cash rule (the all-negative test must fail); invert the winner comparison (the winner test must fail).

- [ ] **Step 7: Commit.**

```bash
cd /Users/deekshithshetty/Documents/projects/paperbull
git add backend/src/paperbull/research/entrants/dual_momentum.py backend/tests/research/test_dual_momentum.py
git commit -m "feat(research): dual_momentum"
```

---

## Task 8: The champion rule

**Files:**
- Create: `backend/src/paperbull/research/champion.py`
- Test: `backend/tests/research/test_champion.py`

**Interfaces:**
- Consumes: `BacktestResult` (M3a `research/backtest.py`) — nine fields, of which this task reads `cagr_after_costs`, `max_drawdown` and `trades`; `Horizon` (`research/strategy.py`).
- Produces:
  ```python
  @dataclass(frozen=True)
  class Entrant:
      code: str
      horizon: Horizon
      backtest: BacktestResult
      live: BacktestResult | None = None      # since-launch paper trading
      live_months: int = 0

  @dataclass(frozen=True)
  class Champion:
      code: str
      horizon: Horizon
      cagr_after_costs: float
      max_drawdown: float
      constraint_met: bool                   # max_drawdown <= DRAWDOWN_LIMIT, in BOTH views
      incumbent_retained: bool               # True when hysteresis kept the incumbent

  DRAWDOWN_LIMIT = 0.25
  HYSTERESIS_CAGR = 0.01
  LIVE_WEIGHTING_MONTHS = 12

  def choose_champion(
      entrants: Sequence[Entrant],
      *,
      horizon: Horizon,
      max_return: bool = False,
      incumbent: str | None = None,
  ) -> Champion | None
  ```

§5.7's rule, verbatim, is four clauses and each needs its own test:

- *"Default view: champion = highest out-of-sample CAGR after costs among entrants with max drawdown ≤ 25 %."*
- *"'Max return' toggle: champion = highest CAGR after costs with no drawdown limit, shown with its worst drawdown and recovery time prominently."*
- *"A challenger replaces the champion only if it leads by ≥ 1 % CAGR over the full out-of-sample window (hysteresis to avoid flip-flopping)."*
- *"Once ≥ 12 months of live results exist, live CAGR is weighted equally with backtest CAGR in the rule."*

**Three things the spec leaves open; all three are ruled here, so implement them as stated and say in your report if you disagree.**

1. **"≥ 1 %" is one percentage point of CAGR, not a 1 % relative improvement.** §5.7 writes CAGR thresholds as percentages throughout, and a relative reading makes the hysteresis vanish for low-CAGR slots — a challenger beating a 2 % incumbent by 1 % relative is a 0.02-point lead, which is noise.
2. **When no entrant meets the drawdown constraint in the default view, return `None`.** Do not silently fall back to the max-return ranking: a slot with no constraint-satisfying entrant is a real state the product must show, and a fallback would present a 40 %-drawdown entrant as though it had passed the gate.
3. **`constraint_met` always reports `max_drawdown <= DRAWDOWN_LIMIT`, in both views.** §5.7's max-return toggle has no drawdown limit, so "constraint met" has no referent there — but the field is non-optional and a constraint badge reads it, so leaving it undefined invites each caller to guess, and the plausible guesses disagree (`True` for "nothing to fail" against `False` for "unconstrained"). Ruling: it is a statement about **the entrant**, not about which view selected it. In the max-return view it is therefore exactly the warning §5.7 asks for when it says the champion is *"shown with its worst drawdown and recovery time prominently"*.

- [ ] **Step 1: Write the failing tests.**

```python
def test_the_default_view_excludes_an_entrant_over_the_drawdown_limit() -> None:
    """The highest CAGR has a 30% drawdown and must lose to a lower-CAGR
    entrant inside the limit. Asserting the winner's code, not just that the
    high-drawdown one did not win."""


def test_exactly_at_the_drawdown_limit_is_included() -> None:
    """'<= 25 %' is inclusive. A fixture at exactly 0.25 pins the boundary;
    an off-by-one here silently drops a qualifying entrant."""


def test_the_max_return_toggle_ignores_the_drawdown_limit() -> None:
    """Same fixture as the first test, max_return=True, opposite winner."""


def test_constraint_met_is_false_for_a_max_return_champion_over_the_limit() -> None:
    """Decision 3. The max-return view has no limit, but constraint_met still
    reports the entrant's own drawdown against it -- so the badge can warn.
    A champion selected at 30% drawdown under max_return must come back with
    constraint_met=False, not True-because-nothing-to-fail."""


def test_constraint_met_is_true_for_a_default_view_champion() -> None:
    """The pair to the test above: in the default view a selected champion is
    inside the limit by construction, so this would pass even if the field
    were hardcoded True. It is here only so the two together pin the field --
    alone, neither does."""


def test_a_challenger_leading_by_less_than_one_point_does_not_replace() -> None:
    """Incumbent at 18.0%, challenger at 18.6%: incumbent retained, and
    incumbent_retained is True so the caller can explain why."""


def test_a_challenger_leading_by_more_than_one_point_replaces() -> None:
    """Incumbent at 18.0%, challenger at 19.5%: challenger wins."""


def test_hysteresis_does_not_protect_an_incumbent_that_fails_the_constraint() -> None:
    """An incumbent whose drawdown has drifted past 25% is not eligible at
    all in the default view, so hysteresis never gets to defend it. Without
    this the rule would freeze a champion that no longer qualifies."""


def test_live_cagr_is_weighted_equally_once_twelve_months_exist() -> None:
    """At live_months=12 the effective CAGR is the mean of backtest and live.
    Fixture: backtest 20%, live 10% -> 15%, which must lose to a flat 16%
    entrant that wins only because the weighting applied."""


def test_live_cagr_is_ignored_before_twelve_months() -> None:
    """Same fixture at live_months=11: the 20% backtest figure stands and the
    16% entrant loses. This is the pair that pins the threshold -- the
    previous test alone would pass with the weighting always on."""


def test_no_entrant_inside_the_constraint_returns_none_not_a_fallback() -> None:
    """Every entrant over 25%: None, never a silent slide into the
    max-return ranking."""


def test_entrants_in_other_horizon_slots_are_ignored() -> None:
    """The rule is per horizon slot. A long-term entrant with a huge CAGR
    must not win the positional slot."""


def test_an_entrant_with_no_closed_trades_is_not_a_champion() -> None:
    """trades == 0 means the strategy never traded -- nifty50_bh scored
    through run_backtest reports CAGR 0 for exactly that reason (M3a Ruling
    13). A slot's champion must have traded."""
```

- [ ] **Step 2: Run them and watch them fail.** Expected: `ModuleNotFoundError`.

- [ ] **Step 3: Implement `champion.py`.** Pure functions over the dataclasses, no database access, no I/O. Docstrings carry the two decisions above and quote the spec clause each branch implements.

- [ ] **Step 4: Run them and watch them pass.** Expected: 13 passed.

- [ ] **Step 5: Sabotage.** Each clause must be pinned independently:

| Sabotage | Expected |
|---|---|
| `<= DRAWDOWN_LIMIT` → `< DRAWDOWN_LIMIT` | the exactly-at-the-limit test fails |
| `DRAWDOWN_LIMIT` 0.25 → 0.50 | the default-view test fails |
| `HYSTERESIS_CAGR` 0.01 → 0.0 | the less-than-one-point test fails |
| `LIVE_WEIGHTING_MONTHS` 12 → 0 | the before-twelve-months test fails |
| return the max-return ranking instead of `None` when nothing qualifies | the no-fallback test fails |
| drop the horizon filter | the other-slots test fails |

- [ ] **Step 6: Commit.**

```bash
cd /Users/deekshithshetty/Documents/projects/paperbull
git add backend/src/paperbull/research/champion.py backend/tests/research/test_champion.py
git commit -m "feat(research): §5.7's champion rule"
```

---

## Task 9: Docs, the ruling log, the deferred note, and the gate

**Files:**
- **Modify (it already exists): `docs/superpowers/notes/2026-11-22-m3c-rulings.md`**
- Create: `docs/superpowers/notes/<date>-m3c-deferred.md`
- Modify: `README.md`

- [ ] **Step 1: EXTEND the existing ruling log — do not create a new one.**

  **`docs/superpowers/notes/2026-11-22-m3c-rulings.md` already exists and is committed.** It was written mid-milestone, after Task 6, because the live ledger is git-ignored and this milestone was handed across a session boundary with twenty-nine rulings living only in that one untracked file. It covers **Tasks 1–6** and says so at the top.

  Your job is to **append Tasks 7, 8 and 9's rulings to it and remove its INCOMPLETE banner**, keeping its existing thematic organisation (M3a's house style: facts that would make a reimplementation wrong, the rulings that outlive the milestone, rulings that changed the design, the test-discipline catalogue). Do **not** reorganise what is there, and do **not** start a second file.

  Read `.superpowers/sdd/2026-11-19-m3c-arena-entrants/progress.md` for rulings **30 onward** — those exist nowhere else. **Do not trust a ruling count quoted anywhere**, including in this plan or in the log itself: M3a's plan quoted a range that went stale and would have dropped five rulings. Enumerate from the ledger and report how many you found, noting that several are prose rather than headings.

  Already covered in the existing log, so do not duplicate: the turnover-ranked index universe; R1's reversal with its measured +43 % turnover and +57 % cost drag and *why the guard that justified it could never fire*; §4.3's clock splitting trigger precedence; the `costs.py` DP divergence; `factors.py`'s session conventions and the ambiguous-composition reading; and `Decline.held`'s real meaning.

  **Still to add when their tasks run:**
  - **Whatever Task 7 concludes about `dual_momentum`'s third leg** — whether a gold/liquid proxy exists at all, and whether the entrant ships with two legs plus cash.
  - **Task 8's champion-rule decisions.** Three were pre-ruled and need recording with their reasoning: "≥ 1 %" is one percentage **point** of CAGR rather than a relative improvement; **`None`** when no entrant meets the drawdown constraint, never a silent fall back to the max-return ranking; and `constraint_met` reporting the **entrant** in both views rather than the view that selected it.
  - **Whether `clenow_momentum` should have a trailing stop.** §5.7's row states no stop rule, so it shipped stopless — which leaves Task 5's stop-vs-resize trigger precedence correct and **witnessed by no entrant**. Clenow's published method does use a trailing stop and these entrants are "replicated from public methodology", so this is a spec-versus-methodology question and belongs in the log either way.

- [ ] **Step 2: The deferred note**, with these already known:
  - **`quality50` is blocked on fundamentals** — §10's unresolved verification (Pre-flight 4). It is the first entrant that needs them.
  - **`mom_regime` is blocked on M3b**, which is itself blocked on a data gap with no engineering fix (Pre-flight 3). Point at `docs/superpowers/notes/2026-11-17-market-series-depth-and-pcr.md`.
  - **Model portfolios (§4.6) and the Arena leaderboard are a follow-on plan** (Pre-flight 7). `PortfolioKind.MODEL` exists at `trading/enums.py:53-57` and still has no writer.
  - **No real figure is obtainable yet.** `candles_daily` holds ~0.17 years; the ten-year `make backfill` has never been run, and it is the owner's call.
  - Whatever Task 7 found about gold/liquid proxies, and whatever Task 5's measurement implies for M3a's published figures.

- [ ] **Step 3: README.** A "Strategy Arena (M3c)" section: the entrants that exist, the champion rule, and — prominently — that the index universes are turnover-ranked reconstructions rather than licensed index membership. **Check the surrounding sections while you are there**; M2e found a stale paragraph wrong on all three of its claims, and M3a found a "§5.4's nine metrics" line that over-attributed (§5.4 names eight).

- [ ] **Step 4: The full gate**, run as individual legs — **never `make check` or `make e2e`, both of which depend on `up` and would start the owner's live containers.**

```bash
cd backend && uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run pytest
make coverage-domain        # per-package floors; research must stay >= 90
make api-types-check
make frontend-check
cd frontend && npx playwright test
```

  `coverage-domain` asserts a floor **per package**, not one over their union (M3a Ruling 16). Report per-package figures. **Do not lower a floor to accommodate new code.**

- [ ] **Step 5: Commit.**

---

## Self-review against the spec

- **§5.7's Strategy interface** → M3a, reused unchanged.
- **§5.7's entrant table** → `nifty50_bh` (M3a); `nifty200_mom30`, `midcap150_mom50` (Task 3); `lowvol50` (Task 4); `clenow_momentum` (Task 6); `dual_momentum` (Task 7). **Six of eleven rows.**
- **§5.7's "survivorship-free universe"** → Task 1, reconstructed point-in-time because no membership history exists.
- **§5.7's "same cost/slippage model"** → M3a's `costs.py`, unchanged; every entrant runs through `run_backtest`.
- **§5.7's champion rule, all four clauses** → Task 8.
- **§5.4's metric set** → M3a's `BacktestResult`, unchanged.
- **M3a Ruling 14's obligation** → Task 5, which comes before the entrant that needs it.
- **Deliberately out of scope**, each with a named blocker: `quality50` (fundamentals unverified, §10); `mom_regime` (needs §6.2, blocked on FII/DII history); `ml_swing`/`ml_positional`/`factor_longterm` (M4, §5.1–5.5); model portfolios and the Arena leaderboard (§4.6 and §5.7's Track-record addition — a follow-on plan, because they write through the live engine and add API and frontend surface).
- **Not deferred but worth stating:** M3c produces no API surface and no screen. Its deliverable is a champion chosen from figures one backtester computed — which is what makes it a foundation for M3d rather than a feature.
- **§5.7's "metrics per entrant… separately for live paper-trading since launch"** → `Entrant.live` and `live_months` carry it in Task 8's types, but nothing populates them until model portfolios exist. Named in the deferred note.
