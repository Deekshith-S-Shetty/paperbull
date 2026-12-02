import { execFileSync } from "node:child_process";
import { expect, test } from "@playwright/test";
import { E2E_PSQL_URL } from "../playwright.config";
import { login } from "./helpers";

// Task 9: the Dashboard's Market Mood card gains a score block above the
// existing tiles. `market_mood_daily` and `mood_weights` are written only by
// the nightly `market_mood_sync` job (23:15 IST) and `make mood-history`
// (Task 7) -- neither of which this suite runs, same reasoning
// `equity-curve.spec.ts` gives for seeding `portfolio_snapshots` and
// `market_series` directly. What is under test here is the browser round
// trip -- route to score block -- not the walk-forward fit or the
// composition, both of which the backend suite (`tests/sentiment/`,
// `tests/api/test_mood_api.py`) owns. Fixed literals throughout, and
// nothing here does arithmetic: the server sends every figure already
// `Decimal`-quantized, because money/score arithmetic must not happen on
// this side of the wire.

const TRADE_DATE = "2024-01-02";
const EFFECTIVE_FROM = "2022-01-03";

const EXPECTED_SCORE = "19.38";
const EXPECTED_REGIME = "risk_off";
const EXPECTED_BADGE = "Risk-off";

// The three components that carry `top`'s three slots, plus the registry's
// other 14 left `unweighted` -- the same shape `repository._score_json`
// writes (`key, value, percentile, adjusted, weight, contribution, status`).
// Ordered here exactly as `top` must render: largest |contribution| first.
const TOP = [
  { key: "vix_level", value: "32.5000", percentile: "0.980000", adjusted: "0.980000", weight: "0.600000", contribution: "-28.80" },
  { key: "fii_5d", value: "-1800.0000", percentile: "0.050000", adjusted: "0.050000", weight: "0.250000", contribution: "-5.00" },
  { key: "ad_fraction", value: "0.280000", percentile: "0.080000", adjusted: "0.080000", weight: "0.150000", contribution: "-4.58" },
];
const TOP_KEYS = new Set(TOP.map((c) => c.key));

// §6.2's 17-component registry (`sentiment/mood/components.py`); only the
// keys matter here, not the labels -- the route resolves labels from its own
// copy of the registry, not from anything this seed sends.
const REGISTRY_KEYS = [
  "vix_level", "vix_5d", "fii_1d", "dii_1d", "fii_5d", "dii_5d", "ad_fraction",
  "above_50dma", "above_200dma", "nh_nl", "pcr", "nifty_vs_200dma", "sp500_1d",
  "nasdaq_1d", "usdinr_5d", "brent_5d", "ust10y_5d",
];

function componentsJson(): string {
  const components = REGISTRY_KEYS.map((key) => {
    const top = TOP.find((c) => c.key === key);
    if (top) {
      return { key, value: top.value, percentile: top.percentile, adjusted: top.adjusted, weight: top.weight, contribution: top.contribution, status: "scored" };
    }
    return { key, value: null, percentile: null, adjusted: null, weight: "0.000000", contribution: null, status: "unweighted" };
  });
  return JSON.stringify(components);
}

// `regimeLiteral` is a parameter, not hard-coded "risk_off", precisely so the
// sabotage round can pass a mismatched key (e.g. "riskoff") through the same
// seed path and watch the badge assertion fail, rather than editing this
// function's body.
function seed(regimeLiteral: string): void {
  const sql = `
    INSERT INTO mood_weights (effective_from, method, horizon, trained_through, components, metrics, fitted_at)
    VALUES (DATE '${EFFECTIVE_FROM}', 'ic_negvol21_v1', 21, DATE '2021-06-01', '[]'::jsonb, '{"prior_oos_ic": null}'::jsonb, now())
    ON CONFLICT (effective_from) DO UPDATE SET method = EXCLUDED.method, fitted_at = EXCLUDED.fitted_at;

    INSERT INTO market_mood_daily (trade_date, score, regime, components, weights_version, null_reason, computed_at)
    VALUES (
      DATE '${TRADE_DATE}',
      ${EXPECTED_SCORE},
      '${regimeLiteral}',
      '${componentsJson()}'::jsonb,
      DATE '${EFFECTIVE_FROM}',
      NULL,
      now()
    )
    ON CONFLICT (trade_date) DO UPDATE SET
      score = EXCLUDED.score, regime = EXCLUDED.regime, components = EXCLUDED.components,
      weights_version = EXCLUDED.weights_version, null_reason = EXCLUDED.null_reason;
  `;
  // ON_ERROR_STOP so a schema change that invalidates this seed fails the
  // test instead of asserting against rows that were never written;
  // --no-psqlrc so whoever runs the suite cannot change its meaning from
  // their own ~/.psqlrc.
  execFileSync("psql", [E2E_PSQL_URL, "--no-psqlrc", "-q", "-v", "ON_ERROR_STOP=1", "-c", sql], {
    encoding: "utf8",
    stdio: ["ignore", "pipe", "pipe"],
  });
}

test("the Dashboard's mood card shows the score, regime and top contributors", async ({ page }) => {
  seed(EXPECTED_REGIME);
  await login(page);

  const scoreValue = page.getByTestId("mood-score-value");
  const badge = page.getByTestId("mood-score-badge");
  await expect(scoreValue).toHaveText(EXPECTED_SCORE);
  await expect(badge).toHaveText(EXPECTED_BADGE);

  // Rendered in the server's own order (largest |contribution| first,
  // exactly as `TOP` is written above) -- never re-sorted on the client.
  const rows = page.getByTestId(/^mood-top-/);
  await expect(rows).toHaveCount(TOP.length);
  for (let i = 0; i < TOP.length; i++) {
    await expect(rows.nth(i)).toHaveAttribute("data-testid", `mood-top-${TOP[i].key}`);
  }
  // U+2212, not a hyphen -- the same minus every other fall in the app uses.
  await expect(page.getByTestId(`mood-top-${TOP[0].key}`)).toContainText("−28.80");

  // A component the seed left `unweighted` never makes the top three.
  for (const key of REGISTRY_KEYS) {
    if (!TOP_KEYS.has(key)) {
      await expect(page.getByTestId(`mood-top-${key}`)).toHaveCount(0);
    }
  }
});
