"""The nightly model-portfolio runner (M3e Task 6, plan R-H and R-I).

Every enabled, non-benchmark entrant runs its own ₹10L model portfolio
through the paper-trading engine (§4.6, §5.7). This module is the first code
that writes orders and fills for a portfolio nobody clicked, so its shape
mirrors the backtester's `_Simulation.run` on purpose: a live figure and a
backtest figure must differ only by what the market did, never by how the
two books were kept.

**For each model portfolio and each unprocessed session D, in order, in one
transaction** (R-H):

1. **Fill** every pending signal signalled on an earlier session, at D's
   `candles_daily.open`: sells first, then buys, each ascending by
   `instrument_id` (`_net_day_orders`' order, so a rebalance's sales fund its
   purchases). Slippage is `research.costs.slipped_price` over the chain's
   20-day turnover fenced at D (the backtester's `_adtv_for`); the don't-chase
   test is the signal's own limit; charges are the engine's. Affordability is
   checked **before** the engine is called, so §5.6's `CASH` is a recorded
   decline rather than `execute_fill`'s overdraw exception. A fill goes
   through `fills.execute_fill` under the portfolio lock, with an `Order`
   built the way `triggers.fire_trigger` builds one -- **never
   `place_order`**, whose queue fills from minute bars that do not exist
   (plan Pre-flight 4). Every fill is `reconciled`.
2. **Signal**, when D starts a new rebalance bucket relative to the previous
   *processed* session (or is the portfolio's first session: the launch
   session is a rebalance day, R-G): `select(D, PointInTimeData(session, D,
   held=book))`, then `research.backtest.plan_rebalance` against equity at
   D's close **after** step 1. Each planned order becomes a pending
   `model_signals` row; each signal-time refusal a declined one. A declined
   signal never creates an `Order`.
3. **Snapshot**, with `write_snapshot(day=D)`: an upsert that supersedes the
   18:45 row, valued after D's fills.
4. Record an `arena_model_runs` row and commit.

**Catch-up is by construction** (R-I): each portfolio processes every
candle session after its last `arena_model_runs` row, up to the latest
session in `candles_daily`. The portfolio row is locked first and the run
marker re-read under that lock, so two concurrent runs (the wake-up herd)
book each session once. One portfolio's stop never stops another.

**Stops.** `RunnerStop(retryable=True)` leaves the session unprocessed for
the next tick: a due entrant with no mood (`research.pit.MoodUnavailable`,
T2-R9/R-C), a holding still on a superseded listing whose migration has not
run, an action going ex by D that the applier has not applied yet (T6-R11),
an open gapping beyond 20 % with no action on file (T6-R16).
`retryable=False` is a condition no retry can clear, such as a catch-up
across a corporate action the engine has already applied (T6-R5), or an
entrant bug (an exit triple, an index). Both are reported in `RunReport`;
the worker task turns any stop into a failed `job_runs` row.

The rulings this module makes are T6-R1 to T6-R19 in
`docs/superpowers/notes/2026-12-09-m3e-rulings.md`.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_FLOOR, ROUND_HALF_UP, Decimal

from sqlalchemy import ColumnElement, and_, exists, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.corporate_actions.models import CorporateAction
from paperbull.market_data.corporate_actions.parser import ActionKind
from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.instruments.successions import (
    active_successions,
    succession_out_of,
    successor_of,
)
from paperbull.market_data.sessions import AssetClass, MarketSessions, sessions_for
from paperbull.platform.clock import IST, Clock, SystemClock
from paperbull.platform.db import make_engine, make_sessionmaker
from paperbull.recommendations.arena.models import ModelSignal
from paperbull.recommendations.arena.registry import ENTRANTS, EntrantSpec
from paperbull.recommendations.arena.repository import (
    ModelSignalRow,
    amend_pending_signal,
    decline_signal,
    insert_signals,
    last_run_session,
    outstanding_signals,
    record_run,
    resolve_signal,
)
from paperbull.research.backtest import (
    DeclineReason,
    RebalancePlan,
    plan_rebalance,
    rebalance_bucket,
)
from paperbull.research.chains import average_turnover, chain_at
from paperbull.research.costs import slipped_price
from paperbull.research.numeric import MONEY_SCALE, PRICE_SCALE
from paperbull.research.pit import MoodUnavailable, PointInTimeData
from paperbull.research.strategy import Strategy, TargetPosition
from paperbull.trading.charge_repository import rates_for
from paperbull.trading.charges import ChargeRates, charge_breakdown
from paperbull.trading.enums import (
    DataQuality,
    OrderSide,
    OrderStatus,
    OrderType,
    PortfolioKind,
    PortfolioStatus,
    Validity,
)
from paperbull.trading.errors import OrderNotFillable
from paperbull.trading.fills import execute_fill
from paperbull.trading.holdings import holding_for
from paperbull.trading.ledger import balance
from paperbull.trading.models import CorporateActionApplication, Holding, Order, Portfolio
from paperbull.trading.snapshots import write_snapshot

log = logging.getLogger("paperbull.recommendations.arena.runner")

SessionFactory = Callable[[], AsyncSession]

_QTY_SCALE = Decimal("0.00000001")  # holdings.qty / model_signals.qty, NUMERIC(18,8)
_ONE = Decimal(1)
_NSE_OPEN = time(9, 15)
_FACTOR_KINDS = (ActionKind.SPLIT.value, ActionKind.BONUS.value)
_APPLIED_KINDS = (ActionKind.SPLIT.value, ActionKind.BONUS.value, ActionKind.DIVIDEND.value)
_REGULAR_OPEN = time(9, 15)
_REGULAR_CLOSE = time(15, 30)
#: NSE's widest price band: an open further than this from the reference,
#: with no corporate action recorded, is more likely an unrecorded split or
#: bonus than a market move (T6-R16).
GAP_LIMIT = Decimal("0.20")
#: Fill-time refusals beyond the backtester's six (T6-R15).
SUSPENDED = "suspended"
ENGINE_REFUSED = "engine_refused"


class RunnerStop(Exception):
    """Stops one portfolio at one session; the others carry on.

    `retryable` says whether a later tick can clear it (a mood row still to
    be scored, a migration still to run) or whether it needs a person.
    """

    def __init__(self, reason: str, *, retryable: bool) -> None:
        super().__init__(reason)
        self.reason = reason
        self.retryable = retryable


class GapStop(RunnerStop):
    """The M6 gap stop (T6-R16/T6-R22): retryable while young, escalated to
    `needs_replay` once it has held a portfolio for `GAP_ESCALATE_AFTER`
    further sessions, because a genuine gap never clears by itself."""


#: A gap stop older than this many later sessions needs a person (T6-R22).
GAP_ESCALATE_AFTER = 3


@dataclass(frozen=True)
class SessionRun:
    portfolio_id: int
    strategy_code: str
    session_date: date
    filled: int
    declined: int
    signalled: int
    snapshot: bool


@dataclass(frozen=True)
class StoppedPortfolio:
    portfolio_id: int
    strategy_code: str | None
    session_date: date | None
    reason: str
    retryable: bool


@dataclass(frozen=True)
class RunReport:
    processed: tuple[SessionRun, ...]
    stopped: tuple[StoppedPortfolio, ...]
    through: date | None
    #: A trading day past its close with no candles yet: retry later (R-I).
    awaiting: date | None

    @property
    def needs_retry(self) -> bool:
        return self.awaiting is not None or any(stop.retryable for stop in self.stopped)

    @property
    def needs_replay(self) -> tuple[StoppedPortfolio, ...]:
        """The stops no retry can clear (T6-R5): a person must act (T6-R17)."""
        return tuple(stop for stop in self.stopped if not stop.retryable)

    def detail(self) -> str:
        """One line for `job_runs`. A `needs_replay=N` token and those stops
        come first, so `MAX_DETAIL` truncation can never hide them and the
        status page can flag them in production (T6-R17)."""
        parts: list[str] = []
        if self.needs_replay:
            parts.append(f"needs_replay={len(self.needs_replay)}")
        parts += [
            f"sessions={len(self.processed)}",
            f"through={self.through.isoformat() if self.through else None}",
        ]
        if self.awaiting is not None:
            parts.append(f"awaiting_candles={self.awaiting.isoformat()}")
        ordered = sorted(self.stopped, key=lambda stop: stop.retryable)
        for stop in ordered:
            kind = "retry" if stop.retryable else "STOP"
            reason = stop.reason if len(stop.reason) <= 240 else stop.reason[:237] + "..."
            parts.append(f"{kind}[{stop.strategy_code}@{stop.session_date}]: {reason}")
        return " ".join(parts)


def serving_night(now: datetime, calendar: MarketSessions) -> date:
    """The trading night a tick serves (T6-R12, re-review N2, T6-R20).

    Today, once today's session has closed; before that, the previous
    trading day. 23:50 on D and 07:15 on D+1 therefore share night D's
    `job_runs` key, and an afternoon wake on D+1 (before D+1's close) keys
    night D too, so it can never use up night D+1's key with a run that
    found nothing to book. A trading day the calendar does not time
    (Muhurat) closes at the regular 15:30 for this purpose."""
    local = now.astimezone(IST)
    today = local.date()
    if calendar.is_trading_day(today):
        bounds = calendar.session_bounds(today)
        close = (
            bounds[1]
            if bounds is not None
            else datetime.combine(today, _REGULAR_CLOSE, tzinfo=IST).astimezone(UTC)
        )
        if now >= close:
            return today
    return calendar.previous_trading_day(today)


class _CandleSessions:
    """The calendar, but every date with candles is a session (M5, T6-R18).

    The runner books the backtester's calendar: the dates with candles. A
    special session the calendar announced without timings (2026-11-08,
    Muhurat) would otherwise get no snapshot, and a fill no instant. Such a
    day gets the regular 09:15-15:30 bounds; the runner only books it once its
    bhavcopy exists, well after any real close.
    """

    def __init__(self, inner: MarketSessions) -> None:
        self._inner = inner

    @property
    def asset_class(self) -> str:
        return self._inner.asset_class

    def is_open(self, at: datetime) -> bool:
        return self._inner.is_open(at)

    def is_trading_day(self, day: date) -> bool:
        return self._inner.is_trading_day(day)

    def session_bounds(self, day: date) -> tuple[datetime, datetime] | None:
        bounds = self._inner.session_bounds(day)
        if bounds is not None:
            return bounds
        return (
            datetime.combine(day, _REGULAR_OPEN, tzinfo=IST).astimezone(UTC),
            datetime.combine(day, _REGULAR_CLOSE, tzinfo=IST).astimezone(UTC),
        )

    def previous_trading_day(self, before: date) -> date:
        return self._inner.previous_trading_day(before)

    def next_session_close(self, at: datetime) -> datetime:
        return self._inner.next_session_close(at)


class _FillClock:
    """The fill session's opening instant, IST (T6-R1).

    A model fill is deemed to happen at the session open it is priced at,
    whenever the runner books it. Two engine rules read the fill's clock:
    `dp_charge_applies` charges DP once per scrip per *IST date of the
    clock*, and the corporate-action applier's ex-date fence
    (`_opened_after_the_ex_date`) dates a position by `filled_at`. A 07:15
    catch-up stamped with the wall clock would date a fill at D's open on
    D+1, so a split going ex on D+1 would skip it.
    """

    __slots__ = ("_at",)

    def __init__(self, at: datetime) -> None:
        self._at = at

    def now(self) -> datetime:
        return self._at


def _fill_instant(day: date, sessions: MarketSessions) -> datetime:
    bounds = sessions.session_bounds(day)
    if bounds is not None:
        return bounds[0]
    return datetime.combine(day, _NSE_OPEN, tzinfo=IST).astimezone(UTC)


def _next_session(day: date, sessions: MarketSessions) -> date:
    """The calendar's next trading day: `fill_date`'s guess at signal time.

    The fill itself happens at the next *processed* session (T6-R3).
    """
    candidate = day + timedelta(days=1)
    for _ in range(30):
        if sessions.is_trading_day(candidate):
            return candidate
        candidate += timedelta(days=1)
    return day + timedelta(days=1)


# ------------------------------------------------------------- the reads --


async def latest_equity_session(session: AsyncSession) -> date | None:
    """The most recent `candles_daily.trade_date` (R-I: "the latest session
    with equity candles"). One aggregate on the hypertable, no literal list."""
    found: date | None = await session.scalar(select(func.max(CandleDaily.trade_date)))
    return found


async def _next_candle_session(session: AsyncSession, *, after: date, through: date) -> date | None:
    """The first date with any daily candle in `(after, through]`: the
    backtester's calendar (Ruling 4). Bounded by date on both sides."""
    found: date | None = await session.scalar(
        select(func.min(CandleDaily.trade_date)).where(
            CandleDaily.trade_date > after, CandleDaily.trade_date <= through
        )
    )
    return found


async def listing_on(session: AsyncSession, instrument_id: int, day: date) -> int:
    """The listing trading on `day` as the company `instrument_id` is a
    listing of: `successor_of` followed while each step is effective by `day`
    (T1-R1). A holding the engine has not yet migrated is named by its
    successor, as the backtester's book names it."""
    current = instrument_id
    seen = {current}
    while True:
        nxt = await successor_of(session, current, on=day)
        if nxt is None:
            return current
        if nxt in seen:
            raise RuntimeError(f"instrument_successions has a cycle through {nxt}")
        seen.add(nxt)
        current = nxt


async def _in_listing_shares(
    session: AsyncSession, instrument_id: int, qty: Decimal, day: date
) -> Decimal:
    """`qty` of `instrument_id`, in the shares of its listing on `day`:
    divided by each succession's own factor, as a migration divides it."""
    current = instrument_id
    while True:
        nxt = await successor_of(session, current, on=day)
        if nxt is None:
            return qty
        link = await succession_out_of(session, current)
        if link is not None and link.price_factor is not None:
            qty = (qty / link.price_factor).quantize(_QTY_SCALE, rounding=ROUND_HALF_UP)
        current = nxt


async def _close_on_or_before(data: PointInTimeData, instrument_id: int) -> Decimal | None:
    bars = await data.candles(instrument_id, 1)
    return bars[-1].close if bars else None


async def _close_on(data: PointInTimeData, instrument_id: int) -> Decimal | None:
    bars = await data.candles(instrument_id, 1)
    if bars and bars[-1].trade_date == data.as_of:
        return bars[-1].close
    return None


async def _open_holdings(session: AsyncSession, portfolio_id: int) -> list[Holding]:
    return list(
        await session.scalars(
            select(Holding)
            .where(Holding.portfolio_id == portfolio_id, Holding.qty > 0)
            .order_by(Holding.instrument_id)
        )
    )


async def book_and_equity(
    session: AsyncSession, portfolio_id: int, day: date
) -> tuple[dict[int, Decimal], Decimal]:
    """The book `select` and the planner see, and equity at `day`'s close.

    The book names each open holding by its listing on `day` (T1-R1), in
    that listing's shares. Equity is derived cash plus every holding marked
    at its latest close at or before `day`, adjusted as of `day`, quantized
    like the backtester's `_equity` (to the paisa, `ROUND_HALF_UP`).
    """
    data = PointInTimeData(session, day)
    cash = await balance(session, portfolio_id)
    total = cash
    book: dict[int, Decimal] = {}
    for holding in await _open_holdings(session, portfolio_id):
        listing = await listing_on(session, holding.instrument_id, day)
        qty = holding.qty
        if listing != holding.instrument_id:
            qty = await _in_listing_shares(session, holding.instrument_id, qty, day)
        # Valued in the book's own units: the listing's shares at the
        # listing's (stitched, adjusted-at-`day`) close.
        close = await _close_on_or_before(data, listing)
        if close is not None:
            total += qty * close
        book[listing] = book.get(listing, Decimal(0)) + qty
    return book, total.quantize(MONEY_SCALE, rounding=ROUND_HALF_UP)


# -------------------------------------------------------------- signals --


def refuse_exit_triple(targets: Sequence[TargetPosition]) -> None:
    """R-H: a model portfolio carries no exit plan until M4. Checked on
    `select`'s output, before the planner, which drops the triple on a
    top-up, a trim and every decline (T1-R3, Task 1 review F1)."""
    for target in targets:
        if target.target is not None or target.stop is not None or target.exit_date is not None:
            raise ValueError(
                f"TargetPosition for instrument {target.instrument_id} carries an exit "
                f"plan (target={target.target}, stop={target.stop}, "
                f"exit_date={target.exit_date}): a model portfolio refuses it (R-H; "
                f"live exit plans for model portfolios belong to M4)"
            )


async def plan_signal(
    session: AsyncSession,
    strategy: Strategy,
    *,
    day: date,
    book: Mapping[int, Decimal],
    equity: Decimal,
) -> tuple[list[TargetPosition], RebalancePlan]:
    """`select` on `day` with the book, then the shared planner. Pure reads.

    Raises `MoodUnavailable` from a mood-reading entrant, and `ValueError`
    for an exit triple, an index or two listings of one company.
    """
    data = PointInTimeData(session, day, held=frozenset(book))
    targets = list(await strategy.select(data.as_of, data))
    refuse_exit_triple(targets)
    named: dict[int, int] = {}
    mapped: list[TargetPosition] = []
    for target in targets:
        instrument = await session.get(Instrument, target.instrument_id)
        if instrument is not None and instrument.asset_class == AssetClass.NSE_INDEX:
            raise ValueError(
                f"{instrument.symbol} cannot be held: it is an index (a strategy may read "
                f"an index series but must not emit a TargetPosition naming one)"
            )
        listing = await data.current_listing(target.instrument_id)
        if named.setdefault(listing, target.instrument_id) != target.instrument_id:
            raise ValueError(
                f"instruments {named[listing]} and {target.instrument_id} are listings of "
                f"one company (both trade as {listing} on {day}): name it once"
            )
        mapped.append(replace(target, instrument_id=listing))
    closes = {
        target.instrument_id: await _close_on(data, target.instrument_id) for target in mapped
    }
    plan = plan_rebalance(day=day, targets=mapped, held=dict(book), closes=closes, equity=equity)
    return mapped, plan


def _signal_rows(
    portfolio_id: int,
    day: date,
    fill_date: date,
    targets: Sequence[TargetPosition],
    plan: RebalancePlan,
) -> list[ModelSignalRow]:
    """One row per planned order (pending) and per signal-time refusal
    (declined). **A `BELOW_ONE_SHARE` refusal of a held name is carried by
    its own liquidating RESIZE sell** (T6-R4): the unique key admits one row
    per instrument per signal date, and a `resize` sell with
    `whole_position` is exactly that refusal's other half."""
    weights = {target.instrument_id: target.weight for target in targets}
    ordered = {order.instrument_id for order in plan.orders}
    rows = [
        ModelSignalRow(
            portfolio_id=portfolio_id,
            signal_date=day,
            fill_date=fill_date,
            instrument_id=order.instrument_id,
            side=order.side,
            qty=order.qty,
            whole_position=order.whole_position,
            reason=order.reason,
            status="pending",
            weight=weights.get(order.instrument_id),
            reference_close=order.reference_close,
            dont_chase_limit=order.limit,
        )
        for order in plan.orders
    ]
    rows.extend(
        ModelSignalRow(
            portfolio_id=portfolio_id,
            signal_date=day,
            fill_date=fill_date,
            instrument_id=decline.instrument_id,
            side=OrderSide.BUY,
            qty=decline.qty,
            whole_position=False,
            reason=decline.reason,
            status="declined",
            weight=weights.get(decline.instrument_id),
            decline_reason=decline.reason,
            held_at_decline=decline.held,
        )
        for decline in plan.declines
        if decline.instrument_id not in ordered
    )
    return rows


# ---------------------------------------------------------------- fills --


@dataclass(frozen=True)
class _Carried:
    instrument_id: int
    qty: Decimal | None
    reference_close: Decimal | None
    limit: Decimal | None


def _scale_qty(qty: Decimal | None, factor: Decimal, *, whole: bool) -> Decimal | None:
    if qty is None:
        return None
    scaled = qty / factor
    if whole:
        return scaled.quantize(_QTY_SCALE, rounding=ROUND_HALF_UP)
    # A fixed quantity buys or trims whole shares; never round one up (T6-R6).
    return scaled.to_integral_value(rounding=ROUND_FLOOR)


def _scale_price(price: Decimal | None, factor: Decimal, rounding: str) -> Decimal | None:
    return None if price is None else (price * factor).quantize(PRICE_SCALE, rounding=rounding)


async def carry_signal(session: AsyncSession, signal: ModelSignal, day: date) -> _Carried:
    """R-H between signal and fill: re-point across a succession effective in
    `(signal_date, day]`, then rescale by every split or bonus going ex in
    the same window -- quantity divided by the factor, prices multiplied by it (`price_factor` is
    the reciprocal of §3.4's ratio). The limit is rounded down, so a rescale
    never loosens §5.5's cap."""
    instrument_id = signal.instrument_id
    qty, reference, limit = signal.qty, signal.reference_close, signal.dont_chase_limit
    whole = signal.whole_position
    while True:
        nxt = await successor_of(session, instrument_id, on=day)
        if nxt is None:
            break
        link = await succession_out_of(session, instrument_id)
        if link is not None and link.effective_date <= signal.signal_date:
            break  # effective by the signal: the planner already named the successor
        if link is not None and link.price_factor is not None:
            qty = _scale_qty(qty, link.price_factor, whole=whole)
            reference = _scale_price(reference, link.price_factor, ROUND_HALF_UP)
            limit = _scale_price(limit, link.price_factor, ROUND_FLOOR)
        instrument_id = nxt
    factors = (
        await session.scalars(
            select(CorporateAction.price_factor).where(
                CorporateAction.instrument_id == instrument_id,
                CorporateAction.kind.in_(_FACTOR_KINDS),
                CorporateAction.price_factor.is_not(None),
                CorporateAction.ex_date > signal.signal_date,
                CorporateAction.ex_date <= day,
            )
        )
    ).all()
    for factor in factors:
        if factor is None:
            continue
        qty = _scale_qty(qty, factor, whole=whole)
        reference = _scale_price(reference, factor, ROUND_HALF_UP)
        limit = _scale_price(limit, factor, ROUND_FLOOR)
    return _Carried(instrument_id, qty, reference, limit)


async def _awaits_migration(
    session: AsyncSession, portfolio_id: int, instrument_id: int, day: date
) -> bool:
    """Whether the portfolio still holds a predecessor listing of `instrument_id`
    that the engine has not migrated yet (T1-R1's catch-up case)."""
    for holding in await _open_holdings(session, portfolio_id):
        if holding.instrument_id != instrument_id and (
            await listing_on(session, holding.instrument_id, day) == instrument_id
        ):
            return True
    return False


async def _bar_on(session: AsyncSession, instrument_id: int, day: date) -> CandleDaily | None:
    bar: CandleDaily | None = await session.scalar(
        select(CandleDaily).where(
            CandleDaily.instrument_id == instrument_id, CandleDaily.trade_date == day
        )
    )
    return bar


async def _reference_before(session: AsyncSession, instrument_id: int, day: date) -> Decimal | None:
    """A removal's reference for the gap test (M6): the instrument's last raw
    close before `day`, scaled by every split or bonus recorded with an
    ex-date after it and on or before `day`. `None` when it has no earlier
    bar (a listing's first session), and then there is nothing to compare."""
    row = (
        await session.execute(
            select(CandleDaily.trade_date, CandleDaily.close)
            .where(CandleDaily.instrument_id == instrument_id, CandleDaily.trade_date < day)
            .order_by(CandleDaily.trade_date.desc())
            .limit(1)
        )
    ).first()
    if row is None:
        return None
    last_day, close = row
    for factor in (
        await session.scalars(
            select(CorporateAction.price_factor).where(
                CorporateAction.instrument_id == instrument_id,
                CorporateAction.kind.in_(_FACTOR_KINDS),
                CorporateAction.price_factor.is_not(None),
                CorporateAction.ex_date > last_day,
                CorporateAction.ex_date <= day,
            )
        )
    ).all():
        if factor is not None:
            close = close * factor
    result: Decimal = close
    return result


async def _adtv(session: AsyncSession, instrument_id: int, day: date) -> Decimal | None:
    chain = await chain_at(session, instrument_id, day)
    return await average_turnover(session, [link.instrument_id for link in chain], day)


@dataclass
class _FillTally:
    filled: int = 0
    declined: int = 0


async def fill_session(
    session: AsyncSession,
    clock: Clock,
    *,
    portfolio_id: int,
    day: date,
    rates: ChargeRates,
    fill_clock: Clock,
) -> _FillTally:
    """R-H step 1. The caller holds the portfolio lock."""
    tally = _FillTally()
    carried: list[tuple[ModelSignal, _Carried]] = []
    for signal in await outstanding_signals(session, portfolio_id, before=day):
        moved = await carry_signal(session, signal, day)
        if (
            moved.instrument_id != signal.instrument_id
            or moved.qty != signal.qty
            or moved.limit != signal.dont_chase_limit
            or moved.reference_close != signal.reference_close
        ):
            await amend_pending_signal(
                session,
                signal,
                instrument_id=moved.instrument_id,
                qty=moved.qty,
                reference_close=moved.reference_close,
                dont_chase_limit=moved.limit,
            )
        carried.append((signal, moved))
    # Sells, then buys; within a side ascending `instrument_id` (R-H).
    carried.sort(key=lambda pair: (pair[0].side != OrderSide.SELL, pair[1].instrument_id))
    resolved_at = clock.now()
    for signal, moved in carried:
        instrument_id = moved.instrument_id
        holding = await holding_for(session, portfolio_id=portfolio_id, instrument_id=instrument_id)
        held = holding.qty if holding is not None else Decimal(0)
        qty = held if signal.whole_position else moved.qty
        if qty is None:
            raise RuntimeError(f"model signal {signal.id} has no quantity and is not whole")
        if signal.side == OrderSide.SELL and (held == 0 or qty > held):
            if await _awaits_migration(session, portfolio_id, instrument_id, day):
                raise RunnerStop(
                    f"instrument {instrument_id}: the holding is still on a superseded "
                    f"listing; waiting for the engine's migration",
                    retryable=True,
                )
            raise RuntimeError(
                f"model signal {signal.id} sells {qty} of instrument {instrument_id} "
                f"but {held} is held"
            )
        bar = await _bar_on(session, instrument_id, day)
        if bar is None:
            await decline_signal(
                session,
                signal.id,
                reason=DeclineReason.NO_FILL_BAR,
                held=held,
                qty=qty,
                fill_date=day,
                resolved_at=resolved_at,
            )
            tally.declined += 1
            continue
        reference = moved.reference_close or await _reference_before(session, instrument_id, day)
        if reference is not None and reference > 0 and bar.open / reference - 1 < -GAP_LIMIT:
            # Down only (re-review N1, T6-R22): a split or bonus only ever
            # moves the price down, and the don't-chase limit already
            # declines an up-gapped buy.
            raise GapStop(
                f"instrument {instrument_id} opens at {bar.open} on {day} against a "
                f"reference of {reference}: down beyond the 20 % band with no corporate "
                f"action recorded -- possible unrecorded action; file the action, or "
                f"decline the signal by hand (README runbook)",
                retryable=True,
            )
        if signal.side == OrderSide.BUY and moved.limit is not None and bar.open > moved.limit:
            await decline_signal(
                session,
                signal.id,
                reason=DeclineReason.DONT_CHASE,
                held=held,
                qty=qty,
                fill_date=day,
                resolved_at=resolved_at,
                reference_open=bar.open,
            )
            tally.declined += 1
            continue
        instrument = await session.get(Instrument, instrument_id)
        if instrument is not None and instrument.is_suspended:
            # `execute_fill` would refuse it; a §5.6 decline, not a stop (M4).
            await decline_signal(
                session,
                signal.id,
                reason=SUSPENDED,
                held=held,
                qty=qty,
                fill_date=day,
                resolved_at=resolved_at,
                reference_open=bar.open,
            )
            tally.declined += 1
            continue
        price = slipped_price(
            side=signal.side,
            reference=bar.open,
            qty=qty,
            adtv=await _adtv(session, instrument_id, day),
            tick=instrument.tick_size_rupees if instrument is not None else None,
        )
        if signal.side == OrderSide.BUY:
            turnover = (qty * price.quantize(PRICE_SCALE, rounding=ROUND_HALF_UP)).quantize(
                MONEY_SCALE, rounding=ROUND_HALF_UP
            )
            charges = charge_breakdown(
                side=OrderSide.BUY, turnover=turnover, rates=rates, dp_applies=False
            )
            if turnover + charges.total > await balance(session, portfolio_id):
                # §5.6, checked here so it is a recorded decline, never
                # `execute_fill`'s overdraw exception.
                await decline_signal(
                    session,
                    signal.id,
                    reason=DeclineReason.CASH,
                    held=held,
                    qty=qty,
                    fill_date=day,
                    resolved_at=resolved_at,
                    reference_open=bar.open,
                )
                tally.declined += 1
                continue
        try:
            async with session.begin_nested():
                order = Order(
                    portfolio_id=portfolio_id,
                    instrument_id=instrument_id,
                    side=signal.side,
                    type=OrderType.MARKET,
                    qty=qty,
                    limit_price=None,
                    validity=Validity.DAY,
                    status=OrderStatus.PENDING,
                    placed_at=fill_clock.now(),
                )
                session.add(order)
                await session.flush()
                await execute_fill(
                    session,
                    fill_clock,
                    order=order,
                    price=price,
                    data_quality=DataQuality.RECONCILED,
                    rates=rates,
                )
        except OrderNotFillable as refused:
            # Any other engine refusal (a sell whose charges overdraw, an
            # index) is a recorded decline too, never a portfolio stop (M4).
            log.warning("arena runner: signal %s refused by the engine: %s", signal.id, refused)
            await decline_signal(
                session,
                signal.id,
                reason=ENGINE_REFUSED,
                held=held,
                qty=qty,
                fill_date=day,
                resolved_at=resolved_at,
                reference_open=bar.open,
            )
            tally.declined += 1
            continue
        await resolve_signal(
            session,
            signal.id,
            order_id=order.id,
            resolved_at=resolved_at,
            reference_open=bar.open,
            fill_date=day,
        )
        tally.filled += 1
    return tally


# -------------------------------------------------------------- guards --


async def _touched(
    session: AsyncSession, portfolio_id: int, day: date
) -> tuple[set[int], set[int]]:
    """(held, traded): the listings this portfolio holds, and the listings
    `day`'s fills will trade -- every outstanding signal's own instrument and
    the listing it would be re-pointed to on `day`."""
    held = {holding.instrument_id for holding in await _open_holdings(session, portfolio_id)}
    traded: set[int] = set()
    for signal in await outstanding_signals(session, portfolio_id, before=day):
        traded.add(signal.instrument_id)
        traded.add(await listing_on(session, signal.instrument_id, day))
    return held, traded


def _applied_here(portfolio_id: int) -> ColumnElement[bool]:
    """The applier has processed the action: globally (`applied_at`), or for
    this portfolio (its own `corporate_action_applications` row), which a
    partial sweep leaves behind with `applied_at` still NULL (C1)."""
    return or_(
        CorporateAction.applied_at.is_not(None),
        exists().where(
            CorporateActionApplication.corporate_action_id == CorporateAction.id,
            CorporateActionApplication.portfolio_id == portfolio_id,
        ),
    )


async def _wait_for_the_applier(
    session: AsyncSession, portfolio_id: int, day: date, *, after: date
) -> None:
    """C1(a), T6-R11. Session D is booked only once every split, bonus and
    dividend going ex in `(after, D]` on a name held or about to be traded has
    been applied. The applier dates a holding at the ex-date boundary and
    scales whatever is held when it runs, so a top-up booked on its ex-date
    before the split is applied would be scaled a second time (the review's
    measured 48,635 shares for 29,235). Retryable: the 08:45 job applies it,
    and the next tick books D."""
    held, traded = await _touched(session, portfolio_id, day)
    touched = held | traded
    if not touched:
        return
    due = (
        await session.execute(
            select(CorporateAction.instrument_id, CorporateAction.kind, CorporateAction.ex_date)
            .where(
                CorporateAction.instrument_id.in_(sorted(touched)),
                CorporateAction.kind.in_(_APPLIED_KINDS),
                CorporateAction.ex_date > after,
                CorporateAction.ex_date <= day,
                ~_applied_here(portfolio_id),
            )
            .order_by(CorporateAction.ex_date, CorporateAction.id)
            .limit(1)
        )
    ).first()
    if due is not None:
        raise RunnerStop(
            f"waiting for the applier: a {due[1]} on instrument {due[0]} goes ex "
            f"{due[2]} and is not applied yet; {day} is booked after it is",
            retryable=True,
        )


async def _refuse_a_catch_up_across_applied_actions(
    session: AsyncSession, portfolio_id: int, day: date
) -> None:
    """T6-R5, narrowed by the fix round (T6-R13). Booking session D is honest
    only while nothing the engine does later than D has already reached this
    portfolio's instruments:

    - a split or bonus going ex after D, already applied (globally or to this
      portfolio), on a name held or traded on D: D's fills and the holding
      would be in two share bases;
    - a dividend going ex after D, already applied, on a name **D's fills
      trade**: the credit was computed on a holding D would have changed. A
      dividend on a name D only holds just lands in D's cash a few sessions
      early, which is not worth a permanent stop (review I3.3);
    - a holding already on a successor whose switch is after D.

    No retry clears these, so the stop is non-retryable and reported as
    `needs_replay` (T6-R17; the runbook is in the README)."""
    held, traded = await _touched(session, portfolio_id, day)
    touched = held | traded
    if touched:
        applied = (
            await session.execute(
                select(CorporateAction.instrument_id, CorporateAction.kind, CorporateAction.ex_date)
                .where(
                    or_(
                        and_(
                            CorporateAction.instrument_id.in_(sorted(touched)),
                            CorporateAction.kind.in_(_FACTOR_KINDS),
                        ),
                        and_(
                            CorporateAction.instrument_id.in_(sorted(traded)),
                            CorporateAction.kind == ActionKind.DIVIDEND.value,
                        ),
                    ),
                    CorporateAction.ex_date > day,
                    _applied_here(portfolio_id),
                )
                .limit(1)
            )
        ).first()
        if applied is not None:
            raise RunnerStop(
                f"catch-up of {day} crosses a {applied[1]} on instrument {applied[0]} "
                f"(ex {applied[2]}) the engine has already applied; this session needs a "
                f"manual replay",
                retryable=False,
            )
    for link in await active_successions(session):
        if link.effective_date > day and link.successor_id in held:
            raise RunnerStop(
                f"catch-up of {day} crosses the succession {link.predecessor_id} -> "
                f"{link.successor_id} effective {link.effective_date}; this session needs "
                f"a manual replay",
                retryable=False,
            )


# ------------------------------------------------------------ a session --


def _refuse_to_skip_a_session(sessions: MarketSessions, *, after: date, day: date) -> None:
    """Re-review N3, T6-R21: the next date with candles is `day`, so every
    date strictly between `after` and `day` has none. If the calendar says
    one of them was a trading session, its bhavcopy is late (`eod_ingest`
    does not catch up a missed day): wait for it, retryably. Booking `day`
    would skip that session for good, and the live record would lack a day
    the backtest has."""
    probe = after + timedelta(days=1)
    while probe < day:
        if sessions.is_trading_day(probe):
            raise RunnerStop(
                f"waiting for candles: {probe} is a calendar trading session with no "
                f"candles, before {day}; it is booked first once backfilled",
                retryable=True,
            )
        probe += timedelta(days=1)


async def first_unbooked_sessions(
    session: AsyncSession, sessions: MarketSessions
) -> dict[int, date]:
    """Each active model portfolio's first calendar trading session not yet
    booked: the day after its last `arena_model_runs` session (or its launch
    date), stepped to a trading day. The 08:45 sweep holds a portfolio back
    from an action going ex after that session (T6-R21), so a late bhavcopy
    can never leave it behind an applied action."""
    found: dict[int, date] = {}
    for portfolio in await session.scalars(
        select(Portfolio).where(
            Portfolio.kind == PortfolioKind.MODEL, Portfolio.status == PortfolioStatus.ACTIVE
        )
    ):
        previous = await last_run_session(session, portfolio.id)
        probe = (previous + timedelta(days=1)) if previous is not None else _launch_date(portfolio)
        for _ in range(30):
            if sessions.is_trading_day(probe):
                break
            probe += timedelta(days=1)
        found[portfolio.id] = probe
    return found


def _launch_date(portfolio: Portfolio) -> date:
    return portfolio.created_at.astimezone(IST).date()


async def run_next_session(
    session: AsyncSession,
    clock: Clock,
    *,
    portfolio_id: int,
    strategy: Strategy,
    through: date,
    sessions: MarketSessions,
) -> SessionRun | None:
    """Process one portfolio's next unprocessed session up to `through`, in
    the caller's transaction (which the caller commits). `None` when there is
    nothing left to process."""
    portfolio = await session.scalar(
        select(Portfolio).where(Portfolio.id == portfolio_id).with_for_update()
    )
    if portfolio is None or portfolio.status != PortfolioStatus.ACTIVE:
        return None
    # Re-read under the lock: a concurrent run may have booked it (R-I).
    previous = await last_run_session(session, portfolio_id)
    after = previous if previous is not None else _launch_date(portfolio) - timedelta(days=1)
    day = await _next_candle_session(session, after=after, through=through)
    if day is None:
        return None
    _refuse_to_skip_a_session(sessions, after=after, day=day)
    await _wait_for_the_applier(session, portfolio_id, day, after=after)
    await _refuse_a_catch_up_across_applied_actions(session, portfolio_id, day)

    rates = await rates_for(session, day)
    try:
        tally = await fill_session(
            session,
            clock,
            portfolio_id=portfolio_id,
            day=day,
            rates=rates,
            fill_clock=_FillClock(_fill_instant(day, sessions)),
        )
    except GapStop as stop:
        later = await session.scalar(
            select(func.count(func.distinct(CandleDaily.trade_date))).where(
                CandleDaily.trade_date > day, CandleDaily.trade_date <= through
            )
        )
        if (later or 0) >= GAP_ESCALATE_AFTER:
            raise RunnerStop(
                f"{stop.reason}; still unresolved after {later} later sessions",
                retryable=False,
            ) from stop
        raise

    signalled = 0
    declined = tally.declined
    # A rebalance day is a bucket change from the previous *processed*
    # session; the launch session always is one (R-G).
    if previous is None or rebalance_bucket(day, strategy.rebalance) != rebalance_bucket(
        previous, strategy.rebalance
    ):
        book, equity = await book_and_equity(session, portfolio_id, day)
        try:
            targets, plan = await plan_signal(session, strategy, day=day, book=book, equity=equity)
        except MoodUnavailable as exc:
            raise RunnerStop(f"no scored mood for {day}: {exc}", retryable=True) from exc
        rows = _signal_rows(portfolio_id, day, _next_session(day, sessions), targets, plan)
        await insert_signals(session, rows, clock=clock)
        signalled = sum(1 for row in rows if row.status == "pending")
        declined += len(rows) - signalled

    snapshot = await write_snapshot(
        session, clock, portfolio_id=portfolio_id, day=day, sessions=sessions
    )
    await record_run(
        session,
        portfolio_id,
        day,
        filled=tally.filled,
        declined=declined,
        signalled=signalled,
        snapshot=snapshot is not None,
        completed_at=clock.now(),
    )
    return SessionRun(
        portfolio_id=portfolio_id,
        strategy_code=strategy.code,
        session_date=day,
        filled=tally.filled,
        declined=declined,
        signalled=signalled,
        snapshot=snapshot is not None,
    )


async def run_models(
    session_factory: SessionFactory,
    clock: Clock,
    *,
    through: date | None = None,
    entrants: Sequence[EntrantSpec] | None = None,
) -> RunReport:
    """R-H/R-I: every active model portfolio, every unprocessed session up to
    `through` (default: the latest session with candles), one transaction
    per (portfolio, session).

    `awaiting` is judged against the night this tick serves
    (`serving_night`, T6-R12): a 07:15 tick that still finds no candles for
    the previous evening's session reports it, so the job fails retryably
    rather than recording a success with the night unbooked."""
    async with session_factory() as session:
        latest = await latest_equity_session(session)
        calendar = await sessions_for(AssetClass.NSE_EQUITY, session)
        sessions = _CandleSessions(calendar)
        portfolios = [
            (row.id, row.strategy_code)
            for row in await session.scalars(
                select(Portfolio)
                .where(
                    Portfolio.kind == PortfolioKind.MODEL,
                    Portfolio.status == PortfolioStatus.ACTIVE,
                )
                .order_by(Portfolio.id)
            )
        ]
        await session.rollback()

    awaiting: date | None = None
    if through is None:
        # The night served has always closed (`serving_night`), so it is
        # owed exactly when its candles are not in yet.
        night = serving_night(clock.now(), calendar)
        if latest is None or latest < night:
            awaiting = night
        through = latest
    by_code = {spec.code: spec for spec in (entrants if entrants is not None else ENTRANTS)}
    processed: list[SessionRun] = []
    stopped: list[StoppedPortfolio] = []
    if through is None:
        return RunReport((), (), None, awaiting)

    for portfolio_id, code in portfolios:
        spec = by_code.get(code or "")
        if spec is None or spec.is_benchmark:
            stopped.append(StoppedPortfolio(portfolio_id, code, None, "no runnable entrant", False))
            continue
        strategy = spec.factory()
        while True:
            async with session_factory() as session:
                try:
                    outcome = await run_next_session(
                        session,
                        clock,
                        portfolio_id=portfolio_id,
                        strategy=strategy,
                        through=through,
                        sessions=sessions,
                    )
                except RunnerStop as stop:
                    await session.rollback()
                    day = await _pending_day(session_factory, portfolio_id, through)
                    log.warning("arena runner: %s stopped at %s: %s", code, day, stop.reason)
                    stopped.append(
                        StoppedPortfolio(portfolio_id, code, day, stop.reason, stop.retryable)
                    )
                    break
                except Exception as exc:
                    await session.rollback()
                    day = await _pending_day(session_factory, portfolio_id, through)
                    log.exception("arena runner: %s failed at %s", code, day)
                    stopped.append(
                        StoppedPortfolio(
                            portfolio_id, code, day, f"{type(exc).__name__}: {exc}", False
                        )
                    )
                    break
                if outcome is None:
                    await session.rollback()
                    break
                await session.commit()
                processed.append(outcome)
    return RunReport(tuple(processed), tuple(stopped), through, awaiting)


async def _pending_day(
    session_factory: SessionFactory, portfolio_id: int, through: date
) -> date | None:
    """The session a stopped portfolio is held at, for the report."""
    async with session_factory() as session:
        previous = await last_run_session(session, portfolio_id)
        created = await session.scalar(
            select(Portfolio.created_at).where(Portfolio.id == portfolio_id)
        )
        if created is None:
            await session.rollback()
            return None
        launch = created.astimezone(IST).date()
        after = previous if previous is not None else launch - timedelta(days=1)
        day = await _next_candle_session(session, after=after, through=through)
        await session.rollback()
        return day


# ------------------------------------------------------------------- CLI --


async def _main(*, write: bool) -> None:
    from paperbull.config import get_settings

    engine = make_engine(get_settings().database_url)
    clock = SystemClock()
    try:
        sm = make_sessionmaker(engine)
        if write:
            report = await run_models(sm, clock)
            print(report.detail())
            for run in report.processed:
                print(
                    f"{run.strategy_code:18} {run.session_date}  filled={run.filled} "
                    f"declined={run.declined} signalled={run.signalled} snapshot={run.snapshot}"
                )
            return
        async with sm() as session:
            await session.execute(text("SET TRANSACTION READ ONLY"))
            latest = await latest_equity_session(session)
            for portfolio in await session.scalars(
                select(Portfolio).where(
                    Portfolio.kind == PortfolioKind.MODEL,
                    Portfolio.status == PortfolioStatus.ACTIVE,
                )
            ):
                previous = await last_run_session(session, portfolio.id)
                print(
                    f"{portfolio.strategy_code:18} portfolio={portfolio.id} "
                    f"last_run={previous} latest_session={latest}"
                )
            await session.rollback()
        print("# dry run (READ ONLY): nothing written (pass --write to run)")
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="The Arena model-portfolio runner (M3e Task 6). Dry run by default."
    )
    parser.add_argument("--write", action="store_true", help="book the sessions (default: report)")
    args = parser.parse_args()
    asyncio.run(_main(write=args.write))


if __name__ == "__main__":
    main()
