import { execFileSync } from "node:child_process";
import { expect, test } from "@playwright/test";
import { E2E_PSQL_URL } from "../playwright.config";
import { login } from "./helpers";

// The two rows this spec needs cannot be created through the app, so they are
// seeded straight into the suite's own database:
//
//  - `portfolio_snapshots` is written only by the nightly `snapshot_portfolios`
//    job (18:45 IST), which no e2e run can wait for, and `write_snapshot`
//    deliberately refuses to write a row before the session it is valuing has
//    closed (`trading/snapshots.py`).
//  - the Nifty 50's levels are the official NSE index close file, ingested by
//    the `market_series_sync` job at 19:00 IST, and this suite makes no
//    network calls.
//
// What is under test here is therefore the *browser round trip* -- route to
// query to chart -- not the snapshot arithmetic or the ingest, both of which
// the backend suite owns. The figures below are fixed literals for that
// reason, and nothing in this file does arithmetic on them: the server sends
// `indexed` already computed in `Decimal` (`trading/benchmark.py`), because
// money arithmetic must not happen on this side of the wire.
const FIRST_DAY = "2026-09-10";
const LAST_DAY = "2026-09-11";

// Both series are seeded on the same two days, so the shared base date the
// server picks is FIRST_DAY for both (`index_on_shared_base`,
// `trading/benchmark.py`). Chosen so the two lines cannot be confused for
// each other: the portfolio ends at 102.0000 of that base and the benchmark
// at 101.0000, so an assertion on one figure can never be satisfied by the
// other series having been drawn twice.
const FIRST_VALUE = "1000000.0000";
const LAST_VALUE = "1020000.0000"; // 102.0000 indexed
const FIRST_LEVEL = "25000.0000";
const LAST_LEVEL = "25250.0000"; // 101.0000 indexed

const EXPECTED_PORTFOLIO = "₹10,20,000.00";
const EXPECTED_BENCHMARK = "101.0000";

// `market_series` is keyed on (series_key, trade_date) and carries no
// instrument_id, so the only literal this seed has to restate is the series
// key -- `index:nifty_50`, which `keys.index_key("Nifty 50")` derives
// (`market_data/series/keys.py`). The index instrument row, its placeholder
// ISIN and series, and the `candles_daily` levels this seed used to write all
// went with M2d deferred item 28: the benchmark reads the official NSE series
// now, which is the same series the Market Mood tile above the chart reads.
//
// Note how the remaining literal fails: `benchmark_series` reads this one key
// alone, so a changed key leaves the benchmark series empty and this spec red
// at the legend assertion below. It cannot go quietly green against the wrong
// series.
function seed(portfolioId: number): void {
  const sql = `
    INSERT INTO market_series
      (series_key, trade_date, value, open, high, low, source, updated_at)
    SELECT 'index:nifty_50', level.day, level.close, level.close, level.close,
           level.close, 'e2e', now()
      FROM (VALUES (DATE '${FIRST_DAY}', ${FIRST_LEVEL}),
                   (DATE '${LAST_DAY}', ${LAST_LEVEL})) AS level(day, close)
    ON CONFLICT (series_key, trade_date)
      DO UPDATE SET value = EXCLUDED.value, source = EXCLUDED.source;

    INSERT INTO portfolio_snapshots
      (portfolio_id, snapshot_date, total_value, cash, invested,
       realised_pnl, unrealised_pnl)
    VALUES
      (${portfolioId}, DATE '${FIRST_DAY}', ${FIRST_VALUE}, ${FIRST_VALUE}, 0, 0, 0),
      (${portfolioId}, DATE '${LAST_DAY}', ${LAST_VALUE}, ${LAST_VALUE}, 0, 0, 0)
    ON CONFLICT ON CONSTRAINT uq_portfolio_snapshots_portfolio_date
      DO UPDATE SET total_value = EXCLUDED.total_value, cash = EXCLUDED.cash;
  `;
  // ON_ERROR_STOP so a schema change that invalidates this seed fails the
  // test instead of leaving it to assert against rows that were never
  // written; --no-psqlrc so whoever runs the suite cannot change its meaning
  // from their own ~/.psqlrc.
  execFileSync("psql", [E2E_PSQL_URL, "--no-psqlrc", "-q", "-v", "ON_ERROR_STOP=1", "-c", sql], {
    encoding: "utf8",
    stdio: ["ignore", "pipe", "pipe"],
  });
}

test("the Dashboard draws the portfolio's equity curve against the Nifty 50", async ({ page }) => {
  await login(page);
  await page.getByRole("button", { name: "Create a portfolio" }).click();
  await expect(page.locator('dt:text-is("Cash") + dd')).toHaveText("₹10,00,000.00");

  // Before anything is seeded the curve says so in words rather than drawing
  // an empty chart -- asserted first, so the seeded state below is known to
  // be this spec's doing and not something another run left behind in the
  // shared e2e database.
  await expect(page.getByText(/The equity curve begins once the first snapshot is recorded/)).toBeVisible();
  await expect(page.getByTestId("equity-curve")).toBeHidden();

  // `page.request` carries the browser context's session cookie, so this is
  // the signed-in user's own portfolio list -- the id is read rather than
  // guessed, because the suite runs specs in parallel against one database
  // and "the most recently created portfolio" would be another worker's.
  const listed = await page.request.get("/api/v1/portfolios");
  expect(listed.ok()).toBe(true);
  const portfolios = (await listed.json()) as { id: number }[];
  expect(portfolios).toHaveLength(1);
  seed(portfolios[0].id);

  await page.reload();

  // Both legend entries, and the chart container no longer hidden. The lines
  // themselves are canvas pixels with no accessible content, so the legend is
  // what proves each series arrived with data: the portfolio figure renders
  // only once `points` is non-empty, and the "Nifty 50 (indexed)" entry only
  // once `benchmark` is (`components/EquityCurve.tsx`). Exact figures, not
  // merely non-empty text -- a chart drawing one series twice would still
  // render two legend entries.
  await expect(page.getByText(`Portfolio ${EXPECTED_PORTFOLIO}`)).toBeVisible();
  await expect(page.getByText(`Nifty 50 (indexed) ${EXPECTED_BENCHMARK}`)).toBeVisible();
  await expect(page.getByTestId("equity-curve")).toBeVisible();
  // And the base both of those figures are relative to, over the wire and
  // into the DOM: without it a reader has no way to know that 100 means
  // FIRST_DAY on both lines rather than "wherever each line begins".
  await expect(page.getByTestId("equity-curve-base")).toHaveText(`Indexed to ${FIRST_DAY} = 100`);

  // The same curve is on the Portfolio screen, reading the same route.
  await page.getByRole("link", { name: /^Portfolio$/ }).click();
  await expect(page.getByText(`Portfolio ${EXPECTED_PORTFOLIO}`)).toBeVisible();
  await expect(page.getByText(`Nifty 50 (indexed) ${EXPECTED_BENCHMARK}`)).toBeVisible();
});
