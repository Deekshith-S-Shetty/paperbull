# M1a review follow-ups (carry into M1b/M2 plans)

Deferred from the M1a task reviews and the final whole-branch review. None block M1a; the first two are the ones with real data consequences.

## Fix early in M1b (data correctness)
- **Corporate-actions backfill job key encodes only the window start.** `market_data/backfill.py` records `("corporate_actions_backfill", window_start)`, so a re-run with the same start but a later end reports `already_done` and silently skips the added months — adjusted prices for affected stocks stay wrong with nothing on System status. Key on the full `(start, end)` window.
- **Split subjects are now matched on shape alone** (the literal "split" gate was removed so "Sub-Division …" is caught). Check real NSE subject text for non-split actions using "From Rs X Per Share To Rs Y Per Share" (e.g. capital reduction) and add an exclusion if any exist.
- **Make format drift loud.** A renamed NSE column currently shows up only as `written=0 rejected=2100` in a job detail. Fail the ingest job when malformed rows exceed a threshold (~20%) so a silent gap becomes a red row on System status.
- **Delivery data can arrive late.** The 18:30 EOD run can succeed before NSE publishes the delivery file, and that day is then terminally successful with no delivery. Consider a separate per-day `delivery_backfill` job.
- **Holiday sync can never un-mark a cancelled holiday** (`calendar/sync.py` only updates the note), so a reinstated trading day stays skipped.

## Architecture for M1b/M2
- **Extract a `BhavcopySource` protocol** (`fetch_day(day) -> ParsedBhavcopy`) from `market_data/jobs.py::_ingest` before adding Upstox/yfinance, so `SourceRouter` + circuit breakers (spec §3.1) plug in rather than requiring a rewrite of the EOD job.
- **Bulk/adjusted price loading will be the M3 bottleneck:** `load_candles` is one query per instrument and `apply_price_factors` is an O(candles × factors) Python loop; the Strategy Arena needs ~2,500 instruments × 10 years. Plan a set-based adjusted-price path (factor CTE or a materialised adjustment table).
- **Widen `instruments` for M2:** `tick_size` (hard dependency of order validation, spec §4.1), `is_suspended`, surveillance flags, sector, `eligible_for_recs`, `upstox_key`.
- **`/candles` has no `interval` parameter** (spec §8.2). Add it defaulting to `1d` before `candles_1m` lands, to avoid a breaking URL change.

## Operational
- **Disk cache is unbounded** (~2–3 GB after a 10-year backfill) and `cache_dir` is derived from `__file__`, which only lands on `/app/var/cache` because the project is installed editable. Set `PAPERBULL_CACHE_DIR` explicitly in `docker-compose.yml`, document it in `.env.example`, and add pruning.
- **`make check` regenerates tracked files and needs npx network** (`api-types` → `api-types-check`). CI will want a warm cache or a vendored generator.
- **Playwright reuses a running dev API unconditionally** (`reuseExistingServer: true`), skipping the demo seed; gate on `!process.env.CI` or fold the `pkill` into the `e2e` target.
- **`/system/status` returns raw exception text** to any signed-in user; redact before public mode.
- **`get_bytes` cache key ignores the query string** and is empty for URLs ending in `/` — fine today (only dated archives are cached), a trap for the next caller.

## Test gaps worth closing
- Multi-chunk candle batching (>1,000 rows) — the path every real bhavcopy takes.
- True-concurrency test for `run_job` once M2 introduces parallel jobs.
- Non-zero quarantine counts in `data_freshness`.
- `candles.isError` on the stock page currently renders "No price history for this range yet." instead of an error.

## Polish
- Price quantization uses `ROUND_HALF_EVEN` while volume uses `ROUND_HALF_UP`.
- `auth.ts` still hand-rolls `User`/`AuthResponse` instead of aliasing the generated types.
- No `h1` during the initial load of System status; combobox lacks `aria-autocomplete`; "No matches" list item has no role.
- `search` uses `ILIKE` without a trigram index (fine at ~2,500 instruments).
