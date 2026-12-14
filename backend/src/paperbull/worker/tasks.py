import asyncio
import logging
from collections.abc import Sequence
from datetime import date, timedelta
from typing import TYPE_CHECKING, cast

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from paperbull.accounts.jobs import purge_expired_sessions
from paperbull.config import get_settings
from paperbull.market_data.flow_history import flow_gap_fill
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
from paperbull.platform.clock import IST, Clock, SystemClock
from paperbull.platform.db import make_engine, make_sessionmaker
from paperbull.platform.jobs.runner import SkipJob, run_job
from paperbull.sentiment.mood.jobs import market_mood_sync
from paperbull.trading.corporate_actions import (
    HoldBack,
    LateApplicationRefused,
    apply_due_corporate_actions,
    run_due_successions,
)
from paperbull.trading.enums import PortfolioKind, PortfolioStatus
from paperbull.trading.models import Portfolio
from paperbull.trading.orders import expire_due_orders
from paperbull.trading.snapshots import unpriceable_holdings, write_snapshot
from paperbull.trading.sweeps import fill_at_session_open, fire_due_exit_dates
from paperbull.worker.celery_app import celery_app
from paperbull.worker.runtime import run_scheduled

if TYPE_CHECKING:
    from paperbull.recommendations.arena.registry import EntrantSpec

# The Arena modules import the research backtester, which imports `vectorbt`.
# They are imported inside the Arena jobs, never at module load: the worker
# and beat import this module to start at all, and on 2026-12-10 a top-level
# Arena import took both down in a container without `vectorbt`, so no
# nightly job ran for two trading days. Every Arena job is gated by
# `arena_models_live`, so with it off nothing here ever needs `vectorbt`.

log = logging.getLogger("paperbull.worker.tasks")


async def _purge_sessions(session: AsyncSession, deps: JobDeps, day: date) -> str:
    return await purge_expired_sessions(session, deps.clock)


async def _expire_orders(session: AsyncSession, deps: JobDeps, day: date) -> str:
    assert deps.redis is not None  # run_scheduled always supplies one
    expired = await expire_due_orders(session, deps.clock, redis=deps.redis)
    return f"expired {expired} orders"


async def _corporate_actions_apply(session: AsyncSession, deps: JobDeps, day: date) -> str:
    """Apply every due corporate action, before the session opens (spec §3.4).

    Scheduled at 08:45 IST (`corporate-actions-apply`, celery_app.py) --
    after the 07:30 ingest that creates the rows this sweep reads
    (`corporate-actions-daily`) and after both instrument syncs (08:00,
    08:20) so nothing it touches is mid-rewrite, and 32 minutes clear of
    09:17's `session_open_fills`. That gap is the one that actually
    matters: `fill_at_session_open` evaluates every stop/target against
    the day's opening price *before* filling queued orders (§4.3's gap
    rule), and a split's price gap is not a real gap -- an applier that
    ran after that pass would fire every stop on the instrument on the
    strength of its own adjustment, not a real overnight move. See the
    schedule entry's own comment for the full ordering argument.

    **No calendar gate here, on purpose** -- unlike `_snapshot_portfolios`
    above, which raises `SkipJob` on a non-trading day because a close
    that will never arrive is a terminal condition. `apply_due_corporate_actions`
    selects on `ex_date <= today` with no notion of a trading day at all
    (its own docstring), and none of this module's other non-file-based
    jobs (`sync_corporate_actions` itself, `sync_instruments`, ...) gate on
    `calendar.is_trading_day` either -- only `eod_ingest` and
    `delivery_backfill` do, because they need a bhavcopy file that
    genuinely does not exist on a non-trading day. Nothing here depends on
    one: running on a weekend the scheduler fires on anyway is harmless --
    there is no live session to race a split against -- and it gets ahead
    of Monday's open rather than waiting for it.

    **`claimed=0` has more than one cause, and an earlier version of this
    docstring conflated two of them.**

    *If the 07:30 ingest has not run or failed*, there is no
    `corporate_actions` row for `apply_due_corporate_actions`'s `due` query
    to find, so this returns the same `claimed=0` a day with nothing due
    produces, and the next day's 08:45 tick picks it up once the row exists.
    There is no same-day retry here, matching the ingest's own: a job that
    fires once a day has nothing a second same-day tick could usefully
    retry.

    *If the row exists but `instrument_id` is still NULL* -- an instrument
    the master did not yet know at 07:30, whose link `sync_instruments`
    (08:00) would normally backfill -- that is **not** the same case. The row
    **is** found by `due`. This docstring previously claimed there was
    nothing to find, which was false, and the difference is not cosmetic: an
    unlinked action yields no candidates, and a sweep that treats "no
    candidates" as "completed" stamps `applied_at` and so excludes the action
    from every later sweep **even once the link lands**. That is a permanent
    silent loss, not a day's delay, and whether this job's `claimed=0` means
    the one or the other is decided entirely in
    `apply_due_corporate_actions`'s selection -- see its own docstring for
    what it does with an unlinked action and why. Nothing in this wrapper can
    tell the two apart, which is the point worth knowing here.

    **`day` is deliberately ignored, and after the fix wave that is a
    correctness argument rather than a tidiness one.**
    `apply_due_corporate_actions` derives `today` from the injected clock in
    IST and takes no date parameter at all, so `run_scheduled(..., day=<a
    past date>)` sweeps against today regardless -- the same answer
    `_snapshot_portfolios` gives for the same question, and for the same
    stated reason: a job that selects on one day and *writes* as of another
    produces a hybrid result that looks entirely plausible and is wrong.
    Here the writes are `applied_at = clock.now()`, a cash credit and an
    order cancellation, none of which can be backdated. Worse, the sweep's
    ex-date fence is keyed on `ex_date < today`: honouring a `day` equal to
    an action's own ex-date would switch that fence *off* while the real
    today is later, which is exactly how a position bought after the ex-date
    gets scaled (see `_opened_after_the_ex_date`). `day` keys the job-run row
    this call is recorded against, which is all it is for on this path;
    nothing in `src/` passes one.

    **The return value counts claimed (action, portfolio) pairs, never
    "actions applied"** -- `apply_due_corporate_actions`'s own docstring is
    explicit that its count is pairs, not actions (one action can span
    many portfolios), and that this call cannot tell "nothing was due"
    from "every candidate failed": both read `claimed=0`. The detail
    string below is worded so a reader of `/system/status` cannot mistake
    pairs for actions; disambiguating the two zero cases is not this
    string's job -- `apply_due_corporate_actions` already logs a `WARNING`
    with `exc_info=True` for every candidate that failed, and a wrapper
    log line keyed only on this return value could not repeat that signal
    without either staying silent (when some, not all, candidates failed)
    or firing falsely on the ordinary, successful "nothing was due" day.
    """
    assert deps.redis is not None  # run_scheduled always supplies one
    arena = await _arena_models_before_the_sweep(session, deps)
    hold_back, held_detail = await _arena_models_behind(session)
    arena += held_detail
    live = get_settings().successions_live
    # T12-R4: a late action the record cannot date for some holding is
    # refused for that holding, not guessed; ` refused=N` is what the status
    # page flags for a person: the holdings that need one (T12-R16).
    refusals: list[LateApplicationRefused] = []
    claimed = await apply_due_corporate_actions(
        session,
        deps.clock,
        redis=deps.redis,
        successions_live=live,
        hold_back=hold_back,
        refusals=refusals,
    )
    if not live:
        return f"claimed={claimed} pairs{_refused(refusals)}{arena}"
    # ISIN-successions S-F, in three steps once `successions_live` is on:
    # actions (a predecessor's own, applied to the holders still on it; a
    # successor's wait while any predecessor holder has not migrated), then
    # the migrations, then actions again (the successor's, now reaching the
    # migrated holders too). See `apply_due_corporate_actions`.
    # `waiting=N` (fix round M-2) counts holders still stuck on a superseded
    # listing after the run; the status page flags any N above zero.
    run = await run_due_successions(session, deps.clock, redis=deps.redis)
    claimed += await apply_due_corporate_actions(
        session,
        deps.clock,
        redis=deps.redis,
        successions_live=live,
        hold_back=hold_back,
        refusals=refusals,
    )
    return f"claimed={claimed} pairs {run.detail()}{_refused(refusals)}{arena}"


def _refused(refusals: list[LateApplicationRefused]) -> str:
    """` refused=N`, or nothing. N counts **holdings that need a person**
    (T12-R16): each distinct (action, portfolio) refused on its own account,
    across both passes. An action refused only because an earlier one on the
    same chain is (`blocked_by`, T12-R9) is the same holding waiting behind
    that one; it is logged, not counted again."""
    pairs = {(r.action_id, r.portfolio_id) for r in refusals if r.blocked_by is None}
    return f" refused={len(pairs)}" if pairs else ""


async def _arena_models_before_the_sweep(session: AsyncSession, deps: JobDeps) -> str:
    """C1(b), T6-R11: book every model-portfolio session that can be booked
    **before** this morning's sweep applies today's ex-date actions.

    In a wake-up herd the 07:15 tick and this job fire together. Run first,
    the runner books last night's session (its own ex-date actions were
    applied by yesterday's sweep; T6-R11's guard waits otherwise), and only
    then does the sweep scale or credit what that session left held. Run
    after the sweep, a portfolio still owing last night would find today's
    actions already applied and stop for good (T6-R5).

    Gated by `arena_models_live`. **Nothing it raises reaches this job, the
    runner's import included** (T11-R3, the whole-branch review's F2): the
    runner imports `research.backtest`, so with the flag on and an image
    without `vectorbt` the import itself raises, and outside the `try` that
    failed the users' sweep every morning. It is logged, ` arena=failed` is
    appended to the detail, and the runner's own `job_runs` row and the next
    tick carry its stops; a short count is appended otherwise."""
    if not get_settings().arena_models_live:
        return ""
    try:
        from paperbull.recommendations.arena.runner import run_models

        sm = make_sessionmaker(cast(AsyncEngine, session.bind))
        report = await run_models(sm, deps.clock)
    except Exception:
        log.warning("corporate_actions_apply: the arena runner failed", exc_info=True)
        return " arena=failed"
    tail = f" arena_sessions={len(report.processed)}"
    if report.needs_replay:
        tail += f" arena_needs_replay={len(report.needs_replay)}"
    return tail


async def _arena_models_behind(session: AsyncSession) -> tuple[dict[int, HoldBack], str]:
    """T6-R21: the sweep's `hold_back` -- each model portfolio's first unbooked
    calendar session and the listings an action must touch to reach it
    (`live_data.hold_backs`, T11-R1) -- and a detail suffix. Empty while
    `arena_models_live` is off.

    **`live_data` is `vectorbt`-free**, so this never needs the runner's
    import (T11-R3). **If the reads fail anyway, every active model portfolio
    is held back from every action**, not none: applied to a portfolio whose
    books are behind, an action can never be booked honestly (T6-R5's
    `needs_replay`), while held back it is only re-offered tomorrow. The
    detail then carries ` arena_hold_back=all` and a warning is logged. The
    fallback reads `portfolios` only, through `trading`; if even that fails,
    the database is failing and so would the sweep, so it is not caught."""
    if not get_settings().arena_models_live:
        return {}, ""
    try:
        from paperbull.recommendations.arena.live_data import hold_backs

        sessions = await sessions_for(AssetClass.NSE_EQUITY, session)
        behind = await hold_backs(session, sessions)
    except Exception:
        log.warning(
            "corporate_actions_apply: could not read which model portfolios are behind; "
            "holding every active one back from every action",
            exc_info=True,
        )
        await session.rollback()
        models = await session.scalars(
            select(Portfolio.id).where(
                Portfolio.kind == PortfolioKind.MODEL, Portfolio.status == PortfolioStatus.ACTIVE
            )
        )
        behind = {p: HoldBack(first_unbooked=date.min, instruments=None) for p in models}
        await session.commit()
        return behind, " arena_hold_back=all"
    await session.commit()  # end the read before the sweep's own transactions
    return behind, ""


async def _eod_ingest(session: AsyncSession, deps: JobDeps, day: date) -> str:
    """`eod_ingest`, then the succession migration once `successions_live` is on (S-E).

    A switch is detectable only once the successor's first bar exists, which
    is tonight's ingest (`market_data/jobs.py`, I-2), so a holder moves the
    same evening rather than at tomorrow's 08:45. The ingest is committed
    first, so a migration fault can never cost the day's candles or turn the
    ingest red: it is logged and named in the detail, and the 08:45 job
    retries the migration. A predecessor still owed an unswept action waits
    for that job (`SwitchPlan.blocked`), so running here never reorders S-F.
    """
    detail = await eod_ingest(session, deps, day)
    if not get_settings().successions_live:
        return detail
    await session.commit()
    assert deps.redis is not None  # run_scheduled always supplies one
    try:
        run = await run_due_successions(session, deps.clock, redis=deps.redis)
    except Exception:
        await session.rollback()
        log.warning("eod_ingest: the succession migration failed", exc_info=True)
        return f"{detail} migrated=failed"
    return f"{detail} {run.detail()}"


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


async def _snapshot_portfolios(session: AsyncSession, deps: JobDeps, day: date) -> str:
    """Value every active portfolio at today's close (spec §4.5, §7).

    Scheduled at 18:45 IST (`snapshot-portfolios`, celery_app.py), after the
    ~18:30 bhavcopy lands -- `write_snapshot` (trading/snapshots.py) itself
    already refuses to write before the session's close instant (carried
    item C1), so this schedule is a margin, not the enforcement.

    Always today, never the `day` argument: `write_snapshot` reads cash and
    realised P&L as of *now*, so a snapshot requested for an earlier day
    would value holdings at that day's close but the ledger as it stands
    today -- a hybrid row that looks entirely plausible and is wrong
    (carried item C4). Deriving "today" from the clock here, the same way
    `fill_at_session_open` derives its own rather than trust a caller's
    date, is what keeps that day from ever being anything but real.

    **A holiday records `skipped`, not `succeeded`** -- `SkipJob`, the same
    idiom `eod_ingest` and `delivery_backfill` use for the identical case
    (`market_data/jobs.py`). Terminal, correctly: today will not become a
    trading day on a later tick. (The sweeps' own wrappers above still
    report a holiday as a success through `fill_at_session_open`'s `0`;
    that is M2b/M2c's to change, not this job's.)

    **A missing close is a *failure*, not a success.** This is the M2d
    whole-branch review's F2. A bhavcopy landing after 18:45 -- routine,
    and the whole reason the schedule waits until 18:45 at all -- leaves
    every open holding without a close for today, so `write_snapshot`
    honestly refuses and `snapshots=0/N` comes back. Recording that as
    `succeeded` made the status terminal, so the retry tick found nothing
    to do (`ran=False`) and that trading day had **no snapshot, ever**: a
    permanent hole in the equity curve, reported green. Raising instead
    follows the idiom the codebase already documents at
    `market_data/jobs.py:160` -- a plain exception records `failed`, which
    is not terminal, "so the next Beat tick retries instead of giving up
    forever".

    **But only a close that is actually coming makes it retryable.** This is
    the fix wave's own F2 one layer up (deferred note item 31): §4.5
    anticipates frozen holdings ("Suspended/delisted holdings: frozen,
    valued at last traded price, not sellable"), snapshots correctly refuse
    to value one at a stale price, and so a single portfolio holding a
    delisted instrument made this job fail **every evening forever** --
    three red ticks a night, repeating the next day. The retry then worked
    and the alarm did not: with the light permanently red, a genuinely late
    bhavcopy -- the case F2 exists to catch -- became invisible. So a
    missing close whose instrument has stopped trading
    (`trading/snapshots.py: unpriceable_instruments`, keyed on
    `last_traded_on` and `in_equity_master`) is skipped, logged and counted
    into the detail (`snapshots=1/2 unpriceable=1`) and the run is recorded
    `succeeded`; a missing close that is merely late still raises.

    **What is stored does not change.** That portfolio still gets no
    snapshot row, because a series carries no staleness label and a point
    drawn from a stale price is indistinguishable from a real one forever
    after. The only thing this decides is whether the evening is still owed.

    Three cases are distinguished rather than collapsed, because only one of
    them is retryable: **not a trading day** is terminal `skipped`;
    **nothing to do** (no active portfolios, or every refusal unpriceable)
    is `succeeded`; **a close that has not arrived yet** is the retryable
    one. Every earlier portfolio's commit survives the raise, and
    `write_snapshot` upserts on (portfolio_id, snapshot_date), so a retry
    fills only the gaps (§9.1). Raising needs a tick left to retry on, which
    is why `snapshot-portfolios` carries two retry entries in
    `celery_app.py` rather than the single 18:45 one it had: with one tick
    per trading date, a non-terminal status has nothing to retry on and the
    evening is lost just the same, red instead of green.

    Commits once per *portfolio*, never once for the whole run -- the same
    shape `fill_at_session_open` and `expire_due_orders` use, and for the
    same reason: one portfolio's failure must not cost every other
    portfolio its row. `write_snapshot` takes the portfolio row lock
    itself, and nothing in this loop takes any lock of its own around that
    call, so the global lock order (portfolio -> holding -> order, carried
    item C3) is never inverted here.
    """
    sessions = await sessions_for(AssetClass.NSE_EQUITY, session)
    today = deps.clock.now().astimezone(IST).date()
    if sessions.session_bounds(today) is None:
        raise SkipJob(f"{today} is not a trading session")

    portfolio_ids = list(
        await session.scalars(
            select(Portfolio.id).where(Portfolio.status == PortfolioStatus.ACTIVE)
        )
    )
    written = 0
    unpriceable = 0
    for portfolio_id in portfolio_ids:
        try:
            snapshot = await write_snapshot(
                session, deps.clock, portfolio_id=portfolio_id, day=today, sessions=sessions
            )
            if snapshot is None:
                # Only asked of a portfolio that got no row, and only to
                # decide whether the evening is still owed -- it never
                # changes what was (not) stored above.
                frozen = await unpriceable_holdings(
                    session, portfolio_id=portfolio_id, day=today, sessions=sessions
                )
            else:
                frozen = []
        except SQLAlchemyError:
            # A database fault on one portfolio must not cost every other
            # portfolio its snapshot. Safe to roll back here: every earlier
            # portfolio in this loop already committed above, so this only
            # ever discards the failing portfolio's own, never-committed
            # work -- the same reasoning `expire_due_orders` and
            # `fill_at_session_open` rely on for their own per-row guards.
            await session.rollback()
            log.warning(
                "snapshot_portfolios: portfolio %s's snapshot failed; "
                "skipping it rather than stopping the whole run",
                portfolio_id,
                exc_info=True,
            )
            # Deliberately not counted as unpriceable: a database fault is
            # exactly the kind of thing a retry fixes, so this portfolio
            # stays owed and keeps the run red.
            continue
        if snapshot is not None:
            written += 1
        elif frozen:
            unpriceable += 1
            log.info(
                "snapshot_portfolios: portfolio %s gets no snapshot for %s -- "
                "instruments %s have stopped trading, so their closes are never "
                "coming and there is nothing to retry",
                portfolio_id,
                today,
                frozen,
            )
        await session.commit()

    detail = f"snapshots={written}/{len(portfolio_ids)}"
    if unpriceable:
        detail = f"{detail} unpriceable={unpriceable}"
    if written + unpriceable < len(portfolio_ids):
        # Not `SkipJob`: that is terminal, and this day's snapshot is still
        # owed. `write_snapshot` logged which portfolio and which
        # instrument for each one.
        raise RuntimeError(
            f"{detail} -- a portfolio got no snapshot for {today}; "
            "retrying on the next tick rather than recording the evening as done"
        )
    return detail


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
    "corporate_actions_apply": _corporate_actions_apply,
    "instruments_sync": sync_instruments,
    "instrument_details_sync": sync_instrument_details,
    "eod_ingest": _eod_ingest,
    "delivery_backfill": delivery_backfill,
    "purge_sessions": _purge_sessions,
    "market_series_sync": sync_market_series,
    "market_flows_sync": sync_market_flows,
    "flow_gap_fill": flow_gap_fill,
    "global_cues_sync": sync_global_cues,
    "expire_orders": _expire_orders,
    "session_open_fills": _session_open_fills,
    "snapshot_portfolios": _snapshot_portfolios,
    "exit_date_triggers": _exit_date_triggers,
    "market_mood_sync": market_mood_sync,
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


@celery_app.task(name="paperbull.corporate_actions_apply")
def corporate_actions_apply_task() -> str:
    return _run("corporate_actions_apply")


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


@celery_app.task(name="paperbull.flow_gap_fill")
def flow_gap_fill_task() -> str:
    return _run("flow_gap_fill")


@celery_app.task(name="paperbull.global_cues_sync")
def global_cues_sync_task() -> str:
    return _run("global_cues_sync")


@celery_app.task(name="paperbull.expire_orders")
def expire_orders_task() -> str:
    return _run("expire_orders")


@celery_app.task(name="paperbull.session_open_fills")
def session_open_fills_task() -> str:
    return _run("session_open_fills")


@celery_app.task(name="paperbull.snapshot_portfolios")
def snapshot_portfolios_task() -> str:
    return _run("snapshot_portfolios")


@celery_app.task(name="paperbull.exit_date_triggers")
def exit_date_triggers_task() -> str:
    return _run("exit_date_triggers")


@celery_app.task(name="paperbull.market_mood_sync")
def market_mood_sync_task() -> str:
    return _run("market_mood_sync")


ARENA_BACKTEST_JOB = "arena_backtest_semiannual"
#: How long a `running` cycle blocks a second copy (T11-R4). The cycle took
#: about 26 minutes uncontended and 5 h 50 min contended (O2); the broker
#: redelivers an unacknowledged message after an hour (`task_acks_late`, the
#: Redis transport's default `visibility_timeout`). Twelve hours is twice
#: the worst run measured, and still well inside the half-year to the next.
ARENA_BACKTEST_STALE_AFTER = timedelta(hours=12)


async def _arena_backtest_semiannual(clock: Clock | None = None) -> str:
    """The backtest cycle's real (storing) run (M3e Task 5).

    **Claimed in `job_runs` under `arena_backtest_semiannual` and the IST
    date it fires on, through `run_job` (T11-R4, the whole-branch review's
    F4).** `celery_app` sets `task_acks_late=True` and the Redis transport
    redelivers a message still unacknowledged after its one-hour
    `visibility_timeout`; the cycle has run for 5 h 50 min, so without a
    claim a redelivered copy started beside the first on the worker's second
    slot, and the 08:45 sweep and 09:17 fills queued behind both. The
    redelivered copy now finds the first one's `running` row and returns.
    `run_job`'s two-hour stale window is too short for this job, so it
    passes `ARENA_BACKTEST_STALE_AFTER`. A copy that started and failed
    leaves a `failed` row a manual re-run reclaims; a succeeded one is not
    run twice on the same date. The call ignores the session `run_job`
    hands it: each entrant's simulation needs its own READ ONLY transaction
    and the writes a further one (`recommendations/arena/backtests.py`), so
    it runs on its own sessionmaker, as `_arena_models` does.
    `upsert_backtest`'s idempotence on `(strategy_code, window_kind,
    oos_start, oos_end)` remains the safety net under the claim.

    **Always runs, against the latest stored session -- it never checks
    whether `today` (the crontab's own fire date, Jan 2 or Jul 2) is
    itself a trading day (fix round F1, T5-R7).** The first version
    checked `CandleDaily.trade_date == today` at 06:00 IST, which a daily
    candle never satisfies that early (EOD ingest lands 18:30-23:00 IST),
    so the job skipped on *every* invocation, trading day or not -- it
    could never run at all. The fix is not "ask the calendar whether
    today is a session instead"; it is to stop asking the question.
    `latest_session(sm)` (`recommendations/arena/backtests.py`, shared with
    the CLI's own `--end` default) is simply "the most recent candle this
    database has", which on an ordinary trading day resolves to
    *yesterday's* close (today's has not landed yet) and on a Jan-2
    Saturday resolves to whatever session preceded the weekend -- in both
    cases, real, already-ingested data, which is exactly what a walk-
    forward refresh needs. **Cost:** on a holiday Jan 2 / Jul 2, the
    stored `oos_end`/`data_snapshot_date` is a few calendar days earlier
    than the literal trigger date, not that date itself; R-E's own
    "re-run every entrant to the latest session" already asks for the
    latest session, not for the trigger date's own (possibly nonexistent)
    bar, so this is the literal reading, not a compromise of it.

    **Gated by `arena_models_live`**: with it off this returns `ARENA_OFF`
    before touching `job_runs`. Scheduled by `arena-backtest-semiannual` in
    `BEAT_SCHEDULE` (06:00 IST, Jan 2 and Jul 2).
    """
    settings = get_settings()
    if not settings.arena_models_live:
        return ARENA_OFF
    from paperbull.recommendations.arena.backtests import latest_session, run_cycle

    clock = clock or SystemClock()
    engine = make_engine(settings.database_url)
    try:
        sm = make_sessionmaker(engine)

        async def call(_session: AsyncSession) -> str:
            end = await latest_session(sm)
            report = await run_cycle(
                sm, end=end, windows=("oos", "extended"), clock=clock, write=True
            )
            return (
                f"ran {len(report.outcomes)} backtests, skipped {len(report.skipped)}, "
                f"end={end.isoformat()}, wrote={report.wrote}"
            )

        day = clock.now().astimezone(IST).date()
        outcome = await run_job(
            sm, clock, ARENA_BACKTEST_JOB, day, call, stale_after=ARENA_BACKTEST_STALE_AFTER
        )
    finally:
        await engine.dispose()
    return f"{outcome.status}: {outcome.detail}"


@celery_app.task(name="paperbull.arena_backtest_semiannual")
def arena_backtest_semiannual_task() -> str:
    return asyncio.run(_arena_backtest_semiannual())


ARENA_MODELS_JOB = "arena_models"
ARENA_OFF = "skipped: arena_models_live off"


class ArenaNeedsReplay(RuntimeError):
    """A model portfolio stopped for good (T6-R5): a person must act (T6-R17).

    Its own class so the status page shows it in production, where a failed
    job's detail is reduced to the exception's class name."""


async def _arena_models(
    clock: Clock | None = None, *, entrants: "Sequence[EntrantSpec] | None" = None
) -> str:
    """The nightly model-portfolio runner (M3e Task 6, R-H/R-I), tracked in
    `job_runs` under `arena_models` and **the night it serves**
    (`serving_night`: today once today's session has closed, the previous
    trading day before; T6-R12, T6-R20). 23:50 on D and 07:15 on D+1 share
    the key for night D, so the 07:15 tick retries only a 23:50 tick that did
    not succeed, the next 23:50 tick is a new night (review I1), and an
    afternoon wake before D+1's close cannot use up night D+1 (N2).

    **Gated by `arena_models_live`** (default off): with it off this returns
    `ARENA_OFF` before touching `job_runs` or the database, so a later flip
    of the flag is not met by a terminal `skipped` row.

    **Not in `JOBS`.** `run_models` opens one transaction per (portfolio,
    session) on its own sessionmaker, so it cannot share the single session
    `run_scheduled` hands a job; it uses `run_job` directly (no Redis: model
    portfolios publish nothing, and no NSE client).

    A retryable stop, or the night's session past its close with no candles
    yet, raises `RuntimeError` (`failed`, not terminal). A non-retryable stop
    raises `ArenaNeedsReplay`, whose detail leads with `needs_replay=N`.
    """
    settings = get_settings()
    if not settings.arena_models_live:
        return ARENA_OFF
    from paperbull.recommendations.arena.runner import run_models, serving_night

    clock = clock or SystemClock()
    engine = make_engine(settings.database_url)
    try:
        sm = make_sessionmaker(engine)
        async with sm() as session:
            night = serving_night(clock.now(), await sessions_for(AssetClass.NSE_EQUITY, session))
            await session.rollback()

        async def call(_session: AsyncSession) -> str:
            report = await run_models(sm, clock, entrants=entrants)
            if report.needs_replay:
                raise ArenaNeedsReplay(report.detail())
            if report.stopped or report.awaiting is not None:
                raise RuntimeError(report.detail())
            return report.detail()

        outcome = await run_job(sm, clock, ARENA_MODELS_JOB, night, call)
    finally:
        await engine.dispose()
    return f"{outcome.status}: {outcome.detail}"


@celery_app.task(name="paperbull.arena_models")
def arena_models_task() -> str:
    return asyncio.run(_arena_models())


ARENA_CHAMPIONS_JOB = "arena_champions"


async def _arena_champions_monthly(clock: Clock | None = None) -> str:
    """§5.7's "monthly on live results" (M3e Task 7, R-E): re-evaluate every
    slot's champion with the latest live records and the latest stored
    backtests, `basis = 'live_monthly'`, appending one `strategy_champions`
    row per (horizon, ranking).

    **Gated by `arena_models_live`**, like every Arena job: with it off this
    returns `ARENA_OFF` before touching `job_runs`, and the champion is
    written only by the controller (`make arena-champions WRITE=1`) or a
    written backtest cycle. Before launch there are no live results, so a
    monthly evaluation could only restate the last one.

    Tracked in `job_runs` under `arena_champions` and the IST date, so a
    replayed tick (the wake-up herd) appends nothing twice; `run_job`
    commits the evaluation's rows (`evaluate` only flushes, T4-R1). The
    Arena module is imported here, not at load: it pulls in the backtester,
    which needs `vectorbt`, and the worker and beat start without it.
    """
    settings = get_settings()
    if not settings.arena_models_live:
        return ARENA_OFF
    from paperbull.recommendations.arena.champions import evaluate

    clock = clock or SystemClock()
    engine = make_engine(settings.database_url)
    try:
        sm = make_sessionmaker(engine)

        async def call(session: AsyncSession) -> str:
            rows = await evaluate(
                session, clock, basis="live_monthly", write=True, settings=settings
            )
            return " ".join(f"{r.horizon}/{r.ranking}={r.strategy_code or '-'}" for r in rows)

        day = clock.now().astimezone(IST).date()
        outcome = await run_job(sm, clock, ARENA_CHAMPIONS_JOB, day, call)
    finally:
        await engine.dispose()
    return f"{outcome.status}: {outcome.detail}"


@celery_app.task(name="paperbull.arena_champions_monthly")
def arena_champions_monthly_task() -> str:
    return asyncio.run(_arena_champions_monthly())
