"""Research reads one company across its listings (S-D).

When NSE moves a listing to a new ISIN, `instruments` gets a second row and
the company's history is cut in two. `market_data` records which listing
continues which in `instrument_successions` (Task 1). This module turns those
rows into what research needs: the **chain** of listings an instrument
belongs to, **as it was known on a date**.

**The fence is `effective_date <= as_of`, the same fence `pit.py` puts on a
corporate action's `ex_date`.** A succession that takes effect after `as_of`
had not happened, so on `as_of` the predecessor is still a whole company and
the successor is a listing with no history. Joining them early would hand a
strategy the successor's future id, and a backtest the successor's later
corporate actions, before the market had either. So every function here that
answers "what is the chain" answers it at a date, and a link dated after that
date is not a link.

**Only `active` successions are links.** `active_successions` returns nothing
else, so a `needs_factor` succession (a price jump at the switch with no
factor yet, S-B) leaves the two listings apart: stitching across an unknown
factor would score the jump as a return.

**Reads, all small.** `instrument_successions` is read whole, through
`market_data`'s `active_successions` (about 450 rows), and walked in memory.
`candles_daily` is read only by `average_turnover`, bounded by a handful of
instrument ids and a `LIMIT`.

**Every function takes an optional `successions`: the rows, already loaded.**
A caller that reads many chains (`PointInTimeData`, one per rebalance; the
backtester, one per run) loads the table once and passes it in, so the table
is not re-read on every candle read (review finding 5: 240k reads on a
2018-2026 `clenow_momentum` run). The rows are unfenced, so passing them in
changes nothing about the date fence each function applies. Omitted, the
function loads them itself.

**Who calls what.** `pit.py` stitches candles with `chain_at` and
`stitch_windows`, and resolves `dual_momentum`'s ETFs with `listing_at`.
`universe.py` drops `superseded` listings and admits `succeeded` ones.
`index_universe.py` ranks a chain as one name through `chains_at`.
`backtest.py` names positions with `canonical_ids` and prices slippage with
`average_turnover`.
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.instruments.successions import (
    ActiveSuccession,
    ChainLink,
    active_successions,
)

Successions = Sequence[ActiveSuccession]
"""The active rows of `instrument_successions`, as `active_successions` returns them."""

_TURNOVER_SCALE = Decimal("0.01")
"""`candles_daily.turnover` is `NUMERIC(20,2)`; `average_daily_traded`
quantizes its mean to the same scale, and so does `average_turnover`."""


async def _rows(session: AsyncSession, successions: Successions | None) -> Successions:
    return successions if successions is not None else await active_successions(session)


@dataclass(frozen=True)
class _Links:
    """The successions in force, indexed both ways."""

    forward: dict[int, ActiveSuccession]
    backward: dict[int, ActiveSuccession]


def _index(rows: Iterable[ActiveSuccession], as_of: date | None) -> _Links:
    """`rows` indexed by predecessor and by successor; `as_of=None` is unfenced."""
    kept = [row for row in rows if as_of is None or row.effective_date <= as_of]
    return _Links(
        forward={row.predecessor_id: row for row in kept},
        backward={row.successor_id: row for row in kept},
    )


def _walk(links: _Links, instrument_id: int) -> tuple[ChainLink, ...]:
    """The chain through `instrument_id`, root first, over `links` only.

    The table's own constraints (a primary key on the predecessor, a unique
    successor) rule out a branch. A cycle is not ruled out by a constraint,
    so it raises here, as `chain_members` does.
    """
    root = instrument_id
    seen = {root}
    while root in links.backward:
        root = links.backward[root].predecessor_id
        if root in seen:
            raise RuntimeError(f"instrument_successions has a cycle through {root}")
        seen.add(root)
    chain = [ChainLink(instrument_id=root, effective_date=None, price_factor=None)]
    current = root
    while current in links.forward:
        row = links.forward[current]
        current = row.successor_id
        if any(link.instrument_id == current for link in chain):
            raise RuntimeError(f"instrument_successions has a cycle through {current}")
        chain.append(
            ChainLink(
                instrument_id=current,
                effective_date=row.effective_date,
                price_factor=row.price_factor,
            )
        )
    return tuple(chain)


async def chain_at(
    session: AsyncSession,
    instrument_id: int,
    as_of: date,
    *,
    successions: Successions | None = None,
) -> tuple[ChainLink, ...]:
    """The listings `instrument_id` belongs to, as known on `as_of`, root first.

    Every link has `effective_date <= as_of`. An instrument whose own
    succession takes effect after `as_of` is, on `as_of`, a chain of one: on
    that date it had not yet continued anything. The last member is the chain's
    head on `as_of`, the listing that trades then.

    **The AST fence in `test_pit.py` cannot see this function.** `pit.py`
    calls it and issues no `select` of `instrument_successions` itself, so
    the structural test has nothing to read. The fence below is covered
    behaviourally. `test_truncating_every_row_after_as_of_changes_no_read`
    (`tests/research/test_chains.py`) is the general cover: a Hypothesis
    property that deletes every row dated after `as_of` (successions
    included) and requires every read to come back identical. Dropping the
    fence also fails `test_a_chain_of_three_is_fenced_link_by_link`,
    `test_a_reviewed_succession_factor_is_a_split_dated_the_switch` and
    `test_before_the_switch_the_old_listing_reads_as_it_did_and_the_new_reads_empty`.

    **The property sees a one-day-early fence only because a switch in its
    fixture falls mid-week** (B -> C on a Wednesday, so `as_of` can be the
    Tuesday before). Its `as_of` is drawn from weekdays, so a switch on a
    Monday leaves a three-day gap that a `<= as_of + 1 day` mutation crosses
    unseen (review finding 1). Keep a mid-week switch in that fixture.
    """
    return _walk(_index(await _rows(session, successions), as_of), instrument_id)


def stitch_windows(
    chain: Sequence[ChainLink], instrument_id: int
) -> list[tuple[int, date | None, date | None]]:
    """The `(member, from, before)` windows a stitched read of `instrument_id` takes.

    The members are the chain's root up to and including `instrument_id`,
    never past it: S-D's "the predecessors' bars, then its own". Each member
    is read from its own `effective_date` (none for the root) to the day
    before the next member's (none for `instrument_id` itself). Successions
    never overlap by construction (the old listing's last bar precedes the new
    one's first), so the bounds change nothing on clean data; they make one
    bar per date a property of the read rather than of the data.
    """
    ids = [link.instrument_id for link in chain]
    prefix = list(chain[: ids.index(instrument_id) + 1])
    windows: list[tuple[int, date | None, date | None]] = []
    for position, link in enumerate(prefix):
        following = prefix[position + 1] if position + 1 < len(prefix) else None
        windows.append(
            (
                link.instrument_id,
                link.effective_date,
                following.effective_date if following is not None else None,
            )
        )
    return windows


async def canonical_ids(
    session: AsyncSession,
    ids: Iterable[int],
    *,
    end: date,
    successions: Successions | None = None,
) -> dict[int, int]:
    """Each id mapped to its chain's head as of `end`: the backtester's position key.

    `end` is the backtest window's last day, the one date the simulation's own
    price path is read at (`backtest.py`). Naming a position by the listing
    that trades on `end` lets a holding cross a switch, and makes a
    re-selection of the successor a resize of the same position. It uses a
    fact known only at `end`, which is why only the simulation may call it,
    never a strategy.
    """
    links = _index(await _rows(session, successions), end)
    return {instrument_id: _walk(links, instrument_id)[-1].instrument_id for instrument_id in ids}


async def superseded(
    session: AsyncSession, as_of: date, *, successions: Successions | None = None
) -> frozenset[int]:
    """Listings whose successor is effective by `as_of`.

    A superseded listing never trades again: the company trades under the
    successor. That is a supersession, not a delisting, so `universe_at`
    drops it while still keeping every delisted name.
    """
    return frozenset(
        row.predecessor_id
        for row in await _rows(session, successions)
        if row.effective_date <= as_of
    )


async def succeeded(
    session: AsyncSession, as_of: date, *, successions: Successions | None = None
) -> frozenset[int]:
    """Listings that continue a predecessor by `as_of`: trading, whatever `listing_date` says.

    A successor's first bar is its `effective_date`. Six real successors carry
    a later `listing_date` (LANCER by 1,398 days, review finding 6), and
    `universe_at`'s listing-date bound would keep them out while their
    predecessor is already dropped, so the company would vanish. `universe_at`
    admits these from `effective_date` (T3-R8).
    """
    return frozenset(
        row.successor_id for row in await _rows(session, successions) if row.effective_date <= as_of
    )


async def chains_at(
    session: AsyncSession, as_of: date, *, successions: Successions | None = None
) -> dict[int, tuple[int, ...]]:
    """Every chain of two or more listings on `as_of`, keyed by its head.

    The value is every member, root first, head included. An instrument in no
    chain is absent, and stands for itself.
    """
    links = _index(await _rows(session, successions), as_of)
    heads = {succ for succ in links.backward if succ not in links.forward}
    return {head: tuple(link.instrument_id for link in _walk(links, head)) for head in heads}


async def listing_at(
    session: AsyncSession, isin: str, as_of: date, *, successions: Successions | None = None
) -> int | None:
    """The listing that trades, on `as_of`, as the company `isin` names today.

    `dual_momentum` names its ETFs by today's ISIN (NIFTYBEES is
    `INF204KB14I2` since 2019-12-20). Before that date the fund traded as
    `INF732E01011`, so the ISIN alone finds a listing with no bars. This
    follows the chain to the member whose own window holds `as_of`: the last
    member effective on or before it, or the root.

    **This uses the unfenced chain, and that is identity, not price.** On a
    date before the switch it uses the later succession to know which old
    listing the name meant, as a symbol would. It never returns a listing
    that had not started trading by `as_of`, so it cannot reach a future
    price. `None` when no instrument carries `isin`.

    **This departs from §9.3's test of no look-ahead** ("data truncated at t
    gives the same answer as full data at t"): delete the 2019-12-20
    succession and, in 2018, the answer changes from the old listing (which
    has bars) to the new one (which has none). It is accepted as identity
    (T3-R5): the hindsight is the same as a hard-coded ETF list naming the
    fund, and the answer is always a listing already trading on `as_of`. So
    `listing` is deliberately left out of the truncation property.
    """
    instrument_id = await session.scalar(select(Instrument.id).where(Instrument.isin == isin))
    if instrument_id is None:
        return None
    return member_on(_walk(_index(await _rows(session, successions), None), instrument_id), as_of)


def member_on(chain: Sequence[ChainLink], day: date) -> int:
    """The member of `chain` (root first) whose own window holds `day`.

    The last member effective on or before `day`, or the root. Pure: the
    caller chose how far the chain reaches. `listing_at` hands it the
    unfenced chain; the backtester hands it a position's chain read at `end`
    (M3e R-B), to name a held position to `select` by the listing that
    trades on the rebalance day rather than by the head the simulation keys
    it by. Either way the answer is a listing already trading on `day`.
    """
    live = chain[0].instrument_id
    for link in chain[1:]:
        if link.effective_date is not None and link.effective_date <= day:
            live = link.instrument_id
    return live


async def average_turnover(
    session: AsyncSession, instrument_ids: Sequence[int], as_of: date, *, days: int = 20
) -> Decimal | None:
    """Mean turnover of the chain's last `days` bars at or before `as_of`.

    `average_daily_traded`'s turnover figure (`market_data/candles/queries.py`),
    over every listing of one company. The backtester's slippage reads it so
    a position bought days after a switch is charged on the company's 20-day
    liquidity, not on the successor's first few prints. Rupee turnover is
    invariant across a split, so no factor applies. `None` when nothing traded.
    """
    recent = (
        select(CandleDaily.turnover)
        .where(CandleDaily.instrument_id.in_(instrument_ids), CandleDaily.trade_date <= as_of)
        .order_by(CandleDaily.trade_date.desc())
        .limit(days)
        .subquery()
    )
    mean, found = (await session.execute(select(func.avg(recent.c.turnover), func.count()))).one()
    if not found:
        return None
    return Decimal(mean or 0).quantize(_TURNOVER_SCALE, rounding=ROUND_HALF_UP)
