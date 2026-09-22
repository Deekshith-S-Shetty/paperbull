# M1a review follow-ups

Everything from the original list was closed during M1b (2026-09-19) except the
two items below, which depend on work that has not started yet.

## Deferred to M2
- **Cross-process source health on the status page.** `/system/status.sources`
  was removed in the M1b final review: no `SourceRouter` is ever constructed in
  the API process (the EOD one lives in the Celery worker, the streamer's in the
  streamer), so the per-process `WeakSet` registry that fed it could only ever
  render `[]` in every deployment — and its test asserted only
  `isinstance(..., list)`, so it passed vacuously. Serving it honestly means
  each process publishing its breaker state to shared storage; the `pb:feed`
  hash the streamer already writes and the API reads is the pattern to follow.
  `SourceRouter.statuses()` is still there and still tested — it just has no
  registry behind it any more.
- **A mixed-producer minute bucket carries only one `source` label.** M1b's
  final review made `flush_once` record the real producer of each 1-minute
  candle instead of a hardcoded `"live"`, but `_Bucket.source` tracks whichever
  tick set the bar's *close*. If a minute straddles a degrade — say the Upstox
  stream drops at 10:15:40 and yfinance covers the rest of the minute — the bar
  is built from both and labelled `yfinance` alone (or `upstox_ws` alone, if the
  order reverses). The label is therefore accurate for the close but not
  necessarily for the whole bar. This matters for how a later milestone filters
  training data: a bar labelled `upstox_ws` is not a guarantee that every print
  in it was a real market print. Options for M2: record the set of contributing
  sources, keep the *least* trustworthy one rather than the last, or split the
  bucket on a source change. Straddling minutes are rare (one per degrade), so
  this was left rather than widened during a review fix.
- **Validate WebSocket subscribe ids against `instruments`.** M1b's final review
  fixed this on `GET /quotes` (ids are now filtered against `instruments` before
  anything reaches the shared `pb:interest` set), but `TickRelay.apply` in
  `market_data/ws.py` still coerces subscribe ids for *shape* only — positive
  whole numbers, at most `MAX_QUOTE_IDS` per socket — and registers interest in
  whatever survives. An authenticated client can therefore still grow
  `pb:interest` with ids that name no instrument by re-subscribing with fresh
  ones, and the streamer key-maps every member on every poll. Carried rather
  than fixed because the exposure is bounded per socket and to an authenticated
  user, and `TickRelay` has no DB session today — giving it one (or moving the
  check into the endpoint before the relay is constructed) is the M2 fix.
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
