import asyncio
from datetime import date

from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.accounts.jobs import purge_expired_sessions
from paperbull.market_data.jobs import (
    JobDeps,
    MarketJob,
    delivery_backfill,
    eod_ingest,
    sync_calendar,
    sync_corporate_actions,
    sync_global_cues,
    sync_instrument_details,
    sync_instruments,
    sync_market_flows,
    sync_market_series,
)
from paperbull.market_data.sessions import AssetClass, sessions_for
from paperbull.trading.orders import expire_due_orders
from paperbull.trading.sweeps import fill_at_session_open, fire_due_exit_dates
from paperbull.worker.celery_app import celery_app
from paperbull.worker.runtime import run_scheduled


async def _purge_sessions(session: AsyncSession, deps: JobDeps, day: date) -> str:
    return await purge_expired_sessions(session, deps.clock)


async def _expire_orders(session: AsyncSession, deps: JobDeps, day: date) -> str:
    assert deps.redis is not None  # run_scheduled always supplies one
    expired = await expire_due_orders(session, deps.clock, redis=deps.redis)
    return f"expired {expired} orders"


async def _session_open_fills(session: AsyncSession, deps: JobDeps, day: date) -> str:
    # Only `nse_equity` exists today, so this is the one `MarketSessions` the
    # sweep needs; an added asset class picks up its own call here rather
    # than `fill_at_session_open` reaching for the calendar itself (matching
    # `place_order`, which also takes `sessions` as a parameter its caller
    # resolves).
    sessions = await sessions_for(AssetClass.NSE_EQUITY, session)
    assert deps.redis is not None  # run_scheduled always supplies one
    filled = await fill_at_session_open(session, deps.clock, sessions=sessions, redis=deps.redis)
    return f"filled {filled} orders"


async def _exit_date_triggers(session: AsyncSession, deps: JobDeps, day: date) -> str:
    # Same `sessions` resolution as `_session_open_fills` above, for the
    # same reason: only `nse_equity` exists today, and an added asset class
    # picks up its own call here rather than `fire_due_exit_dates` reaching
    # for the calendar itself.
    sessions = await sessions_for(AssetClass.NSE_EQUITY, session)
    assert deps.redis is not None  # run_scheduled always supplies one
    fired = await fire_due_exit_dates(session, deps.clock, sessions=sessions, redis=deps.redis)
    return f"fired {fired} exit-date triggers"


JOBS: dict[str, MarketJob] = {
    "calendar_sync": sync_calendar,
    "corporate_actions_sync": sync_corporate_actions,
    "instruments_sync": sync_instruments,
    "instrument_details_sync": sync_instrument_details,
    "eod_ingest": eod_ingest,
    "delivery_backfill": delivery_backfill,
    "purge_sessions": _purge_sessions,
    "market_series_sync": sync_market_series,
    "market_flows_sync": sync_market_flows,
    "global_cues_sync": sync_global_cues,
    "expire_orders": _expire_orders,
    "session_open_fills": _session_open_fills,
    "exit_date_triggers": _exit_date_triggers,
}


def _run(job_name: str) -> str:
    outcome = asyncio.run(run_scheduled(job_name, JOBS[job_name]))
    return f"{outcome.status}: {outcome.detail}"


@celery_app.task(name="paperbull.calendar_sync")
def calendar_sync_task() -> str:
    return _run("calendar_sync")


@celery_app.task(name="paperbull.corporate_actions_sync")
def corporate_actions_sync_task() -> str:
    return _run("corporate_actions_sync")


@celery_app.task(name="paperbull.instruments_sync")
def instruments_sync_task() -> str:
    return _run("instruments_sync")


@celery_app.task(name="paperbull.instrument_details_sync")
def instrument_details_sync_task() -> str:
    return _run("instrument_details_sync")


@celery_app.task(name="paperbull.eod_ingest")
def eod_ingest_task() -> str:
    return _run("eod_ingest")


@celery_app.task(name="paperbull.delivery_backfill")
def delivery_backfill_task() -> str:
    return _run("delivery_backfill")


@celery_app.task(name="paperbull.purge_sessions")
def purge_sessions_task() -> str:
    return _run("purge_sessions")


@celery_app.task(name="paperbull.market_series_sync")
def market_series_sync_task() -> str:
    return _run("market_series_sync")


@celery_app.task(name="paperbull.market_flows_sync")
def market_flows_sync_task() -> str:
    return _run("market_flows_sync")


@celery_app.task(name="paperbull.global_cues_sync")
def global_cues_sync_task() -> str:
    return _run("global_cues_sync")


@celery_app.task(name="paperbull.expire_orders")
def expire_orders_task() -> str:
    return _run("expire_orders")


@celery_app.task(name="paperbull.session_open_fills")
def session_open_fills_task() -> str:
    return _run("session_open_fills")


@celery_app.task(name="paperbull.exit_date_triggers")
def exit_date_triggers_task() -> str:
    return _run("exit_date_triggers")
