# M1a review follow-ups

Everything from the original list was closed during M1b (2026-09-19) except the
two items below, which depend on work that has not started yet.

## Deferred to M2
- **Widen `instruments` further:** `sector` and `eligible_for_recs` (spec §5.2).
  M1b added `tick_size_paise`, `upstox_key`, `exchange_token`, `short_name`,
  `is_suspended` and the ASM/GSM surveillance flags; the remaining two only
  matter once recommendations exist.
- **True-concurrency test for `run_job`** — meaningful only when M2 runs jobs in
  parallel.

## Deferred to M3
- **Set-based adjusted-price loading.** `load_candles` is one query per
  instrument and `apply_price_factors` is an O(candles × factors) Python loop;
  the Strategy Arena needs ~2,500 instruments × 10 years. Plan a factor CTE or a
  materialised adjustment table before backtesting lands.
