import { defineConfig, devices } from "@playwright/test";

export default defineConfig({
  testDir: "e2e",
  timeout: 30_000,
  use: { baseURL: "http://localhost:5173", trace: "retain-on-failure" },
  projects: [{ name: "chromium", use: { ...devices["Desktop Chrome"] } }],
  webServer: [
    {
      command:
        "cd ../backend && uv run alembic upgrade head && uv run python -m paperbull.market_data.demo_seed && uv run uvicorn --factory paperbull.api.app:create_app --port 8000",
      url: "http://localhost:8000/api/v1/health",
      reuseExistingServer: !process.env.CI,
      timeout: 60_000,
      // seed_live_demo timestamps the replay feed status once, at server
      // startup, and never refreshes it (there is no streamer running in
      // e2e). A slow suite run could otherwise cross the default
      // stream_stale_after_seconds (90s) and flip the badge from
      // "Delayed · replay" to "Stale -- reconnecting", which live-prices.spec.ts
      // correctly does not accept. The seeded status is a deliberate static
      // snapshot, not a live feed, so give it a generous threshold here
      // rather than widen the spec's assertion to tolerate staleness.
      env: { PAPERBULL_STREAM_STALE_AFTER_SECONDS: "3600" },
    },
    { command: "npm run dev", url: "http://localhost:5173", reuseExistingServer: !process.env.CI, timeout: 60_000 },
  ],
});
