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
"""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.candles.queries import average_daily_traded
from paperbull.research.universe import UniverseMember, universe_at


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
) -> list[UniverseMember]:
    """The `size` most-traded members of the universe on `as_of`.

    Ranked by mean turnover over the `lookback_days` sessions at or before
    `as_of`, most-traded first. An instrument with fewer than `min_sessions`
    candles in that window is excluded: a newly listed name can post enormous
    turnover on its first days, and ranking it on a three-session mean would
    hand it a constituent slot it has not earned.

    Returns fewer than `size` entries when the universe is smaller, or when
    the session floor excludes enough names. That is not an error -- a
    backtest's early dates legitimately have a thinner universe.
    """
    if size <= 0:
        raise ValueError(f"index_universe_at needs a positive size, got {size}")
    ranked: list[_Ranked] = []
    for member in await universe_at(session, as_of):
        traded = await average_daily_traded(
            session, member.instrument_id, as_of, days=lookback_days
        )
        if traded is None or traded.days < min_sessions:
            continue
        ranked.append(_Ranked(member, traded.turnover))
    # Tie-break on instrument_id so the ordering is total and a fixture with
    # equal turnover does not depend on the database's row order.
    ranked.sort(key=lambda r: (-r.turnover, r.member.instrument_id))
    return [r.member for r in ranked[:size]]
