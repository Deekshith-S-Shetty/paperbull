# M2b — Session-Open Fills and Exit Plans Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make a pending order actually fill, and make an exit plan actually fire — session-open fills for orders queued while the market was shut, and stop-loss / target / exit-date triggers evaluated on every tick with restart reconciliation.

**Architecture:** The fill decision stays a pure function over a price and an order, so the three callers that now exist (immediate placement, session open, trigger) share one rule rather than three. Triggers hook the streamer's existing tick publish path behind a Redis membership check, so a tick for an instrument nobody has a plan on costs no database work. Concurrency is the spec's: `SELECT … FOR UPDATE` on the holding, plus a partial unique index that makes "one active trigger order per plan" a schema guarantee rather than a hope.

**Tech Stack:** Python 3.12, FastAPI, SQLAlchemy 2 async, Alembic, PostgreSQL + TimescaleDB, Redis, Celery + Beat (IST crontabs), pytest + Hypothesis + testcontainers, ruff, `mypy --strict`. Frontend: React 19, Vite, TypeScript strict, TanStack Query 5, Tailwind 4, Vitest + RTL, Playwright; API types generated into `frontend/src/api/schema.ts` by `make api-types`.

**Spec:** `docs/superpowers/specs/2026-09-14-paperbull-design.md` — §4.2 (fill rules), §4.3 (exit plans), §4.7 (invariants). Read §4 in full before Task 1.

**Scope note:** M2b is the trigger engine. `portfolio_snapshots`, the Nifty 50 benchmark, the equity curve, the live `order_update` / `fill` WebSocket events and the trigger-reason filter on Orders are **M2d**, planned separately. The Dashboard and Portfolio screens currently say the equity curve "arrives with the next milestone"; that sentence stays true and untouched by this plan.

## Global Constraints

These bind every task. Values are copied verbatim from the spec.

- **Money and quantities are `Decimal` end to end**, with explicit `ROUND_HALF_UP`. Each charge component is quantized to paise before the total is summed.
- **Cash is derived by summing `cash_ledger`, never stored.** Ledger types: `initial`, `buy`, `sell`, `charges`, `dividend`, `reserve`, `release`, `reset`.
- **Invariants (§4.7), enforced by property tests:** cash never negative; holding qty = Σ buy fill qty − Σ sell fill qty; ledger sums to derived cash balance; **no order filled twice; no holding closed twice.**
- **Slippage (market orders):** `0.05% + 10% × (order_value / ADTV_20d)`, capped at 3 %. Limit orders have no slippage.
- **Stop-loss fill:** `LTP − slippage`; **if the session opens below the stop, at the open.** **Target fill:** `LTP`; if the session opens above the target, at the open.
- **Exit date:** market sell at **15:20 IST on the last trading day ≤ exit date**.
- **Stop and target inside the same candle (candle-only data): assume stop first (pessimistic).**
- **One exit plan per holding** (stop-loss, target, exit date — each optional).
- **Concurrency:** `SELECT … FOR UPDATE` on the holding, plus a unique constraint on one active trigger order per exit plan. A racing manual sell gets "holding already closed".
- **Reconciliation:** on streamer restart, replay 1-minute candles since the last evaluation, fire missed triggers, mark those fills `reconciled`.
- **A trigger creates a normal market sell order with `trigger_reason`.**
- **Partial fills are not supported** (all-or-nothing).
- **The Upstox broker token lives only in server environment variables** — never sent to the browser, never logged, never in an exception message.
- **Live data status must be honest:** green only while a real-time stream delivers, amber on any fallback, red when stale, grey when the market is closed. Synthetic or delayed prices are never presented or stored as live.
- TypeScript strict: no `any`, no non-null assertions, no casts to dodge a type. `mypy --strict` and `ruff` clean.
- Tests must be non-vacuous. For every test, break the thing it covers and confirm the test fails; report the specific mutation used.

## Not built, and deliberately so

**The circuit-band rules in §4.2 and §4.3 cannot be implemented in this milestone** and must be recorded in the deferred note rather than quietly skipped:

- §4.2 "Buy while at upper circuit / sell while at lower circuit → not filled; stays pending"
- §4.3 "If the circuit lock prevents a triggered sell, the order stays pending and retries each tick"

No ingested source carries circuit data. M2a already deferred the §4.1 half of this for the same reason (`trading/validation.py:8` carries the comment). Task 16 records both halves explicitly. **Do not write code that pretends to check a circuit band**, and do not silently omit the requirement — a dropped requirement and a deferred one look identical in the code and opposite on the record.

## File Structure

**Backend — new files:**

| File | Responsibility |
|---|---|
| `backend/src/paperbull/trading/exit_plans.py` | The `ExitPlan` model's service layer: create, keep-or-replace, clear, and the Redis watch-set maintenance that keeps the tick path cheap. |
| `backend/src/paperbull/trading/triggers.py` | Pure trigger evaluation (§4.3's table) plus the locked execution path that turns a fired trigger into a market sell order with `trigger_reason`. |
| `backend/src/paperbull/trading/opening.py` | Resolving a session's **opening** price, which is a different question from "the current price" and is what §4.2 and §4.3 fill against. |
| `backend/src/paperbull/trading/sweeps.py` | The two scheduled sweeps — session-open fills and exit-date triggers — as plain async functions a Celery task wraps. |
| `backend/src/paperbull/trading/reconcile.py` | Streamer-restart reconciliation over `candles_1m`. |
| `backend/alembic/versions/0016_exit_plans.py` | `exit_plans` table, the FK on `orders.exit_plan_id`, and the partial unique index enforcing one active trigger order per plan. |

**Backend — modified:**

| File | Change |
|---|---|
| `trading/models.py` | Add the `ExitPlan` model. |
| `trading/pricing.py:41,59` | `align_to_tick` / `apply_slippage` reject an unrecognised direction instead of silently treating it as sell/down. |
| `trading/portfolios.py:67` | `reset_portfolio` cancels pending orders before archiving. |
| `trading/routes.py` | Exit-plan routes and the `ExitPlanOut` / `ExitPlanIn` schemas. |
| `market_data/live/streamer.py:134` | The trigger hook on the tick publish path. |
| `worker/tasks.py`, `worker/celery_app.py` | Register and schedule `expire_due_orders`, the session-open sweep, and the exit-date sweep. |

**Frontend — modified:** `components/OrderTicket.tsx` (exit-plan fields, keep/replace), `api/trading.ts` (three methods), plus their tests.

**Why `triggers.py` is separate from `exit_plans.py`:** the plan is a user's stored intent and changes only when they edit it; the trigger is a market event evaluated thousands of times a session. They have different callers, different test shapes and different performance constraints, and the one file that tried to be both would be read by every reviewer of either.

---

### Task 1: Make a mispriced direction impossible, not just unlikely

**Files:**
- Modify: `backend/src/paperbull/trading/pricing.py:41-72`
- Test: `backend/tests/trading/test_pricing.py`

**Interfaces:**
- Consumes: nothing from earlier tasks.
- Produces: `align_to_tick(price: Decimal, tick: Decimal | None, *, direction: str) -> Decimal` and `apply_slippage(price: Decimal, fraction: Decimal, *, side: str) -> Decimal`, both now raising `ValueError` on an unrecognised value.

M2a's deferred note flags this as the one correctness item to fix *before* M2b builds on it: both functions take a bare `str` and treat anything they do not recognise as sell/down. Every caller today passes an enum constant, so nothing is wrong yet — but this milestone adds trigger callers, and the consequence of a typo there is a **silently mispriced fill**, which is out of all proportion to the size of the guard.

- [ ] **Step 1: Write the failing tests**

Add to `backend/tests/trading/test_pricing.py`:

```python
import pytest

from paperbull.trading.pricing import align_to_tick, apply_slippage


def test_align_to_tick_refuses_an_unknown_direction() -> None:
    # Not "defaults to down": a direction this function does not understand is a
    # programming error, and rounding a price the wrong way is invisible in the
    # output. M2b's trigger paths are new callers passing a direction through.
    with pytest.raises(ValueError, match="direction"):
        align_to_tick(Decimal("100.07"), Decimal("0.05"), direction="downwards")


def test_apply_slippage_refuses_an_unknown_side() -> None:
    with pytest.raises(ValueError, match="side"):
        apply_slippage(Decimal("100.00"), Decimal("0.001"), side="short")
```

- [ ] **Step 2: Run to verify failure**

Run: `cd backend && uv run pytest tests/trading/test_pricing.py -k "refuses" -v`
Expected: FAIL — both currently return a value instead of raising.

- [ ] **Step 3: Add the guards**

In `align_to_tick`, before the rounding branch:

```python
    if direction not in ("up", "down"):
        raise ValueError(f"align_to_tick: unknown direction {direction!r}")
```

In `apply_slippage`, before the sign branch:

```python
    if side not in (OrderSide.BUY, OrderSide.SELL):
        raise ValueError(f"apply_slippage: unknown side {side!r}")
```

Use whatever the existing comparison constants are — read the current bodies and match them exactly rather than assuming the string literals above.

- [ ] **Step 4: Run the trading suite**

Run: `cd backend && uv run pytest tests/trading -q`
Expected: PASS, all of it. If an existing caller breaks, that caller was passing something unrecognised and the guard just found a real bug — fix the caller, do not widen the guard.

- [ ] **Step 5: Commit**

```bash
git add backend/src/paperbull/trading/pricing.py backend/tests/trading/test_pricing.py
git commit -m "fix(trading): refuse a direction these functions do not understand"
```

---

### Task 2: Schedule `expire_due_orders`, so DAY and GTC mean something

**Files:**
- Modify: `backend/src/paperbull/worker/tasks.py`, `backend/src/paperbull/worker/celery_app.py`
- Test: `backend/tests/worker/test_tasks.py`

**Interfaces:**
- Consumes: `expire_due_orders(session: AsyncSession, clock: Clock) -> int` (exists, `trading/orders.py:191`).
- Produces: a Celery task named `paperbull.expire_orders`.

`expire_due_orders` exists, is tested, releases reserved cash, and holds the portfolio-then-order lock order the rest of the engine uses. **Nothing calls it.** So a DAY order placed today is still `pending` next week and its cash is still reserved. This is the smallest task in the milestone and closes a live correctness gap on its own.

- [ ] **Step 1: Write the failing test**

Add to `backend/tests/worker/test_tasks.py` (match the file's existing fixture style — read a neighbouring test first):

```python
async def test_expire_orders_task_is_registered_and_expires_due_orders(
    db_session, clock
) -> None:
    # The task exists so Beat has something to call. The expiry logic itself is
    # covered in tests/trading/test_orders.py; what this pins is the wiring,
    # which is the part that was missing.
    from paperbull.worker.tasks import JOBS

    assert "expire_orders" in JOBS
```

- [ ] **Step 2: Run to verify failure**

Run: `cd backend && uv run pytest tests/worker/test_tasks.py -k expire -v`
Expected: FAIL — `KeyError` / assertion, the key is absent.

- [ ] **Step 3: Register the job and schedule it**

In `worker/tasks.py`, alongside `_purge_sessions`:

```python
async def _expire_orders(session: AsyncSession, deps: JobDeps, day: date) -> str:
    expired = await expire_due_orders(session, deps.clock)
    return f"expired {expired} orders"
```

Add `"expire_orders": _expire_orders` to the `JOBS` dict, importing `expire_due_orders` from `paperbull.trading.orders`.

In `worker/celery_app.py`'s beat schedule:

```python
    # Every ten minutes through the session and once after close. A DAY order
    # expires at 15:30, so the 15:40 run is the one that matters; the rest keep
    # a GTC order's 30-day expiry from lingering a whole day, and keep reserved
    # cash from sitting against an order that can no longer fill.
    "expire-orders": {
        "task": "paperbull.expire_orders",
        "schedule": crontab(minute="*/10", hour="9-15"),
    },
    "expire-orders-after-close": {
        "task": "paperbull.expire_orders",
        "schedule": crontab(minute=40, hour=15),
    },
```

Check how the existing entries name their tasks (`paperbull.eod_ingest` etc.) and follow that convention exactly — the prefix comes from how `JOBS` keys are registered, so read `run_scheduled` before guessing.

- [ ] **Step 4: Run**

Run: `cd backend && uv run pytest tests/worker -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add backend/src/paperbull/worker backend/tests/worker
git commit -m "feat(worker): schedule order expiry, so DAY and GTC are enforced"
```

---

### Task 3: A reset must not leave orders that can now fill

**Files:**
- Modify: `backend/src/paperbull/trading/portfolios.py:67-81`
- Test: `backend/tests/trading/test_portfolios.py`

**Interfaces:**
- Consumes: `cancel_order(session, clock, *, order) -> Order` (`trading/orders.py:155`).
- Produces: `reset_portfolio` unchanged in signature; pending orders on the archived portfolio are cancelled and their reserved cash released.

M2a's note: `reset_portfolio` archives a portfolio **without cancelling its pending orders**, so their reserved cash stays deducted from a read-only portfolio. It records this as inert "because nothing in M2a can fill those orders".

**This milestone is the thing that can fill them.** After Task 5 a session-open sweep would fill an order belonging to an archived, read-only portfolio. Fix it before building the thing that breaks it.

- [ ] **Step 1: Write the failing test**

```python
async def test_reset_cancels_pending_orders_and_releases_their_cash(
    db_session, clock, store
) -> None:
    # A reset archives the portfolio read-only. An order left pending on it
    # would be filled by M2b's session-open sweep, against a portfolio the user
    # can no longer see or act on -- and its reserved cash would stay deducted
    # from a balance nobody can spend.
    portfolio = await create_portfolio(
        db_session, clock, user_id=user.id, name="Practice",
        starting_capital=Decimal("1000000.00"),
    )
    placed = await place_order(
        db_session, clock, store,
        portfolio=portfolio,
        request=OrderRequest(
            instrument_id=instrument.id, side=OrderSide.BUY, type=OrderType.LIMIT,
            qty=Decimal("10"), limit_price=Decimal("1200.0000"), validity=Validity.GTC,
        ),
        sessions=sessions,
    )
    assert placed.order.status == OrderStatus.PENDING
    assert placed.order.reserved_amount is not None

    await reset_portfolio(db_session, clock, portfolio)
    await db_session.refresh(placed.order)

    assert placed.order.status == OrderStatus.CANCELLED
    assert placed.order.reserved_amount is None
    # The archived portfolio's derived cash is back to its full starting capital,
    # because the reservation was released rather than stranded.
    assert await ledger.balance(db_session, portfolio.id) == Decimal("1000000.00")
```

Adapt the fixtures to whatever `tests/trading/test_portfolios.py` already uses — read its existing tests for the `user` / `instrument` / `sessions` / `store` setup rather than inventing new fixtures.

- [ ] **Step 2: Run to verify failure**

Run: `cd backend && uv run pytest tests/trading/test_portfolios.py -k reset_cancels -v`
Expected: FAIL — the order is still `pending` with its reservation intact.

- [ ] **Step 3: Cancel the pending orders before archiving**

In `reset_portfolio`, before setting `status = ARCHIVED`:

```python
    # Cancel before archiving, not after: `cancel_order` releases the
    # reservation through the ledger, and it must do so while the portfolio is
    # still active, so a reader reconstructing the balance never sees a
    # reservation against an archived portfolio. M2b's session-open sweep and
    # trigger engine would otherwise fill these orders against a portfolio the
    # user can no longer act on.
    pending = (
        await session.scalars(
            select(Order)
            .where(Order.portfolio_id == portfolio.id, Order.status == OrderStatus.PENDING)
            .with_for_update()
            .order_by(Order.id)
        )
    ).all()
    for order in pending:
        await cancel_order(session, clock, order=order)
```

`.order_by(Order.id)` is not cosmetic: a consistent lock acquisition order is what keeps this from deadlocking against a concurrent `cancel_order` on the same rows.

- [ ] **Step 4: Run**

Run: `cd backend && uv run pytest tests/trading -q`
Expected: PASS. Watch for an import cycle — `portfolios.py` importing from `orders.py` may invert an existing dependency. If it does, move `cancel_order`'s body into a module both can import rather than papering over it with a function-local import, and say so in your report.

- [ ] **Step 5: Commit**

```bash
git add backend/src/paperbull/trading/portfolios.py backend/tests/trading/test_portfolios.py
git commit -m "fix(trading): a reset cancels pending orders instead of stranding them"
```

---

### Task 4: The opening price, and what it fills

**Files:**
- Create: `backend/src/paperbull/trading/opening.py`, `backend/tests/trading/test_opening.py`

**Interfaces:**
- Consumes: `CandleMinute` (`market_data/candles/models.py:42`, table `candles_1m`, columns `instrument_id, ts, open, high, low, close, volume, source`), `CandleDaily` (`.trade_date`, `.open`), `MarketSessions.session_bounds(day) -> tuple[datetime, datetime] | None`.
- Produces:
  ```python
  @dataclass(frozen=True)
  class OpeningPrice:
      price: Decimal
      data_quality: str   # DataQuality.DELAYED or .RECONCILED, never .LIVE

  async def opening_price(
      session: AsyncSession, instrument_id: int, *, day: date, sessions: MarketSessions
  ) -> OpeningPrice | None

  def fills_at_open(order: Order, open_price: Decimal) -> bool
  ```

Two separate questions live here. **What was the opening price** is a fact about the first minute of a session, not about the current tick — `pricing.reference_quote` answers "what is it worth now" and is the wrong function for §4.2 and §4.3, both of which fill specifically "at the open". And **does this order fill at that price** is §4.2's table, which differs by order type and side.

**Ruling to carry into the code as a comment:** the opening price comes from the **first `candles_1m` bar of the session**, whose `open` is the first tick the streamer saw, falling back to `CandleDaily.open` for the day when no minute bar exists (a token-less deployment, or a backfilled day). It is never `DataQuality.LIVE`: by the time anything reads it, it describes a moment that has passed.

- [ ] **Step 1: Write the failing tests**

`backend/tests/trading/test_opening.py`:

```python
from datetime import UTC, date, datetime
from decimal import Decimal

from paperbull.trading.enums import DataQuality, OrderSide, OrderType, Validity
from paperbull.trading.models import Order
from paperbull.trading.opening import fills_at_open, opening_price

DAY = date(2026, 9, 11)
OPEN_TS = datetime(2026, 9, 11, 3, 45, tzinfo=UTC)  # 09:15 IST


def _order(*, side: str, type_: str, limit: str | None) -> Order:
    return Order(
        portfolio_id=1,
        instrument_id=1,
        side=side,
        type=type_,
        qty=Decimal("10"),
        limit_price=None if limit is None else Decimal(limit),
        validity=Validity.DAY,
        status="pending",
        placed_at=OPEN_TS,
    )


def test_a_market_order_fills_at_the_open_whatever_the_price() -> None:
    order = _order(side=OrderSide.BUY, type_=OrderType.MARKET, limit=None)
    assert fills_at_open(order, Decimal("1250.00")) is True


def test_a_limit_buy_fills_only_when_the_session_opens_at_or_below_the_limit() -> None:
    order = _order(side=OrderSide.BUY, type_=OrderType.LIMIT, limit="1200.00")
    assert fills_at_open(order, Decimal("1199.00")) is True
    assert fills_at_open(order, Decimal("1200.00")) is True   # at the limit counts
    assert fills_at_open(order, Decimal("1201.00")) is False  # stays pending


def test_a_limit_sell_mirrors_the_buy() -> None:
    order = _order(side=OrderSide.SELL, type_=OrderType.LIMIT, limit="1300.00")
    assert fills_at_open(order, Decimal("1301.00")) is True
    assert fills_at_open(order, Decimal("1300.00")) is True
    assert fills_at_open(order, Decimal("1299.00")) is False


async def test_opening_price_is_the_first_minute_bar_not_the_latest(
    db_session, nse_sessions
) -> None:
    # Three bars in the session; the opening price is the first one's `open`,
    # which is the only one that answers "where did this session start".
    for minute, (o, c) in enumerate([("1250.00", "1255.00"), ("1255.00", "1260.00"), ("1260.00", "1240.00")]):
        db_session.add(
            CandleMinute(
                instrument_id=instrument.id,
                ts=OPEN_TS + timedelta(minutes=minute),
                open=Decimal(o), high=Decimal(c), low=Decimal(o), close=Decimal(c),
                volume=100, source="upstox_ws",
            )
        )
    await db_session.commit()

    found = await opening_price(db_session, instrument.id, day=DAY, sessions=nse_sessions)
    assert found is not None
    assert found.price == Decimal("1250.0000")
    # Never live: by the time anything reads this, it describes a past moment.
    assert found.data_quality == DataQuality.DELAYED


async def test_opening_price_falls_back_to_the_daily_open(db_session, nse_sessions) -> None:
    # No minute bars at all -- a token-less deployment, or a backfilled day.
    db_session.add(
        CandleDaily(
            instrument_id=instrument.id, trade_date=DAY,
            open=Decimal("1248.00"), high=Decimal("1260.00"),
            low=Decimal("1240.00"), close=Decimal("1255.00"), volume=10_000,
        )
    )
    await db_session.commit()

    found = await opening_price(db_session, instrument.id, day=DAY, sessions=nse_sessions)
    assert found is not None and found.price == Decimal("1248.0000")


async def test_opening_price_is_none_on_a_day_with_no_data_at_all(
    db_session, nse_sessions
) -> None:
    # The caller turns this into "leave the order pending", never into a fill at
    # an invented price.
    assert await opening_price(db_session, instrument.id, day=DAY, sessions=nse_sessions) is None
```

Use the `instrument` / `db_session` / `nse_sessions` fixtures the trading tests already provide — read `tests/trading/test_orders.py` for their names and add nothing new.

- [ ] **Step 2: Run to verify failure**

Run: `cd backend && uv run pytest tests/trading/test_opening.py -v`
Expected: FAIL — `ModuleNotFoundError: paperbull.trading.opening`.

- [ ] **Step 3: Implement**

`backend/src/paperbull/trading/opening.py`:

```python
"""The price a session opened at, and which queued orders that price fills.

`pricing.reference_quote` answers "what is this worth now". §4.2 and §4.3 both
fill specifically *at the open*, which is a different question: a fact about the
first minute of a session rather than about the latest tick. Keeping it in its
own module is what stops a later caller reaching for the convenient function
instead of the correct one.
"""

from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.candles.models import CandleDaily, CandleMinute
from paperbull.market_data.sessions import MarketSessions
from paperbull.trading.enums import DataQuality, OrderSide, OrderType
from paperbull.trading.models import Order

_PRICE = Decimal("0.0001")


@dataclass(frozen=True)
class OpeningPrice:
    price: Decimal
    data_quality: str


async def opening_price(
    session: AsyncSession, instrument_id: int, *, day: date, sessions: MarketSessions
) -> OpeningPrice | None:
    bounds = sessions.session_bounds(day)
    if bounds is None:
        return None
    opens_at, closes_at = bounds
    # The *first* bar of the session, by timestamp -- not the latest, and not
    # one from before the opening bell (a pre-open auction print would answer a
    # different question than "where did trading start").
    first = await session.scalar(
        select(CandleMinute.open)
        .where(
            CandleMinute.instrument_id == instrument_id,
            CandleMinute.ts >= opens_at,
            CandleMinute.ts < closes_at,
        )
        .order_by(CandleMinute.ts)
        .limit(1)
    )
    if first is not None:
        return OpeningPrice(
            price=first.quantize(_PRICE, rounding=ROUND_HALF_UP),
            data_quality=DataQuality.DELAYED,
        )
    daily = await session.scalar(
        select(CandleDaily.open).where(
            CandleDaily.instrument_id == instrument_id, CandleDaily.trade_date == day
        )
    )
    if daily is None:
        return None
    return OpeningPrice(
        price=daily.quantize(_PRICE, rounding=ROUND_HALF_UP),
        data_quality=DataQuality.DELAYED,
    )


def fills_at_open(order: Order, open_price: Decimal) -> bool:
    """§4.2, for an order that was already pending when the session opened.

    A market order fills at whatever the session opened at -- that is what
    queueing it meant. A limit order fills only if the open is already on the
    right side of its limit; if it is not, the order stays pending and the tick
    path picks it up if the price comes to it later in the session.
    """
    if order.type == OrderType.MARKET:
        return True
    if order.limit_price is None:
        # A limit order with no limit is not something validation permits, so
        # this is a corrupt row rather than a price question. Refusing to fill is
        # the safe answer: it leaves the order visible and pending instead of
        # filling it at a price nobody specified.
        return False
    if order.side == OrderSide.BUY:
        return open_price <= order.limit_price
    return open_price >= order.limit_price
```

- [ ] **Step 4: Run**

Run: `cd backend && uv run pytest tests/trading/test_opening.py -v`
Expected: PASS.

Then prove non-vacuity: change `<=` to `<` in the buy branch and confirm the "at the limit counts" assertion fails; change `order_by(CandleMinute.ts)` to `.desc()` and confirm the first-minute test fails.

- [ ] **Step 5: Commit**

```bash
git add backend/src/paperbull/trading/opening.py backend/tests/trading/test_opening.py
git commit -m "feat(trading): the opening price, and which queued orders it fills"
```

---

### Task 5: The session-open sweep

**Files:**
- Create: `backend/src/paperbull/trading/sweeps.py`, `backend/tests/trading/test_sweeps.py`
- Modify: `backend/src/paperbull/worker/tasks.py`, `backend/src/paperbull/worker/celery_app.py`

**Interfaces:**
- Consumes: `opening_price`, `fills_at_open` (Task 4); `execute_fill(session, clock, *, order, price, data_quality, rates) -> Fill` (`trading/fills.py:79`); `apply_slippage`, `slippage_fraction` (`trading/pricing.py`); `rates_for(session, day)` (`trading/charges.py`).
- Produces: `async def fill_at_session_open(session: AsyncSession, clock: Clock, *, sessions: MarketSessions) -> int` returning the number of orders filled, and a Celery task `paperbull.session_open_fills`.

**This task has a second half, which the plan's self-review found missing.** §4.3 says triggers are evaluated "on every tick **and on the opening price**". Task 12 does the ticks; `evaluate_open` (Task 10) would otherwise have no caller at all — and it is the function that handles the single most consequential case in the whole milestone: a stock that gaps down through its stop overnight. So this sweep does two things at the open, in this order:

1. Fire any exit plan the opening price triggers, via `evaluate_open` + `fire_trigger` (Tasks 10, 11), passing `data_quality` from the `OpeningPrice`.
2. Then fill the queued orders.

**Triggers first, orders second**, and the comment must say why: a stop that gapped should sell before a queued buy adds to the same position, so the trader's own protective instruction wins over an order they placed before the gap existed. The reverse order would buy into a stock that was already stopping out.

Because this runs before Task 10 and 11 exist, implement step 2 only in this task and return to add step 1 as the **final step of Task 12**, which is where `fire_trigger` becomes available. Task 12's step list says so.

**Timing ruling, to be written into the Beat comment:** the sweep is scheduled at **09:17 IST**, not 09:15. The opening price is a fact about the first minute, so that minute has to close *and* the streamer's aggregator has to flush it (`flush_interval` is 60 s). Filling two minutes after the bell at the genuine opening price is right; filling at 09:15:01 against a price that is not the open would be wrong in a way nobody could see afterwards.

- [ ] **Step 1: Write the failing test**

`backend/tests/trading/test_sweeps.py`:

```python
async def test_a_market_order_queued_overnight_fills_at_the_session_open(
    db_session, clock, store, instrument, nse_sessions, user
) -> None:
    # Placed while the market was shut, so M2a left it pending with cash
    # reserved. This is the sweep that was missing: without it the order sits
    # pending forever, which is what every screen in M2c had to say out loud.
    clock.set(CLOSED_PREVIOUS_EVENING)
    portfolio = await create_portfolio(
        db_session, clock, user_id=user.id, name="Practice",
        starting_capital=Decimal("1000000.00"),
    )
    placed = await place_order(
        db_session, clock, store,
        portfolio=portfolio,
        request=OrderRequest(
            instrument_id=instrument.id, side=OrderSide.BUY, type=OrderType.MARKET,
            qty=Decimal("10"), limit_price=None, validity=Validity.GTC,
        ),
        sessions=nse_sessions,
    )
    assert placed.order.status == OrderStatus.PENDING

    db_session.add(
        CandleMinute(
            instrument_id=instrument.id, ts=OPEN_TS,
            open=Decimal("1250.00"), high=Decimal("1255.00"),
            low=Decimal("1249.00"), close=Decimal("1252.00"),
            volume=500, source="upstox_ws",
        )
    )
    await db_session.commit()

    clock.set(OPEN_TS + timedelta(minutes=2))
    filled = await fill_at_session_open(db_session, clock, sessions=nse_sessions)

    assert filled == 1
    await db_session.refresh(placed.order)
    assert placed.order.status == OrderStatus.FILLED
    fill = await db_session.scalar(select(Fill).where(Fill.order_id == placed.order.id))
    assert fill is not None
    # Buy slippage moves the price *up* from the open, never down.
    assert fill.price >= Decimal("1250.0000")
    # Never recorded as live: this price describes a moment that has passed.
    assert fill.data_quality == DataQuality.DELAYED
    # The reservation is gone and cash moved by turnover plus charges.
    assert placed.order.reserved_amount is None


async def test_a_limit_order_the_open_does_not_reach_stays_pending(
    db_session, clock, store, instrument, nse_sessions, user
) -> None:
    # A limit buy at 1200 against a session that opened at 1250. The sweep must
    # leave it alone, not fill it at the open -- and must not consume its
    # reservation either.
    ...  # same setup as above with type=LIMIT, limit_price=Decimal("1200.0000")
    filled = await fill_at_session_open(db_session, clock, sessions=nse_sessions)
    assert filled == 0
    await db_session.refresh(placed.order)
    assert placed.order.status == OrderStatus.PENDING
    assert placed.order.reserved_amount is not None


async def test_the_sweep_skips_an_archived_portfolio(
    db_session, clock, store, instrument, nse_sessions, user
) -> None:
    # Task 3 cancels pending orders on reset, so this should be unreachable --
    # which is exactly why it is worth pinning. If a pending order ever does
    # exist on an archived portfolio, filling it would move money in a
    # portfolio the user can no longer see.
    ...
    assert filled == 0
```

Fill in the elided setups with the same shape as the first test — do not leave `...` in the committed file.

- [ ] **Step 2: Run to verify failure**

Run: `cd backend && uv run pytest tests/trading/test_sweeps.py -v`
Expected: FAIL — `ModuleNotFoundError: paperbull.trading.sweeps`.

- [ ] **Step 3: Implement the sweep**

`fill_at_session_open` must:

1. Resolve today's IST date from `clock.now()`, and return `0` immediately if `sessions.session_bounds(day)` is `None` (not a trading day) — a sweep that runs on a holiday must do nothing rather than fill against yesterday.
2. Select pending orders joined to their portfolio, **filtered to `PortfolioStatus.ACTIVE`**, grouped by portfolio id.
3. For each portfolio, in `portfolio_id` order: lock the portfolio row, then its orders, with `.with_for_update()` — **the same portfolio-then-order order `place_order`, `cancel_order` and `expire_due_orders` use.** Inverting it here buys a deadlock.
4. For each order: `opening_price(...)`; skip if `None`. Then `fills_at_open(order, open.price)`; skip if `False`.
5. Price it: a **market** order gets `apply_slippage(open.price, slippage_fraction(order.qty * open.price, adtv), side=order.side)`; a **limit** order fills at `open.price` with no slippage (Global Constraints: limit orders have no slippage).
6. `execute_fill(session, clock, order=order, price=price, data_quality=open.data_quality, rates=rates)`.
7. Commit per portfolio, as `expire_due_orders` does, so one sweep never holds locks across every portfolio at once.

Read `expire_due_orders` (`trading/orders.py:191-230`) first and mirror its locking and commit structure exactly; it was written to be the template for this.

- [ ] **Step 4: Register and schedule**

In `worker/tasks.py` add `_session_open_fills` to `JOBS` as `"session_open_fills"`, mirroring Task 2's shape. In the Beat schedule:

```python
    # 09:17, not 09:15: the opening price is the first minute bar's `open`, so
    # that minute has to close and the streamer's aggregator has to flush it
    # (flush_interval is 60s). Two minutes late at the real opening price beats
    # instant at a price that is not the open.
    "session-open-fills": {
        "task": "paperbull.session_open_fills",
        "schedule": crontab(minute=17, hour=9),
    },
```

- [ ] **Step 5: Run and prove non-vacuity**

Run: `cd backend && uv run pytest tests/trading -q`
Expected: PASS.

Mutations to run, each reverted after: drop the `PortfolioStatus.ACTIVE` filter (the archived test must fail); apply slippage to the limit branch (the limit fill price assertion must fail); return `True` unconditionally from `fills_at_open` (the stays-pending test must fail).

- [ ] **Step 6: Commit**

```bash
git add backend/src/paperbull/trading/sweeps.py backend/tests/trading/test_sweeps.py \
  backend/src/paperbull/worker
git commit -m "feat(trading): queued orders fill at the session open"
```

---

### Task 6: The fourth invariant starts earning its keep

**Files:**
- Modify: `backend/tests/trading/test_invariants.py`

**Interfaces:**
- Consumes: `fill_at_session_open` (Task 5), the existing Hypothesis strategies in `test_invariants.py`.
- Produces: no production code. A property test that can now reach a state M2a's could not.

M2a's note records that invariant 4 — "no order filled twice" — was only a schema guarantee (`fills.order_id UNIQUE`), because no sequence of `place_order` / `cancel_order` could attempt a second fill. **The session-open sweep is the first caller that can:** run it twice over the same pending order and the second run must fill nothing.

- [ ] **Step 1: Write the failing test**

Read the existing strategies in `test_invariants.py` and extend the operation set with a `"session_open"` action that calls `fill_at_session_open`. Then add an explicit, non-property test alongside them:

```python
async def test_running_the_session_open_sweep_twice_fills_nothing_the_second_time(
    db_session, clock, store, instrument, nse_sessions, user
) -> None:
    # Invariant 4 ("no order filled twice"), now reachable for the first time.
    # A Beat retry, an overlapping worker, or a manual re-run must all be safe.
    ...  # place a market order while closed, seed the opening bar, advance the clock
    assert await fill_at_session_open(db_session, clock, sessions=nse_sessions) == 1
    assert await fill_at_session_open(db_session, clock, sessions=nse_sessions) == 0
    fills = (await db_session.scalars(select(Fill).where(Fill.order_id == order.id))).all()
    assert len(fills) == 1
```

- [ ] **Step 2: Run to verify it fails if the status guard is absent**

Run it against a deliberately broken `fill_at_session_open` that re-selects filled orders (drop the `status == PENDING` predicate) and confirm it fails with an `IntegrityError` or a second fill. Then restore.

- [ ] **Step 3: Confirm the property suite still holds**

Run: `cd backend && uv run pytest tests/trading/test_invariants.py -q`
Expected: PASS. If Hypothesis finds a counterexample, **that is a real bug in Task 5, not a flaky test** — fix the sweep and record the falsifying example in your report.

- [ ] **Step 4: Commit**

```bash
git add backend/tests/trading/test_invariants.py
git commit -m "test(trading): the double-fill invariant now has a caller that can break it"
```

---

### Task 7: The `exit_plans` table, and a schema that cannot hold two live triggers

**Files:**
- Create: `backend/alembic/versions/0016_exit_plans.py`
- Modify: `backend/src/paperbull/trading/models.py`
- Test: `backend/tests/trading/test_schema.py`

**Interfaces:**
- Produces: the `ExitPlan` model —
  ```python
  class ExitPlan(Base):
      __tablename__ = "exit_plans"
      id: Mapped[int]                      # BigInteger, Identity, pk
      holding_id: Mapped[int]              # FK holdings.id ON DELETE CASCADE, UNIQUE
      stop_loss: Mapped[Decimal | None]    # Numeric(14, 4)
      target: Mapped[Decimal | None]       # Numeric(14, 4)
      exit_date: Mapped[date | None]       # Date
      created_at: Mapped[datetime]
      updated_at: Mapped[datetime]
  ```

Three constraints carry the spec's correctness and all three belong in the schema rather than in Python, because every one of them is a race a reviewer would otherwise have to reason about:

1. **`holding_id` UNIQUE** — §4.3's "one exit plan per holding". Two concurrent `POST`s cannot both create one.
2. **`orders.exit_plan_id` FK → `exit_plans.id` ON DELETE SET NULL.** The column already exists (M2a added it nullable, with no FK and no referent). Clearing a plan must not orphan the history of the orders it fired; `SET NULL` keeps a filled order's row while letting the plan go.
3. **A partial unique index making "one active trigger order per exit plan" a schema guarantee:**
   ```sql
   CREATE UNIQUE INDEX ix_orders_one_active_trigger
       ON orders (exit_plan_id)
       WHERE status = 'pending' AND exit_plan_id IS NOT NULL;
   ```
   §4.3 asks for exactly this. Without it, two ticks arriving a millisecond apart both see an un-triggered plan and both place a sell, and the holding goes short — which §4.1 forbids outright.

- [ ] **Step 1: Write the failing test**

Add to `backend/tests/trading/test_schema.py`:

```python
async def test_one_exit_plan_per_holding(db_session, holding) -> None:
    db_session.add(ExitPlan(holding_id=holding.id, stop_loss=Decimal("1200.0000"),
                            created_at=NOW, updated_at=NOW))
    await db_session.commit()
    db_session.add(ExitPlan(holding_id=holding.id, target=Decimal("1400.0000"),
                            created_at=NOW, updated_at=NOW))
    with pytest.raises(IntegrityError):
        await db_session.commit()


async def test_only_one_pending_trigger_order_per_exit_plan(
    db_session, holding, portfolio, instrument
) -> None:
    # Two ticks a millisecond apart must not both place a sell: the holding
    # would go short, which §4.1 forbids. This is the constraint that makes that
    # impossible rather than unlikely.
    plan = ExitPlan(holding_id=holding.id, stop_loss=Decimal("1200.0000"),
                    created_at=NOW, updated_at=NOW)
    db_session.add(plan)
    await db_session.flush()

    def trigger_order() -> Order:
        return Order(
            portfolio_id=portfolio.id, instrument_id=instrument.id,
            side=OrderSide.SELL, type=OrderType.MARKET, qty=Decimal("10"),
            limit_price=None, validity=Validity.DAY, status=OrderStatus.PENDING,
            trigger_reason=TriggerReason.STOP_LOSS, exit_plan_id=plan.id, placed_at=NOW,
        )

    db_session.add(trigger_order())
    await db_session.commit()
    db_session.add(trigger_order())
    with pytest.raises(IntegrityError):
        await db_session.commit()


async def test_a_filled_trigger_order_does_not_block_the_next_one(
    db_session, holding, portfolio, instrument
) -> None:
    # The index is partial on `status = 'pending'` for a reason: after a trigger
    # order fills or is cancelled, the plan must be able to fire again (a partial
    # manual sell keeps the plan for the remaining quantity, per §4.3).
    ...  # first order, then set status = FILLED, then a second PENDING one commits cleanly
```

- [ ] **Step 2: Run to verify failure**

Run: `cd backend && uv run pytest tests/trading/test_schema.py -k exit_plan -v`
Expected: FAIL — `ExitPlan` does not exist.

- [ ] **Step 3: Add the model and the migration**

Add `ExitPlan` to `trading/models.py` following the file's existing style (`Mapped[...]` + `mapped_column`, `Numeric(14, 4)` for prices to match `Order.limit_price`).

`backend/alembic/versions/0016_exit_plans.py` — read `0015_watchlist.py` for the file's conventions (revision id format, `down_revision`, the import block) and follow them. It must:

- `op.create_table("exit_plans", ...)` with the columns above, `sa.UniqueConstraint("holding_id")`, and `ondelete="CASCADE"` on the holding FK.
- `op.create_foreign_key(...)` from `orders.exit_plan_id` to `exit_plans.id` with `ondelete="SET NULL"`.
- `op.create_index("ix_orders_one_active_trigger", "orders", ["exit_plan_id"], unique=True, postgresql_where=sa.text("status = 'pending' AND exit_plan_id IS NOT NULL"))`.
- A `downgrade()` that drops all three in reverse order.

Add `TriggerReason` to `trading/enums.py`, in the style of the existing classes:

```python
class TriggerReason:
    """Why an order was placed by the engine rather than by a person."""

    STOP_LOSS = "stop_loss"
    TARGET = "target"
    EXIT_DATE = "exit_date"
```

`Order.trigger_reason` is `String(16)`, so all three fit.

- [ ] **Step 4: Run the migration and the tests**

Run: `cd backend && uv run alembic upgrade head && uv run pytest tests/trading/test_schema.py -q`
Expected: PASS. Then `uv run alembic downgrade -1 && uv run alembic upgrade head` to prove the downgrade works — a migration whose downgrade has never run is not reversible, it is merely untested.

- [ ] **Step 5: Commit**

```bash
git add backend/alembic/versions/0016_exit_plans.py backend/src/paperbull/trading/models.py \
  backend/src/paperbull/trading/enums.py backend/tests/trading/test_schema.py
git commit -m "feat(trading): exit plans, with one-per-holding and one-live-trigger in the schema"
```

---

### Task 8: The exit-plan service, and the watch set that keeps ticks cheap

**Files:**
- Create: `backend/src/paperbull/trading/exit_plans.py`, `backend/tests/trading/test_exit_plans.py`

**Interfaces:**
- Consumes: `ExitPlan`, `Holding` (`trading/models.py`); `TickStore` (`market_data/live/store.py`).
- Produces:
  ```python
  WATCH_KEY = "pb:exit_watch"          # a Redis set of instrument ids with a live plan

  async def set_plan(session, redis, *, holding: Holding, stop_loss: Decimal | None,
                     target: Decimal | None, exit_date: date | None) -> ExitPlan
  async def get_plan(session, *, holding_id: int) -> ExitPlan | None
  async def clear_plan(session, redis, *, holding_id: int) -> None
  async def watched_instruments(redis) -> set[int]
  async def refresh_watch_set(session, redis) -> int
  ```

**The design point worth understanding before writing a line:** §4.3 says triggers are evaluated **on every tick for held instruments**. A tick batch arrives every few seconds for up to 500 instruments. Reaching Postgres on each one to ask "does anyone have a plan on this?" would put a query on the hot path for a question whose answer is almost always no.

So the service maintains a Redis set of instrument ids that have at least one live exit plan, exactly as the streamer already maintains its interest set. The tick path reads that set once per batch and touches the database only for instruments in it. `refresh_watch_set` rebuilds it from Postgres and runs at streamer start, so a Redis flush degrades to a rebuild rather than to silently dead triggers.

**Validation rules to enforce in `set_plan`,** each with a test:

- At least one of stop_loss / target / exit_date must be set; a plan with nothing in it is a deletion, and the caller should say so.
- `stop_loss` must be **below** and `target` **above** the holding's current `avg_cost`? **No** — do not impose this. A trader may legitimately set a stop above cost (locking in a gain) or a target below it (cutting a loss on a bounce). Enforce only `stop_loss < target` when both are present, because that pair is contradictory in every reading.
- `exit_date` must not be in the past, judged in IST.
- Prices must align to the instrument's tick size: use `align_to_tick(price, tick, direction=...)` from `pricing.py` — stop-loss rounds **down**, target rounds **up**, so rounding never moves a trigger to a price the trader would not have chosen. (Task 1 made an unknown direction raise, so pass the constants deliberately.)

- [ ] **Step 1: Write the failing tests**

```python
async def test_setting_a_plan_adds_the_instrument_to_the_watch_set(
    db_session, redis_client, holding
) -> None:
    await set_plan(db_session, redis_client, holding=holding,
                   stop_loss=Decimal("1200.00"), target=None, exit_date=None)
    assert holding.instrument_id in await watched_instruments(redis_client)


async def test_clearing_a_plan_removes_it_from_the_watch_set(
    db_session, redis_client, holding
) -> None:
    await set_plan(db_session, redis_client, holding=holding,
                   stop_loss=Decimal("1200.00"), target=None, exit_date=None)
    await clear_plan(db_session, redis_client, holding_id=holding.id)
    assert holding.instrument_id not in await watched_instruments(redis_client)
    assert await get_plan(db_session, holding_id=holding.id) is None


async def test_replacing_a_plan_keeps_one_row(db_session, redis_client, holding) -> None:
    # §4.3's keep/replace: buying more of a held stock prompts the user, and
    # "replace" overwrites rather than adding a second plan.
    first = await set_plan(db_session, redis_client, holding=holding,
                           stop_loss=Decimal("1200.00"), target=None, exit_date=None)
    second = await set_plan(db_session, redis_client, holding=holding,
                            stop_loss=None, target=Decimal("1400.00"), exit_date=None)
    assert second.id == first.id
    assert second.stop_loss is None and second.target == Decimal("1400.0000")


async def test_an_empty_plan_is_refused(db_session, redis_client, holding) -> None:
    with pytest.raises(ExitPlanInvalid, match="at least one"):
        await set_plan(db_session, redis_client, holding=holding,
                       stop_loss=None, target=None, exit_date=None)


async def test_a_stop_above_the_target_is_refused(db_session, redis_client, holding) -> None:
    with pytest.raises(ExitPlanInvalid, match="stop"):
        await set_plan(db_session, redis_client, holding=holding,
                       stop_loss=Decimal("1400.00"), target=Decimal("1200.00"), exit_date=None)


async def test_a_stop_above_cost_is_allowed(db_session, redis_client, holding) -> None:
    # Locking in a gain is a legitimate plan, so the service must not second-guess
    # where the stop sits relative to average cost.
    holding.avg_cost = Decimal("1000.0000")
    plan = await set_plan(db_session, redis_client, holding=holding,
                          stop_loss=Decimal("1100.00"), target=None, exit_date=None)
    assert plan.stop_loss == Decimal("1100.0000")


async def test_an_exit_date_in_the_past_is_refused(db_session, redis_client, holding, clock) -> None:
    with pytest.raises(ExitPlanInvalid, match="exit date"):
        await set_plan(db_session, redis_client, holding=holding, stop_loss=None,
                       target=None, exit_date=date(2020, 1, 1))


async def test_refresh_rebuilds_the_watch_set_from_postgres(
    db_session, redis_client, holding
) -> None:
    # A Redis flush must degrade to a rebuild, not to triggers that silently
    # never fire. This runs at streamer start.
    await set_plan(db_session, redis_client, holding=holding,
                   stop_loss=Decimal("1200.00"), target=None, exit_date=None)
    await redis_client.delete(WATCH_KEY)
    assert await watched_instruments(redis_client) == set()

    count = await refresh_watch_set(db_session, redis_client)
    assert count == 1
    assert holding.instrument_id in await watched_instruments(redis_client)
```

- [ ] **Step 2: Run to verify failure**

Run: `cd backend && uv run pytest tests/trading/test_exit_plans.py -v`
Expected: FAIL — module does not exist.

- [ ] **Step 3: Implement**

Add `ExitPlanInvalid(DomainError)` to `trading/errors.py` alongside the existing errors, mapped to a 422 the way `OrderRejected` is (read `api/app.py`'s exception handlers and follow the existing registration).

`set_plan` upserts on `holding_id` — select the existing row `FOR UPDATE`, mutate it if present, insert if not. Do not use `ON CONFLICT`: the `updated_at` bookkeeping and the watch-set write both belong to the same transaction, and the explicit read makes the replace semantics obvious to the next reader.

The watch set is written **after** the flush and inside the same transaction's success path. Note in a comment that Redis is not transactional with Postgres: a crash between the two leaves a stale watch-set entry, which costs one wasted database read per tick for that instrument and is corrected by the next `refresh_watch_set`. The opposite ordering — Redis first — would lose a trigger instead, which is not an acceptable failure mode.

- [ ] **Step 4: Run and prove non-vacuity**

Run: `cd backend && uv run pytest tests/trading/test_exit_plans.py -q`
Expected: PASS.

Mutations: drop the watch-set add (the first test fails); make `set_plan` always insert (the replace test fails with an `IntegrityError`, proving Task 7's unique constraint is load-bearing); drop the `stop < target` check (that test fails); make `refresh_watch_set` a no-op returning 0 (the rebuild test fails).

- [ ] **Step 5: Commit**

```bash
git add backend/src/paperbull/trading/exit_plans.py backend/src/paperbull/trading/errors.py \
  backend/tests/trading/test_exit_plans.py
git commit -m "feat(trading): exit plan service with a Redis watch set for the tick path"
```

---

### Task 9: Exit-plan routes

**Files:**
- Modify: `backend/src/paperbull/trading/routes.py`
- Test: `backend/tests/api/test_trading_api.py`

**Interfaces:**
- Consumes: `set_plan`, `get_plan`, `clear_plan` (Task 8); the existing `DbSession`, `ClockDep`, `SessionContext`, `require_csrf` dependencies in `routes.py`.
- Produces:
  ```
  GET    /api/v1/portfolios/{portfolio_id}/holdings/{instrument_id}/exit-plan  -> ExitPlanOut | 404
  PUT    /api/v1/portfolios/{portfolio_id}/holdings/{instrument_id}/exit-plan  -> ExitPlanOut
  DELETE /api/v1/portfolios/{portfolio_id}/holdings/{instrument_id}/exit-plan  -> 204
  ```
  with `ExitPlanIn { stop_loss: str | None, target: str | None, exit_date: str | None }` and `ExitPlanOut { stop_loss, target, exit_date, updated_at }`, prices serialised as strings through the existing `_price` helper.

Keyed by `instrument_id` rather than `holding_id` because that is what the client has: the order ticket knows which stock it is looking at, not which holding row. Resolve the holding server-side from `(portfolio_id, instrument_id)`.

**Required tests, each of which has bitten this codebase before:**

- Ownership: another user's portfolio is a **403**, not a 404, on all three verbs. M2a's routes establish the pattern — read `get_portfolio`'s `user_id=` argument and follow it.
- CSRF: `PUT` and `DELETE` require the token; a request without it is rejected. There is an existing CSRF test to copy.
- An archived portfolio cannot have its plan changed (`PUT` and `DELETE` → 422), the same guard `POST /orders/preview` carries at `routes.py:489-492`.
- No holding for that instrument → 404 on all three.
- `GET` on a holding with no plan → 404, not an empty object. The frontend distinguishes "no plan" from "a plan with every field null", and an empty object makes those identical.

- [ ] **Step 1: Write the failing tests**

Add to `backend/tests/api/test_trading_api.py`, following the file's existing client/auth fixtures. Cover each bullet above. For the round trip:

```python
async def test_exit_plan_round_trips(client, csrf, portfolio, instrument_with_holding) -> None:
    url = f"/api/v1/portfolios/{portfolio.id}/holdings/{instrument_with_holding.id}/exit-plan"
    assert (await client.get(url)).status_code == 404

    put = await client.put(url, json={"stop_loss": "1200.00", "target": "1400.00",
                                      "exit_date": None}, headers=csrf)
    assert put.status_code == 200
    assert put.json()["stop_loss"] == "1200.0000"

    assert (await client.get(url)).json()["target"] == "1400.0000"
    assert (await client.delete(url, headers=csrf)).status_code == 204
    assert (await client.get(url)).status_code == 404
```

- [ ] **Step 2: Run to verify failure**

Run: `cd backend && uv run pytest tests/api/test_trading_api.py -k exit_plan -v`
Expected: FAIL — 404 from the router itself, because the routes do not exist.

- [ ] **Step 3: Implement the routes, then regenerate types**

Follow the shape of the watchlist routes M2c added in the same file. Then:

Run: `make api-types`
This regenerates `frontend/src/api/openapi.json` and `frontend/src/api/schema.ts`. **Never hand-edit `schema.ts`** — `make api-types-check` compares a fresh generation against the committed files and fails if they differ.

- [ ] **Step 4: Run**

Run: `cd backend && uv run pytest tests/api -q && cd .. && make api-types-check`
Expected: both PASS.

- [ ] **Step 5: Commit**

```bash
git add backend/src/paperbull/trading/routes.py backend/tests/api/test_trading_api.py \
  frontend/src/api/openapi.json frontend/src/api/schema.ts
git commit -m "feat(api): read, replace and clear a holding's exit plan"
```

---

### Task 10: Trigger evaluation, as three pure functions

**Files:**
- Create: `backend/src/paperbull/trading/triggers.py`, `backend/tests/trading/test_triggers.py`

**Interfaces:**
- Consumes: `ExitPlan` (Task 7), `TriggerReason` (Task 7).
- Produces:
  ```python
  @dataclass(frozen=True)
  class TriggerDecision:
      reason: str           # TriggerReason.STOP_LOSS | .TARGET
      price: Decimal        # the price to fill at, before slippage
      applies_slippage: bool

  def evaluate_tick(plan: ExitPlan, *, ltp: Decimal) -> TriggerDecision | None
  def evaluate_open(plan: ExitPlan, *, open_price: Decimal) -> TriggerDecision | None
  def evaluate_candle(
      plan: ExitPlan, *, open_price: Decimal, high: Decimal, low: Decimal
  ) -> TriggerDecision | None
  ```

Three functions rather than one because the three callers genuinely know different things, and collapsing them would mean passing `None` for the parts a caller cannot supply — which is how a tick ends up evaluated against a `high` of zero.

**Ruling, to be written into the module docstring: the spec's fill prices are asymmetric and this plan follows them literally.** §4.3's table says a stop-loss fills at `LTP − slippage` and a target fills at `LTP`, with no slippage on the target — even though the line beneath says both create "a normal market sell order", which would imply slippage on both. The table is the more specific statement, so it wins: `applies_slippage` is `True` for a stop and `False` for a target. This is recorded in Task 16's note as a spec ambiguity to resolve, because the asymmetry flatters the simulation on the target side and a paper-trading engine should err the other way. Do not silently "fix" it here — changing a fill rule is the user's decision, not an implementer's.

**The gap case is the one that matters most.** §4.3: "if session opens below stop, at open". A stock that closes at ₹1,250 with a stop at ₹1,200 and opens at ₹1,100 does **not** fill at ₹1,200 — that price never existed. It fills at ₹1,100. Getting this wrong invents money that was never there, which is the single most misleading thing a paper-trading engine can do.

- [ ] **Step 1: Write the failing tests**

```python
from decimal import Decimal

from paperbull.trading.enums import TriggerReason
from paperbull.trading.models import ExitPlan
from paperbull.trading.triggers import evaluate_candle, evaluate_open, evaluate_tick


def plan(*, stop: str | None = None, target: str | None = None) -> ExitPlan:
    return ExitPlan(
        holding_id=1,
        stop_loss=None if stop is None else Decimal(stop),
        target=None if target is None else Decimal(target),
        exit_date=None,
    )


def test_a_tick_at_or_below_the_stop_fires_it() -> None:
    p = plan(stop="1200.00")
    assert evaluate_tick(p, ltp=Decimal("1201.00")) is None
    fired = evaluate_tick(p, ltp=Decimal("1200.00"))
    assert fired is not None
    assert fired.reason == TriggerReason.STOP_LOSS
    assert fired.price == Decimal("1200.00")
    assert fired.applies_slippage is True


def test_a_tick_at_or_above_the_target_fires_it_without_slippage() -> None:
    p = plan(target="1400.00")
    assert evaluate_tick(p, ltp=Decimal("1399.00")) is None
    fired = evaluate_tick(p, ltp=Decimal("1400.00"))
    assert fired is not None
    assert fired.reason == TriggerReason.TARGET
    # §4.3's table gives the target no slippage. See the module docstring.
    assert fired.applies_slippage is False


def test_a_gap_down_fills_at_the_open_not_at_the_stop() -> None:
    # The stop price never traded. Filling at 1200 would invent 100 rupees a
    # share that the market never offered.
    fired = evaluate_open(plan(stop="1200.00"), open_price=Decimal("1100.00"))
    assert fired is not None
    assert fired.reason == TriggerReason.STOP_LOSS
    assert fired.price == Decimal("1100.00")


def test_a_gap_up_fills_at_the_open_not_at_the_target() -> None:
    fired = evaluate_open(plan(target="1400.00"), open_price=Decimal("1500.00"))
    assert fired is not None and fired.price == Decimal("1500.00")


def test_an_open_that_reaches_neither_level_fires_nothing() -> None:
    assert evaluate_open(plan(stop="1200.00", target="1400.00"),
                         open_price=Decimal("1300.00")) is None


def test_a_candle_holding_both_levels_assumes_the_stop_came_first() -> None:
    # §4.3, explicitly: with candle-only data we cannot know the order, so we
    # take the pessimistic one. A simulation that guessed the target here would
    # report a profit the trader may never have had.
    fired = evaluate_candle(
        plan(stop="1200.00", target="1400.00"),
        open_price=Decimal("1300.00"), high=Decimal("1450.00"), low=Decimal("1150.00"),
    )
    assert fired is not None
    assert fired.reason == TriggerReason.STOP_LOSS
    assert fired.price == Decimal("1200.00")


def test_a_candle_that_gapped_through_the_stop_still_fills_at_the_open() -> None:
    # The gap rule outranks the intrabody rule: if the session opened below the
    # stop, the open is the first price that existed.
    fired = evaluate_candle(
        plan(stop="1200.00"),
        open_price=Decimal("1100.00"), high=Decimal("1180.00"), low=Decimal("1050.00"),
    )
    assert fired is not None and fired.price == Decimal("1100.00")


def test_a_plan_with_only_an_exit_date_fires_on_no_price() -> None:
    # The exit-date trigger is a clock event, not a price event (Task 12).
    assert evaluate_tick(plan(), ltp=Decimal("1200.00")) is None
```

- [ ] **Step 2: Run to verify failure**

Run: `cd backend && uv run pytest tests/trading/test_triggers.py -v`
Expected: FAIL — module does not exist.

- [ ] **Step 3: Implement**

The ordering inside each function is the whole substance:

- `evaluate_tick`: stop first (`ltp <= stop_loss`), then target (`ltp >= target`). With Task 8 enforcing `stop < target`, one tick cannot satisfy both — but order them anyway so the function stays correct if that validation is ever relaxed.
- `evaluate_open`: stop if `open_price <= stop_loss`, **priced at `open_price`**; else target if `open_price >= target`, priced at `open_price`.
- `evaluate_candle`: `evaluate_open(...)` first and return it if it fires (the gap rule outranks everything, because the open is the first price that existed). Then `low <= stop_loss` → stop at `stop_loss`. Then `high >= target` → target at `target`. The stop check precedes the target check and the comment must say why: §4.3's pessimistic assumption.

Every comparison is `Decimal` against `Decimal` — never cast to float, and never compare a quantized value to an unquantized one without quantizing both.

- [ ] **Step 4: Run and prove non-vacuity**

Run: `cd backend && uv run pytest tests/trading/test_triggers.py -v`
Expected: PASS.

Mutations, each reverted: swap the stop/target order in `evaluate_candle` (the both-levels test must fail); return `stop_loss` instead of `open_price` from `evaluate_open`'s stop branch (the gap-down test must fail); flip `applies_slippage` on the target (that test must fail); change `<=` to `<` on the stop (the at-the-stop test must fail).

- [ ] **Step 5: Commit**

```bash
git add backend/src/paperbull/trading/triggers.py backend/tests/trading/test_triggers.py
git commit -m "feat(trading): trigger evaluation, with the gap rule outranking the rest"
```

---

### Task 11: Firing a trigger, exactly once

**Files:**
- Modify: `backend/src/paperbull/trading/triggers.py`
- Test: `backend/tests/trading/test_triggers.py`

**Interfaces:**
- Consumes: `evaluate_tick` / `evaluate_open` / `evaluate_candle` (Task 10); `execute_fill` (`trading/fills.py:79`); `apply_slippage`, `slippage_fraction` (`trading/pricing.py`); `rates_for` (`trading/charges.py`); `HoldingAlreadyClosed` (new, Task 11).
- Produces:
  ```python
  async def fire_trigger(
      session: AsyncSession, clock: Clock, *, plan: ExitPlan, decision: TriggerDecision,
      data_quality: str,
  ) -> Order | None
  ```
  Returns the filled order, or `None` when another caller got there first.

This is §4.3's concurrency paragraph in code. The sequence is not negotiable:

1. `SELECT … FOR UPDATE` the **holding** (`plan.holding_id`). This is the lock that serialises a trigger against a racing manual sell.
2. Re-read the holding's `qty`. **If it is zero, return `None`** — the position closed while we waited. §4.3: "a racing manual sell gets *holding already closed*". From the trigger's side that is not an error, it is a no-op; raising would turn a normal race into a logged exception on the tick path.
3. Lock the **portfolio** too, before the order insert, so the lock order stays **portfolio-then-order** as everywhere else. Note the ordering problem explicitly in a comment: this path locks holding-then-portfolio, which is a *different* order from `place_order`'s portfolio-then-order. Acquire the portfolio lock **first**, then the holding, to keep one global order across the whole engine and avoid a deadlock against a concurrent placement.
4. Insert the sell order with `status = PENDING`, `trigger_reason = decision.reason`, `exit_plan_id = plan.id`, `qty = holding.qty` (the whole position — partial fills are not supported), `type = MARKET`, `validity = DAY`.
5. **Let the unique index decide.** Attempt the insert and catch `IntegrityError` on `ix_orders_one_active_trigger`, returning `None`. Do not pre-check with a `SELECT` for an existing pending trigger order: a check-then-insert is exactly the race the index exists to close, and a reviewer cannot tell the two apart by reading.
6. Price it: `decision.price`, with `apply_slippage(...)` applied **only if `decision.applies_slippage`**.
7. `execute_fill(...)` with the given `data_quality`.

- [ ] **Step 1: Write the failing tests**

```python
async def test_firing_a_stop_sells_the_whole_holding_with_its_reason(
    db_session, clock, holding, plan_with_stop
) -> None:
    decision = evaluate_tick(plan_with_stop, ltp=Decimal("1200.00"))
    order = await fire_trigger(db_session, clock, plan=plan_with_stop,
                               decision=decision, data_quality=DataQuality.LIVE)
    assert order is not None
    assert order.side == OrderSide.SELL and order.type == OrderType.MARKET
    assert order.qty == holding.qty
    assert order.trigger_reason == TriggerReason.STOP_LOSS
    assert order.exit_plan_id == plan_with_stop.id
    assert order.status == OrderStatus.FILLED


async def test_a_stop_fill_is_worse_than_the_trigger_price(
    db_session, clock, holding, plan_with_stop
) -> None:
    # Sell-side slippage moves the price down, never up. A stop that filled at
    # or above its trigger price would be flattering the simulation.
    decision = evaluate_tick(plan_with_stop, ltp=Decimal("1200.00"))
    order = await fire_trigger(...)
    fill = await db_session.scalar(select(Fill).where(Fill.order_id == order.id))
    assert fill.price <= Decimal("1200.0000")


async def test_a_target_fill_has_no_slippage(db_session, clock, holding, plan_with_target) -> None:
    decision = evaluate_tick(plan_with_target, ltp=Decimal("1400.00"))
    order = await fire_trigger(...)
    fill = await db_session.scalar(select(Fill).where(Fill.order_id == order.id))
    assert fill.price == Decimal("1400.0000")


async def test_firing_twice_fills_once(db_session, clock, holding, plan_with_stop) -> None:
    # Two ticks a millisecond apart. The second must be a no-op, not a short
    # position. This is the unique index from Task 7 doing its job.
    decision = evaluate_tick(plan_with_stop, ltp=Decimal("1200.00"))
    first = await fire_trigger(db_session, clock, plan=plan_with_stop,
                               decision=decision, data_quality=DataQuality.LIVE)
    second = await fire_trigger(db_session, clock, plan=plan_with_stop,
                                decision=decision, data_quality=DataQuality.LIVE)
    assert first is not None
    assert second is None


async def test_a_trigger_on_a_closed_holding_is_a_no_op(
    db_session, clock, holding, plan_with_stop
) -> None:
    # A manual sell got there first. §4.3 calls this "holding already closed";
    # from the trigger's side it is a no-op, not an exception on the tick path.
    holding.qty = Decimal("0")
    await db_session.flush()
    decision = evaluate_tick(plan_with_stop, ltp=Decimal("1200.00"))
    assert await fire_trigger(db_session, clock, plan=plan_with_stop,
                              decision=decision, data_quality=DataQuality.LIVE) is None
```

- [ ] **Step 2: Run to verify failure**

Run: `cd backend && uv run pytest tests/trading/test_triggers.py -k fire -v`
Expected: FAIL — `fire_trigger` does not exist.

- [ ] **Step 3: Implement**

Follow the sequence above exactly. The `IntegrityError` catch must be narrow — inspect the constraint name rather than swallowing every integrity failure, or a genuine schema violation elsewhere becomes a silent `None`.

- [ ] **Step 4: Run and prove non-vacuity**

Run: `cd backend && uv run pytest tests/trading -q`
Expected: PASS.

Mutations: remove the zero-qty check (the closed-holding test must fail); replace the `IntegrityError` catch with a pre-`SELECT` check and run the double-fire test under two concurrent sessions (it should become flaky — if it does not, the test is not actually concurrent and should say so in your report); ignore `applies_slippage` and always apply it (the target test must fail).

- [ ] **Step 5: Commit**

```bash
git add backend/src/paperbull/trading/triggers.py backend/tests/trading/test_triggers.py
git commit -m "feat(trading): fire a trigger once, letting the index settle the race"
```

---

### Task 12: The tick hook and the exit-date sweep

**Files:**
- Modify: `backend/src/paperbull/market_data/live/streamer.py:134-137`, `backend/src/paperbull/trading/sweeps.py`, `backend/src/paperbull/worker/celery_app.py`, `backend/src/paperbull/worker/tasks.py`
- Test: `backend/tests/market_data/test_streamer.py`, `backend/tests/trading/test_sweeps.py`

**Interfaces:**
- Consumes: `watched_instruments(redis)`, `refresh_watch_set` (Task 8); `evaluate_tick`, `fire_trigger` (Tasks 10, 11); `Streamer._record` (`streamer.py:134`).
- Produces: `async def evaluate_triggers_for(sessionmaker: async_sessionmaker[AsyncSession], clock: Clock, redis: Redis, *, quotes: Sequence[Quote]) -> int` in `triggers.py`, called from `Streamer._record`; and `async def fire_due_exit_dates(session: AsyncSession, clock: Clock, *, sessions: MarketSessions) -> int` in `sweeps.py` with a Celery task `paperbull.exit_date_triggers`.

  **Note the first parameter is a sessionmaker, not a session.** This function decides whether to touch the database at all, so it has to own that decision — handing it an already-open session would mean the caller paid for one before knowing if it was needed, which is the whole cost this design avoids.

**The tick path's cost discipline is the point of this task.** `_record` runs for every quote batch. It must do, in order: read the watch set (one Redis `SMEMBERS`), intersect it with the batch's instrument ids, and **return immediately if the intersection is empty** — which is the normal case. Only then open a database session.

The streamer's `sessionmaker` is optional (`Streamer.sessionmaker` can be `None` in some test configurations), so the hook must no-op cleanly when it is absent rather than raising on the hot path.

Call `refresh_watch_set` once in `Streamer.run()` at startup, so a flushed Redis rebuilds rather than leaving every trigger silently dead.

**The exit-date trigger is a clock event, not a price event**, so it does not belong in the tick path at all. §4.3: market sell at **15:20 IST on the last trading day ≤ exit date**. Note the subtlety — if a plan's exit date is a Saturday, it fires on the Friday, so the sweep asks "is today the last trading day at or before any plan's exit date", not "does any plan's exit date equal today".

- [ ] **Step 1: Write the failing tests**

In `tests/market_data/test_streamer.py`:

```python
async def test_a_tick_for_an_unwatched_instrument_costs_no_database_work(
    redis_client, db_sessionmaker, clock
) -> None:
    # The hot path: almost every tick is for an instrument nobody has a plan on.
    # A sessionmaker that raises if called is how we prove no query was made.
    def exploding_sessionmaker():  # noqa: ANN202
        raise AssertionError("the tick path opened a database session for an unwatched tick")

    streamer = make_streamer(redis_client, clock, [], sessionmaker=exploding_sessionmaker)
    await streamer._record([quote(1, "1250", ts=OPEN, source="upstox_ws")])
    # No exception means no session was opened.


async def test_a_tick_for_a_watched_instrument_evaluates_its_plan(
    redis_client, db_sessionmaker, clock, instrument, holding_with_stop_at_1200
) -> None:
    streamer = make_streamer(redis_client, clock, [], sessionmaker=db_sessionmaker)
    await refresh_watch_set(session, redis_client)

    await streamer._record([quote(instrument.id, "1199", ts=OPEN, source="upstox_ws")])

    order = await session.scalar(select(Order).where(Order.trigger_reason.is_not(None)))
    assert order is not None and order.status == OrderStatus.FILLED
```

In `tests/trading/test_sweeps.py`:

```python
async def test_an_exit_date_fires_on_the_last_trading_day_before_it(
    db_session, clock, holding, nse_sessions
) -> None:
    # Exit date is a Saturday; the last trading day at or before it is the
    # Friday, so the sweep must fire on Friday rather than never.
    await set_plan(db_session, redis_client, holding=holding, stop_loss=None,
                   target=None, exit_date=date(2026, 9, 12))  # Saturday
    clock.set(datetime(2026, 9, 11, 9, 50, tzinfo=UTC))        # Friday 15:20 IST

    fired = await fire_due_exit_dates(db_session, clock, sessions=nse_sessions)
    assert fired == 1


async def test_an_exit_date_in_the_future_does_not_fire(
    db_session, clock, holding, nse_sessions
) -> None:
    await set_plan(db_session, redis_client, holding=holding, stop_loss=None,
                   target=None, exit_date=date(2026, 12, 31))
    clock.set(datetime(2026, 9, 11, 9, 50, tzinfo=UTC))
    assert await fire_due_exit_dates(db_session, clock, sessions=nse_sessions) == 0
```

- [ ] **Step 2: Run to verify failure**

Run: `cd backend && uv run pytest tests/market_data/test_streamer.py -k watched tests/trading/test_sweeps.py -k exit_date -v`
Expected: FAIL on all four.

- [ ] **Step 3: Implement the hook**

In `_record`, after the existing publish:

```python
    async def _record(self, quotes: Sequence[Quote]) -> None:
        for quote in quotes:
            self._aggregator.add(quote)
        await self.store.publish(quotes)
        # Triggers are evaluated on every tick (§4.3), but the question "does
        # anyone have a plan on this instrument" is answered from a Redis set
        # rather than from Postgres: a tick batch arrives every few seconds for
        # up to 500 instruments and the answer is almost always no. Only a
        # non-empty intersection opens a session.
        if self.sessionmaker is None:
            return
        await evaluate_triggers_for(self.sessionmaker, self.clock, self.store.redis, quotes=quotes)
```

Read `store.py` for how to reach the Redis client from `TickStore` — if it is private, add a narrow accessor rather than reaching into `_redis` from another module.

`evaluate_triggers_for` must swallow and log its own exceptions. A failing trigger evaluation must not kill the streamer's publish loop — the prices are the primary product and must keep flowing. Mirror the "degrade, don't die" comment already at `streamer.py:220`.

- [ ] **Step 4: Schedule the exit-date sweep**

```python
    # 15:20 IST, per §4.3. Ten minutes before the close, so a market sell has a
    # session left to fill in.
    "exit-date-triggers": {
        "task": "paperbull.exit_date_triggers",
        "schedule": crontab(minute=50, hour=9),  # 15:20 IST == 09:50 UTC
    },
```

Verify the UTC conversion yourself against the other entries in that file rather than trusting this comment — the existing schedule's hours will tell you whether Beat is running on UTC or IST, and getting it wrong means the sweep fires at the wrong time of day every day.

- [ ] **Step 5: Run and prove non-vacuity**

Run: `cd backend && uv run pytest tests/market_data tests/trading -q`
Expected: PASS.

Mutations: remove the watch-set intersection so every tick opens a session (the exploding-sessionmaker test must fail); change the exit-date comparison from "last trading day ≤ date" to "== date" (the Saturday test must fail).

- [ ] **Step 6: Close Task 5's deferred half — fire triggers on the opening price**

`fire_trigger` exists only now, so this is the first point at which Task 5's
session-open sweep can do the other thing §4.3 asks of it. Add to
`fill_at_session_open`, **before** the queued-order loop:

for each live exit plan whose holding has qty > 0 and whose instrument has an
`opening_price` today, call `evaluate_open(plan, open_price=...)` and
`fire_trigger(...)` on a decision, passing the `OpeningPrice`'s own
`data_quality`.

Tests, in `tests/trading/test_sweeps.py`:

```python
async def test_a_stock_that_gapped_below_its_stop_sells_at_the_open(
    db_session, clock, holding, nse_sessions, redis_client
) -> None:
    # The overnight gap: stop at 1200, previous close 1250, session opens at
    # 1100. The stop price never traded, so the fill is at 1100 -- filling at
    # 1200 would invent 100 rupees a share the market never offered.
    await set_plan(db_session, redis_client, holding=holding,
                   stop_loss=Decimal("1200.00"), target=None, exit_date=None)
    db_session.add(CandleMinute(
        instrument_id=holding.instrument_id, ts=OPEN_TS,
        open=Decimal("1100.00"), high=Decimal("1120.00"),
        low=Decimal("1090.00"), close=Decimal("1110.00"),
        volume=500, source="upstox_ws",
    ))
    await db_session.commit()
    clock.set(OPEN_TS + timedelta(minutes=2))

    await fill_at_session_open(db_session, clock, sessions=nse_sessions)

    order = await db_session.scalar(select(Order).where(Order.trigger_reason.is_not(None)))
    assert order is not None
    fill = await db_session.scalar(select(Fill).where(Fill.order_id == order.id))
    assert fill.price <= Decimal("1100.0000")   # at the open, after sell slippage


async def test_a_gapped_stop_sells_before_a_queued_buy_adds_to_the_position(
    db_session, clock, holding, nse_sessions, redis_client
) -> None:
    # A protective instruction the trader set beats an order they placed before
    # the gap existed. Pinned by order of the two fills' `filled_at`.
    ...
```

Mutation: run the queued-order loop first and confirm the ordering test fails.

- [ ] **Step 7: Commit**

```bash
git add backend/src/paperbull/market_data/live/streamer.py backend/src/paperbull/trading/triggers.py \
  backend/src/paperbull/trading/sweeps.py backend/src/paperbull/worker \
  backend/tests/market_data/test_streamer.py backend/tests/trading/test_sweeps.py
git commit -m "feat(trading): evaluate triggers on every tick, at the open, and on the clock"
```

---

### Task 13: A limit order the session reaches later in the day

**Files:**
- Modify: `backend/src/paperbull/trading/sweeps.py`, `backend/src/paperbull/trading/exit_plans.py`, `backend/src/paperbull/market_data/live/streamer.py`
- Test: `backend/tests/trading/test_sweeps.py`

**Interfaces:**
- Consumes: `fills_at_open` is **not** the right function here (it answers a question about an opening price); `execute_fill`, `apply_slippage`, `rates_for`; `watched_instruments` (Task 8).
- Produces:
  ```python
  def crosses(order: Order, ltp: Decimal) -> bool          # in opening.py, beside fills_at_open
  async def fill_crossing_limits(
      sessionmaker: async_sessionmaker[AsyncSession], clock: Clock, *, quotes: Sequence[Quote]
  ) -> int                                                  # in sweeps.py
  ```
  and `WATCH_KEY` now covers instruments with **either** a live exit plan **or** a pending limit order.

**This task exists because the plan's own self-review found it missing.** §4.2 says a limit buy fills "when LTP ≤ limit, at LTP" — not only at the session open. Task 5 handles the open; Task 12 handles exit plans. Without this, a limit order placed at ₹1,200 while the stock trades at ₹1,250 never fills even when the price comes to ₹1,200 at noon. That is the same "nothing fills a pending order" hole every M2c screen had to apologise for, and shipping M2b without it would leave the apology half-true in a way nobody would notice until a user complained.

**The watch set has to grow.** Task 8 built it for exit plans. A pending limit order is the second reason to care about an instrument's ticks, so:

- `place_order` adds the instrument to the watch set when it leaves an order pending with a limit price.
- `cancel_order`, `expire_due_orders` and a fill all remove it **only if no other live plan or pending limit order remains** for that instrument — so the removal is a recount, not a blind `SREM`.
- `refresh_watch_set` rebuilds from both sources, so a Redis flush still degrades to a rebuild.

Write the recount as a single query rather than two round trips, and comment why a blind `SREM` is wrong: two users with limit orders on the same stock would have the first fill silently stop the second from ever filling.

- [ ] **Step 1: Write the failing tests**

```python
async def test_a_limit_buy_fills_when_the_price_comes_to_it_intraday(
    db_session, clock, store, instrument, nse_sessions, user, redis_client
) -> None:
    # Placed mid-session at 1200 while the stock traded at 1250. Nothing in M2a
    # or M2c fills this; the session-open sweep does not apply because the
    # session already opened above it.
    portfolio = await create_portfolio(db_session, clock, user_id=user.id,
                                       name="Practice", starting_capital=Decimal("1000000.00"))
    placed = await place_order(
        db_session, clock, store, portfolio=portfolio,
        request=OrderRequest(instrument_id=instrument.id, side=OrderSide.BUY,
                             type=OrderType.LIMIT, qty=Decimal("10"),
                             limit_price=Decimal("1200.0000"), validity=Validity.DAY),
        sessions=nse_sessions,
    )
    assert placed.order.status == OrderStatus.PENDING

    filled = await fill_crossing_limits(
        sessionmaker, clock,
        quotes=[quote(instrument.id, "1199.50", ts=NOW, source="upstox_ws")],
    )
    assert filled == 1
    await db_session.refresh(placed.order)
    assert placed.order.status == OrderStatus.FILLED
    fill = await db_session.scalar(select(Fill).where(Fill.order_id == placed.order.id))
    # At the LTP, per §4.2 -- not at the limit, and with no slippage, because
    # §4.2 gives limit orders none.
    assert fill.price == Decimal("1199.5000")


async def test_a_tick_that_does_not_reach_the_limit_fills_nothing(...) -> None:
    filled = await fill_crossing_limits(
        sessionmaker, clock,
        quotes=[quote(instrument.id, "1201.00", ts=NOW, source="upstox_ws")],
    )
    assert filled == 0


async def test_a_limit_sell_mirrors_it(...) -> None:
    # Sell at 1300; a tick at 1300.50 crosses.
    ...


async def test_a_placed_limit_order_joins_the_watch_set(...) -> None:
    # Otherwise the tick path never looks at this instrument and the order above
    # could only fill by luck.
    assert instrument.id in await watched_instruments(redis_client)


async def test_one_user_s_fill_does_not_unwatch_another_user_s_pending_limit(
    db_session, clock, store, instrument, nse_sessions, redis_client
) -> None:
    # Two users, limit orders on the same stock at different prices. The first
    # filling must not remove the instrument from the watch set, or the second
    # never fills. A blind SREM is the bug this pins.
    ...
    assert instrument.id in await watched_instruments(redis_client)


async def test_filling_a_crossing_limit_twice_fills_once(...) -> None:
    # Invariant 4 again, from a third caller.
    assert await fill_crossing_limits(...) == 1
    assert await fill_crossing_limits(...) == 0
```

Fill in the elided bodies; do not commit `...`.

- [ ] **Step 2: Run to verify failure**

Run: `cd backend && uv run pytest tests/trading/test_sweeps.py -k crossing -v`
Expected: FAIL — `fill_crossing_limits` does not exist.

- [ ] **Step 3: Implement**

`crosses(order, ltp)` is the intraday twin of `fills_at_open`, and the two are deliberately separate functions with the same comparison: one is asked about an opening price and the other about a tick, and a single function taking a `price` would lose that distinction at every call site. Put it beside `fills_at_open` in `opening.py` and say so in a comment.

`fill_crossing_limits` follows the same locking discipline as Task 5 — portfolio-then-order, `ACTIVE` portfolios only, commit per portfolio. It fills at the **tick price**, with no slippage (§4.2: limit orders have no slippage), and `data_quality` taken from the quote's own mode, mapped exactly as `pricing.reference_quote` maps it: a `live` tick is `LIVE`, anything else is `DELAYED`. Never label a delayed tick's fill as live.

- [ ] **Step 4: Hook it into the tick path**

In `Streamer._record`, call `fill_crossing_limits` alongside `evaluate_triggers_for`, behind the **same** watch-set check — one Redis read serves both. Both must swallow and log their own exceptions so neither can stop prices flowing.

- [ ] **Step 5: Run and prove non-vacuity**

Run: `cd backend && uv run pytest tests/trading tests/market_data -q`
Expected: PASS.

Mutations: fill at `order.limit_price` instead of the tick price (the first test's exact-price assertion must fail); apply slippage (same); make the watch-set removal a blind `SREM` (the two-user test must fail); drop the `status == PENDING` filter (the fill-once test must fail).

- [ ] **Step 6: Commit**

```bash
git add backend/src/paperbull/trading/sweeps.py backend/src/paperbull/trading/opening.py \
  backend/src/paperbull/trading/exit_plans.py backend/src/paperbull/market_data/live/streamer.py \
  backend/tests/trading/test_sweeps.py
git commit -m "feat(trading): a limit order fills when the price comes to it, not only at the open"
```

---

### Task 14: Reconciliation, for the triggers that fired while nobody was watching

**Files:**
- Create: `backend/src/paperbull/trading/reconcile.py`, `backend/tests/trading/test_reconcile.py`
- Modify: `backend/src/paperbull/market_data/live/streamer.py` (call it from `run()`)

**Interfaces:**
- Consumes: `evaluate_candle` (Task 10), `fire_trigger` (Task 11), `CandleMinute`, `ExitPlan`.
- Produces: `async def reconcile_missed_triggers(session, clock, *, sessions: MarketSessions, since: datetime | None = None) -> int`.

§4.3: "on streamer restart, replay 1-min candles (or day high/low) since the last evaluation; fire missed triggers using the rules above; **mark fills `reconciled`**."

This is the one path that is allowed to fill at a price nobody was watching arrive, so it must be honest about that: every fill it creates carries `data_quality = DataQuality.RECONCILED`, which the holdings table and the blotter already render distinctly. A reconciled fill priced as `live` would be the exact dishonesty this project's whole data-quality discipline exists to prevent.

**Where does `since` come from?** The last evaluated minute, stored in Redis by the tick path as a single key (`pb:trigger_cursor`), read at startup. If it is absent — a fresh Redis, or a first deployment — reconcile from the **start of the current trading session only**, never from an unbounded history: replaying three months of candles on a cold start would fire a long-closed stop against today's holding.

- [ ] **Step 1: Write the failing tests**

```python
async def test_a_stop_breached_during_a_streamer_outage_fires_on_restart(
    db_session, clock, holding, nse_sessions, redis_client
) -> None:
    await set_plan(db_session, redis_client, holding=holding,
                   stop_loss=Decimal("1200.00"), target=None, exit_date=None)
    # The streamer was down from 10:00 to 10:05 and the price went through the
    # stop in that window. Nothing was evaluating ticks, so nothing fired.
    for minute, low in enumerate(["1240.00", "1210.00", "1180.00", "1195.00", "1230.00"]):
        db_session.add(CandleMinute(
            instrument_id=holding.instrument_id,
            ts=datetime(2026, 9, 11, 4, 30, tzinfo=UTC) + timedelta(minutes=minute),
            open=Decimal("1240.00"), high=Decimal("1245.00"),
            low=Decimal(low), close=Decimal(low), volume=100, source="upstox_ws",
        ))
    await db_session.commit()
    clock.set(datetime(2026, 9, 11, 4, 36, tzinfo=UTC))

    fired = await reconcile_missed_triggers(
        db_session, clock, sessions=nse_sessions,
        since=datetime(2026, 9, 11, 4, 30, tzinfo=UTC),
    )
    assert fired == 1
    order = await db_session.scalar(select(Order).where(Order.trigger_reason.is_not(None)))
    fill = await db_session.scalar(select(Fill).where(Fill.order_id == order.id))
    # Honest about what it is: nobody watched this price arrive.
    assert fill.data_quality == DataQuality.RECONCILED
    # Fired at the stop, from the candle whose low first reached it -- not at the
    # worst low in the window, and not at the latest close.
    assert fill.price <= Decimal("1200.0000")


async def test_reconciliation_fires_the_earliest_breach_not_the_worst(
    db_session, clock, holding, nse_sessions, redis_client
) -> None:
    # Two candles both breach. The trigger fired once, in the first of them --
    # a simulation that picked the worse price would be inventing a loss.
    ...


async def test_a_cold_start_reconciles_only_this_session(
    db_session, clock, holding, nse_sessions, redis_client
) -> None:
    # No cursor in Redis. A months-old candle that breached the stop must not
    # fire today -- the holding may have been bought since.
    db_session.add(CandleMinute(
        instrument_id=holding.instrument_id,
        ts=datetime(2026, 6, 1, 5, 0, tzinfo=UTC),
        open=Decimal("1100.00"), high=Decimal("1100.00"),
        low=Decimal("1000.00"), close=Decimal("1050.00"), volume=100, source="upstox_ws",
    ))
    await db_session.commit()
    assert await reconcile_missed_triggers(db_session, clock, sessions=nse_sessions, since=None) == 0


async def test_reconciliation_is_idempotent(db_session, clock, holding, nse_sessions, redis_client) -> None:
    # A crash loop must not sell the same holding five times. Task 7's unique
    # index and Task 11's zero-qty check are what make the second run a no-op.
    ...
    assert await reconcile_missed_triggers(...) == 1
    assert await reconcile_missed_triggers(...) == 0
```

Fill in the elided bodies; do not commit `...`.

- [ ] **Step 2: Run to verify failure**

Run: `cd backend && uv run pytest tests/trading/test_reconcile.py -v`
Expected: FAIL — module does not exist.

- [ ] **Step 3: Implement**

For each live plan whose holding still has qty > 0, walk that instrument's `candles_1m` from `since` (or the session start) in **ascending `ts` order**, calling `evaluate_candle` per bar, and `fire_trigger` on the **first** bar that fires — then stop for that plan. Ascending order and first-match are both load-bearing: the trigger happened at a moment in time, and picking any other bar reports a price the trader could not have got.

Pass `data_quality=DataQuality.RECONCILED` to `fire_trigger`.

- [ ] **Step 4: Call it at streamer start**

In `Streamer.run()`, before the loops start, call `refresh_watch_set` and then `reconcile_missed_triggers`, both guarded on `sessionmaker is not None` and both wrapped so a failure logs and continues — a streamer that will not start because reconciliation failed delivers no prices at all, which is worse than a late trigger.

- [ ] **Step 5: Run and prove non-vacuity**

Run: `cd backend && uv run pytest tests/trading tests/market_data -q`
Expected: PASS.

Mutations: order the candle walk `.desc()` (the earliest-breach test must fail); pass `DataQuality.LIVE` (the data-quality assertion must fail); drop the cold-start session bound (that test must fail).

- [ ] **Step 6: Commit**

```bash
git add backend/src/paperbull/trading/reconcile.py backend/tests/trading/test_reconcile.py \
  backend/src/paperbull/market_data/live/streamer.py
git commit -m "feat(trading): reconcile triggers missed while the streamer was down"
```

---

### Task 15: Exit-plan fields in the order ticket

**Files:**
- Modify: `frontend/src/components/OrderTicket.tsx`, `frontend/src/api/trading.ts`
- Test: `frontend/src/components/OrderTicket.test.tsx`

**Interfaces:**
- Consumes: the three routes from Task 9, via three new `tradingApi` methods — `exitPlan(portfolioId, instrumentId)`, `setExitPlan(portfolioId, instrumentId, body)`, `clearExitPlan(portfolioId, instrumentId)` — all typed from `components["schemas"]["ExitPlanOut"]` / `["ExitPlanIn"]`. **Do not hand-write these types.**

Three stop-loss / target / exit-date inputs, shown **only when the user holds the stock or is buying it** — an exit plan on a position you do not have and are not opening is meaningless. §4.3's keep/replace: when the user already has a plan on this holding and is buying more, ask before overwriting it.

**Constraints this screen already lives under, from M2c's three fix rounds — re-read `OrderTicket.tsx` before editing:**

- **No money arithmetic in TypeScript.** The stop and target are values the user types and the server validates and aligns to tick size. Do not compute a percentage-based stop on the client, do not compute "risk per share", and do not round a price. If a rupee loss-if-stopped readout is wanted, it is a server field — and it is not in this milestone.
- Every input is `disabled` while `place.isPending` (the whole form locks during placement).
- A failed fetch is not an empty one: `exitPlan` returning 404 means "no plan", but a 503 means "we do not know", and those must not render the same way.
- The existing `role="alert"` / visible-message pattern, not a `title` tooltip — M2c's final review was explicit that a `title` on a disabled control reaches neither keyboard nor screen reader.

- [ ] **Step 1: Write the failing tests**

```tsx
it("offers no exit plan fields for a stock the user neither holds nor is buying", async () => {
  // Selling out of a position: an exit plan on what you are closing is noise.
  ...
  await userEvent.click(screen.getByRole("button", { name: "Sell" }));
  expect(screen.queryByLabelText(/stop-loss/i)).not.toBeInTheDocument();
});

it("sends the stop and target with the placement", async () => {
  ...
  await userEvent.type(screen.getByLabelText(/stop-loss/i), "1200");
  await userEvent.type(screen.getByLabelText(/target/i), "1400");
  await userEvent.click(screen.getByRole("button", { name: /^Place/ }));
  await waitFor(() => {
    const put = fetchFn.mock.calls.find(([url, init]) =>
      String(url).endsWith("/exit-plan") && init?.method === "PUT");
    expect(JSON.parse(String(put?.[1]?.body))).toMatchObject(
      { stop_loss: "1200", target: "1400" });
  });
});

it("asks before replacing an existing plan when buying more", async () => {
  // §4.3: buying more of a held stock prompts keep/replace. Silently
  // overwriting a stop the user set last week is the failure mode.
  ...
  expect(await screen.findByText(/already has an exit plan/i)).toBeInTheDocument();
  expect(screen.getByRole("button", { name: /keep/i })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: /replace/i })).toBeInTheDocument();
});

it("keeps the existing plan when the user chooses keep", async () => {
  // And sends no PUT at all -- "keep" means do not touch it.
  ...
  await userEvent.click(screen.getByRole("button", { name: /keep/i }));
  await userEvent.click(screen.getByRole("button", { name: /^Place/ }));
  await waitFor(() => expect(screen.getByRole("status")).toBeInTheDocument());
  expect(fetchFn.mock.calls.filter(([url, init]) =>
    String(url).endsWith("/exit-plan") && init?.method === "PUT")).toHaveLength(0);
});

it("distinguishes a failed exit-plan fetch from having no plan", async () => {
  // 503, not 404. "No plan" and "we could not find out" are different facts.
  ...
  expect(await screen.findByRole("alert")).toHaveTextContent(/unavailable/i);
  expect(screen.queryByLabelText(/stop-loss/i)).not.toBeInTheDocument();
});

it("disables the exit plan inputs while a placement is in flight", async () => {
  ...
  await waitFor(() => expect(screen.getByLabelText(/stop-loss/i)).toBeDisabled());
});
```

- [ ] **Step 2: Run to verify failure**

Run: `cd frontend && npx vitest run src/components/OrderTicket.test.tsx`
Expected: FAIL — the fields do not exist.

- [ ] **Step 3: Implement**

Add the three methods to `api/trading.ts` following the file's existing shape. Add the fields and the keep/replace prompt to `OrderTicket.tsx`. The plan is written **after** a successful placement, not before — an exit plan for an order that was rejected would outlive the thing it was attached to.

- [ ] **Step 4: Run**

Run: `cd frontend && npx vitest run && npx tsc --noEmit`
Expected: PASS, clean.

Prove non-vacuity per test and report the mutation used for each.

- [ ] **Step 5: Commit**

```bash
git add frontend/src/components/OrderTicket.tsx frontend/src/components/OrderTicket.test.tsx \
  frontend/src/api/trading.ts
git commit -m "feat(web): set a stop, a target and an exit date with the order"
```

---

### Task 16: Browser round trip, docs and the gate

**Files:**
- Create: `frontend/e2e/exit-plans.spec.ts`
- Modify: `README.md`, `docs/superpowers/notes/2026-09-29-m2a-deferred.md`
- Create: `docs/superpowers/notes/2026-10-07-m2b-deferred.md`

- [ ] **Step 1: The browser round trip**

One spec: place a buy with a stop and a target, then reload and confirm the plan persisted. Use `login(page)` from `e2e/helpers.ts` — do not hand-roll a signup. The suite runs on its own ports (8001/5174), its own `paperbull_e2e` database and its own Redis logical databases, so it is safe to run with a dev stack up.

The market will be closed in most runs, so the order will be pending; assert the plan round-trips regardless of whether the order filled. **Do not make the spec's assertions conditional on anything it cannot control** beyond the one documented open/closed branch.

- [ ] **Step 2: Strike what this milestone closed, in M2a's note**

`docs/superpowers/notes/2026-09-29-m2a-deferred.md` lines 59-87 are the "Next milestone (M2b)" list. Strike through (`~~...~~`, as that file already does elsewhere) each item this milestone closed, and add one line saying where it landed:

- session-open fills → Task 5
- exit plans, triggers, reconciliation → Tasks 7-14
- scheduling `expire_due_orders` → Task 2
- `reset_portfolio` stranding pending orders → Task 3

Leave `portfolio_snapshots`, the Nifty 50 benchmark and the WebSocket events **unstruck** — they are M2d. Also strike the three "correctness items worth a look before M2b builds on them" that Task 1 and Task 3 closed, and leave the two they did not (`IST` as the hard-coded day boundary; the charge path's missing asset-class dimension).

- [ ] **Step 3: Write M2b's own deferred note**

`docs/superpowers/notes/2026-10-07-m2b-deferred.md`. It must record, each with its reason:

- **The circuit-band rules in §4.2 and §4.3**, both halves, naming them as spec requirements not built because no ingested source carries circuit data — the same reason M2a deferred §4.1's half. This is the one thing in this plan most likely to be quietly dropped, and a dropped requirement and a deferred one look identical in the code.
- **§4.3's fill-price asymmetry** (stop gets slippage, target does not) as a spec ambiguity to resolve with the project owner: the table says one thing, the sentence beneath it implies another, and the asymmetry flatters the simulation on the target side.
- **Partial-sell plan retention, and what happens at zero.** §4.3 says a manual partial sell keeps the plan for the remaining quantity; verify that holds given `fire_trigger` sells `holding.qty` at fire time rather than a stored quantity. Then check the case the spec does not mention: a manual sell that closes the position entirely leaves an `ExitPlan` row attached to a zero-qty holding and its instrument in the watch set, so every tick for it does database work to discover there is nothing to do. Record whether that is cleaned up and where.
- Anything the implementation surfaced that the plan did not anticipate.

- [ ] **Step 4: README**

Add exit plans to the paper-trading section: what a plan is, that triggers are evaluated on every tick and reconciled on restart, that a reconciled fill is labelled as such, and that circuit-band gating is not implemented.

- [ ] **Step 5: The gate**

Run `make check` from the repo root. It is safe with a dev stack running — verified at the end of M2c, and the browser legs use their own ports and database. Report: backend test count, line coverage for `paperbull.trading` and `paperbull.market_data` **separately** (both must be ≥ 90 %), frontend test count, and e2e spec count.

Then walk §4.2, §4.3 and §4.7 line by line against the code and state, item by item, whether it holds and what the evidence is. Any §4 requirement that is neither implemented nor in a deferred note is a gate failure.

- [ ] **Step 6: Commit**

```bash
git add README.md docs/superpowers/notes frontend/e2e/exit-plans.spec.ts
git commit -m "docs: record what M2b closed and what it deliberately did not"
```

---

## Definition of done

1. `make check` passes: ruff, `mypy --strict`, the backend suite with ≥ 90 % line coverage on `paperbull.trading` and `paperbull.market_data`, `tsc --noEmit`, Vitest, Playwright.
2. A market order placed while the market is closed fills at the next session's **opening** price, with buy slippage moving it up and sell slippage down, and its fill is labelled `delayed` — never `live`.
3. A limit order the session open does not reach stays pending with its cash still reserved, **and fills later in the session when a tick reaches its limit** — at the tick price, with no slippage.
4. A stop-loss fires on a tick at or below the stop, sells the whole holding, and records `trigger_reason = "stop_loss"`.
5. **A gap through a stop fills at the open, not at the stop** — the stop price never traded, and filling there invents money. A gapped stop also sells *before* any queued buy on the same instrument adds to the position.
6. A candle containing both the stop and the target fires the **stop** (§4.3's pessimistic assumption), and a test proves the order of those two checks matters.
7. Two simultaneous triggers on one plan produce **one** fill, enforced by `ix_orders_one_active_trigger` rather than by a check-then-insert.
8. A trigger on a holding a manual sell already closed is a no-op, not an exception on the tick path.
9. An exit date fires at 15:20 IST on the **last trading day at or before** it, so a Saturday exit date fires on the Friday.
10. A stop breached while the streamer was down fires on restart, priced from the **earliest** breaching candle, with the fill labelled `reconciled`.
11. A tick for an instrument with no exit plan opens **no database session** — proven by a sessionmaker that raises if called.
12. A reset cancels pending orders and releases their reserved cash, so nothing in this milestone can fill an order on an archived portfolio.
13. `expire_due_orders` is scheduled, so DAY and GTC validity are enforced.
14. No money arithmetic that is stored or sent was computed in TypeScript.
15. Every §4.2 / §4.3 / §4.7 requirement is either implemented or named in `2026-10-07-m2b-deferred.md`. Silence is a gate failure.
