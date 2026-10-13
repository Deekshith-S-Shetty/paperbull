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
}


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
