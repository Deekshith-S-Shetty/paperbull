# M3b pre-flight: the owner's three decisions, and a historical FII/DII source

Written 2026-11-25. It follows on from
`docs/superpowers/notes/2026-11-17-market-series-depth-and-pcr.md`, which
found that §6.2's flow component had no backfillable history. M3b's plan
argues from this note.

## The owner's decisions (2026-11-25)

| question | decision |
|---|---|
| FII/DII flows, which have no known backfillable DII history | **Keep storing daily from now on**, and **backfill history** from an open source. Failing that, use a reliable site that shows the data and can be scraped. |
| PCR before the Jan 2024 UDiFF format seam | **Add a legacy-format parser**, so PCR gets the same ~10 years as the other components. |
| The 10-year `make backfill` | **The owner runs it before M3b starts.** M3b's pre-flight measures real depth, and its weight fit runs on real data within the milestone. (The run was observed in progress on 2026-11-25. `job_runs` showed `market_series_backfill` working through Nov 2016.) |

**Daily storage already works:** `market_series` held 32 rows each of
`flow:fii_net` and `flow:dii_net`, from 2026-10-01 to 2026-11-25 (a
read-only query on 2026-11-25). Nothing new is needed for "from now on". What
M3b adds is the history before 2026-10-01.

## Sources probed for FII/DII history

| source | what it holds | verdict |
|---|---|---|
| NSE `api/fiidiiTradeReact` | today only, no date parameter | already ingested daily; no history |
| NSE `fii_stats_<date>.xls` | FII **derivatives** statistics, no DII | wrong measurement (2026-11-17 note) |
| NSDL `fpi.nsdl.co.in` | FPI only, behind a WebForms viewstate | half the component; fragile |
| MSEI `downloads/equity-reports/fii-dii-activities` | FII and DII for NSE+BSE+MSE, **today only** (single date on the page) | no history |
| BSE `categorywise_turnover.aspx` | an Angular shell over `api.bseindia.com`, today's figure | no dated archive found |
| SEBI / NSDL / CDSL statistics | official FPI daily trends and SEBI **mutual-fund** daily trends since 2000 | official, but FPI and MF are not FII/DII as NSE defines them (DII also covers insurers, banks and pension funds) |
| Kaggle `manish4348/fii-dii-cash-trading-activity-nse` | `Date,Dii,Fii` net only, 2014-07-09 to 2023-04-27, ODbL | **no stated provenance**, one apparently duplicated row (19/20 Mar 2020), frozen since 2023-04-28 |
| Moneycontrol `fii_dii_activity` | not readable through the fetch tool | not evaluated |
| **Trendlyne `macro-data/fii-dii/latest/cash-pastmonth/<DD-Mon-YYYY>/`** | **daily FII and DII gross purchase, gross sales and net, labelled "Cash Provisional", NSE + BSE** | **recommended, see below** |

## Trendlyne: the recommended backfill source

**The shape.** Each page covers the 30 days ending on the date in its URL,
and embeds that table as JSON in the `data-jsondata` attribute of
`<table id="cash-table-main-pastmonth">`. The headers are:
`date, FII Gross Purchase, FII Gross Sales, FII Net Purchase / Sales, DII Net Purchase / Sales, DII Gross Sales, DII Gross Purchase`.
The values are in ₹ crore, to one decimal. The first three rows are
aggregates ("Last 30 Days", "Last 2 Weeks", "Last 1 Week") and must be
skipped. Day rows have ISO dates.

**Depth, measured.** The page for `15-Jan-2016` returns 200 and the window
"16 Dec 2015 to 15 Jan 2016", with daily rows such as
`2016-01-15: FII net -1123.8, DII net 688.8`. Ten years is therefore
reachable. How far before 2016 it goes was not probed.

**Accuracy, measured against our own NSE ingest.** The `14-Nov-2026` page was
compared with `market_series` on the 17 days both hold (2026-10-15 to
2026-11-13). **FII and DII net agreed on every day to within ₹0.05 crore**,
which is Trendlyne's one-decimal rounding of NSE's two-decimal figure. So it
republishes the same provisional series we ingest, not FPI/NSDL or MF/SEBI
data under an FII/DII label. 2026-11-08 (a Sunday, the Diwali muhurat
session) appears in both.

**Crawling.** `robots.txt` does not disallow `macro-data` for generic agents
and sets `Crawl-delay: 10`. Ten years at 30 days a page is about 125 pages,
about 21 minutes at that delay. That is proportionate, and in line with this
project's rule against concurrency on ingest paths.

**Risks the plan must carry:**

- **Terms of use were not read.** A robots.txt allowance is not a licence.
  The owner should confirm that a one-off historical backfill for a personal
  paper-trading tool is acceptable under Trendlyne's terms before the scraper
  runs.
- **It is a third-party republication**, and the page layout can change. Build
  it as a one-off importer, not a nightly dependency: NSE stays the daily
  source.
- **Precision is one decimal.** Historical rows would carry 0.1 Cr precision
  where the daily ingest carries 0.01. That is immaterial for a percentile
  rank, but the ingest should store the value as published and not pad it.
- **Overlap policy.** Where both exist (from 2026-10-01), NSE's own row wins,
  and the importer must not overwrite it.
- **Provenance.** Rows should be distinguishable by source, so a later
  reconciliation or replacement is possible.

**Fallback, if the owner rules Trendlyne out.** Use SEBI's official daily
mutual-fund trends (since 2000) as a DII *proxy*, and NSDL/CDSL FPI daily
trends for FII. Both are official, but neither is the NSE FII/DII series. The
score would then mix the two definitions, before and after the backfill seam,
and that has to be a recorded ruling.

## Built 2026-11-28: the importer, and how present and future data are kept

`backend/src/paperbull/market_data/flow_history.py`, run with
`make flow-history [START=YYYY-MM-DD END=YYYY-MM-DD] [WRITE=1]`. It fetches
only, unless `WRITE=1` is given.

| period | source | how |
|---|---|---|
| **history** (before the nightly job began, 2026-10-01) | Trendlyne | one run of `make flow-history WRITE=1` over ten years |
| **present and future** | **NSE**, unchanged | the existing nightly `sync_market_flows` job, which stays the authority |
| **a night the NSE job missed** | Trendlyne | automatically, every Saturday (`flow-gap-fill-weekly`, last 30 days); or by hand with `make flow-history WRITE=1 START=… END=…` |

**Why the third row matters.** NSE's endpoint serves only the latest day. A
night the job fails is therefore unrecoverable from NSE, and before this
importer it was a permanent hole. The importer is **insert-only**
(`insert_missing_points`), so running it over a range NSE already covers
changes nothing and only fills holes. Every write also reports
`max_overlap_diff` on the days both sources hold, which is a standing check
that Trendlyne still republishes NSE's series.

**Built 2026-11-29: the automatic weekly gap-fill** (owner's decision). The
Celery Beat entry `flow-gap-fill-weekly` runs `flow_gap_fill` every
**Saturday at 10:30 IST**. It re-reads the last 30 days from Trendlyne,
inserts only missing days, and **refuses the whole write** (`FlowDivergence`)
if any day both sources hold differs by more than ₹0.10 Cr.

- **Why 30 days:** one failed weekly run is covered by the next.
- **Why 0.10 Cr:** measured agreement is 0.05, which is rounding. A different
  series, such as FPI instead of FII, differs by hundreds of crore.

Trendlyne is therefore a recurring dependency now, but only ever as a
gap-filler that cannot override NSE. Its first real run, on 2026-11-29,
returned `succeeded days=20 inserted_rows=0 overlap_days=20
max_overlap_diff=0.05`. Nothing was missing, because the backfill had filled
the five holes the day before.

## Run 2026-11-28: the backfill, measured

`make flow-history WRITE=1` (default window, ten years) printed:
`fetched 2474 days, 2016-11-28 .. 2026-11-27`, then
`WriteSummary(offered=4948, inserted=4880, overlap_days=34, max_overlap_diff=0.05)`.

- **It left the 34 days NSE already held untouched**, and Trendlyne agreed
  with them to within ₹0.05 Cr. That is the same figure as the original
  17-day comparison, now over twice the sample.
- **Coverage, from `market_series`:**
  - 243–251 days in every full year 2017–2025, matching NSE's trading
    calendar.
  - The longest gap between consecutive days is 5 calendar days, a holiday
    plus a weekend.
  - Every FII row has a DII partner on the same date.
  - The weekend rows are exactly the known special sessions: Budget
    Saturdays, Diwali muhurat sessions, and the 2024 disaster-recovery drill
    sessions.
- **It repaired five nights the NSE job had missed:** 2026-10-29, 11-05,
  11-06, 11-11 and 11-17. These are rows after the nightly job began on
  2026-10-01 whose source is `trendlyne`. Five misses in about forty nights is
  the measured case for the weekly gap-fill left as an owner choice above.
  Without the importer, each of those days would have been permanently
  absent from a three-year percentile.
- **An independent corroboration:** FII +19,056.5 Cr on 2020-05-07 also
  appears in the unrelated Kaggle dataset (19,056.49).

The query that reproduces the coverage figures:

```sql
SELECT series_key, source, count(*), min(trade_date), max(trade_date)
FROM market_series WHERE series_key LIKE 'flow:%' GROUP BY 1, 2 ORDER BY 1, 2;
```

## Pre-flight measurements, 2026-11-29 (after the owner's ten-year backfill)

| component (§6.2) | data | depth today | what M3b must add |
|---|---|---|---|
| India VIX level, 5-day change | `india_vix` | 2016-11-25 onward | nothing |
| FII and DII net, 1-day and 5-day sums | `flow:fii_net`, `flow:dii_net` | 2016-11-28 onward | nothing (Trendlyne backfill, plus the weekly gap-fill) |
| Breadth: A/D ratio, % above 50/200-DMA, 52-week highs minus lows | `candles_daily`, 2,470 trading days from 2016-11-25 | computable | **the computation** (none exists) |
| Nifty put-call ratio (OI) | `pcr:nifty` | **2024-01-01 onward** | **a legacy F&O parser.** `nsearchives…/content/historical/DERIVATIVES/<YYYY>/<MON>/fo<DDMONYYYY>bhav.csv.zip` returns 200 for 2016-11-25 and 2023-12-29, with columns `INSTRUMENT,SYMBOL,EXPIRY_DT,STRIKE_PR,OPTION_TYP,…,OPEN_INT,…` and index options as `OPTIDX` |
| Nifty 50 vs 200-DMA | `index:nifty_50` | 2016-11-25 onward | **the computation** |
| Global cues: S&P 500 and Nasdaq prior-day return; USD/INR, Brent and US 10Y 5-day change | `global:*` | **2026-10-02 onward** | **a history backfill.** `yf.download([...], start='2016-11-01')` returns daily closes for all five tickers from 2016-11-01. `YFinanceAdapter.daily_candles(symbol, start, end)` already takes a range |
| Macro news sentiment | — | — | §6.2 says "From M5 onward": out of scope |
| Event calendar (RBI MPC, Budget, FOMC, results, F&O expiry) | — | **nothing exists**; no config file | a ruling: it is a set of dates, not a quantity with a percentile |

Two `candles_daily` days failed in the backfill (2020-07-13 `FormatDrift`,
2022-08-08 `UnicodeDecodeError`). Breadth on those days is unobservable and
must be treated as missing, never as zero.
