import { execFileSync } from "node:child_process";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { expect, type Page, test } from "@playwright/test";
import { E2E_DATABASE_URL, E2E_PSQL_URL, E2E_REDIS_URL } from "../playwright.config";
import { login } from "./helpers";

// M2e's round trip: §3.4's two portfolio rows (a split/bonus that moves a
// holding with no trade, a dividend that credits cash with no trade) and the
// scope trap beside them (a pending limit order cancelled, but only the one
// placed before the application).
//
// **Why the pre-existing holding, order and action rows are seeded with SQL
// rather than placed through the UI, unlike trading.spec.ts.** Every order
// placement in this app resolves `fills_now` as `market_open AND …`
// (`trading/quoting.py`) -- there is no path, market or limit, that fills
// immediately while the exchange is closed. `trading.spec.ts` and
// `exit-plans.spec.ts` accept that and branch on whichever the clock gives
// them; this spec cannot, because its entire point is a holding that exists
// *before* the sweep runs, deterministically, so the sweep's own effect (not
// a market order that may or may not have filled) is what the assertions
// below are measuring. That is the same reasoning `equity-curve.spec.ts`
// already gives for seeding `portfolio_snapshots` and `market_series`
// directly: both are rows this project's API has no way to produce inside a
// test's runtime. **So this spec never takes a market-hours branch at all**,
// unlike every other spec in this directory that places an order -- there is
// nothing here to measure and report.
//
// What is **not** seeded, and must not be: the adjusted holding, the
// cancelled order and the dividend credit. Those come from calling the real
// `apply_due_corporate_actions` (`trading/corporate_actions.py`) -- Task 6's
// sweep, the same function the 08:45 IST beat entry calls (Task 7). This
// suite runs no Celery worker, so the beat schedule itself is not exercised
// here; the function it calls is, directly, which is all a browser round
// trip can observe one layer below the scheduler.
//
// **The one fact that would make this spec's own numbers wrong**:
// `corporate_actions.price_factor` is the *reciprocal* of §3.4's ratio.
// `adjust()` divides `qty` by it and multiplies `avg_cost` by it, so a
// "Bonus 1:1" is stored as `0.5` and **doubles** a position, not halves it.

// `import.meta.url`, not `__dirname`: this project's TS runs as ESM
// (`vite.config.ts`, `package.json`'s `"type": "module"`), which has no
// CommonJS `__dirname`.
const BACKEND_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..", "backend");

// RELIANCE and INFY are both in the demo bhavcopy `webServer` seeds on every
// run (`backend/data/demo/EQUITY_L.csv` / `BhavCopy_NSE_CM_*.csv`), so their
// `instruments` rows always exist by the time a spec's own webServer answers
// `/api/v1/health` -- looked up by symbol below rather than assumed by id,
// since insertion order is not this spec's contract to pin.
const RELIANCE_ISIN = "INE002A01018";
const INFY_ISIN = "INE009A01021";

// What the pending limit order reserves, and what the dividend credits, each
// a round number precisely so the cash arithmetic below is exact rather than
// a rounding-tolerant range. 100 x 1200.00 and 200 x 600.00 both land on
// 1,20,000.00 for the same reason -- a factor that divides evenly. §3.4's
// harder case (a factor that does not) is a backend property, pinned in
// `tests/trading/test_corporate_actions.py` and `test_invariants.py`, not
// re-proven here: this spec's job is that the *browser* sees the real
// applier's effect, not a second proof of the arithmetic's precision.
const RELIANCE_QTY_BEFORE = "100";
const RELIANCE_AVG_COST_BEFORE = "₹1,200.00";
const RELIANCE_QTY_AFTER = "200";
const RELIANCE_AVG_COST_AFTER = "₹600.00";

const PENDING_ORDER_RESERVED = "11000.00";
const INFY_DIVIDEND_PER_SHARE = "5.00";
const INFY_QTY = "50";

const CASH_BEFORE_SWEEP = "₹9,89,000.00"; // 10,00,000.00 - 11,000.00 reserved
const CASH_AFTER_SWEEP = "₹10,00,250.00"; // + 11,000.00 released + 250.00 dividend

function cash(page: Page) {
  return page.locator('dt:text-is("Cash") + dd');
}

// Every row this spec needs that the app has no production path to create
// inside a test: a holding with no fill behind it, a pending limit order
// with no quote behind it, and the two `corporate_actions` rows themselves
// (ordinarily written by the 07:30 ingest, Task 1 of this milestone, against
// NSE's own corporate-actions file -- not something this suite fetches).
// `marker` keeps the two actions' `(isin, ex_date, subject)` unique across
// repeated runs against the persistent `paperbull_e2e` database: the global
// `applied_at` stamp this milestone writes means a re-run of this exact row
// would no longer be `due`, so reusing one literal subject across runs on
// the same IST day would make the *second* run's seed collide on
// `uq_corporate_actions_isin_ex_subject` before the sweep is ever called.
function seedFixtures(portfolioId: number, marker: string): void {
  const sql = `
    DO $e2e$
    DECLARE
      reliance_id integer;
      infy_id integer;
      new_order_id bigint;
      ex_date_ist date := ((now() AT TIME ZONE 'Asia/Kolkata')::date - 1);
    BEGIN
      SELECT id INTO reliance_id FROM instruments WHERE symbol = 'RELIANCE';
      SELECT id INTO infy_id FROM instruments WHERE symbol = 'INFY';
      IF reliance_id IS NULL OR infy_id IS NULL THEN
        RAISE EXCEPTION 'corporate-actions.spec.ts: demo seed has not created RELIANCE/INFY';
      END IF;

      -- A holding with no fill behind it: the split below must move it with
      -- no order in between, which is the entire thing a browser can see
      -- that nothing else in this app produces.
      INSERT INTO holdings (portfolio_id, instrument_id, qty, avg_cost, opened_at, updated_at)
      VALUES (${portfolioId}, reliance_id, 100, 1200.00, now() - interval '1 day', now() - interval '1 day');

      INSERT INTO holdings (portfolio_id, instrument_id, qty, avg_cost, opened_at, updated_at)
      VALUES (${portfolioId}, infy_id, ${INFY_QTY}, 1000.00, now() - interval '1 day', now() - interval '1 day');

      -- A pending limit order priced against the pre-split share count:
      -- a GTC order placed at 23:00 IST on the eve of the ex-date, so it
      -- survived overnight to meet the sweep. The sweep below is *late* (the
      -- ex-date was yesterday), and since T12-R2 a late claim cancels only
      -- orders placed before the ex-date's 09:15 open -- the ones priced on
      -- the old quote. An order placed an hour ago, as this one was before,
      -- was priced on the adjusted quote and rightly survives.
      INSERT INTO orders (portfolio_id, instrument_id, side, type, qty, limit_price, validity, status, reserved_amount, placed_at)
      VALUES (${portfolioId}, reliance_id, 'buy', 'limit', 10, 1100.00, 'GTC', 'pending', ${PENDING_ORDER_RESERVED}, (ex_date_ist::timestamp AT TIME ZONE 'Asia/Kolkata') - interval '1 hour')
      RETURNING id INTO new_order_id;

      -- The reservation cancel_order will release. Cash is derived by
      -- summing cash_ledger, never stored, so this is what makes the
      -- pre-sweep cash figure asserted below Rs 9,89,000 rather than the
      -- full Rs 10,00,000 a seed with no matching ledger row would leave it at.
      INSERT INTO cash_ledger (portfolio_id, amount, type, ref_type, ref_id, created_at)
      VALUES (${portfolioId}, -${PENDING_ORDER_RESERVED}, 'reserve', 'order', new_order_id, (ex_date_ist::timestamp AT TIME ZONE 'Asia/Kolkata') - interval '1 hour');

      -- A "Bonus 1:1" is price_factor = held / (new + held) = 1/2, not 1 --
      -- see parser.py and this file's own header comment. It doubles the
      -- RELIANCE holding above, not halves it.
      INSERT INTO corporate_actions (instrument_id, isin, symbol, ex_date, kind, price_factor, subject, created_at)
      VALUES (reliance_id, '${RELIANCE_ISIN}', 'RELIANCE', ex_date_ist, 'bonus', 0.5, 'Bonus 1:1 (${marker})', now());

      INSERT INTO corporate_actions (instrument_id, isin, symbol, ex_date, kind, dividend_amount, subject, created_at)
      VALUES (infy_id, '${INFY_ISIN}', 'INFY', ex_date_ist, 'dividend', ${INFY_DIVIDEND_PER_SHARE}, 'Dividend - Rs ${INFY_DIVIDEND_PER_SHARE} Per Share (${marker})', now());
    END
    $e2e$ LANGUAGE plpgsql;
  `;
  // Same flags as `equity-curve.spec.ts`'s seed, for the same reasons:
  // ON_ERROR_STOP so a schema change fails the test rather than silently
  // asserting against rows that were never written, --no-psqlrc so a local
  // ~/.psqlrc cannot change what this means.
  execFileSync("psql", [E2E_PSQL_URL, "--no-psqlrc", "-q", "-v", "ON_ERROR_STOP=1", "-c", sql], {
    encoding: "utf8",
    stdio: ["ignore", "pipe", "pipe"],
  });
}

// Deletes every row this spec created, so a run leaves `paperbull_e2e` as it
// found it. That database persists between runs, and before this teardown
// existed (ISIN-successions fix wave, W-R7) every run left one more
// "Bonus 1:1" on RELIANCE behind: RELIANCE's candles are adjusted by every
// bonus ever linked to it, so after 23 runs its adjusted volume
// (12,152,819 / 0.5^23 = 1.02e14) overflowed the chart library's limit and
// every spec that opens RELIANCE's stock page failed.
//  - The two `corporate_actions` rows, found by this run's unique `marker`;
//    their `corporate_action_applications` rows go with them (ON DELETE
//    CASCADE).
//  - This run's own portfolio, and with it (all ON DELETE CASCADE) the
//    seeded holdings, order and reservation, and everything the sweep wrote
//    to it. Left behind, its RELIANCE and INFY holdings -- which have no
//    fills, so the late path's fence can never date them -- would be scaled
//    and credited again by every later run's actions.
// The signed-up user stays, as every other spec's does.
function deleteFixtures(portfolioId: number, marker: string): void {
  const sql = `
    BEGIN;
    DELETE FROM corporate_actions
      WHERE isin IN ('${RELIANCE_ISIN}', '${INFY_ISIN}') AND subject LIKE '% (${marker})';
    DELETE FROM portfolios WHERE id = ${portfolioId};
    COMMIT;
  `;
  execFileSync("psql", [E2E_PSQL_URL, "--no-psqlrc", "-q", "-v", "ON_ERROR_STOP=1", "-c", sql], {
    encoding: "utf8",
    stdio: ["ignore", "pipe", "pipe"],
  });
}

// Calls the real sweep -- Task 6's `apply_due_corporate_actions`, the same
// function Task 7's 08:45 IST beat entry calls -- against this suite's own
// database and Redis. Not a Celery dispatch: this suite runs no worker and
// no beat, so this is the function's body, one layer under the scheduler
// Task 7 wired and this spec has no way to wait for in real time anyway.
// `uv run python -c` rather than a committed script, because nothing else in
// this repository needs to call one domain function from outside pytest --
// adding a standing entry point for a single spec would be a second,
// unexercised way to run this sweep for no caller but this one.
function applyDueCorporateActions(): number {
  const script = [
    "import asyncio",
    "",
    "from redis.asyncio import Redis",
    "",
    "from paperbull.platform.clock import SystemClock",
    "from paperbull.platform.db import make_engine, make_sessionmaker",
    "from paperbull.trading.corporate_actions import apply_due_corporate_actions",
    "",
    "",
    "async def main() -> None:",
    `    engine = make_engine(${JSON.stringify(E2E_DATABASE_URL)})`,
    `    redis = Redis.from_url(${JSON.stringify(E2E_REDIS_URL)})`,
    "    try:",
    "        sm = make_sessionmaker(engine)",
    "        async with sm() as session:",
    "            claimed = await apply_due_corporate_actions(session, SystemClock(), redis=redis)",
    '        print(f"claimed={claimed}")',
    "    finally:",
    "        await redis.aclose()",
    "        await engine.dispose()",
    "",
    "",
    "asyncio.run(main())",
  ].join("\n");

  const output = execFileSync("uv", ["run", "python", "-c", script], {
    cwd: BACKEND_ROOT,
    encoding: "utf8",
    stdio: ["ignore", "pipe", "pipe"],
  });
  const claimed = /claimed=(\d+)/.exec(output);
  if (claimed === null) {
    throw new Error(`apply_due_corporate_actions printed no claimed count: ${output}`);
  }
  return Number(claimed[1]);
}

test("a corporate-action sweep adjusts a holding, cancels a stale order and credits a dividend -- with no trade", async ({
  page,
}) => {
  await login(page);
  await page.getByRole("button", { name: "Create a portfolio" }).click();
  await expect(cash(page)).toHaveText("₹10,00,000.00");

  // `page.request` carries the signed-in session cookie, so this is this
  // user's own, single portfolio -- read rather than guessed, because specs
  // run in parallel against one database and "the latest portfolio" could be
  // another worker's (same reasoning as `equity-curve.spec.ts`).
  const listed = await page.request.get("/api/v1/portfolios");
  expect(listed.ok()).toBe(true);
  const portfolios = (await listed.json()) as { id: number }[];
  expect(portfolios).toHaveLength(1);
  const portfolioId = portfolios[0].id;

  const marker = `e2e-${Date.now()}-${Math.floor(Math.random() * 1e6)}`;
  seedFixtures(portfolioId, marker);
  try {
    await assertTheSweep(page);
  } finally {
    deleteFixtures(portfolioId, marker);
  }
});

async function assertTheSweep(page: Page): Promise<void> {
  await page.reload();

  // Established before the sweep runs, so what changes below is known to be
  // the sweep's doing and not something already true of a freshly seeded
  // row. The reservation is already off the cash figure -- `cash_ledger` is
  // the only source of cash, never a stored column, so a reserve row seeded
  // with no matching order would be invisible here and a reader could not
  // tell the two apart.
  await expect(cash(page)).toHaveText(CASH_BEFORE_SWEEP);

  await page.getByRole("link", { name: /^Portfolio$/ }).click();
  const relianceHolding = page.getByRole("row", { name: /RELIANCE/ });
  await expect(relianceHolding).toBeVisible();
  // Qty is the row's first <td> and avg cost its second -- the stock-name
  // cell is a <th scope="row">, not a <td> (same distinction trading.spec.ts
  // and HoldingsTable.tsx both document).
  await expect(relianceHolding.getByRole("cell").nth(0)).toHaveText(RELIANCE_QTY_BEFORE);
  await expect(relianceHolding.getByRole("cell").nth(1)).toHaveText(RELIANCE_AVG_COST_BEFORE);

  await page.getByRole("link", { name: /^Orders$/ }).click();
  const relianceOrder = page.getByRole("row", { name: /RELIANCE/ });
  await expect(relianceOrder).toContainText(/pending/i);

  // The real applier, not a hand-written row: this is the one line in the
  // whole spec that has to be the thing under test, because everything
  // asserted below is this function's output.
  const claimed = applyDueCorporateActions();
  // Two pairs this sweep should claim for the first time today: the RELIANCE
  // bonus against this portfolio, and the INFY dividend against it. `claimed`
  // counts `attempted and not already_applied` pairs system-wide, so it can
  // be larger than 2 if another spec's fixtures are also due in the same
  // run -- never smaller than the 2 this spec's own rows must contribute.
  expect(claimed).toBeGreaterThanOrEqual(2);

  // Still on the Orders page from the pending-order check above -- reloaded
  // here, on it, rather than after navigating away: a locator is a live
  // query against whatever page is currently rendered, not a handle bound to
  // the page it was first matched on, so re-asserting `relianceOrder` only
  // means what it looks like once the Orders page is actually the one on
  // screen again.
  await page.reload();
  await expect(relianceOrder).toContainText(/cancelled/i);
  // The engine's own reason, not merely a changed status -- a trader's own
  // cancel produces the identical status with no sentence under it.
  await expect(
    relianceOrder.getByText("This order was cancelled because of a corporate action."),
  ).toBeVisible();

  // Navigated to, not reloaded into: TanStack Query's `staleTime: 0` means a
  // fresh mount of this screen refetches immediately, and Playwright's own
  // auto-retrying `expect` is what waits out that refetch rather than
  // reading whatever painted first (trading.spec.ts documents the identical
  // mount-then-correct shape for this same Cash figure).
  await page.getByRole("link", { name: /^Portfolio$/ }).click();

  // The holding moved with no trade: nobody placed an order on RELIANCE
  // between the two reads above. 100 shares at ₹1,200.00 and 200 at ₹600.00
  // are the same ₹1,20,000.00 position, in twice the shares -- a split
  // changes the denomination, not the money.
  await expect(relianceHolding.getByRole("cell").nth(0)).toHaveText(RELIANCE_QTY_AFTER);
  await expect(relianceHolding.getByRole("cell").nth(1)).toHaveText(RELIANCE_AVG_COST_AFTER);

  // The reservation returned to cash, and the dividend credited besides --
  // both cash movements this spec's own order never caused.
  await expect(cash(page)).toHaveText(CASH_AFTER_SWEEP);
}
