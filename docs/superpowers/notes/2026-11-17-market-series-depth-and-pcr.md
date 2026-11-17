# `market_series`: measured depth, and a PCR parser that had never worked

Written 2026-11-17, from an M3b pre-flight. §6.2's Market Mood Score needs its
components over **rolling 3-year percentiles**, so the question was how much
history exists. Measuring it first found a live bug, which is why this note
exists rather than a plan.

## What the table actually holds

Read-only query against the development database, 2026-11-17:

| series_key | rows | first | last | years |
|---|---|---|---|---|
| `index:nifty_50`, `nifty_500`, `nifty_bank`, `nifty_midcap_150`, `nifty_next_50`, `nifty_smallcap_250` | 37 each | 2026-09-15 | 2026-11-16 | 0.17 |
| `india_vix` | 37 | 2026-09-15 | 2026-11-16 | 0.17 |
| `flow:fii_net`, `flow:dii_net` | 27 each | 2026-10-01 | 2026-11-16 | 0.13 |
| `global:brent`, `nasdaq`, `sp500`, `usdinr`, `ust10y` | 28–34 | 2026-10-02 | 2026-11-16 | ~0.12 |
| **`pcr:nifty`** | **0 — the key is absent entirely** | — | — | — |

Against §6.2's three years, every component is short by two orders of
magnitude. **That is expected** — this is daily-ingest growth and the
historical backfill has never been run. `pcr:nifty` is the exception: it is not
short, it is **missing**, and no amount of backfill would have fixed it.

## `parse_fo_pcr` matched neither file format

`job_runs` showed `market_series_sync` reporting **`pcr=unavailable` on every
successful run** while writing its index rows and returning `succeeded`.

It was never the fetch. `fo_bhavcopy_url` returns HTTP 200; the 2026-11-16 file
is 1,412,691 bytes, a valid ZIP, 43,718 rows. `parse_fo_pcr` on those exact
bytes returned `None`.

The function read **UDiFF column names** and filtered on a **legacy instrument
code**:

| | UDiFF (`BhavCopy_NSE_FO_…`) | legacy (`fo<DDMMMYYYY>bhav.csv.zip`) |
|---|---|---|
| columns | `TckrSymb`, `FinInstrmTp`, `OptnTp`, `OpnIntrst` | `SYMBOL`, `INSTRUMENT`, `OPTION_TYP`, … |
| index-option code | **`IDO`** | **`OPTIDX`** |
| parser read columns | matched | no such columns |
| parser filtered code | `OPTIDX` never appears | would have matched |

So no file could ever satisfy both halves. Measured on the real file, changing
only the filter:

```
OPTIDX  ->  call_oi=0            put_oi=0            PCR=None
IDO     ->  call_oi=351,441,925  put_oi=362,204,310  PCR=1.0306
```

Fixed to `IDO`. **Deliberately not made to accept `OPTIDX` as well:** that
both-ways accept is what made the hybrid look intentional for two months, and
`OPTIDX` cannot match a file whose columns this function reads. Supporting the
legacy format needs a second *column mapping*, not a second code.

Two further things came out of the fix. `parse_fo_pcr`'s `quantize` was
relying on Python's default `ROUND_HALF_EVEN` against this project's global
`ROUND_HALF_UP` rule, now explicit. And `sync_market_series` conflated "no F&O
file published" with "file parsed, no PCR in it" — both became `pcr=None` and
`pcr=unavailable` on a `succeeded` job, which is precisely what let a permanent
failure look like a quiet holiday. They are now distinguishable in `job_runs`.

## Archive depth, probed — what M3b can and cannot have

| format | probed | result |
|---|---|---|
| UDiFF F&O | 2026-11-16, 2025-01-15, 2024-07-15, 2024-04-15, 2024-02-15, 2024-01-15 | **200** |
| UDiFF F&O | 2023-11-15, 2023-08-16, 2021-11-10 | **404** |
| legacy F&O | 2023-08-16, 2021-11-10 | **200** |
| index close | 2016-09-16 .. 2026-11-06 (6 points) | **200** |

- **Index series: ten years available**, and the backfill driver for it merged
  in `bdde6bf`. Nothing further is needed.
- **PCR: backfillable, with a format seam between 2023-11-15 and 2024-01-15.**
  UDiFF alone yields **≈2.9 years** today — just short of §6.2's window — and
  the legacy archive still serves the years before it. No new driver is
  required for the UDiFF part: `sync_market_series` writes PCR and the per-day
  backfill driver already calls that job, so PCR populates the moment a
  backfill runs.
- **FII/DII has no backfillable source at either known NSE path. Probed, and
  this is the finding that reshapes M3b.**

  The live endpoint returns **one day only**. A single authenticated GET to
  `…/api/fiidiiTradeReact` returns **217 bytes, exactly two rows** — DII and
  FII for the latest trading day — with no date parameter and no history:

  ```json
  [{"category":"DII","date":"16-Nov-2026","buyValue":"11752.03","sellValue":"15271.08","netValue":"-3519.05"},
   {"category":"FII/FPI","date":"16-Nov-2026","buyValue":"15636.88","sellValue":"10772.2","netValue":"4864.68"}]
  ```

  The obvious alternative is a dead end. `nsearchives…/content/fo/fii_stats_<DD-MMM-YYYY>.xls`
  **is** dated and **does** go back (HTTP 200 for both 2026-11-16 and
  2024-01-15), which makes it look like the answer — but opening it shows a
  9,216-byte workbook of FII **derivatives** statistics: INDEX OPTIONS,
  NIFTY/BANKNIFTY/FINNIFTY OPTIONS, STOCK FUTURES, STOCK OPTIONS, in contracts
  and open interest. **It is a different measurement from the cash-market
  buy/sell/net that `flow:fii_net` stores, and it carries no DII data at
  all.** A 200 is not evidence that a file holds what you need; that lesson
  recurs in this note twice.

  So §6.2's flow component cannot be fitted over three years from anything
  this codebase currently knows how to reach. **M3b must settle this before it
  is planned**, and the options are a research question rather than an
  engineering one: find a third source (SEBI and the depositories publish
  cash-market FII/DII history), accept a component whose percentile window
  grows from today rather than spanning three years, or change what §6.2
  weights. That is a change to the milestone's **shape**, not its schedule.

  **Probed the third source, and the spec had already named it.** §6.2's own
  source column reads *"NSE daily reports; **NSDL for history**"* — so "is
  there a third source" was answered in the document this plan argues from,
  and I went looking before reading it. Third time this session; see M3a's
  exit-date ruling for the same error.

  What NSDL actually offers, probed:

  - `fpi.nsdl.co.in/web/Reports/Latest.aspx` returns **200**, 59,065 bytes,
    and does carry FPI **Net Investment** in Equity and Debt for the latest
    date (17-Nov-2026).
  - But it is a **.NET WebForms page**: two `__VIEWSTATE` fields, one HTML
    table, and **no `.xls` or `.csv` link anywhere on it.** History sits
    behind `ReportDetail.aspx?RepID=…` and needs a viewstate POST. So this is
    an **HTML scrape against a stateful form**, not a dated-archive fetch like
    every other ingest in this codebase — materially more work than the
    index-close driver, which was a loop around a job that already existed,
    and materially more fragile.
  - **And it is FPI only.** NSDL publishes foreign-investor flows. It does not
    publish **DII**, and §6.2 asks for *"FII **and DII** net cash-market
    flows"*. NSE's live endpoint is the only identified source for the DII
    half, and it serves one day.

  **So even with the spec's named source, the component can only be half
  reconstructed:** FII/FPI with real scraping effort, DII not at all. What M3b
  must decide is what a rolling 3-year percentile means for a component whose
  two halves have different available depths. That is the decision; the
  scraping is downstream of it.
- **`global:*` cues** were not investigated.

## The general lesson, which is the reusable part

A nightly job reported `succeeded` for two months while silently dropping one
of its two outputs. Nothing was broken loudly enough to notice: the index rows
landed, the row count rose, the dashboard tile rendered. It surfaced only
because someone asked a *data* question — "how many rows, over what span?" —
rather than a code question.

**Before planning any milestone with a data dependency, query the table.** The
scope note for this one said "PCR is empty", which read as "needs backfill" and
was wrong in the way that mattered.
