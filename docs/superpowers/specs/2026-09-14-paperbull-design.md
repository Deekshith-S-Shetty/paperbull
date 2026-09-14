# PaperBull — Design Spec

**Date:** 2026-09-14
**Status:** Approved design; amended with Strategy Arena (§5.7)
**Name:** PaperBull

A practice investing platform for Indian equities (NSE): **real market data, virtual money**. Two core features:

1. **Recommendations** — which stocks to buy, with target, stop-loss, exit date, calibrated probability and expected return range, across three horizons.
2. **Paper trading** — buy/sell with virtual credits, holdings, automatic exits, realistic fills and charges, P&L vs Nifty 50.

Paper trading doubles as the scoreboard for recommendations: every recommendation is auto-traded in a per-horizon **model portfolio**, and all outcomes are published.

**Primary objective: returns.** Strategies (our ML models and established published strategies) compete in a **Strategy Arena** on identical data, costs and engine; recommendations come from the strategy with the best out-of-sample CAGR after costs (default ranking constrained to max drawdown ≤ 25 %, with a toggle for the unconstrained highest-return strategy).

---

## 1. Decisions & constraints

| Topic | Decision |
|---|---|
| Audience | Personal now; designed to go public later (multi-user from day one, data source swappable, recommendations framed as educational model output with public track record) |
| Data freshness | Live prices during market hours for the owner; a config switch serves 15-min delayed data to other users when public |
| Universe | All NSE-listed equities (~2,000+) tradable; recommendations only from a tradability-filtered subset. BSE-only stocks out of scope |
| Horizons | Swing (3 days – 4 weeks), Positional (1 – 6 months), Long-term (6 – 24 months). Next-day horizon deferred |
| Order model | Market + limit; delivery (CNC) only; no intraday leverage, shorting, F&O, partial fills. Exit plan per holding: stop-loss, target, exit date (auto-sell, whichever first) |
| Defaults | ₹10,00,000 virtual capital, resettable (history archived); realistic Indian delivery charges; fills only during NSE sessions; desktop-first responsive web app |
| Objective | Returns first: CAGR after costs; default drawdown constraint ≤ 25 % with a "max return" toggle (§5.7) |
| Who builds | Claude writes code, tests, and verifies edge cases; user reviews at milestones |
| Library rule | Free / open-source libraries only; paid APIs and hosting are acceptable infrastructure costs |
| Primary data | **Upstox API** via the free **Analytics Token** (read-only, 1-year validity, no daily login; covers quotes, historical candles, WebSocket, fundamentals, news) |
| Fallback data | **NSE archives** (Bhavcopy, symbol master, corporate actions, surveillance lists, F&O bhavcopy, indices) and **yfinance** |
| Rejected data options | Zerodha Kite Connect (data costs ₹500/month), Groww Trade API (₹499/month, 3-month history) |
| Architecture | Modular monolith, one codebase, four processes (API, price streamer, worker, scheduler) |
| LLM | Not on the market-data path. Optional for news scoring (off by default) and explanations. App fully works with no LLM |
| RAG | No vector database. Explanation context is retrieved with plain SQL. Vector RAG over filings/transcripts is out of scope for v1 |

### Regulatory & licensing notes (constraints on going public)
- Redistributing real-time NSE data to third parties requires an exchange data licence; broker APIs are licensed for personal use. Public mode must serve delayed/EOD data or a licensed vendor feed.
- Publishing buy/sell calls to the public falls under SEBI Research Analyst regulations. Public mode must present recommendations as educational algorithmic output with disclaimers and a full public track record; this reduces but does not eliminate exposure — legal review required before any public launch.

---

## 2. Architecture

### 2.1 Processes

```
            ┌────────────── React SPA (browser) ─────────────────┐
            │  REST (TanStack Query)       WebSocket (live ticks) │
            └───────────────┬─────────────────────┬──────────────┘
                            ▼                     ▼
                     ┌──────────────── API server (FastAPI) ────────────────┐
                     └──────┬───────────────────────────────┬───────────────┘
                            │ SQL                    Redis pub/sub (ticks, events)
   ┌────────────────────────▼──────┐          ┌─────────────▼──────────────┐
   │ PostgreSQL + TimescaleDB      │◄─────────┤ Price streamer             │◄── Upstox WS / fallbacks
   └────────────────────────▲──────┘          │ (evaluates exit triggers)  │
                            │                 └────────────────────────────┘
   ┌────────────────────────┴──────┐
   │ Worker + Scheduler (Celery)   │◄── NSE archives, Upstox historical, news feeds
   │ EOD data, mood, sentiment,    │
   │ scoring, retraining, model PF │
   └───────────────────────────────┘
```

| Process | Responsibility |
|---|---|
| `api` | REST `/api/v1`, WebSocket `/ws`, auth |
| `streamer` | Upstox WebSocket during market hours, latest prices to Redis, 1-min candle aggregation, exit-trigger evaluation, order fills for pending market/limit orders |
| `worker` | Celery tasks: EOD ingestion, corporate actions, market mood, news & sentiment, features, scoring, training, backtests, model portfolios, snapshots |
| `scheduler` | Celery Beat, gated by the market calendar |

All processes run from one Python package and one `docker compose up` (plus `postgres` with TimescaleDB, `redis`, `frontend` dev server). Deployable later to a single VPS.

### 2.2 Modules

Each module exposes a service interface; modules never query another module's tables directly.

| Module | Owns | Consumers |
|---|---|---|
| `accounts` | Users, sessions, auth | all |
| `market_data` | Instruments, candles, corporate actions, calendar, live quotes, source routing/fallback, market-level series (indices, VIX, FII/DII, PCR, global cues) | trading, recommendations, sentiment |
| `trading` | Portfolios, orders, fills, holdings, exit plans, cash ledger, charges, snapshots | api, recommendations (model portfolios) |
| `sentiment` | News items, entity linking, sentiment scores, red-flag events, market mood score | recommendations, api |
| `recommendations` | Strategy Arena (strategies, backtests, champions), features, labels, models, recommendations, outcomes, explanations | api |
| `platform` | `Clock` abstraction, config, job runs, logging | all |

### 2.3 Tech stack

| Area | Choice | Reason |
|---|---|---|
| Language / tooling | Python 3.12, `uv`, `ruff`, `mypy --strict` | Quant/ML ecosystem; fast tooling |
| API | FastAPI, Pydantic v2 | Async, typed, OpenAPI generation |
| DB access | SQLAlchemy 2 (async for API, sync for worker), Alembic | Mature; migrations |
| Database | PostgreSQL 16 + TimescaleDB | Relational + time-series in one store; compression for 1-min data |
| Cache / pub-sub | Redis | Latest prices, tick fan-out, interest sets, Celery broker |
| Jobs | Celery + Celery Beat | Retries, scheduling, known to user |
| Data / ML | pandas, numpy, TA-Lib, LightGBM, scikit-learn (isotonic calibration), shap, vectorbt | Proven, fast; LightGBM beats deep models on tabular financial features |
| NLP | transformers + ProsusAI/finbert (CPU), rapidfuzz, pyahocorasick | Free local sentiment, dedupe, fast alias matching |
| LLM (optional) | Anthropic Python SDK; model configurable (default `claude-opus-5`) | Structured outputs, Batch API |
| Market data | Upstox REST + WebSocket V3, NSE archives, yfinance | See §3 |
| Frontend | React, Vite, TypeScript, Tailwind, shadcn/ui, TanStack Query, TradingView Lightweight Charts, openapi-typescript | Clean UI kit; finance-native charts; typed API client |
| Tests | pytest, Hypothesis, testcontainers, respx / recorded fixtures, Vitest, React Testing Library, Playwright | See §9 |

### 2.4 Conventions
- Money: `NUMERIC` in Postgres, `Decimal` in Python. No floats for money or prices.
- Time: stored as UTC; displayed in IST. All "now" comes from the injected `Clock`.
- Every state change for one order (fill, holding, ledger, exit plan) happens in one DB transaction with row locks on the holding.
- Every scheduled job is idempotent, keyed by `(job_name, trading_date)`, and recorded in `job_runs`.

---

## 3. Market data layer

### 3.1 Source adapters

```python
class LiveQuoteSource(Protocol): ...        # stream / poll latest prices
class HistoricalSource(Protocol): ...       # daily and 1-min candles for a range
class InstrumentSource(Protocol): ...       # symbol master
class CorporateActionSource(Protocol): ...  # splits, bonuses, dividends
class MarketSeriesSource(Protocol): ...     # indices, India VIX, FII/DII, PCR, global cues
```

| Adapter | Implements |
|---|---|
| `UpstoxAdapter` | LiveQuote (WebSocket V3 LTPC mode + REST quotes), Historical (V3 candles), Instruments |
| `NseArchivesAdapter` | Historical (daily Bhavcopy incl. delivery volume), Instruments (`EQUITY_L.csv`), CorporateActions, surveillance lists (ASM/GSM), holiday list, MarketSeries (indices, India VIX, F&O bhavcopy for PCR, FII/DII provisional) |
| `YFinanceAdapter` | LiveQuote (delayed), Historical, MarketSeries (S&P 500, Nasdaq, USD/INR, Brent, US 10Y) |
| `ReplaySource` | LiveQuote from stored 1-min candles at configurable speed (tests, nights, weekends) |

`SourceRouter` holds an ordered source list and a circuit breaker **per capability**: 3 failures within 60 s opens the breaker → next source; after 60 s a single probe call; success closes it. Every switch is logged and surfaced on the status page.

| Capability | Order |
|---|---|
| Live quotes | Upstox WS → Upstox REST poll (5 s) → yfinance poll (60 s, marked delayed) |
| Daily candles | NSE Bhavcopy → Upstox historical → yfinance |
| 1-min candles | Upstox historical → (none; gap recorded) |
| Instruments | Upstox instruments → NSE `EQUITY_L.csv` |
| Corporate actions, surveillance, holidays | NSE archives |
| 10-year backfill | NSE Bhavcopy archives (includes delisted stocks → no survivorship bias); Upstox historical for gaps |

### 3.2 Scheduled jobs (IST, trading days)

| Time | Job |
|---|---|
| 08:00 | Refresh instruments (ISIN is the stable key; symbol changes tracked) and surveillance flags |
| 08:30 | Apply corporate actions with today's ex-date |
| 08:45 | Fetch overnight global cues; compute pre-open market mood |
| 09:00–15:35 | Streamer active |
| ~18:30 (retry every 30 min until 23:00) | Bhavcopy download + validation → daily candles; indices, VIX, F&O bhavcopy, FII/DII |
| After EOD data | Market mood → news aggregation & sentiment → features → scoring → recommendations → explanations → model-portfolio orders (queued for next open) → portfolio snapshots |
| Monthly / quarterly | Retraining + walk-forward backtest + promotion gate (§5.4) |
| One-time | 10-year backfill (resumable, rate-limited, spot-checked) |

### 3.3 Live prices
- Subscribed set = held instruments ∪ instruments with open orders ∪ watchlists ∪ "currently viewed" (Redis set with 2-min TTL, refreshed by the API).
- Each tick: update `ltp:{instrument}` in Redis, publish `ticks:{instrument}`, update in-memory 1-min candle (flushed to `candles_1m`), pass to trigger evaluator.
- WebSocket reconnect uses exponential backoff; if down > 30 s the router falls back per §3.1.
- Data status: 🟢 Live (Upstox stream), 🟡 Delayed (fallback source), 🔴 Stale (no data from any source > 5 min during market hours). Illiquid instruments also show last trade time.

### 3.4 Corporate actions (applied once, tracked by `applied_at`)

| Type | Effect |
|---|---|
| Split / bonus (ratio r) | Holding qty × r; avg cost, stop-loss, target ÷ r; pending limit orders on the instrument are cancelled with a notification |
| Dividend | Cash credit = amount per share × qty held at ex-date (ledger entry `dividend`) |
| Price history | Raw candles never modified; adjustment factors derived from `corporate_actions`; charts and models read the adjusted view |

### 3.5 Validation
- Reject: high < low, close outside [low, high], non-positive prices.
- Flag: > 20 % move without a matching corporate action; cross-source close mismatch > 0.5 %.
- Failed rows go to `quarantined_rows` (visible on status page); good data is never overwritten by failed data.

### 3.6 Operational
- Upstox Analytics Token in env; startup fails fast if invalid; UI banner 14 days before expiry.
- NSE downloads: browser-like headers, polite delays, every file cached on disk.

---

## 4. Paper trading engine

### 4.1 Order validation
| Check | Rule |
|---|---|
| Quantity | Integer ≥ 1; sell qty ≤ holding qty (no shorting) |
| Cash (buy) | available cash ≥ qty × price × (1 + slippage buffer) + estimated charges; pending buys reserve cash via ledger (`reserve` / `release`) |
| Limit price | Aligned to instrument tick size; within circuit band when known |
| Instrument | Suspended → reject; ASM/GSM/T2T → allowed with warning |
| Validity | `DAY` (expires 15:30) or `GTC` (expires after 30 calendar days) |

### 4.2 Fill rules
| Situation | Fill |
|---|---|
| Market order, session open | Immediately at LTP ± slippage |
| Market order, market closed | Queued; fills at next session open price ± slippage |
| Limit buy | When LTP ≤ limit, at LTP; if session opens below limit, at open |
| Limit sell | Mirror of limit buy |
| Buy while at upper circuit / sell while at lower circuit | Not filled; stays pending |
| Partial fills | Not supported (all-or-nothing) |

**Slippage (market orders):** `0.05% + 10% × (order_value / ADTV_20d)`, capped at 3 %. Orders > 10 % of 20-day average volume show a warning. Limit orders have no slippage.

### 4.3 Exit plans
One exit plan per holding (stop-loss, target, exit date — each optional). Buying more of a held stock prompts keep/replace. Manual partial sells keep the plan for remaining quantity.

| Trigger | Condition | Fill |
|---|---|---|
| Stop-loss | LTP ≤ stop | LTP − slippage; **if session opens below stop, at open** |
| Target | LTP ≥ target | LTP; if session opens above target, at open |
| Exit date | 15:20 IST on last trading day ≤ exit date | Market sell |
| Stop and target inside the same candle (candle-only data) | Assume stop first (pessimistic) | — |

- Triggers are evaluated on every tick for held instruments and on the opening price.
- A trigger creates a normal market sell order with `trigger_reason`.
- Concurrency: `SELECT … FOR UPDATE` on the holding + unique constraint on one active trigger order per exit plan. A racing manual sell gets "holding already closed".
- Reconciliation: on streamer restart, replay 1-min candles (or day high/low) since the last evaluation; fire missed triggers using the rules above; mark fills `reconciled`.
- If the circuit lock prevents a triggered sell, the order stays pending and retries each tick.

### 4.4 Charges (NSE delivery)
Stored in `charge_rates` with `effective_from`; values verified against a current broker charge calculator during M2.

| Charge | Rate |
|---|---|
| Brokerage | ₹0 |
| STT | 0.1 % buy and sell |
| Exchange transaction charge | ≈ 0.003 % of turnover |
| SEBI turnover fee | ₹10 / crore |
| Stamp duty | 0.015 % buy side |
| GST | 18 % on (brokerage + exchange charge + SEBI fee) |
| DP charge | ≈ ₹15 per scrip per sell day |

Each fill stores its charge breakdown. The order ticket previews charges before confirmation.

### 4.5 Portfolio accounting
- Average-cost method; realised P&L, unrealised P&L, cumulative charges.
- Cash balance derived from `cash_ledger` (types: `initial`, `buy`, `sell`, `charges`, `dividend`, `reserve`, `release`, `reset`).
- Sell proceeds available immediately (T+1 settlement not simulated).
- `portfolio_snapshots` after close each trading day; Nifty 50 benchmark series for comparison.
- Reset archives the portfolio (read-only) and creates a new one with ₹10L.
- Suspended/delisted holdings: frozen, valued at last traded price, not sellable, badge explains.

### 4.6 Model portfolios
One per Strategy Arena entrant (§5.7), `kind = model`, ₹10L, same engine. Sizing rules for our triple-barrier models in §5.6; rebalance strategies follow their own weights.

### 4.7 Invariants (enforced by property tests)
- Cash never negative.
- Holding qty = Σ buy fill qty − Σ sell fill qty (adjusted for corporate actions).
- Ledger sums to derived cash balance.
- No order filled twice; no holding closed twice.

---

## 5. Recommendation engine

### 5.1 Labels — triple-barrier, matching the product
For each (stock, date t): simulated entry at t+1 open; barriers per horizon; label = 1 if target touched before stop and before time limit, else 0. Realised return at exit also stored. Stop-first rule applies when both are inside one daily candle.

| | Swing | Positional | Long-term |
|---|---|---|---|
| Time barrier | 15 sessions | 90 sessions | 400 sessions |
| Target / stop | 2.0 × ATR14 % / 1.0 × ATR14 % | 2.5 × σ63 / 1.25 × σ63 | 2.0 × σ252 / 1.0 × σ252 |
| Method | LightGBM classifier | LightGBM classifier | Transparent factor score (rules), weights validated by backtest |

Long-term uses a factor score because 10 years hold only ~8 independent 1-year windows — too few for a trustworthy ML model.

### 5.2 Features (all point-in-time, computed from data available at close of t)
- **Price/trend:** returns 5/10/21/63/126/252 d; distance from 20/50/200-DMA; 52-week-high proximity; ADX; MACD histogram; RSI14; Bollinger %B.
- **Risk:** ATR14 %, realised vol 21/63 d, beta vs Nifty 50, 126-d max drawdown.
- **Volume:** volume ratio 5/20; **delivery % and its change** (Bhavcopy); OBV slope.
- **Relative strength:** vs Nifty 50 and vs own sector index.
- **Market mood (§6.2):** mood score and its components; stock beta × mood interaction.
- **Sector mood:** sector index relative strength; sector news sentiment (once available).
- **Stock sentiment (§6.1):** added only after ≥ 6 months of history and a passing A/B backtest.
- **Fundamentals (Positional, Long-term):** in v1 used only as filters with a conservative lag (e.g. debt/equity < 1, ROE > 12 %, no promoter-pledge increase), not as trained features. Daily fundamentals snapshots are stored from day one to enable point-in-time training later.

### 5.3 Model outputs
- Calibrated probability P(target first) — isotonic regression fitted on held-out folds.
- Expected return range — 20th/80th percentile of realised exit returns among historical setups in the same predicted-probability decile for that horizon.
- Top-3 drivers — SHAP values mapped to human-readable templates.

### 5.4 Validation & promotion
- Walk-forward: expanding training window, 6-month test windows, purging of overlapping labels at boundaries plus an embargo equal to the time barrier.
- Metrics: AUC, Brier score, reliability curve, precision@top-10.
- **Deciding metric:** vectorbt backtest of the actual rules (entry at next open with don't-chase limit, target/stop/time exit, slippage, charges, position sizing) → **CAGR after costs** (primary), max drawdown, Sharpe, hit rate, avg win/loss, turnover and cost drag; compared against every Strategy Arena entrant (§5.7).
- **Promotion gate:** a new model version replaces the current one only if it beats the current version out-of-sample on CAGR after costs within the −25 % drawdown constraint. Whether any ML model's picks are shown as the recommendations is decided by the Arena champion rule (§5.7). Reasons logged in `model_versions`.
- Retraining: monthly (Swing, Positional), quarterly (Long-term). Fixed seeds, data-snapshot date recorded, artefacts versioned on disk.

### 5.5 Nightly generation
1. **Eligibility:** ADTV20 ≥ ₹5 Cr, price ≥ ₹20, sufficient history for the horizon, not ASM/GSM/T2T/SME/suspended, no red-flag veto (§6.1). Thresholds are config.
2. **Score** eligible stocks; keep where calibrated P ≥ threshold (0.55 normal; 0.60 when market mood is risk-off) and EV = P × target − (1 − P) × stop − costs > 0. High-beta stocks penalised in risk-off.
3. **Rank** by EV; top 10 per horizon (max 5 in risk-off); max 3 per sector.
4. **Flags:** results/board meeting within holding window → badge.
5. **Precondition:** if EOD candles are incomplete, generate nothing and show "No recommendations today: market data incomplete".

Each recommendation stores and shows: horizon, stock, reference price (close of t), don't-chase limit (+2 % over reference), target and stop (price and %), exit date, calibrated probability, expected return range, top-3 drivers, sentiment snapshot, risk badge (volatility tercile), market mood at generation, model version, explanation, outcome. **Recommendations are immutable after publication** and scored against their original plan.

### 5.6 Model portfolios & track record
- Applies to our triple-barrier entrants (`ml_swing`, `ml_positional`, `factor_longterm`): equal-weight positions of 10 % of portfolio value, max 10 open positions.
- Each recommendation is bought at next open if within the don't-chase limit and cash is available; otherwise logged `not_taken` with reason.
- In risk-off mood, position size drops to 5 %.
- Two published records per horizon: (a) outcome of **every** recommendation regardless of cash; (b) model portfolio P&L through the trading engine.
- Live and backtested results are always displayed separately.

### 5.7 Strategy Arena (returns-first champion selection)

**Purpose:** find out, on our own data, whether our models beat established strategies — and always recommend whichever strategy wins.

**Strategy interface** — every entrant is a plug-in run through the same data (survivorship-free Bhavcopy universe, adjusted prices), the same cost/slippage model, the same backtester and the same paper-trading engine:

```python
class Strategy(Protocol):
    code: str                      # e.g. "nifty200_mom30"
    horizon: Horizon               # swing | positional | long_term
    rebalance: RebalanceSchedule   # daily | weekly | monthly | semiannual
    def select(self, as_of: date, data: PointInTimeData) -> list[TargetPosition]
    # TargetPosition: instrument_id, weight, target/stop/exit (optional; rebalance
    # strategies exit on removal at next rebalance)
```

**Entrants (v1):**

| Code | Strategy | Horizon slot | Rules (replicated from public methodology) |
|---|---|---|---|
| `nifty50_bh` | Nifty 50 buy & hold | benchmark | Index series |
| `nifty200_mom30` | Nifty200 Momentum 30 replica | Positional | Nifty 200 universe; normalised momentum score from 6 & 12-month returns ÷ volatility; top 30; semi-annual rebalance |
| `midcap150_mom50` | Midcap150 Momentum 50 replica | Positional | Same scoring on Midcap 150 universe; top 50; semi-annual |
| `quality50` | Nifty500 Quality 50 replica | Long-term | ROE, debt/equity, EPS growth variability; top 50; semi-annual (uses lagged fundamentals, see §5.2 caveat) |
| `lowvol50` | Nifty500 Low Volatility 50 replica | Long-term | Lowest 1-year volatility; top 50; quarterly |
| `clenow_momentum` | Clenow "Stocks on the Move" | Positional | Annualised 90-day regression slope × R²; ATR risk-parity sizing; buy only when Nifty 50 > 200-DMA; weekly rebalance |
| `dual_momentum` | Dual momentum (Antonacci-style) | Long-term | Monthly: Nifty 50 vs Midcap 150 vs liquid/gold proxy by 12-month return; hold the winner, cash if absolute momentum negative |
| `mom_regime` | Momentum + market-mood filter | Positional | `nifty200_mom30` selection, scaled to cash in Risk-off mood (§6.2) |
| `ml_swing`, `ml_positional`, `factor_longterm` | Our models (§5.1–5.5) | own slot | As specified |

Index replicas are approximations of published methodologies (not licensed index data); the actual index series is also shown for reference when available.

**Metrics per entrant** (walk-forward out-of-sample periods only, and separately for live paper-trading since launch): CAGR after costs, max drawdown, recovery time, volatility, Sharpe, calendar-year returns, turnover, annual cost drag.

**Champion rule (per horizon slot, re-evaluated after each walk-forward cycle and monthly on live results):**
- **Default view:** champion = highest out-of-sample CAGR after costs among entrants with max drawdown ≤ 25 %.
- **"Max return" toggle:** champion = highest CAGR after costs with no drawdown limit, shown with its worst drawdown and recovery time prominently.
- A challenger replaces the champion only if it leads by ≥ 1 % CAGR over the full out-of-sample window (hysteresis to avoid flip-flopping).
- Once ≥ 12 months of live results exist, live CAGR is weighted equally with backtest CAGR in the rule.

**How the champion drives the product:**
- The Recommendations page for a horizon shows the champion's current picks. For rebalance strategies, "recommendations" are the entries at the latest rebalance (exit = removal at a future rebalance, with an exit date set to the next scheduled rebalance and no fixed target; stop-loss per strategy rules if any). A header names the strategy ("Picks by: Clenow Momentum — champion since Mar 2026").
- Every entrant runs its own live model portfolio (₹10L) through the trading engine.
- The Track record page adds an **Arena leaderboard**: all entrants ranked by CAGR after costs, drawdown column, constraint badge, toggle between default and max-return ranking, equity curves overlaid vs Nifty 50.

**Expectation recorded up front:** momentum-family strategies are the strongest documented Indian edge (index backtests ~18–23 % CAGR with drawdowns from −30 % to −70 %). Swing strategies carry ~4–5 % p.a. cost drag from turnover. It is an acceptable and likely outcome that a published strategy is champion in some slots.

---

## 6. Sentiment

### 6.1 Stock-level news & filings

**Sources** (every 15 min, 07:00–23:00 IST): NSE corporate announcements (official filings, symbol-tagged); Upstox News API; RSS (Moneycontrol, Mint, Business Standard, BusinessLine, Economic Times).

**Pipeline:**
1. Normalise → `news_items` (title, summary, url, published_at UTC, source).
2. Deduplicate: URL hash + rapidfuzz title similarity > 90 within 48 h.
3. Entity linking: per-instrument alias dictionary (symbol, legal name, common names) matched with Aho-Corasick on word boundaries; ambiguous single tokens (e.g. "Reliance", "Tata") require full names. Unmatched items → market-wide bucket (§6.2). Links in `news_instrument_links`.
4. Scoring through a swappable interface:
   ```python
   class SentimentScorer(Protocol):
       name: str
       version: str
       def score(self, items: list[NewsForScoring]) -> list[SentimentScore]
       # SentimentScore: news_id, instrument_id | None, score (-1..1), relevance (0..1),
       #                 confidence (0..1), event_type
   ```
   - `FinBertScorer` (default, free, CPU): score = P(pos) − P(neg).
   - `ClaudeScorer` (optional, off by default): 20 items per request via Batch API with structured outputs → score, relevance, event_type (earnings, order_win, guidance, management_change, regulatory, pledge, rating_change, m_and_a, macro, other), short rationale. Model is config. Est. cost for ~2,000 items/day: ~$40/month (Claude Opus 5) or ~$8/month (Haiku 4.5).
   - Scores keyed by scorer name + version.
5. Daily per-stock aggregates: relevance × confidence weighted sentiment (1 d, 7 d, 2-day half-life), news-count z-score vs 90-day baseline, red-flag events.

**Red-flag vetoes (active from M5, config-driven):** exclude from recommendations for 30 days after auditor resignation, SEBI/exchange enforcement order, promoter pledge increase, credit rating downgrade, CEO/CFO resignation.

**Evaluation:**
- Scorer selection: information coefficient (rank correlation) between each scorer's daily sentiment and next-5-session return on the same items. `ClaudeScorer` is enabled only if clearly better than FinBERT.
- Feature adoption: after ≥ 6 months of history, Swing walk-forward backtest with vs without sentiment features; adopt only through the §5.4 promotion gate.
- Sanity set: ~200 hand-labelled headlines used as a regression test for scorers.

### 6.2 Market & sector mood

**Components** (daily, most with 10+ years of free history):

| Component | Source |
|---|---|
| India VIX level and 5-day change | NSE / yfinance |
| FII and DII net cash-market flows (1 d, 5 d sums) | NSE daily reports; NSDL for history |
| Breadth: advance/decline ratio, % above 50/200-DMA, new 52-week highs minus lows | Computed from Bhavcopy |
| Nifty put-call ratio (open interest) | NSE F&O bhavcopy |
| Nifty 50 vs 200-DMA | Computed |
| Global cues: S&P 500, Nasdaq prior-day return; USD/INR, Brent, US 10Y 5-day change | yfinance |
| Macro news sentiment (market-wide bucket from §6.1) | From M5 onward |
| Event calendar: RBI MPC, Union Budget, FOMC, election results, monthly F&O expiry | Config file + NSE |

**Market Mood Score (0–100, fear → greed):** each component converted to a rolling 3-year percentile, then combined with weights fitted in the walk-forward backtest (not hand-picked). Regime labels: Risk-off (< 35), Neutral (35–65), Risk-on (> 65). Stored in `market_mood_daily` with component breakdown.

**Sector mood:** per-sector relative strength of the sector index vs Nifty (21/63 d) and, from M5, sector-aggregated news sentiment.

**Usage:**
1. Dashboard card with score, regime and top contributing components.
2. Features for Swing/Positional models (§5.2), so calibrated probabilities already reflect market conditions.
3. Regime rules (§5.5, §5.6): stricter threshold, fewer picks, smaller model-portfolio positions, high-beta penalty in risk-off; banner explains why.
4. Directional effects are learned, not assumed. For Long-term, "extreme fear as a buying opportunity" is tested as a hypothesis in the backtest and adopted only if supported.

### 6.3 AI explanations
- For each published recommendation (≤ 30 per night): SQL retrieves recommendation numbers, top SHAP drivers with values, sector and market mood, last 5 linked headlines with scores, recent NSE filings, fundamentals snapshot (~1.5 k tokens).
- LLM returns structured output: 2–3 sentence summary, supporting points, risks, "what would invalidate this idea". Prompt restricts to provided facts; no new predictions.
- **Hallucination guard:** every number/percentage in the output must appear in the context; otherwise discard.
- **Template fallback** (also used when no API key): "Recommended because: …" built from SHAP drivers.
- Generated once, stored on the recommendation. Est. cost ~$10/month on Claude Opus 5.

---

## 7. Data model (core tables)

| Table | Key columns |
|---|---|
| `users` | id, email, password_hash, created_at |
| `instruments` | id, isin (unique), symbol, name, upstox_key, series, tick_size, sector, industry, is_suspended, surveillance_flags, is_sme, is_t2t, eligible_for_recs, updated_at |
| `instrument_aliases` | instrument_id, alias, is_ambiguous |
| `candles_daily` (hypertable) | instrument_id, date, open, high, low, close, volume, delivery_qty, source |
| `candles_1m` (hypertable) | instrument_id, ts, open, high, low, close, volume, source |
| `corporate_actions` | id, instrument_id, ex_date, type, ratio_from, ratio_to, amount, applied_at |
| `market_calendar` | date, is_trading, open_time, close_time, session_note |
| `market_series_daily` | series_code (NIFTY50, INDIAVIX, FII_NET, DII_NET, PCR_NIFTY, SPX, …), date, value, source |
| `market_mood_daily` | date, score, regime, components (jsonb), weights_version |
| `quarantined_rows` | id, source, payload (jsonb), reason, created_at |
| `portfolios` | id, user_id (nullable for model), kind (user/model), strategy_code (model only), name, starting_capital, status (active/archived), created_at |
| `strategies` | code, name, horizon, rebalance, description, is_ml, enabled |
| `strategy_backtests` | id, strategy_code, run_at, data_snapshot_date, oos_start, oos_end, cagr, max_drawdown, recovery_days, volatility, sharpe, turnover, cost_drag, calendar_returns (jsonb), equity_curve_ref |
| `strategy_champions` | horizon, ranking (default/max_return), strategy_code, since, decided_at, rationale |
| `cash_ledger` | id, portfolio_id, amount, type, ref_type, ref_id, created_at |
| `orders` | id, portfolio_id, instrument_id, side, type, qty, limit_price, validity, status, trigger_reason, exit_plan_id, recommendation_id, rejection_reason, placed_at, expires_at |
| `fills` | id, order_id, qty, price, charges (jsonb), charges_total, data_quality (live/delayed/reconciled), filled_at |
| `holdings` | id, portfolio_id, instrument_id, qty, avg_cost, opened_at (unique portfolio_id + instrument_id) |
| `exit_plans` | id, holding_id (unique), stop_loss, target, exit_date, recommendation_id, updated_at |
| `charge_rates` | id, effective_from, rates (jsonb) |
| `portfolio_snapshots` | portfolio_id, date, total_value, cash, invested, realised_pnl, unrealised_pnl |
| `watchlist_items` | user_id, instrument_id |
| `fundamentals_snapshots` | instrument_id, date, metrics (jsonb), source |
| `news_items` | id, source, url, url_hash (unique), title, summary, published_at |
| `news_instrument_links` | news_id, instrument_id, match_alias |
| `sentiment_scores` | news_id, instrument_id (nullable), scorer, scorer_version, score, relevance, confidence, event_type |
| `red_flag_events` | id, instrument_id, event_type, event_date, source_ref |
| `model_versions` | id, horizon, trained_at, data_snapshot_date, params (jsonb), metrics (jsonb), backtest (jsonb), promoted, promotion_note, artefact_path |
| `recommendations` | id, strategy_code, horizon, instrument_id, target_weight, trade_date, reference_price, dont_chase_price, target_price, target_pct, stop_price, stop_pct, exit_date, probability, return_p20, return_p80, drivers (jsonb), sentiment_snapshot (jsonb), mood_score, risk_badge, model_version_id, explanation (jsonb), explanation_source (llm/template), outcome (open/target/stop/time/not_taken), outcome_return, closed_at |
| `job_runs` | id, job_name, trading_date, status, attempts, started_at, finished_at, error |

---

## 8. UI & API

### 8.1 Screens (layout choices confirmed via mockups)
- **App shell:** left sidebar (Dashboard, Recommendations, Portfolio, Orders, Watchlist, Track record, System status), global stock search, portfolio switcher, data status badge. Sidebar becomes bottom tab bar on mobile.
- **Dashboard:** portfolio value, today's P&L, cash, vs Nifty 50; equity curve vs Nifty; Market Mood card; today's top picks; open positions with exit plans.
- **Recommendations:** horizon tabs; market regime banner; live track-record KPIs; ranked table (stock, sector, reference price, target %, stop %, exit date, probability bar, risk, result-date badge). Row click opens a detail panel: target/stop/exit, calibrated probability with historical hit rate, return range bar, top reasons, sentiment snapshot, don't-chase limit, **Follow this recommendation** and **Watch**, disclaimer.
- **Stock page + order ticket (single panel):** chart with timeframes and target/stop lines that follow ticket inputs; day range, circuit band, ADTV, current holding, active recommendation. Ticket: buy/sell, market/limit, qty with "use 10 %" helper, validity, exit plan (target, stop, exit date), estimated price with slippage, charges breakdown, total required vs available cash, rupee loss-if-stop / gain-if-target, market-closed note.
- **Track record:** horizon tabs; Live / Backtest toggle; period selector; hit rate, avg win/loss, model portfolio vs Nifty, max drawdown, outcome counts; equity curve vs Nifty; calibration chart; table of every recommendation with outcome, return, days held, model-portfolio taken/not-taken reason; CSV export. **Arena leaderboard** tab: all entrants ranked by CAGR after costs with max drawdown, recovery time, cost drag, constraint badge, current champion marker, Default / Max-return ranking toggle, overlaid equity curves vs Nifty 50.
- **Recommendations header:** names the champion strategy for the selected horizon and ranking ("Picks by: … — champion since …"); a toggle switches to the max-return champion's picks.
- **Portfolio:** holdings with inline-editable exit plans and days left; closed trades with realised P&L and charges; equity curve; reset.
- **Orders:** open/filled/cancelled/rejected, filter by trigger reason, cancel pending, delayed/reconciled markers.
- **Watchlist:** live prices, day change, badge when recommended.
- **System status:** source health, last EOD run, streamer state, job runs, model versions, quarantined rows, token expiry.
- **Auth:** sign-up, login.

### 8.2 API (`/api/v1`, JSON, OpenAPI → generated TypeScript types)
- `POST auth/signup`, `POST auth/login`, `POST auth/logout`, `GET auth/me`
- `GET instruments?search=`, `GET instruments/{id}`, `GET instruments/{id}/candles?interval=&from=&to=`
- `GET/POST portfolios`, `GET portfolios/{id}`, `GET portfolios/{id}/holdings|orders|fills|snapshots`, `POST portfolios/{id}/reset`
- `POST orders`, `POST orders/{id}/cancel`, `PUT holdings/{id}/exit-plan`
- `GET recommendations?horizon=&date=&ranking=default|max_return`, `GET recommendations/{id}`, `GET track-record?horizon=&mode=live|backtest&period=`
- `GET arena?horizon=&ranking=default|max_return&mode=live|backtest`, `GET arena/strategies/{code}`
- `GET market/mood?date=`
- `GET/POST/DELETE watchlist`
- `GET system/status`
- `WS /ws`: client messages `subscribe` / `unsubscribe` (instrument ids); server events `tick`, `order_update`, `fill`, `trigger_fired`, `data_status`.

---

## 9. Error handling, security, testing

### 9.1 Error handling
| Failure | Behaviour |
|---|---|
| Data source failure | Circuit breaker → fallback; status badge changes |
| EOD candles incomplete | No recommendations that day; banner |
| Sentiment / mood job failure | Recommendations generated without that input; flagged on each recommendation |
| LLM failure / guard rejection | Template explanation |
| Job crash | Celery retry with backoff; idempotent re-runs; `job_runs` record |
| Streamer crash | Container restart; trigger reconciliation on start |
| Domain rule violation | 4xx with specific message (e.g. insufficient cash with amounts) |
| Unexpected server error | 500 with request id; transaction rolled back |
| Frontend | Query retries, error boundaries, WebSocket auto-reconnect, stale badge |

### 9.2 Security
- argon2id password hashing; httpOnly, SameSite=Lax session cookie; CSRF token on mutating requests; login rate limiting (Redis).
- Ownership check on every portfolio/order/holding/watchlist route.
- Upstox token and API keys only in server env; never sent to the browser; `.env.example` documents keys.
- Pydantic validation on all inputs; structured JSON logs with request ids.

### 9.3 Testing
| Layer | Scope |
|---|---|
| Unit | Charges (golden values from a broker calculator), slippage, trigger rules, tick/circuit validation, corporate-action maths, triple-barrier labels on synthetic series, mood percentile/combination |
| Property-based | Hypothesis-generated price paths (gaps through stop/target, both in one candle, multi-day circuit locks, holiday exit dates, bonus with pending order, dividends, cash short by charges, manual sell racing trigger, streamer outage + reconciliation) against §4.7 invariants |
| No-lookahead | Features and mood computed on data truncated at t equal those computed on full data at t |
| Integration | testcontainers (Postgres + TimescaleDB, Redis); httpx API tests; Celery tasks in eager mode |
| Adapter contracts | Recorded Upstox / NSE / yfinance fixtures offline; `pytest -m live` opt-in smoke tests |
| Clock | Fake `Clock` for sessions, 15:20 exits, holidays, special sessions |
| Replay E2E | `ReplaySource` drives the real streamer at 100× speed |
| ML | Fixed seeds; backtest regression on a small fixed dataset with metric tolerances; calibration check |
| Frontend | Vitest + React Testing Library (ticket maths, forms); Playwright: login → follow recommendation → fill via replay → stop-loss fires → portfolio and track record update |
| Gate | `make check` = ruff + mypy --strict + pytest + vitest + playwright; ≥ 90 % line coverage on `trading` and `market_data` domain logic |

---

## 10. Delivery milestones

Each milestone gets its own implementation plan and ends with working, tested software.

| # | Milestone | Scope | Outcome |
|---|---|---|---|
| M0 | Foundations | Repo layout, Docker Compose, config, `Clock`, market calendar, auth, app shell, `make check` | Log in to an empty app |
| M1 | Market data | Instruments, 10-year Bhavcopy backfill, EOD job, Upstox adapter, fallbacks + router, corporate actions, market series (indices, VIX, FII/DII, PCR, global), `ReplaySource`, system status page, stock search + charts | Search any NSE stock, view charts |
| M2 | Paper trading | Orders, fills, charges, exit plans, streamer + triggers + reconciliation, ledger, snapshots, WebSocket, Dashboard, Stock page + ticket, Portfolio, Orders, Watchlist | Fully working practice trading app |
| M3 | Strategy Arena + market mood | `Strategy` interface, point-in-time data access, shared backtester with costs, published-strategy entrants (§5.7), Market Mood Score, champion rule, entrant model portfolios, nightly/rebalance recommendation generation, Recommendations page, Track record + Arena leaderboard, mood card | Returns-ranked recommendations from the best published strategy, with honest track record |
| M4 | ML models | Features, triple-barrier labels, Swing/Positional LightGBM, Long-term factor score, walk-forward + calibration, promotion gate, ML entrants join the Arena | Find out whether our models beat the champions |
| M5 | Sentiment | News ingestion, dedupe, entity linking, FinBERT, red-flag vetoes, macro news into mood, scorer IC evaluation, optional ClaudeScorer | Sentiment on recommendations, risk vetoes |
| M6 | AI explanations | Context retrieval, structured LLM output, hallucination guard, template fallback | "Why this stock?" in plain English |
| Later | — | Sentiment as model features (≥ 6 months data), point-in-time fundamentals, next-day horizon, public mode (delayed data switch, disclaimers, licensed feed) | — |

### Implementation-time verifications (done at the start of the relevant milestone)
- M1: current Upstox Analytics Token scope and WebSocket V3 limits; NSE archive URLs and formats (Bhavcopy, F&O bhavcopy, FII/DII, ASM/GSM); FII/DII history availability.
- M2: current NSE delivery charge rates; tick-size rules.
- M3: Upstox fundamentals API coverage and fields; NSE index methodology documents for replicated strategies; FII/DII and PCR history depth.
- M5: availability of listed RSS feeds and Upstox News API fields.

---

## 11. Expectations (feasibility)

- Building the platform is feasible; paper trading and data layers are standard engineering.
- Established Indian factor strategies set a high bar: momentum index backtests report ~18–23 % CAGR (vs ~14 % long-run Nifty 50) but with drawdowns from −30 % to −70 % and multi-year recoveries; much of that history predates index launch and excludes costs. The Arena exists to measure all of this on identical terms.
- Recommendation edge from custom models is modest and uneven: next-day prediction is near coin-flip; 1–6-month momentum/quality effects are the most promising (hit rates in the ~55–60 % range with favourable win/loss are a realistic goal, with drawdown periods); long-term is a fundamentals/factor game competing with index funds.
- Market mood is expected to add most value through avoiding bad periods and sizing, less through stock selection.
- The system is built to measure honestly whether it works (calibration, live vs backtest separation, full outcome history) rather than to promise returns.
