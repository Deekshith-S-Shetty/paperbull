"""Point-in-time reconstruction of an index's membership.

**There is no index-constituent history anywhere, and NSE serves only an
undated snapshot of today's membership** (`ind_nifty200list.csv` and its
siblings: 200 rows, no date field, no dated URL). Backtesting a momentum
replica against today's membership would inject survivorship bias in the
flattering direction -- today's constituents are the companies that survived
and grew into the index -- and it would be invisible in the output, because the
curve would simply look better.

§5.7 authorises the alternative in its own words: *"Index replicas are
approximations of published methodologies (not licensed index data)."* So this
module reconstructs the universe from what `universe_at` says existed on the
date, which is survivorship-free by construction.

**The ranking is average daily turnover, and that is a declared divergence
from the published methodology.** NSE ranks the Nifty 200 by free-float market
capitalisation with liquidity filters. Free-float market cap needs shares
outstanding and a promoter-holding fraction; `candles_daily` carries neither,
and whether fundamentals are obtainable at all is §10's unresolved
verification. Turnover is what this database can measure.

The two rankings select overlapping but different sets: turnover favours
high-activity names, so a replica built on this universe is a replica of *a
turnover-ranked N*, and its CAGR is not directly comparable to the published
index's. §5.7's own provision that "the actual index series is also shown for
reference when available" is where that comparison belongs.

**The ranking window is the market's last `lookback_days` sessions, not each
name's own last `lookback_days` candles, and that is what lets a dead name
leave.** `universe_at` never drops a delisted or suspended instrument -- it
answers *existence*, survivorship-free -- so this module is the only place a
name that has stopped trading can lose its slot. An earlier version ranked
each member by `market_data.candles.queries.average_daily_traded`, which
averages an instrument's own most recent stored candles however old they
are: a name delisted a year earlier still had twenty candles, still cleared
the session floor, and kept its final turnover's rank for the rest of the
backtest (M3c whole-branch review, H1; Ruling 55). So the window is now
anchored to the market calendar -- the distinct `candles_daily.trade_date`
values at or before `as_of`, the same "the calendar is the dates that have
bars" rule `backtest.py`'s `_trading_days` states as its Ruling 4, and for
the same reason (`TradingCalendar` is a YAML ingest that an empty test
database does not have). A name with fewer than `min_sessions` candles
*inside that window* is excluded, which is how a delisted name drops out.

The cost, recorded with the ruling rather than hidden: a name that trades
legitimately but sparsely -- an illiquid stock missing sessions, or one
suspended for a week -- now falls below the floor where it used to be
ranked on its own last twenty prints, and when it clears the floor it is
ranked on the mean of the sessions it *did* trade, not with the missing ones
counted as zero.

`average_daily_traded` itself is untouched: it is shared with the live
engine (`trading/quoting.py`, `trading/sweeps.py`, `trading/triggers.py`)
and the backtester's slippage, where "the last twenty prints" is the
right question. The windowed aggregate lives here, private to this module.

**A chain of listings is one name (S-D).** `universe_at` already lists a
company once, under the listing that trades on `as_of`. Its turnover and its
session count are summed over every listing of its chain in the window, so a
successor five sessions after its ISIN change, with fifteen of its
predecessor's sessions in a twenty-session window, has twenty sessions and
ranks on all twenty. Read alone, it would fall below `min_sessions` for three
weeks after every split, and drop out of every replica that ranks by
turnover. Rupee turnover is invariant across a split, so no factor applies.
The tie-break is the head's `instrument_id`, the member `universe_at` lists.

**Equity shares only (M3e Ruling 6b).** NSE's Nifty indices hold equity
shares and nothing else. `candles_daily` holds 448 funds and ETFs with `INF`
ISINs, stored as `nse_equity` in series EQ, and the busiest of them out-trade
most companies. Before this ruling the ranking admitted them. On 2026-12-09
`nifty200_mom30`, `midcap150_mom50` and `mom_regime` picked LIQUIDCASE,
LIQUIDPLUS, BANKBEES, NIFTYBEES and MID150BEES, and `lowvol50` picked liquid
funds: a liquid fund barely moves, so it tops a low-volatility ranking and
flatters the drawdown. So the ranking reads `universe_at(...,
equity_shares_only=True)`: `INE` ISINs, not SME, the same definition M3b's
breadth uses (`EQUITY_SHARES`). That also drops four `IN9` DVRs, and the
SME board, which no Nifty index admits.
"""

from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.instruments.successions import active_successions
from paperbull.research.chains import Successions, chains_at
from paperbull.research.universe import UniverseMember, universe_at

_TURNOVER_SCALE = Decimal("0.01")
"""`candles_daily.turnover` is `NUMERIC(20,2)`; the mean is quantized to
the column's own scale, as `average_daily_traded` quantizes it, so the
ranking compares the figures it compared before the window moved."""


@dataclass(frozen=True)
class _Ranked:
    member: UniverseMember
    turnover: Decimal


async def index_universe_at(
    session: AsyncSession,
    as_of: date,
    *,
    size: int,
    lookback_days: int = 20,
    min_sessions: int = 15,
    successions: Successions | None = None,
) -> list[UniverseMember]:
    """The `size` most-traded members of the universe on `as_of`.

    Ranked by mean turnover over the **market's** last `lookback_days`
    sessions at or before `as_of` -- the distinct `candles_daily.trade_date`
    values, not each instrument's own last `lookback_days` candles (see the
    module docstring) -- most-traded first. An instrument with fewer than
    `min_sessions` candles in that window is excluded. That one floor does
    two jobs: a newly listed name can post enormous turnover on its first
    days, and ranking it on a three-session mean would hand it a constituent
    slot it has not earned; and a name that has stopped trading has no
    candles in the window at all, so it cannot keep the slot its final
    turnover earned.

    `successions` is the active rows, already loaded (see `universe_at`).

    Only equity shares are ranked: no fund, ETF, DVR or SME listing (see
    the module docstring).

    Returns fewer than `size` entries when the universe is smaller, or when
    the session floor excludes enough names. That is not an error -- a
    backtest's early dates legitimately have a thinner universe.
    """
    if size <= 0:
        raise ValueError(f"index_universe_at needs a positive size, got {size}")
    if successions is None:
        successions = await active_successions(session)
    members = await universe_at(session, as_of, successions=successions, equity_shares_only=True)
    window_start = await _market_window_start(session, as_of, lookback_days)
    if not members or window_start is None:
        return []
    traded = await _windowed_turnover(session, window_start, as_of)
    chains = await chains_at(session, as_of, successions=successions)
    ranked: list[_Ranked] = []
    # Iterate `universe_at`'s members, not the aggregate's rows, so the sort
    # below is the only thing that orders the result -- the tie-break test
    # controls this input order directly (Ruling 8).
    for member in members:
        listings = chains.get(member.instrument_id, (member.instrument_id,))
        found = [traded[listing] for listing in listings if listing in traded]
        sessions = sum(count for _total, count in found)
        if sessions == 0 or sessions < min_sessions:
            continue
        total = sum((total for total, _count in found), Decimal(0))
        mean = (total / sessions).quantize(_TURNOVER_SCALE, rounding=ROUND_HALF_UP)
        ranked.append(_Ranked(member, mean))
    # Tie-break on instrument_id so the ordering is total and a fixture with
    # equal turnover does not depend on the database's row order.
    ranked.sort(key=lambda r: (-r.turnover, r.member.instrument_id))
    return [r.member for r in ranked[:size]]


async def _market_window_start(
    session: AsyncSession, as_of: date, lookback_days: int
) -> date | None:
    """The oldest of the market's last `lookback_days` trading dates at or
    before `as_of`, or `None` if nothing has traded by then.

    "The market" is every `candles_daily` row, so a date counts as a session
    if anything printed on it -- the same calendar `backtest.py` trades on.
    Fewer than `lookback_days` dates in the whole history gives the oldest
    one there is, so a backtest's first weeks rank on what exists.
    """
    dates = (
        await session.scalars(
            select(CandleDaily.trade_date)
            .where(CandleDaily.trade_date <= as_of)
            .distinct()
            .order_by(CandleDaily.trade_date.desc())
            .limit(lookback_days)
        )
    ).all()
    return dates[-1] if dates else None


async def _windowed_turnover(
    session: AsyncSession, window_start: date, as_of: date
) -> dict[int, tuple[Decimal, int]]:
    """Per instrument, `(total turnover, candles)` over `[window_start, as_of]`.

    A total, not a mean, so the listings of one chain can be summed before
    the mean is taken (see the module docstring).

    **One grouped query for the whole market, not one per member.** The
    universe can hold thousands of names and this runs at every rebalance;
    an earlier version issued a query per member. Members are filtered in
    Python afterwards, so an instrument outside `universe_at` -- an index,
    or one not yet listed -- is read here and never ranked.
    """
    rows = await session.execute(
        select(CandleDaily.instrument_id, func.sum(CandleDaily.turnover), func.count())
        .where(CandleDaily.trade_date >= window_start, CandleDaily.trade_date <= as_of)
        .group_by(CandleDaily.instrument_id)
    )
    return {
        instrument_id: (Decimal(total or 0), int(count)) for instrument_id, total, count in rows
    }
