# M3b deferred items

M3b built §6.2's Market Mood Score: the legacy F&O PCR parser and its
history backfill, the global-cues history backfill (plus a fix to the
nightly sync it shared a defect with), market breadth, the 17-component
registry and percentile engine, the walk-forward fit, composition and
regime labels, storage (migration `0021`), the nightly job and
`make mood-history`, the `GET /market/mood` score block, and the Dashboard
mood card. The decisions this milestone took against its own plan, and
what they cost if wrong, are in
`docs/superpowers/notes/2026-11-30-m3b-rulings.md` — written during
execution for the same reason M3c's was, and not duplicated here. This file
is for *unfinished* work and accepted residue, each with a blocker and an
owning milestone. An item with no owner is how it survives forever.

---

## The headline finding the owner must see

**Every fitted fold from 2022-01-03 onward weights India VIX alone.** No
other component — not PCR, not either flow sum, not any of the five global
cues, not any of the four breadth series — has ever cleared the noise
floor, in either the yearly or the half-yearly fold measurement, before or
after the real PCR and global-cue history was loaded. The closest any
non-VIX component has come is `above_50dma` at 0.882 of its floor
(2022-07-01's fold). **The score is, in effect, a three-year VIX
percentile, inverted** — which is an honest reading of what the data
supports, not a bug to fix by lowering the floor by hand.

**The out-of-sample record is noisy.** Over the eleven half-year folds
measured (`mood_weights`, `effective_from` 2021-07-01 to 2026-07-01), the
`prior_oos_ic` for the **nine** that have one ranges from **−0.38 to +0.60,
and 4 of the 9 are negative**. The 2021-07-01 fold has no predecessor, and the
2022-01-03 fold has none because its predecessor (2021-07-01) weights
nothing, so there was no score to evaluate. The embargo is not the reason
(corrected after the whole-branch review). A score built on one component whose own
walk-forward record flips sign close to half the time should not be read
as a validated signal; it is the best the data can currently support, and
the fit **is designed to admit other components automatically** as more
history accumulates under each one (PCR and the global cues now have a
full ten years; the 2026-01-01 and 2026-07-01 folds already price them with
`n` close to VIX's own, and still weight nothing beyond it). **No blocker,
no fix pending — this is a fact about the data to date, not a defect.**
Owner: nobody; re-measure after each half-yearly refit (`make mood-history`,
or the live `market_mood_sync` beat job) and watch whether a second
component ever clears its floor.

---

## Deferred by the plan's own rulings, each with a named owner

### The event calendar — owner: M3d (R-D)

A set of dates is not a quantity, so it has no percentile and is out of the
score. M3d owns the regime banner ("banner explains why") that would
consume it. **Blocker:** none technical; M3d has to build the calendar
itself. **Cost:** none to the score.

### Macro news sentiment — owner: M5 (R-E)

§6.2 marks it "From M5 onward". The registry (`sentiment/mood/components.py`)
is closed over the 17 components Tasks 1–4 built. **Blocker:** M5's own
sentiment pipeline does not exist yet. **Cost if added later:** an
eighteenth component is a new method, not an append — weights over a new
component set trigger a full refit, which the walk-forward fit already
supports (it refits from scratch on every call), but the stored
`weights_version`/fold history before and after the addition are not
comparable.

### Sector mood — owner: M4 (R-F)

Every `ind_close_all` file is cached (no further crawl needed), but nothing
in M3 consumes sector mood, and its consumer (§5.2's "Sector mood" features)
needs an instrument-to-sector mapping that does not exist — `instruments`
has no sector column. **Blocker:** the mapping, which M4 needs for §5.2
regardless. **Cost until M4:** none; the cache makes the eventual data step
a re-parse, not a crawl.

### §6.2 usage 4's long-term "extreme fear" hypothesis — owner: M4 (`factor_longterm`)

§6.2's usage 4 ("Long-term: extreme fear may be a buying opportunity") is a
*separate, testable hypothesis* about the score, not a restatement of its
fit target — which is why the owner's fit-target ruling (risk regime, not
return) deliberately left it untested here. `factor_longterm` is already
named in M3c's own deferred-entrant list, blocked on M4's ML/factor
infrastructure. **Blocker:** M4 has not started. **Cost:** none; nothing
in M3b depends on this hypothesis being validated.

### The pre-open 08:45 mood — owner: M3d (R-K)

§3.2 names an 08:45 pre-open mood; the nightly job computes only the
EOD-driven 23:15/23:45 score, because recommendations are generated after
EOD and nothing today reads a mood earlier in the day. **Blocker:** none
technical — the same `compute_mood` orchestration can be called earlier if
a consumer needs it. **Cost today:** the Dashboard shows the previous
evening's score all day. If M3d's recommendation chain needs the mood
earlier than EOD, it moves this entry rather than M3b.

### `mom_regime` — now unblocked; owner: the next Arena work

§5.7's `mom_regime` entrant (`nifty200_mom30` selection, scaled to cash in
Risk-off mood) was M3c's one deliberately-deferred entrant, blocked on M3b
not existing (`docs/superpowers/notes/2026-11-24-m3c-deferred.md`,
`.claude/skills/paperbull/references/phases.md`'s M3c section). **That
blocker is gone**: `market_mood_daily` exists, is populated from
2022-01-03, and `sentiment/mood/repository.py`'s `mood_on_or_before` is the
point-in-time read it needs. **New blocker, smaller:** `mom_regime` must
read the regime through `research.PointInTimeData`, never a raw session —
`pit.py`'s lookahead guarantee is an AST fence over its own module, which
cannot see a query sitting in an entrant, so the fence requires a
**`PointInTimeData.mood()` accessor**, not a direct repository call from
`entrants/`. `index_universe()` is the precedent (an accessor added because
an entrant needed a new kind of read) but also the fence's own stated
limit: an accessor that delegates (issues no `select(...)` of its own) is
invisible to the AST walk by construction, so `mood()` needs **its own
behavioural point-in-time test**, the same way `universe()` and
`index_universe()` have theirs — the fence's silence does not mean safety.
**Owner: whichever plan builds `mom_regime`** (the next Arena/model-portfolio
work, per M3c's own deferred note). Do not stub a mood value to unblock it
early — a fabricated regime label would flow into a published CAGR, the
same warning M3c's deferred note already gave.

### The 64 unlinked splits and bonuses bias breadth slightly — owner: whoever next touches `link_instruments`

Pre-flight measured 361 splits (17 unlinked) and 398 bonuses (47 unlinked)
since 2016-12 — 64 corporate actions with no linked `price_factor`. On
their ex-dates, breadth's PIT-normalisation (`market_data/breadth.py`)
reads the unadjusted close and records a false decline or new low, and for
up to 200 sessions afterward the affected instrument can read as false
below its 200-DMA. **Blocker:** `link_instruments`' own matching logic,
unchanged since before M3b. **Cost:** a few instruments out of roughly
2,000 at any time; not large enough to move the score (VIX alone is
weighted today), but real for the day a future component built on breadth
is admitted.

---

## Residue the tasks found and priced, not fixed

### The noise floor is lenient for a persistent input — no blocker, re-measure as history grows (T5-R8)

The floor `2/√(n/21)` divides the label count by 21 to account for label
overlap only; it is not a true 95% significance test for an input that is
itself autocorrelated day to day. Measured on the 2024 fold (`n=978`,
VIX rank vs target rank, Bartlett inflation): the effective block length
is about 47 sessions, not the 21 the floor's own formula assumes — so a
true 95% floor would divide by 47 instead, giving about 0.44 against this
floor's actual, measured 0.29 (`2/√(978/21) = 0.293`, `2/√(978/47) ≈
0.438`).
**Cost:** for a persistent input (VIX, either DMA trend, breadth), the
floor is lenient by roughly 1.5× in `|IC|`. A component newly admitted near
its floor is therefore weaker evidence than "cleared a 95% test" would
suggest, and as history lengthens a slow-moving series can clear it by
chance alone, not by a real relationship. **No blocker — the constant is
R-A's own convention, kept deliberately; this is a property to remember
when reading the first non-VIX weight that ever appears, not a defect to
patch.** Owner: whoever reviews the fold table the day a second component
is first weighted.

### `prior_oos_ic` drops each period's last 21 sessions — no blocker, a property of the embargo (T5-R9)

A label scored for the fold effective at `e` must complete before `e`
(`s + 21 < e`), which keeps the stored figure from ever reading a close
after `e` — but it also means roughly 21 of each half-year's sessions are
never scored by anyone's `prior_oos_ic`. Measured with yearly folds: 2023's
stored figure is 0.537, against 0.602 if the embargo were relaxed to let
those last-21 labels complete. **A naive per-period recomputation of the
OOS IC will not match the stored figure, and that mismatch is the embargo
working, not a bug.** Owner: whoever next recomputes an OOS IC by hand
against `mood_weights` and is tempted to "fix" the discrepancy.

### Late FII/DII after 23:15 is never rescored on its own, and a failed morning global sync leaves a cue stale rather than missing — owner: whoever operates the nightly jobs (T7-R6/T7-R7/T7-R8)

Three rulings compound into one operational gap. **T7-R7:** once a night's
`sync_market_flows` is recorded `SUCCEEDED`, it is terminal — if FII/DII
posts late and only Saturday's `flow-gap-fill-weekly` catches it, every
night in between already shows `fii_1d`/`fii_5d` as `None` in that day's
stored mood breakdown, and nothing revisits it automatically. **T7-R8:** a
failed `global-cues-0600` run does not make that morning's global cue
`None` — `_latest_usable_bar_index` still returns the last bar that closed
before 09:15 IST, which is a real bar from an earlier day, so the cue reads
as *stale*, not missing, and nothing in the pipeline can currently tell the
two apart. **T7-R6:** because every write (`upsert_points`,
`upsert_weights`, `upsert_days`) commits as soon as it returns, a night
that stored breadth and then failed on a late flow or a stale cue has
already committed what it had — there is no transaction to roll back into
a clean retry. **Blocker:** none technical — `make mood-history
START=... WRITE=1` is the already-built, explicit fix for all three; it
reports a divergent fold as `stale_folds` (RULING 13) rather than silently
rescoring it. **Cost if nobody runs it:** a day's flow or global component
quietly understates its true information for longer than one night, inside
a score that, today, does not weight any of them anyway (the VIX-only
finding above) — so the near-term cost is zero, and the owner should know
that is coincidence, not design, should a flow or global component ever
clear its floor.

### Two candle days never repaired, so breadth is `missing`, never zero, on those two days — owner: whoever repairs `candles_daily`

2020-07-13 (`FormatDrift`, every row unusable) and 2022-08-08
(`UnicodeDecodeError`) are the two backfill holes M3a's own deferred note
already carried, still unrepaired (`.claude/skills/paperbull/references/phases.md`'s
depth table). Breadth (`market_data/breadth.py`, RULING 8) compares each
instrument's close against its **last real candle before the gap**, never
a fabricated "yesterday" or a zero, so these two dates produce **no
breadth row at all** rather than a wrong one. **Cost:** the trading day
immediately after each gap counts a two-session price move as if it were
one day's advance or decline — a small, dated distortion in `ad_fraction`,
`above_50dma`, `above_200dma` and `nh_nl` on exactly those two follow-on
days. **Blocker:** the original NSE archive files for those two dates,
unrepaired since M3a. Owner: whoever next repairs `candles_daily`'s
ingest for these two formats.

### The nightly job ran unreviewed code once — informational only, already corrected

At 23:45 IST on 2026-11-30, the live beat (which mounts `./backend` and
reloads on change) ran `market_mood_sync` against code that had not yet
been through Task 7's review, before the chunked-write and stale-fold
fixes landed. It stored a score of 19.38 (`risk_off`) and 11 folds computed
**without** breadth history (`store_breadth` had not run yet), using the
pre-fix `refit=False` path that composed with a fresh in-memory refit
rather than the stored fold. `make mood-history WRITE=1` (O5, run
2026-12-01) overwrote all 11 folds and every `market_mood_daily` row,
including that night's. **No blocker — nothing to fix; this note exists
only so a future reader of job logs or `job_runs` who finds a
`market_mood_sync` row dated 2026-11-30 23:45 IST does not mistake it for a
live, currently-trusted figure.** Owner: none; historical record.

---

## Residue from the whole-branch review

### A past day's breadth can change when a corporate action is linked late — owner: whoever next touches `link_instruments`

Breadth adjusts prices with split and bonus factors as of each day. When a
corporate action is linked to its instrument *after* that day was computed,
recomputing breadth gives a slightly different value. Measured: 2026-11-30's
advance fraction is stored as 0.545314 and recomputes to 0.545104, and the
TECHM 1:1 bonus (ex-date 2026-11-30) is stored with no instrument link. The
score is unaffected today (breadth carries no weight). The stored value is
what the nightly saw, which is the point-in-time record. **Fix when it
matters:** link actions before the nightly runs, or recompute breadth for a
window after a late link.

### All missed beat jobs fire at once when the machine wakes — owner: whoever operates the worker

After sleep, Celery Beat replays every missed entry at the same moment (seen
on 2026-11-26, 12-01 and 12-02). With two workers, the mood job can run
beside its own inputs. RULING 14 (an unpublished file fails retryably) and
RULING 15 (the mood job fails retryably until the day's candles exist, and
catches up missed sessions) close the harmful cases. The herd itself
remains. **Fix if it bites:** disable catch-up of missed schedules in beat,
or chain the evening jobs.

### NSE's FII/DII endpoint can refuse requests (403) — owner: whoever operates the nightly jobs

On 2026-12-03 `market_flows_sync` got `NseBlocked` (403) on both evening
ticks and on a manual retry. The endpoint serves only the latest day, so a
blocked evening loses that day from NSE for good. It was recovered within
the hour with `make flow-history WRITE=1 START=2026-11-28 END=2026-12-03`:
it inserted 12-03 from Trendlyne (FII −1,096.1, DII +18.0), and the 3
overlap days agreed with NSE within 0.05. The weekly Saturday gap-fill would
have recovered it anyway. **Fix if it recurs:** NSE's API usually wants a
session cookie from a prior homepage visit; check whether `NseHttp` primes
one.

### Small things left as they are

- "Top contributors" and "fold in force" each have a second, test-only
  definition; they can drift from the production one.
- Component values are stored unquantized (e.g. 30 digits for `sp500_1d`).
  This is harmless and served as stored.
- 19 weekend-dated global rows from the old nightly sync remain. No feature
  ever selects them (`bar_closed_before`).
- The flows job's "not posted yet" check is `as_of < day`. A *manual* re-run
  for a past day, made after the next evening's post, would record that day
  as succeeded while storing the next day's figures (correctly dated as the
  next day). Scheduled runs cannot hit this. The repair for such a day is
  `make flow-history WRITE=1 START=… END=…`.
- The candle gate checks only the day being run, not each session the
  catch-up fills. A caught-up session with a close but no candles is
  unlikely, and breadth carries no weight today.

## Not deferred, but worth stating

- **The percentile window measured missing days at under 0.33% for every
  component** (VIX 0 of 2,471 sessions, PCR 4, FII and DII 8 each,
  2016–2026), so the 756-non-missing-observation window (R-B) stretches by
  at most a few calendar days past three years — not a gap worth tracking
  separately.
- **`market_mood_sync` fails (retryable) rather than skips on a trading day
  with no `index:nifty_50` close yet**, and this is ordinary, expected
  behaviour on a day the EOD index-close file is late — not residue. It
  shows up in `job_runs` as `failed` with `attempts` incrementing across
  the 23:15/23:45 pair. If no tick succeeds that night, the next night's run
  catches the day up (RULING 15); a gap over 30 sessions needs
  `make mood-history START=… WRITE=1`, which scores with the stored folds
  (RULING 16).
- **No API or frontend surface is new to a reader of this note beyond the
  Dashboard mood card** (`GET /market/mood`'s existing tile shape is
  unchanged; it gained a `score` block). M3d is the first consumer of the
  regime for anything beyond display.
