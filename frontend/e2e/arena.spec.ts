import { execFileSync } from "node:child_process";
import { expect, test } from "@playwright/test";
import { E2E_PSQL_URL } from "../playwright.config";
import { login } from "./helpers";

// M3e Task 9: the Track record page's Arena leaderboard tab. `strategies`,
// `strategy_backtests` and `strategy_champions` (migration `0023`) are
// written only by the backtest cycle and the champion evaluator (Task 5/7),
// both of which need years of real candle history this suite does not
// carry -- same reasoning `equity-curve.spec.ts` gives for seeding
// `portfolio_snapshots`/`market_series` directly rather than waiting for
// the nightly job that would otherwise write them. What is under test here
// is the browser round trip -- route to table -- not the backtest cycle or
// the champion rule, both of which the backend suite (`tests/
// recommendations/`, `tests/api/test_arena_api.py`) owns.
//
// Two entrants, one horizon slot ("positional") so the two compete for the
// same champion seat: the default-ranking champion is Alpha (no cash), the
// max-return-ranking champion is Beta (`holds_cash`) -- the plan's own
// "two `strategy_backtests` rows and two `strategy_champions` rows (one
// `holds_cash`)". `decided_at = now()` makes each the *latest* row for its
// (horizon, ranking) pair (`latest_champions`'s own `DISTINCT ON` ordering),
// so it is shown regardless of whatever this database already holds for
// "positional" -- and once this spec deletes its own two rows, that
// ordering falls back to whatever was there before, untouched.
const RANKING_WINDOW_START = "2022-01-03"; // `arena_ranking_window`'s default (`config.py`)
const OOS_END = "2026-12-01";

const ALPHA_CAGR = "0.1200000000";
const BETA_CAGR = "0.0500000000";
const CHAMPION_SINCE = "2026-01-01";
const MAX_RETURN_CHAMPION_SINCE = "2026-02-01";

function marker(): string {
  return `${Date.now().toString(36)}${Math.floor(Math.random() * 1e4).toString(36)}`;
}

function run(sql: string): void {
  // Same flags as every other seed in this directory: ON_ERROR_STOP so a
  // schema change fails the test loudly rather than silently asserting
  // against rows that were never written; --no-psqlrc so a local ~/.psqlrc
  // cannot change what this means.
  execFileSync("psql", [E2E_PSQL_URL, "--no-psqlrc", "-q", "-v", "ON_ERROR_STOP=1", "-c", sql], {
    encoding: "utf8",
    stdio: ["ignore", "pipe", "pipe"],
  });
}

function seed(codeA: string, codeB: string): void {
  const equityCurve = (start: string, end: string) =>
    `[["${RANKING_WINDOW_START}", "${start}"], ["${OOS_END}", "${end}"]]`;

  run(`
    BEGIN;
    INSERT INTO strategies (code, name, horizon, rebalance, description, is_ml, enabled, updated_at) VALUES
      ('${codeA}', 'E2E Arena Alpha', 'positional', 'weekly', 'e2e fixture', false, true, now()),
      ('${codeB}', 'E2E Arena Beta', 'positional', 'weekly', 'e2e fixture', false, true, now());

    INSERT INTO strategy_backtests
      (strategy_code, window_kind, run_at, data_snapshot_date, oos_start, oos_end,
       cagr, max_drawdown, recovery_days, recovered, volatility, sharpe, hit_rate,
       avg_win, avg_loss, turnover, cost_drag, trades, final_selection_empty,
       calendar_returns, declines, equity_curve)
    VALUES
      ('${codeA}', 'oos', now(), DATE '${OOS_END}', DATE '${RANKING_WINDOW_START}', DATE '${OOS_END}',
       ${ALPHA_CAGR}, 0.1000000000, 42, true, 0.1800000000, 0.9000000000, 0.6000000000,
       0.0500000000, 0.0300000000, 2.0000000000, 0.0040000000, 18, false,
       '[]'::jsonb, '[]'::jsonb, '${equityCurve("1000000.00", "1200000.00")}'::jsonb),
      ('${codeB}', 'oos', now(), DATE '${OOS_END}', DATE '${RANKING_WINDOW_START}', DATE '${OOS_END}',
       ${BETA_CAGR}, 0.0800000000, 15, true, 0.1200000000, 0.4000000000, 0.5000000000,
       0.0300000000, 0.0300000000, 1.5000000000, 0.0030000000, 10, true,
       '[]'::jsonb, '[]'::jsonb, '${equityCurve("1000000.00", "1050000.00")}'::jsonb);

    INSERT INTO strategy_champions
      (horizon, ranking, strategy_code, since, decided_at, basis, backtest_id, rationale)
    VALUES
      ('positional', 'default', '${codeA}', DATE '${CHAMPION_SINCE}', now(), 'walk_forward', NULL,
       '{"holds_cash": "false", "traded": "true"}'::jsonb),
      ('positional', 'max_return', '${codeB}', DATE '${MAX_RETURN_CHAMPION_SINCE}', now(), 'walk_forward', NULL,
       '{"holds_cash": "true", "traded": "false"}'::jsonb);
    COMMIT;
  `);
}

// Deletes exactly the rows `seed` created, found by this run's own unique
// codes -- so a run leaves `paperbull_e2e` as it found it. `constraints.md`'s
// own warning (an earlier spec's leftovers once overflowed a column there)
// is why this exists rather than being left for "the next run will not
// mind": `strategy_champions` has no unique key at all, so a run that never
// cleaned up would leave one more row behind forever, each one a candidate
// to be read back as "the latest" by a later run's own query.
function cleanup(codeA: string, codeB: string): void {
  run(`
    BEGIN;
    DELETE FROM strategy_champions WHERE strategy_code IN ('${codeA}', '${codeB}');
    DELETE FROM strategy_backtests WHERE strategy_code IN ('${codeA}', '${codeB}');
    DELETE FROM strategies WHERE code IN ('${codeA}', '${codeB}');
    COMMIT;
  `);
}

test("the Arena leaderboard shows the stored champion and its holding-cash marker, per ranking toggle", async ({
  page,
}) => {
  const id = marker();
  const codeA = `e2e_a_${id}`;
  const codeB = `e2e_b_${id}`;
  seed(codeA, codeB);

  try {
    await login(page);
    await page.getByRole("link", { name: "Track record" }).click();
    await expect(page.getByRole("tab", { name: "Arena leaderboard" })).toBeVisible();

    // Default ranking: Alpha is the stored champion, and does not hold cash.
    // Scoped to the table rows throughout -- the same strategy name is also
    // a legend button label on `ArenaCurves`' overlay chart below the table,
    // so a bare `page.getByText(...)` matches both and is ambiguous.
    const alphaRow = page.getByTestId(`arena-row-${codeA}`);
    const betaRowDefault = page.getByTestId(`arena-row-${codeB}`);
    await expect(alphaRow).toContainText("E2E Arena Alpha");
    await expect(betaRowDefault).toContainText("E2E Arena Beta");
    await expect(alphaRow.getByTestId(`arena-champion-${codeA}`)).toHaveText(`Champion — since ${CHAMPION_SINCE}`);
    await expect(betaRowDefault.getByTestId(`arena-champion-${codeB}`)).toHaveText("");

    // CAGR renders as a percentage against the real server round trip, not
    // the raw fraction `ALPHA_CAGR`/`BETA_CAGR` seed above ("0.1200000000"
    // read as "12.00%") -- the review's Finding 1 fix, witnessed here
    // against the real backend path, not a mocked one.
    await expect(alphaRow.getByTestId(`arena-cagr-${codeA}`)).toContainText("12.00%");
    await expect(betaRowDefault.getByTestId(`arena-cagr-${codeB}`)).toContainText("5.00%");

    // Toggling Max-return swaps which row is the champion, and Beta's own
    // `holds_cash` on that row renders the holding-cash wording -- never
    // Alpha's, which never carries `holds_cash` in this fixture.
    await page.getByRole("button", { name: "Max-return" }).click();
    const alphaRowMaxReturn = page.getByTestId(`arena-row-${codeA}`);
    await expect(alphaRowMaxReturn.getByTestId(`arena-champion-${codeA}`)).toHaveText("");
    const betaRowMaxReturn = page.getByTestId(`arena-row-${codeB}`);
    await expect(betaRowMaxReturn.getByTestId(`arena-champion-${codeB}`)).toHaveText("Champion — holds cash");
  } finally {
    cleanup(codeA, codeB);
  }
});
