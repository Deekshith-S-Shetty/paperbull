# ISIN successions — rulings

> Written incrementally as each task closes; the ledger is git-ignored. The
> plan's own rulings live in `docs/superpowers/plans/2026-12-05-isin-successions.md`.

## Why this milestone exists

A face-value split usually gives an NSE company a new ISIN, and `instruments`
is keyed by ISIN, so each split cuts a price series in two: 420 pairs, e.g.
HDFCBANK `INE040A01026` ending 2019-09-19 and `INE040A01034` starting the next
day. A held name then freezes at its pre-split close. In M3c's multi-year
backtests, frozen value was 59–75 % of final equity, and the live engine has
the same defect. The owner chose to ship the repair as its own milestone
before M3e (2026-12-05).

## Task 1 — successions, migration 0022, the reviewed file, the dry run

- **R1. Storing reconciles; it does not only insert.** When a corporate
  action is ingested later and covers a switch that a reviewed factor
  already priced, the stored factor is cleared. Otherwise the split would
  apply twice, a 100× error the review measured. Clearing was chosen over
  refusing, because the double scaling is live harm, while a refusal on the
  nightly path would only be logged.
- **R2. 20 more successions were accepted from the review list** with
  `factor: null`, each citing NSE's own `prev_close` continuity on the
  successor's first day. Five likely-false and six unclear pairs stay out
  (see the deferred note).
- **R3. A reviewed entry may span up to 5 no-trade sessions** (with a
  `gap_reason`), and **may carry a factor above 1 (a consolidation)** if it
  cites a record. This is never allowed for the automatic rule. CCAVENUE's
  10:1 consolidation (2026-10-19) is accepted this way.
- **R4. A reviewed factor must match the price jump at the switch** within
  [0.75, 4/3], and within 1 % of NSE's `prev_close` where it states an
  adjustment. That refuses any 2× or 10× typo; it does not catch 1:4 typed
  for 1:5.
- **R5. HDFCNEXT50 and HDFCMID150 use a factor of 0.1.** The record's
  two-decimal face values divide to 0.09998.
- **No factor is ever inferred from a price ratio.** Every reviewed factor
  cites an NSE record. JSLL and GICL have none, so they stay `needs_factor`
  and are not stitched.

**Migration 0022 was applied 2026-12-05** (owner approved): two new tables,
no existing table touched, in one transaction with `lock_timeout = 5s`.

**Incident, 2026-12-05 09:46 UTC:** a development dry run sent a 918-pair
`IN` list to `candles_daily`, and Postgres was OOM-killed (container cap
1.92 GiB). It restarted in 0.24 s with no data lost, since the query was
read-only. The committed code reads by primary key. Every later brief
forbids large literal lists against `candles_daily`.
