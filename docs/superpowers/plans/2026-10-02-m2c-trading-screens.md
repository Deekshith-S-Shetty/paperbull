# M2c — The Paper-Trading Screens Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make the trading engine visible and usable — place an order from a stock page, see holdings and P&L, work a blotter, keep a watchlist — so the thing you can already do through curl you can now do in a browser.

**Architecture:** The engine and its nine endpoints shipped in M2a; almost all of this milestone is React. Two backend additions are unavoidable and both exist to stop the UI from reinventing money: a `POST /orders/preview` endpoint that returns the same estimated price, charge breakdown and cash requirement the fill will use (extracted from `place_order` so the two cannot drift), and a watchlist table with CRUD routes, which the spec requires and M2a never built. On the client, a portfolio context supplies the selected portfolio to every screen, TanStack Query owns server state, and the existing `useLiveTicks` socket hook supplies live prices to the holdings and watchlist tables.

**Tech Stack:** React 19, Vite, TypeScript 7 (strict), TanStack Query 5, Tailwind 4, lightweight-charts, Vitest + React Testing Library, Playwright. Backend: Python 3.12, FastAPI, SQLAlchemy 2 async, Alembic, Postgres. Types are generated into `frontend/src/api/schema.ts` by `make api-types` — never hand-edited.

**Spec:** `docs/superpowers/specs/2026-09-14-paperbull-design.md` (§8.1 Screens, §8.2 API, §4.5 Portfolio accounting)

**Predecessors:** `docs/superpowers/plans/2026-09-28-m2a-trading-core.md` built the engine. Read `docs/superpowers/notes/2026-09-29-m2a-deferred.md` before starting — several things this plan deliberately does *not* do are recorded there with reasons, and `docs/superpowers/notes/2026-10-01-m2a-rulings.md` explains why the engine behaves as it does.

## Global Constraints

- Money and quantities cross the wire as **JSON strings**, never numbers — the backend serialises `Decimal` to string precisely so precision is not lost. Never `JSON.parse` a money value into arithmetic you then store or send back; format from the string, and compute only values that are purely for display.
- Quantities carry 8 decimals (`NUMERIC(18,8)`), prices 4 (`NUMERIC(14,4)`), money 2. The API already quantizes each to its column's scale, so the same order renders identically from every endpoint — do not re-round on the client.
- A missing price is not a zero price. `last_price`, `market_value` and `unrealised_pnl` are `null` together when no price is known; render an em dash, never ₹0.00.
- Live data status must stay honest: a price is only labelled live while a real-time stream is delivering it. `HoldingOut.data_quality` and `QuoteOut.mode` carry the truth — surface it, never assume live.
- **An order that cannot fill now stays `pending` and nothing in this milestone fills it.** Session-open fills and triggers are M2b. Every screen that shows a pending order must make that state legible rather than implying it is about to execute.
- The Upstox token lives only in server environment variables — never request it, never render it. The expiry banner already in `AppShell` uses `upstox_token_days_left`, which is not a secret.
- Every mutating request needs the CSRF header; `apiFetch` adds it automatically from the token `AuthContext` stores. Use `apiFetch`, never bare `fetch`.
- TypeScript strict: no `any`, no non-null assertions on API data. Derive types from `components["schemas"][…]` in `src/api/types.ts`; never redeclare a server shape by hand.
- Accessibility is part of done: every interactive control has an accessible name, tables use real `<th scope>`, errors use `role="alert"`, and the test queries are `getByRole`/`getByLabelText` rather than class selectors.
- Comments explain *why*. Test names read as sentences about behaviour.
- The gate is `make check` from the repo root: ruff, `mypy --strict`, pytest with ≥90 % coverage on `paperbull.trading` and `paperbull.market_data`, `tsc --noEmit`, Vitest, Playwright. **Stop any containerised API before running it** — Playwright starts its own server on port 8000.

## Deliberately out of scope

Named here so no task tries to build them and no reviewer reports them missing:

- **Exit plans** (target, stop, exit date) and the "rupee loss-if-stop / gain-if-target" readout in the ticket. The engine has no exit-plan storage or trigger evaluation until M2b, and a UI that collects a stop which nothing enforces would be a lie.
- **Equity curve and "vs Nifty 50"** on the Dashboard and Portfolio screens. Both need `portfolio_snapshots`, which M2b adds; there is no endpoint and no table today.
- **Recommendations and Track record screens**, and the ticket's "active recommendation" panel — these need the recommendation engine (§5), i.e. M3. Their routes stay `ComingSoonPage`.
- **Circuit-band display** in the ticket. No source we ingest carries circuit data (see the deferred note).
- **Filter-by-trigger-reason** on the Orders screen, and the `order_update` / `fill` WebSocket events. Both are M2b; this milestone refetches after a mutation instead.
- **Cumulative-charges-per-portfolio** figure. Derivable from the ledger but no endpoint exposes it (recorded in the deferred note); Task 11 adds it to the note's follow-ups rather than inventing an endpoint here.

---

## File Structure

**Backend — two additions, both to stop the UI reinventing money:**

- `backend/src/paperbull/trading/quoting.py` *(new)* — `quote_order(...)`, the single calculation of "what would this order cost": reference price, slippage, tick alignment, charge breakdown, cash required, the validation warnings. Extracted from `place_order`, which then calls it, so the preview and the fill can never disagree. This is the whole reason the endpoint is worth having.
- `backend/src/paperbull/trading/routes.py` *(modify)* — `POST /orders/preview`.
- `backend/src/paperbull/trading/watchlist.py` *(new)* — watchlist repository.
- `backend/src/paperbull/trading/models.py` *(modify)* — `WatchlistEntry`.
- `backend/alembic/versions/0015_watchlist.py` *(new)*.
- `backend/src/paperbull/market_data/last_known.py` *(new, Task 15)* — the batched last-known-price resolver, so a screen shows a price when the market is closed. See Task 15, which is **executed after Task 4 and before Task 5** because every price-showing frontend task consumes it.

**Frontend:**

- `frontend/src/lib/money.ts` *(new)* — formatting for Decimal strings. Every screen uses it; nothing else formats money.
- `frontend/src/api/trading.ts` *(new)* — the trading client, mirroring `api/marketData.ts`.
- `frontend/src/portfolio/PortfolioContext.tsx` *(new)* — the selected portfolio, persisted per browser, plus `usePortfolio()`.
- `frontend/src/components/PortfolioSwitcher.tsx` *(new)* — the shell's portfolio picker.
- `frontend/src/components/HoldingsTable.tsx` *(new)* — shared by Portfolio and Dashboard.
- `frontend/src/components/OrdersTable.tsx` *(new)* — shared by Orders and Dashboard.
- `frontend/src/components/OrderTicket.tsx` *(new)* — the order form, lives on the stock page.
- `frontend/src/pages/PortfolioPage.tsx`, `OrdersPage.tsx`, `WatchlistPage.tsx` *(new)*.
- `frontend/src/pages/DashboardPage.tsx` *(modify)* — replace the placeholder text with real figures.
- `frontend/src/pages/StockPage.tsx` *(modify)* — mount the ticket.
- `frontend/src/layout/AppShell.tsx` *(modify)* — mount the switcher.
- `frontend/src/App.tsx` *(modify)* — swap three `ComingSoonPage` routes for the real pages.
- `frontend/e2e/trading.spec.ts` *(new)* — the round trip through a browser.

Each screen is a thin page that composes a table component; the tables are shared because the Dashboard shows abbreviated versions of the same data, and a second implementation would drift.

---

## Task 1: Money formatting for Decimal strings

**Files:**
- Create: `frontend/src/lib/money.ts`, `frontend/src/lib/money.test.ts`

**Interfaces:**
- Consumes: nothing.
- Produces:
  - `formatMoney(value: string | null): string` — `"1234.5"` → `"₹1,234.50"`, `null` → `"—"`.
  - `formatQty(value: string | null): string` — `"10.00000000"` → `"10"`, `"0.50000000"` → `"0.5"`, `null` → `"—"`.
  - `formatPrice(value: string | null): string` — `"1250.6500"` → `"₹1,250.65"`.
  - `formatSignedMoney(value: string | null): { text: string; direction: "up" | "down" | "flat" }` — `"-3.90"` → `{ text: "−₹3.90", direction: "down" }`.
  - `formatPct(value: string | null): { text: string; direction: "up" | "down" | "flat" }` — `"-0.88"` → `{ text: "−0.88%", direction: "down" }`.
  - `DASH = "—"`.

Why a new module rather than extending `lib/format.ts`: `formatInr` takes a `number` and the existing callers pass numbers parsed from candle data. Everything in this milestone arrives as a Decimal string, and the point of these helpers is that the string is the source of truth. Keep `formatInr` for the chart code; do not change it.

- [ ] **Step 1: Write the failing tests**

`frontend/src/lib/money.test.ts`:
```ts
import { describe, expect, it } from "vitest";
import { DASH, formatMoney, formatPct, formatPrice, formatQty, formatSignedMoney } from "./money";

describe("formatMoney", () => {
  it("renders a decimal string as rupees with two places", () => {
    expect(formatMoney("1234.5")).toBe("₹1,234.50");
    expect(formatMoney("1000000.00")).toBe("₹10,00,000.00");
  });

  it("renders a missing value as a dash, never as zero", () => {
    expect(formatMoney(null)).toBe(DASH);
  });

  it("keeps paise exactly as sent rather than re-rounding", () => {
    expect(formatMoney("148.43")).toBe("₹148.43");
    expect(formatMoney("125838.84")).toBe("₹1,25,838.84");
  });
});

describe("formatQty", () => {
  it("drops the trailing zeros the eight-decimal column carries", () => {
    expect(formatQty("10.00000000")).toBe("10");
    expect(formatQty("0.50000000")).toBe("0.5");
  });

  it("renders a missing quantity as a dash", () => {
    expect(formatQty(null)).toBe(DASH);
  });
});

describe("formatPrice", () => {
  it("renders a four-decimal price to paise", () => {
    expect(formatPrice("1250.6500")).toBe("₹1,250.65");
  });
});

describe("formatSignedMoney", () => {
  it("marks a loss down and uses a real minus sign", () => {
    expect(formatSignedMoney("-3.90")).toEqual({ text: "−₹3.90", direction: "down" });
  });

  it("marks a gain up with an explicit plus", () => {
    expect(formatSignedMoney("4849.80")).toEqual({ text: "+₹4,849.80", direction: "up" });
  });

  it("treats exact zero as flat with no sign", () => {
    expect(formatSignedMoney("0.00")).toEqual({ text: "₹0.00", direction: "flat" });
  });

  it("renders a missing value as a flat dash", () => {
    expect(formatSignedMoney(null)).toEqual({ text: DASH, direction: "flat" });
  });
});

describe("formatPct", () => {
  it("signs and suffixes a percentage", () => {
    expect(formatPct("-0.88")).toEqual({ text: "−0.88%", direction: "down" });
    expect(formatPct("7.19")).toEqual({ text: "+7.19%", direction: "up" });
  });
});
```

- [ ] **Step 2: Run to verify failure**

Run: `cd frontend && npx vitest run src/lib/money.test.ts`
Expected: FAIL — `./money` does not exist.

- [ ] **Step 3: Implement**

`frontend/src/lib/money.ts`:
```ts
// Money and quantities arrive from the API as Decimal strings so no precision
// is lost in transit. These helpers format *from the string*: a value is parsed
// only to decide a sign or to group digits, never to be stored or sent back.
// Anything that needs arithmetic on money belongs on the server, where the
// Decimal type and the charge rates live.

export const DASH = "—";
const MINUS = "−"; // U+2212, not a hyphen: it aligns with digits

const groups = new Intl.NumberFormat("en-IN", {
  minimumFractionDigits: 2,
  maximumFractionDigits: 2,
});

type Signed = { text: string; direction: "up" | "down" | "flat" };

function sign(value: string): "up" | "down" | "flat" {
  if (value.startsWith("-")) return Number(value) === 0 ? "flat" : "down";
  return Number(value) === 0 ? "flat" : "up";
}

export function formatMoney(value: string | null): string {
  if (value === null) return DASH;
  return `₹${groups.format(Number(value))}`;
}

export function formatPrice(value: string | null): string {
  return formatMoney(value);
}

export function formatQty(value: string | null): string {
  if (value === null) return DASH;
  // The column is NUMERIC(18,8), so whole shares arrive as "10.00000000".
  // Strip only trailing zeros after a decimal point, never significant ones.
  return value.includes(".") ? value.replace(/\.?0+$/, "") : value;
}

export function formatSignedMoney(value: string | null): Signed {
  if (value === null) return { text: DASH, direction: "flat" };
  const direction = sign(value);
  const magnitude = `₹${groups.format(Math.abs(Number(value)))}`;
  if (direction === "flat") return { text: magnitude, direction };
  return { text: `${direction === "down" ? MINUS : "+"}${magnitude}`, direction };
}

export function formatPct(value: string | null): Signed {
  if (value === null) return { text: DASH, direction: "flat" };
  const direction = sign(value);
  const magnitude = `${Math.abs(Number(value)).toFixed(2)}%`;
  if (direction === "flat") return { text: magnitude, direction };
  return { text: `${direction === "down" ? MINUS : "+"}${magnitude}`, direction };
}
```

- [ ] **Step 4: Run the tests**

Run: `cd frontend && npx vitest run src/lib/money.test.ts && npx tsc --noEmit`
Expected: PASS, and no type errors.

- [ ] **Step 5: Commit**

```bash
git add frontend/src/lib/money.ts frontend/src/lib/money.test.ts
git commit -m "feat(web): format money and quantities from their Decimal strings"
```

---

## Task 2: `quote_order` — one calculation shared by the preview and the fill

**Files:**
- Create: `backend/src/paperbull/trading/quoting.py`, `backend/tests/trading/test_quoting.py`
- Modify: `backend/src/paperbull/trading/orders.py`

**Interfaces:**
- Consumes: `reference_quote`, `slippage_fraction`, `apply_slippage` (`trading/pricing.py`); `charge_breakdown`, `rates_for`; `cash_required`, `validate`, `OrderContext`, `OrderRequest`; `holding_qty`; `ledger.balance`; `dp_charge_applies` (`trading/fills.py`); `average_daily_traded`.
- Produces `paperbull.trading.quoting`:
  - `@dataclass(frozen=True) class OrderQuote:` with `reference_price: Decimal`, `estimated_price: Decimal`, `worst_case_price: Decimal`, `slippage_fraction: Decimal`, `charges: ChargeBreakdown`, `cash_required: Decimal`, `available_cash: Decimal`, `holding_qty: Decimal`, `data_quality: str`, `market_open: bool`, `fills_now: bool`, `warnings: list[str]`, `rates: ChargeRates`
  - `async def quote_order(session, clock, store, *, portfolio, instrument, request, sessions) -> OrderQuote` — raises `OrderRejected` exactly as placement does.

**Why this task exists.** The ticket must show the charge breakdown and the cash requirement *before* the order is placed. The only honest way to do that is to run the same code the fill runs. If the preview were computed in TypeScript it would duplicate seven charge components, a slippage formula, a tick alignment rule and a 0.5 % buffer — and the first time a rate row changed, the screen would quietly lie about what a trade costs. So the calculation moves into one function that both the preview endpoint and `place_order` call.

This is a refactor with no behaviour change. `place_order` keeps its locking, its order row, its reservation and its commit; it loses only the arithmetic, which it now gets from `quote_order`.

- [ ] **Step 1: Write the failing tests**

`backend/tests/trading/test_quoting.py`:
```python
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from paperbull.market_data.calendar.domain import TradingCalendar
from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.live.store import Quote, TickStore
from paperbull.market_data.sessions import NseSessions
from paperbull.platform.clock import FakeClock
from paperbull.trading.enums import DataQuality, OrderSide, OrderType, Validity
from paperbull.trading.errors import OrderRejected
from paperbull.trading.quoting import quote_order
from paperbull.trading.validation import OrderRequest

from .test_ledger import make_portfolio
from .test_schema import make_instrument

OPEN = datetime(2026, 9, 28, 5, 0, tzinfo=UTC)  # Monday 10:30 IST
CLOSED = datetime(2026, 9, 28, 13, 0, tzinfo=UTC)  # Monday 18:30 IST


def sessions() -> NseSessions:
    return NseSessions(TradingCalendar([]))


async def seed(db_session, store, inst, price="1250.00", mode="live") -> None:
    await store.publish(
        [
            Quote(
                instrument_id=inst.id,
                last_price=Decimal(price),
                close_price=Decimal(price),
                volume=None,
                ts=OPEN,
                source="upstox_ws",
                mode=mode,
            )
        ]
    )
    db_session.add(
        CandleDaily(
            instrument_id=inst.id,
            trade_date=date(2026, 9, 25),
            open=Decimal(price),
            high=Decimal(price),
            low=Decimal(price),
            close=Decimal(price),
            prev_close=Decimal(price),
            volume=1_000_000,
            turnover=Decimal("1250000000"),
            source="nse_bhavcopy",
        )
    )
    await db_session.flush()


def market_buy(inst, qty="100") -> OrderRequest:
    return OrderRequest(
        instrument_id=inst.id,
        side=OrderSide.BUY,
        type=OrderType.MARKET,
        qty=Decimal(qty),
        limit_price=None,
        validity=Validity.DAY,
    )


async def test_a_market_buy_quote_matches_the_figures_a_fill_would_book(
    db_session, redis_client
) -> None:
    clock = FakeClock(OPEN)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await seed(db_session, store, inst)

    quote = await quote_order(
        db_session,
        clock,
        store,
        portfolio=portfolio,
        instrument=inst,
        request=market_buy(inst),
        sessions=sessions(),
    )

    # The same arithmetic Task 9 of M2a pinned: fraction 0.000510 on a ₹125,000
    # order against ₹125cr ADTV, 1250 × 1.000510 = 1250.6375, up to the 5-paise
    # tick = 1250.65. Turnover 125,065.00 → charges 148.51.
    assert quote.reference_price == Decimal("1250.0000")
    assert quote.estimated_price == Decimal("1250.6500")
    assert quote.charges.total == Decimal("148.51")
    assert quote.cash_required == Decimal("125838.84")
    assert quote.available_cash == Decimal("1000000.00")
    assert quote.data_quality == DataQuality.LIVE
    assert quote.market_open is True
    assert quote.fills_now is True
    assert quote.warnings == []


async def test_a_quote_while_closed_says_so_and_will_not_fill_now(db_session, redis_client) -> None:
    clock = FakeClock(CLOSED)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await seed(db_session, store, inst)

    quote = await quote_order(
        db_session,
        clock,
        store,
        portfolio=portfolio,
        instrument=inst,
        request=market_buy(inst),
        sessions=sessions(),
    )

    assert quote.market_open is False
    assert quote.fills_now is False
    assert any("closed" in w.lower() for w in quote.warnings)


async def test_a_limit_buy_quote_prices_against_its_own_limit(db_session, redis_client) -> None:
    clock = FakeClock(OPEN)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await seed(db_session, store, inst)

    quote = await quote_order(
        db_session,
        clock,
        store,
        portfolio=portfolio,
        instrument=inst,
        request=OrderRequest(
            instrument_id=inst.id,
            side=OrderSide.BUY,
            type=OrderType.LIMIT,
            qty=Decimal("10"),
            limit_price=Decimal("1200.00"),
            validity=Validity.DAY,
        ),
        sessions=sessions(),
    )

    # A pending limit buy can never pay more than its limit, so that is what it
    # must reserve against -- the figure M2a's Task 9 fix established.
    assert quote.worst_case_price == Decimal("1200.00")
    assert quote.cash_required == Decimal("12074.25")
    assert quote.fills_now is False


async def test_a_quote_reports_a_delayed_price_as_delayed(db_session, redis_client) -> None:
    clock = FakeClock(OPEN)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await seed(db_session, store, inst, mode="delayed")

    quote = await quote_order(
        db_session,
        clock,
        store,
        portfolio=portfolio,
        instrument=inst,
        request=market_buy(inst),
        sessions=sessions(),
    )
    assert quote.data_quality == DataQuality.DELAYED


async def test_quoting_an_unaffordable_order_still_rejects(db_session, redis_client) -> None:
    clock = FakeClock(OPEN)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await seed(db_session, store, inst)

    with pytest.raises(OrderRejected, match="cash"):
        await quote_order(
            db_session,
            clock,
            store,
            portfolio=portfolio,
            instrument=inst,
            request=market_buy(inst, "100000"),
            sessions=sessions(),
        )


async def test_an_instrument_with_no_price_cannot_be_quoted(db_session, redis_client) -> None:
    clock = FakeClock(OPEN)
    portfolio = await make_portfolio(db_session)
    ghost = await make_instrument(db_session, symbol="GHOST", isin="INE777Z01011")
    store = TickStore(redis_client, clock)

    with pytest.raises(OrderRejected, match="price"):
        await quote_order(
            db_session,
            clock,
            store,
            portfolio=portfolio,
            instrument=ghost,
            request=market_buy(ghost),
            sessions=sessions(),
        )
```

- [ ] **Step 2: Run to verify failure**

Run: `cd backend && uv run pytest tests/trading/test_quoting.py -v`
Expected: FAIL — `paperbull.trading.quoting` does not exist.

- [ ] **Step 3: Implement `quote_order`**

`backend/src/paperbull/trading/quoting.py`:
```python
"""What an order would cost, computed once and used twice.

The order ticket has to show an estimated price, a charge breakdown and a cash
requirement before anything is placed. Computing that on the client would mean a
second implementation of seven charge components, the slippage formula, tick
alignment and the 0.5% buffer -- and the first rate change would make the screen
lie about what a trade costs. So the arithmetic lives here, and both
`POST /orders/preview` and `place_order` call it.

This function reads and validates; it writes nothing and takes no locks. The
caller that intends to *place* the order takes the portfolio lock first and
passes the locked portfolio in, so a quote used for a placement is computed
under the same lock as the placement.
"""

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.candles.queries import average_daily_traded
from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.live.store import TickStore
from paperbull.market_data.sessions import MarketSessions
from paperbull.platform.clock import IST, Clock
from paperbull.trading import fills as fills_module
from paperbull.trading import holdings as holdings_module
from paperbull.trading import ledger
from paperbull.trading.charge_repository import rates_for
from paperbull.trading.charges import ChargeBreakdown, ChargeRates, charge_breakdown
from paperbull.trading.enums import OrderSide, OrderType
from paperbull.trading.errors import OrderRejected
from paperbull.trading.models import Portfolio
from paperbull.trading.pricing import apply_slippage, reference_quote, slippage_fraction
from paperbull.trading.validation import OrderContext, OrderRequest, cash_required, validate

_PAISE = Decimal("0.01")


@dataclass(frozen=True)
class OrderQuote:
    reference_price: Decimal
    estimated_price: Decimal
    worst_case_price: Decimal
    slippage_fraction: Decimal
    charges: ChargeBreakdown
    cash_required: Decimal
    available_cash: Decimal
    holding_qty: Decimal
    data_quality: str
    market_open: bool
    fills_now: bool
    warnings: list[str]
    rates: ChargeRates


def _crossed(side: str, reference: Decimal, limit: Decimal) -> bool:
    return reference <= limit if side == OrderSide.BUY else reference >= limit


async def quote_order(
    session: AsyncSession,
    clock: Clock,
    store: TickStore,
    *,
    portfolio: Portfolio,
    instrument: Instrument,
    request: OrderRequest,
    sessions: MarketSessions,
) -> OrderQuote:
    now = clock.now()
    as_of = now.astimezone(IST).date()

    quote = await reference_quote(session, store, instrument.id, as_of=as_of)
    if quote is None:
        raise OrderRejected(f"No price available for {instrument.symbol} yet.")

    traded = await average_daily_traded(session, instrument.id, as_of)
    adtv = traded.turnover if traded else None
    adv = traded.volume if traded else None

    is_market = request.type == OrderType.MARKET
    fraction = slippage_fraction(request.qty * quote.price, adtv) if is_market else Decimal(0)
    estimated_price = apply_slippage(
        side=request.side,
        reference=quote.price,
        fraction=fraction,
        tick=instrument.tick_size_rupees,
    )

    # A limit order can never execute worse than its limit, so that is the price
    # a reservation and an affordability check must assume (M2a Task 9).
    worst_case_price = estimated_price
    if request.limit_price is not None:
        worst_case_price = (
            min(estimated_price, request.limit_price)
            if request.side == OrderSide.BUY
            else max(estimated_price, request.limit_price)
        )

    rates = await rates_for(session, as_of)
    held = await holdings_module.holding_qty(
        session, portfolio_id=portfolio.id, instrument_id=instrument.id
    )
    available = await ledger.balance(session, portfolio.id)
    market_open = sessions.is_open(now)

    # Ask the same authority the fill will: the depository charge is once per
    # scrip per day, so assuming it always applies would overstate a second
    # same-day sale and refuse a sale the fill would make.
    turnover = (request.qty * worst_case_price).quantize(_PAISE, rounding=ROUND_HALF_UP)
    charges = charge_breakdown(
        side=request.side,
        turnover=turnover,
        rates=rates,
        dp_applies=request.side == OrderSide.SELL
        and await fills_module.dp_charge_applies(
            session, portfolio_id=portfolio.id, instrument_id=instrument.id, on=as_of
        ),
    )

    warnings = validate(
        request,
        OrderContext(
            instrument=instrument,
            market_open=market_open,
            holding_qty=held,
            available_cash=available,
            estimated_price=worst_case_price,
            estimated_charges=charges.total,
            adv_20d=adv,
        ),
    )

    fills_now = market_open and (
        is_market
        or _crossed(request.side, quote.price, request.limit_price or Decimal(0))
    )

    return OrderQuote(
        reference_price=quote.price,
        estimated_price=estimated_price,
        worst_case_price=worst_case_price,
        slippage_fraction=fraction,
        charges=charges,
        cash_required=cash_required(request.qty, worst_case_price, charges.total),
        available_cash=available,
        holding_qty=held,
        data_quality=quote.data_quality,
        market_open=market_open,
        fills_now=fills_now,
        warnings=warnings,
        rates=rates,
    )
```

- [ ] **Step 4: Rewrite `place_order` to use it**

In `backend/src/paperbull/trading/orders.py`, replace everything between the locking read and the `Order(...)` construction with a single `quote_order` call. The function keeps its structure — resolve the instrument, lock the portfolio, check the status, quote, build the order, fill or reserve, commit — and loses only the arithmetic.

Replace the block that currently runs from `quote = await reference_quote(...)` down to the end of the `warnings = validate(...)` call with:

```python
    locked_portfolio = await session.scalar(
        select(Portfolio)
        .where(Portfolio.id == portfolio.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if locked_portfolio is None or locked_portfolio.status != PortfolioStatus.ACTIVE:
        status = locked_portfolio.status if locked_portfolio is not None else "missing"
        raise OrderRejected(f"This portfolio is {status} and cannot trade.")

    # One calculation, shared with POST /orders/preview, so the figure the
    # ticket showed is the figure this order books.
    quote = await quote_order(
        session,
        clock,
        store,
        portfolio=portfolio,
        instrument=instrument,
        request=request,
        sessions=sessions,
    )
```

Then the rest of `place_order` reads from `quote`: `quote.warnings` for the returned warnings, `quote.worst_case_price` as `execute_fill`'s `price`, `quote.data_quality`, `quote.rates`, and `quote.cash_required` for the reservation. Delete the now-unused local arithmetic and any imports that become unused (`apply_slippage`, `slippage_fraction`, `charge_breakdown`, `average_daily_traded`, `rates_for`, `validate`, `OrderContext`, `cash_required`, `reference_quote`, `holdings_module`, `fills_module.dp_charge_applies`) — `ruff check` will name them.

Note the ordering requirement: the lock is taken **before** `quote_order`, because the quote reads the balance and the holding and a placement must see them under its own lock. Do not move the quote above the lock.

- [ ] **Step 5: Run the whole trading suite**

Run: `cd backend && uv run pytest tests/trading tests/api -v && uv run mypy && uv run ruff check . && uv run ruff format --check .`
Expected: the six new quoting tests pass, and **every pre-existing order, fill and API test still passes unchanged** — this task must not alter behaviour. If any existing assertion moves, stop: that is a real regression in the extraction, not a test to update.

- [ ] **Step 6: Commit**

```bash
git add backend/src/paperbull/trading/quoting.py backend/src/paperbull/trading/orders.py backend/tests/trading/test_quoting.py
git commit -m "refactor(trading): extract quote_order so a preview cannot drift from a fill"
```

---

## Task 3: `POST /orders/preview`

**Files:**
- Modify: `backend/src/paperbull/trading/routes.py`
- Test: `backend/tests/api/test_trading_api.py`

**Interfaces:**
- Consumes: `quote_order` / `OrderQuote` (Task 2); `OrderIn` and the money/price/qty quantizers already in `routes.py`.
- Produces: `POST /api/v1/orders/preview` → 200 `OrderPreviewOut`:
  ```python
  class OrderPreviewOut(BaseModel):
      reference_price: Decimal
      estimated_price: Decimal
      slippage_pct: Decimal          # the fraction as a percentage, for display
      charges: dict[str, str]        # the stored breakdown shape, component -> rupees
      charges_total: Decimal
      cash_required: Decimal
      available_cash: Decimal
      holding_qty: Decimal
      data_quality: str
      market_open: bool
      fills_now: bool
      warnings: list[str]
  ```

A preview is a read, but it takes the same body as `POST /orders` and must enforce the same ownership — so it is a `POST` with `require_csrf`, like every other mutating-shaped route. It does **not** register tick-store interest (nothing was traded) and does not lock the portfolio (nothing is written).

`OrderRejected` propagates as a 422 through the existing `DomainError` handler, which is the right answer: a ticket showing "you cannot afford this" wants the reason, and the message already carries it.

- [ ] **Step 1: Write the failing tests**

Append to `backend/tests/api/test_trading_api.py`:
```python
async def test_previewing_an_order_returns_the_figures_the_fill_will_use(
    api, db_session, redis_client
) -> None:
    await signup(api.client, "a@example.com")
    portfolio = await create_portfolio(api)
    inst = await seed_tradeable_instrument(api, db_session, redis_client)

    body = {
        "portfolio_id": portfolio["id"],
        "instrument_id": inst.id,
        "side": "buy",
        "type": "market",
        "qty": "10",
        "validity": "DAY",
    }
    preview = await api.client.post("/api/v1/orders/preview", json=body)
    assert preview.status_code == 200, preview.text
    quoted = preview.json()
    assert Decimal(quoted["charges_total"]) > 0
    assert quoted["market_open"] is True
    assert quoted["fills_now"] is True
    assert quoted["available_cash"] == "1000000.00"
    assert set(quoted["charges"]) >= {"stt", "exchange_txn", "gst", "stamp_duty"}

    # The promise this endpoint exists to keep: placing the order books exactly
    # what the preview quoted.
    placed = await api.client.post("/api/v1/orders", json=body)
    assert placed.status_code == 201, placed.text
    fill = placed.json()["fill"]
    assert fill["price"] == quoted["estimated_price"]
    assert fill["charges_total"] == quoted["charges_total"]


async def test_a_preview_writes_nothing(api, db_session, redis_client) -> None:
    await signup(api.client, "a@example.com")
    portfolio = await create_portfolio(api)
    inst = await seed_tradeable_instrument(api, db_session, redis_client)

    before = (await api.client.get(f"/api/v1/portfolios/{portfolio['id']}")).json()["cash"]
    await api.client.post(
        "/api/v1/orders/preview",
        json={
            "portfolio_id": portfolio["id"],
            "instrument_id": inst.id,
            "side": "buy",
            "type": "market",
            "qty": "10",
            "validity": "DAY",
        },
    )
    after = (await api.client.get(f"/api/v1/portfolios/{portfolio['id']}")).json()
    assert after["cash"] == before
    assert (await api.client.get(f"/api/v1/portfolios/{portfolio['id']}/orders")).json() == []


async def test_an_unaffordable_preview_explains_why_rather_than_succeeding(
    api, db_session, redis_client
) -> None:
    await signup(api.client, "a@example.com")
    portfolio = await create_portfolio(api)
    inst = await seed_tradeable_instrument(api, db_session, redis_client)

    response = await api.client.post(
        "/api/v1/orders/preview",
        json={
            "portfolio_id": portfolio["id"],
            "instrument_id": inst.id,
            "side": "buy",
            "type": "market",
            "qty": "100000",
            "validity": "DAY",
        },
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "order_rejected"
    assert "cash" in response.json()["error"]["message"]


async def test_you_cannot_preview_against_someone_elses_portfolio(
    api, db_session, redis_client
) -> None:
    await signup(api.client, "owner@example.com")
    mine = await create_portfolio(api)
    inst = await seed_tradeable_instrument(api, db_session, redis_client)
    await api.client.post("/api/v1/auth/logout")
    await signup(api.client, "intruder@example.com")

    response = await api.client.post(
        "/api/v1/orders/preview",
        json={
            "portfolio_id": mine["id"],
            "instrument_id": inst.id,
            "side": "buy",
            "type": "market",
            "qty": "1",
            "validity": "DAY",
        },
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "forbidden"


async def test_the_preview_route_needs_a_session_and_a_csrf_token(api) -> None:
    unauthenticated = await api.client.post("/api/v1/orders/preview", json={})
    assert unauthenticated.status_code == 401

    await signup(api.client, "a@example.com")
    bare = await api.client.post(
        "/api/v1/orders/preview",
        json={},
        headers={"X-CSRF-Token": ""},
    )
    assert bare.status_code == 403
    assert bare.json()["error"]["code"] == "csrf_failed"
```

- [ ] **Step 2: Run to verify failure**

Run: `cd backend && uv run pytest tests/api/test_trading_api.py -k preview -v`
Expected: FAIL — 404 for `/api/v1/orders/preview`.

- [ ] **Step 3: Implement the route**

In `backend/src/paperbull/trading/routes.py`, add the response model beside the others and the route beside `create_order`:

```python
class OrderPreviewOut(BaseModel):
    reference_price: Decimal
    estimated_price: Decimal
    slippage_pct: Decimal
    charges: dict[str, str]
    charges_total: Decimal
    cash_required: Decimal
    available_cash: Decimal
    holding_qty: Decimal
    data_quality: str
    market_open: bool
    fills_now: bool
    warnings: list[str]


@router.post("/orders/preview")
async def preview_order(
    body: OrderIn,
    db: DbSession,
    clock: ClockDep,
    store: TickStoreDep,
    ctx: Annotated[SessionContext, Depends(require_csrf)],
) -> OrderPreviewOut:
    """What this order would cost, without placing it.

    Runs the same `quote_order` the placement runs, so the breakdown shown in
    the ticket is the breakdown the fill books. Writes nothing and registers no
    tick-store interest: nothing has been traded yet.
    """
    portfolio = await get_portfolio(db, body.portfolio_id, user_id=ctx.user.id)
    instrument = await InstrumentsService(db, clock).get(body.instrument_id)
    if instrument is None:
        raise OrderRejected(f"No instrument with id {body.instrument_id}")
    sessions = await sessions_for(instrument.asset_class, db)

    quote = await quote_order(
        db,
        clock,
        store,
        portfolio=portfolio,
        instrument=instrument,
        request=OrderRequest(
            instrument_id=body.instrument_id,
            side=body.side,
            type=body.type,
            qty=body.qty,
            limit_price=body.limit_price,
            validity=body.validity,
        ),
        sessions=sessions,
    )
    return OrderPreviewOut(
        reference_price=_price(quote.reference_price),
        estimated_price=_price(quote.estimated_price),
        slippage_pct=(quote.slippage_fraction * 100).quantize(
            Decimal("0.0001"), rounding=ROUND_HALF_UP
        ),
        charges=quote.charges.to_json(),
        charges_total=_money(quote.charges.total),
        cash_required=_money(quote.cash_required),
        available_cash=_money(quote.available_cash),
        holding_qty=_qty(quote.holding_qty),
        data_quality=quote.data_quality,
        market_open=quote.market_open,
        fills_now=quote.fills_now,
        warnings=quote.warnings,
    )
```

- [ ] **Step 4: Run the tests and regenerate types**

Run: `cd backend && uv run pytest tests/api -v && uv run mypy && uv run ruff check . && uv run ruff format --check .`
Then from the repo root: `make api-types`
Expected: the five preview tests pass; `frontend/src/api/schema.ts` gains `OrderPreviewOut`.

- [ ] **Step 5: Commit**

```bash
git add backend/src/paperbull/trading/routes.py backend/tests/api/test_trading_api.py frontend/src/api
git commit -m "feat(api): preview an order's price, charges and cash requirement"
```

---

## Task 4: Watchlist — table, repository and routes

**Files:**
- Create: `backend/alembic/versions/0015_watchlist.py`, `backend/src/paperbull/trading/watchlist.py`, `backend/tests/trading/test_watchlist.py`
- Modify: `backend/src/paperbull/trading/models.py`, `backend/src/paperbull/trading/routes.py`
- Test: `backend/tests/api/test_trading_api.py`

**Interfaces:**
- Produces:
  - `WatchlistEntry` model: `user_id` (FK users, CASCADE), `instrument_id` (FK instruments, RESTRICT), `added_at`, primary key `(user_id, instrument_id)`.
  - `paperbull.trading.watchlist`: `async def add(session, clock, *, user_id, instrument_id) -> None` (idempotent), `async def remove(session, *, user_id, instrument_id) -> bool`, `async def list_for(session, user_id) -> list[tuple[int, str, str]]` returning `(instrument_id, symbol, name)` ordered by symbol.
  - `GET /api/v1/watchlist` → `list[WatchlistItemOut{instrument_id, symbol, name}]`
  - `POST /api/v1/watchlist` body `{instrument_id}` → 201, idempotent (adding twice is still 201 and leaves one row)
  - `DELETE /api/v1/watchlist/{instrument_id}` → 204, and 404 when it was not on the list

The watchlist belongs to the **user**, not a portfolio — the spec's sidebar lists it alongside the portfolio switcher, and a user watching a stock does not want that to change when they switch practice portfolios.

- [ ] **Step 1: Write the failing repository tests**

`backend/tests/trading/test_watchlist.py`:
```python
import pytest
from sqlalchemy.exc import IntegrityError

from paperbull.platform.clock import FakeClock
from paperbull.trading import watchlist

from .test_ledger import NOW, make_portfolio
from .test_schema import make_instrument


async def make_user(db_session, email: str):
    portfolio = await make_portfolio(db_session, email)
    return portfolio.user_id


async def test_adding_a_stock_puts_it_on_the_list(db_session) -> None:
    user_id = await make_user(db_session, "a@example.com")
    inst = await make_instrument(db_session)
    await watchlist.add(db_session, FakeClock(NOW), user_id=user_id, instrument_id=inst.id)
    assert await watchlist.list_for(db_session, user_id) == [(inst.id, inst.symbol, inst.name)]


async def test_adding_the_same_stock_twice_is_idempotent(db_session) -> None:
    user_id = await make_user(db_session, "a@example.com")
    inst = await make_instrument(db_session)
    clock = FakeClock(NOW)
    await watchlist.add(db_session, clock, user_id=user_id, instrument_id=inst.id)
    await watchlist.add(db_session, clock, user_id=user_id, instrument_id=inst.id)
    assert len(await watchlist.list_for(db_session, user_id)) == 1


async def test_removing_reports_whether_it_was_there(db_session) -> None:
    user_id = await make_user(db_session, "a@example.com")
    inst = await make_instrument(db_session)
    await watchlist.add(db_session, FakeClock(NOW), user_id=user_id, instrument_id=inst.id)
    assert await watchlist.remove(db_session, user_id=user_id, instrument_id=inst.id) is True
    assert await watchlist.remove(db_session, user_id=user_id, instrument_id=inst.id) is False
    assert await watchlist.list_for(db_session, user_id) == []


async def test_the_list_is_ordered_by_symbol_not_insertion(db_session) -> None:
    user_id = await make_user(db_session, "a@example.com")
    zee = await make_instrument(db_session, symbol="ZEEL", isin="INE256A01028")
    acc = await make_instrument(db_session, symbol="ACC", isin="INE012A01025")
    clock = FakeClock(NOW)
    await watchlist.add(db_session, clock, user_id=user_id, instrument_id=zee.id)
    await watchlist.add(db_session, clock, user_id=user_id, instrument_id=acc.id)
    assert [row[1] for row in await watchlist.list_for(db_session, user_id)] == ["ACC", "ZEEL"]


async def test_one_users_list_is_invisible_to_another(db_session) -> None:
    mine = await make_user(db_session, "mine@example.com")
    theirs = await make_user(db_session, "theirs@example.com")
    inst = await make_instrument(db_session)
    await watchlist.add(db_session, FakeClock(NOW), user_id=mine, instrument_id=inst.id)
    assert await watchlist.list_for(db_session, theirs) == []


async def test_watching_an_instrument_that_does_not_exist_is_refused_by_the_database(
    db_session,
) -> None:
    user_id = await make_user(db_session, "a@example.com")
    await watchlist.add(db_session, FakeClock(NOW), user_id=user_id, instrument_id=999_999)
    with pytest.raises(IntegrityError):
        await db_session.flush()
```

- [ ] **Step 2: Run to verify failure**

Run: `cd backend && uv run pytest tests/trading/test_watchlist.py -v`
Expected: FAIL — `paperbull.trading.watchlist` does not exist.

- [ ] **Step 3: Add the model and the migration**

In `backend/src/paperbull/trading/models.py`, beside the others:
```python
class WatchlistEntry(Base):
    __tablename__ = "watchlist"

    user_id: Mapped[UUID] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    instrument_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("instruments.id", ondelete="RESTRICT"), primary_key=True
    )
    added_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
```

`backend/alembic/versions/0015_watchlist.py`:
```python
"""watchlist

Revision ID: 0015
Revises: 0014
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID as PgUUID

revision = "0015"
down_revision = "0014"


def upgrade() -> None:
    op.create_table(
        "watchlist",
        sa.Column(
            "user_id",
            PgUUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "instrument_id",
            sa.Integer(),
            sa.ForeignKey("instruments.id", ondelete="RESTRICT"),
            primary_key=True,
        ),
        sa.Column("added_at", sa.DateTime(timezone=True), nullable=False),
    )
    # The screen lists one user's stocks; the primary key already covers
    # (user_id, instrument_id), and this index serves the list query.
    op.create_index("ix_watchlist_user", "watchlist", ["user_id"])


def downgrade() -> None:
    op.drop_index("ix_watchlist_user", table_name="watchlist")
    op.drop_table("watchlist")
```

Register the module in `backend/alembic/env.py` beside the other model imports, matching what every other module does — otherwise a future autogenerate would propose dropping the table.

- [ ] **Step 4: Implement the repository**

`backend/src/paperbull/trading/watchlist.py`:
```python
"""A user's watched stocks.

Keyed on the user rather than a portfolio: switching practice portfolios should
not change which stocks you are following.
"""

from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.instruments.models import Instrument
from paperbull.platform.clock import Clock
from paperbull.trading.models import WatchlistEntry


async def add(session: AsyncSession, clock: Clock, *, user_id: UUID, instrument_id: int) -> None:
    """Idempotent: watching something already watched is not an error."""
    await session.execute(
        insert(WatchlistEntry)
        .values(user_id=user_id, instrument_id=instrument_id, added_at=clock.now())
        .on_conflict_do_nothing(index_elements=["user_id", "instrument_id"])
    )


async def remove(session: AsyncSession, *, user_id: UUID, instrument_id: int) -> bool:
    """True when a row was removed, so the route can 404 on a stock not watched."""
    result = await session.execute(
        delete(WatchlistEntry).where(
            WatchlistEntry.user_id == user_id,
            WatchlistEntry.instrument_id == instrument_id,
        )
    )
    return bool(result.rowcount)


async def list_for(session: AsyncSession, user_id: UUID) -> list[tuple[int, str, str]]:
    rows = await session.execute(
        select(Instrument.id, Instrument.symbol, Instrument.name)
        .join(WatchlistEntry, WatchlistEntry.instrument_id == Instrument.id)
        .where(WatchlistEntry.user_id == user_id)
        .order_by(Instrument.symbol)
    )
    return [(row[0], row[1], row[2]) for row in rows]
```

- [ ] **Step 5: Add the routes**

In `backend/src/paperbull/trading/routes.py`:
```python
class WatchlistItemOut(BaseModel):
    instrument_id: int
    symbol: str
    name: str


class WatchlistIn(BaseModel):
    instrument_id: int


@router.get("/watchlist")
async def get_watchlist(db: DbSession, ctx: Authed) -> list[WatchlistItemOut]:
    rows = await watchlist.list_for(db, ctx.user.id)
    return [
        WatchlistItemOut(instrument_id=i, symbol=s, name=n) for i, s, n in rows
    ]


@router.post("/watchlist", status_code=201)
async def add_to_watchlist(
    body: WatchlistIn,
    db: DbSession,
    clock: ClockDep,
    store: TickStoreDep,
    ctx: Annotated[SessionContext, Depends(require_csrf)],
) -> WatchlistItemOut:
    instrument = await InstrumentsService(db, clock).get(body.instrument_id)
    if instrument is None:
        raise InstrumentNotFound(f"No instrument with id {body.instrument_id}")
    await watchlist.add(db, clock, user_id=ctx.user.id, instrument_id=instrument.id)
    # Register interest so the streamer subscribes to something the user is now
    # watching -- the same reason POST /orders does it, and only for an
    # instrument that exists (see market_data/live_routes.py).
    await store.register_interest([instrument.id])
    await db.commit()
    return WatchlistItemOut(
        instrument_id=instrument.id, symbol=instrument.symbol, name=instrument.name
    )


@router.delete("/watchlist/{instrument_id}", status_code=204)
async def remove_from_watchlist(
    instrument_id: int,
    db: DbSession,
    ctx: Annotated[SessionContext, Depends(require_csrf)],
) -> None:
    if not await watchlist.remove(db, user_id=ctx.user.id, instrument_id=instrument_id):
        raise InstrumentNotFound(f"Instrument {instrument_id} is not on your watchlist")
    await db.commit()
```

`InstrumentNotFound` already exists in `paperbull.market_data.errors` with a 404 — check its exact name and code there and use it rather than adding a new error class.

- [ ] **Step 6: Write the API tests**

Append to `backend/tests/api/test_trading_api.py`:
```python
async def test_the_watchlist_round_trips(api, db_session, redis_client) -> None:
    await signup(api.client, "a@example.com")
    inst = await seed_tradeable_instrument(api, db_session, redis_client)

    assert (await api.client.get("/api/v1/watchlist")).json() == []

    added = await api.client.post("/api/v1/watchlist", json={"instrument_id": inst.id})
    assert added.status_code == 201
    assert added.json()["symbol"] == inst.symbol

    assert [row["instrument_id"] for row in (await api.client.get("/api/v1/watchlist")).json()] == [
        inst.id
    ]

    # Adding twice leaves one row rather than erroring.
    assert (
        await api.client.post("/api/v1/watchlist", json={"instrument_id": inst.id})
    ).status_code == 201
    assert len((await api.client.get("/api/v1/watchlist")).json()) == 1

    removed = await api.client.delete(f"/api/v1/watchlist/{inst.id}")
    assert removed.status_code == 204
    assert (await api.client.get("/api/v1/watchlist")).json() == []

    # Removing something not on the list is a 404, not a silent success.
    assert (await api.client.delete(f"/api/v1/watchlist/{inst.id}")).status_code == 404


async def test_watching_registers_interest_so_the_streamer_subscribes(
    api, db_session, redis_client
) -> None:
    from paperbull.market_data.live.store import TickStore

    await signup(api.client, "a@example.com")
    inst = await seed_tradeable_instrument(api, db_session, redis_client)
    await api.client.post("/api/v1/watchlist", json={"instrument_id": inst.id})
    assert inst.id in await TickStore(redis_client, api.clock).interested()


async def test_watching_an_unknown_instrument_registers_no_interest(
    api, db_session, redis_client
) -> None:
    from paperbull.market_data.live.store import TickStore

    await signup(api.client, "a@example.com")
    response = await api.client.post("/api/v1/watchlist", json={"instrument_id": 999_999})
    assert response.status_code == 404
    assert await TickStore(redis_client, api.clock).interested() == set()


async def test_one_users_watchlist_is_invisible_to_another(api, db_session, redis_client) -> None:
    await signup(api.client, "owner@example.com")
    inst = await seed_tradeable_instrument(api, db_session, redis_client)
    await api.client.post("/api/v1/watchlist", json={"instrument_id": inst.id})
    await api.client.post("/api/v1/auth/logout")

    await signup(api.client, "other@example.com")
    assert (await api.client.get("/api/v1/watchlist")).json() == []


async def test_the_watchlist_routes_need_a_session(api) -> None:
    for method, path in [
        ("get", "/api/v1/watchlist"),
        ("post", "/api/v1/watchlist"),
        ("delete", "/api/v1/watchlist/1"),
    ]:
        response = await getattr(api.client, method)(path, json={})
        assert response.status_code == 401, f"{method} {path} was not protected"
```

- [ ] **Step 7: Run everything and regenerate types**

Run: `cd backend && uv run alembic upgrade head && uv run pytest tests/trading/test_watchlist.py tests/api -v && uv run mypy && uv run ruff check . && uv run ruff format --check .`
Then from the repo root: `make api-types`
Expected: all pass; `schema.ts` gains `WatchlistItemOut` and `WatchlistIn`.

- [ ] **Step 8: Commit**

```bash
git add backend/alembic/versions/0015_watchlist.py backend/alembic/env.py \
  backend/src/paperbull/trading/watchlist.py backend/src/paperbull/trading/models.py \
  backend/src/paperbull/trading/routes.py backend/tests/trading/test_watchlist.py \
  backend/tests/api/test_trading_api.py frontend/src/api
git commit -m "feat(api): a per-user watchlist"
```

---

## Task 5: The trading API client and its types

**Files:**
- Create: `frontend/src/api/trading.ts`
- Modify: `frontend/src/api/types.ts`

**Interfaces:**
- Consumes: `apiFetch` (`api/client.ts`); the generated `components["schemas"]` from Tasks 3 and 4.
- Produces:
  - In `types.ts`: `OrderPreview`, `WatchlistItem`, `OrderIn`, `OrderStatus` (a union of the five statuses), `OrderSide`, `OrderType`, `Validity`.
  - `tradingApi` with: `portfolios()`, `portfolio(id)`, `createPortfolio(name)`, `resetPortfolio(id)`, `holdings(id)`, `orders(id, status?)`, `fills(id)`, `placeOrder(body)`, `previewOrder(body)`, `cancelOrder(orderId)`, `watchlist()`, `watch(instrumentId)`, `unwatch(instrumentId)`.

Mirror `api/marketData.ts` exactly: a plain object of thin functions, each one line, no error handling (that is `apiFetch`'s job) and no caching (that is TanStack Query's).

- [ ] **Step 1: Add the types**

Append to `frontend/src/api/types.ts`:
```ts
export type OrderPreview = components["schemas"]["OrderPreviewOut"];
export type WatchlistItem = components["schemas"]["WatchlistItemOut"];
export type OrderIn = components["schemas"]["OrderIn"];
// The generated OrderOut types `status` as a plain string; these unions are the
// values the backend's enums actually emit, and narrowing them here keeps every
// screen's switch statements exhaustive.
export type OrderStatus = "pending" | "filled" | "cancelled" | "rejected" | "expired";
export type OrderSide = OrderIn["side"];
export type OrderType = OrderIn["type"];
export type Validity = NonNullable<OrderIn["validity"]>;
```

- [ ] **Step 2: Write the client**

`frontend/src/api/trading.ts`:
```ts
import { apiFetch } from "./client";
import type {
  Fill,
  Holding,
  Order,
  OrderIn,
  OrderPreview,
  OrderStatus,
  PlacedOrder,
  Portfolio,
  WatchlistItem,
} from "./types";

export const tradingApi = {
  portfolios: () => apiFetch<Portfolio[]>("/portfolios"),
  portfolio: (id: number) => apiFetch<Portfolio>(`/portfolios/${id}`),
  createPortfolio: (name: string) =>
    apiFetch<Portfolio>("/portfolios", { method: "POST", body: { name } }),
  resetPortfolio: (id: number) =>
    apiFetch<Portfolio>(`/portfolios/${id}/reset`, { method: "POST" }),
  holdings: (id: number) => apiFetch<Holding[]>(`/portfolios/${id}/holdings`),
  orders: (id: number, status?: OrderStatus) =>
    apiFetch<Order[]>(`/portfolios/${id}/orders${status ? `?status=${status}` : ""}`),
  fills: (id: number) => apiFetch<Fill[]>(`/portfolios/${id}/fills`),
  placeOrder: (body: OrderIn) => apiFetch<PlacedOrder>("/orders", { method: "POST", body }),
  previewOrder: (body: OrderIn) =>
    apiFetch<OrderPreview>("/orders/preview", { method: "POST", body }),
  cancelOrder: (orderId: number) =>
    apiFetch<Order>(`/orders/${orderId}/cancel`, { method: "POST" }),
  watchlist: () => apiFetch<WatchlistItem[]>("/watchlist"),
  watch: (instrumentId: number) =>
    apiFetch<WatchlistItem>("/watchlist", { method: "POST", body: { instrument_id: instrumentId } }),
  unwatch: (instrumentId: number) =>
    apiFetch<void>(`/watchlist/${instrumentId}`, { method: "DELETE" }),
};
```

- [ ] **Step 3: Verify it type-checks**

Run: `cd frontend && npx tsc --noEmit`
Expected: no errors. If `OrderPreviewOut` or `WatchlistItemOut` is missing, `make api-types` was not run in Task 3 or 4 — run it rather than hand-writing the type.

- [ ] **Step 4: Commit**

```bash
git add frontend/src/api/trading.ts frontend/src/api/types.ts
git commit -m "feat(web): a typed client for the trading API"
```

---

## Task 6: The portfolio context and switcher

**Files:**
- Create: `frontend/src/portfolio/PortfolioContext.tsx`, `frontend/src/portfolio/PortfolioContext.test.tsx`, `frontend/src/components/PortfolioSwitcher.tsx`
- Modify: `frontend/src/layout/AppShell.tsx`, `frontend/src/test/renderApp.tsx`

**Interfaces:**
- Consumes: `tradingApi.portfolios`, `tradingApi.createPortfolio` (Task 5).
- Produces:
  - `<PortfolioProvider>` — fetches the user's portfolios, selects one, persists the choice.
  - `usePortfolio(): { portfolios: Portfolio[]; selected: Portfolio | null; selectedId: number | null; select(id: number): void; isLoading: boolean }`
  - `<PortfolioSwitcher />` — a labelled `<select>` plus a "New portfolio" button; hidden entirely while only one portfolio exists and it is active, because a picker with one option is noise.

Selection rules, in order: a remembered id that still exists and is active; else the first active portfolio; else the first portfolio; else `null`. Remembering uses `localStorage` and must survive it throwing — a private window must not break the app. Archived portfolios stay in the list (they hold history) but are labelled, because `place_order` refuses them.

- [ ] **Step 1: Write the failing tests**

`frontend/src/portfolio/PortfolioContext.test.tsx`:
```tsx
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { mockFetch } from "../test/fetchMock";
import { PortfolioProvider, usePortfolio } from "./PortfolioContext";

function Probe() {
  const { selected, portfolios, isLoading } = usePortfolio();
  if (isLoading) return <p>loading</p>;
  return (
    <div>
      <span data-testid="selected">{selected?.name ?? "none"}</span>
      <span data-testid="count">{portfolios.length}</span>
    </div>
  );
}

function renderProbe() {
  return render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <PortfolioProvider>
        <Probe />
      </PortfolioProvider>
    </QueryClientProvider>,
  );
}

const active = {
  id: 7,
  name: "Practice",
  kind: "user",
  status: "active",
  starting_capital: "1000000.00",
  cash: "1000000.00",
  created_at: "2026-09-30T10:00:00Z",
};
const archived = { ...active, id: 3, name: "Old", status: "archived" };

beforeEach(() => localStorage.clear());
afterEach(() => vi.unstubAllGlobals());

describe("PortfolioProvider", () => {
  it("selects the only active portfolio when nothing is remembered", async () => {
    mockFetch({ "GET /api/v1/portfolios": () => ({ status: 200, body: [active] }) });
    renderProbe();
    await waitFor(() => expect(screen.getByTestId("selected")).toHaveTextContent("Practice"));
  });

  it("prefers an active portfolio over an archived one", async () => {
    mockFetch({ "GET /api/v1/portfolios": () => ({ status: 200, body: [archived, active] }) });
    renderProbe();
    await waitFor(() => expect(screen.getByTestId("selected")).toHaveTextContent("Practice"));
    expect(screen.getByTestId("count")).toHaveTextContent("2");
  });

  it("restores a remembered selection", async () => {
    localStorage.setItem("pb_portfolio", "3");
    mockFetch({ "GET /api/v1/portfolios": () => ({ status: 200, body: [active, archived] }) });
    renderProbe();
    await waitFor(() => expect(screen.getByTestId("selected")).toHaveTextContent("Old"));
  });

  it("falls back when the remembered portfolio is gone", async () => {
    localStorage.setItem("pb_portfolio", "999");
    mockFetch({ "GET /api/v1/portfolios": () => ({ status: 200, body: [active] }) });
    renderProbe();
    await waitFor(() => expect(screen.getByTestId("selected")).toHaveTextContent("Practice"));
  });

  it("selects nothing when the user has no portfolios yet", async () => {
    mockFetch({ "GET /api/v1/portfolios": () => ({ status: 200, body: [] }) });
    renderProbe();
    await waitFor(() => expect(screen.getByTestId("selected")).toHaveTextContent("none"));
  });

  it("survives localStorage throwing, as in a private window", async () => {
    const getItem = vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("denied");
    });
    mockFetch({ "GET /api/v1/portfolios": () => ({ status: 200, body: [active] }) });
    renderProbe();
    await waitFor(() => expect(screen.getByTestId("selected")).toHaveTextContent("Practice"));
    getItem.mockRestore();
  });
});
```

- [ ] **Step 2: Run to verify failure**

Run: `cd frontend && npx vitest run src/portfolio/PortfolioContext.test.tsx`
Expected: FAIL — `./PortfolioContext` does not exist.

- [ ] **Step 3: Implement the context**

`frontend/src/portfolio/PortfolioContext.tsx`:
```tsx
import { useQuery } from "@tanstack/react-query";
import { createContext, useCallback, useContext, useMemo, useState, type ReactNode } from "react";
import { tradingApi } from "../api/trading";
import type { Portfolio } from "../api/types";

const REMEMBERED = "pb_portfolio";

function remembered(): number | null {
  try {
    const raw = localStorage.getItem(REMEMBERED);
    const id = raw === null ? Number.NaN : Number(raw);
    return Number.isInteger(id) ? id : null;
  } catch {
    return null; // private window, or site data blocked
  }
}

function remember(id: number): void {
  try {
    localStorage.setItem(REMEMBERED, String(id));
  } catch {
    /* the selection simply does not persist; the app still works */
  }
}

type PortfolioState = {
  portfolios: Portfolio[];
  selected: Portfolio | null;
  selectedId: number | null;
  select: (id: number) => void;
  isLoading: boolean;
};

const Context = createContext<PortfolioState | null>(null);

export function PortfolioProvider({ children }: { children: ReactNode }) {
  const [chosen, setChosen] = useState<number | null>(() => remembered());
  const query = useQuery({ queryKey: ["portfolios"], queryFn: () => tradingApi.portfolios() });
  const portfolios = query.data ?? [];

  // Resolve the selection on every render rather than storing it: the list can
  // change under us (a reset archives one and creates another), and a stored id
  // would go stale. Preference order: what the user chose, then any active
  // portfolio, then whatever exists.
  const selected = useMemo(() => {
    const byChoice = portfolios.find((p) => p.id === chosen);
    if (byChoice) return byChoice;
    return portfolios.find((p) => p.status === "active") ?? portfolios[0] ?? null;
  }, [portfolios, chosen]);

  const select = useCallback((id: number) => {
    setChosen(id);
    remember(id);
  }, []);

  const value = useMemo<PortfolioState>(
    () => ({
      portfolios,
      selected,
      selectedId: selected?.id ?? null,
      select,
      isLoading: query.isLoading,
    }),
    [portfolios, selected, select, query.isLoading],
  );

  return <Context.Provider value={value}>{children}</Context.Provider>;
}

export function usePortfolio(): PortfolioState {
  const value = useContext(Context);
  if (value === null) throw new Error("usePortfolio must be used inside a PortfolioProvider");
  return value;
}
```

- [ ] **Step 4: Write the switcher and its test**

`frontend/src/components/PortfolioSwitcher.tsx`:
```tsx
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { tradingApi } from "../api/trading";
import { usePortfolio } from "../portfolio/PortfolioContext";

export function PortfolioSwitcher() {
  const { portfolios, selectedId, select } = usePortfolio();
  const queryClient = useQueryClient();
  const create = useMutation({
    mutationFn: () => tradingApi.createPortfolio("Practice"),
    onSuccess: (fresh) => {
      void queryClient.invalidateQueries({ queryKey: ["portfolios"] });
      select(fresh.id);
    },
  });

  // Nothing to switch between, so the control would be noise.
  if (portfolios.length === 0) {
    return (
      <button
        onClick={() => create.mutate()}
        disabled={create.isPending}
        className="rounded-md border border-slate-300 px-3 py-1 text-sm hover:bg-slate-100"
      >
        Create a portfolio
      </button>
    );
  }

  return (
    <div className="flex items-center gap-2">
      <label htmlFor="portfolio" className="sr-only">
        Portfolio
      </label>
      <select
        id="portfolio"
        value={selectedId ?? ""}
        onChange={(e) => select(Number(e.target.value))}
        className="rounded-md border border-slate-300 px-2 py-1 text-sm"
      >
        {portfolios.map((p) => (
          <option key={p.id} value={p.id}>
            {p.name}
            {p.status === "archived" ? " (archived)" : ""}
          </option>
        ))}
      </select>
      <button
        onClick={() => create.mutate()}
        disabled={create.isPending}
        className="rounded-md border border-slate-300 px-2 py-1 text-sm hover:bg-slate-100"
      >
        New
      </button>
    </div>
  );
}
```

- [ ] **Step 5: Mount the provider and the switcher**

In `frontend/src/layout/AppShell.tsx`, wrap the shell's content in `<PortfolioProvider>` and put `<PortfolioSwitcher />` in the header beside `<StockSearch />`. The provider belongs inside `AppShell` rather than around `<App />` because it needs an authenticated session — the login and signup pages must not fetch portfolios.

In `frontend/src/test/renderApp.tsx`, nothing changes: `renderApp` renders `App`, which renders `AppShell`, which now provides the context. But `renderWithProviders` is used to render components in isolation, and any component calling `usePortfolio` needs the provider — add an optional wrapper:

```tsx
export function renderWithPortfolio(ui: ReactElement, path = "/") {
  return render(
    <QueryClientProvider client={testQueryClient()}>
      <MemoryRouter initialEntries={[path]}>
        <PortfolioProvider>{ui}</PortfolioProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}
```

- [ ] **Step 6: Run the tests**

Run: `cd frontend && npx vitest run && npx tsc --noEmit`
Expected: the six context tests pass and **every pre-existing frontend test still passes** — mounting a provider in `AppShell` must not break `AppShell.test.tsx`. If it does, the existing test needs its `GET /api/v1/portfolios` route mocked; add it to that test's `mockFetch` rather than changing the provider.

- [ ] **Step 7: Commit**

```bash
git add frontend/src/portfolio frontend/src/components/PortfolioSwitcher.tsx \
  frontend/src/layout/AppShell.tsx frontend/src/layout/AppShell.test.tsx frontend/src/test/renderApp.tsx
git commit -m "feat(web): a portfolio context and switcher in the shell"
```

---

## Task 7: The holdings table

**Files:**
- Create: `frontend/src/components/HoldingsTable.tsx`, `frontend/src/components/HoldingsTable.test.tsx`

**Interfaces:**
- Consumes: `formatMoney`, `formatPrice`, `formatQty`, `formatSignedMoney`, `DASH` (Task 1); `Holding` (Task 5); `useLiveTicks` (`lib/useLiveTicks.ts`).
- Produces: `<HoldingsTable holdings={Holding[]} limit?={number} />` — a table of symbol, quantity, average cost, last price, market value, unrealised P&L, realised P&L. `limit` truncates for the Dashboard's abbreviated view.

Live prices: subscribe with `useLiveTicks` to every held instrument and prefer a tick's price over `last_price` when one arrives, recomputing market value and unrealised P&L **for display only**. When no price is known at all, the three derived cells show a dash — never ₹0.00, because a missing price is not a zero price.

Symbols link to `/stocks/{instrument_id}` so a holding is one click from its order ticket.

- [ ] **Step 1: Write the failing tests**

`frontend/src/components/HoldingsTable.test.tsx`:
```tsx
import { screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { renderWithProviders } from "../test/renderApp";
import { HoldingsTable } from "./HoldingsTable";

const held = {
  instrument_id: 7,
  symbol: "RELIANCE",
  qty: "10.00000000",
  avg_cost: "1250.6500",
  realised_pnl: "0.00",
  last_price: "1300.0000",
  market_value: "13000.00",
  unrealised_pnl: "493.50",
  data_quality: "live",
  opened_at: "2026-09-30T04:05:00Z",
};

describe("HoldingsTable", () => {
  it("shows a holding's quantity, cost and value", () => {
    renderWithProviders(<HoldingsTable holdings={[held]} />);
    const row = screen.getByRole("row", { name: /RELIANCE/ });
    expect(row).toHaveTextContent("10");
    expect(row).toHaveTextContent("₹1,250.65");
    expect(row).toHaveTextContent("₹13,000.00");
  });

  it("marks an unrealised gain as a gain", () => {
    renderWithProviders(<HoldingsTable holdings={[held]} />);
    expect(screen.getByText("+₹493.50")).toBeInTheDocument();
  });

  it("marks an unrealised loss as a loss", () => {
    renderWithProviders(
      <HoldingsTable holdings={[{ ...held, unrealised_pnl: "-120.25" }]} />,
    );
    expect(screen.getByText("−₹120.25")).toBeInTheDocument();
  });

  it("shows dashes rather than zero when no price is known", () => {
    renderWithProviders(
      <HoldingsTable
        holdings={[
          { ...held, last_price: null, market_value: null, unrealised_pnl: null, data_quality: null },
        ]}
      />,
    );
    const row = screen.getByRole("row", { name: /RELIANCE/ });
    expect(row).toHaveTextContent("—");
    expect(row).not.toHaveTextContent("₹0.00");
  });

  it("flags a delayed price so a stale number is never read as live", () => {
    renderWithProviders(
      <HoldingsTable holdings={[{ ...held, data_quality: "delayed" }]} />,
    );
    expect(screen.getByText(/delayed/i)).toBeInTheDocument();
  });

  it("links a symbol to its stock page", () => {
    renderWithProviders(<HoldingsTable holdings={[held]} />);
    expect(screen.getByRole("link", { name: "RELIANCE" })).toHaveAttribute(
      "href",
      "/stocks/7",
    );
  });

  it("says so plainly when nothing is held", () => {
    renderWithProviders(<HoldingsTable holdings={[]} />);
    expect(screen.getByText(/no holdings yet/i)).toBeInTheDocument();
  });

  it("truncates to the limit the dashboard asks for", () => {
    const many = [1, 2, 3, 4].map((n) => ({ ...held, instrument_id: n, symbol: `SYM${n}` }));
    renderWithProviders(<HoldingsTable holdings={many} limit={2} />);
    expect(screen.getAllByRole("row")).toHaveLength(3); // header + 2
  });
});
```

- [ ] **Step 2: Run to verify failure**

Run: `cd frontend && npx vitest run src/components/HoldingsTable.test.tsx`
Expected: FAIL — `./HoldingsTable` does not exist.

- [ ] **Step 3: Implement**

`frontend/src/components/HoldingsTable.tsx`. The data flow is the part worth specifying exactly; the markup is a plain table matching the Tailwind already used in `SystemStatusPage.tsx`.

```tsx
import { useMemo } from "react";
import { Link } from "react-router";
import type { Holding } from "../api/types";
import { useLiveTicks } from "../lib/useLiveTicks";
import { DASH, formatMoney, formatPrice, formatQty, formatSignedMoney } from "../lib/money";

type Row = {
  holding: Holding;
  price: string | null;
  value: string | null;
  unrealised: string | null;
  quality: string | null;
};

// A tick is newer than whatever the holdings response carried, so it wins -- but
// only for what is shown. The server remains the only thing that computes money
// it stores; these figures are display-only and are never sent back.
function withLivePrice(holding: Holding, tickPrice: string | undefined, tickMode: string | undefined): Row {
  const price = tickPrice ?? holding.last_price;
  if (price === null || price === undefined) {
    return { holding, price: null, value: null, unrealised: null, quality: null };
  }
  const qty = Number(holding.qty);
  const value = (Number(price) * qty).toFixed(2);
  const unrealised = ((Number(price) - Number(holding.avg_cost)) * qty).toFixed(2);
  return { holding, price, value, unrealised, quality: tickMode ?? holding.data_quality ?? null };
}

export function HoldingsTable({ holdings, limit }: { holdings: Holding[]; limit?: number }) {
  const ids = useMemo(() => holdings.map((h) => h.instrument_id), [holdings]);
  const { ticks } = useLiveTicks(ids);
  const rows = useMemo(
    () =>
      (limit === undefined ? holdings : holdings.slice(0, limit)).map((h) =>
        withLivePrice(h, ticks[h.instrument_id]?.price, ticks[h.instrument_id]?.mode),
      ),
    [holdings, limit, ticks],
  );

  if (holdings.length === 0) {
    return <p className="text-slate-500">No holdings yet — place an order to get started.</p>;
  }

  return (
    <div className="overflow-x-auto">
      <table className="w-full text-sm">
        <thead className="text-left text-slate-500">
          <tr>
            <th scope="col" className="py-2">Stock</th>
            <th scope="col" className="py-2 text-right">Qty</th>
            <th scope="col" className="py-2 text-right">Avg cost</th>
            <th scope="col" className="py-2 text-right">Last</th>
            <th scope="col" className="py-2 text-right">Value</th>
            <th scope="col" className="py-2 text-right">Unrealised</th>
            <th scope="col" className="py-2 text-right">Realised</th>
          </tr>
        </thead>
        <tbody>
          {rows.map(({ holding, price, value, unrealised, quality }) => {
            const pnl = formatSignedMoney(unrealised);
            const realised = formatSignedMoney(holding.realised_pnl);
            return (
              <tr key={holding.instrument_id} className="border-t border-slate-100">
                <th scope="row" className="py-2 text-left font-normal">
                  <Link to={`/stocks/${holding.instrument_id}`} className="font-medium text-emerald-700">
                    {holding.symbol}
                  </Link>
                  {quality !== null && quality !== "live" && (
                    <span className="ml-2 rounded bg-amber-100 px-1.5 py-0.5 text-xs text-amber-800">
                      {quality}
                    </span>
                  )}
                </th>
                <td className="py-2 text-right">{formatQty(holding.qty)}</td>
                <td className="py-2 text-right">{formatPrice(holding.avg_cost)}</td>
                <td className="py-2 text-right">{price === null ? DASH : formatPrice(price)}</td>
                <td className="py-2 text-right">{formatMoney(value)}</td>
                <td className={`py-2 text-right ${pnl.direction === "down" ? "text-rose-600" : pnl.direction === "up" ? "text-emerald-700" : ""}`}>
                  {pnl.text}
                </td>
                <td className={`py-2 text-right ${realised.direction === "down" ? "text-rose-600" : realised.direction === "up" ? "text-emerald-700" : ""}`}>
                  {realised.text}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}
```

- [ ] **Step 4: Run the tests**

Run: `cd frontend && npx vitest run src/components/HoldingsTable.test.tsx && npx tsc --noEmit`
Expected: all eight pass.

- [ ] **Step 5: Commit**

```bash
git add frontend/src/components/HoldingsTable.tsx frontend/src/components/HoldingsTable.test.tsx
git commit -m "feat(web): a holdings table with live prices and honest blanks"
```

---

## Task 8: The orders table and the Orders screen

**Files:**
- Create: `frontend/src/components/OrdersTable.tsx`, `frontend/src/components/OrdersTable.test.tsx`, `frontend/src/pages/OrdersPage.tsx`, `frontend/src/pages/OrdersPage.test.tsx`
- Modify: `frontend/src/App.tsx`

**Interfaces:**
- Consumes: `tradingApi.orders`, `tradingApi.cancelOrder` (Task 5); `usePortfolio` (Task 6); the money helpers (Task 1).
- Produces:
  - `<OrdersTable orders={Order[]} onCancel?={(id: number) => void} cancellingId?={number | null} limit?={number} />`
  - `<OrdersPage />` at `/orders` — status filter tabs (All, Pending, Filled, Cancelled, Rejected, Expired) and the table.

A pending order must read as pending rather than imminent: the screen states, once and plainly, that nothing fills a pending order in this milestone. A rejected order shows its `rejection_reason`. Cancel is only offered on pending rows.

- [ ] **Step 1: Write the failing tests**

`frontend/src/components/OrdersTable.test.tsx`:
```tsx
import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { renderWithProviders } from "../test/renderApp";
import { OrdersTable } from "./OrdersTable";

const pending = {
  id: 11,
  instrument_id: 7,
  symbol: "RELIANCE",
  side: "buy",
  type: "limit",
  qty: "10.00000000",
  limit_price: "1200.0000",
  validity: "DAY",
  status: "pending",
  reserved_amount: "12074.25",
  rejection_reason: null,
  placed_at: "2026-09-28T05:00:00Z",
  expires_at: "2026-09-28T10:00:00Z",
};

describe("OrdersTable", () => {
  it("shows an order's side, quantity and limit", () => {
    renderWithProviders(<OrdersTable orders={[pending]} />);
    const row = screen.getByRole("row", { name: /RELIANCE/ });
    expect(row).toHaveTextContent(/buy/i);
    expect(row).toHaveTextContent("10");
    expect(row).toHaveTextContent("₹1,200.00");
  });

  it("shows the cash a pending buy has reserved", () => {
    renderWithProviders(<OrdersTable orders={[pending]} />);
    expect(screen.getByText("₹12,074.25")).toBeInTheDocument();
  });

  it("offers cancel only on a pending order", async () => {
    const onCancel = vi.fn();
    renderWithProviders(
      <OrdersTable
        orders={[pending, { ...pending, id: 12, status: "filled" }]}
        onCancel={onCancel}
      />,
    );
    const buttons = screen.getAllByRole("button", { name: /cancel/i });
    expect(buttons).toHaveLength(1);
    await userEvent.click(buttons[0]);
    expect(onCancel).toHaveBeenCalledWith(11);
  });

  it("explains a rejection rather than just saying rejected", () => {
    renderWithProviders(
      <OrdersTable
        orders={[{ ...pending, status: "rejected", rejection_reason: "Not enough cash" }]}
      />,
    );
    expect(screen.getByText(/not enough cash/i)).toBeInTheDocument();
  });

  it("shows a market order's missing limit as a dash", () => {
    renderWithProviders(
      <OrdersTable orders={[{ ...pending, type: "market", limit_price: null }]} />,
    );
    expect(screen.getByRole("row", { name: /RELIANCE/ })).toHaveTextContent("—");
  });

  it("says so plainly when there are no orders", () => {
    renderWithProviders(<OrdersTable orders={[]} />);
    expect(screen.getByText(/no orders/i)).toBeInTheDocument();
  });
});
```

`frontend/src/pages/OrdersPage.test.tsx`:
```tsx
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { mockFetch } from "../test/fetchMock";
import { renderWithPortfolio } from "../test/renderApp";
import { OrdersPage } from "./OrdersPage";

const portfolio = {
  id: 7,
  name: "Practice",
  kind: "user",
  status: "active",
  starting_capital: "1000000.00",
  cash: "987340.86",
  created_at: "2026-09-30T10:00:00Z",
};

const order = {
  id: 11,
  instrument_id: 7,
  symbol: "RELIANCE",
  side: "buy",
  type: "limit",
  qty: "10.00000000",
  limit_price: "1200.0000",
  validity: "DAY",
  status: "pending",
  reserved_amount: "12074.25",
  rejection_reason: null,
  placed_at: "2026-09-28T05:00:00Z",
  expires_at: "2026-09-28T10:00:00Z",
};

afterEach(() => vi.unstubAllGlobals());

describe("OrdersPage", () => {
  it("lists the selected portfolio's orders", async () => {
    mockFetch({
      "GET /api/v1/portfolios": () => ({ status: 200, body: [portfolio] }),
      "GET /api/v1/portfolios/7/orders": () => ({ status: 200, body: [order] }),
    });
    renderWithPortfolio(<OrdersPage />);
    await waitFor(() => expect(screen.getByRole("link", { name: "RELIANCE" })).toBeInTheDocument());
  });

  it("says plainly that nothing fills a pending order yet", async () => {
    mockFetch({
      "GET /api/v1/portfolios": () => ({ status: 200, body: [portfolio] }),
      "GET /api/v1/portfolios/7/orders": () => ({ status: 200, body: [order] }),
    });
    renderWithPortfolio(<OrdersPage />);
    await waitFor(() => expect(screen.getByText(/nothing fills a pending order/i)).toBeInTheDocument());
  });

  it("filters by status when a tab is chosen", async () => {
    const fetchMock = mockFetch({
      "GET /api/v1/portfolios": () => ({ status: 200, body: [portfolio] }),
      "GET /api/v1/portfolios/7/orders": () => ({ status: 200, body: [order] }),
      "GET /api/v1/portfolios/7/orders?status=filled": () => ({ status: 200, body: [] }),
    });
    renderWithPortfolio(<OrdersPage />);
    await waitFor(() => expect(screen.getByRole("link", { name: "RELIANCE" })).toBeInTheDocument());
    await userEvent.click(screen.getByRole("button", { name: /filled/i }));
    await waitFor(() =>
      expect(fetchMock).toHaveBeenCalledWith(
        "/api/v1/portfolios/7/orders?status=filled",
        expect.anything(),
      ),
    );
  });

  it("cancels a pending order and refetches", async () => {
    let orders = [order];
    mockFetch({
      "GET /api/v1/portfolios": () => ({ status: 200, body: [portfolio] }),
      "GET /api/v1/portfolios/7/orders": () => ({ status: 200, body: orders }),
      "POST /api/v1/orders/11/cancel": () => {
        orders = [{ ...order, status: "cancelled", reserved_amount: null }];
        return { status: 200, body: orders[0] };
      },
    });
    renderWithPortfolio(<OrdersPage />);
    await userEvent.click(await screen.findByRole("button", { name: /cancel/i }));
    await waitFor(() => expect(screen.getByText(/cancelled/i)).toBeInTheDocument());
  });

  it("surfaces a failed cancel instead of silently doing nothing", async () => {
    mockFetch({
      "GET /api/v1/portfolios": () => ({ status: 200, body: [portfolio] }),
      "GET /api/v1/portfolios/7/orders": () => ({ status: 200, body: [order] }),
      "POST /api/v1/orders/11/cancel": () => ({
        status: 409,
        body: { error: { code: "order_not_cancellable", message: "This order is filled" } },
      }),
    });
    renderWithPortfolio(<OrdersPage />);
    await userEvent.click(await screen.findByRole("button", { name: /cancel/i }));
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent(/filled/i));
  });

  it("asks the user to make a portfolio when they have none", async () => {
    mockFetch({ "GET /api/v1/portfolios": () => ({ status: 200, body: [] }) });
    renderWithPortfolio(<OrdersPage />);
    await waitFor(() => expect(screen.getByText(/create a portfolio/i)).toBeInTheDocument());
  });
});
```

- [ ] **Step 2: Run to verify failure**

Run: `cd frontend && npx vitest run src/components/OrdersTable.test.tsx src/pages/OrdersPage.test.tsx`
Expected: FAIL — neither module exists.

- [ ] **Step 3: Implement the table**

`frontend/src/components/OrdersTable.tsx` — stock, side, type, quantity, limit, status, reserved cash, placed time. Follow `HoldingsTable`'s markup and link the symbol the same way; the status pill and the cancel condition are what to get exactly right:

```tsx
import { Link } from "react-router";
import type { Order, OrderStatus } from "../api/types";
import { DASH, formatMoney, formatPrice, formatQty } from "../lib/money";

// A pending order is *waiting*, not in flight -- nothing fills it in this
// milestone -- so it reads neutral rather than hopeful. Rejected and expired
// are terminal and muted; only filled is a success colour.
const PILL: Record<OrderStatus, string> = {
  pending: "bg-slate-100 text-slate-700",
  filled: "bg-emerald-100 text-emerald-800",
  cancelled: "bg-slate-100 text-slate-500",
  rejected: "bg-rose-100 text-rose-800",
  expired: "bg-slate-100 text-slate-500",
};

export function OrdersTable({
  orders,
  onCancel,
  cancellingId,
  limit,
}: {
  orders: Order[];
  onCancel?: (id: number) => void;
  cancellingId?: number | null;
  limit?: number;
}) {
  if (orders.length === 0) return <p className="text-slate-500">No orders yet.</p>;
  const rows = limit === undefined ? orders : orders.slice(0, limit);

  return (
    <div className="overflow-x-auto">
      <table className="w-full text-sm">
        <thead className="text-left text-slate-500">
          <tr>
            <th scope="col" className="py-2">Stock</th>
            <th scope="col" className="py-2">Side</th>
            <th scope="col" className="py-2">Type</th>
            <th scope="col" className="py-2 text-right">Qty</th>
            <th scope="col" className="py-2 text-right">Limit</th>
            <th scope="col" className="py-2">Status</th>
            <th scope="col" className="py-2 text-right">Reserved</th>
            <th scope="col" className="py-2" />
          </tr>
        </thead>
        <tbody>
          {rows.map((order) => {
            const status = order.status as OrderStatus;
            return (
              <tr key={order.id} className="border-t border-slate-100">
                <th scope="row" className="py-2 text-left font-normal">
                  <Link to={`/stocks/${order.instrument_id}`} className="font-medium text-emerald-700">
                    {order.symbol}
                  </Link>
                </th>
                <td className="py-2 capitalize">{order.side}</td>
                <td className="py-2 capitalize">{order.type}</td>
                <td className="py-2 text-right">{formatQty(order.qty)}</td>
                <td className="py-2 text-right">
                  {order.limit_price === null ? DASH : formatPrice(order.limit_price)}
                </td>
                <td className="py-2">
                  <span className={`rounded px-1.5 py-0.5 text-xs capitalize ${PILL[status]}`}>
                    {status}
                  </span>
                  {order.rejection_reason !== null && (
                    <p className="mt-1 text-xs text-rose-700">{order.rejection_reason}</p>
                  )}
                </td>
                <td className="py-2 text-right">
                  {order.reserved_amount === null ? DASH : formatMoney(order.reserved_amount)}
                </td>
                <td className="py-2 text-right">
                  {status === "pending" && onCancel !== undefined && (
                    <button
                      onClick={() => onCancel(order.id)}
                      disabled={cancellingId === order.id}
                      className="rounded border border-slate-300 px-2 py-0.5 text-xs hover:bg-slate-100"
                    >
                      Cancel
                    </button>
                  )}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}
```

- [ ] **Step 4: Implement the page**

`frontend/src/pages/OrdersPage.tsx`:
```tsx
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { tradingApi } from "../api/trading";
import type { OrderStatus } from "../api/types";
import { OrdersTable } from "../components/OrdersTable";
import { usePortfolio } from "../portfolio/PortfolioContext";

const TABS: { label: string; value: OrderStatus | undefined }[] = [
  { label: "All", value: undefined },
  { label: "Pending", value: "pending" },
  { label: "Filled", value: "filled" },
  { label: "Cancelled", value: "cancelled" },
  { label: "Rejected", value: "rejected" },
  { label: "Expired", value: "expired" },
];

export function OrdersPage() {
  const { selectedId } = usePortfolio();
  const [status, setStatus] = useState<OrderStatus | undefined>(undefined);
  const queryClient = useQueryClient();

  const orders = useQuery({
    queryKey: ["orders", selectedId, status ?? "all"],
    queryFn: () => tradingApi.orders(selectedId!, status),
    enabled: selectedId !== null,
  });

  const cancel = useMutation({
    mutationFn: (orderId: number) => tradingApi.cancelOrder(orderId),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["orders"] });
      // A cancel releases reserved cash, so the portfolio's balance changed too.
      void queryClient.invalidateQueries({ queryKey: ["portfolios"] });
    },
  });

  if (selectedId === null) {
    return <p className="text-slate-500">Create a portfolio to start placing orders.</p>;
  }

  return (
    <section className="space-y-4">
      <h1 className="text-2xl font-semibold">Orders</h1>
      <p className="text-sm text-slate-600">
        An order that cannot fill immediately is accepted and left pending. In this milestone
        nothing fills a pending order — session-open fills and stop-loss and target triggers
        arrive in the next one.
      </p>
      <div className="flex flex-wrap gap-1">
        {TABS.map((tab) => (
          <button
            key={tab.label}
            onClick={() => setStatus(tab.value)}
            aria-pressed={status === tab.value}
            className={`rounded-md px-3 py-1 text-sm ${
              status === tab.value ? "bg-emerald-50 font-semibold text-emerald-700" : "text-slate-600 hover:bg-slate-100"
            }`}
          >
            {tab.label}
          </button>
        ))}
      </div>
      {cancel.isError && <p role="alert" className="text-rose-600">{(cancel.error as Error).message}</p>}
      {orders.isError && <p role="alert" className="text-rose-600">{(orders.error as Error).message}</p>}
      {orders.data && (
        <OrdersTable
          orders={orders.data}
          onCancel={(id) => cancel.mutate(id)}
          cancellingId={cancel.isPending ? (cancel.variables ?? null) : null}
        />
      )}
    </section>
  );
}
```

- [ ] **Step 5: Route it**

In `frontend/src/App.tsx`, replace `<Route path="orders" element={<ComingSoonPage title="Orders" milestone="M2" />} />` with `<Route path="orders" element={<OrdersPage />} />`.

- [ ] **Step 6: Run the tests**

Run: `cd frontend && npx vitest run && npx tsc --noEmit`
Expected: all pass, including the pre-existing suites.

- [ ] **Step 7: Commit**

```bash
git add frontend/src/components/OrdersTable.tsx frontend/src/components/OrdersTable.test.tsx \
  frontend/src/pages/OrdersPage.tsx frontend/src/pages/OrdersPage.test.tsx frontend/src/App.tsx
git commit -m "feat(web): an orders blotter with status filters and cancel"
```

---

## Task 9: The Portfolio screen

**Files:**
- Create: `frontend/src/pages/PortfolioPage.tsx`, `frontend/src/pages/PortfolioPage.test.tsx`
- Modify: `frontend/src/App.tsx`

**Interfaces:**
- Consumes: `tradingApi.portfolio`, `holdings`, `fills`, `resetPortfolio` (Task 5); `usePortfolio` (Task 6); `<HoldingsTable>` (Task 7); the money helpers (Task 1).
- Produces: `<PortfolioPage />` at `/portfolio` — summary cards (invested, cash, total value, unrealised and realised P&L), the holdings table, a closed-trades list built from fills, and a reset button behind a confirmation.

Reset is destructive from the user's point of view, so it asks first and says exactly what will happen: the current portfolio is archived read-only and a freshly funded one is created. After a reset, select the new portfolio.

Closed trades come from `fills` — M2a exposes no trade-level aggregation, so this lists fills with their charge breakdown, which is what the data supports. Say "Fills" rather than implying round-trip trade accounting that is not there.

- [ ] **Step 1: Write the failing tests**

`frontend/src/pages/PortfolioPage.test.tsx`:
```tsx
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { mockFetch } from "../test/fetchMock";
import { renderWithPortfolio } from "../test/renderApp";
import { PortfolioPage } from "./PortfolioPage";

const portfolio = {
  id: 7,
  name: "Practice",
  kind: "user",
  status: "active",
  starting_capital: "1000000.00",
  cash: "987340.86",
  created_at: "2026-09-30T10:00:00Z",
};

const holding = {
  instrument_id: 7,
  symbol: "RELIANCE",
  qty: "10.00000000",
  avg_cost: "1250.6500",
  realised_pnl: "0.00",
  last_price: "1300.0000",
  market_value: "13000.00",
  unrealised_pnl: "493.50",
  data_quality: "live",
  opened_at: "2026-09-30T04:05:00Z",
};

const fill = {
  order_id: 11,
  qty: "10.00000000",
  price: "1250.6500",
  charges: { stt: "12.51", exchange_txn: "0.37", gst: "0.07", stamp_duty: "1.88", dp: "0.00" },
  charges_total: "14.83",
  data_quality: "live",
  filled_at: "2026-09-30T04:05:00Z",
};

function routes(overrides: Record<string, () => { status: number; body?: unknown }> = {}) {
  return mockFetch({
    "GET /api/v1/portfolios": () => ({ status: 200, body: [portfolio] }),
    "GET /api/v1/portfolios/7": () => ({ status: 200, body: portfolio }),
    "GET /api/v1/portfolios/7/holdings": () => ({ status: 200, body: [holding] }),
    "GET /api/v1/portfolios/7/fills": () => ({ status: 200, body: [fill] }),
    ...overrides,
  });
}

afterEach(() => vi.unstubAllGlobals());

describe("PortfolioPage", () => {
  it("shows cash as the API reports it", async () => {
    routes();
    renderWithPortfolio(<PortfolioPage />);
    await waitFor(() => expect(screen.getByText("₹9,87,340.86")).toBeInTheDocument());
  });

  it("totals the portfolio as cash plus the market value of what is held", async () => {
    routes();
    renderWithPortfolio(<PortfolioPage />);
    // 987,340.86 + 13,000.00
    await waitFor(() => expect(screen.getByText("₹10,00,340.86")).toBeInTheDocument());
  });

  it("lists the holdings", async () => {
    routes();
    renderWithPortfolio(<PortfolioPage />);
    await waitFor(() => expect(screen.getByRole("link", { name: "RELIANCE" })).toBeInTheDocument());
  });

  it("shows each fill's charges", async () => {
    routes();
    renderWithPortfolio(<PortfolioPage />);
    await waitFor(() => expect(screen.getByText("₹14.83")).toBeInTheDocument());
  });

  it("asks before resetting and says what reset does", async () => {
    routes();
    renderWithPortfolio(<PortfolioPage />);
    await userEvent.click(await screen.findByRole("button", { name: /reset/i }));
    expect(screen.getByText(/archived/i)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^reset portfolio$/i })).toBeInTheDocument();
  });

  it("resets only after the confirmation is accepted", async () => {
    const fetchMock = routes({
      "POST /api/v1/portfolios/7/reset": () => ({
        status: 201,
        body: { ...portfolio, id: 8, cash: "1000000.00" },
      }),
    });
    renderWithPortfolio(<PortfolioPage />);
    await userEvent.click(await screen.findByRole("button", { name: /reset/i }));
    await userEvent.click(screen.getByRole("button", { name: /^reset portfolio$/i }));
    await waitFor(() =>
      expect(fetchMock).toHaveBeenCalledWith("/api/v1/portfolios/7/reset", expect.anything()),
    );
  });

  it("surfaces a refused reset rather than failing silently", async () => {
    routes({
      "POST /api/v1/portfolios/7/reset": () => ({
        status: 409,
        body: {
          error: { code: "portfolio_already_archived", message: "This portfolio is already archived" },
        },
      }),
    });
    renderWithPortfolio(<PortfolioPage />);
    await userEvent.click(await screen.findByRole("button", { name: /reset/i }));
    await userEvent.click(screen.getByRole("button", { name: /^reset portfolio$/i }));
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent(/already archived/i));
  });
});
```

- [ ] **Step 2: Run to verify failure**

Run: `cd frontend && npx vitest run src/pages/PortfolioPage.test.tsx`
Expected: FAIL — `./PortfolioPage` does not exist.

- [ ] **Step 3: Implement**

`frontend/src/pages/PortfolioPage.tsx`. The value arithmetic is the part that must be exact; the tables follow `HoldingsTable`'s markup.

```tsx
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useMemo, useState } from "react";
import { tradingApi } from "../api/trading";
import type { Holding } from "../api/types";
import { HoldingsTable } from "../components/HoldingsTable";
import { DASH, formatMoney, formatPrice, formatQty, formatSignedMoney } from "../lib/money";
import { usePortfolio } from "../portfolio/PortfolioContext";

// Cash plus what the positions are worth. A holding with no known price
// contributes nothing and is counted separately, so the total is never
// silently understated by treating a missing price as zero.
function valuation(cash: string, holdings: Holding[]) {
  let invested = 0;
  let unrealised = 0;
  let realised = 0;
  let unpriced = 0;
  for (const h of holdings) {
    realised += Number(h.realised_pnl);
    if (h.market_value === null) {
      unpriced += 1;
      continue;
    }
    invested += Number(h.market_value);
    unrealised += Number(h.unrealised_pnl ?? "0");
  }
  return {
    invested: invested.toFixed(2),
    total: (Number(cash) + invested).toFixed(2),
    unrealised: unrealised.toFixed(2),
    realised: realised.toFixed(2),
    unpriced,
  };
}

export function PortfolioPage() {
  const { selectedId, select } = usePortfolio();
  const [confirming, setConfirming] = useState(false);
  const queryClient = useQueryClient();

  const portfolio = useQuery({
    queryKey: ["portfolio", selectedId],
    queryFn: () => tradingApi.portfolio(selectedId!),
    enabled: selectedId !== null,
  });
  const holdings = useQuery({
    queryKey: ["holdings", selectedId],
    queryFn: () => tradingApi.holdings(selectedId!),
    enabled: selectedId !== null,
  });
  const fills = useQuery({
    queryKey: ["fills", selectedId],
    queryFn: () => tradingApi.fills(selectedId!),
    enabled: selectedId !== null,
  });

  const reset = useMutation({
    mutationFn: () => tradingApi.resetPortfolio(selectedId!),
    onSuccess: (fresh) => {
      void queryClient.invalidateQueries({ queryKey: ["portfolios"] });
      select(fresh.id); // land on the new portfolio, not the archived one
      setConfirming(false);
    },
  });

  if (selectedId === null) {
    return <p className="text-slate-500">Create a portfolio to start trading.</p>;
  }
  if (!portfolio.data) return <p className="text-slate-500">Loading…</p>;

  const money = valuation(portfolio.data.cash, holdings.data ?? []);
  const unrealised = formatSignedMoney(money.unrealised);
  const realised = formatSignedMoney(money.realised);

  return (
    <section className="space-y-6">
      <h1 className="text-2xl font-semibold">{portfolio.data.name}</h1>
      <dl className="grid grid-cols-2 gap-4 md:grid-cols-5">
        <div><dt className="text-sm text-slate-500">Total value</dt><dd className="text-lg font-semibold">{formatMoney(money.total)}</dd></div>
        <div><dt className="text-sm text-slate-500">Invested</dt><dd className="text-lg">{formatMoney(money.invested)}</dd></div>
        <div><dt className="text-sm text-slate-500">Cash</dt><dd className="text-lg">{formatMoney(portfolio.data.cash)}</dd></div>
        <div><dt className="text-sm text-slate-500">Unrealised</dt><dd className={`text-lg ${unrealised.direction === "down" ? "text-rose-600" : unrealised.direction === "up" ? "text-emerald-700" : ""}`}>{unrealised.text}</dd></div>
        <div><dt className="text-sm text-slate-500">Realised</dt><dd className={`text-lg ${realised.direction === "down" ? "text-rose-600" : realised.direction === "up" ? "text-emerald-700" : ""}`}>{realised.text}</dd></div>
      </dl>
      {money.unpriced > 0 && (
        <p className="text-sm text-amber-700">
          {money.unpriced} position{money.unpriced === 1 ? "" : "s"} have no price yet, so they are
          not counted in the total.
        </p>
      )}

      <div className="space-y-2">
        <h2 className="text-lg font-semibold">Holdings</h2>
        <HoldingsTable holdings={holdings.data ?? []} />
      </div>

      <div className="space-y-2">
        <h2 className="text-lg font-semibold">Fills</h2>
        {/* Fills, not round-trip trades: no endpoint aggregates buys against
            sells, so showing "closed trades" would imply accounting we do not
            have. See the deferred note. */}
        {(fills.data ?? []).length === 0 ? (
          <p className="text-slate-500">No fills yet.</p>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-sm">
              <thead className="text-left text-slate-500">
                <tr>
                  <th scope="col" className="py-2">Filled</th>
                  <th scope="col" className="py-2 text-right">Qty</th>
                  <th scope="col" className="py-2 text-right">Price</th>
                  <th scope="col" className="py-2 text-right">Charges</th>
                  <th scope="col" className="py-2">Price source</th>
                </tr>
              </thead>
              <tbody>
                {(fills.data ?? []).map((f) => (
                  <tr key={f.order_id} className="border-t border-slate-100">
                    <td className="py-2">{new Date(f.filled_at).toLocaleString("en-IN")}</td>
                    <td className="py-2 text-right">{formatQty(f.qty)}</td>
                    <td className="py-2 text-right">{formatPrice(f.price)}</td>
                    <td className="py-2 text-right">{formatMoney(f.charges_total)}</td>
                    <td className="py-2">{f.data_quality ?? DASH}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>

      {reset.isError && <p role="alert" className="text-rose-600">{(reset.error as Error).message}</p>}
      {confirming ? (
        <div className="space-y-2 rounded-md border border-amber-300 bg-amber-50 p-4">
          <p className="text-sm text-amber-900">
            This portfolio will be <strong>archived</strong> read-only — its orders and fills stay
            visible but nothing can trade through it again — and a new one will be created with
            ₹10,00,000 of fresh cash.
          </p>
          <div className="flex gap-2">
            <button
              onClick={() => reset.mutate()}
              disabled={reset.isPending}
              className="rounded-md bg-amber-600 px-3 py-1 text-sm text-white"
            >
              Reset portfolio
            </button>
            <button onClick={() => setConfirming(false)} className="rounded-md border border-slate-300 px-3 py-1 text-sm">
              Keep it
            </button>
          </div>
        </div>
      ) : (
        <button onClick={() => setConfirming(true)} className="rounded-md border border-slate-300 px-3 py-1 text-sm hover:bg-slate-100">
          Reset this portfolio
        </button>
      )}
    </section>
  );
}
```

Note the two button names: the outer one is "Reset this portfolio" and the confirming one is exactly "Reset portfolio", which is what the test's `/^reset portfolio$/i` matches. Keep them distinct or the test cannot tell them apart.

- [ ] **Step 4: Route it**

Replace the `ComingSoonPage` route for `portfolio` in `frontend/src/App.tsx`.

- [ ] **Step 5: Run the tests**

Run: `cd frontend && npx vitest run && npx tsc --noEmit`
Expected: all pass.

- [ ] **Step 6: Commit**

```bash
git add frontend/src/pages/PortfolioPage.tsx frontend/src/pages/PortfolioPage.test.tsx frontend/src/App.tsx
git commit -m "feat(web): the portfolio screen with holdings, fills and reset"
```

---

## Task 10: The order ticket

**Files:**
- Create: `frontend/src/components/OrderTicket.tsx`, `frontend/src/components/OrderTicket.test.tsx`
- Modify: `frontend/src/pages/StockPage.tsx`

**Interfaces:**
- Consumes: `tradingApi.previewOrder`, `tradingApi.placeOrder` (Task 5); `usePortfolio` (Task 6); the money helpers (Task 1); `useDebouncedValue` (`lib/useDebouncedValue.ts`).
- Produces: `<OrderTicket instrumentId={number} symbol={string} />`, mounted on the stock page beside the chart.

This is the screen that makes the milestone worth building, and the preview endpoint is what makes it honest. The flow: the user picks side, type, quantity, limit and validity; a debounced preview runs on every meaningful change; the ticket shows the estimated price, the charge breakdown, total required against available cash, and whether this will fill now or sit pending; placing submits exactly the body that was previewed.

Rules worth stating because they are easy to get wrong:
- **Never compute charges on the client.** Every figure in the breakdown comes from the preview response. If the preview has not returned yet, show "Calculating…", not a stale or guessed number.
- A 422 from the preview is not an error state to hide — it is the answer. Render its message where the total would go, and disable the place button.
- The "use 10 %" helper sets quantity to `floor(0.10 × available_cash / estimated_price)`, computed from the last preview's own numbers.
- When the market is closed, say so before the user places, not after: the preview's `market_open` and `fills_now` drive a plain sentence about what will happen.
- Warnings from the preview (trade-to-trade, SME, surveillance, large order, market closed) render as a list; they never block.

- [ ] **Step 1: Write the failing tests**

`frontend/src/components/OrderTicket.test.tsx`:
```tsx
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { mockFetch } from "../test/fetchMock";
import { renderWithPortfolio } from "../test/renderApp";
import { OrderTicket } from "./OrderTicket";

const portfolio = {
  id: 7,
  name: "Practice",
  kind: "user",
  status: "active",
  starting_capital: "1000000.00",
  cash: "1000000.00",
  created_at: "2026-09-30T10:00:00Z",
};

const preview = {
  reference_price: "1250.0000",
  estimated_price: "1250.6500",
  slippage_pct: "0.0510",
  charges: { stt: "125.07", exchange_txn: "3.71", ipft: "0.13", sebi: "0.13", stamp_duty: "18.76", gst: "0.71", dp: "0.00", brokerage: "0.00" },
  charges_total: "148.51",
  cash_required: "125838.84",
  available_cash: "1000000.00",
  holding_qty: "0.00000000",
  data_quality: "live",
  market_open: true,
  fills_now: true,
  warnings: [],
};

function routes(overrides: Record<string, () => { status: number; body?: unknown }> = {}) {
  return mockFetch({
    "GET /api/v1/portfolios": () => ({ status: 200, body: [portfolio] }),
    "POST /api/v1/orders/preview": () => ({ status: 200, body: preview }),
    ...overrides,
  });
}

afterEach(() => vi.unstubAllGlobals());

describe("OrderTicket", () => {
  it("previews the cost once a quantity is entered", async () => {
    routes();
    renderWithPortfolio(<OrderTicket instrumentId={7} symbol="RELIANCE" />);
    await userEvent.type(screen.getByLabelText(/quantity/i), "100");
    await waitFor(() => expect(screen.getByText("₹1,250.65")).toBeInTheDocument());
    expect(screen.getByText("₹1,25,838.84")).toBeInTheDocument();
  });

  it("shows the charge breakdown from the server, component by component", async () => {
    routes();
    renderWithPortfolio(<OrderTicket instrumentId={7} symbol="RELIANCE" />);
    await userEvent.type(screen.getByLabelText(/quantity/i), "100");
    await waitFor(() => expect(screen.getByText("₹148.51")).toBeInTheDocument());
    await userEvent.click(screen.getByRole("button", { name: /charges/i }));
    expect(screen.getByText("₹125.07")).toBeInTheDocument(); // STT
    expect(screen.getByText("₹18.76")).toBeInTheDocument(); // stamp duty
  });

  it("says the order will fill now while the market is open", async () => {
    routes();
    renderWithPortfolio(<OrderTicket instrumentId={7} symbol="RELIANCE" />);
    await userEvent.type(screen.getByLabelText(/quantity/i), "100");
    await waitFor(() => expect(screen.getByText(/fill now/i)).toBeInTheDocument());
  });

  it("warns that the order will sit pending when the market is closed", async () => {
    routes({
      "POST /api/v1/orders/preview": () => ({
        status: 200,
        body: {
          ...preview,
          market_open: false,
          fills_now: false,
          warnings: ["The market is closed -- this order will stay pending until the next session opens."],
        },
      }),
    });
    renderWithPortfolio(<OrderTicket instrumentId={7} symbol="RELIANCE" />);
    await userEvent.type(screen.getByLabelText(/quantity/i), "100");
    await waitFor(() => expect(screen.getByText(/stay pending/i)).toBeInTheDocument());
  });

  it("shows a rejection in place of a total and refuses to place", async () => {
    routes({
      "POST /api/v1/orders/preview": () => ({
        status: 422,
        body: {
          error: {
            code: "order_rejected",
            message: "Not enough cash for this order: ₹1,25,838.84 needed, ₹100.00 available (short by ₹1,25,738.84).",
          },
        },
      }),
    });
    renderWithPortfolio(<OrderTicket instrumentId={7} symbol="RELIANCE" />);
    await userEvent.type(screen.getByLabelText(/quantity/i), "100");
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent(/not enough cash/i));
    expect(screen.getByRole("button", { name: /place order/i })).toBeDisabled();
  });

  it("places exactly what was previewed", async () => {
    const fetchMock = routes({
      "POST /api/v1/orders": () => ({
        status: 201,
        body: { order: { id: 11, status: "filled" }, fill: { price: "1250.6500" }, warnings: [] },
      }),
    });
    renderWithPortfolio(<OrderTicket instrumentId={7} symbol="RELIANCE" />);
    await userEvent.type(screen.getByLabelText(/quantity/i), "100");
    await waitFor(() => expect(screen.getByText("₹1,25,838.84")).toBeInTheDocument());
    await userEvent.click(screen.getByRole("button", { name: /place order/i }));

    await waitFor(() => {
      const call = fetchMock.mock.calls.find(([url]) => url === "/api/v1/orders");
      expect(call).toBeTruthy();
      expect(JSON.parse(String((call![1] as RequestInit).body))).toEqual({
        portfolio_id: 7,
        instrument_id: 7,
        side: "buy",
        type: "market",
        qty: "100",
        limit_price: null,
        validity: "DAY",
      });
    });
  });

  it("confirms a fill with the price it got", async () => {
    routes({
      "POST /api/v1/orders": () => ({
        status: 201,
        body: { order: { id: 11, status: "filled" }, fill: { price: "1250.6500" }, warnings: [] },
      }),
    });
    renderWithPortfolio(<OrderTicket instrumentId={7} symbol="RELIANCE" />);
    await userEvent.type(screen.getByLabelText(/quantity/i), "100");
    await waitFor(() => expect(screen.getByText("₹1,25,838.84")).toBeInTheDocument());
    await userEvent.click(screen.getByRole("button", { name: /place order/i }));
    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent(/filled/i));
  });

  it("requires a limit price for a limit order", async () => {
    routes();
    renderWithPortfolio(<OrderTicket instrumentId={7} symbol="RELIANCE" />);
    await userEvent.selectOptions(screen.getByLabelText(/order type/i), "limit");
    expect(screen.getByLabelText(/limit price/i)).toBeRequired();
  });

  it("sets a tenth of available cash with the helper", async () => {
    routes();
    renderWithPortfolio(<OrderTicket instrumentId={7} symbol="RELIANCE" />);
    await userEvent.type(screen.getByLabelText(/quantity/i), "1");
    await waitFor(() => expect(screen.getByText("₹1,250.65")).toBeInTheDocument());
    await userEvent.click(screen.getByRole("button", { name: /10\s*%/i }));
    // floor(0.10 × 1,000,000 / 1250.65) = 79
    expect(screen.getByLabelText(/quantity/i)).toHaveValue("79");
  });

  it("tells the user to create a portfolio when they have none", async () => {
    mockFetch({ "GET /api/v1/portfolios": () => ({ status: 200, body: [] }) });
    renderWithPortfolio(<OrderTicket instrumentId={7} symbol="RELIANCE" />);
    await waitFor(() => expect(screen.getByText(/create a portfolio/i)).toBeInTheDocument());
  });
});
```

- [ ] **Step 2: Run to verify failure**

Run: `cd frontend && npx vitest run src/components/OrderTicket.test.tsx`
Expected: FAIL — `./OrderTicket` does not exist.

- [ ] **Step 3: Implement**

`frontend/src/components/OrderTicket.tsx`. The structure:

```tsx
export function OrderTicket({ instrumentId, symbol }: { instrumentId: number; symbol: string }) {
  const { selectedId } = usePortfolio();
  const [side, setSide] = useState<OrderSide>("buy");
  const [type, setType] = useState<OrderType>("market");
  const [qty, setQty] = useState("");
  const [limitPrice, setLimitPrice] = useState("");
  const [validity, setValidity] = useState<Validity>("DAY");
  const [showCharges, setShowCharges] = useState(false);
  const queryClient = useQueryClient();

  // The body is built once and used for both the preview and the placement, so
  // what the user agreed to is exactly what gets sent.
  const body = useMemo<OrderIn | null>(() => {
    if (selectedId === null || qty.trim() === "") return null;
    if (type === "limit" && limitPrice.trim() === "") return null;
    return {
      portfolio_id: selectedId,
      instrument_id: instrumentId,
      side,
      type,
      qty: qty.trim(),
      limit_price: type === "limit" ? limitPrice.trim() : null,
      validity,
    };
  }, [selectedId, instrumentId, side, type, qty, limitPrice, validity]);

  // Debounced so typing a quantity does not fire a request per keystroke.
  const debounced = useDebouncedValue(body, 300);

  const preview = useQuery({
    queryKey: ["order-preview", debounced],
    queryFn: () => tradingApi.previewOrder(debounced!),
    enabled: debounced !== null,
    retry: false,
  });

  const place = useMutation({
    mutationFn: () => tradingApi.placeOrder(body!),
    onSuccess: () => {
      // Cash, holdings and the blotter all moved.
      void queryClient.invalidateQueries({ queryKey: ["portfolios"] });
      void queryClient.invalidateQueries({ queryKey: ["holdings"] });
      void queryClient.invalidateQueries({ queryKey: ["orders"] });
      setQty("");
    },
  });
  ...
}
```

Render, in order: a side toggle (two `aria-pressed` buttons), order-type and validity selects, a quantity field with the 10 % helper, a limit-price field shown only for limit orders and marked `required`, then the quote panel — estimated price, charges total with a disclosure that expands the per-component breakdown, total required, available cash, and the fill-or-pending sentence — then the warnings list, then the place button. The place button is disabled when `body === null`, while a preview is in flight, when the preview errored, or while placing. On success show a `role="status"` confirmation naming the status and, for a fill, the price.

Check `lib/useDebouncedValue.ts`'s actual signature before using it; if it only accepts primitives, debounce a serialised key and look the body up from state rather than changing that hook.

- [ ] **Step 4: Mount it on the stock page**

In `frontend/src/pages/StockPage.tsx`, place `<OrderTicket instrumentId={id} symbol={inst.symbol} />` in a right-hand column beside the chart on wide screens and below it on narrow ones — a `grid gap-4 lg:grid-cols-[2fr_1fr]` wrapper around the chart and the ticket. The spec calls the stock page and the ticket a single panel; keep them in one view rather than a modal.

- [ ] **Step 5: Run the tests**

Run: `cd frontend && npx vitest run && npx tsc --noEmit`
Expected: all eleven ticket tests pass, plus the pre-existing `StockPage.test.tsx` — which will need `GET /api/v1/portfolios` and possibly `POST /api/v1/orders/preview` added to its mock now that the page mounts the ticket. Add them to that test rather than making the ticket conditional.

- [ ] **Step 6: Commit**

```bash
git add frontend/src/components/OrderTicket.tsx frontend/src/components/OrderTicket.test.tsx \
  frontend/src/pages/StockPage.tsx frontend/src/pages/StockPage.test.tsx
git commit -m "feat(web): an order ticket that quotes from the engine, not from guesses"
```

---

## Task 11: The Watchlist screen

**Files:**
- Create: `frontend/src/pages/WatchlistPage.tsx`, `frontend/src/pages/WatchlistPage.test.tsx`
- Modify: `frontend/src/App.tsx`, `frontend/src/pages/StockPage.tsx`

**Interfaces:**
- Consumes: `tradingApi.watchlist`, `watch`, `unwatch` (Task 5); `marketDataApi.quotes`; `useLiveTicks`; the money helpers.
- Produces: `<WatchlistPage />` at `/watchlist`, and a "Watch"/"Unwatch" toggle on the stock page.

The table shows symbol, last price, day change and a remove button. Prices come from `marketDataApi.quotes` for the initial render and `useLiveTicks` thereafter, exactly as `HoldingsTable` layers them. The spec also wants a badge when a stock is recommended — that needs M3, so it is not built here.

- [ ] **Step 1: Write the failing tests**

`frontend/src/pages/WatchlistPage.test.tsx`:
```tsx
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { mockFetch } from "../test/fetchMock";
import { renderWithProviders } from "../test/renderApp";
import { WatchlistPage } from "./WatchlistPage";

const item = { instrument_id: 7, symbol: "RELIANCE", name: "Reliance Industries Ltd" };
const quotes = {
  quotes: [
    {
      instrument_id: 7,
      price: "1300.0000",
      close: "1250.0000",
      change_pct: "4.00",
      volume: 100,
      ts: "2026-09-30T04:05:00Z",
      source: "upstox_ws",
      mode: "live",
    },
  ],
  feed: {
    state: "live",
    source: "upstox_ws",
    mode: "live",
    since: null,
    detail: "",
    market_open: true,
    delayed: false,
    upstox_token_expires_on: null,
    upstox_token_days_left: null,
  },
};

afterEach(() => vi.unstubAllGlobals());

describe("WatchlistPage", () => {
  it("lists watched stocks with their price and day change", async () => {
    mockFetch({
      "GET /api/v1/watchlist": () => ({ status: 200, body: [item] }),
      "GET /api/v1/quotes?instrument_ids=7": () => ({ status: 200, body: quotes }),
    });
    renderWithProviders(<WatchlistPage />);
    await waitFor(() => expect(screen.getByRole("link", { name: "RELIANCE" })).toBeInTheDocument());
    expect(screen.getByText("₹1,300.00")).toBeInTheDocument();
    expect(screen.getByText("+4.00%")).toBeInTheDocument();
  });

  it("removes a stock and stops listing it", async () => {
    let items = [item];
    mockFetch({
      "GET /api/v1/watchlist": () => ({ status: 200, body: items }),
      "GET /api/v1/quotes?instrument_ids=7": () => ({ status: 200, body: quotes }),
      "DELETE /api/v1/watchlist/7": () => {
        items = [];
        return { status: 204 };
      },
    });
    renderWithProviders(<WatchlistPage />);
    await userEvent.click(await screen.findByRole("button", { name: /remove RELIANCE/i }));
    await waitFor(() => expect(screen.getByText(/nothing on your watchlist/i)).toBeInTheDocument());
  });

  it("invites the user to add something when the list is empty", async () => {
    mockFetch({ "GET /api/v1/watchlist": () => ({ status: 200, body: [] }) });
    renderWithProviders(<WatchlistPage />);
    await waitFor(() => expect(screen.getByText(/nothing on your watchlist/i)).toBeInTheDocument());
  });

  it("surfaces a failed removal", async () => {
    mockFetch({
      "GET /api/v1/watchlist": () => ({ status: 200, body: [item] }),
      "GET /api/v1/quotes?instrument_ids=7": () => ({ status: 200, body: quotes }),
      "DELETE /api/v1/watchlist/7": () => ({
        status: 404,
        body: { error: { code: "instrument_not_found", message: "Not on your watchlist" } },
      }),
    });
    renderWithProviders(<WatchlistPage />);
    await userEvent.click(await screen.findByRole("button", { name: /remove RELIANCE/i }));
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent(/not on your watchlist/i));
  });
});
```

- [ ] **Step 2: Run to verify failure**

Run: `cd frontend && npx vitest run src/pages/WatchlistPage.test.tsx`
Expected: FAIL — `./WatchlistPage` does not exist.

- [ ] **Step 3: Implement the page**

`frontend/src/pages/WatchlistPage.tsx`. The three-layer price resolution is the part worth specifying: a tick beats a quote, a quote beats nothing, and nothing shows a dash.

```tsx
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useMemo } from "react";
import { Link } from "react-router";
import { marketDataApi } from "../api/marketData";
import { tradingApi } from "../api/trading";
import { DASH, formatPct, formatPrice } from "../lib/money";
import { useLiveTicks } from "../lib/useLiveTicks";

export function WatchlistPage() {
  const queryClient = useQueryClient();
  const watchlist = useQuery({ queryKey: ["watchlist"], queryFn: () => tradingApi.watchlist() });
  const ids = useMemo(() => (watchlist.data ?? []).map((w) => w.instrument_id), [watchlist.data]);

  // The REST quotes fill the first render; the socket takes over from there.
  const quotes = useQuery({
    queryKey: ["quotes", ids],
    queryFn: () => marketDataApi.quotes(ids),
    enabled: ids.length > 0,
  });
  const { ticks } = useLiveTicks(ids);

  const remove = useMutation({
    mutationFn: (instrumentId: number) => tradingApi.unwatch(instrumentId),
    onSuccess: () => void queryClient.invalidateQueries({ queryKey: ["watchlist"] }),
  });

  const byId = useMemo(() => {
    const map = new Map<number, { price: string | null; changePct: string | null; mode: string | null }>();
    for (const q of quotes.data?.quotes ?? []) {
      map.set(q.instrument_id, { price: q.price, changePct: q.change_pct, mode: q.mode });
    }
    // A tick is newer than the quote that seeded the row, so it wins.
    for (const [id, tick] of Object.entries(ticks)) {
      map.set(Number(id), { price: tick.price, changePct: tick.changePct, mode: tick.mode });
    }
    return map;
  }, [quotes.data, ticks]);

  if (watchlist.isError) {
    return <p role="alert" className="text-rose-600">{(watchlist.error as Error).message}</p>;
  }
  const rows = watchlist.data ?? [];

  return (
    <section className="space-y-4">
      <h1 className="text-2xl font-semibold">Watchlist</h1>
      {remove.isError && <p role="alert" className="text-rose-600">{(remove.error as Error).message}</p>}
      {rows.length === 0 ? (
        <p className="text-slate-500">
          Nothing on your watchlist yet — open a stock and choose Watch to add it.
        </p>
      ) : (
        <div className="overflow-x-auto">
          <table className="w-full text-sm">
            <thead className="text-left text-slate-500">
              <tr>
                <th scope="col" className="py-2">Stock</th>
                <th scope="col" className="py-2 text-right">Last</th>
                <th scope="col" className="py-2 text-right">Day change</th>
                <th scope="col" className="py-2" />
              </tr>
            </thead>
            <tbody>
              {rows.map((row) => {
                const live = byId.get(row.instrument_id);
                const change = formatPct(live?.changePct ?? null);
                return (
                  <tr key={row.instrument_id} className="border-t border-slate-100">
                    <th scope="row" className="py-2 text-left font-normal">
                      <Link to={`/stocks/${row.instrument_id}`} className="font-medium text-emerald-700">
                        {row.symbol}
                      </Link>
                      <span className="ml-2 text-slate-500">{row.name}</span>
                      {live?.mode !== undefined && live.mode !== null && live.mode !== "live" && (
                        <span className="ml-2 rounded bg-amber-100 px-1.5 py-0.5 text-xs text-amber-800">
                          {live.mode}
                        </span>
                      )}
                    </th>
                    <td className="py-2 text-right">
                      {live?.price ? formatPrice(live.price) : DASH}
                    </td>
                    <td className={`py-2 text-right ${change.direction === "down" ? "text-rose-600" : change.direction === "up" ? "text-emerald-700" : ""}`}>
                      {change.text}
                    </td>
                    <td className="py-2 text-right">
                      <button
                        aria-label={`Remove ${row.symbol}`}
                        onClick={() => remove.mutate(row.instrument_id)}
                        disabled={remove.isPending}
                        className="rounded border border-slate-300 px-2 py-0.5 text-xs hover:bg-slate-100"
                      >
                        Remove
                      </button>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}
```

The remove button's accessible name carries the symbol so the test can target one row and a screen-reader user knows which stock they are about to drop.

- [ ] **Step 4: Add the watch toggle to the stock page**

On `StockPage`, add a button beside the symbol heading that reads "Watch" or "Unwatch" depending on whether this instrument is in the `["watchlist"]` query, calling `tradingApi.watch` / `unwatch` and invalidating that key. Reuse the existing watchlist query rather than adding a per-instrument endpoint.

- [ ] **Step 5: Route it and run**

Replace the `watchlist` `ComingSoonPage` route in `App.tsx`.

Run: `cd frontend && npx vitest run && npx tsc --noEmit`
Expected: all pass.

- [ ] **Step 6: Commit**

```bash
git add frontend/src/pages/WatchlistPage.tsx frontend/src/pages/WatchlistPage.test.tsx \
  frontend/src/pages/StockPage.tsx frontend/src/pages/StockPage.test.tsx frontend/src/App.tsx
git commit -m "feat(web): a watchlist with live prices and a watch toggle"
```

---

## Task 12: The Dashboard

**Files:**
- Modify: `frontend/src/pages/DashboardPage.tsx`
- Create: `frontend/src/pages/DashboardPage.test.tsx`

**Interfaces:**
- Consumes: `tradingApi.portfolio`, `holdings`, `orders` (Task 5); `usePortfolio` (Task 6); `<HoldingsTable>` (Task 7); `<OrdersTable>` (Task 8); `<MarketMood>` (existing).
- Produces: a Dashboard showing portfolio value, cash, unrealised and realised P&L, the top few holdings and the most recent orders, with `<MarketMood>` kept at the top.

The placeholder sentence ("Your practice portfolio will appear here once paper trading is available") goes — that is the line that sent you looking for data that was never going to appear.

**No equity curve and no "vs Nifty 50"** on this screen: both need `portfolio_snapshots`, which M2b adds. Rather than fake it, the screen says in one line that the equity curve arrives with the next milestone. A missing feature stated plainly is better than an empty chart that looks broken.

- [ ] **Step 1: Write the failing tests**

`frontend/src/pages/DashboardPage.test.tsx`:
```tsx
import { screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { mockFetch } from "../test/fetchMock";
import { renderWithPortfolio } from "../test/renderApp";
import { DashboardPage } from "./DashboardPage";

const portfolio = {
  id: 7,
  name: "Practice",
  kind: "user",
  status: "active",
  starting_capital: "1000000.00",
  cash: "987340.86",
  created_at: "2026-09-30T10:00:00Z",
};

const holding = {
  instrument_id: 7,
  symbol: "RELIANCE",
  qty: "10.00000000",
  avg_cost: "1250.6500",
  realised_pnl: "0.00",
  last_price: "1300.0000",
  market_value: "13000.00",
  unrealised_pnl: "493.50",
  data_quality: "live",
  opened_at: "2026-09-30T04:05:00Z",
};

function routes() {
  return mockFetch({
    "GET /api/v1/portfolios": () => ({ status: 200, body: [portfolio] }),
    "GET /api/v1/portfolios/7": () => ({ status: 200, body: portfolio }),
    "GET /api/v1/portfolios/7/holdings": () => ({ status: 200, body: [holding] }),
    "GET /api/v1/portfolios/7/orders": () => ({ status: 200, body: [] }),
    "GET /api/v1/market/mood": () => ({ status: 200, body: { as_of: null, points: [] } }),
  });
}

afterEach(() => vi.unstubAllGlobals());

describe("DashboardPage", () => {
  it("shows the portfolio's value and cash", async () => {
    routes();
    renderWithPortfolio(<DashboardPage />);
    await waitFor(() => expect(screen.getByText("₹10,00,340.86")).toBeInTheDocument());
    expect(screen.getByText("₹9,87,340.86")).toBeInTheDocument();
  });

  it("shows open positions", async () => {
    routes();
    renderWithPortfolio(<DashboardPage />);
    await waitFor(() => expect(screen.getByRole("link", { name: "RELIANCE" })).toBeInTheDocument());
  });

  it("no longer claims paper trading is unavailable", async () => {
    routes();
    renderWithPortfolio(<DashboardPage />);
    await waitFor(() => expect(screen.getByText("₹9,87,340.86")).toBeInTheDocument());
    expect(screen.queryByText(/once paper trading is available/i)).not.toBeInTheDocument();
  });

  it("says the equity curve is still to come rather than drawing an empty one", async () => {
    routes();
    renderWithPortfolio(<DashboardPage />);
    await waitFor(() => expect(screen.getByText(/equity curve/i)).toBeInTheDocument());
  });

  it("asks a new user to create a portfolio", async () => {
    mockFetch({
      "GET /api/v1/portfolios": () => ({ status: 200, body: [] }),
      "GET /api/v1/market/mood": () => ({ status: 200, body: { as_of: null, points: [] } }),
    });
    renderWithPortfolio(<DashboardPage />);
    await waitFor(() => expect(screen.getByText(/create a portfolio/i)).toBeInTheDocument());
  });
});
```

- [ ] **Step 2: Run to verify failure**

Run: `cd frontend && npx vitest run src/pages/DashboardPage.test.tsx`
Expected: FAIL — the placeholder text is still there and the figures are absent.

- [ ] **Step 3: Implement**

Rewrite `frontend/src/pages/DashboardPage.tsx`. It reuses Task 9's `valuation` helper rather than reimplementing the total — **export `valuation` from `PortfolioPage.tsx`** (or move it to `src/lib/valuation.ts` if you prefer it not to live in a page; either is fine, a second copy is not) so the two screens can never disagree about what a portfolio is worth.

```tsx
import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router";
import { tradingApi } from "../api/trading";
import { HoldingsTable } from "../components/HoldingsTable";
import { MarketMood } from "../components/MarketMood";
import { OrdersTable } from "../components/OrdersTable";
import { formatMoney, formatSignedMoney } from "../lib/money";
import { usePortfolio } from "../portfolio/PortfolioContext";
import { valuation } from "./PortfolioPage";

export function DashboardPage() {
  const { selectedId } = usePortfolio();

  const portfolio = useQuery({
    queryKey: ["portfolio", selectedId],
    queryFn: () => tradingApi.portfolio(selectedId!),
    enabled: selectedId !== null,
  });
  const holdings = useQuery({
    queryKey: ["holdings", selectedId],
    queryFn: () => tradingApi.holdings(selectedId!),
    enabled: selectedId !== null,
  });
  const orders = useQuery({
    queryKey: ["orders", selectedId, "all"],
    queryFn: () => tradingApi.orders(selectedId!),
    enabled: selectedId !== null,
  });

  if (selectedId === null) {
    return (
      <section className="space-y-4">
        <MarketMood />
        <p className="text-slate-500">Create a portfolio to start paper trading.</p>
      </section>
    );
  }

  const money = portfolio.data ? valuation(portfolio.data.cash, holdings.data ?? []) : null;
  const unrealised = formatSignedMoney(money?.unrealised ?? null);

  return (
    <section className="space-y-6">
      <MarketMood />
      {money && portfolio.data && (
        <dl className="grid grid-cols-2 gap-4 md:grid-cols-4">
          <div><dt className="text-sm text-slate-500">Portfolio value</dt><dd className="text-xl font-semibold">{formatMoney(money.total)}</dd></div>
          <div><dt className="text-sm text-slate-500">Cash</dt><dd className="text-xl">{formatMoney(portfolio.data.cash)}</dd></div>
          <div><dt className="text-sm text-slate-500">Unrealised</dt><dd className={`text-xl ${unrealised.direction === "down" ? "text-rose-600" : unrealised.direction === "up" ? "text-emerald-700" : ""}`}>{unrealised.text}</dd></div>
          <div><dt className="text-sm text-slate-500">Invested</dt><dd className="text-xl">{formatMoney(money.invested)}</dd></div>
        </dl>
      )}

      {/* Stated rather than drawn: an equity curve needs portfolio_snapshots,
          which the next milestone adds. An empty chart would read as broken. */}
      <p className="text-sm text-slate-600">
        The equity curve and the comparison against Nifty 50 arrive with the next milestone, once
        daily portfolio snapshots are recorded.
      </p>

      <div className="space-y-2">
        <div className="flex items-baseline justify-between">
          <h2 className="text-lg font-semibold">Open positions</h2>
          <Link to="/portfolio" className="text-sm text-emerald-700">View portfolio</Link>
        </div>
        <HoldingsTable holdings={holdings.data ?? []} limit={5} />
      </div>

      <div className="space-y-2">
        <div className="flex items-baseline justify-between">
          <h2 className="text-lg font-semibold">Recent orders</h2>
          <Link to="/orders" className="text-sm text-emerald-700">View all orders</Link>
        </div>
        <OrdersTable orders={orders.data ?? []} limit={5} />
      </div>
    </section>
  );
}
```

- [ ] **Step 4: Run the tests**

Run: `cd frontend && npx vitest run && npx tsc --noEmit`
Expected: all pass.

- [ ] **Step 5: Commit**

```bash
git add frontend/src/pages/DashboardPage.tsx frontend/src/pages/DashboardPage.test.tsx
git commit -m "feat(web): a dashboard that shows the portfolio instead of promising it"
```

---

## Task 13: The browser round trip

**Files:**
- Create: `frontend/e2e/trading.spec.ts`

**Interfaces:** consumes the whole stack. Produces no application code.

The existing specs (`e2e/auth.spec.ts`, `live-prices.spec.ts`, `market-data.spec.ts`) establish the pattern — read them first for how a user is signed up and how data is seeded. This spec proves the one path that matters: a person signs up, finds a stock, places an order, and sees it in their portfolio and blotter.

A caution learned in M1b: an e2e test can pass with its subject broken. Assert on figures, not just on the absence of errors — if the order fills, assert the holding's quantity and that cash went *down*; if the market is closed in the test environment, assert the order is pending and that cash fell by the reservation. The spec must handle both, because it runs at whatever time CI runs.

- [ ] **Step 1: Write the spec**

`frontend/e2e/trading.spec.ts`:
```ts
import { expect, test } from "@playwright/test";

// Signing up gives a clean account every run, so this spec never depends on
// state left by another. Follow the helper the other specs use.
test("place an order and see it in the portfolio and the blotter", async ({ page }) => {
  const email = `trader-${Date.now()}@example.com`;
  await page.goto("/signup");
  await page.getByLabel(/email/i).fill(email);
  await page.getByLabel(/password/i).fill("a-long-enough-password");
  await page.getByRole("button", { name: /sign up/i }).click();
  await expect(page.getByRole("heading", { name: /dashboard/i })).toBeVisible();

  // A new account has no portfolio yet.
  await page.getByRole("button", { name: /create a portfolio/i }).click();
  await expect(page.getByText("₹10,00,000.00")).toBeVisible();

  // Find a stock through the global search and open it.
  await page.getByRole("searchbox").fill("RELIANCE");
  await page.getByRole("option", { name: /RELIANCE/ }).first().click();
  await expect(page.getByRole("heading", { name: "RELIANCE" })).toBeVisible();

  // The ticket quotes before anything is placed.
  await page.getByLabel(/quantity/i).fill("1");
  await expect(page.getByText(/total required/i)).toBeVisible();
  const willFill = await page.getByText(/fill now/i).isVisible();

  await page.getByRole("button", { name: /place order/i }).click();
  await expect(page.getByRole("status")).toBeVisible();

  await page.getByRole("link", { name: /^Orders$/ }).click();
  const row = page.getByRole("row", { name: /RELIANCE/ });
  await expect(row).toBeVisible();

  if (willFill) {
    await expect(row).toContainText(/filled/i);
    await page.getByRole("link", { name: /^Portfolio$/ }).click();
    await expect(page.getByRole("row", { name: /RELIANCE/ })).toContainText("1");
    // Cash fell by the turnover plus charges, so it is no longer the full ten lakh.
    await expect(page.getByText("₹10,00,000.00")).toHaveCount(0);
  } else {
    // Outside market hours the order is correctly pending and cash is reserved.
    await expect(row).toContainText(/pending/i);
    await expect(page.getByRole("button", { name: /cancel/i })).toBeVisible();
    await page.getByRole("button", { name: /cancel/i }).click();
    await expect(page.getByRole("row", { name: /RELIANCE/ })).toContainText(/cancelled/i);
    // Cancelling released the reservation.
    await page.getByRole("link", { name: /^Portfolio$/ }).click();
    await expect(page.getByText("₹10,00,000.00")).toBeVisible();
  }
});
```

- [ ] **Step 2: Run it**

Run: `cd frontend && npx playwright test e2e/trading.spec.ts`
Expected: PASS. If the search box or signup fields have different accessible names, fix the spec to match the app — do not add test ids to the app for this.

The e2e environment needs a tradeable instrument with a price. Check how `e2e/live-prices.spec.ts` seeds one and follow it; if it relies on `make seed-demo`, note in your report whether this spec needs the same and whether `make check` already runs it.

- [ ] **Step 3: Commit**

```bash
git add frontend/e2e/trading.spec.ts
git commit -m "test(e2e): place an order through the browser and see it land"
```

---

## Task 14: Documentation and the gate

**Files:**
- Modify: `README.md`, `docs/superpowers/notes/2026-09-29-m2a-deferred.md`
- Create: `docs/superpowers/notes/2026-10-02-m2c-deferred.md`

- [ ] **Step 1: Drive it by hand**

With the stack up and a logged-in session, do what a user would: create a portfolio, search a stock, place a market buy, check the holding and the blotter, place a limit order away from the market, cancel it, confirm the cash came back, add and remove a watchlist entry, reset the portfolio. Paste the figures you saw into your report and check the arithmetic yourself: cash fell by turnover plus charges, the ticket's quoted total matched the fill's, and the cancel returned exactly the reserved amount.

**Outside market hours every order will be pending — that is correct**, and the thing to verify is that the screens say so rather than looking broken.

- [ ] **Step 2: Document the screens in the README**

Add a "Screens (M2c)" section after the paper-trading one: what each screen shows, that the order ticket's figures come from `POST /orders/preview` running the same calculation as the fill (and why that matters), that a pending order does not fill until M2b, and that the watchlist is per user rather than per portfolio.

- [ ] **Step 3: Record what M2c left**

`docs/superpowers/notes/2026-10-02-m2c-deferred.md`, carrying each item's reason, not just its title:

- **Equity curve and "vs Nifty 50"** on the Dashboard and Portfolio screens — needs `portfolio_snapshots` (M2b). The screens say so rather than drawing an empty chart.
- **Exit plans in the ticket** (target, stop, exit date) and the rupee loss-if-stop / gain-if-target readout — the engine cannot store or enforce them until M2b, and collecting a stop nothing honours would be a lie.
- **Recommendations and Track record screens**, the Arena leaderboard, the ticket's active-recommendation panel, and the Dashboard's "today's top picks" card (§8.1) — all need the recommendation engine, i.e. M3.
- **Circuit-band display** in the ticket — no ingested source carries circuit data.
- **Filter-by-trigger-reason** on Orders, and the `order_update` / `fill` WebSocket events — M2b. Today the screens refetch after a mutation, which is correct but means a fill triggered elsewhere is not seen until a refetch.
- **A recommended badge on the watchlist** — needs M3.
- **Closed-trade accounting.** The Portfolio screen lists fills, not round-trip trades, because no endpoint aggregates them. A trade-level view needs either a new endpoint or client-side matching of buys to sells.
- **Cumulative charges per portfolio** — still unexposed; it is in the M2a note and now has a screen that would show it.

Then update `docs/superpowers/notes/2026-09-29-m2a-deferred.md`: strike the entries this milestone closed (the `HoldingOut.data_quality` label landed in M2a's fix round; the watchlist API now exists) and leave the rest.

- [ ] **Step 4: Full gate**

Run `make check` from the repo root, with any containerised API stopped first.
Expected: green, with `paperbull.trading` and `paperbull.market_data` both at or above 90 % line coverage. Record in your report: backend test count, the coverage figure for each package, frontend test count, and the e2e count.

- [ ] **Step 5: Commit**

```bash
git add README.md docs/superpowers/notes
git commit -m "docs: document the trading screens and record M2c's deferred items"
```

---

## Definition of done

1. `make check` passes: ruff, `mypy --strict`, the backend suite with ≥ 90 % coverage on `paperbull.trading` and `paperbull.market_data`, `tsc --noEmit`, the Vitest suite and the Playwright specs.
2. A new account can, in a browser: create a portfolio, search for a stock, see a quoted price with a charge breakdown before committing, place a market buy, and see the resulting holding and fill.
3. The ticket's quoted estimated price and charges total equal the fill's actual price and charges total — asserted in `test_previewing_an_order_returns_the_figures_the_fill_will_use`, which is the whole justification for Task 2's refactor.
4. A limit order away from the market is accepted, shows as pending with its reserved cash, can be cancelled, and the cancel returns exactly the amount reserved.
5. Every screen that can show a pending order says plainly that nothing fills it in this milestone.
6. A holding with no known price shows dashes, never ₹0.00, and a delayed price is labelled delayed.
7. The watchlist round-trips per user, survives switching portfolios, and registers tick-store interest only for instruments that exist.
8. Ownership is enforced on every new route: previewing or trading against another user's portfolio is a 403, and one user's watchlist is invisible to another.
9. Every mutating route requires a CSRF token, with a test that proves it.
10. No money arithmetic that is stored or sent was computed in TypeScript — the only client-side computation is display-only market value and unrealised P&L, derived from a server-supplied price.

---

## Task 15: Show a price when the market is closed

> **Ordering: execute this after Task 4 and before Task 5.** It is numbered last so the
> earlier task numbers stay stable, but every frontend task that shows a price depends on
> it. Added after the plan was written, in response to the screens showing nothing outside
> market hours.

**Files:**
- Create: `backend/src/paperbull/market_data/last_known.py`, `backend/tests/market_data/test_last_known.py`
- Modify: `backend/src/paperbull/market_data/live_routes.py`, `backend/src/paperbull/trading/routes.py`
- Test: `backend/tests/api/test_live_api.py`, `backend/tests/api/test_trading_api.py`

**Interfaces:**
- Consumes: `TickStore.get_many` (`market_data/live/store.py`), `Quote`, `CandleDaily`.
- Produces `paperbull.market_data.last_known`:
  - `async def last_known_quotes(session, store, instrument_ids: Sequence[int], *, as_of: date) -> dict[int, Quote]`

### The problem

The Indian market is open for six and a quarter hours on roughly 250 days a year, so **a user is looking at a closed market most of the time**. Right now the screens show nothing then:

- `GET /quotes` (`live_routes.py:159`) reads only the tick store and silently **omits** any instrument without a cached tick. The tick store's TTL is `live_quote_ttl_seconds` = 900, so fifteen minutes after the last tick the response is an empty list.
- `GET /instruments/{id}/quote` returns **404 "No live price for instrument N yet"** for a stock whose close is sitting in Postgres.
- `HoldingOut.last_price` reads only the tick store, so `market_value` and `unrealised_pnl` come back `null` — the M2a deferred note records this and asks for a *batched* fallback.

Meanwhile the trading engine already does the right thing: `trading/pricing.py:reference_quote` falls back to the last stored daily close, labelled delayed. So PaperBull can **price a fill** against a closed market but cannot **show** that price. This task closes that gap, which is also what every brokerage app does.

### The approach, and the one rule

**Synthesise a `Quote` from the last daily candle.** Not a new response shape, not a new field — the same frozen dataclass the tick store returns. Every existing serialiser (`_quote_out`, `HoldingOut`) then works unchanged, `Quote.change_pct` computes the real day change from the candle's own `prev_close`, and the frontend's existing "amber chip when `mode != 'live'`" handling applies for free.

**The rule: a fallback price is never labelled live.** `mode="delayed"` and `source="eod_close"`, matching `reference_quote` exactly. A closed-market price is honest and useful; a closed-market price wearing a green badge is a lie, and the spec forbids it. The `ts` carries the candle's own close instant so a client can say "as of the 1 Oct close" rather than implying it is current.

- [ ] **Step 1: Write the failing tests**

`backend/tests/market_data/test_last_known.py`:
```python
from datetime import UTC, date, datetime
from decimal import Decimal

from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.last_known import last_known_quotes
from paperbull.market_data.live.store import Quote, TickStore
from paperbull.platform.clock import FakeClock

NOW = datetime(2026, 10, 2, 5, 0, tzinfo=UTC)
AS_OF = date(2026, 10, 2)


def candle(instrument_id: int, day: date, close: str, prev_close: str) -> CandleDaily:
    return CandleDaily(
        instrument_id=instrument_id,
        trade_date=day,
        open=Decimal(close),
        high=Decimal(close),
        low=Decimal(close),
        close=Decimal(close),
        prev_close=Decimal(prev_close),
        volume=1_000,
        turnover=Decimal("1000000"),
        source="nse_bhavcopy",
    )


async def test_a_live_tick_wins_over_a_stored_close(db_session, redis_client) -> None:
    store = TickStore(redis_client, FakeClock(NOW))
    await store.publish(
        [
            Quote(
                instrument_id=1,
                last_price=Decimal("1300.00"),
                close_price=Decimal("1250.00"),
                volume=5,
                ts=NOW,
                source="upstox_ws",
                mode="live",
            )
        ]
    )
    db_session.add(candle(1, date(2026, 10, 1), "1250.00", "1200.00"))
    await db_session.flush()

    found = await last_known_quotes(db_session, store, [1], as_of=AS_OF)
    assert found[1].last_price == Decimal("1300.00")
    assert found[1].mode == "live"


async def test_with_no_tick_the_last_close_is_used_and_labelled_delayed(
    db_session, redis_client
) -> None:
    store = TickStore(redis_client, FakeClock(NOW))
    db_session.add(candle(1, date(2026, 10, 1), "1250.00", "1200.00"))
    await db_session.flush()

    found = await last_known_quotes(db_session, store, [1], as_of=AS_OF)
    assert found[1].last_price == Decimal("1250.00")
    # Never live: a stored close is not a stream.
    assert found[1].mode == "delayed"
    assert found[1].source == "eod_close"


async def test_the_day_change_comes_from_the_candles_own_previous_close(
    db_session, redis_client
) -> None:
    store = TickStore(redis_client, FakeClock(NOW))
    db_session.add(candle(1, date(2026, 10, 1), "1250.00", "1200.00"))
    await db_session.flush()

    found = await last_known_quotes(db_session, store, [1], as_of=AS_OF)
    # (1250 - 1200) / 1200 = 4.1666... -> 4.17
    assert found[1].change_pct == Decimal("4.17")


async def test_the_most_recent_close_wins_and_the_future_is_ignored(
    db_session, redis_client
) -> None:
    store = TickStore(redis_client, FakeClock(NOW))
    db_session.add(candle(1, date(2026, 9, 30), "1100.00", "1050.00"))
    db_session.add(candle(1, date(2026, 10, 1), "1250.00", "1100.00"))
    # Dated after `as_of`: must not be used, so a backfill cannot leak a price
    # from the future into a historical view.
    db_session.add(candle(1, date(2026, 10, 5), "9999.00", "1250.00"))
    await db_session.flush()

    found = await last_known_quotes(db_session, store, [1], as_of=AS_OF)
    assert found[1].last_price == Decimal("1250.00")


async def test_an_instrument_with_no_price_at_all_is_absent(db_session, redis_client) -> None:
    store = TickStore(redis_client, FakeClock(NOW))
    found = await last_known_quotes(db_session, store, [42], as_of=AS_OF)
    assert found == {}


async def test_a_mix_of_ticked_and_unticked_instruments_all_resolve(
    db_session, redis_client
) -> None:
    store = TickStore(redis_client, FakeClock(NOW))
    await store.publish(
        [
            Quote(
                instrument_id=1,
                last_price=Decimal("1300.00"),
                close_price=Decimal("1250.00"),
                volume=5,
                ts=NOW,
                source="upstox_ws",
                mode="live",
            )
        ]
    )
    db_session.add(candle(2, date(2026, 10, 1), "500.00", "490.00"))
    db_session.add(candle(3, date(2026, 10, 1), "75.50", "75.00"))
    await db_session.flush()

    found = await last_known_quotes(db_session, store, [1, 2, 3, 4], as_of=AS_OF)
    assert set(found) == {1, 2, 3}
    assert found[1].mode == "live"
    assert found[2].last_price == Decimal("500.00")
    assert found[3].last_price == Decimal("75.50")


async def test_many_unticked_instruments_cost_one_query(db_session, redis_client) -> None:
    """A holdings or watchlist screen must not issue a query per row."""
    from sqlalchemy import event

    store = TickStore(redis_client, FakeClock(NOW))
    for i in range(1, 11):
        db_session.add(candle(i, date(2026, 10, 1), "100.00", "99.00"))
    await db_session.flush()

    statements: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001
        statements.append(statement)

    engine = db_session.get_bind().engine
    event.listen(engine, "before_cursor_execute", record)
    try:
        found = await last_known_quotes(db_session, store, list(range(1, 11)), as_of=AS_OF)
    finally:
        event.remove(engine, "before_cursor_execute", record)

    assert len(found) == 10
    selects = [s for s in statements if "candles_daily" in s.lower()]
    assert len(selects) == 1, f"expected one candle query, got {len(selects)}"


async def test_duplicate_ids_are_asked_for_once(db_session, redis_client) -> None:
    store = TickStore(redis_client, FakeClock(NOW))
    db_session.add(candle(1, date(2026, 10, 1), "1250.00", "1200.00"))
    await db_session.flush()

    found = await last_known_quotes(db_session, store, [1, 1, 1], as_of=AS_OF)
    assert set(found) == {1}
```

- [ ] **Step 2: Run to verify failure**

Run: `cd backend && uv run pytest tests/market_data/test_last_known.py -v`
Expected: FAIL — `paperbull.market_data.last_known` does not exist.

- [ ] **Step 3: Implement the resolver**

`backend/src/paperbull/market_data/last_known.py`:
```python
"""The last price we can honestly show for an instrument.

The NSE cash market is open for six and a quarter hours on about 250 days a
year, so a user is usually looking at a closed market -- and the tick store
keeps a quote for only `live_quote_ttl_seconds`. Reading it alone therefore
shows nothing most of the time, which is why every screen needs this instead.

The trading engine already solved the single-instrument case in
`trading/pricing.py:reference_quote`; this is the batched form the screens
need, and it labels its fallback the same way: a stored close is `delayed`,
never `live`.
"""

from collections.abc import Sequence
from datetime import UTC, date, datetime
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.calendar.domain import REGULAR_CLOSE
from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.live.store import Quote, TickStore
from paperbull.platform.clock import IST

EOD_SOURCE = "eod_close"


def _close_instant(day: date) -> datetime:
    """The day's regular close, as a UTC instant.

    Cosmetic precision: this timestamp exists so a client can say "as of the
    1 Oct close" rather than implying the price is current. It deliberately
    uses the regular close rather than looking up a special session's own
    hours -- it labels a day, not a tick.
    """
    return datetime.combine(day, REGULAR_CLOSE, tzinfo=IST).astimezone(UTC)


async def last_known_quotes(
    session: AsyncSession,
    store: TickStore,
    instrument_ids: Sequence[int],
    *,
    as_of: date,
) -> dict[int, Quote]:
    """A live tick where we have one, the last stored close otherwise.

    An instrument with neither is absent from the result rather than present
    with a zero -- a missing price is not a zero price, and every caller has
    to render that difference.
    """
    ids = list(dict.fromkeys(instrument_ids))
    if not ids:
        return {}

    quotes = dict(await store.get_many(ids))
    missing = [i for i in ids if i not in quotes]
    if not missing:
        return quotes

    # One query for every instrument that had no tick, however many that is:
    # `DISTINCT ON` is Postgres's "latest row per group", so a holdings or
    # watchlist screen costs one round trip rather than one per row.
    rows = await session.execute(
        select(
            CandleDaily.instrument_id,
            CandleDaily.trade_date,
            CandleDaily.close,
            CandleDaily.prev_close,
            CandleDaily.volume,
        )
        .where(CandleDaily.instrument_id.in_(missing), CandleDaily.trade_date <= as_of)
        .order_by(CandleDaily.instrument_id, CandleDaily.trade_date.desc())
        .distinct(CandleDaily.instrument_id)
    )
    for instrument_id, trade_date, close, prev_close, volume in rows:
        quotes[instrument_id] = Quote(
            instrument_id=instrument_id,
            last_price=Decimal(close),
            # The candle's own previous close, so `Quote.change_pct` reports the
            # real day change exactly as it would for a live tick.
            close_price=None if prev_close is None else Decimal(prev_close),
            volume=volume,
            ts=_close_instant(trade_date),
            source=EOD_SOURCE,
            mode="delayed",
        )
    return quotes
```

- [ ] **Step 4: Use it in the three places that read the tick store directly**

**`GET /quotes`** (`market_data/live_routes.py`) — replace `found = await store.get_many(ids)` with:
```python
    found = await last_known_quotes(
        db, store, ids, as_of=clock.now().astimezone(IST).date()
    )
```
Nothing else in that route changes: `_quote_out` already renders a `Quote`, and the `feed` block still reports the *stream's* state, which is a separate question from whether an individual price is fresh.

**`GET /instruments/{instrument_id}/quote`** — it currently 404s when the store is empty. Use the resolver, and keep the 404 only for an instrument with no price at all:
```python
    found = await last_known_quotes(
        db, store, [instrument_id], as_of=clock.now().astimezone(IST).date()
    )
    quote = found.get(instrument_id)
    if quote is None:
        raise InstrumentNotFound(f"No price for instrument {instrument_id} yet")
    return _quote_out(quote)
```

**`HoldingOut`** (`trading/routes.py`, `_holdings_out`) — swap `store.get_many` for `last_known_quotes`. This closes the M2a deferred item: a holding now shows `market_value` and `unrealised_pnl` against the last close when the market is shut, with `data_quality` reporting `delayed`. Keep all three `None` together when the instrument has no price at all; the existing test for that must still pass unchanged.

- [ ] **Step 5: Write the route tests**

Append to `backend/tests/api/test_live_api.py`:
```python
async def test_quotes_fall_back_to_the_last_close_when_the_market_is_shut(
    api, db_session, redis_client
) -> None:
    """The common case: no tick cached, but a stored close exists. A screen must
    show that price rather than nothing.
    """
    await signup(api.client, "a@example.com")
    inst = await seed_instrument_with_candle(api, db_session)

    body = (await api.client.get(f"/api/v1/quotes?instrument_ids={inst.id}")).json()
    assert len(body["quotes"]) == 1
    quote = body["quotes"][0]
    assert quote["price"] is not None
    assert quote["mode"] == "delayed"
    assert quote["source"] == "eod_close"


async def test_a_single_quote_no_longer_404s_on_a_closed_market(
    api, db_session, redis_client
) -> None:
    await signup(api.client, "a@example.com")
    inst = await seed_instrument_with_candle(api, db_session)

    response = await api.client.get(f"/api/v1/instruments/{inst.id}/quote")
    assert response.status_code == 200, response.text
    assert response.json()["mode"] == "delayed"


async def test_an_instrument_with_no_price_at_all_still_404s(api, db_session) -> None:
    """The honest case is preserved: no tick and no candle is genuinely no price."""
    await signup(api.client, "a@example.com")
    inst = await seed_instrument_without_any_price(api, db_session)

    response = await api.client.get(f"/api/v1/instruments/{inst.id}/quote")
    assert response.status_code == 404
```
Read `tests/api/test_live_api.py` first and reuse its existing seeding helpers; add the two named above only if nothing equivalent exists, and follow the file's own naming.

Append to `backend/tests/api/test_trading_api.py`:
```python
async def test_a_holding_is_valued_against_the_last_close_when_the_market_is_shut(
    api: ApiHarness, db_session, redis_client
) -> None:
    """Previously `market_value` came back null outside market hours, because the
    holdings route read only the tick store. A position must still be worth
    something when the market is closed -- labelled delayed, never live.
    """
    from paperbull.market_data.live.store import TickStore

    signed_up = await signup(api.client, "a@example.com")
    csrf = signed_up["csrf_token"]
    portfolio = await create_portfolio(api, csrf)
    inst = await seed_tradeable_instrument(api, db_session, redis_client)
    placed = await api.client.post(
        "/api/v1/orders",
        json={
            "portfolio_id": portfolio["id"],
            "instrument_id": inst.id,
            "side": "buy",
            "type": "market",
            "qty": "10",
            "validity": "DAY",
        },
        headers={"X-CSRF-Token": csrf},
    )
    assert placed.status_code == 201, placed.text

    # Drop the cached tick: this is the state fifteen minutes after any close.
    await TickStore(redis_client, api.clock).publish([])
    await redis_client.delete(f"pb:ltp:{inst.id}")

    holdings = (
        await api.client.get(f"/api/v1/portfolios/{portfolio['id']}/holdings")
    ).json()
    assert len(holdings) == 1
    assert holdings[0]["last_price"] is not None
    assert holdings[0]["market_value"] is not None
    assert holdings[0]["unrealised_pnl"] is not None
    assert holdings[0]["data_quality"] == "delayed"
```

- [ ] **Step 6: Run the gate and regenerate types**

Run: `cd backend && uv run pytest -v && uv run mypy && uv run ruff check . && uv run ruff format --check .`
Every pre-existing test must still pass **unchanged** — in particular the holdings test asserting all three fields are `None` for an instrument with no price at all, which must keep passing because that case is unaffected.

Then from the repo root: `make api-types`. The response shapes do not change, so expect no schema diff; if `schema.ts` does change, say what changed and why in your report.

- [ ] **Step 7: Commit**

```bash
git add backend/src/paperbull/market_data/last_known.py backend/tests/market_data/test_last_known.py \
  backend/src/paperbull/market_data/live_routes.py backend/src/paperbull/trading/routes.py \
  backend/tests/api frontend/src/api
git commit -m "feat(market-data): show the last close when the market is shut"
```
