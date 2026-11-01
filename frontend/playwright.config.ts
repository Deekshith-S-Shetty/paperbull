import { defineConfig, devices } from "@playwright/test";

// The suite gets its own Postgres database, its own Redis logical database
// and its own ports (8001/5174), entirely separate from the dev stack
// (8000/5173, paperbull, redis db 0) that normally runs on this machine. Two
// things make sharing unsafe, not just untidy:
//  - This suite signs up real users and places real orders. Binding to the
//    dev API would write that into the database the project owner is
//    browsing.
//  - The live-price keys in Redis (`pb:ltp:<instrument_id>`, `pb:feed`,
//    `pb:interest` -- see market_data/live/store.py) are keyed only by
//    instrument id, with no environment in the key at all, and the two
//    databases seed the same demo instruments in the same order. A dev
//    streamer and an e2e run sharing db 0 would stomp on each other's feed
//    status and prices on every poll cycle.
// Exported because `equity-curve.spec.ts` seeds rows this project has no API
// to create (portfolio snapshots are written by a nightly job, and the Nifty
// 50 series by a nightly ingest of NSE's own index close file), and it must
// reach the same database the API below is pointed at. One spelling of the
// name, so a spec can never seed one database while the server reads
// another -- and in particular can never reach the `paperbull` database the
// dev stack uses.
export const E2E_PSQL_URL = "postgresql://paperbull:paperbull@localhost:5432/paperbull_e2e";
const E2E_PG_ADMIN_URL = "postgresql://paperbull:paperbull@localhost:5432/postgres";
// Also exported, for the identical reason as `E2E_PSQL_URL` above:
// `corporate-actions.spec.ts` calls `apply_due_corporate_actions` directly
// (Task 6's sweep -- the beat schedule is Task 7's wiring around it, not
// this suite's job to run) against this same database and this same Redis,
// since Celery is not running in this suite either. One spelling of each
// name, so that script can never point at a different pair than the API
// below is.
export const E2E_DATABASE_URL = E2E_PSQL_URL.replace("postgresql://", "postgresql+asyncpg://");
export const E2E_REDIS_URL = "redis://localhost:6379/2";
// Redirected for the same reason as the cache above, even though nothing in
// `backend/src` enqueues a task today (no `.delay()`, `apply_async` or
// `send_task` anywhere, and no result backend). Left on the dev stack's db 1,
// the first task this app ever enqueues from an e2e run would land in the
// broker the owner's worker is draining, and be executed against the dev
// database by a process the suite does not control.
const E2E_CELERY_BROKER_URL = "redis://localhost:6379/3";
const E2E_API_ORIGIN = "http://localhost:8001";

// Run this suite through `make e2e` or `make check`, not a bare
// `npx playwright test`: the webServer commands below assume Postgres and
// Redis are already listening, which the Makefile's `e2e: up` dependency
// guarantees. Invoked directly with those containers down, the run fails at
// the first `psql` with a connection error rather than anything that explains
// itself. (`make up` only starts postgres and redis; it will not recreate or
// reconfigure a dev stack that is already running.)
export default defineConfig({
  testDir: "e2e",
  timeout: 30_000,
  use: { baseURL: "http://localhost:5174", trace: "retain-on-failure" },
  projects: [{ name: "chromium", use: { ...devices["Desktop Chrome"] } }],
  webServer: [
    {
      // `paperbull_e2e` is a new-database operation guarded against
      // "already exists" so a re-run is idempotent -- it never touches,
      // drops or migrates the `paperbull` database the dev stack uses.
      command:
        "cd ../backend && " +
        `(psql "${E2E_PG_ADMIN_URL}" -tc "SELECT 1 FROM pg_database WHERE datname = 'paperbull_e2e'" | grep -q 1 || psql "${E2E_PG_ADMIN_URL}" -c "CREATE DATABASE paperbull_e2e") && ` +
        "uv run alembic upgrade head && uv run python -m paperbull.market_data.demo_seed && " +
        "uv run uvicorn --factory paperbull.api.app:create_app --port 8001",
      url: `${E2E_API_ORIGIN}/api/v1/health`,
      // Never piggyback on a stack this suite did not configure -- that is
      // the whole point of the isolation above. It costs a server start per
      // run and buys a `make check` that behaves the same whether or not the
      // dev stack happens to be up.
      reuseExistingServer: false,
      timeout: 60_000,
      // seed_live_demo timestamps the replay feed status once, at server
      // startup, and never refreshes it (there is no streamer running in
      // e2e). A slow suite run could otherwise cross the default
      // stream_stale_after_seconds (90s) and flip the badge from
      // "Replay" to "Stale -- reconnecting", which live-prices.spec.ts
      // correctly does not accept. The seeded status is a deliberate static
      // snapshot, not a live feed, so give it a generous threshold here
      // rather than widen the spec's assertion to tolerate staleness.
      env: {
        PAPERBULL_DATABASE_URL: E2E_DATABASE_URL,
        PAPERBULL_REDIS_URL: E2E_REDIS_URL,
        PAPERBULL_CELERY_BROKER_URL: E2E_CELERY_BROKER_URL,
        PAPERBULL_STREAM_STALE_AFTER_SECONDS: "3600",
      },
    },
    {
      command: "npm run dev -- --port 5174 --strictPort",
      url: "http://localhost:5174",
      reuseExistingServer: false,
      timeout: 60_000,
      env: { PAPERBULL_API_ORIGIN: E2E_API_ORIGIN },
    },
  ],
});
