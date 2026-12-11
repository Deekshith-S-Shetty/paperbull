from typing import Any

from celery import Celery
from celery.schedules import crontab
from celery.signals import setup_logging

from paperbull.config import get_settings
from paperbull.platform.logging import configure_logging

BEAT_SCHEDULE: dict[str, dict[str, Any]] = {
    "calendar-sync-weekly": {
        "task": "paperbull.calendar_sync",
        "schedule": crontab(minute=0, hour=7, day_of_week="mon"),
    },
    "corporate-actions-daily": {
        "task": "paperbull.corporate_actions_sync",
        "schedule": crontab(minute=30, hour=7),
    },
    "instruments-daily": {
        "task": "paperbull.instruments_sync",
        "schedule": crontab(minute=0, hour=8),
    },
    "instrument-details-daily": {
        "task": "paperbull.instrument_details_sync",
        "schedule": crontab(minute=20, hour=8),
    },
    # 08:45 IST (M2e Task 7, spec sec 3.4): after the 07:30 ingest above,
    # whose rows this sweep reads ("corporate-actions-daily"), and after
    # both instrument syncs at 08:00 and 08:20 so nothing this sweep
    # touches is mid-rewrite. Clear of 09:17's "session-open-fills" by 32
    # minutes -- the boundary that actually matters, not a round number:
    # that job evaluates every stop/target against the day's opening price
    # *before* filling queued orders (sec 4.3's gap rule, which exists so a
    # stop that gapped overnight sells before a queued buy adds to the
    # position), and a split's price gap is not a real gap. An applier
    # running after that pass would fire every stop on the instrument on
    # the strength of its own adjustment, not a real overnight move.
    #
    # **Not moved earlier, and the reason is stronger than "headroom".**
    # `link_instruments()` runs in `sync_instruments` (08:00) and in
    # `eod_ingest`, *not* in the 07:30 ingest -- an earlier version of this
    # comment said the opposite, and the mistake came from this task's own
    # brief. The 07:30 ingest resolves `instrument_id` directly for an ISIN
    # the master already knows, so it is NULL only for an instrument the
    # master does not yet have: a same-day listing, or a morning where the
    # 08:00 sync failed or ran late.
    #
    # So 08:00 is this sweep's **only same-morning chance** to have that gap
    # backfilled, which makes "after 08:00" a real dependency rather than
    # tidiness. Running earlier would shrink the protection, not merely fail
    # to add any.
    "corporate-actions-apply": {
        "task": "paperbull.corporate_actions_apply",
        "schedule": crontab(minute=45, hour=8),
    },
    "eod-ingest-1830": {"task": "paperbull.eod_ingest", "schedule": crontab(minute=30, hour=18)},
    "eod-ingest-retries": {
        "task": "paperbull.eod_ingest",
        "schedule": crontab(minute="0,30", hour="19-22"),
    },
    "eod-ingest-2300": {"task": "paperbull.eod_ingest", "schedule": crontab(minute=0, hour=23)},
    "delivery-backfill-2015": {
        "task": "paperbull.delivery_backfill",
        "schedule": crontab(minute=15, hour=20),
    },
    "delivery-backfill-2245": {
        "task": "paperbull.delivery_backfill",
        "schedule": crontab(minute=45, hour=22),
    },
    "purge-sessions-daily": {
        "task": "paperbull.purge_sessions",
        "schedule": crontab(minute=15, hour=3),
    },
    "market-series-1900": {
        "task": "paperbull.market_series_sync",
        "schedule": crontab(minute=0, hour=19),
    },
    "market-series-retry-2130": {
        "task": "paperbull.market_series_sync",
        "schedule": crontab(minute=30, hour=21),
    },
    "market-flows-1945": {
        "task": "paperbull.market_flows_sync",
        "schedule": crontab(minute=45, hour=19),
    },
    "market-flows-retry-2200": {
        "task": "paperbull.market_flows_sync",
        "schedule": crontab(minute=0, hour=22),
    },
    # Saturday morning: NSE's FII/DII endpoint serves only the latest day, so
    # a night `market_flows_sync` missed is otherwise lost. This re-reads the
    # last 30 days from Trendlyne and inserts only what is missing (never
    # replacing an NSE row). A weekend slot keeps its ~20 s of paced requests
    # clear of every trading-day job.
    "flow-gap-fill-weekly": {
        "task": "paperbull.flow_gap_fill",
        "schedule": crontab(minute=30, hour=10, day_of_week="sat"),
    },
    "global-cues-0600": {
        "task": "paperbull.global_cues_sync",
        "schedule": crontab(minute=0, hour=6),
    },
    # Every ten minutes from 9 AM through the end of hour 15 -- that single
    # range already reaches 15:40, so there is no separate "after close"
    # entry: a DAY order expires at 15:30, and this is the run that catches
    # it ten minutes later. The rest of the ticks through the session keep a
    # GTC order's 30-day expiry from lingering a whole day, and keep reserved
    # cash from sitting against an order that can no longer fill.
    "expire-orders": {
        "task": "paperbull.expire_orders",
        "schedule": crontab(minute="*/10", hour="9-15"),
    },
    # 09:17, not 09:15: the opening price is the first minute bar's `open`, so
    # that minute has to close and the streamer's aggregator has to flush it
    # (flush_interval is 60s). Two minutes late at the real opening price beats
    # instant at a price that is not the open.
    "session-open-fills": {
        "task": "paperbull.session_open_fills",
        "schedule": crontab(minute=17, hour=9),
    },
    # 15:20 IST, per §4.3 -- ten minutes before the 15:30 close, so a market
    # sell triggered here still has a session left to fill in.
    #
    # `timezone="Asia/Kolkata"` below (not `enable_utc`) is what governs how
    # every crontab in this file is read: Celery's `timezone` setting
    # controls crontab interpretation, while `enable_utc` only affects
    # message timestamps. That this file's hours are already IST, not UTC,
    # is confirmed by "eod-ingest-1830" above using hour=18 for a job this
    # same file's own comment documents as running at 18:30 IST -- an entry
    # that would be wrong by five and a half hours if `hour` here meant UTC.
    # So `hour=15, minute=20` is 15:20 IST directly, with no conversion.
    "exit-date-triggers": {
        "task": "paperbull.exit_date_triggers",
        "schedule": crontab(minute=20, hour=15),
    },
    # 18:45 IST, after the ~18:30 bhavcopy lands (spec §3.2) -- comfortably
    # clear of it. `write_snapshot` (trading/snapshots.py) itself refuses to
    # write before the session's close instant, so this margin is a
    # courtesy, not the enforcement.
    #
    # No longer ordered against an index job: the benchmark reads the
    # official NSE index series from `market_series`, ingested by
    # "market-series-1900" above, so there is nothing for this entry to
    # wait on. That series lands *after* this one, at 19:00 -- which is
    # fine and needs no reordering. The two series are joined at read time
    # by `GET /portfolios/{id}/snapshots`, not at write time, and a
    # benchmark that is one day behind the portfolio curve between 18:45
    # and 19:00 draws a gap at the right-hand edge rather than a wrong
    # figure anywhere (`trading/benchmark.py`).
    #
    # Asserted as IST in tests/worker/test_worker.py because
    # `celery_app.conf.timezone` (not `enable_utc`) is what governs how
    # `hour`/`minute` here are read -- an M2b crontab was once written as
    # if it were UTC and fired 5 1/2 hours early, invisible to every test
    # that only read the crontab's own arguments back. The test for this
    # entry instead asks the crontab what instant it next fires at.
    "snapshot-portfolios": {
        "task": "paperbull.snapshot_portfolios",
        "schedule": crontab(minute=45, hour=18),
    },
    # Retries on the *same* trading date, which is what makes
    # `_snapshot_portfolios`'s non-terminal failure worth anything (M2d
    # whole-branch review, F2). A bhavcopy landing after 18:45 is routine --
    # "eod-ingest-retries" above runs every half hour to 22:30 and
    # "eod-ingest-2300" once more after that, precisely because it does --
    # and until this wave a snapshot run that found no close recorded
    # `succeeded`, which is terminal, so that evening was lost forever. It
    # now records `failed` instead; a non-terminal status with no later tick
    # to claim it would simply have lost the evening in red rather than in
    # green, so these are half of that fix, not a flourish.
    #
    # 21:30 sits after four bhavcopy retries, 23:30 after the 23:00 one --
    # the last chance before the IST date rolls and `run_scheduled` would
    # start recording tomorrow instead. Both no-op in the ordinary case:
    # SUCCEEDED and SKIPPED are terminal, so a tick after a good 18:45 run
    # returns `ran=False` without touching a portfolio.
    "snapshot-portfolios-retry-2130": {
        "task": "paperbull.snapshot_portfolios",
        "schedule": crontab(minute=30, hour=21),
    },
    "snapshot-portfolios-retry-2330": {
        "task": "paperbull.snapshot_portfolios",
        "schedule": crontab(minute=30, hour=23),
    },
    # 23:15 IST (M3b Task 7, R-K) -- after "eod-ingest-2300" (the last candle
    # attempt of the evening), "market-series-retry-2130" and
    # "market-flows-retry-2200", so `market_mood_sync` sees the day's index
    # close and flows if they are going to arrive at all tonight. The 23:45
    # retry is the only other tick before midnight IST, past which
    # `run_scheduled` would start recording tomorrow instead of today.
    #
    # On a trading day with no `index:nifty_50` close yet, the job raises
    # (retryable, caught by the 23:45 tick); on a non-trading day it raises
    # `SkipJob` (terminal). A trading day with no candles yet also raises
    # (retryable, RULING 15), so it never scores without breadth; if no tick
    # that night succeeds, the next night's run catches the day up (up to 30
    # missed sessions, with the stored folds). `make mood-history START=...
    # WRITE=1` repairs anything older, still with the stored folds (RULING 16).
    "market-mood-2315": {
        "task": "paperbull.market_mood_sync",
        "schedule": crontab(minute=15, hour=23),
    },
    "market-mood-retry-2345": {
        "task": "paperbull.market_mood_sync",
        "schedule": crontab(minute=45, hour=23),
    },
}

# M3e Task 5 (R-E, R-I): the semiannual backtest cycle, 06:00 IST on Jan 2
# and Jul 2 -- fired whether or not that date is itself a trading day (fix
# round F1, T5-R7: the job runs against `latest_session`, not against
# `today`). **Deliberately not in `BEAT_SCHEDULE` yet, even though O1 has
# now landed** (migration `0023` was applied to `paperbull` 2026-12-10
# 00:30 IST, during this task -- see the M3e rulings note, T5-R5). O2, the
# first backtest cycle's write, is still a controller step after this
# task's review (`make arena-backtest WRITE=1`), and registering this
# entry today would let an *unsupervised* run fire on 2027-01-02 if nobody
# had run O2 by hand before then -- the live worker/beat containers mount
# `./backend` and reload on change, so this would be live at once, and
# with F1 fixed the job would actually run (it previously could not, so
# this risk was latent, not real, until this fix round closed it). The
# task itself (`paperbull.arena_backtest_semiannual`, `worker/tasks.py`) is
# registered with Celery regardless -- that is harmless, since a
# registered-but-unscheduled task never fires on its own -- so the only
# thing left, once O2 has run, is for the controller to add
# `"arena-backtest-semiannual": {"task": "paperbull.arena_backtest_semiannual",
# "schedule": ARENA_BACKTEST_SCHEDULE}` to `BEAT_SCHEDULE` above.
ARENA_BACKTEST_SCHEDULE = crontab(minute=0, hour=6, day_of_month="2", month_of_year="1,7")

# M3e Task 6 (R-I): the model-portfolio runner, `paperbull.arena_models`.
# 23:50 IST, after "market-mood-retry-2345" (mom_regime reads the day's
# mood); and a 07:15 IST catch-up, before "corporate-actions-daily" (07:30)
# and the 08:45 applier, so a night the 23:50 tick missed is booked before
# the morning's actions and successions land (T6-R5 stops a portfolio that
# would have to book across one already applied). **Deliberately not in
# `BEAT_SCHEDULE`**: the model portfolios do not exist until the controller
# launches them (O5, `make arena-launch WRITE=1`), and the live beat runs
# this tree. At launch the controller adds:
#   "arena-models-2350": {"task": "paperbull.arena_models",
#                         "schedule": ARENA_MODELS_SCHEDULE},
#   "arena-models-catchup-0715": {"task": "paperbull.arena_models",
#                                 "schedule": ARENA_MODELS_CATCHUP_SCHEDULE},
ARENA_MODELS_SCHEDULE = crontab(minute=50, hour=23)
ARENA_MODELS_CATCHUP_SCHEDULE = crontab(minute=15, hour=7)


def create_celery() -> Celery:
    settings = get_settings()
    app = Celery("paperbull", broker=settings.celery_broker_url, include=["paperbull.worker.tasks"])
    app.conf.update(
        timezone="Asia/Kolkata",
        enable_utc=True,
        task_acks_late=True,
        worker_prefetch_multiplier=1,
        task_ignore_result=True,
        broker_connection_retry_on_startup=True,
        beat_schedule=BEAT_SCHEDULE,
    )
    return app


celery_app = create_celery()


@setup_logging.connect
def _configure_logging(**_: Any) -> None:
    configure_logging(get_settings().log_level)
