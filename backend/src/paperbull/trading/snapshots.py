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

from sqlalchemy import select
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

    holdings = list(
        await session.scalars(select(Holding).where(Holding.portfolio_id == portfolio_id))
    )
    # Zero-quantity rows are kept by `fills.py` for a later re-buy. They
    # still carry realised P&L (summed below over `holdings`, not this list)
    # but they hold nothing, so they need no price and must not be able to
    # withhold a snapshot by lacking one.
    open_holdings = [holding for holding in holdings if holding.qty > 0]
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
