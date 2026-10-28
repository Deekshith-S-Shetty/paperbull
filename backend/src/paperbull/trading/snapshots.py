"""One portfolio's value at a trading day's official close (spec §4.5, §7).

The row this writes is the only historical record of what a portfolio was
worth on a given evening, so the accounting choices behind each figure are
stated here rather than left to be inferred:

* **Holdings are valued at that day's own `candles_daily.close`, and nothing
  else.** No live tick, no last-known close, no previous day. If a single
  open holding has no close for `day`, this writes **no snapshot at all** and
  logs which instrument was missing. A gap in the equity curve is honest; a
  point drawn from a stale price is a number nobody can later distinguish
  from a real one. §4.5's "suspended/delisted holdings are valued at last
  traded price" governs the *holdings screen*, where the price is labelled
  and the user can see the badge explaining it -- it is deliberately not
  reused here, because a historical series carries no such label.

  **This refusal is unconditional, and `unpriceable_instruments` below does
  not soften it.** That function answers a different question -- whether the
  nightly job should retry -- and a holding whose close is never coming
  withholds exactly the same snapshot as one whose close is merely late. The
  two cases differ only in what the *job* reports, because a permanent
  failure that cannot be fixed by retrying is an alarm that tells an operator
  nothing.

* **`realised_pnl` is summed over every holding of the portfolio, including
  the ones whose quantity has reached zero.** `fills.py` deliberately keeps a
  holding row after a position closes, so a later re-buy reuses it; an
  aggregate filtered to `qty > 0` would therefore silently drop the realised
  P&L of every closed trade, which for a portfolio that has been trading a
  while is most of it. `invested` and `unrealised_pnl`, by contrast,
  legitimately concern open positions only.

* **The four money figures add up.** `total_value` and `invested` are each
  quantised with explicit `ROUND_HALF_UP` from their own exact sum, and
  `unrealised_pnl` is the difference between the holdings' market value and
  their cost -- which is what unrealised P&L *is*, and which keeps
  `total_value - cash - invested == unrealised_pnl` exactly true. Rounding a
  third independent product instead can leave the parts disagreeing with the
  whole by 0.0001 (`tests/trading/test_snapshots.py` carries the worked
  example). Unreachable today -- NSE equities trade in whole shares, so
  every product is already exact at four decimals -- but `holdings.qty` is
  NUMERIC(18,8) for the fractional asset class the seam in
  `market_data/sessions.py` anticipates.

  Which way the trade cuts, so nobody has to re-derive it: this form buys
  exact additivity at the cost of *accuracy on this one column*, because a
  difference of two already-quantised figures inherits both their rounding
  errors. At qty 1e-8, avg_cost 4,000 and close 6,000 it stores 0.0001
  against a true 0.00002, where the independent product would store
  0.0000 -- so its worst case here is a full stored unit against half a
  unit. Additivity wins anyway, because this table feeds a chart and a
  reader who sums the parts must not get a different number from the
  whole; a column wrong by 0.0001 on a 1e-8 position is not a figure
  anybody acts on.

* **`cash` is read, never read back.** It is the derived `cash_ledger` sum as
  it stood that evening, recorded for the series; the engine's balance is
  always `ledger.balance`. See `PortfolioSnapshot.cash`'s comment.

**This is a forward-only record, not a backfill.** `realised_pnl` comes from
the per-holding accumulator and `cash` from the whole ledger, so both are
"as of now", not "as of `day`". Run for the evening of `day` -- which the
not-yet-closed guard below enforces at the near end but cannot at the far
end -- they are exactly right; run months later to reconstruct history, they
would carry every trade since. Rebuilding an old day properly needs the
fills replayed, and that is a different function from this one.
"""

import logging
from collections.abc import Iterable, Sequence
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import and_, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.sessions import MarketSessions
from paperbull.platform.clock import Clock
from paperbull.trading import ledger
from paperbull.trading.models import Holding, Portfolio, PortfolioSnapshot

log = logging.getLogger("paperbull.trading.snapshots")

# Every money column on `portfolio_snapshots` is NUMERIC(18,4).
_MONEY = Decimal("0.0001")
_CONSTRAINT = "uq_portfolio_snapshots_portfolio_date"
_FIGURES = ("total_value", "cash", "invested", "realised_pnl", "unrealised_pnl")

# How many sessions an instrument may go without a trade before a missing
# close is "never coming" rather than "not here yet". Two windows, because the
# two states carry different evidence:
#
# * **Still in the NSE equity master** (`in_equity_master`) -- the ISIN was in
#   the last EQUITY_L sync, so as far as NSE is concerned it is a listed
#   security. Not trading for a full trading week is then a halt or a
#   suspension, not a delisting, and the longer window is what keeps a
#   genuinely thin scrip (SEBI's illiquid definition allows long gaps) from
#   being written off after a quiet Monday.
# * **Dropped from the master** -- `sync_equity_master` clears
#   `in_equity_master` the day an ISIN leaves EQUITY_L
#   (`instruments/service.py`), which is the delisting event itself. With that
#   second, independent signal agreeing, two sessions is enough, and it is
#   what keeps a delisting from holding the nightly alarm red for a week.
#
# Both windows are measured in *sessions*, from the calendar, not in calendar
# days: a Friday evening must not be judged against a Saturday and a Sunday.
UNPRICEABLE_AFTER_SESSIONS = 5
UNPRICEABLE_AFTER_SESSIONS_OFF_MASTER = 2


def _money(value: Decimal) -> Decimal:
    """Quantise to the stored scale with the rounding this project mandates.

    Explicit `ROUND_HALF_UP`, never Python's `ROUND_HALF_EVEN` default: the
    one place the rule is applied for every figure this module stores, so it
    cannot be gotten right in one column and missed in another.
    """
    return value.quantize(_MONEY, rounding=ROUND_HALF_UP)


async def _closes_on(
    session: AsyncSession, instrument_ids: Sequence[int], day: date
) -> dict[int, Decimal]:
    """That day's close for each instrument -- in one query, and only that day.

    `trade_date == day`, never `<= day` ordered descending: the second is the
    stale-price fallback this module refuses, and it would look identical in
    the resulting row.
    """
    if not instrument_ids:
        return {}
    rows = await session.execute(
        select(CandleDaily.instrument_id, CandleDaily.close).where(
            CandleDaily.instrument_id.in_(list(instrument_ids)),
            CandleDaily.trade_date == day,
        )
    )
    return {instrument_id: close for instrument_id, close in rows}


async def _name_them(session: AsyncSession, instrument_ids: Iterable[int]) -> str:
    """Symbols for a log line: a gap in the curve must name the ingest that failed."""
    rows = await session.execute(
        select(Instrument.id, Instrument.symbol)
        .where(Instrument.id.in_(list(instrument_ids)))
        .order_by(Instrument.id)
    )
    return ", ".join(f"{symbol} ({instrument_id})" for instrument_id, symbol in rows)


async def _holdings_of(session: AsyncSession, portfolio_id: int) -> list[Holding]:
    """Every holding row of the portfolio, zero-quantity ones included."""
    return list(await session.scalars(select(Holding).where(Holding.portfolio_id == portfolio_id)))


def _open(holdings: Iterable[Holding]) -> list[Holding]:
    """The holdings that actually hold something, and so need a price.

    Zero-quantity rows are kept by `fills.py` for a later re-buy. They still
    carry realised P&L (summed over *every* holding, not this list) but they
    hold nothing, so they need no price and must not be able to withhold a
    snapshot by lacking one. One definition, read by the snapshot arithmetic
    and by the unpriceable check below, so the two can never disagree about
    which holdings owe a close.
    """
    return [holding for holding in holdings if holding.qty > 0]


def _sessions_before(day: date, count: int, sessions: MarketSessions) -> date:
    """The trading day `count` sessions before `day`, via the real calendar."""
    cutoff = day
    for _ in range(count):
        cutoff = sessions.previous_trading_day(cutoff)
    return cutoff


async def unpriceable_instruments(
    session: AsyncSession,
    instrument_ids: Sequence[int],
    *,
    day: date,
    sessions: MarketSessions,
) -> list[int]:
    """Those of `instrument_ids` whose close for `day` is never coming.

    This answers one question and only one: *is it worth retrying?* It changes
    nothing about what gets stored. A holding with no close for the day still
    withholds the whole snapshot either way -- see the module docstring for
    why a stale price is not an acceptable substitute -- and that refusal is
    `write_snapshot`'s, not this function's.

    The signal is `last_traded_on`, which `mark_traded` advances for every
    instrument each bhavcopy carries (`candles/ingest.py`), corroborated by
    `in_equity_master`, which `sync_equity_master` clears the day an ISIN
    leaves EQUITY_L. See the two window constants above for why there are
    two.

    **`in_equity_master` being false is deliberately not sufficient on its
    own**, which is the one place this departs from the recommendation it
    implements. `ensure_from_bhavcopy` creates instruments with
    `in_equity_master=False`, and an SME listing (series SM/ST, which
    `validation.py` lets a user trade with a warning) is never in EQUITY_L at
    all while trading perfectly normally -- so "off the master" alone would
    declare a live, daily-traded holding unpriceable and hand back exactly
    the lost evening F2 exists to prevent. Worse, on any install where
    `eod_ingest` has run but `instruments_sync` has not, *every* instrument is
    off the master and a late bhavcopy would be recorded as a completed run
    for every portfolio at once. The flag therefore shortens the wait; it
    never starts it.
    """
    if not instrument_ids:
        return []
    listed = _sessions_before(day, UNPRICEABLE_AFTER_SESSIONS, sessions)
    off_master = _sessions_before(day, UNPRICEABLE_AFTER_SESSIONS_OFF_MASTER, sessions)
    rows = await session.scalars(
        select(Instrument.id).where(
            Instrument.id.in_(list(instrument_ids)),
            or_(
                # Never carried by any bhavcopy we have ingested: there is no
                # evidence it trades at all, so there is nothing to wait for.
                Instrument.last_traded_on.is_(None),
                and_(
                    Instrument.in_equity_master.is_(True),
                    Instrument.last_traded_on < listed,
                ),
                and_(
                    Instrument.in_equity_master.is_(False),
                    Instrument.last_traded_on < off_master,
                ),
            ),
        )
    )
    return sorted(rows)


async def unpriceable_holdings(
    session: AsyncSession,
    *,
    portfolio_id: int,
    day: date,
    sessions: MarketSessions,
) -> list[int]:
    """Instrument ids that cost this portfolio its `day` snapshot for good.

    Non-empty only when the portfolio has at least one open holding with no
    close for `day` **and** every such holding's close is never coming. If a
    single missing close is still expected -- a bhavcopy landing after 18:45
    is routine -- this returns `[]`, because the evening is still owed and a
    later tick can still deliver it.

    Read-only, and meant to be called by the nightly job on the portfolios
    `write_snapshot` returned `None` for. It deliberately takes no lock: by
    then the row lock `write_snapshot` took is still held by the same
    transaction, and this is an alerting question, not an accounting one.
    """
    held = {holding.instrument_id for holding in _open(await _holdings_of(session, portfolio_id))}
    if not held:
        return []
    closes = await _closes_on(session, sorted(held), day)
    missing = sorted(held - closes.keys())
    if not missing:
        return []
    frozen = await unpriceable_instruments(session, missing, day=day, sessions=sessions)
    return frozen if len(frozen) == len(missing) else []


async def write_snapshot(
    session: AsyncSession,
    clock: Clock,
    *,
    portfolio_id: int,
    day: date,
    sessions: MarketSessions,
) -> PortfolioSnapshot | None:
    """Value one portfolio at `day`'s close and upsert its snapshot row.

    Returns the stored row, or `None` when there is nothing honest to write:
    `day` was not a session, the session has not closed yet, the portfolio
    does not exist, or an open holding has no close for the day. Every
    refusal is logged with the reason; none of them raises, because the
    caller is a nightly job iterating portfolios and one portfolio's missing
    candle must not take the rest of the run with it.

    Flushes but does not commit -- the caller owns the transaction, as it
    does for `execute_fill`.
    """
    bounds = sessions.session_bounds(day)
    if bounds is None:
        # Either a holiday or a weekend, or a session announced without its
        # timings yet (a Muhurat date NSE has not published hours for).
        # Neither has an official close to value anything at.
        log.info("portfolio %s: no snapshot for %s, not a trading session", portfolio_id, day)
        return None
    if clock.now() < bounds[1]:
        # §4.5 takes the snapshot after close. Without this, a job fired
        # early would write a perfectly valid-looking row for a portfolio
        # holding nothing -- the missing-close refusal below cannot catch
        # that one, because there is no holding to miss a price for.
        log.warning(
            "portfolio %s: no snapshot for %s, its session closes at %s",
            portfolio_id,
            day,
            bounds[1],
        )
        return None

    # Portfolio first, which is the global lock order (portfolio -> holding
    # -> order) and the same lock every fill takes. Without it, a fill
    # committing between the holdings read and the ledger sum below would be
    # counted in cash but not in holdings -- a snapshot wrong by the whole
    # size of that trade. Nothing further down takes a second lock, so this
    # cannot deadlock against a path that acquires in that order.
    locked = await session.scalar(
        select(Portfolio.id).where(Portfolio.id == portfolio_id).with_for_update()
    )
    if locked is None:
        log.warning("portfolio %s: no snapshot for %s, no such portfolio", portfolio_id, day)
        return None

    holdings = await _holdings_of(session, portfolio_id)
    open_holdings = _open(holdings)
    priced = {holding.instrument_id for holding in open_holdings}
    closes = await _closes_on(session, sorted(priced), day)

    missing = sorted(priced - closes.keys())
    if missing:
        log.warning(
            "portfolio %s: no snapshot for %s, no close for %s",
            portfolio_id,
            day,
            await _name_them(session, missing),
        )
        return None

    invested = _money(
        sum((holding.qty * holding.avg_cost for holding in open_holdings), Decimal(0))
    )
    market_value = _money(
        sum((holding.qty * closes[holding.instrument_id] for holding in open_holdings), Decimal(0))
    )
    cash = await ledger.balance(session, portfolio_id)

    values = {
        "portfolio_id": portfolio_id,
        "snapshot_date": day,
        "total_value": _money(cash + market_value),
        "cash": _money(cash),
        "invested": invested,
        # Every holding, zero-quantity ones included -- see the module
        # docstring. `holdings.realised_pnl` is already net of each sell's
        # own charges (`fills.py`), and reusing that accumulator rather than
        # recomputing is what keeps this figure and the holdings screen from
        # ever disagreeing.
        "realised_pnl": _money(sum((holding.realised_pnl for holding in holdings), Decimal(0))),
        "unrealised_pnl": market_value - invested,
    }

    # Upsert on the named constraint (§9.1: a re-run replaces the day's row
    # rather than duplicating it). `populate_existing` is what makes a second
    # call in the same session return the updated row rather than the one
    # the first call left in the identity map.
    statement = pg_insert(PortfolioSnapshot).values(**values)
    statement = statement.on_conflict_do_update(
        constraint=_CONSTRAINT,
        set_={name: statement.excluded[name] for name in _FIGURES},
    )
    snapshot: PortfolioSnapshot = (
        await session.scalars(
            statement.returning(PortfolioSnapshot),
            execution_options={"populate_existing": True},
        )
    ).one()
    await session.flush()
    return snapshot
